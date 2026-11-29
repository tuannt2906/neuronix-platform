import ipaddress
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from neuronix.config.settings import Settings, load_settings
from neuronix.core.errors import ConfigurationError

REPO_ROOT = Path(__file__).resolve().parents[3]
ALLOWED_DEFAULT_HOSTS = {"localhost", "127.0.0.1"}


def write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


@pytest.fixture
def configs_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("NEURONIX_CONFIGS_DIR", str(tmp_path))
    return tmp_path


def test_defaults_are_safe_and_local() -> None:
    s = Settings()
    assert s.env == "development"
    assert s.api.host == "127.0.0.1"
    assert s.database.dsn_ref == "env://NEURONIX_DATABASE_URL"


def test_defaults_contain_no_foreign_hosts_or_ips() -> None:
    """ADR-0010 / spec 2.2: defaults may only point at localhost."""
    dumped = Settings().model_dump_json()
    for ip in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", dumped):
        assert str(ipaddress.ip_address(ip)) in ALLOWED_DEFAULT_HOSTS, ip
    for host in re.findall(r"://([A-Za-z0-9.-]+)", dumped):
        assert host in ALLOWED_DEFAULT_HOSTS or host.startswith("NEURONIX"), host


def test_layering_precedence(configs_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_yaml(configs_dir / "base.yaml", {"api": {"port": 9001}, "worker": {"job_batch_size": 7}})
    extra = write_yaml(configs_dir / "extra.yaml", {"api": {"port": 9002}})
    monkeypatch.setenv("NEURONIX_CONFIG_FILE", str(extra))

    s = load_settings()
    assert s.api.port == 9002  # extra file beats base
    assert s.worker.job_batch_size == 7  # base still applies where not overridden

    monkeypatch.setenv("NEURONIX__API__PORT", "9003")
    assert load_settings().api.port == 9003  # env beats files

    assert load_settings(api={"port": 9004}).api.port == 9004  # kwargs beat env


def test_file_suffix_variable_beats_plain_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = tmp_path / "dsn"
    secret.write_text("env://FROM_FILE\n", encoding="utf-8")
    monkeypatch.setenv("NEURONIX__DATABASE__DSN_REF", "env://FROM_ENV")
    monkeypatch.setenv("NEURONIX__DATABASE__DSN_REF_FILE", str(secret))
    assert load_settings().database.dsn_ref == "env://FROM_FILE"


def test_unreadable_file_suffix_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEURONIX__DATABASE__DSN_REF_FILE", "/definitely/not/here")
    with pytest.raises(ConfigurationError, match="Cannot read"):
        load_settings()


def test_missing_explicit_config_file_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEURONIX_CONFIG_FILE", "/definitely/not/here.yaml")
    with pytest.raises(ConfigurationError, match="missing file"):
        load_settings()


def test_unknown_key_is_rejected(configs_dir: Path) -> None:
    write_yaml(configs_dir / "base.yaml", {"database": {"dsn": "typo"}})
    with pytest.raises(ValidationError):
        load_settings()


@pytest.mark.parametrize(
    "name",
    [
        "NEURONIX__DATABSE__POOL_SIZE",  # typo in the section
        "NEURONIX__DATABASE__POOLSIZE",  # typo in the key
        "NEURONIX__NOPE",
        "NEURONIX__DATABASE__NOPE_FILE",
    ],
)
def test_misspelled_environment_variable_is_an_error_not_silently_ignored(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(name, "5")
    with pytest.raises(ConfigurationError, match=name):
        load_settings()


def test_valid_environment_variables_and_unrelated_ones_are_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NEURONIX__DATABASE__POOL_SIZE", "7")
    monkeypatch.setenv("NEURONIX__WORKER", '{"job_batch_size": 3}')  # whole section as JSON
    monkeypatch.setenv("NEURONIX_DATABASE_URL", "postgresql+asyncpg://x")  # single underscore
    monkeypatch.setenv("NEURONIX_CONFIG_FILE", "")
    s = load_settings()
    assert s.database.pool_size == 7
    assert s.worker.job_batch_size == 3


def test_secret_fields_must_be_references() -> None:
    with pytest.raises(ValidationError):
        load_settings(database={"dsn_ref": "postgresql://user:pw@host/db"})


@pytest.mark.parametrize("port", [0, 65536])
def test_port_bounds(port: int) -> None:
    with pytest.raises(ValidationError):
        load_settings(api={"port": port})


@pytest.mark.parametrize("name", sorted(p.name for p in (REPO_ROOT / "configs").glob("*.yaml")))
def test_every_shipped_config_file_is_valid(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Typos in configs/*.yaml (including the *.example.yaml templates) fail CI."""
    monkeypatch.setenv("NEURONIX_CONFIGS_DIR", str(REPO_ROOT / "configs"))
    monkeypatch.setenv("NEURONIX_CONFIG_FILE", str(REPO_ROOT / "configs" / name))
    load_settings()


SECRET_KEY_NAMES = {
    "password",
    "passwd",
    "secret",
    "token",
    "apikey",
    "api_key",
    "accesskey",
    "secretkey",
    "secret_key",
    "privatekey",
    "private_key",
}


def _walk(node: Any) -> list[tuple[str, Any]]:
    found: list[tuple[str, Any]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            found.append((str(key), value))
            found.extend(_walk(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(_walk(item))
    return found


def test_shipped_configs_hold_no_secret_values() -> None:
    """Credentials are references (`*Ref` / `*_ref` fields), never inline values."""
    for path in (REPO_ROOT / "configs").rglob("*.yaml"):
        for key, value in _walk(yaml.safe_load(path.read_text(encoding="utf-8"))):
            if key.lower() in SECRET_KEY_NAMES and value not in (None, "", {}):
                pytest.fail(f"possible inline secret in {path}: {key}")
