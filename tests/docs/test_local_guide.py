# ruff: noqa: S603, S607  # the tests run the guide's own commands: that is the point
"""`docs/deploy/local.md` runs: the marked code blocks of each step are executed and checked.

Blocks are marked in the Markdown by `<!-- doctest: NAME -->` on the line before the fence.
Step 1 runs in-process: `spendgate.local.guard` is wrapped so the guide's own code gets the fake
provider as its HTTP client (no socket). Step 2 runs the guide's shell and Python blocks as real
processes (`spendgate serve`, the CLI, the OpenAI and Anthropic SDKs) against the fake provider
served on a loopback port; only three things are substituted, all listed below. Step 3 needs Docker.

Substitutions (everything else is the guide's text, verbatim):
- the placeholder provider keys in the guide are accepted as they are (the fake checks no key);
- the provider base URLs in `examples/config.local.yaml` and the gateway port 8080 are rewritten to
  free loopback ports;
- `uv sync` is a no-op and `uv run X` runs X from the test's own virtualenv (no network).
"""

import contextlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest

import spendgate.local
from tests.docker_run import DockerRun
from tests.docs.servers import clean_env, free_port, only_own_ports, started
from tests.fakes import FakeUpstream

ROOT = Path(__file__).resolve().parents[2]
GUIDE = ROOT / "docs" / "deploy" / "local.md"
_BLOCK = re.compile(r"<!-- doctest: ([\w-]+) -->\n```(\w+)\n(.*?)```", re.DOTALL)
_SECRET = re.compile(r"sg-[A-Za-z0-9_-]+")
FAKE_ENV = {
    "OPENAI_API_KEY": "sk-doctest",  # pragma: allowlist secret
    "ANTHROPIC_API_KEY": "sk-ant-doctest",  # pragma: allowlist secret
}


def blocks() -> dict[str, str]:
    found = {name: code for name, _lang, code in _BLOCK.findall(GUIDE.read_text())}
    assert len(found) == len(_BLOCK.findall(GUIDE.read_text())), "duplicate doctest marker"
    return found


def test_the_guide_marks_every_block_the_tests_expect() -> None:
    assert set(blocks()) == {
        "step1", "step1-expect", "step2-env", "step2-setup", "step2-serve", "step2-key",
        "step2-python", "step2-run", "step2-usage",
        "step3-up", "step3-verify", "step3-key", "step3-use",
    }  # fmt: skip


def test_relative_links_in_the_guide_resolve() -> None:
    links = re.findall(r"\]\((?!https?:|#)([^)#]+)", GUIDE.read_text())
    assert links
    for link in links:
        assert (GUIDE.parent / link).exists(), f"broken link in the guide: {link}"


def test_the_guide_names_the_files_the_tests_write() -> None:
    text = GUIDE.read_text()
    assert "Save as `guard_demo.py`" in text and "`proxy_demo.py`" in text


# --- step 1: library mode, in process ------------------------------------------------------


def test_step1_a_call_over_the_cap_is_refused_with_budget_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeUpstream()
    real_guard = spendgate.local.guard

    def guard_on_the_fake(*args: object, **kw: object) -> spendgate.local.Guard:
        return real_guard(*args, client=fake.client(), **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(spendgate.local, "guard", guard_on_the_fake)
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_ENV["OPENAI_API_KEY"])
    monkeypatch.chdir(tmp_path)  # the guide's ledger is a relative file
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(compile(blocks()["step1"], "local.md#step1", "exec"), {"__name__": "__main__"})  # noqa: S102
    assert out.getvalue() == blocks()["step1-expect"]
    assert fake.calls == 1  # the refused call never reached the provider
    assert (tmp_path / "guide-ledger.db").exists()


# --- step 2: the local proxy, as real processes --------------------------------------------


class Workdir:
    """A scratch copy of what the guide's commands expect: `examples/config.local.yaml`, `uv`."""

    def __init__(self, path: Path, gateway: int, fake: int) -> None:
        self.path, self.gateway, self.fake = path, gateway, fake
        config = (ROOT / "examples" / "config.local.yaml").read_text()
        config = config.replace("127.0.0.1:8080", f"127.0.0.1:{gateway}")
        config = config.replace("https://api.openai.com/v1", f"http://127.0.0.1:{fake}/v1")
        config = config.replace("https://api.anthropic.com", f"http://127.0.0.1:{fake}")
        assert f":{fake}/v1" in config and f"127.0.0.1:{gateway}" in config
        (path / "examples").mkdir()
        (path / "examples" / "config.local.yaml").write_text(only_own_ports(config, gateway, fake))
        shim = path / "bin"
        shim.mkdir()
        uv = shim / "uv"
        uv.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            "  sync) exit 0 ;;\n"
            f'  run) shift; cmd="$1"; shift; exec "{Path(sys.executable).parent}/$cmd" "$@" ;;\n'
            "esac\nexit 2\n"
        )
        uv.chmod(uv.stat().st_mode | stat.S_IXUSR)
        self.env = {
            **clean_env(), **FAKE_ENV, "SPENDGATE_URL": f"http://127.0.0.1:{gateway}",
            "PATH": f"{shim}:{os.environ['PATH']}", "HOME": str(path),
        }  # fmt: skip

    def text(self, code: str) -> str:
        code = code.replace("127.0.0.1:8080", f"127.0.0.1:{self.gateway}")
        return only_own_ports(code, self.gateway, self.fake)

    def run(self, code: str, preamble: str = "") -> subprocess.CompletedProcess[str]:
        script = self.text(preamble) + self.text(code)
        return subprocess.run(
            ["bash", "-ec", script], cwd=self.path, env=self.env, capture_output=True, text=True,
            timeout=120, check=False,
        )  # fmt: skip

    def spawn(self, code: str, preamble: str, log: Path) -> subprocess.Popen[bytes]:
        with log.open("wb") as sink:
            return subprocess.Popen(
                ["bash", "-ec", self.text(preamble) + "exec " + self.text(code)],
                cwd=self.path, env=self.env, stdout=sink, stderr=subprocess.STDOUT,
            )  # fmt: skip


