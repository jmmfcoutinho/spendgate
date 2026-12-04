"""A price source without a key speaks for its own host only, and LiteLLM's file gets the same
bounded retry as the price lists. No network: the openers are real, their connections are not.
"""

import http.client
import io
import urllib.request
from collections.abc import Callable, Iterator

import azure_prices as ap
import bedrock_prices as bp
import litellm_prices as lp
import price_download
import pytest
import vertex_prices as vp


class Redirects(urllib.request.HTTPSHandler):
    """The first request is answered with a redirect, any later one with a page."""

    to = ""
    code = 302
    asked: list[str]

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        self.asked.append(req.full_url)
        moved = f"HTTP/1.1 {Redirects.code} Moved\r\nLocation: {self.to}\r\n"
        return page(OK if self.asked[1:] else moved)


OK = "HTTP/1.1 200 OK\r\n"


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
    def __init__(self, raw: bytes) -> None:
        self.raw = raw

    def makefile(self, mode: str) -> io.BytesIO:
        return io.BytesIO(self.raw)


def page(head: str, length: int = 2) -> http.client.HTTPResponse:
    made = http.client.HTTPResponse(Bytes(f"{head}Content-Length: {length}\r\n\r\n{{}}".encode()))  # type: ignore[arg-type]
    MADE.append(made)
    made.begin()
    made.msg = made.reason  # type: ignore[assignment]  # as urllib's own `do_open` leaves it
    return made


WAITS: list[float] = []
KEYLESS: dict[str, tuple[Callable[[], bytes], str]] = {
    "locations": (lambda: vp.fetch(vp.LOCATIONS_URL, None), vp.LOCATIONS_URL),
    "litellm": (lambda: lp.download(lp.raw_url("a" * 40)), lp.raw_url("a" * 40)),
}


def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every wait is recorded, also when the caller passes its own `sleep`."""
    real = price_download.get

    def get(read: Callable[[], bytes], **_: object) -> bytes:
        return real(read, sleep=WAITS.append)

    monkeypatch.setattr(price_download, "get", get)
    WAITS.clear()


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The URLs the real openers ask for; `http` is answered too, so no scheme can escape."""
    Redirects.asked = []
    plain = type("Plain", (urllib.request.HTTPHandler,), {"http_open": Redirects.https_open})
    plain.asked = Redirects.asked  # type: ignore[attr-defined]
    real = urllib.request.build_opener
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: real(Redirects, plain, *a))
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, **_: real(Redirects, plain).open(req)
    )
    no_sleep(monkeypatch)
    return Redirects.asked


@pytest.mark.parametrize("source", KEYLESS)
@pytest.mark.parametrize(
    "to",
    [
        "https://evil.test/page",
        "http://{host}/page",
        "https://{host}.evil.test/page",
        "https://{host}@evil.test/page",
        "https://{host}:8443/page",
        "https://{host}:80/page",
        "https://{host}:x/page",
        "https://user@{host}/page",
        "https://user@{host}:443/page",
        "https://{host}./page",
        "//evil.test/page",
        "https://[::1]/page",
        "https://[{host}/page",
    ],
)
def test_a_keyless_source_is_not_followed_to_another_host_or_off_https(
    source: str, to: str, asked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run, url = KEYLESS[source]
    monkeypatch.setattr(Redirects, "to", to.format(host=url.split("/")[2]))
    with pytest.raises((vp.InputError, lp.InputError), match="HTTP 302"):
        run()
    assert asked == [url] and not WAITS  # refused at once, not tried again


@pytest.mark.parametrize("source", KEYLESS)
@pytest.mark.parametrize(
    "to", ["/page?hl=en", "https://{host}/page", "https://{host}:443/p", "https://{HOST}/p"]
)
def test_a_keyless_source_may_move_a_page_on_its_own_host(
    source: str, to: str, asked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A guard, true before the rule too: it must refuse no legal move."""
    run, url = KEYLESS[source]
    host = url.split("/")[2]
    monkeypatch.setattr(Redirects, "to", to.format(host=host, HOST=host.upper()))
    assert run() == b"{}"
    assert [u.split("/")[2].lower().removesuffix(":443") for u in asked] == [host, host]


@pytest.mark.parametrize("to", ["/v1/elsewhere", "https://evil.test/page"])
def test_a_keyed_request_follows_no_redirect_not_even_on_its_own_host(
    to: str, asked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A guard, true before too: the rule above is for keyless sources only."""
    monkeypatch.setattr(Redirects, "to", to)
    with pytest.raises(vp.InputError, match="HTTP 302"):
        vp.fetch(f"{vp.BILLING}/v1/x", "fake-key")
    assert asked == [f"{vp.BILLING}/v1/x"] and not WAITS


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("source", [*KEYLESS, "azure", "bedrock", "keyed"])
def test_a_redirect_to_a_broken_address_is_refused_like_any_other(
    source: str, code: int, asked: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Redirects, "to", "https://[evil.test/page")
    monkeypatch.setattr(Redirects, "code", code)
    run: dict[str, Callable[[], object]] = {name: call for name, (call, _) in KEYLESS.items()}
    run["azure"] = ap.download
    run["bedrock"] = lambda: bp.fetch(f"https://{bp.HOST}/x.json")
    run["keyed"] = lambda: vp.fetch(f"{vp.BILLING}/v1/x", "fake-key")
    refused = (vp.InputError, lp.InputError, ap.ImportFailure, bp.DownloadError)
    with pytest.raises(refused, match=f"HTTP {code}"):
        run[source]()
    assert len(asked) == 1 and not WAITS


class Answers:
    def __init__(self, answer: Callable[[], object]) -> None:
        self.answer = answer

    def open(self, request: urllib.request.Request, timeout: float = 0) -> object:
        return self.answer()


def litellm_answers(monkeypatch: pytest.MonkeyPatch, answer: Callable[[], object]) -> None:
    opener = Answers(answer)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_: opener)
    monkeypatch.setattr(urllib.request, "urlopen", opener.open)
    no_sleep(monkeypatch)


def test_a_litellm_file_cut_short_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    litellm_answers(monkeypatch, lambda: page(OK, length=9))
    with pytest.raises(lp.InputError, match="IncompleteRead"):
        lp.download(lp.raw_url("a" * 40))
    assert list(price_download.DELAYS) == WAITS


def test_a_litellm_file_too_large_is_refused_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    """A guard, true before too: at most one byte over the limit is read."""
    made = page(OK)
    litellm_answers(monkeypatch, lambda: made)
    monkeypatch.setattr(lp, "MAX_BYTES", 0)
    reads, real = list[int | None](), made.read
    monkeypatch.setattr(made, "read", lambda n=None: (reads.append(n), real(n))[-1])  # type: ignore[func-returns-value]
    with pytest.raises(lp.InputError, match="larger than 0 bytes"):
        lp.download(lp.raw_url("a" * 40))
    assert reads == [1]


def test_the_litellm_file_is_tried_again_after_a_passing_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def down() -> object:
        raise ConnectionResetError

    litellm_answers(monkeypatch, down)
    with pytest.raises(lp.InputError, match="ConnectionResetError"):
        lp.download(lp.raw_url("a" * 40))
    assert list(price_download.DELAYS) == WAITS
