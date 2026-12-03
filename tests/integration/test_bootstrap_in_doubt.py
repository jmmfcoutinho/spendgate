"""T-ADM-20 and T-ADM-22: a key whose COMMIT nobody answered, a run that is interrupted early, and
two runs that race, end in words that say what to do."""

import asyncio
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from spendgate.cli import main
from spendgate.cli.client import EXIT_OK, EXIT_REFUSED, EXIT_UNAVAILABLE
from spendgate.gateway import bootstrap as gateway_bootstrap
from spendgate.ledger.engine import LedgerEngine
from spendgate.ledger.key_types import NewKey
from spendgate.ledger.keys import KeyService
from spendgate.ledger.port import ConflictError, LedgerUnavailable
from tests.integration.admin_key_rig import SECRET, Lab, lab_test
from tests.integration.test_bootstrap_secrets import write_config
from tests.integration.test_bootstrap_stranded_keys import config_text, rows

LATE = '    - {name: late, admin_scopes: ["usage:read"]}\n    - {name: app, scope: "org:acme"}\n'


def configure(lab: Lab, keys: str = LATE) -> None:
    text = lab.config.read_text()
    head = text[: text.index("bootstrap:")]
    lab.config.write_text(f'{head}bootstrap:\n  scopes: ["org:acme"]\n  keys:\n{keys}')


async def run(lab: Lab, name: str) -> tuple[int, str]:
    argv = ["migrate", "--bootstrap", "--config", str(lab.config)]
    argv += ["--secrets-file", str(lab.tmp_path / name)]
    code = await asyncio.to_thread(main, argv)
    return code, lab.capsys.readouterr().err


def lost(method: str) -> Callable[..., object]:
    """The change is made and the answer to its COMMIT never comes."""
    real = getattr(KeyService, method)

    async def call(self: KeyService, *args: object, **kw: object) -> NewKey:
        await real(self, *args, **kw)
        raise LedgerUnavailable("ledger connection lost during COMMIT")

    return call


def never(method: str) -> Callable[..., object]:
    async def call(self: KeyService, *_: object, **__: object) -> NewKey:
        raise LedgerUnavailable("ledger error: no connection")

    return call


@lab_test
async def test_t_adm_20_a_key_whose_commit_was_not_answered_is_found_and_named(lab: Lab) -> None:
    configure(lab)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(KeyService, "create_key_once", lost("create_key_once"))
        code, err = await run(lab, "one")
    (late,) = [k for k in await lab.admin_keys() if k.name == "late"]
    assert code == EXIT_REFUSED and "Traceback" not in err
    assert f"`spendgate admin-keys rotate {late.id} --local`" in err
    assert not (lab.tmp_path / "one").exists()
    _, secret = await lab.rotate(late.id)  # what it says to do works
    assert await lab.use(secret) == (200, 200)


@lab_test
async def test_t_adm_20_a_key_that_was_not_made_is_not_claimed(lab: Lab) -> None:
    configure(lab)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(KeyService, "create_key_once", never("create_key_once"))
        code, err = await run(lab, "one")
    assert code == EXIT_UNAVAILABLE and "late" in err and "run it again" in err
    assert "rotate" not in err
    assert (await run(lab, "two"))[0] == EXIT_OK
    assert len((lab.tmp_path / "two").read_text().splitlines()) == 2


@lab_test
async def test_t_adm_20_when_the_ledger_stays_away_it_says_that_it_does_not_know(lab: Lab) -> None:
    configure(lab)
    real, calls = LedgerEngine.list_keys, list[int]()

    async def away(self: LedgerEngine, *args: object, **kw: object) -> object:
        calls.append(1)
        if len(calls) <= 3:  # what the run itself reads before it makes the key
            return await real(self, *args, **kw)  # type: ignore[arg-type]
        raise LedgerUnavailable("ledger error: no connection")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gateway_bootstrap, "LOOK_PAUSE_S", 0)
        patch.setattr(KeyService, "create_key_once", lost("create_key_once"))
        patch.setattr(LedgerEngine, "list_keys", away)
        code, err = await run(lab, "one")
    assert code == EXIT_UNAVAILABLE and "may or may not have been created" in err and "late" in err
    assert len(calls) == 3 + gateway_bootstrap.LOOK_ATTEMPTS


@lab_test
async def test_t_adm_20_a_run_that_creates_nothing_names_the_keys_there_are(lab: Lab) -> None:
    """The run after a lost one finds the key and creates nothing: that alone is no success."""
    configure(lab)
    assert (await run(lab, "one"))[0] == EXIT_OK
    late = next(k for k in await lab.admin_keys() if k.name == "late")
    (app,) = await lab.ledger.list_keys()
    code, err = await run(lab, "two")
    assert code == EXIT_OK and not SECRET.search(err)
    assert f"late: spendgate admin-keys rotate {late.id} --local" in err
    assert f"app: spendgate keys rotate {app.id} --local" in err
    await lab.admin("revoke", late.id)
    assert late.id not in (await run(lab, "three"))[1]  # a stopped key needs no secret


