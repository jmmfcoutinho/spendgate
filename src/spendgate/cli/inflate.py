"""A downloaded body expanded from gzip a bounded piece at a time, for `catalog import`.

httpx expands each chunk it reads in one call, so a few kilobytes of gzip can become many megabytes
before a size cap sees them. The body is therefore read raw and expanded here, at most
`PIECE_BYTES` at a time: the cap counts the bytes as they are expanded, and reading stops before the
rest is. The request asks for gzip only (`ACCEPT_ENCODING`); any other content coding is a decoding
error, and so is a gzip stream cut short, or one that the body goes on after (a second gzip member,
or any other byte).
"""

import zlib
from collections.abc import Iterator
from typing import Final

import httpx

PIECE_BYTES: Final = 64 * 1024
ACCEPT_ENCODING: Final = "gzip"
_IDENTITY: Final = frozenset({"", "identity"})


def _gzipped(response: httpx.Response) -> bool:
    named = ",".join(response.headers.get_list("content-encoding")).lower()
    codings = [c.strip() for c in named.split(",") if c.strip() not in _IDENTITY]
    if codings not in ([], ["gzip"]):
        raise httpx.DecodingError("only gzip is accepted as a content coding")
    return bool(codings)


def expanded(response: httpx.Response) -> Iterator[bytes]:
    """The body after its content coding, in pieces of at most `PIECE_BYTES`."""
    if not _gzipped(response):
        yield from response.iter_raw(PIECE_BYTES)
        return
    unzip = zlib.decompressobj(zlib.MAX_WBITS | 16)
    raw = response.iter_raw(PIECE_BYTES)
    for chunk in raw:
        yield from _inflated(unzip, chunk)
        if unzip.eof:  # `any` reads up to the first raw chunk that is not empty, no further
            if unzip.unused_data or any(raw):
                raise httpx.DecodingError("the body goes on after the end of its gzip stream")
            return
    raise httpx.DecodingError("the gzip stream ends early")


def _inflated(unzip: "zlib._Decompress", data: bytes) -> Iterator[bytes]:
    while not unzip.eof:
        try:
            piece = unzip.decompress(data, PIECE_BYTES)
        except zlib.error as exc:
            raise httpx.DecodingError(str(exc)) from None
        yield piece
        data = unzip.unconsumed_tail
        if not data and len(piece) < PIECE_BYTES:  # a full piece may have more behind it
            return
