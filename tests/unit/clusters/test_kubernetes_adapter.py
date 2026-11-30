"""The kubernetes adapter against a fake API server, plus kubeconfig and credentials handling."""

import base64
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.fakes.kube_api import FakeKubeApi
from tests.unit.clusters.test_kubernetes_render import FETCHER, REF, mock_spec, profile, vllm_spec

from neuronix.clusters.adapters.kubernetes import (
    KubeApi,
    KubeConfigError,
    KubernetesClusterAdapter,
    in_cluster_connection,
    parse_kubeconfig,
)
from neuronix.clusters.adapters.kubernetes.client import _TokenAuth
from neuronix.clusters.domain import ApplyError, ClusterUnavailable, Reason
from neuronix.runtimes.mock.adapter import MockParams

DEP = REF.deployment_id
NAME = "nx-dep-01abc"
DEPLOYMENT_PATH = f"/apis/apps/v1/namespaces/models/deployments/{NAME}"


@pytest.fixture
def kube() -> FakeKubeApi:
    return FakeKubeApi()


@pytest.fixture
async def adapter(kube: FakeKubeApi) -> AsyncIterator[KubernetesClusterAdapter]:
    api = KubeApi(httpx.AsyncClient(transport=kube.transport(), base_url="https://k8s"))
    a = KubernetesClusterAdapter(profile(), api, fetcher_image=FETCHER)
    yield a
    await a.aclose()


# --------------------------------------------------------------------------- apply
async def test_apply_uses_server_side_apply_and_creates_the_objects(
    adapter: KubernetesClusterAdapter, kube: FakeKubeApi
) -> None:
    result = await adapter.apply(mock_spec(replicas=2), REF)
    assert (result.created, result.changed) == (True, True)
    assert DEPLOYMENT_PATH in kube.objects
    assert f"/api/v1/namespaces/models/services/{NAME}" in kube.objects
    assert f"/apis/policy/v1/namespaces/models/poddisruptionbudgets/{NAME}" in kube.objects
    patches = [r for r in kube.requests if r[0] == "PATCH"]
    assert all(p[2] == {"fieldManager": "neuronix-controller", "force": "true"} for p in patches)
    assert kube.apply_headers[0]["content-type"] == "application/apply-patch+yaml"


async def test_apply_is_idempotent_and_a_changed_spec_updates_in_place(
    adapter: KubernetesClusterAdapter, kube: FakeKubeApi
) -> None:
    await adapter.apply(mock_spec(replicas=2), REF)
    again = await adapter.apply(mock_spec(replicas=2), REF)
    assert (again.created, again.changed) == (False, False)
    scaled = await adapter.apply(mock_spec(replicas=3), REF)
    assert (scaled.created, scaled.changed) == (False, True)
    assert kube.objects[DEPLOYMENT_PATH]["spec"]["replicas"] == 3


async def test_scaling_to_one_replica_removes_the_pdb(
    adapter: KubernetesClusterAdapter, kube: FakeKubeApi
) -> None:
    await adapter.apply(mock_spec(replicas=2), REF)
    await adapter.apply(mock_spec(replicas=1), REF)
    assert not any("poddisruptionbudgets" in k for k in kube.objects)


async def test_remote_exposure_applies_the_route(kube: FakeKubeApi) -> None:
    p = profile(exposure={"mode": "ingress", "baseDomain": "m.example"})
    a = KubernetesClusterAdapter(
        p, KubeApi(httpx.AsyncClient(transport=kube.transport(), base_url="https://k8s"))
    )
    await a.apply(mock_spec(), REF)
    assert f"/apis/networking.k8s.io/v1/namespaces/models/ingresses/{NAME}" in kube.objects
    await a.delete(REF)
    assert not any("ingresses" in k for k in kube.objects)


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (404, ApplyError),
        (422, ApplyError),
        (403, ClusterUnavailable),
        (401, ClusterUnavailable),
        (503, ClusterUnavailable),
    ],
)
async def test_api_failures_map_to_the_adapter_vocabulary(
    adapter: KubernetesClusterAdapter, kube: FakeKubeApi, status: int, error: type[Exception]
) -> None:
    kube.status[f"PATCH {DEPLOYMENT_PATH}"] = status
    with pytest.raises(error):
        await adapter.apply(mock_spec(), REF)


