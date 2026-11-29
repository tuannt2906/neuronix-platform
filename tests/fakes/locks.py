"""Scriptable ``LeaseLock`` for leader-election tests."""


class FakeLock:
    def __init__(self, *, acquirable: list[bool | Exception] | None = None) -> None:
        """``acquirable`` scripts try_acquire(): True/False, or an Exception instance to raise."""
        self._acquire_results = list(acquirable) if acquirable else []
        self.held = False
        self.held_checks: list[bool] = []  # scripted results for still_held(); default True
        self.acquire_calls = 0
        self.release_calls = 0

    async def try_acquire(self) -> bool:
        self.acquire_calls += 1
        result = self._acquire_results.pop(0) if self._acquire_results else True
        if isinstance(result, Exception):
            raise result
        self.held = result
        return result

    async def still_held(self) -> bool:
        return self.held_checks.pop(0) if self.held_checks else True

    async def release(self) -> None:
        self.release_calls += 1
        self.held = False
