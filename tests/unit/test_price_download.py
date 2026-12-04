"""The price downloads try a passing failure again, a bounded number of times (#149), and never take
a page cut short for a whole one.

No network and no real sleep: `read` is a script of answers and the waits are recorded; whole
answers are parsed by `http.client` from bytes in memory.
"""

import http.client
import io
import ssl
import urllib.error
import urllib.request
from collections.abc import Iterator
from email.message import Message
from pathlib import Path

import azure_prices as ap
import bedrock_prices as bp
import price_download
import pytest
import vertex_prices as vp

KEYED = "https://example.test/list?pageToken=fake-page-token"


def answer(code: int, retry_after: str | None = None) -> urllib.error.HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError(KEYED, code, "no", headers, io.BytesIO(b"body"))


class Reader:
    def __init__(self, *answers: bytes | Exception) -> None:
        self.answers, self.calls, self.waits = list(answers), 0, list[float]()

    def __call__(self) -> bytes:
        self.calls += 1
        item = self.answers.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get(self) -> bytes:
        return price_download.get(self, sleep=self.waits.append)


@pytest.mark.parametrize(
    "failure",
    [
        *(answer(code) for code in (408, 429, 500, 502, 503, 504)),
        urllib.error.URLError(ConnectionRefusedError()),
        TimeoutError(),
        ConnectionResetError(),
        http.client.IncompleteRead(b""),
    ],
    ids=repr,
)
def test_a_passing_failure_is_tried_again(failure: Exception) -> None:
    reader = Reader(failure, b"page")
    assert reader.get() == b"page"
    assert reader.waits == [2.0]


def test_a_failure_that_stays_fails_after_four_attempts_and_names_the_status() -> None:
    reader = Reader(*(answer(503) for _ in range(4)))
    with pytest.raises(price_download.DownloadFailed, match=r"^HTTP 503$"):
        reader.get()
    assert (reader.calls, reader.waits) == (4, [2.0, 4.0, 8.0])


@pytest.mark.parametrize("code", [301, 302, 400, 401, 403, 404, 410])
def test_any_other_status_fails_at_once(code: int) -> None:
    reader = Reader(answer(code), b"never read")
    with pytest.raises(price_download.DownloadFailed, match=rf"^HTTP {code}$"):
        reader.get()
    assert (reader.calls, reader.waits) == (1, [])


def test_a_certificate_failure_is_never_tried_again() -> None:
    for failure in (
        urllib.error.URLError(ssl.SSLCertVerificationError("bad certificate")),
        ssl.SSLCertVerificationError("bad certificate"),
    ):
        reader = Reader(failure, b"never read")
        with pytest.raises(price_download.DownloadFailed, match=r"^SSLCertVerificationError$"):
            reader.get()
        assert reader.calls == 1


@pytest.mark.parametrize(
    ("asked", "waited"),
    [("7", 7.0), ("1", 2.0), ("9999", 30.0), ("9" * 400, 2.0), ("-5", 2.0), ("soon", 2.0)],
)
def test_retry_after_is_honoured_up_to_a_limit(asked: str, waited: float) -> None:
    reader = Reader(answer(429, asked), b"page")
    assert reader.get() == b"page"
    assert reader.waits == [waited]


def test_the_reason_never_carries_the_url() -> None:
    for failure in (answer(403), urllib.error.URLError(f"cannot reach {KEYED}")):
        reader = Reader(*(failure for _ in range(4)))
        with pytest.raises(price_download.DownloadFailed) as caught:
            reader.get()
        assert "fake-page-token" not in str(caught.value) and "example" not in str(caught.value)


class FailingOpener:
    def __init__(self, failure: Exception) -> None:
        self.failure, self.asked = failure, 0

    def open(self, request: urllib.request.Request, timeout: float) -> io.BytesIO:
        self.asked += 1
        raise self.failure


@pytest.mark.parametrize("source", ["azure", "bedrock", "vertex"])
def test_every_source_retries_and_then_fails_the_run(
    source: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    opener, waits = FailingOpener(ConnectionResetError()), list[float]()
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_: opener)

    def run() -> object:
        if source == "azure":
            return ap.download(sleep=waits.append)
        if source == "bedrock":
            return bp.fetch(f"https://{bp.HOST}/x.json", waits.append)
        return vp.fetch(KEYED, "fake-key", waits.append)

    failed = (ap.ImportFailure, bp.DownloadError, vp.InputError)
    with pytest.raises(failed, match="ConnectionResetError") as caught:
        run()
    assert (opener.asked, waits) == (4, [2.0, 4.0, 8.0])
    assert "fake-key" not in str(caught.value) and "fake-page-token" not in str(caught.value)


MADE: list[http.client.HTTPResponse] = []


@pytest.fixture(autouse=True)
def _close_made() -> Iterator[None]:
    """Close every fake response a test built. One left to the garbage collector can be
    finalized after its in-memory file, and Python 3.14 then reports an error in whichever
    test happens to run."""
    yield
    while MADE:
        MADE.pop().close()


