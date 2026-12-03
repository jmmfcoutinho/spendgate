"""T-ADM-20: a bootstrap that cannot be applied in full creates no key, and no live key is stranded.

Only the run that creates a key can show its secret, and bootstrap never creates it again. So
whatever the configuration decides is decided before the first row, `check-config` says it too, and
a secret is handed over before the next key is made.
"""

import asyncio
import json
import os
import re
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from spendgate.cli import main
from spendgate.cli.client import EXIT_CONFIG, EXIT_OK, EXIT_REFUSED, EXIT_UNAVAILABLE
from spendgate.config import load
from spendgate.core.money import Money
from spendgate.gateway.bootstrap import apply_bootstrap, keys_to_create, problems
from spendgate.ledger.key_types import KeyKind
from spendgate.ledger.keys import KeyService
from spendgate.ledger.port import LedgerUnavailable
from spendgate.ledger.sqlite import SqliteLedger
from tests.integration.admin_key_rig import Lab, lab_test
from tests.integration.harness import ENV, NOW_MS, PEPPER
from tests.integration.test_bootstrap_secrets import (
    SECRET,
    Terminal,
    ledger_of,
    migrate,
    write_config,
)

GOOD = """\
bootstrap:
  scopes: [{scopes}]
  budgets:
    - {{id: monthly, scope: "org:acme", period: month, cap: "{cap}"}}
  keys:
    - {{name: first, scope: "org:acme"}}
    - {{name: ops, admin_scopes: ["usage:read", "keys:write", "budgets:write"]}}
"""
TOO_BIG = 2**63
LEDGER_FILE = "ledger.db"  # the test config's `ledger.backend.path`


def config_text(scopes: str = '"org:acme"', cap: str = "5 USD", key: str = "") -> str:
    return GOOD.format(scopes=scopes, cap=cap) + (f"    - {key}\n" if key else "")


BAD_KEYS = {
    "zero session budget": '{name: bad, scope: "org:acme", session_defaults: {budget: "0 USD"}}',
    "long name": f'{{name: {"x" * 121}, scope: "org:acme"}}',
    "no admin scope": "{name: bad, admin_scopes: []}",
    "no models": '{name: bad, scope: "org:acme", models: []}',
    "huge steps": f'{{name: bad, scope: "org:acme", session_defaults: {{max_steps: {TOO_BIG}}}}}',
    "huge session budget": (
        '{name: bad, scope: "org:acme", session_defaults: {budget: "9223372036.9 USD"}}'
    ),
}
BAD = {name: config_text(key=key) for name, key in BAD_KEYS.items()} | {
    "no org": config_text(scopes='"org:acme", "project:x"'),
    "org under org": config_text(scopes='"org:acme", "org:acme/org:b"'),
    "wrong order": config_text(scopes='"org:acme", "org:acme/user:u/project:p"'),
    "huge cap": config_text(cap="9223372036.9 USD"),
}


def rows(config: str) -> tuple[int, list[str]]:
    """(scopes, key names) in the config's ledger, opened without loading the config: a value the
    configuration itself refuses (M-21) would stop it from loading at all."""

    async def read() -> tuple[int, list[str]]:
        ledger = SqliteLedger.open(str(Path(config).with_name(LEDGER_FILE)), currency="USD")
        try:
            found = [await ledger.list_keys(kind=kind) for kind in KeyKind]
            scopes = await ledger.list_scopes(kind=None, parent_id=None, after="", limit=99)
            return len(scopes), [k.name for keys in found for k in keys]
        finally:
            ledger.close()

    return asyncio.run(read())


@pytest.mark.parametrize("case", BAD)
def test_t_adm_20_what_bootstrap_cannot_apply_is_refused_before_any_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    config = write_config(tmp_path, monkeypatch, BAD[case])
    terminal = Terminal()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stderr", terminal)
        assert migrate(config) == EXIT_CONFIG
    assert rows(config) == (0, [])
    assert not SECRET.search(terminal.getvalue())
    said = terminal.getvalue()  # "error: ...", or the file and field the configuration refuses
    assert ("error: " in said or ".yaml: bootstrap." in said) and "Traceback" not in said
    out = tmp_path / "keys.jsonl"
    assert migrate(config, "--secrets-file", str(out)) == EXIT_CONFIG and not out.exists()
    assert migrate(config) == EXIT_CONFIG  # said first, also where the secrets would have no place
    capsys.readouterr()
    assert main(["check-config", "--config", config]) == EXIT_CONFIG
    seen = capsys.readouterr()
    assert "error: bootstrap" in seen.err and "configuration ok" not in seen.out


