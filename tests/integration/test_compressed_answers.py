"""T-PROV-04: a compressed answer is expanded a bounded piece at a time, under the limits (#155).

httpx expands each chunk it reads in one call, and 0.7.0 read the decoded chunks: one chunk of
100 KB of gzip took 100 MiB before the 64 MiB response cap saw it, and a 60 MiB answer that the cap
accepted peaked at about 180 MiB. Now the answer is read raw and expanded here: the buffered cap and
the stream limits count expanded bytes as they come, and stop before the rest is expanded. Memory
is measured with `tracemalloc`, as in `test_stream_memory`.
"""

import gzip
import json
import sqlite3
import tracemalloc
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import closing
from functools import cache
from pathlib import Path

import httpx
import pytest

from spendgate.core.failures import AttemptError
from spendgate.core.outcomes import Outcome
from spendgate.pipeline.encoding import PIECE_BYTES, decoded
from spendgate.pipeline.transport import SendError, SendFailure, read_body
from tests.fakes import Script
from tests.integration.harness import CHAT, async_test, open_stack
from tests.integration.test_gateway_streaming import BODY as STREAM_BODY

MIB = 1024 * 1024


@cache
def bomb() -> bytes:
    return gzip.compress(b"\0" * 100 * MIB)  # about 100 KB on the wire


class _Raw(httpx.AsyncByteStream):
    """A body as a socket gives it: unread, in the chunks given; counts the chunks taken."""

    def __init__(self, *chunks: bytes) -> None:
        self._chunks = chunks
        self.taken = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.taken += 1
            yield chunk


def answer(coding: str, *chunks: bytes) -> httpx.Response:
    return httpx.Response(200, headers={"content-encoding": coding}, stream=_Raw(*chunks))


async def peak_of[T](work: Callable[[], Awaitable[T]]) -> tuple[T | BaseException, int]:
    """What `work` gave (or raised) and the most memory it held at once."""
    tracemalloc.start()
    try:
        try:
            result: T | BaseException = await work()
        except Exception as exc:  # returned for the test to check
            result = exc
        return result, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@async_test
async def test_t_prov_04_a_gzip_bomb_is_refused_as_it_expands() -> None:
    wire = answer("gzip", bomb())  # made outside the measure: compressing it takes 100 MiB
    refused, peak = await peak_of(lambda: read_body(wire, max_bytes=MIB))
    assert isinstance(refused, SendError)
    assert refused.failure == SendFailure(True, False, AttemptError.RESPONSE_TOO_LARGE, 200)
    assert peak < 4 * MIB  # 0.7.0: over 100 MiB


@async_test
async def test_t_prov_04_an_accepted_compressed_answer_takes_little_more_than_its_size() -> None:
    size = 24 * MIB
    body = gzip.compress(b"\0" * size)
    read, peak = await peak_of(lambda: read_body(answer("gzip", body), max_bytes=64 * MIB))
    assert not isinstance(read, BaseException)
    assert read.body == b"\0" * size
    assert peak < 1.5 * size  # 0.7.0: three times its size


@pytest.mark.parametrize(
    ("coding", "encode"),
    [
        ("gzip", gzip.compress),
        ("deflate", zlib.compress),  # with the zlib header, as RFC 9110 says
        ("deflate", lambda b: zlib.compress(b)[2:-4]),  # raw, as some servers send it
        ("identity, gzip", gzip.compress),  # `identity` entries change nothing
        ("identity", lambda b: b),
        ("", lambda b: b),
    ],
)
@async_test
async def test_t_prov_04_every_accepted_coding_reads_back_whole_in_bounded_pieces(
    coding: str, encode: Callable[[bytes], bytes]
) -> None:
    text = json.dumps({"n": list(range(200_000))}).encode()  # about 1.4 MB, compressible
    wire = encode(text)
    chunks = [wire[i : i + 1000] for i in range(0, len(wire), 1000)]
    pieces = [piece async for piece in decoded(answer(coding, *chunks))]
    assert b"".join(pieces) == text
    assert max(map(len, pieces)) <= PIECE_BYTES


@pytest.mark.parametrize("coding", ["br", "zstd", "compress", "none", "utf-8"])
@async_test
async def test_t_prov_04_a_coding_that_was_not_asked_for_is_a_decoding_error(
    coding: str,
) -> None:
    refused, _ = await peak_of(lambda: read_body(answer(coding, b"anything"), max_bytes=MIB))
    assert isinstance(refused, SendError)
    assert refused.failure.code is AttemptError.DECODING_ERROR and refused.failure.sent