class Bytes:
    """What `HTTPResponse` needs of a socket: the bytes the peer sent before it closed."""

    def __init__(self, raw: bytes) -> None:
        self.raw = raw

    def makefile(self, mode: str) -> io.BytesIO:
        return io.BytesIO(self.raw)


def response(raw: bytes) -> http.client.HTTPResponse:
    made = http.client.HTTPResponse(Bytes(raw))  # type: ignore[arg-type]
    MADE.append(made)
    made.begin()
    return made


LENGTH = b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n"
CHUNKED = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"


@pytest.mark.parametrize(
    ("raw", "body"),
    [
        (LENGTH + b"0123456789", b"0123456789"),
        (CHUNKED + b"4\r\n0123\r\n0\r\n\r\n", b"0123"),
        (b"HTTP/1.1 200 OK\r\n\r\n0123", b"0123"),  # announces no length: nothing to compare with
        (LENGTH.replace(b"10", b"0"), b""),
    ],
    ids=["length", "chunked", "until close", "empty"],
)
def test_a_whole_body_is_returned(raw: bytes, body: bytes) -> None:
    assert price_download.read_whole(response(raw), 100) == body


@pytest.mark.parametrize(
    "raw", [LENGTH + b"01234", CHUNKED + b"4\r\n01"], ids=["length", "chunked"]
)
def test_a_body_cut_short_is_not_a_page(raw: bytes) -> None:
    with pytest.raises(http.client.IncompleteRead):
        price_download.read_whole(response(raw), 100)


def test_a_body_over_the_limit_is_cut_for_the_caller_to_refuse() -> None:
    assert price_download.read_whole(response(LENGTH + b"0123456789"), 4) == b"01234"


def run(source: str, waits: list[float]) -> object:
    if source == "azure":
        return ap.download(sleep=waits.append)
    if source == "bedrock":
        return bp.fetch(f"https://{bp.HOST}/x.json", waits.append)
    return vp.fetch(KEYED, "fake-key", waits.append)


FAILED = (ap.ImportFailure, bp.DownloadError, vp.InputError)


class CutShort:
    asked = 0

    def open(self, request: urllib.request.Request, timeout: float) -> http.client.HTTPResponse:
        self.asked += 1
        return response(LENGTH + b"01234")


@pytest.mark.parametrize("source", ["azure", "bedrock", "vertex"])
def test_every_source_retries_a_body_cut_short(
    source: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    opener, waits = CutShort(), list[float]()
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_: opener)
    with pytest.raises(FAILED, match="IncompleteRead"):
        run(source, waits)
    assert (opener.asked, waits) == (4, [2.0, 4.0, 8.0])


def test_a_locations_page_cut_short_is_refused_not_read_as_fewer_regions() -> None:
    tables = Path("tests/data/gcp_pricing/locations.html").read_text(encoding="utf-8")
    page = f"<html><body>{tables}</body></html>\n"
    assert vp.whole_page(page) == page
    cut = page[:3943]
    whole, fewer = (vp.locations(p)["gemini-2.5-flash"] for p in (page, cut))
    assert fewer < whole  # why it must not get that far
    for short in (cut, page.rstrip()[:-1], ""):
        with pytest.raises(vp.InputError, match="incomplete"):
            vp.whole_page(short)


def test_the_downloaded_locations_page_must_be_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(vp, "api_key", lambda: "fake-key")
    monkeypatch.setattr(vp, "list_skus", lambda *_: [])
    monkeypatch.setattr(vp, "fetch", lambda *_: b"<html><table>")
    with pytest.raises(vp.InputError, match="incomplete"):
        vp.download(tmp_path / "new")
    assert not (tmp_path / "new").exists()


class Moved(urllib.request.HTTPSHandler):
    """Every host answers with a redirect to another one; the openers are the real ones."""

    asked: list[str]

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        Moved.asked.append(req.host)
        raw = (
            b"HTTP/1.1 302 Found\r\nLocation: https://elsewhere.test/x\r\nContent-Length: 0\r\n\r\n"
        )
        made = response(raw)
        made.msg = made.reason  # type: ignore[assignment]  # as urllib's own `do_open` leaves it
        return made


@pytest.mark.parametrize("source", ["azure", "bedrock", "vertex"])
def test_a_request_that_can_carry_a_key_or_token_follows_no_redirect(
    source: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    Moved.asked = []
    real = urllib.request.build_opener
    monkeypatch.setattr(urllib.request, "build_opener", lambda *given: real(Moved, *given))
    with pytest.raises(FAILED) as caught:
        run(source, [])
    assert len(Moved.asked) == 1 and "elsewhere.test" not in Moved.asked
    assert "fake-key" not in str(caught.value) and "fake-page-token" not in str(caught.value)
