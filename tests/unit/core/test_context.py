import json

import structlog

from neuronix.core.context import current_request_id, request_context
from neuronix.core.logging import configure_logging, get_logger


def test_request_context_binds_and_resets() -> None:
    assert current_request_id() is None
    with request_context("req_1", principal_id="prn_1") as ctx:
        assert ctx.request_id == "req_1"
        assert current_request_id() == "req_1"
        assert structlog.contextvars.get_contextvars()["request_id"] == "req_1"
    assert current_request_id() is None
    assert "request_id" not in structlog.contextvars.get_contextvars()


def test_json_logs_carry_service_and_request_id(capsys) -> None:  # type: ignore[no-untyped-def]
    configure_logging(level="INFO", fmt="json", service="unit-test")
    with request_context("req_abc"):
        get_logger("t").info("hello", answer=42)
    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert line["event"] == "hello"
    assert line["service"] == "unit-test"
    assert line["request_id"] == "req_abc"
    assert line["answer"] == 42
    assert line["level"] == "info"
