from datetime import UTC, datetime, timedelta

import pytest

from neuronix.core.clock import FrozenClock, SystemClock


def test_frozen_clock_advances() -> None:
    clock = FrozenClock(datetime(2026, 5, 1, tzinfo=UTC))
    clock.advance(90)
    assert clock.now() == datetime(2026, 5, 1, 0, 1, 30, tzinfo=UTC)


def test_frozen_clock_requires_timezone() -> None:
    with pytest.raises(ValueError, match="timezone"):
        FrozenClock(datetime(2026, 1, 1))


def test_system_clock_is_utc_and_current() -> None:
    now = SystemClock().now()
    assert now.tzinfo is UTC
    assert abs(datetime.now(UTC) - now) < timedelta(seconds=5)
