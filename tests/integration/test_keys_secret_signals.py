"""T-LOG-04 (#170): a signal never loses the secret of a virtual key that `keys create` or `keys
rotate` asked the admin API for, nor passes as success.

Before the request, SIGTERM and SIGINT end the command and nothing is changed. From the request on
they are only noted: the answer, secret included, is printed first, and the command then exits as
interrupted, naming the new key. The signal is raised in a real process (`--local`, the admin API
in process), where the default SIGTERM action would end it at once.
"""

import asyncio
import re
import subprocess
import sys
from collections.abc import Callable

import pytest

from spendgate.cli.client import EXIT_UNAVAILABLE
from tests.integration.admin_key_rig import Body, Lab

# Signals as the command opens the ledger, before any request.
OPENING = """\
import signal, sys
import spendgate.cli.entry as m
from spendgate.cli import main
real = m.open_runtime
def signalled(*args, **kwargs):
    opened = real(*args, **kwargs)
    signal.raise_signal(signal.{name})
    return opened
m.open_runtime = signalled
sys.exit(main(sys.argv[1:]))
"""
# Signals as the POST that makes the key is sent, or once its answer is in.
REQUEST = """\
import signal, sys
from spendgate.cli.client import Client
from spendgate.cli import main
real = Client.call
async def signalled(self, method, path, **kwargs):
    if method == "POST" and "{when}" == "before":
        signal.raise_signal(signal.{name})
    answer = await real(self, method, path, **kwargs)
    if method == "POST" and "{when}" == "after":
        signal.raise_signal(signal.{name})
    return answer
Client.call = signalled
sys.exit(main(sys.argv[1:]))
"""
SECRET = re.compile(r"\bsg-([0-9a-f]{12})-[0-9a-f]{48}\b")
SIGNALS = pytest.mark.parametrize("name", ["SIGTERM", "SIGINT"])
COMMANDS = pytest.mark.parametrize("command", ["create", "rotate"])


async def keys_in_a_process(
    lab: Lab, command: str, script: str
) -> subprocess.CompletedProcess[str]:
    if command == "create":
        argv = ["keys", "create", "--scope", "org:acme", "--name", "new"]
    else:
        argv = ["keys", "rotate", (await lab.virtual_key()).record.id]
    argv += ["--local", "--config", str(lab.config)]
    return await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", script, *argv],
        capture_output=True,
        text=True,
        check=False,
        cwd=lab.tmp_path,
    )


@SIGNALS
@COMMANDS
def test_t_log_04_a_signal_before_the_request_changes_nothing_and_is_no_success(
    in_lab: Callable[[Body], None], command: str, name: str
) -> None:
    async def body(lab: Lab) -> None:
        before = {k.id for k in await lab.ledger.list_keys(None)}
        done = await keys_in_a_process(lab, command, OPENING.format(name=name))
        if command == "rotate":
            before = {k.id for k in await lab.ledger.list_keys(None)}  # the key it would rotate
        assert done.returncode == EXIT_UNAVAILABLE, done.stderr
        assert "interrupted" in done.stderr and "nothing was changed" in done.stderr
        assert "Traceback" not in done.stderr and not SECRET.search(done.stdout)
        assert {k.id for k in await lab.ledger.list_keys(None)} == before

    in_lab(body)


@SIGNALS
@COMMANDS
@pytest.mark.parametrize("when", ["before", "after"])
def test_t_log_04_a_signal_during_the_request_waits_for_the_secret_and_names_the_key(
    in_lab: Callable[[Body], None], command: str, when: str, name: str
) -> None:
    """`when`: as the request is sent, or once its answer is in, before the secret is printed."""

    async def body(lab: Lab) -> None:
        done = await keys_in_a_process(lab, command, REQUEST.format(when=when, name=name))
        assert done.returncode == EXIT_UNAVAILABLE, done.stderr
        assert "interrupted" in done.stderr and "Traceback" not in done.stderr
        found = SECRET.search(done.stdout)
        assert found is not None, done.stdout
        (made,) = [k for k in await lab.ledger.list_keys(None) if k.prefix == found[1]]
        assert made.id in done.stderr

    in_lab(body)