def test_t_adm_20_bootstrap_still_judges_a_number_the_configuration_would_refuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loader refuses these first (M-21); bootstrap's own check stays as a second line."""
    key = '{name: bad, scope: "org:acme", session_defaults: {max_steps: 1}}'
    settings = load(write_config(tmp_path, monkeypatch, config_text(key=key)), env=ENV)
    assert problems(settings) == ()
    boot = settings.config.bootstrap
    huge = boot.keys[-1].session_defaults
    assert huge is not None
    keys = [*boot.keys[:-1], boot.keys[-1].model_copy(
        update={"session_defaults": huge.model_copy(update={"max_steps": TOO_BIG})}
    )]  # fmt: skip
    budgets = [boot.budgets[0].model_copy(update={"cap": Money(TOO_BIG, "USD")})]
    unchecked = boot.model_copy(update={"keys": keys, "budgets": budgets})
    config = settings.config.model_copy(update={"bootstrap": unchecked})
    assert problems(replace(settings, config=config)) == (
        "bootstrap budget monthly: cap is too large",
        "bootstrap key bad: a limit is too large",
    )


def test_t_adm_20_check_config_accepts_what_bootstrap_applies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    deep = '"org:acme", "org:acme/project:p/service:s/user:u", "org:other/user:u"'
    key = f'{{name: {"x" * 120}, scope: "org:acme", session_defaults: {{budget: "1 USD"}}}}'
    config = write_config(tmp_path, monkeypatch, config_text(scopes=deep, key=key))
    assert main(["check-config", "--config", config]) == EXIT_OK
    assert migrate(config, "--secrets-file", str(tmp_path / "keys.jsonl")) == EXIT_OK
    assert rows(config) == (7, ["first", "x" * 120, "ops"])
    capsys.readouterr()