@lab_test
async def test_t_adm_22_a_rotation_whose_commit_was_not_answered_names_the_new_key(
    lab: Lab,
) -> None:
    key, path = lab.leaked.record.id, lab.tmp_path / "s"
    argv = ("admin-keys", "rotate", key, "--secrets-file", str(path))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(gateway_bootstrap, "LOOK_PAUSE_S", 0)
        patch.setattr(KeyService, "rotate_key", lost("rotate_key"))
        code, out, err = await lab.cli(*argv)
    (made,) = [k for k in await lab.admin_keys() if k.replaces_key_id == key]
    assert code == EXIT_REFUSED and not out and "Traceback" not in err
    assert f"`spendgate admin-keys rotate {made.id} --local`" in err and not path.exists()
    assert "no key was changed" not in err


@lab_test
async def test_t_adm_22_a_rotation_that_was_not_made_names_no_older_replacement(lab: Lab) -> None:
    key = lab.leaked.record.id
    older, _ = await lab.rotate(key, "--grace-seconds", "600")
    lab.clock.advance(1_000)
    argv = ("admin-keys", "rotate", key, "--secrets-file", str(lab.tmp_path / "s"))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(KeyService, "rotate_key", never("rotate_key"))
        code, _, err = await lab.cli(*argv)
    assert code == EXIT_UNAVAILABLE and older["id"] not in err
    assert "admin-keys list --local" in err


# --- interrupted before it has begun ---------------------------------------------------------

EARLY = """\
import signal, sys
import {module} as m
from spendgate.cli import main
real = m.{step}
def signalled(*args, **kwargs):
    signal.raise_signal(signal.{name})
    return real(*args, **kwargs)
m.{step} = signalled
sys.exit(main(sys.argv[1:]))
"""
STEPS = [
    ("spendgate.cli.serve", "load_settings"),
    ("spendgate.cli.serve", "open_runtime"),
    ("spendgate.ledger.migrations", "load"),
    ("spendgate.cli.bootstrap", "keys_to_create"),
]


@pytest.mark.parametrize("name", ["SIGTERM", "SIGINT"])
@pytest.mark.parametrize(("module", "step"), STEPS)
def test_t_adm_20_an_early_signal_is_no_success_and_makes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: str, step: str, name: str
) -> None:
    config, out = write_config(tmp_path, monkeypatch, config_text()), tmp_path / "keys.jsonl"
    argv = ["migrate", "--bootstrap", "--config", config, "--secrets-file", str(out)]
    script = EARLY.format(module=module, step=step, name=name)
    done = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, "-c", script, *argv], capture_output=True, text=True, check=False
    )
    assert done.returncode == EXIT_UNAVAILABLE, done.stderr
    assert "interrupted" in done.stderr and "Traceback" not in done.stderr
    assert not out.exists() and rows(config) == (0, [])  # it ended there, not at the first key
    assert main(argv) == EXIT_OK and len(out.read_text().splitlines()) == 2


# --- two runs at once ------------------------------------------------------------------------


@lab_test
async def test_t_adm_20_the_loser_of_a_race_for_scopes_and_budgets_carries_on(lab: Lab) -> None:
    """Both look and find neither; the other run makes them first."""
    configure(lab)
    text = lab.config.read_text().replace('["org:acme"]', '["org:acme", "org:new"]')
    text = text.replace("  keys:\n", (
        '  budgets:\n    - {id: b, scope: "org:new", period: none, cap: "1 USD"}\n  keys:\n'
    ))  # fmt: skip
    lab.config.write_text(text)
    scope, budget = LedgerEngine.create_scope, LedgerEngine.create_budget

    async def scope_lost(self: LedgerEngine, *args: object, **kw: object) -> object:
        await scope(self, *args, **kw)  # type: ignore[arg-type]
        return await scope(self, *args, **kw)  # type: ignore[arg-type]

    async def budget_lost(self: LedgerEngine, *args: object, **kw: object) -> object:
        await budget(self, *args, **kw)  # type: ignore[arg-type]
        return await budget(self, *args, **kw)  # type: ignore[arg-type]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(LedgerEngine, "create_scope", scope_lost)
        patch.setattr(LedgerEngine, "create_budget", budget_lost)
        code, err = await run(lab, "one")
    assert code == EXIT_OK, err
    assert len((lab.tmp_path / "one").read_text().splitlines()) == 2
    org = await lab.ledger.find_scope("org:new")
    assert org is not None
    (made,) = await lab.ledger.totals(org.id, lab.clock.now())
    assert made.budget_id == "bootstrap-b"


@lab_test
async def test_t_adm_20_any_other_conflict_is_one_line(lab: Lab) -> None:
    configure(lab)

    async def conflict(self: KeyService, *_: object, **__: object) -> NewKey:
        raise ConflictError("could not find a free key prefix")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(KeyService, "create_key_once", conflict)
        code, err = await run(lab, "one")
    assert code == EXIT_REFUSED and "error: conflict: could not find a free key prefix" in err
    assert "Traceback" not in err
