"""A provider's answer expanded from its `Content-Encoding` a bounded piece at a time (#155).

httpx expands each chunk it reads in one call, so a few kilobytes of gzip can become many
megabytes before a size limit sees them. The answer is therefore read raw and expanded here, at
most `PIECE_BYTES` at a time: the buffered cap and the stream limits count the bytes as they are
expanded, and the reader stops before the rest is.

The upstream request asks for `identity` (`ACCEPT_ENCODING`), as the gateway always has. A provider
that compresses anyway is read with one content coding at most, `gzip` or `deflate` (`identity`
entries aside). Any other coding, or more than one, is a decoding error: sent, so charged (M-13).
Once the compressed stream has ended, nothing more of the body is read: what follows it in the same
chunk is ignored, as httpx does (so is a second gzip member).
"""

import zlib
from collections.abc import AsyncIterator, Iterator
from typing import Final

import httpx

PIECE_BYTES: Final = 64 * 1024
ACCEPT_ENCODING: Final = "identity"
_IDENTITY: Final = frozenset({"", "identity"})
_EXPANDED: Final = frozenset({"gzip", "deflate"})


class _Inflate:
    """One gzip or deflate stream; deflate with or without its zlib header, as httpx reads it."""

    def __init__(self, coding: str) -> None:
        self._gzip = coding == "gzip"
        self._first = not self._gzip
        self._zlib = zlib.decompressobj(zlib.MAX_WBITS | 16 if self._gzip else zlib.MAX_WBITS)

    @property
    def ended(self) -> bool:
        return self._zlib.eof

    def feed(self, data: bytes) -> Iterator[bytes]:
        try:
            yield from self._pieces(data)
        except zlib.error as exc:
            if not self._first:
                raise httpx.DecodingError(str(exc)) from exc
            self._first = False  # a raw deflate stream, without the zlib header
            self._zlib = zlib.decompressobj(-zlib.MAX_WBITS)
            yield from self.feed(data)

    def _pieces(self, data: bytes) -> Iterator[bytes]:
        while not self._zlib.eof:
            piece = self._zlib.decompress(data, PIECE_BYTES)
            self._first = False
            if piece:
                yield piece
            data = self._zlib.unconsumed_tail
            if not data and len(piece) < PIECE_BYTES:  # a full piece may have more behind it
                return


def _decoder(response: httpx.Response) -> _Inflate | None:
    """The one content coding to undo, if any."""
    named = ",".join(response.headers.get_list("content-encoding")).lower()
    codings = [c.strip() for c in named.split(",") if c.strip() not in _IDENTITY]
    if len(codings) > 1 or not set(codings) <= _EXPANDED:
        raise httpx.DecodingError("only one content coding, gzip or deflate, is accepted")
    return _Inflate(codings[0]) if codings else None


def _sliced(data: bytes) -> Iterator[bytes]:
    for start in range(0, len(data), PIECE_BYTES):
        yield data[start : start + PIECE_BYTES]


async def decoded(response: httpx.Response) -> AsyncIterator[bytes]:
    """The answer's bytes after its content coding, in pieces of at most `PIECE_BYTES`."""
    if response.is_stream_consumed:  # given whole (a mock transport): httpx expanded it already
        for piece in _sliced(response.content):
            yield piece
        return
    decoder = _decoder(response)
    async for chunk in response.aiter_raw():
        for piece in _sliced(chunk) if decoder is None else decoder.feed(chunk):
            yield piece
        if decoder is not None and decoder.ended:
            return  # the rest of the body is not read
