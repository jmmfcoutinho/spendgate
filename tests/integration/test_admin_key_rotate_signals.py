"""T-ADM-08 (#170): SIGTERM during `admin-keys rotate` is handled as SIGINT; neither loses a secret.

Before the replacement is being made, a signal ends the command: nothing is changed and no empty
secrets file is left to refuse the next run. From then on it is only noted: the secret is written
first, and the command then exits as interrupted, naming the new key. The signal is raised in a
real process (`signal.raise_signal`), where the default SIGTERM action would end it at once.
"""

import asyncio
import json
import subprocess
import sys
from collections.abc import Callable

import pytest

from spendgate.cli.client import EXIT_UNAVAILABLE
from tests.integration.admin_key_rig import Body, Lab

# Signals once a step of the command has run, before the key is being made: once the old key was
# looked up (`_live`, a coroutine function), or once the empty secrets file exists.
LOOKED_UP = """\
import signal, sys
import spendgate.cli.admin_keys as m
from spendgate.cli import main
real = m._live
async def signalled(*args, **kwargs):
    found = await real(*args, **kwargs)
    signal.raise_signal(signal.{name})
    return found
m._live = signalled
sys.exit(main(sys.argv[1:]))
"""
FILE_MADE = """\
import signal, sys
import spendgate.cli.admin_keys as m
from spendgate.cli import main
real = m.SecretsFile
def signalled(*args, **kwargs):
    made = real(*args, **kwargs)
    signal.raise_signal(signal.{name})
    return made
m.SecretsFile = signalled
sys.exit(main(sys.argv[1:]))
"""
# Wraps the ledger call and the command's own output: the signal comes while the key is being
# made, once it is made, or while the result is printed to stdout.
DURING = """\
import builtins, signal, sys
import spendgate.cli.admin_keys as m
from spendgate.ledger.keys import KeyService
from spendgate.cli import main
def shown(*args, **kwargs):
    if "{when}" == "shown" and kwargs.get("file") is None:
        signal.raise_signal(signal.{name})
    return builtins.print(*args, **kwargs)
m.print = shown
real = KeyService.rotate_key
async def signalled(*args, **kwargs):
    if "{when}" == "before":
        signal.raise_signal(signal.{name})
    made = await real(*args, **kwargs)
    if "{when}" == "after":
        signal.raise_signal(signal.{name})
    return made
KeyService.rotate_key = signalled
sys.exit(main(sys.argv[1:]))
"""
SIGNALS = pytest.mark.parametrize("name", ["SIGTERM", "SIGINT"])


async def rotate_in_a_process(lab: Lab, script: str) -> subprocess.CompletedProcess[str]:
    argv = ["admin-keys", "rotate", lab.leaked.record.id, "--local", "--config", str(lab.config)]
    argv += ["--secrets-file", str(lab.tmp_path / "new.jsonl")]
    return await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", script, *argv],
        capture_output=True,
        text=True,
        check=False,
        cwd=lab.tmp_path,
    )


@SIGNALS
@pytest.mark.parametrize("script", [LOOKED_UP, FILE_MADE], ids=["looked-up", "file-made"])
def test_t_adm_08_a_signal_before_the_rotation_changes_nothing_and_leaves_no_file(
    in_lab: Callable[[Body], None], script: str, name: str
) -> None:
    async def body(lab: Lab) -> None:
        done = await rotate_in_a_process(lab, script.format(name=name))
        assert done.returncode == EXIT_UNAVAILABLE, done.stderr
        assert "interrupted; no key was changed" in done.stderr
        assert "Traceback" not in done.stderr
        assert not (lab.tmp_path / "new.jsonl").exists()  # the next run may use the same path
        keys = {k.id: k.revoked_at for k in await lab.admin_keys()}
        assert keys == {lab.ops.record.id: None, lab.leaked.record.id: None}

    in_lab(body)


@SIGNALS
@pytest.mark.parametrize("when", ["before", "after", "shown"])
def test_t_adm_08_a_signal_while_the_key_is_made_waits_for_its_secret_and_names_it(
    in_lab: Callable[[Body], None], when: str, name: str
) -> None:
    """`when`: as the ledger call starts, as it returns (before the secret is written), or while
    the result is printed."""

    async def body(lab: Lab) -> None:
        done = await rotate_in_a_process(lab, DURING.format(when=when, name=name))
        assert done.returncode == EXIT_UNAVAILABLE, done.stderr
        assert "interrupted once the rotation was done" in done.stderr
        assert "Traceback" not in done.stderr
        (new,) = [k for k in await lab.admin_keys() if k.replaces_key_id == lab.leaked.record.id]
        assert new.id in done.stderr and "new.jsonl" in done.stderr
        (line,) = (lab.tmp_path / "new.jsonl").read_text().splitlines()
        secret = str(json.loads(line)["secret"])
        assert secret.startswith(f"sga-{new.prefix}-")
        assert await lab.use(secret) == (200, 200)
        assert (await lab.record(lab.leaked.record.id)).revoked_at is not None

    in_lab(body)
