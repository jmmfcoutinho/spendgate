"""The `cache_control` marker, as the Anthropic adapter and chat completions both accept it.

Anthropic bills a cache write above the input price, and the hold prices the whole prompt at the
dearest input meter, `cache_write_per_mtok` included (M-27, M-51). Only the one documented shape is
accepted: `{"type": "ephemeral"}` with an optional `ttl` of `5m` or `1h`. One copy, because adapters
may not import each other.
"""

from collections.abc import Mapping

from spendgate.providers.port import CleanRequest, Json, Untranslatable

_KEYS = frozenset({"type", "ttl"})
_TTLS = ("5m", "1h")
# Why a 1-hour mark is refused, after "<path> asks for a 1-hour cache write, ".
ONE_HOUR_PRICE = (
    "which this model's catalog entry does not price: it needs cache_write_1h_per_mtok, or "
    "cache_write_per_mtok of at least twice the input price"
)


def check_cache_control(value: Json, path: str) -> None:
    """Raises `Untranslatable`, naming `path` or the field under it, for any other shape."""
    if not isinstance(value, Mapping):
        raise Untranslatable(f"{path} must be an object", path)
    for key in value:
        if key not in _KEYS:
            raise Untranslatable(f"{path}.{key} is not supported", f"{path}.{key}")
    if value.get("type") != "ephemeral" or value.get("ttl", "5m") not in _TTLS:
        raise Untranslatable(f"{path} must be ephemeral with ttl 5m or 1h", path)


def one_hour_mark(value: Json, path: str = "") -> str | None:
    """The path of the first `cache_control` that asks for a 1-hour write, anywhere in a body."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            here = f"{path}.{key}" if path else str(key)
            if key == "cache_control" and isinstance(item, Mapping) and item.get("ttl") == "1h":
                return here
            if (found := one_hour_mark(item, here)) is not None:
                return found
    elif isinstance(value, list):
        for i, item in enumerate(value):
            if (found := one_hour_mark(item, f"{path}[{i}]")) is not None:
                return found
    return None


def check_one_hour(req: CleanRequest) -> None:
    """Raises `Untranslatable` for a 1-hour cache mark the route's entry does not price: Anthropic
    bills a 1-hour write at twice the input price, so the entry needs `cache_write_1h_per_mtok` or
    a `cache_write_per_mtok` of at least that (`CleanRequest.cache_write_one_hour`, M-51, M-54)."""
    if not req.cache_write_one_hour and (path := one_hour_mark(req.body)) is not None:
        raise Untranslatable(f"{path} asks for a 1-hour cache write, {ONE_HOUR_PRICE}", path)
