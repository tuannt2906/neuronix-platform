"""A minimal Kubernetes API client over httpx (no kubernetes client library: ADR-0009).

Only what the adapter needs: server-side apply, get, delete, list. Errors are mapped to the
adapter's vocabulary: an unreachable or unauthorised cluster is ``ClusterUnavailable`` (it says
nothing about the workload), a rejected manifest is ``ApplyError``.
"""

import base64
import json
import ssl
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import yaml

from neuronix.clusters.domain import ApplyError, ClusterUnavailable, Reason
from neuronix.core.errors import ConfigurationError

FIELD_MANAGER = "neuronix-controller"
SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")


class KubeConfigError(ConfigurationError):
    code = "kubeconfig_invalid"


@dataclass(frozen=True)
class KubeConnection:
    server: str
    ca_pem: str | None = None
    insecure: bool = False
    token: str | None = None
    token_file: Path | None = None  # re-read: projected service account tokens rotate
    client_cert_pem: str | None = None
    client_key_pem: str | None = None


def _b64(value: str) -> str:
    return base64.b64decode(value).decode("utf-8")


def parse_kubeconfig(text: str, context: str | None = None) -> KubeConnection:
    """Token and client-certificate kubeconfigs. ``exec`` plugins are rejected (no subprocesses)."""
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise KubeConfigError("the kubeconfig is not valid YAML") from exc
    if not isinstance(doc, dict):
        raise KubeConfigError("the kubeconfig must be a YAML mapping")

    def named(section: str, name: str | None, inner: str) -> dict[str, Any]:
        for item in doc.get(section) or []:
            if item.get("name") == name:
                return dict(item.get(inner) or {})
        raise KubeConfigError(f"the kubeconfig has no {inner} named {name!r}")

    ctx_name = context or doc.get("current-context")
    if not ctx_name:
        raise KubeConfigError("the kubeconfig has no current-context (set access.context)")
    ctx = named("contexts", ctx_name, "context")
    cluster = named("clusters", ctx.get("cluster"), "cluster")
    user = named("users", ctx.get("user"), "user")
    if "exec" in user or "auth-provider" in user:
        raise KubeConfigError("kubeconfig exec and auth-provider plugins are not supported")
    if not cluster.get("server"):
        raise KubeConfigError("the kubeconfig cluster has no server")

    ca = None
    if cluster.get("certificate-authority-data"):
        ca = _b64(cluster["certificate-authority-data"])
    elif cluster.get("certificate-authority"):
        ca = Path(cluster["certificate-authority"]).read_text(encoding="utf-8")
    token = user.get("token")
    token_file = Path(user["tokenFile"]) if user.get("tokenFile") else None
    cert = key = None
    if user.get("client-certificate-data") and user.get("client-key-data"):
        cert, key = _b64(user["client-certificate-data"]), _b64(user["client-key-data"])
    if not (token or token_file or cert):
        raise KubeConfigError("the kubeconfig user has no token or client certificate")
    return KubeConnection(
        server=str(cluster["server"]).rstrip("/"),
        ca_pem=ca,
        insecure=bool(cluster.get("insecure-skip-tls-verify")),
        token=token,
        token_file=token_file,
        client_cert_pem=cert,
        client_key_pem=key,
    )


def in_cluster_connection(environ: dict[str, str], sa_dir: Path = SA_DIR) -> KubeConnection:
    host, port = environ.get("KUBERNETES_SERVICE_HOST"), environ.get("KUBERNETES_SERVICE_PORT")
    if not host or not port:
        raise KubeConfigError("not running in a cluster (KUBERNETES_SERVICE_HOST is not set)")
    server_host = f"[{host}]" if ":" in host else host  # IPv6
    ca = sa_dir / "ca.crt"
    return KubeConnection(
        server=f"https://{server_host}:{port}",
        ca_pem=ca.read_text(encoding="utf-8") if ca.exists() else None,
        token_file=sa_dir / "token",
    )


class _TokenAuth(httpx.Auth):
    def __init__(self, token: str | None, token_file: Path | None) -> None:
        self._token, self._file = token, token_file
        self._cached: tuple[float, str] | None = None

    def _value(self) -> str | None:
        if self._file is None:
            return self._token
        now = time.monotonic()
        if self._cached is None or now - self._cached[0] > 60:
            self._cached = (now, self._file.read_text(encoding="utf-8").strip())
        return self._cached[1]

    def auth_flow(self, request: httpx.Request) -> Any:
        if value := self._value():
            request.headers["Authorization"] = f"Bearer {value}"
        yield request


