"""T-ADM-26: SIGTERM closes what `serve` opened, as SIGINT does, also when it is not PID 1.

uvicorn raises the signal again once it has drained. The default action then ended the process on
the spot (for PID 1 it does nothing, so a container did not show it): the ledger was never closed
and spans were not flushed.
"""

import signal
import subprocess
import sys
from pathlib import Path

import pytest

from tests.integration.test_bootstrap_secrets import write_config

SCRIPT = """\
import signal, sys, uvicorn
from spendgate.cli import main
from spendgate.ledger.sqlite import SqliteLedger
close = SqliteLedger.close
def closed(self):
    close(self)
    print("ledger closed", flush=True)
SqliteLedger.close = closed
async def drained(self, sockets=None):  # no listener: the signal comes, the drain is done
    if signal.getsignal(signal.SIGTERM) == self.handle_exit:
        signal.raise_signal(signal.{name})
uvicorn.Server._serve = drained
sys.exit(main(sys.argv[1:]))
"""


@pytest.mark.parametrize("name", ["SIGTERM", "SIGINT"])
@pytest.mark.parametrize("admin", ["", ', admin: {listen: "127.0.0.1:0"}'])
def test_t_adm_26_a_signal_drains_and_then_closes_the_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, admin: str
) -> None:
    config = Path(write_config(tmp_path, monkeypatch, ""))
    text = config.read_text()
    assert "max_concurrent_requests: 8" in text
    config.write_text(
        text.replace("max_concurrent_requests: 8", f"max_concurrent_requests: 8{admin}")
    )
    argv = [sys.executable, "-c", SCRIPT.format(name=name), "serve", "--config", str(config)]
    done = subprocess.run(argv, capture_output=True, text=True, check=False)  # noqa: S603
    assert (done.returncode, done.stdout) == (0, "ledger closed\n"), done.stderr
    assert "Traceback" not in done.stderr


def test_t_adm_26_before_it_serves_sigterm_still_ends_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the drained server's second signal is swallowed, never one that nobody acts on."""
    script = SCRIPT.replace(
        "uvicorn.Server._serve = drained",
        """\
import spendgate.cli.serve as s
def warned(*_):
    signal.raise_signal(signal.SIGTERM)
s.print_start_warnings = warned""",
    )
    config = write_config(tmp_path, monkeypatch, "")
    argv = [sys.executable, "-c", script.format(name="SIGTERM"), "serve", "--config", config]
    done = subprocess.run(argv, capture_output=True, text=True, check=False)  # noqa: S603
    assert done.returncode == -signal.SIGTERM
