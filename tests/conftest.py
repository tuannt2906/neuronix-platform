import pytest


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """No NEURONIX* variable from the developer's shell may leak into a test."""
    import os

    for key in list(os.environ):
        if key.upper().startswith("NEURONIX"):
            monkeypatch.delenv(key)
