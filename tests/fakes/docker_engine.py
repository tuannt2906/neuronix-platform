"""A small in-process Docker Engine API, enough for the docker cluster adapter's calls.

It speaks the real wire shapes (labels filter on ``/containers/json``, 409 on duplicate names,
``/images/create`` as a JSON stream) so the adapter is exercised without a Docker daemon.
"""

import itertools
import json
import re
from typing import Any

import httpx


class FakeDockerEngine:
    def __init__(self) -> None:
        self.containers: dict[str, dict[str, Any]] = {}
        self.networks: set[str] = set()
        self.images: set[str] = {"neuronix:dev"}
        self.volumes: set[str] = set()
        self.pull_error: str | None = None
        self.down = False
        self.healthy_hosts: set[str] = set()
        self.requests: list[tuple[str, str]] = []
        self._ids = itertools.count(1)

    # ------------------------------------------------------------------ test helpers
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def probe_transport(self) -> httpx.MockTransport:
        def probe(request: httpx.Request) -> httpx.Response:
            ok = request.url.host in self.healthy_hosts
            return httpx.Response(200 if ok else 503)

        return httpx.MockTransport(probe)

    def by_role(self, role: str) -> list[dict[str, Any]]:
        return [c for c in self.containers.values() if c["Labels"].get("neuronix.io/role") == role]

    def finish(self, name: str, *, exit_code: int = 0, oom: bool = False) -> None:
        c = self._find(name)
        assert c is not None
        c["State"] = {
            "Running": False,
            "Status": "exited",
            "ExitCode": exit_code,
            "OOMKilled": oom,
        }

    def _find(self, ident: str) -> dict[str, Any] | None:
        return self.containers.get(ident) or next(
            (c for c in self.containers.values() if c["Name"] == f"/{ident}"), None
        )

    # ------------------------------------------------------------------ wire handlers
    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        if self.down:
            raise httpx.ConnectError("docker daemon is not running")
        path, method = request.url.path, request.method
        params = dict(request.url.params)
        body = json.loads(request.content) if request.content else None

        if path == "/version":
            return httpx.Response(200, json={"Version": "27.0.0"})
        if path == "/networks/create":
            self.networks.add(body["Name"])
            return httpx.Response(201, json={"Id": "net"})
        if m := re.fullmatch(r"/networks/(.+)", path):
            return httpx.Response(200 if m[1] in self.networks else 404, json={})
        if path == "/images/create":
            if self.pull_error:
                return httpx.Response(200, text=json.dumps({"error": self.pull_error}) + "\n")
            self.images.add(f"{params['fromImage']}:{params['tag']}")
            return httpx.Response(200, text='{"status":"Pulled"}\n')
        if m := re.fullmatch(r"/images/(.+)/json", path):
            return httpx.Response(200 if m[1] in self.images else 404, json={})
        if path == "/volumes/create":
            self.volumes.add(body["Name"])
            return httpx.Response(201, json={"Name": body["Name"]})
        if path == "/containers/json":
            return httpx.Response(200, json=self._list(params))
        if path == "/containers/create":
            return self._create(params["name"], body)
        if m := re.fullmatch(r"/containers/([^/]+)/start", path):
            c = self._find(m[1])
            assert c is not None
            c["State"] = {"Running": True, "Status": "running", "ExitCode": 0, "OOMKilled": False}
            return httpx.Response(204)
        if m := re.fullmatch(r"/containers/([^/]+)/json", path):
            c = self._find(m[1])
            return httpx.Response(200, json=c) if c else httpx.Response(404, json={})
        if method == "DELETE" and (m := re.fullmatch(r"/containers/(.+)", path)):
            c = self._find(m[1])
            if c is None:
                return httpx.Response(404, json={})
            del self.containers[c["Id"]]
            return httpx.Response(204)
        return httpx.Response(501, json={"message": f"unhandled {method} {path}"})

    def _list(self, params: dict[str, str]) -> list[dict[str, Any]]:
        wanted = json.loads(params.get("filters", "{}")).get("label", [])
        out = []
        for c in self.containers.values():
            labels = c["Labels"]
            if all(labels.get(k) == v for k, _, v in (w.partition("=") for w in wanted)):
                out.append({"Id": c["Id"], "Labels": labels, "State": c["State"]["Status"]})
        return out

    def _create(self, name: str, body: dict[str, Any]) -> httpx.Response:
        if self._find(name) is not None:
            return httpx.Response(409, json={"message": "name in use"})
        if body["Image"] not in self.images:
            return httpx.Response(404, json={"message": "no such image"})
        cid = f"c{next(self._ids):04d}"
        ports = {
            p: ([{"HostIp": "127.0.0.1", "HostPort": str(40000 + int(cid[1:]))}] if want else None)
            for p, want in (body["HostConfig"].get("PortBindings") or {}).items()
        }
        self.containers[cid] = {
            "Id": cid,
            "Name": f"/{name}",
            "Labels": body["Labels"],
            "Config": {
                "Labels": body["Labels"],
                "Image": body["Image"],
                "Cmd": body["Cmd"],
                "Env": body["Env"],
                "Entrypoint": body.get("Entrypoint"),
            },
            "HostConfig": body["HostConfig"],
            "NetworkSettings": {"Ports": ports},
            "State": {"Running": False, "Status": "created", "ExitCode": 0, "OOMKilled": False},
        }
        return httpx.Response(201, json={"Id": cid})