def build_httpx_client(conn: KubeConnection, *, timeout: float = 30.0) -> httpx.AsyncClient:
    has_client_cert = bool(conn.client_cert_pem and conn.client_key_pem)
    verify: ssl.SSLContext | bool
    if conn.insecure and not has_client_cert:
        verify = False
    elif conn.ca_pem or has_client_cert:
        # a context is needed whenever there is a CA or a client certificate to present
        verify = (
            ssl.create_default_context(cadata=conn.ca_pem)
            if conn.ca_pem
            else (ssl.create_default_context())
        )
        if conn.insecure:
            verify.check_hostname = False
            verify.verify_mode = ssl.CERT_NONE
        if has_client_cert:
            assert conn.client_cert_pem is not None
            assert conn.client_key_pem is not None
            with tempfile.TemporaryDirectory() as tmp:  # load_cert_chain needs files
                cert, key = Path(tmp, "c.pem"), Path(tmp, "k.pem")
                cert.write_text(conn.client_cert_pem, encoding="utf-8")
                key.write_text(conn.client_key_pem, encoding="utf-8")
                key.chmod(0o600)
                verify.load_cert_chain(str(cert), str(key))
    else:
        verify = True
    return httpx.AsyncClient(
        base_url=conn.server,
        verify=verify,
        auth=_TokenAuth(conn.token, conn.token_file),
        timeout=timeout,
    )


def _status_message(response: httpx.Response) -> str:
    try:
        body = response.json()
        return str(body.get("message") or body.get("reason") or response.status_code)[:300]
    except ValueError:
        return f"HTTP {response.status_code}"


class KubeApi:
    """The five operations the adapter needs, with errors in the adapter's vocabulary."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._http = client

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ClusterUnavailable("the Kubernetes API is unreachable") from exc
        if response.status_code in (401, 403):
            raise ClusterUnavailable(
                f"the cluster rejected the credentials ({response.status_code}): "
                f"{_status_message(response)}"
            )
        if response.status_code >= 500:
            raise ClusterUnavailable(f"the Kubernetes API failed ({response.status_code})")
        return response

    @staticmethod
    def _unexpected(response: httpx.Response) -> ClusterUnavailable:
        """A 4xx we have no meaning for: it says nothing about the workload, so retry later."""
        return ClusterUnavailable(
            f"unexpected answer from the Kubernetes API ({response.status_code}): "
            f"{_status_message(response)}"
        )

    async def get(self, path: str, params: dict[str, str] | None = None) -> dict[str, Any] | None:
        r = await self._send("GET", path, params=params)
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            raise self._unexpected(r)
        return dict(r.json())

    async def list(self, path: str, label_selector: str | None = None) -> list[dict[str, Any]]:
        params = {"labelSelector": label_selector} if label_selector else None
        r = await self._send("GET", path, params=params)
        if r.status_code == 404:
            return []  # the namespace or the API group does not exist
        if r.status_code >= 400:
            raise self._unexpected(r)
        return list(r.json().get("items", []))

    async def apply(self, path: str, manifest: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        """Server-side apply. Returns (created, object)."""
        r = await self._send(
            "PATCH",
            path,
            params={"fieldManager": FIELD_MANAGER, "force": "true"},
            content=_dumps(manifest),
            headers={"Content-Type": "application/apply-patch+yaml"},
        )
        if r.status_code == 404:
            raise ApplyError(Reason.INVALID_SPEC, f"not found (does the namespace exist?): {path}")
        if r.status_code >= 400:
            raise ApplyError(Reason.INVALID_SPEC, _status_message(r))
        return r.status_code == 201, dict(r.json())

    async def delete(self, path: str) -> bool:
        """True if something was deleted, False if it was already absent."""
        r = await self._send("DELETE", path, params={"propagationPolicy": "Foreground"})
        if r.status_code == 404:
            return False
        if r.status_code >= 400:
            raise self._unexpected(r)
        return True

    async def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await self._send(
            "POST", path, content=_dumps(body), headers={"Content-Type": "application/json"}
        )
        if r.status_code >= 400:
            raise self._unexpected(r)
        return dict(r.json())

    async def aclose(self) -> None:
        await self._http.aclose()


def _dumps(obj: dict[str, Any]) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode()
