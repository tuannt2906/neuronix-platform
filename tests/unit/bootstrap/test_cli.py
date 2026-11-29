import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from neuronix import __version__
from neuronix.bootstrap.cli import app

runner = CliRunner()
REPO_ROOT = Path(__file__).resolve().parents[3]


def test_version() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == __version__


def test_help_lists_roles() -> None:
    out = runner.invoke(app, ["--help"]).stdout
    for command in ("api", "gateway", "worker", "db", "clusters", "config"):
        assert command in out


def test_clusters_validate_ok_and_fail(tmp_path: Path) -> None:
    good = REPO_ROOT / "configs/clusters/local-docker.yaml"
    bad = tmp_path / "bad.yaml"
    bad.write_text("apiVersion: nope\n", encoding="utf-8")

    ok = runner.invoke(app, ["clusters", "validate", str(good)])
    assert ok.exit_code == 0
    assert "OK" in ok.stdout
    assert "local-docker" in ok.stdout

    failed = runner.invoke(app, ["clusters", "validate", str(good), str(bad)])
    assert failed.exit_code == 1
    assert "FAIL" in failed.output


def test_clusters_schema_stdout_and_check(tmp_path: Path) -> None:
    out = runner.invoke(app, ["clusters", "schema"])
    assert out.exit_code == 0
    assert json.loads(out.stdout)["title"] == "ClusterProfile"

    target = tmp_path / "schema.json"
    assert runner.invoke(app, ["clusters", "schema", "--output", str(target)]).exit_code == 0
    check = ["clusters", "schema", "--output", str(target), "--check"]
    assert runner.invoke(app, check).exit_code == 0
    target.write_text("{}", encoding="utf-8")
    assert runner.invoke(app, check).exit_code == 1


def test_config_show_prints_references_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEURONIX_DATABASE_URL", "postgresql+asyncpg://u:SUPERSECRET@h/db")
    result = runner.invoke(app, ["config", "show"])
    assert result.exit_code == 0
    assert "env://NEURONIX_DATABASE_URL" in result.stdout
    assert "SUPERSECRET" not in result.stdout


def test_invalid_settings_exit_code_2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEURONIX__API__PORT", "70000")
    result = runner.invoke(app, ["config", "show"])
    assert result.exit_code == 2
    assert "api.port" in result.output


def test_db_upgrade_without_dsn_fails_cleanly() -> None:
    result = runner.invoke(app, ["db", "upgrade"])
    assert result.exit_code == 1
    assert "NEURONIX_DATABASE_URL" in result.output
    assert "Traceback" not in result.output