@contextlib.contextmanager
def fake_provider(port: int, log: Path) -> Iterator[None]:
    with log.open("wb") as sink:
        proc = subprocess.Popen(
            [sys.executable, "-m", "tests.docs.fake_provider", str(port)], cwd=ROOT,
            stdout=sink, stderr=subprocess.STDOUT,
        )  # fmt: skip
    try:
        started(proc, log, port)
        yield
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_step2_the_proxy_serves_both_sdks_and_usage_shows_the_calls(tmp_path: Path) -> None:
    guide = blocks()
    fake_port, gateway = free_port(), free_port()
    work = Workdir(tmp_path, gateway, fake_port)
    env = guide["step2-env"]
    with fake_provider(fake_port, tmp_path / "fake.log"):
        for name in ("step2-env", "step2-setup"):
            done = work.run(guide[name], env)
            assert done.returncode == 0, done.stderr
        assert "configuration ok" in done.stdout + done.stderr
        server = work.spawn(guide["step2-serve"], env, tmp_path / "serve.log")
        try:
            started(server, tmp_path / "serve.log", gateway)
            made = work.run(guide["step2-key"], env)
            assert made.returncode == 0, made.stderr
            secret = _SECRET.search(made.stdout)
            assert secret, made.stdout
            work.env["SPENDGATE_API_KEY"] = secret.group(0)
            (tmp_path / "proxy_demo.py").write_text(work.text(guide["step2-python"]))
            ran = work.run(guide["step2-run"], env)
            assert ran.returncode == 0, ran.stderr
            assert "openai ok:" in ran.stdout and "anthropic ok:" in ran.stdout
            usage = work.run(guide["step2-usage"], env)
            assert usage.returncode == 0, usage.stderr
            assert "gpt-6-luna" in usage.stdout and "claude-haiku" in usage.stdout
        finally:
            server.terminate()
            server.wait(timeout=15)


# --- step 3: Docker Compose ----------------------------------------------------------------


def copy_checkout(target: Path) -> Path:
    """The checkout as it is on disk, without what git ignores: the guide writes files into it."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    for name in filter(None, listed.split("\0")):
        if (ROOT / name).is_file():  # a tracked file can be deleted on disk
            (target / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, target / name, follow_symlinks=False)
    return target


@pytest.mark.docker
def test_step3_the_perimeter_holds(docker_run: DockerRun, tmp_path: Path) -> None:
    root = copy_checkout(tmp_path / "checkout")
    compose_dir = root / "deploy" / "compose"
    guide = blocks()
    compose_yaml = compose_dir / "compose.yaml"
    overlay = docker_run.overlay("guide", [compose_yaml], tmp_path / "run.yaml")
    # The guide's commands run as written; only these two variables keep the run to itself.
    own = {
        "COMPOSE_PROJECT_NAME": docker_run.project("guide"),
        "COMPOSE_FILE": f"{compose_yaml}:{overlay}",
    }

    def sh(
        code: str, cwd: Path = compose_dir, names: Mapping[str, str] = own
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-ec", code], cwd=cwd, env=docker_run.env({**FAKE_ENV, **names}),
            capture_output=True, text=True, timeout=900, check=False, pass_fds=(docker_run.lock,),
        )  # fmt: skip

    # What a reader gets without the overlay: resolved by Compose, not built.
    plain = sh("docker compose config --images", names={**own, "COMPOSE_FILE": str(compose_yaml)})
    assert "spendgate:core" in plain.stdout.split(), plain.stderr

    # A `.env` file beside compose.yaml changes nothing.
    (compose_dir / ".env").write_text("SPENDGATE_VARIANT=full\n")
    rendered = sh("docker compose --profile '*' config --format json").stdout
    assert json.loads(rendered)["services"]["spendgate"]["build"]["target"] == "core"
    docker_run.check("guide", rendered)

    try:
        up = sh(guide["step3-up"], root)
        assert up.returncode == 0, up.stderr
        docker_run.prove("guide")
        verify = sh(guide["step3-verify"])
        assert verify.returncode == 0, verify.stdout + verify.stderr
        assert "-> 200" in verify.stdout
        assert verify.stdout.count("the perimeter holds") == 2
        made = sh(guide["step3-key"])
        assert made.returncode == 0, made.stderr
        secret = _SECRET.search(made.stdout)
        assert secret, made.stdout
        used = sh(guide["step3-use"].replace("sg-...", secret.group(0)))
        assert used.returncode == 0, used.stdout + used.stderr
        assert "with SPENDGATE_API_KEY -> 200" in used.stdout
    finally:
        docker_run.discard("guide")
