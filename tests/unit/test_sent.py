"""M-42: JSON bytes and the sizes `core.sent` computes are what `json` would produce."""

import json

import pytest
from hypothesis import HealthCheck, given
from hypothesis import settings as hypothesis_settings
from hypothesis import strategies as st

from spendgate.core import json_bytes
from spendgate.core.heuristic import heuristic_tokens
from spendgate.core.json_bytes import ascii_json, compact_json, pieces
from spendgate.core.text_count import Counter, Text

_CHARS = st.sampled_from([*'aé\x7f漢😀"\\\n\x01\x1f u0,', "\ud83d", "\ude00", "\\ud83d", "\\u0001"])
_TEXT = st.lists(_CHARS, max_size=30).map("".join)
_LEAVES = st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text() | _TEXT
_JSON = st.recursive(
    _LEAVES, lambda v: st.lists(v) | st.dictionaries(st.text() | _TEXT, v), max_leaves=30
)
WINDOWS = st.sampled_from([1, 2, 3, 5, 6, 7, 11, 64, 65536])
_fast = hypothesis_settings(
    deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)


def _escaped(value: object) -> bytes:
    """The whole-string form: UTF-8, a surrogate pair joined, a lone one as its escape."""
    text = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    joined = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")
    return joined.encode("utf-8", "backslashreplace")


@given(_JSON)
def test_m42_the_widest_rendering_is_computed_exactly_and_never_built(value: object) -> None:
    part = Text(Counter())
    part.add_json(value)
    assert part.bound == len(json.dumps(value, indent=2, ensure_ascii=True))
    assert part.tokens == heuristic_tokens(_escaped(value).decode())


@_fast
@given(value=_JSON, window=WINDOWS)
def test_m42_json_written_in_windows_is_the_json_written_whole(
    value: object, window: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(json_bytes, "WINDOW", window)
    assert compact_json(value) == _escaped(value)


@_fast
@given(value=_JSON, window=WINDOWS)
def test_m42_json_counted_in_windows_counts_as_the_json_counted_whole(
    value: object, window: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = _escaped(value).decode()
    monkeypatch.setattr(json_bytes, "WINDOW", window)
    found = list(pieces(ascii_json(value)))
    assert "".join(found) == whole
    assert sum(map(heuristic_tokens, found)) == heuristic_tokens(whole)


@pytest.mark.parametrize("window", range(1, 40))
def test_m42_a_run_of_spaces_is_never_cut(window: int, monkeypatch: pytest.MonkeyPatch) -> None:
    text = "ab" + " " * 9 + "cd" + " " * 6 + "!"
    monkeypatch.setattr(json_bytes, "WINDOW", window)
    found = list(pieces(ascii_json(text)))
    assert "".join(found) == f'"{text}"'
    assert sum(map(heuristic_tokens, found)) == heuristic_tokens(f'"{text}"')


def test_m42_numbers_that_are_not_json_raise_only_where_they_would_be_sent() -> None:
    assert ascii_json(float("nan")) == "NaN"
    for bad in (float("nan"), float("inf"), -float("inf")):
        with pytest.raises(ValueError, match="not JSON compliant"):
            compact_json(bad, allow_nan=False)
