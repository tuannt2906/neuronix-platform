"""Manifest rendering: every cluster-specific value comes from the profile, nothing is hard-coded."""

import dataclasses
import re
from typing import Any

import pytest

from neuronix.clusters.adapters.kubernetes.render import (
    render_workload,
    resource_name,
    selector,
)
from neuronix.clusters.domain import ApplyError, Reason, WorkloadRef
from neuronix.clusters.profile import ClusterProfile
from neuronix.runtimes.domain import (
    ImageRef,
    ModelInfo,
    ResourceSpec,
    WorkloadRequest,
    WorkloadSpec,
)
from neuronix.runtimes.mock.adapter import MockParams, MockRuntimeAdapter
from neuronix.runtimes.vllm.adapter import VllmParams, VllmRuntimeAdapter

FETCHER = ImageRef("neuronix", "1.2.3")
REF = WorkloadRef("dep_01ABC", "llama", "rke2-a")


def profile(**overrides: Any) -> ClusterProfile:
    spec: dict[str, Any] = {
        "adapter": "kubernetes",
        "environment": "production",
        "access": {"mode": "in-cluster"},
        "namespaces": {"workloads": "models"},
        "images": {"registry": "mirror.example:5000", "pullSecrets": ["regcred"]},
        "gpuClasses": [
            {
                "name": "a100",
                "resourceName": "nvidia.com/gpu",
                "memoryGiB": 80,
                "nodeSelector": {"gpu": "a100"},
                "tolerations": [
                    {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}
                ],
                "runtimeClassName": "nvidia",
                "maxGpusPerReplica": 4,
            },
            {"name": "cpu-mock", "resourceName": "none", "memoryGiB": 1},
        ],
        "modelStorage": {
            "artifactEndpoint": "https://s3.internal",
            "credentialsSecret": "artifact-reader",
            "cache": {"type": "emptyDir", "sizeLimit": "200Gi"},
        },
        "defaults": {
            "podSecurityContext": {"runAsNonRoot": False},
            "priorityClassName": "models",
            "extraLabels": {"team": "ml"},
            "extraAnnotations": {"owner": "platform"},
        },
    }
    spec.update(overrides)
    return ClusterProfile.model_validate(
        {
            "apiVersion": "neuronix.io/v1alpha1",
            "kind": "ClusterProfile",
            "metadata": {"name": "rke2-a"},
            "spec": spec,
        }
    )


def vllm_spec(gpus: int = 2, replicas: int = 2) -> WorkloadSpec:
    return VllmRuntimeAdapter().build_workload(
        WorkloadRequest(
            deployment_id="dep_01ABC",
            slug="llama",
            generation=4,
            served_name="llama",
            replicas=replicas,
            resources=ResourceSpec("a100", gpus, shm_size="16Gi"),
            params=VllmParams(),
            model=ModelInfo("ver_1", "chat", "s3://b/models/p/m/1/", "sha256:abc"),
            image=ImageRef("vllm/vllm-openai", "v0.1"),
        )
    )


def mock_spec(
    replicas: int = 1, generation: int = 1, params: MockParams | None = None
) -> WorkloadSpec:
    return MockRuntimeAdapter().build_workload(
        WorkloadRequest(
            deployment_id="dep_01ABC",
            slug="llama",
            generation=generation,
            served_name="llama",
            replicas=replicas,
            resources=ResourceSpec("cpu-mock", 0),
            params=params or MockParams(),
            model=ModelInfo("ver_1", "chat", None),
            image=ImageRef("neuronix", "dev"),
        )
    )


def test_resource_names_are_dns_labels_and_unique_per_deployment() -> None:
    name = resource_name("dep_01M8PGDWJ6F30WEYEBATYGZX3C")
    assert re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", name)
    assert len(name) <= 63
    assert name != resource_name("dep_01M8PGDWJ6F30WEYEBATYGZX3D")