@pytest.mark.parametrize("coding", ["gzip, gzip", "deflate, gzip", ", ".join(["gzip"] * 2000)])
@async_test
async def test_t_prov_04_only_one_content_coding_is_accepted(coding: str) -> None:
    wire = gzip.compress(gzip.compress(b"{}"))
    refused, _ = await peak_of(lambda: read_body(answer(coding, wire), max_bytes=MIB))
    assert isinstance(refused, SendError)
    assert refused.failure.code is AttemptError.DECODING_ERROR and refused.failure.sent


@pytest.mark.parametrize("trailing", [b"", b"after the end"])
@async_test
async def test_t_prov_04_nothing_after_the_end_of_a_compressed_body_is_read(
    trailing: bytes,
) -> None:
    """What follows the end in its chunk is ignored, as httpx does; the next chunk is not read."""
    stream = _Raw(gzip.compress(b"{}") + trailing, b"x" * MIB, b"x" * MIB)
    read = await read_body(
        httpx.Response(200, headers={"content-encoding": "gzip"}, stream=stream), max_bytes=MIB
    )
    assert read.body == b"{}"
    assert stream.taken == 1


@async_test
async def test_t_prov_04_a_corrupt_gzip_body_is_a_decoding_error() -> None:
    corrupt = bomb()[:20] + b"\xff" * 64 + bomb()[84:]
    refused, _ = await peak_of(lambda: read_body(answer("gzip", corrupt), max_bytes=MIB))
    assert isinstance(refused, SendError)
    assert refused.failure.code is AttemptError.DECODING_ERROR


def codes(tmp_path: Path, request_id: str) -> list[tuple[str, str | None]]:
    with closing(sqlite3.connect(tmp_path / "ledger.db")) as db:
        rows = db.execute(
            "SELECT outcome, error_code FROM calls WHERE request_id = ? ORDER BY attempt",
            (request_id,),
        ).fetchall()
    return [(str(o), None if e is None else str(e)) for o, e in rows]


GZIP = (("content-encoding", "gzip"),)


@async_test
async def test_t_prov_04_a_compressed_answer_reaches_the_caller_decoded(tmp_path: Path) -> None:
    async with open_stack(tmp_path) as s:
        r = await s.chat()  # the fake's plain answer, as it is shaped
        plain = r.json()
        reply = json.dumps(plain).encode()
        s.fake.enqueue(Script(body=gzip.compress(reply), headers=GZIP))
        again = await s.chat()
        assert again.status_code == 200
        assert again.json()["choices"] == plain["choices"]
        assert s.fake.requests[-1].headers["accept-encoding"] == "identity"


@async_test
async def test_t_prov_04_a_buffered_gzip_bomb_through_the_gateway_is_response_too_large(
    tmp_path: Path,
) -> None:
    async with open_stack(tmp_path) as s:
        s.fake.enqueue(Script(body=bomb(), headers=GZIP))
        s.fake.enqueue(Script(body=bomb(), headers=GZIP))  # the second deployment, if tried
        r, peak = await peak_of(s.chat)
        assert not isinstance(r, BaseException)
        assert r.status_code == 502
        rid = r.headers["x-spendgate-request-id"]
        assert {code for _, code in codes(tmp_path, rid)} == {AttemptError.RESPONSE_TOO_LARGE}
        assert peak < 80 * MIB  # the 64 MiB cap and a piece; 0.7.0: over 200 MiB


@async_test
async def test_t_prov_04_a_streamed_gzip_bomb_is_cut_at_the_stream_limits(tmp_path: Path) -> None:
    async with open_stack(tmp_path) as s:
        s.fake.enqueue(Script(body=bomb(), headers=(*GZIP, ("content-type", "text/event-stream"))))
        r, peak = await peak_of(lambda: s.post(CHAT, STREAM_BODY))
        assert not isinstance(r, BaseException)
        assert '"error"' in r.text
        await s.pipeline.aclose()
        assert s.observer.settled[0].outcome is Outcome.STREAM_BROKEN
        rid = s.observer.held[0].request_id
        assert codes(tmp_path, rid) == [(Outcome.STREAM_BROKEN, AttemptError.STREAM_LIMIT_EXCEEDED)]
        assert peak < 16 * MIB  # one line under its 1 MiB limit; 0.7.0: over 100 MiB