async def test_a_rejected_manifest_carries_the_servers_message(
    adapter: KubernetesClusterAdapter, kube: FakeKubeApi
) -> None:
    kube.status[f"PATCH /api/v1/namespaces/models/services/{NAME}"] = 422
    with pytest.raises(ApplyError) as exc:
        await adapter.apply(mock_spec(), REF)
    assert exc.value.reason is Reason.INVALID_SPEC
    assert "forced 422" in exc.value.message


async def test_an_unreachable_api_server_is_cluster_unavailable(
    adapter: KubernetesClusterAdapter, kube: FakeKubeApi
) -> None:
    kube.down = True
    for call in (
        lambda: adapter.apply(mock_spec(), REF),
        lambda: adapter.observe(REF),
        lambda: adapter.endpoints(REF),
        lambda: adapter.delete(REF),
    ):
        with pytest.raises(ClusterUnavailable):
            await call()
    health = await adapter.check_connectivity()
    assert health.reachable is False


# ------------------------------------------------------------------------- observe
async def test_observe_missing_workload_is_not_an_error(adapter: KubernetesClusterAdapter) -> None:
    assert (await adapter.observe(REF)).exists is False


async def test_observe_counts_pods_by_phase_of_life(
    adapter: KubernetesClusterAdapter, kube: FakeKubeApi
) -> None:
    await adapter.apply(mock_spec(replicas=4), REF)
    kube.add_pod(DEP, "p-ready", ready=True, generation=2)
    kube.add_pod(DEP, "p-running", ready=False, generation=2)
    kube.add_pod(DEP, "p-pending", ready=False, running=False, generation=1)
    kube.add_pod(DEP, "p-unscheduled", ready=False, running=False, node=None)
    kube.add_pod(DEP, "p-going", ready=True, deleting=True)  # terminating pods do not count
    obs = await adapter.observe(REF)
    assert (obs.exists, obs.desired_replicas) == (True, 4)
    assert (obs.scheduled, obs.running, obs.ready) == (3, 2, 1)
    assert obs.generation_applied == 1  # the oldest pod still present


async def test_observe_ignores_other_deployments_pods(
    adapter: KubernetesClusterAdapter, kube: FakeKubeApi
) -> None:
    await adapter.apply(mock_spec(), REF)
    kube.add_pod("dep_OTHER", "foreign", ready=True)
    assert (await adapter.observe(REF)).ready == 0


@pytest.mark.parametrize(
    ("pod_kwargs", "reason"),
    [
        (
            {
                "running": False,
                "ready": False,
                "node": None,
                "conditions": [
                    {
                        "type": "PodScheduled",
                        "status": "False",
                        "reason": "Unschedulable",
                        "message": "0/3 nodes have gpu",
                    }
                ],
            },
            Reason.UNSCHEDULABLE,
        ),
        (
            {
                "running": False,
                "ready": False,
                "container_state": {"waiting": {"reason": "ImagePullBackOff", "message": "denied"}},
            },
            Reason.IMAGE_PULL_ERROR,
        ),
        (
            {
                "running": False,
                "ready": False,
                "container_state": {"waiting": {"reason": "CrashLoopBackOff"}},
                "last_state": {"terminated": {"exitCode": 1, "reason": "Error"}},
            },
            Reason.CRASH_LOOP,
        ),
        (
            {
                "running": False,
                "ready": False,
                "container_state": {"waiting": {"reason": "CrashLoopBackOff"}},
                "last_state": {"terminated": {"exitCode": 137, "reason": "OOMKilled"}},
            },
            Reason.OOM_KILLED,
        ),
        (
            {
                "running": False,
                "ready": False,
                "container_state": {"terminated": {"exitCode": 137, "reason": "OOMKilled"}},
            },
            Reason.OOM_KILLED,
        ),
        ({"running": False, "ready": False, "reason": "Evicted"}, Reason.EVICTED),
        (
            {"running": False, "ready": False, "init_state": {"running": {}}},
            Reason.FETCHING_ARTIFACT,
        ),
        (
            {"running": False, "ready": False, "init_state": {"terminated": {"exitCode": 3}}},
            Reason.ARTIFACT_FETCH_ERROR,
        ),
        (
            {
                "running": False,
                "ready": False,
                "init_state": {"waiting": {"reason": "CrashLoopBackOff"}},
            },
            Reason.ARTIFACT_FETCH_ERROR,
        ),
        (
            {
                "running": False,
                "ready": False,
                "init_state": {"waiting": {"reason": "ErrImagePull", "message": "no"}},
            },
            Reason.IMAGE_PULL_ERROR,
        ),
    ],
)
async def test_pod_problems_are_normalised_into_conditions(
    adapter: KubernetesClusterAdapter, kube: FakeKubeApi, pod_kwargs: dict[str, Any], reason: Reason
) -> None:
    await adapter.apply(mock_spec(), REF)
    kube.add_pod(DEP, "p0", **pod_kwargs)
    obs = await adapter.observe(REF)
    assert obs.has(reason) is not None, obs.conditions


