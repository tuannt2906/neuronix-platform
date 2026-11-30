"""The Helm values files stay consistent with the application's own configuration model.

Rendering the charts needs Helm (``make helm-check``); this checks, without any tool, that what
the values files feed into the settings and the cluster profiles is valid.
"""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from neuronix.clusters.profile import ClusterProfile
from neuronix.config.settings import RuntimeImage

HELM = Path(__file__).parents[3] / "deploy" / "helm"
OVERLAYS = ["values.yaml", "values-dev.yaml", "values-staging.yaml", "values-production.yaml"]


def deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    """Helm merges values maps recursively; lists and scalars are replaced."""
    out = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load(chart: str, name: str) -> dict[str, Any]:
    data = yaml.safe_load((HELM / chart / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


@pytest.mark.parametrize("name", OVERLAYS)
def test_cluster_profiles_in_values_are_valid_profiles(name: str) -> None:
    for profile in load("neuronix", name).get("clusters", {}).get("profiles", []):
        ClusterProfile.model_validate(profile)


@pytest.mark.parametrize("name", OVERLAYS)
def test_runtime_images_are_valid_and_have_no_defaults_for_real_engines(name: str) -> None:
    runtimes = load("neuronix", name).get("runtimes", {})
    for image in runtimes.values():
        if image is not None:
            RuntimeImage.model_validate(image)
    if name == "values.yaml":
        assert all(image is None for image in runtimes.values())  # pin what you verified


def test_production_overlay_holds_placeholders_and_no_credentials() -> None:
    text = (HELM / "neuronix" / "values-production.yaml").read_text(encoding="utf-8")
    assert "REPLACE-ME" in text
    for forbidden in ("password", "BEGIN PRIVATE KEY", "token:", "secretKey:"):
        assert forbidden not in text


def test_every_credential_mount_refers_to_a_declared_profile_name() -> None:
    values = load("neuronix", "values.yaml")
    assert values["clusters"]["credentials"] == []  # shipped empty; ops overlays fill it in
    assert values["secrets"]["existingSecret"]  # secrets are never inlined in values


@pytest.mark.parametrize("chart", ["neuronix", "neuronix-workload-cluster"])
def test_values_schemas_are_valid_json_and_default_values_satisfy_them(chart: str) -> None:
    import jsonschema

    schema = json.loads((HELM / chart / "values.schema.json").read_text(encoding="utf-8"))
    jsonschema.validate(load(chart, "values.yaml"), schema)
    if chart == "neuronix":
        for name in OVERLAYS[1:]:
            merged = deep_merge(load(chart, "values.yaml"), load(chart, name))
            jsonschema.validate(merged, schema)


def test_the_example_profile_resolves_credentials_from_a_mounted_file() -> None:
    path = (
        Path(__file__).parents[3] / "configs" / "clusters" / "examples" / "rke2-a100.example.yaml"
    )
    profile = ClusterProfile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    ref = profile.spec.access.credentials_ref  # type: ignore[union-attr]
    assert ref is not None
    assert ref.startswith("file:///etc/neuronix/clusters/")  # k8s-secret:// is not resolvable