@pytest.mark.parametrize("case", ["no org", "long name"])
def test_t_adm_20_serve_judges_what_it_applies_and_only_that(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """`serve` creates no key, so a key it would never make does not stop a running deployment."""
    config = write_config(tmp_path, monkeypatch, BAD[case])

    async def apply() -> list[str]:
        ledger = ledger_of(config)
        try:
            settings = load(config, env=ENV)
            keys = KeyService(ledger, PEPPER)
            report = await apply_bootstrap(settings, ledger, keys, NOW_MS, create_keys=False)
            return report.scopes
        finally:
            ledger.close()

    if case == "long name":
        assert asyncio.run(apply()) == ["org:acme"]
    else:
        with pytest.raises(ValueError, match="project:x"):
            asyncio.run(apply())
        assert rows(config) == (0, [])


def ledger_lost_at_the_second_key(monkeypatch: pytest.MonkeyPatch) -> None:
    real, made = KeyService.create_key_once, list[int]()

    async def second_fails(self: KeyService, *args: object, **kwargs: object) -> object:
        if made:
            raise LedgerUnavailable("the ledger went away")
        made.append(1)
        return await real(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(KeyService, "create_key_once", second_fails)


def test_t_adm_20_a_terminal_has_each_secret_before_the_next_key_is_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_config(tmp_path, monkeypatch, config_text())
    ledger_lost_at_the_second_key(monkeypatch)
    terminal = Terminal()
    monkeypatch.setattr(sys, "stderr", terminal)
    assert migrate(config) != EXIT_OK
    assert rows(config)[1] == ["first"]
    (secret,) = SECRET.findall(terminal.getvalue())
    assert f"bootstrap: created api key first (org:acme): {secret}" in terminal.getvalue()


# --- a secret that cannot be handed over -----------------------------------------------------


class BrokenTerminal(Terminal):
    def write(self, text: str) -> int:
        if SECRET.search(text):
            raise BrokenPipeError
        return super().write(text)


def test_t_adm_20_a_secret_that_cannot_be_printed_names_its_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_config(tmp_path, monkeypatch, config_text())
    terminal = BrokenTerminal()
    monkeypatch.setattr(sys, "stderr", terminal)
    assert migrate(config) == EXIT_REFUSED
    assert rows(config)[1] == ["first"]
    assert "spendgate keys rotate " in terminal.getvalue()
    assert "Traceback" not in terminal.getvalue()


def test_t_adm_20_a_line_that_was_written_is_kept_when_syncing_it_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The file then holds the only copy of a live key's secret: it is not removed."""
    config = write_config(tmp_path, monkeypatch, config_text())
    out, real = tmp_path / "keys.jsonl", os.fsync

    def no_sync(fd: int) -> None:
        if out.exists() and out.stat().st_size:
            raise OSError(28, "No space left on device")
        real(fd)

    monkeypatch.setattr(os, "fsync", no_sync)
    assert migrate(config, "--secrets-file", str(out)) == EXIT_REFUSED
    (entry,) = [json.loads(line) for line in out.read_text().splitlines()]
    assert entry["name"] == "first" and SECRET.fullmatch(entry["secret"])
    err = capsys.readouterr().err
    assert str(out) in err and re.search(r"spendgate keys rotate \S+ --local", err)
    assert rows(config)[1] == ["first"]


def test_t_adm_20_an_unwritten_file_is_removed_so_the_next_run_can_create_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = write_config(tmp_path, monkeypatch, config_text())
    out = tmp_path / "keys.jsonl"
    with monkeypatch.context() as patch:

        async def fails(self: KeyService, *_: object, **__: object) -> object:
            raise LedgerUnavailable("the ledger went away")

        patch.setattr(KeyService, "create_key_once", fails)
        assert migrate(config, "--secrets-file", str(out)) != EXIT_OK
    assert not out.exists()
    assert migrate(config, "--secrets-file", str(out)) == EXIT_OK
    capsys.readouterr()


def test_t_adm_20_the_new_files_name_is_synced_with_its_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Syncing a file does not sync its name: after a crash the line could exist under none."""
    config = write_config(tmp_path, monkeypatch, config_text())
    place = tmp_path / "safe"
    place.mkdir()
    synced, real = list[tuple[int, int]](), os.fsync

    def note(fd: int) -> None:
        info = os.fstat(fd)
        synced.append((info.st_dev, info.st_ino))
        real(fd)

    monkeypatch.setattr(os, "fsync", note)
    assert migrate(config, "--secrets-file", str(place / "keys.jsonl")) == EXIT_OK
    info = place.stat()
    assert (info.st_dev, info.st_ino) in synced
    capsys.readouterr()


SIGNALLED = """\
import signal, sys
import spendgate.gateway.bootstrap as b
from spendgate.cli import main
real = b.{step}
async def signalled(*args, **kwargs):
    signal.raise_signal(signal.{name})
    return await real(*args, **kwargs)
b.{step} = signalled
sys.exit(main(sys.argv[1:]))
"""


@pytest.mark.parametrize("name", ["SIGTERM", "SIGINT"])
@pytest.mark.parametrize(("step", "left"), [("_ensure_scope", []), ("_key", ["first"])])
def test_t_adm_20_a_signal_neither_strands_a_key_nor_leaves_an_empty_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, left: list[str], name: str
) -> None:
    """Sent as the first scope, or the first key, is made: what has started ends, nothing else is
    started, and the next run, as a Job's retry does, can use the same path when it is free."""
    config = write_config(tmp_path, monkeypatch, config_text())
    out = tmp_path / "keys.jsonl"
    argv = ["migrate", "--bootstrap", "--config", config, "--secrets-file", str(out)]
    script = SIGNALLED.format(step=step, name=name)
    done = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, "-c", script, *argv], capture_output=True, text=True, check=False
    )
    assert done.returncode == EXIT_UNAVAILABLE, done.stderr
    assert "interrupted" in done.stderr and "Traceback" not in done.stderr
    lines = out.read_text().splitlines() if out.exists() else []
    assert [json.loads(line)["name"] for line in lines] == left == rows(config)[1]
    assert out.exists() is bool(left)
    rest = tmp_path / "rest.jsonl"
    assert migrate(config, "--secrets-file", str(rest)) == EXIT_OK
    assert sorted(rows(config)[1]) == ["first", "ops"]


# --- two runs at once ------------------------------------------------------------------------


@lab_test
async def test_t_adm_20_two_runs_at_once_create_each_key_once(lab: Lab) -> None:
    """Both have looked and found no key; only one of them may create it."""
    config = lab.config.read_text() + '    - {name: new, scope: "org:acme"}\n'
    lab.config.write_text(config)
    settings = load(lab.config, env=lab.env)
    both = [g.ledger for g in lab.gateways]
    looked = asyncio.Barrier(2)

    async def run(n: int) -> list[str]:
        keys = KeyService(both[n], PEPPER)
        real = keys.create_key_once

        async def together(*args: object, **kwargs: object) -> object:
            await looked.wait()
            return await real(*args, **kwargs)  # type: ignore[arg-type]

        lab.monkeypatch.setattr(keys, "create_key_once", together)
        assert await keys_to_create(settings, both[n]) == ["new (org:acme)"]
        report = await apply_bootstrap(settings, both[n], keys, lab.clock.now())
        return [k.name for k in report.keys]

    made = await asyncio.gather(run(0), run(1))
    assert sorted(made) == [[], ["new"]]
    assert [k.name for k in await lab.ledger.list_keys()].count("new") == 1
