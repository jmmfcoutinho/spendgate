"""The price workflows' shell steps: source text is no workflow command, and one passing error does
not fail the run. `git` and `sleep` are shell functions, so nothing is fetched and nothing waits.
"""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
BASH = shutil.which("bash") or "/bin/bash"
WORKFLOWS = ("price-watch.yml", "prices.yml")


def runs(name: str) -> list[str]:
    doc = yaml.safe_load((REPO / ".github/workflows" / name).read_text("utf-8"))
    return [s["run"] for job in doc["jobs"].values() for s in job["steps"] if "run" in s]


def steps_with_source_text(name: str) -> list[str]:
    found = [r for r in runs(name) if "python scripts/" in r]
    assert len(found) == {"price-watch.yml": 4, "prices.yml": 1}[name]
    return found


@pytest.mark.parametrize("name", WORKFLOWS)
def test_every_step_that_prints_source_text_stops_workflow_commands_first(name: str) -> None:
    for run in steps_with_source_text(name):
        code = [ln.strip() for ln in run.splitlines() if not ln.strip().startswith("#")]
        assert code[:2] == ['token="$(openssl rand -hex 16)"', 'echo "::stop-commands::$token"']
        assert "token" not in "".join(code[2:]) and "echo" not in "".join(code[2:])


@pytest.mark.parametrize("name", WORKFLOWS)
@pytest.mark.parametrize(("openssl", "ran"), [("echo fake", True), ("return 127", False)])
def test_a_step_without_a_token_prints_no_source_text(
    name: str, openssl: str, ran: bool, tmp_path: Path
) -> None:
    (tmp_path / "proposal").mkdir()
    (tmp_path / "proposal" / "body.md").write_text("", encoding="utf-8")
    fakes = f"openssl() {{ {openssl}; }}\nuv() {{ echo source text; }}\n"
    env = {"RUNNER_TEMP": str(tmp_path), "PATH": "/usr/bin:/bin"}
    env["GITHUB_STEP_SUMMARY"] = str(tmp_path / "summary")
    for step in steps_with_source_text(name):
        argv = [BASH, "--noprofile", "--norc", "-e", "-c", fakes + step]
        done = subprocess.run(argv, env=env, capture_output=True, text=True, check=False)  # noqa: S603
        assert done.stdout == ("::stop-commands::fake\nsource text\n" if ran else "")
        assert (done.returncode == 0) == ran


def resolve(name: str, tmp_path: Path, answers: str) -> tuple[int, str, str]:
    """The step that resolves LiteLLM's commit, under the runner's `bash -e`."""
    (step,) = [r for r in runs(name) if "ls-remote" in r]
    out, asked = tmp_path / "output", tmp_path / "asked"
    fakes = f"""
git() {{ echo x >> {asked}; n=$(wc -l < {asked}); set -- {answers}
  case "${{!n}}" in
    sha) printf '%040d\\trefs/heads/main\\n' 7;; junk) echo 'x y';; *) return 128;;
  esac; }}
sleep() {{ echo "slept $1"; }}
"""
    env = {"GITHUB_OUTPUT": str(out), "PATH": "/usr/bin:/bin"}
    argv = [BASH, "--noprofile", "--norc", "-e", "-c", fakes + step]
    done = subprocess.run(argv, env=env, capture_output=True, text=True, check=False)  # noqa: S603
    return done.returncode, done.stdout, out.read_text("utf-8") if out.exists() else ""


@pytest.mark.parametrize("name", WORKFLOWS)
def test_one_failure_to_resolve_the_litellm_commit_is_tried_again(
    name: str, tmp_path: Path
) -> None:
    code, printed, output = resolve(name, tmp_path, "down junk down sha")
    assert (code, printed) == (0, "slept 2\nslept 4\nslept 8\n")
    assert output == "sha=" + "7".rjust(40, "0") + "\n"


@pytest.mark.parametrize("name", WORKFLOWS)
def test_a_litellm_commit_that_never_resolves_fails_the_step(name: str, tmp_path: Path) -> None:
    """A guard, true before too: a retry must not turn no answer into an empty commit."""
    code, _, output = resolve(name, tmp_path, "down down down junk sha")
    assert (code, output) == (1, "")