def test_gpu_engine_deployment() -> None:
    r = render_workload(vllm_spec(), REF, profile(), fetcher_image=FETCHER)
    d = r.deployment
    assert (d["apiVersion"], d["kind"]) == ("apps/v1", "Deployment")
    assert d["metadata"]["namespace"] == "models"
    assert d["metadata"]["labels"]["app.kubernetes.io/managed-by"] == "neuronix"
    assert d["metadata"]["labels"]["neuronix.io/deployment-id"] == "dep_01ABC"
    assert d["metadata"]["labels"]["team"] == "ml"  # profile-level labels
    assert d["metadata"]["annotations"] == {"owner": "platform", "neuronix.io/generation": "4"}
    spec = d["spec"]
    assert spec["replicas"] == 2
    assert spec["selector"]["matchLabels"] == selector(REF)
    assert spec["strategy"]["rollingUpdate"] == {"maxSurge": 0, "maxUnavailable": 1}
    template = spec["template"]
    assert template["metadata"]["labels"]["neuronix.io/generation"] == "4"
    pod = template["spec"]
    assert pod["nodeSelector"] == {"gpu": "a100"}
    assert pod["tolerations"] == [
        {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}
    ]
    assert pod["runtimeClassName"] == "nvidia"
    assert pod["imagePullSecrets"] == [{"name": "regcred"}]
    assert pod["priorityClassName"] == "models"
    assert pod["securityContext"] == {"runAsNonRoot": False}
    assert pod["terminationGracePeriodSeconds"] == vllm_spec().termination_grace_seconds

    engine = pod["containers"][0]
    assert engine["image"] == "mirror.example:5000/vllm/vllm-openai:v0.1"  # the mirror applies
    assert engine["resources"]["limits"] == {"nvidia.com/gpu": "2"}
    assert engine["command"] == ["vllm", "serve"]
    assert engine["args"][0] == "/models/ver_1"
    assert engine["ports"] == [{"name": "http", "containerPort": 8000}]
    assert engine["startupProbe"]["httpGet"] == {"path": "/health", "port": "http"}
    assert engine["lifecycle"]["preStop"]["exec"]["command"][0] == "sleep"
    mounts = {m["name"]: m for m in engine["volumeMounts"]}
    assert mounts["model-cache"] == {
        "name": "model-cache",
        "mountPath": "/models/ver_1",
        "readOnly": True,
    }
    assert mounts["shm"]["mountPath"] == "/dev/shm"


def test_model_fetcher_init_container_reads_credentials_from_the_profile_secret() -> None:
    pod = render_workload(vllm_spec(), REF, profile(), fetcher_image=FETCHER).deployment["spec"][
        "template"
    ]["spec"]
    [init] = pod["initContainers"]
    assert init["name"] == "model-fetcher"
    assert init["image"] == "mirror.example:5000/neuronix:1.2.3"
    assert init["args"] == [
        "model-fetch",
        "s3://b/models/p/m/1/",
        "/models",
        "--digest",
        "sha256:abc",
    ]
    env = {e["name"]: e for e in init["env"]}
    assert env["NEURONIX__STORAGE__ENDPOINT_URL"]["value"] == "https://s3.internal"
    assert env["S3_ACCESS_KEY"]["valueFrom"]["secretKeyRef"] == {
        "name": "artifact-reader",
        "key": "S3_ACCESS_KEY",
    }
    assert "value" not in env["S3_SECRET_KEY"]  # secrets are never inlined in the manifest
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes["model-cache"] == {"name": "model-cache", "emptyDir": {"sizeLimit": "200Gi"}}
    assert volumes["shm"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "16Gi"}


def test_host_path_cache_is_per_model_version() -> None:
    p = profile(
        modelStorage={
            "artifactEndpoint": "https://s3.internal",
            "credentialsSecret": "artifact-reader",
            "cache": {"type": "hostPath", "hostPath": "/var/lib/neuronix/cache/"},
        }
    )
    pod = render_workload(vllm_spec(), REF, p, fetcher_image=FETCHER).deployment["spec"][
        "template"
    ]["spec"]
    cache = next(v for v in pod["volumes"] if v["name"] == "model-cache")
    assert cache["hostPath"] == {
        "path": "/var/lib/neuronix/cache/ver_1",
        "type": "DirectoryOrCreate",
    }


