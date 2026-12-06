"""The README quickstart runs as written, against the fake provider, with no real key or network.

A block is executable when the line before its fence is an HTML comment `<!-- doctest: KIND -->`:

- `file NAME`: written to NAME in a scratch directory.
- `shell`: run with bash in that directory; exported variables carry over to later blocks.
- `serve`: started in the background (`spendgate serve`).
- `shell` blocks that run `migrate --bootstrap` print the data key; the test reads it from stderr.
  Their stderr is a pseudo-terminal, as in the reader's shell: `migrate --bootstrap` prints a
  secret only to a terminal (ADR-0032).
- `python`: run in a fresh interpreter against the running proxy.
- `library`: run in this process with the local guard pointed at the fake provider.

Only these are substituted: the provider address (the fake's), the data and admin loopback
ports, and the `sg-...` placeholder, which becomes the key the proxy printed. Everything else is
the README's text, so a renamed command, flag, config key or import breaks this test.

The proxy and the fake provider run as subprocesses on 127.0.0.1: the suite's socket guard only
covers this process, and the guard exists so tests cannot reach the internet, which these never
do. The in-process library block opens no socket at all.
"""

import contextlib
import os
import pty
import re
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

import spendgate.local
from tests.docs.servers import clean_env, free_port, only_own_ports, started
from tests.fakes import FakeUpstream
from tests.integration.harness import NOW_MS

REPO = Path(__file__).resolve().parents[2]
README = REPO / "README.md"
MARKER = re.compile(r"^<!-- doctest: (\w+)(?: (\S+))? -->$")
KEY_LINE = re.compile(r"created api key quickstart \(org:demo\): (sg-\S+)")
REAL_UPSTREAM = "https://api.openai.com/v1"
README_PORT = "127.0.0.1:8080"
README_ADMIN_PORT = "127.0.0.1:8081"
PLACEHOLDER_KEY = "sg-..."

SHIM = (
    "#!/bin/sh\n"
    "exec {python} -c 'import sys; from spendgate.cli import main; sys.exit(main())' \"$@\"\n"
)
BASH = shutil.which("bash") or "/bin/bash"


@contextlib.contextmanager
def terminal() -> Iterator[tuple[int, bytearray]]:
    """A pseudo-terminal: the child writes to the first fd, the bytes it wrote fill the second
    once the block ends. A thread drains it, so a long output never blocks the child."""
    controller, tty = pty.openpty()
    out = bytearray()

    def drain() -> None:
        with contextlib.suppress(OSError):  # EIO: every writer closed the terminal
            while chunk := os.read(controller, 4096):
                out.extend(chunk)

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        yield tty, out
    finally:
        os.close(tty)
        reader.join(timeout=10)
        os.close(controller)


@dataclass(frozen=True)
class Block:
    kind: str
    arg: str | None
    text: str


def parse_blocks(text: str) -> list[Block]:
    lines, blocks, i = text.splitlines(), [], 0
    while i < len(lines):
        found = MARKER.match(lines[i])
        i += 1
        if not found:
            continue
        while lines[i].strip() == "":
            i += 1
        assert lines[i].startswith("```"), f"{found.group(0)} must be followed by a fenced block"
        i += 1
        body = []
        while not lines[i].startswith("```"):
            body.append(lines[i])
            i += 1
        blocks.append(Block(found.group(1), found.group(2), "\n".join(body) + "\n"))
    return blocks


BLOCKS = parse_blocks(README.read_text())


def test_the_readme_marks_every_kind_of_block_the_runner_understands() -> None:
    kinds = [b.kind for b in BLOCKS]
    for needed in ("file", "shell", "serve", "python", "library"):
        assert needed in kinds, f"README lost its `doctest: {needed}` block"
    assert set(kinds) <= {"file", "shell", "serve", "python", "library"}