async def test_a_healthy_pod_has_no_conditions_and_messages_are_bounded(
    adapter: KubernetesClusterAdapter, kube: FakeKubeApi
) -> None:
    await adapter.apply(mock_spec(), REF)
    kube.add_pod(DEP, "ok", ready=True)
    kube.add_pod(
        DEP,
        "bad",
        ready=False,
        running=False,
        node=None,
        conditions=[
            {
                "type": "PodScheduled",
                "status": "False",
                "reason": "Unschedulable",
                "message": "x" * 5000,
            }
        ],
    )
    obs = await adapter.observe(REF)
    [cond] = obs.conditions
    assert len(cond.message) <= 300


# ------------------------------------------------------------------------ endpoints
async def test_endpoints_are_the_ready_pods_ips(
    adapter: KubernetesClusterAdapter, kube: FakeKubeApi
) -> None:
    await adapter.apply(mock_spec(replicas=2), REF)
    assert await adapter.endpoints(REF) == []
    kube.add_pod(DEP, "a", ip="10.1.0.5", ready=True)
    kube.add_pod(DEP, "b", ip="10.1.0.6", ready=False)
    [address] = await adapter.endpoints(REF)
    assert (address.replica, address.url) == ("a", "http://10.1.0.5:8000")


async def test_remote_exposure_has_one_stable_address(kube: FakeKubeApi) -> None:
    p = profile(exposure={"mode": "ingress", "baseDomain": "m.example", "tls": {"secretName": "t"}})
    a = KubernetesClusterAdapter(
        p, KubeApi(httpx.AsyncClient(transport=kube.transport(), base_url="https://k8s"))
    )
    await a.apply(mock_spec(), REF)
    assert await a.endpoints(REF) == []
    kube.add_pod(DEP, "a", ready=True)
    kube.add_pod(DEP, "b", ready=True)
    [address] = await a.endpoints(REF)
    assert address.url == f"https://{NAME}.m.example"


# --------------------------------------------------------------------------- delete
async def test_delete_removes_every_object_and_is_idempotent(
    adapter: KubernetesClusterAdapter, kube: FakeKubeApi
) -> None:
    await adapter.apply(mock_spec(replicas=2), REF)
    assert (await adapter.delete(REF)).already_absent is False
    assert kube.objects == {}
    assert (await adapter.delete(REF)).already_absent is True


# ------------------------------------------------------------ inventory and listing
async def test_gpu_inventory_from_nodes_and_workload_requests(
    adapter: KubernetesClusterAdapter, kube: FakeKubeApi
) -> None:
    def node(name: str, gpus: int, product: str) -> dict[str, Any]:
        return {
            "metadata": {"name": name, "labels": {"gpu": product}},
            "status": {"allocatable": {"nvidia.com/gpu": str(gpus)}},
        }

    kube.nodes = [node("n1", 8, "a100"), node("n2", 4, "a100"), node("n3", 8, "h100")]
    await adapter.apply(vllm_spec(gpus=2, replicas=2), REF)
    kube.pods.append(
        {
            "metadata": {"labels": {"app.kubernetes.io/managed-by": "neuronix"}},
            "status": {"phase": "Running"},
            "spec": {"containers": [{"resources": {"limits": {"nvidia.com/gpu": "2"}}}]},
        }
    )
    inventory = {c.name: c for c in (await adapter.gpu_inventory()).classes}
    assert (inventory["a100"].total, inventory["a100"].nodes, inventory["a100"].allocated) == (
        12,
        2,
        2,
    )
    assert inventory["cpu-mock"].total is None  # classes without a resource have no inventory


