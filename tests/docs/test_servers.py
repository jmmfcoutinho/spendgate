"""The doc tests talk to the servers they started."""

import socket
import subprocess
import sys
from pathlib import Path

import pytest

from tests.docs.servers import clean_env, only_own_ports, started
from tests.docs.test_readme_quickstart import Stack

REPO = Path(__file__).resolve().parents[2]


def test_a_port_that_is_already_taken_fails_and_is_not_connected_to(tmp_path: Path) -> None:
    log = tmp_path / "fake.log"
    with socket.socket() as other, log.open("wb") as sink:
        other.bind(("127.0.0.1", 0))
        other.listen()
        other.setblocking(False)
        port = int(other.getsockname()[1])
        argv = [sys.executable, "-m", "tests.docs.fake_provider", str(port)]
        proc = subprocess.Popen(argv, cwd=REPO, stdout=sink, stderr=sink)  # noqa: S603
        with pytest.raises(AssertionError, match="exited"):
            started(proc, log, port)
        with pytest.raises(BlockingIOError):  # no connection ever arrived
            other.accept()


URLS = ["http://127.0.0.1:8080/v1", "localhost:8081", "0.0.0.0:8080", "http://[::1]:8080"]


@pytest.mark.parametrize("url", URLS)
def test_text_that_reaches_a_documented_port_is_refused(url: str) -> None:
    assert only_own_ports("http://127.0.0.1:40001/x", 40001)
    with pytest.raises(AssertionError, match="not the test's"):
        only_own_ports(f"http://127.0.0.1:40001 {url}", 40001)


def test_the_doc_tests_run_in_an_environment_of_their_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "SPENDGATE_URL",
        "SPENDGATE_ADMIN_KEY",
        "OPENAI_API_KEY",
        "http_proxy",
        "ALL_PROXY",
    ):
        monkeypatch.setenv(name, "theirs")
    assert "theirs" not in clean_env().values()


def test_only_the_start_line_of_the_port_asked_for_counts(tmp_path: Path) -> None:
    log = tmp_path / "server.log"
    log.write_text("INFO: Uvicorn running on http://127.0.0.1:40001 (Press CTRL+C to quit)\n")
    with subprocess.Popen([sys.executable, "-I", "-c", ""]) as proc:
        started(proc, log, 40001)
        with pytest.raises(AssertionError, match="exited"):
            started(proc, log, 4000)


@pytest.mark.parametrize("name", ["http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"])
def test_a_proxy_in_the_environment_is_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        other.setblocking(False)
        monkeypatch.setenv(name, f"http://127.0.0.1:{other.getsockname()[1]}")
        monkeypatch.setenv("no_proxy", "example.invalid")  # wins over NO_PROXY in httpx and urllib
        stack = Stack(tmp_path)
        try:
            stack.start_fake()
            url = f"http://127.0.0.1:{stack.fake_port}/x"
            stack.python(f"import httpx; print(httpx.get({url!r}, timeout=5).status_code)")
        finally:
            stack.stop()
        with pytest.raises(BlockingIOError):
            other.accept()