def test_cpu_only_mock_workload_has_no_gpu_no_fetcher_no_volumes() -> None:
    r = render_workload(mock_spec(), REF, profile(), fetcher_image=None)
    pod = r.deployment["spec"]["template"]["spec"]
    assert "initContainers" not in pod
    assert "volumes" not in pod
    assert "resources" not in pod["containers"][0]
    assert pod["containers"][0]["args"] == ["mock-runtime"]
    assert "command" not in pod["containers"][0]  # the image entrypoint


@pytest.mark.parametrize(
    ("override", "fetcher", "message"),
    [
        (
            {"modelStorage": {"artifactEndpoint": "https://s3"}},
            FETCHER,
            "credentialsSecret",
        ),
        (
            {
                "modelStorage": {
                    "artifactEndpoint": "https://s3",
                    "credentialsSecret": "x",
                    "cache": {"type": "pvc"},
                }
            },
            FETCHER,
            "pvc",
        ),
        ({}, None, "fetcher"),
    ],
)
def test_unsupported_or_incomplete_profiles_are_invalid_specs(
    override: dict[str, Any], fetcher: ImageRef | None, message: str
) -> None:
    with pytest.raises(ApplyError) as exc:
        render_workload(vllm_spec(), REF, profile(**override), fetcher_image=fetcher)
    assert exc.value.reason is Reason.INVALID_SPEC
    assert message in exc.value.message


def test_an_unknown_gpu_class_is_an_invalid_spec() -> None:
    spec = vllm_spec()
    bad = dataclasses.replace(spec, resources=ResourceSpec("h200", 1))
    with pytest.raises(ApplyError, match="h200"):
        render_workload(bad, REF, profile(), fetcher_image=FETCHER)


def test_service_dns_gets_a_headless_service_and_a_pdb_only_for_replicas() -> None:
    many = render_workload(mock_spec(replicas=3), REF, profile(), fetcher_image=None)
    assert many.service["spec"]["clusterIP"] == "None"
    assert many.service["spec"]["ports"] == [{"name": "http", "port": 8000, "targetPort": "http"}]
    assert many.route is None
    assert many.pdb is not None
    assert many.pdb["spec"]["maxUnavailable"] == 1
    assert render_workload(mock_spec(replicas=1), REF, profile(), fetcher_image=None).pdb is None


def test_ingress_exposure() -> None:
    p = profile(
        exposure={
            "mode": "ingress",
            "baseDomain": "models.example.internal",
            "ingressClassName": "traefik",
            "tls": {"secretName": "wildcard"},
        }
    )
    r = render_workload(mock_spec(), REF, p, fetcher_image=None)
    assert "clusterIP" not in r.service["spec"]  # a normal ClusterIP service behind the ingress
    assert r.route is not None
    assert r.route["kind"] == "Ingress"
    host = f"{r.name}.models.example.internal"
    assert r.route["spec"]["ingressClassName"] == "traefik"
    assert r.route["spec"]["rules"][0]["host"] == host
    assert r.route["spec"]["tls"] == [{"hosts": [host], "secretName": "wildcard"}]


def test_gateway_api_exposure() -> None:
    p = profile(
        exposure={
            "mode": "gateway-api",
            "baseDomain": "m.example",
            "gatewayRef": {"name": "shared", "namespace": "gw"},
        }
    )
    r = render_workload(mock_spec(), REF, p, fetcher_image=None)
    assert r.route is not None
    assert (r.route["apiVersion"], r.route["kind"]) == (
        "gateway.networking.k8s.io/v1",
        "HTTPRoute",
    )
    assert r.route["spec"]["parentRefs"] == [{"name": "shared", "namespace": "gw"}]
    assert r.route["spec"]["rules"][0]["backendRefs"] == [{"name": r.name, "port": 8000}]


def test_rendering_is_deterministic() -> None:
    a = render_workload(vllm_spec(), REF, profile(), fetcher_image=FETCHER)
    b = render_workload(vllm_spec(), REF, profile(), fetcher_image=FETCHER)
    assert a == b
