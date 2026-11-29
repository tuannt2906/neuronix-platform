import pytest
from hypothesis import given
from hypothesis import strategies as st

from neuronix.workers.domain import backoff_seconds


def test_exponential_then_capped() -> None:
    values = [backoff_seconds(n, base=5, cap=60) for n in range(1, 7)]
    assert values == [5, 10, 20, 40, 60, 60]


def test_rejects_zero_attempts() -> None:
    with pytest.raises(ValueError, match="attempts"):
        backoff_seconds(0, base=1, cap=10)


@given(attempts=st.integers(min_value=1, max_value=10_000))
def test_never_exceeds_cap_or_overflows(attempts: int) -> None:
    assert 0 < backoff_seconds(attempts, base=5.0, cap=300.0) <= 300.0
