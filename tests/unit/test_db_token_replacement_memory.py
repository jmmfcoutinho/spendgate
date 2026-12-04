"""RDS IAM database token replacements do not grow the process's memory.

After a failed database login, the next `rds_iam` token is signed by a client made anew: a new
botocore session, its RDS client, and the credentials the chain resolves from nothing. Each new
session used to parse botocore's data files again (the RDS service model, and the STS client of an
assumed role or a web identity), and resident memory kept what they took. Only HTTP is faked
(tests/fakes/identity.py), as in test_postgres_auth.py.

Each credential kind is measured in a process of its own: memory a process has once taken, it keeps,
so a kind measured after another would find the room already taken. Marked `memory`
(`make test-memory`): a few hundred replacements take a few seconds each.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from spendgate.ledger.postgres_auth import rds_fetch
from tests.fakes import identity

pytestmark = [
    pytest.mark.memory,
    pytest.mark.skipif(sys.platform != "linux", reason="reads /proc/self/statm"),
]

DSN = "postgresql://spendgate@db.example.test:6432/spendgate?sslmode=verify-full"
KINDS = ["assume_role_profile", "web_identity", "instance_role"]
WARM_UP = 20  # botocore loads its data the first time, whatever the fix
ROUNDS = 300
GROWTH_MB = 25
_CHILD = "SPENDGATE_TEST_MEMORY_CHILD"  # set in the process that measures


def rss_mb() -> float:
    pages = int(Path("/proc/self/statm").read_text().split()[1])
    return pages * os.sysconf("SC_PAGE_SIZE") / 2**20


@pytest.mark.parametrize("kind", KINDS)
def test_t_idn_08_rds_token_replacements_do_not_grow_the_process_memory(kind: str) -> None:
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
            f"{__file__}::test_measure[{kind}]",
        ],
        env={**os.environ, _CHILD: "1"},
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )
    print(next((line for line in run.stdout.splitlines() if "MB, then" in line), run.stdout))
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-3000:]


@pytest.mark.skipif(_CHILD not in os.environ, reason="measured in a process of its own")
@pytest.mark.parametrize("kind", KINDS)
def test_measure(kind: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    idp = identity.Idp()
    identity.clean_env(monkeypatch, tmp_path)
    identity.set_env(monkeypatch, identity.aws_env(kind, tmp_path))
    identity.use_aws(monkeypatch, idp)
    fetch = rds_fetch(DSN, "eu-west-1")

    def replace_once() -> None:
        token, _ = fetch(True)
        assert f"{identity.TOKEN}-{idp.issued}" in token  # really replaced, not from a cache

    fetch(False)
    for _ in range(WARM_UP):
        replace_once()
    start = rss_mb()
    for _ in range(ROUNDS):
        replace_once()
    grown = rss_mb() - start
    print(f"{kind}: {start:.0f} MB, then +{grown:.1f} MB over {ROUNDS} replacements")
    assert grown < GROWTH_MB
