import re

import pytest

from neuronix.core.ids import new_id, new_request_id, new_ulid

ULID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")


def test_ulid_shape_and_determinism() -> None:
    value = new_ulid(now_ms=0, randomness=bytes(10))
    assert value == "0" * 26
    assert ULID.match(new_ulid())


def test_ulids_sort_by_time() -> None:
    earlier = new_ulid(now_ms=1_000, randomness=b"\xff" * 10)
    later = new_ulid(now_ms=1_001, randomness=bytes(10))
    assert earlier < later


def test_new_id_has_prefix() -> None:
    assert re.match(r"^prj_[0-9A-Z]{26}$", new_id("prj"))
    assert new_request_id().startswith("req_")


@pytest.mark.parametrize("bad", ["", "P", "toolongprefix", "pr1", "PRJ"])
def test_new_id_rejects_bad_prefix(bad: str) -> None:
    with pytest.raises(ValueError, match="prefix"):
        new_id(bad)


def test_ulid_validates_inputs() -> None:
    with pytest.raises(ValueError, match="10 bytes"):
        new_ulid(randomness=b"short")
    with pytest.raises(ValueError, match="range"):
        new_ulid(now_ms=1 << 48)


def test_ids_are_monotonic_even_within_one_millisecond() -> None:
    ids = [new_ulid() for _ in range(5000)]  # far more than fit in distinct milliseconds
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)
