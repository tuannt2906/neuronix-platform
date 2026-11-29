from neuronix.core.errors import (
    ConflictError,
    NotFoundError,
    PlatformError,
    RateLimitedError,
)


def test_defaults_and_status() -> None:
    err = NotFoundError()
    assert (err.code, err.http_status, err.message) == ("not_found", 404, "Resource not found")


def test_custom_message_details_and_code_override() -> None:
    err = ConflictError("version in use", details={"deployment": "dep_1"}, code="version_in_use")
    assert err.code == "version_in_use"
    assert err.details == {"deployment": "dep_1"}
    assert str(err) == "version in use"
    assert ConflictError.code == "conflict"  # override is per instance, class untouched


def test_hierarchy() -> None:
    assert issubclass(RateLimitedError, PlatformError)
    assert RateLimitedError.http_status == 429