async def test_list_managed_returns_only_neuronix_workloads(
    adapter: KubernetesClusterAdapter, kube: FakeKubeApi
) -> None:
    await adapter.apply(mock_spec(), REF)
    kube.objects["/apis/apps/v1/namespaces/models/deployments/foreign"] = {
        "kind": "Deployment",
        "metadata": {"name": "foreign", "labels": {"app": "other"}},
        "spec": {},
    }
    [ref] = await adapter.list_managed()
    assert (ref.deployment_id, ref.name, ref.cluster) == (DEP, "llama", "rke2-a")


# ------------------------------------------------------------------- connectivity
async def test_connectivity_checks_version_and_permissions(
    adapter: KubernetesClusterAdapter, kube: FakeKubeApi
) -> None:
    health = await adapter.check_connectivity()
    assert (health.reachable, health.version) == (True, "v1.31.2")
    kube.allowed = False
    denied = await adapter.check_connectivity()
    assert denied.reachable is False
    assert "may not manage deployments" in denied.detail
    kube.status["/version"] = 401
    assert (await adapter.check_connectivity()).reachable is False


# ------------------------------------------------------------- credentials parsing
def kubeconfig(user: dict[str, Any], cluster: dict[str, Any] | None = None) -> str:
    return json.dumps(
        {
            "current-context": "ctx",
            "contexts": [
                {"name": "ctx", "context": {"cluster": "c", "user": "u"}},
                {"name": "other", "context": {"cluster": "c", "user": "u"}},
            ],
            "clusters": [{"name": "c", "cluster": cluster or {"server": "https://10.0.0.1:6443/"}}],
            "users": [{"name": "u", "user": user}],
        }
    )


def test_token_kubeconfig() -> None:
    ca = base64.b64encode(b"PEM").decode()
    conn = parse_kubeconfig(
        kubeconfig(
            {"token": "abc"}, {"server": "https://k:6443/", "certificate-authority-data": ca}
        )
    )
    assert (conn.server, conn.token, conn.ca_pem, conn.insecure) == (
        "https://k:6443",
        "abc",
        "PEM",
        False,
    )


def test_client_certificate_kubeconfig_and_context_selection() -> None:
    data = base64.b64encode(b"X").decode()
    conn = parse_kubeconfig(
        kubeconfig({"client-certificate-data": data, "client-key-data": data}), context="other"
    )
    assert (conn.client_cert_pem, conn.client_key_pem) == ("X", "X")


@pytest.mark.parametrize(
    "text",
    [
        "not: [valid",
        "[]",
        json.dumps({"contexts": []}),  # no current-context
        kubeconfig({"exec": {"command": "aws"}}),
        kubeconfig({}),  # no credentials
        kubeconfig({"token": "t"}, {"name": "no-server"}),
    ],
)
def test_bad_kubeconfigs_are_rejected_with_a_clear_error(text: str) -> None:
    with pytest.raises(KubeConfigError):
        parse_kubeconfig(text)


def test_unknown_context_is_rejected() -> None:
    with pytest.raises(KubeConfigError, match="nope"):
        parse_kubeconfig(kubeconfig({"token": "t"}), context="nope")


def test_in_cluster_connection(tmp_path: Path) -> None:
    (tmp_path / "token").write_text("sa-token\n")
    (tmp_path / "ca.crt").write_text("CA")
    conn = in_cluster_connection(
        {"KUBERNETES_SERVICE_HOST": "10.96.0.1", "KUBERNETES_SERVICE_PORT": "443"}, tmp_path
    )
    assert conn.server == "https://10.96.0.1:443"
    assert conn.ca_pem == "CA"
    assert conn.token_file == tmp_path / "token"
    v6 = in_cluster_connection(
        {"KUBERNETES_SERVICE_HOST": "fd00::1", "KUBERNETES_SERVICE_PORT": "443"}, tmp_path
    )
    assert v6.server == "https://[fd00::1]:443"
    with pytest.raises(KubeConfigError):
        in_cluster_connection({}, tmp_path)


