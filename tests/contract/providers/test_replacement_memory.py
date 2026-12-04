"""Bedrock credential replacements do not grow the process's memory (issue #175).

Each replacement resolves the AWS chain anew. In 0.7.0 it did so in a new botocore session, which
parsed botocore's data files again (the STS client of an assumed role or a web identity): resident
memory went from about 96 MB to about 290 MB over 1,000 replacements, and stayed there. Only HTTP
is faked (tests/fakes/identity.py), as in test_rejected_credentials.py.

Each credential kind is measured in a process of its own: memory a process has once taken, it keeps,
so a kind measured after another would find the room already taken. Marked `memory`
(`make test-memory`): a few hundred replacements take a few seconds each.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.contract.providers.test_rejected_credentials import PAUSE_SECONDS, Rig, bedrock, clock
from tests.fakes import identity

pytestmark = [
    pytest.mark.memory,
    pytest.mark.skipif(sys.platform != "linux", reason="reads /proc/self/statm"),
]

KINDS = ["assume_role_profile", "web_identity", "instance_role"]
WARM_UP = 20  # botocore loads its data the first time, whatever the fix
ROUNDS = 300
# 0.7.0 grew by about 100 MB over the first 100 replacements of a role and by 180 MB over 500.
GROWTH_MB = 25
_CHILD = "SPENDGATE_TEST_MEMORY_CHILD"  # set in the process that measures


def rss_mb() -> float:
    pages = int(Path("/proc/self/statm").read_text().split()[1])
    return pages * os.sysconf("SC_PAGE_SIZE") / 2**20


async def replace_once(rig: Rig, expected: int) -> None:
    clock.moved += PAUSE_SECONDS + 1
    rig.answer(403, "ExpiredTokenException")
    await rig.settled()
    assert await rig.sent() == str(expected)  # really replaced, not taken from a cache


@pytest.mark.parametrize("kind", KINDS)
def test_t_idn_08_bedrock_replacements_do_not_grow_the_process_memory(kind: str) -> None:
    """Runs `test_measure` for `kind` in a new interpreter and passes on its verdict."""
    run = subprocess.run(  # noqa: S603 - this interpreter, this file, a fixed test id
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-s",
            "-p",
            "no:randomly",
            "-p",
            "no:cacheprovider",
            "-m",
            "memory",
            f"{__file__}::test_measure[asyncio-{kind}]",
        ],
        env={**os.environ, _CHILD: "1"},
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )
    print(next((line for line in run.stdout.splitlines() if "MB, then" in line), run.stdout))
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-3000:]


@pytest.mark.anyio
@pytest.mark.skipif(_CHILD not in os.environ, reason="measured in a process of its own")
@pytest.mark.parametrize("kind", KINDS)
async def test_measure(kind: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    identity.clean_env(monkeypatch, tmp_path)
    clock.moved = 0
    rig = bedrock(monkeypatch, tmp_path, kind)
    assert await rig.sent() == "1"
    for n in range(WARM_UP):
        await replace_once(rig, n + 2)
    start = rss_mb()
    for n in range(ROUNDS):
        await replace_once(rig, WARM_UP + n + 2)
    grown = rss_mb() - start
    print(f"{kind}: {start:.0f} MB, then +{grown:.1f} MB over {ROUNDS} replacements")
    assert grown < GROWTH_MB
