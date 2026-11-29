import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from neuronix.clusters.profile import (
    ClusterProfile,
    ClusterProfileError,
    load_profile,
    load_profiles,
    profile_hash,
    profile_json_schema,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
CLUSTER_FILES = sorted((REPO_ROOT / "configs" / "clusters").rglob("*.yaml"))


def minimal_k8s() -> dict[str, Any]:
    return {
        "apiVersion": "neuronix.io/v1alpha1",
        "kind": "ClusterProfile",
        "metadata": {"name": "c1"},
        "spec": {
            "adapter": "kubernetes",
            "environment": "test",
            "access": {"mode": "in-cluster"},
            "namespaces": {"workloads": "models"},
            "modelStorage": {"artifactEndpoint": "http://s3.test"},
            "gpuClasses": [{"name": "g1", "resourceName": "vendor.test/gpu", "memoryGiB": 24}],
        },
    }


def write(tmp_path: Path, doc: dict[str, Any], name: str = "p.yaml") -> Path:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return path


def invalid(doc: dict[str, Any], tmp_path: Path) -> str:
    with pytest.raises(ClusterProfileError) as info:
        load_profile(write(tmp_path, doc))
    return info.value.message


def test_minimal_profile_loads_with_defaults(tmp_path: Path) -> None:
    p = load_profile(write(tmp_path, minimal_k8s()))
    assert p.name == "c1"
    assert p.spec.exposure.mode == "service-dns"
    assert p.spec.model_storage is not None
    assert p.spec.model_storage.cache.type == "emptyDir"
    gpu = p.gpu_class("g1")
    assert gpu is not None
    assert gpu.memory_gib == 24
    assert gpu.max_gpus_per_replica == 1
    assert p.gpu_class("nope") is None


@pytest.mark.parametrize("path", CLUSTER_FILES, ids=lambda p: p.name)
def test_every_shipped_profile_is_valid(path: Path) -> None:
    assert load_profile(path).spec.adapter in {"kubernetes", "docker", "fake"}


def test_kubernetes_requires_access_namespaces_storage(tmp_path: Path) -> None:
    doc = minimal_k8s()
    del doc["spec"]["access"], doc["spec"]["modelStorage"]
    assert "requires: access, modelStorage" in invalid(doc, tmp_path)


def test_non_in_cluster_access_requires_credentials(tmp_path: Path) -> None:
    doc = minimal_k8s()
    doc["spec"]["access"] = {"mode": "kubeconfig"}
    assert "credentialsRef is required" in invalid(doc, tmp_path)


def test_credentials_must_be_a_reference_not_a_value(tmp_path: Path) -> None:
    doc = minimal_k8s()
    doc["spec"]["access"] = {"mode": "token", "credentialsRef": "eyJhbGciOi.raw.token"}
    assert "credentialsRef" in invalid(doc, tmp_path)


@pytest.mark.parametrize(
    ("exposure", "expected"),
    [
        ({"mode": "ingress"}, "baseDomain is required"),
        ({"mode": "gateway-api", "baseDomain": "x.test"}, "gatewayRef is required"),
    ],
)
def test_exposure_requirements(tmp_path: Path, exposure: dict[str, Any], expected: str) -> None:
    doc = minimal_k8s()
    doc["spec"]["exposure"] = exposure
    assert expected in invalid(doc, tmp_path)


def test_remote_exposure_valid(tmp_path: Path) -> None:
    doc = minimal_k8s()
    doc["spec"]["exposure"] = {
        "mode": "gateway-api",
        "baseDomain": "m.test",
        "gatewayRef": {"name": "gw", "namespace": "gws"},
        "upstreamAuth": {"tokenRef": "k8s-secret://ns/up#token"},
    }
    assert load_profile(write(tmp_path, doc)).spec.exposure.gateway_ref is not None


def test_docker_adapter_rejects_remote_exposure(tmp_path: Path) -> None:
    doc = {
        "apiVersion": "neuronix.io/v1alpha1",
        "kind": "ClusterProfile",
        "metadata": {"name": "d"},
        "spec": {
            "adapter": "docker",
            "environment": "dev",
            "exposure": {"mode": "ingress", "baseDomain": "x"},
        },
    }
    assert "only supports" in invalid(doc, tmp_path)


def test_duplicate_gpu_class_names(tmp_path: Path) -> None:
    doc = minimal_k8s()
    doc["spec"]["gpuClasses"].append(copy.deepcopy(doc["spec"]["gpuClasses"][0]))
    assert "duplicate gpuClasses" in invalid(doc, tmp_path)


def test_hostpath_cache_requires_path(tmp_path: Path) -> None:
    doc = minimal_k8s()
    doc["spec"]["modelStorage"]["cache"] = {"type": "hostPath"}
    assert "hostPath is required" in invalid(doc, tmp_path)


def _unknown_field(d: dict[str, Any]) -> None:
    d["spec"]["unknownField"] = 1


def _bad_name(d: dict[str, Any]) -> None:
    d["metadata"]["name"] = "Bad_Name"


def _bad_api_version(d: dict[str, Any]) -> None:
    d["apiVersion"] = "v2"


def _zero_memory(d: dict[str, Any]) -> None:
    d["spec"]["gpuClasses"][0]["memoryGiB"] = 0


def _bad_quantity(d: dict[str, Any]) -> None:
    d["spec"]["modelStorage"]["cache"] = {"sizeLimit": "lots"}


@pytest.mark.parametrize(
    ("mutate", "fragment"),
    [
        (_unknown_field, "unknownField"),
        (_bad_name, "metadata.name"),
        (_bad_api_version, "apiVersion"),
        (_zero_memory, "memoryGiB"),
        (_bad_quantity, "sizeLimit"),
    ],
)
def test_schema_violations_name_the_offending_field(
    tmp_path: Path, mutate: Callable[[dict[str, Any]], None], fragment: str
) -> None:
    doc = minimal_k8s()
    mutate(doc)
    assert fragment in invalid(doc, tmp_path)


def test_bad_yaml_and_non_mapping(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("a: [unclosed", encoding="utf-8")
    with pytest.raises(ClusterProfileError, match="invalid YAML"):
        load_profile(bad)
    lst = tmp_path / "list.yaml"
    lst.write_text("- 1\n- 2\n", encoding="utf-8")
    with pytest.raises(ClusterProfileError, match="mapping"):
        load_profile(lst)
    with pytest.raises(ClusterProfileError, match="Cannot read"):
        load_profile(tmp_path / "absent.yaml")


def test_load_profiles_enforces_unique_names(tmp_path: Path) -> None:
    a, b = minimal_k8s(), minimal_k8s()
    write(tmp_path, a, "a.yaml")
    write(tmp_path, b, "b.yaml")
    with pytest.raises(ClusterProfileError, match="Duplicate"):
        load_profiles(directory=tmp_path)
    b["metadata"]["name"] = "c2"
    write(tmp_path, b, "b.yaml")
    assert [p.name for p in load_profiles(directory=tmp_path)] == ["c1", "c2"]


def test_load_profiles_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(ClusterProfileError, match="not found"):
        load_profiles(directory=tmp_path / "nope")


def test_hash_is_stable_and_detects_change(tmp_path: Path) -> None:
    doc = minimal_k8s()
    p1 = load_profile(write(tmp_path, doc))
    assert profile_hash(p1) == profile_hash(ClusterProfile.model_validate(doc))
    doc["spec"]["limits"] = {"maxReplicasPerDeployment": 3}
    assert profile_hash(load_profile(write(tmp_path, doc))) != profile_hash(p1)


def test_snapshot_uses_wire_names_and_has_no_secret_values(tmp_path: Path) -> None:
    doc = minimal_k8s()
    doc["spec"]["access"] = {"mode": "kubeconfig", "credentialsRef": "env://KUBECONFIG_B64"}
    snap = load_profile(write(tmp_path, doc)).snapshot()
    assert snap["apiVersion"] == "neuronix.io/v1alpha1"
    assert snap["spec"]["gpuClasses"][0]["memoryGiB"] == 24
    assert snap["spec"]["access"]["credentialsRef"] == "env://KUBECONFIG_B64"


def test_committed_json_schema_is_up_to_date() -> None:
    """Run `make schema` after changing the model."""
    committed = json.loads((REPO_ROOT / "configs/clusters/schema.json").read_text("utf-8"))
    assert committed == profile_json_schema()
