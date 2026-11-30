"""The price downloads try a passing failure again, a bounded number of times (#149).

No network and no real sleep: `read` is a script of answers and the waits are recorded.
"""

import http.client
import io
import ssl
import urllib.error
import urllib.request
from email.message import Message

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
    reader = Reader(*(answer(503) for _ in range(9)))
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
