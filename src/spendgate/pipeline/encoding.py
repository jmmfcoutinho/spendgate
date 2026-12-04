"""A provider's answer expanded from its `Content-Encoding` a bounded piece at a time (#155).

httpx expands each chunk it reads in one call, so a few kilobytes of gzip can become many
megabytes before a size limit sees them. The answer is therefore read raw and expanded here, at
most `PIECE_BYTES` at a time: the buffered cap and the stream limits count the bytes as they are
expanded, and the reader stops before the rest is.

The upstream request asks for `ACCEPT_ENCODING` only. An answer in another coding (brotli and zstd
have no bounded decoder in the base install) is a decoding error: sent, so charged (M-13).
"""

import zlib
from collections.abc import AsyncIterator, Iterable, Iterator
from typing import Final

import httpx

PIECE_BYTES: Final = 64 * 1024
ACCEPT_ENCODING: Final = "gzip, deflate"
_IDENTITY: Final = frozenset({"", "identity"})


class _Inflate:
    """One gzip or deflate stream; deflate with or without its zlib header, as httpx reads it."""

    def __init__(self, coding: str) -> None:
        self._gzip = coding == "gzip"
        self._first = not self._gzip
        self._zlib = zlib.decompressobj(zlib.MAX_WBITS | 16 if self._gzip else zlib.MAX_WBITS)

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
        while not self._zlib.eof:  # anything after the end is ignored, as httpx does
            piece = self._zlib.decompress(data, PIECE_BYTES)
            self._first = False
            if piece:
                yield piece
            data = self._zlib.unconsumed_tail
            if not data and len(piece) < PIECE_BYTES:  # a full piece may have more behind it
                return


def _codings(response: httpx.Response) -> list[_Inflate]:
    """The decoders to apply, last coding first (RFC 9110 8.4: listed in the order applied)."""
    named = ",".join(response.headers.get_list("content-encoding")).lower()
    codings = [c.strip() for c in named.split(",") if c.strip() not in _IDENTITY]
    for coding in codings:
        if coding not in ("gzip", "deflate"):
            raise httpx.DecodingError(f"content-encoding {coding!r} is not accepted")
    return [_Inflate(coding) for coding in reversed(codings)]


def _fed(decoder: _Inflate, pieces: Iterable[bytes]) -> Iterator[bytes]:
    for piece in pieces:
        yield from decoder.feed(piece)


def _through(decoders: list[_Inflate], chunk: bytes) -> Iterable[bytes]:
    """Each stage pulls a piece from the one before only when it needs more: none expands ahead."""
    pieces: Iterable[bytes] = (chunk,)
    for decoder in decoders:
        pieces = _fed(decoder, pieces)
    return pieces


async def decoded(response: httpx.Response) -> AsyncIterator[bytes]:
    """The answer's bytes after its content codings, in pieces of at most `PIECE_BYTES`."""
    if response.is_stream_consumed:  # given whole (a mock transport): httpx expanded it already
        content = response.content
        for start in range(0, len(content), PIECE_BYTES):
            yield content[start : start + PIECE_BYTES]
        return
    decoders = _codings(response)
    async for chunk in response.aiter_raw():
        if not decoders:
            for start in range(0, len(chunk), PIECE_BYTES):
                yield chunk[start : start + PIECE_BYTES]
            continue
        for piece in _through(decoders, chunk):
            yield piece