class Stack:
    """The scratch directory, the environment and the background processes of one run."""

    def __init__(self, tmp: Path) -> None:
        self.dir = tmp / "work"
        self.dir.mkdir()
        shim = tmp / "bin"
        shim.mkdir()
        (shim / "spendgate").write_text(SHIM.format(python=sys.executable))
        (shim / "spendgate").chmod(0o755)
        self.fake_port, self.port, self.admin_port = free_port(), free_port(), free_port()
        self.env = clean_env() | {
            "SPENDGATE_URL": f"http://127.0.0.1:{self.admin_port}",
            "PATH": f"{shim}:{os.environ['PATH']}",
            "HOME": str(tmp),
        }
        self.procs: list[subprocess.Popen[str]] = []
        self.secret = ""

    def _spawn(
        self, argv: list[str], *, cwd: Path, env: dict[str, str], log: str
    ) -> tuple[subprocess.Popen[str], Path]:
        path = self.dir.parent / f"{log}.log"
        with path.open("w") as sink:
            proc = subprocess.Popen(  # noqa: S603 - argv built here, no shell from README text
                argv, text=True, start_new_session=True, cwd=cwd, env=env,
                stdout=subprocess.DEVNULL, stderr=sink,
            )  # fmt: skip
        self.procs.append(proc)
        return proc, path

    def start_fake(self) -> None:
        argv = [sys.executable, "-m", "tests.docs.fake_provider", str(self.fake_port)]
        proc, log = self._spawn(argv, cwd=REPO, env=self.env, log="fake")
        started(proc, log, self.fake_port)

    def adapt(self, text: str) -> str:
        text = (
            text.replace(REAL_UPSTREAM, f"http://127.0.0.1:{self.fake_port}/v1")
            .replace(README_PORT, f"127.0.0.1:{self.port}")
            .replace(README_ADMIN_PORT, f"127.0.0.1:{self.admin_port}")
        )
        return only_own_ports(text, self.fake_port, self.port, self.admin_port)

    def shell(self, script: str) -> str:
        """Run a block, stderr on a terminal; keep the variables it exported. Returns its stdout."""
        dump = self.dir / "env.dump"
        full = f"set -e\n{script}\nenv -0 > {dump}\n"
        with terminal() as (tty, err):
            done = subprocess.run(  # noqa: S603
                [BASH, "-c", full], cwd=self.dir, env=self.env, stdout=subprocess.PIPE,
                stderr=tty, text=True, timeout=120, check=False,
            )  # fmt: skip
        stderr = err.decode(errors="replace")
        assert done.returncode == 0, f"README shell block failed:\n{script}\n{stderr}"
        if found := KEY_LINE.search(stderr):  # `migrate --bootstrap` prints it once (SR-08)
            self.secret = found.group(1)
        self.env = dict(item.split("=", 1) for item in dump.read_text().split("\0") if "=" in item)
        return done.stdout

    def serve(self, script: str) -> None:
        commands = "\n".join(
            line for line in script.splitlines() if line.strip() and not line.startswith("#")
        )
        argv = [BASH, "-c", f"exec {commands}"]
        proc, self.serve_log = self._spawn(argv, cwd=self.dir, env=self.env, log="serve")
        started(proc, self.serve_log, self.admin_port)  # the README's admin listener
        started(proc, self.serve_log, self.port)

    def python(self, code: str) -> str:
        code = code.replace(PLACEHOLDER_KEY, self.secret)
        done = subprocess.run(  # noqa: S603
            [sys.executable, "-c", code], cwd=self.dir, env=self.env, capture_output=True,
            text=True, timeout=120, check=False,
        )  # fmt: skip
        assert done.returncode == 0, f"README python block failed:\n{done.stderr}"
        return done.stdout

    def stop(self) -> None:
        for proc in reversed(self.procs):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
        for proc in self.procs:
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[Stack]:
    s = Stack(tmp_path)
    try:
        yield s
    finally:
        s.stop()


def test_proxy_quickstart_runs_end_to_end(stack: Stack) -> None:
    stack.start_fake()
    outputs: list[str] = []
    for block in BLOCKS:
        match block.kind:
            case "file":
                assert block.arg is not None
                (stack.dir / block.arg).write_text(stack.adapt(block.text))
            case "shell":
                outputs.append(stack.shell(stack.adapt(block.text)))
            case "serve":
                stack.serve(stack.adapt(block.text))
            case "python":
                outputs.append(stack.python(stack.adapt(block.text)))
    said = stack.serve_log.read_text()
    assert not KEY_LINE.search(said), "serve printed a key secret (SR-08)"
    # The python block printed the model's reply; the usage block shows the money it settled.
    assert outputs[-2].strip(), "the client block printed nothing"
    assert "gpt-6-luna" in outputs[-1], f"usage did not report the call:\n{outputs[-1]}"


def test_library_quickstart_runs_against_the_fake_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeUpstream()
    made: list[spendgate.local.Guard] = []
    real = spendgate.local.guard

    def guard(*args: object, **kwargs: object) -> spendgate.local.Guard:
        g = real(*args, client=fake.client(), now_ms=lambda: NOW_MS, **kwargs)  # type: ignore[arg-type]
        made.append(g)
        return g

    monkeypatch.setattr(spendgate.local, "guard", guard)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")  # pragma: allowlist secret
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(tmp_path))
    (block,) = (b for b in BLOCKS if b.kind == "library")
    try:
        exec(compile(block.text, "README.md (library)", "exec"), {"__name__": "readme"})  # noqa: S102
    finally:
        for g in made:
            g.close()
    assert made, "the library block never called spendgate.local.guard"
    assert [r.path for r in fake.requests] == ["/v1/chat/completions"]