def test_bearer_token_is_attached_and_rotated_tokens_are_reread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_file = tmp_path / "token"
    token_file.write_text("first\n")
    now = [0.0]
    monkeypatch.setattr(
        "neuronix.clusters.adapters.kubernetes.client.time.monotonic", lambda: now[0]
    )
    auth = _TokenAuth(None, token_file)

    def header() -> str:
        request = httpx.Request("GET", "https://k8s/x")
        next(auth.auth_flow(request))
        return request.headers["authorization"]

    assert header() == "Bearer first"
    token_file.write_text("second\n")
    assert header() == "Bearer first"  # cached for a minute
    now[0] = 61
    assert header() == "Bearer second"  # projected tokens rotate
    request = httpx.Request("GET", "https://k8s/x")
    next(_TokenAuth("static", None).auth_flow(request))
    assert request.headers["authorization"] == "Bearer static"


# ------------------------------------------------- restart-free scaling and client certs
def _template(kube: FakeKubeApi) -> dict[str, Any]:
    return kube.objects[DEPLOYMENT_PATH]["spec"]["template"]


async def test_changing_only_the_replica_count_does_not_touch_the_pod_template(
    adapter: KubernetesClusterAdapter, kube: FakeKubeApi
) -> None:
    await adapter.apply(mock_spec(replicas=1, generation=1), REF)
    first = _template(kube)
    await adapter.apply(mock_spec(replicas=2, generation=2), REF)
    second = _template(kube)
    assert kube.objects[DEPLOYMENT_PATH]["spec"]["replicas"] == 2
    assert second == first  # no pod restarts for a scale-out
    deployment_meta = kube.objects[DEPLOYMENT_PATH]["metadata"]
    assert deployment_meta["annotations"]["neuronix.io/generation"] == "2"  # latest applied

    await adapter.apply(mock_spec(replicas=2, generation=3, params=MockParams(ttft_ms=99)), REF)
    third = _template(kube)
    assert third["metadata"]["labels"]["neuronix.io/generation"] == "3"  # a real change rolls pods
    assert (
        third["metadata"]["annotations"]["neuronix.io/template-hash"]
        != (first["metadata"]["annotations"]["neuronix.io/template-hash"])
    )


async def test_generation_applied_waits_for_every_pod_to_run_the_current_template(
    adapter: KubernetesClusterAdapter, kube: FakeKubeApi
) -> None:
    await adapter.apply(mock_spec(replicas=2, generation=1), REF)
    kube.add_pod(DEP, "old-a", generation=1)
    kube.add_pod(DEP, "old-b", generation=1)
    assert (await adapter.observe(REF)).generation_applied == 1

    await adapter.apply(mock_spec(replicas=2, generation=2, params=MockParams(ttft_ms=7)), REF)
    assert (await adapter.observe(REF)).generation_applied == 1  # old pods still run
    kube.pods.clear()
    kube.add_pod(DEP, "new-a", generation=2)
    kube.add_pod(DEP, "old-b", generation=1)  # mid-rollout
    assert (await adapter.observe(REF)).generation_applied == 1
    kube.pods.clear()
    kube.add_pod(DEP, "new-a", generation=2)
    kube.add_pod(DEP, "new-b", generation=2)
    assert (await adapter.observe(REF)).generation_applied == 2

    await adapter.apply(mock_spec(replicas=3, generation=3, params=MockParams(ttft_ms=7)), REF)
    assert (await adapter.observe(REF)).generation_applied == 3  # scale-out only: nothing to roll


def test_a_client_certificate_is_loaded_even_without_a_ca_or_with_skip_verify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ssl

    from neuronix.clusters.adapters.kubernetes import KubeConnection, build_httpx_client

    loaded: list[tuple[str, str]] = []
    monkeypatch.setattr(
        ssl.SSLContext,
        "load_cert_chain",
        lambda self, certfile, keyfile=None: loaded.append((certfile, keyfile or "")),
    )
    for insecure in (False, True):
        conn = KubeConnection(
            server="https://k8s", insecure=insecure, client_cert_pem="C", client_key_pem="K"
        )
        build_httpx_client(conn)
    assert len(loaded) == 2  # the certificate reached the TLS context in both cases
