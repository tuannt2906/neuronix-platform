"""Dashboards and alert rules only reference metrics the code really exports.

Prometheus syntax is checked with promtool (``make observability-check``); this catches the other
failure: a dashboard or alert built on a metric that was renamed or never existed. Metrics owned by
other systems (DCGM, the engines) cannot be checked here and are listed in the server checklist.
"""

import functools
import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).parents[3]
OBS = ROOT / "deploy" / "observability"
SRC = ROOT / "src" / "neuronix"


@functools.cache
def defined_metrics() -> set[str]:
    """Every ``neuronix_*`` metric name that appears as a literal in the source."""
    names: set[str] = set()
    for path in SRC.rglob("*.py"):
        names |= set(re.findall(r'"(neuronix_[a-z0-9_]+)"', path.read_text(encoding="utf-8")))
    # context variables and similar literals are not metrics; only keep ones used by prometheus
    return {n for n in names if not n.startswith(("neuronix_request_context",))}


def rule_files() -> list[Path]:
    return sorted((OBS / "prometheus" / "rules").glob("*.yml"))


def dashboards() -> list[Path]:
    return sorted((OBS / "grafana" / "dashboards").glob("*.json"))


def expressions() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for path in rule_files():
        for group in yaml.safe_load(path.read_text(encoding="utf-8"))["groups"]:
            for rule in group["rules"]:
                out.append((f"{path.name}:{rule.get('alert') or rule['record']}", rule["expr"]))
    for path in dashboards():
        for panel in json.loads(path.read_text(encoding="utf-8"))["panels"]:
            for target in panel["targets"]:
                out.append((f"{path.name}:{panel['title']}", target["expr"]))
    return out


def recorded_names() -> set[str]:
    names: set[str] = set()
    for path in rule_files():
        for group in yaml.safe_load(path.read_text(encoding="utf-8"))["groups"]:
            names |= {r["record"] for r in group["rules"] if "record" in r}
    return names


@pytest.mark.parametrize(("where", "expr"), expressions())
def test_every_referenced_neuronix_metric_exists_in_code(where: str, expr: str) -> None:
    known = defined_metrics()
    recorded = recorded_names()
    for token in re.findall(r"\b(neuronix[_:][a-z0-9_:]+)", expr):
        if token in recorded:
            continue
        base = re.sub(r"_(bucket|sum|count)$", "", token)
        assert base in known, f"{where} uses {token}, which no code exports"


def test_the_code_exports_what_the_dashboards_assume() -> None:
    known = defined_metrics()
    for expected in (
        "neuronix_requests_total",
        "neuronix_ttft_seconds",
        "neuronix_tpot_seconds",
        "neuronix_tokens_total",
        "neuronix_deployments",
        "neuronix_cluster_up",
        "neuronix_worker_is_leader",
        "neuronix_quota_rejections_total",
    ):
        assert expected in known


def test_alert_rules_have_severity_and_a_summary() -> None:
    for path in rule_files():
        for group in yaml.safe_load(path.read_text(encoding="utf-8"))["groups"]:
            for rule in group["rules"]:
                if "alert" in rule:
                    assert rule["labels"]["severity"] in {"page", "warn", "info"}, rule["alert"]
                    assert rule["annotations"]["summary"], rule["alert"]
                    assert rule.get("for"), f"{rule['alert']} needs a for: to avoid flapping"


@pytest.mark.parametrize("path", dashboards(), ids=lambda p: p.name)
def test_dashboards_are_well_formed(path: Path) -> None:
    board: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    assert board["uid"].startswith("neuronix-")
    ids = [p["id"] for p in board["panels"]]
    assert len(ids) == len(set(ids))
    for panel in board["panels"]:
        assert panel["targets"], panel["title"]
        assert panel["datasource"]["uid"] == "${datasource}"
        grid = panel["gridPos"]
        assert grid["x"] >= 0, panel["title"]
        assert grid["x"] + grid["w"] <= 24, panel["title"]
    variables = {v["name"] for v in board["templating"]["list"]}
    assert "datasource" in variables


def test_dashboard_uids_are_unique_and_provisioned() -> None:
    uids = [json.loads(p.read_text(encoding="utf-8"))["uid"] for p in dashboards()]
    assert len(uids) == len(set(uids))
    provisioning = yaml.safe_load(
        (OBS / "grafana" / "provisioning" / "dashboards" / "neuronix.yml").read_text(
            encoding="utf-8"
        )
    )
    assert provisioning["providers"][0]["options"]["path"] == "/var/lib/grafana/dashboards"
    datasource = yaml.safe_load(
        (OBS / "grafana" / "provisioning" / "datasources" / "prometheus.yml").read_text(
            encoding="utf-8"
        )
    )
    assert datasource["datasources"][0]["uid"] == "prometheus"
