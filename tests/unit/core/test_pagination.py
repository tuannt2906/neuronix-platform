import pytest
from pydantic import ValidationError

from neuronix.core.errors import InvalidRequestError
from neuronix.core.pagination import PageParams, decode_cursor, encode_cursor


def test_cursor_round_trip() -> None:
    values = {"id": "mdl_1", "n": 3}
    assert decode_cursor(encode_cursor(values)) == values


@pytest.mark.parametrize("bad", ["!!!", "bm90LWpzb24", "WzEsMl0"])  # junk, not-json, json list
def test_bad_cursor_is_invalid_request(bad: str) -> None:
    with pytest.raises(InvalidRequestError):
        decode_cursor(bad)


def test_page_params_bounds() -> None:
    assert PageParams().limit == 50
    with pytest.raises(ValidationError):
        PageParams(limit=0)
    with pytest.raises(ValidationError):
        PageParams(limit=201)
