"""Registry of runtime adapters, keyed by engine name."""

from neuronix.core.errors import InvalidRequestError
from neuronix.runtimes.mock.adapter import MockRuntimeAdapter
from neuronix.runtimes.ports import RuntimeAdapter
from neuronix.runtimes.vllm.adapter import VllmRuntimeAdapter


class RuntimeRegistry:
    def __init__(self, adapters: list[RuntimeAdapter] | None = None) -> None:
        defaults: list[RuntimeAdapter] = [MockRuntimeAdapter(), VllmRuntimeAdapter()]
        items = adapters if adapters is not None else defaults
        self._by_engine = {a.engine: a for a in items}

    def get(self, engine: str) -> RuntimeAdapter:
        try:
            return self._by_engine[engine]
        except KeyError:
            known = ", ".join(sorted(self._by_engine))
            raise InvalidRequestError(f"unknown engine {engine!r}; available: {known}") from None

    def engines(self) -> list[RuntimeAdapter]:
        return [self._by_engine[k] for k in sorted(self._by_engine)]
