"""scripts/check_pull_request.py: what a pull request description and its changelog must carry."""

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts/check_pull_request.py"
TEMPLATE = (REPO / ".github/pull_request_template.md").read_text("utf-8")
GIT = shutil.which("git") or "/usr/bin/git"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_pull_request", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pr = load()
HEADINGS: list[str] = list(pr.sections(TEMPLATE))
ITEMS: list[str] = [item for _, item in pr.items(pr.sections(TEMPLATE)["Checklist"])]
TEXT = "The hold is sized from the resolved ceiling."


def body(**override: str) -> str:
    """A filled-in description; `override` replaces the text of a section."""
    given = {heading: TEXT for heading in HEADINGS}
    given["ADR"] = "n/a"
    given["Checklist"] = "\n".join(f"- [x] {item}" for item in ITEMS)
    given.update(override)
    return "".join(f"## {heading}\n\n{text}\n\n" for heading, text in given.items())


def problems(text: str) -> list[str]:
    found: list[str] = pr.body_problems(text, TEMPLATE)
    return found


def test_the_template_has_the_sections_and_the_changelog_line() -> None:
    names = "What and why|Rule or target affected|Tests|Gate output|ADR|Documents|Checklist"
    assert "|".join(HEADINGS) == names
    assert pr.CHANGELOG_ITEM in ITEMS


def test_a_filled_in_description_passes_with_either_line_ending() -> None:
    assert problems(body()) == []
    assert problems(body().replace("\n", "\r\n")) == []


@pytest.mark.parametrize("text", ["", "   \n", "Fixes it.", f"```text\n{body()}```\n"])
def test_an_empty_free_form_or_fenced_description_fails_everywhere(text: str) -> None:
    assert len(problems(text)) == len(HEADINGS) + len(ITEMS)


def test_the_template_as_it_comes_fails_on_every_section_and_item() -> None:
    found = problems(TEMPLATE)
    for name in (*HEADINGS[:-1], *ITEMS):
        assert any(f'{name}"' in problem for problem in found), name


@pytest.mark.parametrize("heading", HEADINGS)
@pytest.mark.parametrize("text", ["", "<!-- a comment -->", "TODO", "*TBD*", "..."])
def test_a_section_left_unfilled_fails(heading: str, text: str) -> None:
    assert problems(body(**{heading: text}))


def test_text_hidden_by_an_unclosed_comment_does_not_count() -> None:
    assert problems(body(Tests="<!-- " + TEXT))


@pytest.mark.parametrize("heading", HEADINGS)
def test_a_missing_or_renamed_section_fails(heading: str) -> None:
    missing = f'section "## {heading}" is missing'
    assert missing in problems(body().replace(f"## {heading}\n", f"## Not {heading}\n"))
    assert missing in problems(body().replace(f"## {heading}\n", f"### {heading}\n"))


@pytest.mark.parametrize("heading", [h for h in HEADINGS if h not in {"ADR", "Checklist"}])
def test_only_the_adr_section_may_say_just_not_applicable(heading: str) -> None:
    assert problems(body(**{heading: "n/a"}))
    assert problems(body(**{heading: "None."}))
    assert problems(body(**{heading: "None: no code change in this commit."})) == []


def test_a_heading_quoted_in_a_code_fence_is_text() -> None:
    assert problems(body(Tests="```\n## Tests\n```")) == []
    quoted = "````\n```\n## Documents\n\nNone.\n```\n````\n\n## Other\n"
    text = body().replace("## Documents\n", quoted)
    assert problems(text) == ['section "## Documents" is missing']


@pytest.mark.parametrize("item", ITEMS)
def test_a_checklist_item_is_ticked_or_says_why_not(item: str) -> None:
    def answered(line: str) -> list[str]:
        lines = [f"- [x] {i}" if i != item else line for i in ITEMS]
        return problems(body(Checklist="\n".join(lines)))

    assert answered(f"- [X] {item}") == []
    assert answered(f"- [x] {item} (with an upgrade note)") == []
    assert answered(f"- [ ] {item} (n/a: contribution rules only)") == []
    assert answered(f"- [ ] {item}")
    assert answered(f"- [ ] {item} (n/a)")
    assert answered(f"- [ ] {item} (n/a: no)")
    assert answered(f"<!-- - [x] {item} -->")
    assert answered("- [x] Something else")


BEFORE = (
    "# Changelog\n\n## [Unreleased]\n\n### Fixed\n\n- Old.\n\n## [1.0.0] - 2026-01-01\n\n- X.\n"
)
ADDED = BEFORE.replace("- Old.\n", "- Old.\n- New.\n")
SRC = ["src/spendgate/core/cost.py", "tests/unit/test_cost.py"]
NO_ENTRY = f"- [ ] {pr.CHANGELOG_ITEM} (n/a: comment only, no behaviour)"


def changelog(
    paths: list[str], after: str = BEFORE, author: str = "ada", text: str = body()
) -> list[str]:
    found: list[str] = pr.changelog_problems(paths, author, text, BEFORE, after)
    return found


def test_a_source_change_without_a_changelog_entry_fails() -> None:
    assert changelog(SRC)
    assert changelog(SRC, ADDED) == []
    assert changelog(["tests/unit/test_cost.py", "docs/operations.md"]) == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("- Old.\n", "- Old.\n\n\n"),  # blank lines
        ("### Fixed\n", "### Changed\n\n### Fixed\n"),  # a heading
        ("- Old.\n", "- Old.\n- Old.\n"),  # a line that was already there
        ("- Old.\n", "- Old.\n<!-- - New. -->\n"),  # a comment
        ("- X.\n", "- X.\n- New.\n"),  # in a released section
        ("- Old.\n", ""),  # a removal
    ],
)
def test_an_edit_that_adds_no_unreleased_entry_does_not_count(old: str, new: str) -> None:
    assert changelog(SRC, BEFORE.replace(old, new))


def test_an_entry_under_a_version_the_pull_request_adds_counts() -> None:
    release = "## [Unreleased]\n\n## [1.1.0] - 2026-02-01\n\n- Shipped.\n"
    assert changelog(SRC, BEFORE.replace("## [Unreleased]\n", release)) == []


def test_the_changelog_line_of_the_checklist_may_say_why_there_is_no_entry() -> None:
    assert changelog(SRC, text=body(Checklist=NO_ENTRY)) == []
    assert changelog(SRC, text=body(Checklist=f"- [ ] {pr.CHANGELOG_ITEM} (n/a: no)"))
    assert changelog(SRC, text=body(Checklist=f"<!-- {NO_ENTRY} -->"))
    assert changelog(SRC, text=body(Tests=NO_ENTRY))  # only in the checklist
    other = NO_ENTRY.replace(pr.CHANGELOG_ITEM, "No new runtime dependency")
    assert changelog(SRC, text=body(Checklist=other))  # only on the changelog's line


def test_only_the_price_watch_may_change_the_catalog_file_without_an_entry() -> None:
    bot = "github-actions[bot]"
    assert changelog([pr.PRICE_FILE], author=bot, text="") == []
    assert changelog([pr.PRICE_FILE, *SRC], author=bot, text="")
    assert changelog([pr.PRICE_FILE], text="")
    assert changelog([pr.PRICE_FILE], author="dependabot[bot]", text="")


# The whole script, in a repository of its own, on a merge commit as CI checks one out.


def git(repo: Path, *args: str) -> str:
    options = ["-c", "user.name=Ada", "-c", "user.email=ada@example.org"]
    env = {"PATH": os.environ["PATH"], "HOME": str(repo), "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(  # noqa: S603 - fixed program, test-controlled arguments
        [GIT, "-C", str(repo), *options, *args], env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(repo: Path, files: dict[str, str]) -> str:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "x")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    files = {"src/spendgate/core/cost.py": "A = 1\n", "CHANGELOG.md": BEFORE}
    files["scripts/check_pull_request.py"] = SCRIPT.read_text("utf-8")
    files[".github/pull_request_template.md"] = TEMPLATE
    commit(tmp_path, files)
    git(tmp_path, "switch", "-q", "-c", "work")
    return tmp_path


def merged(repo: Path, change: dict[str, str], on_main: dict[str, str] | None = None) -> str:
    """Merge a branch that makes `change` into main, which moved by `on_main`; the branch's head."""
    head = commit(repo, change)
    git(repo, "switch", "-q", "main")
    if on_main:
        commit(repo, on_main)
    git(repo, "merge", "-q", "--no-ff", "-m", "merge", "work")
    return head


def run(
    repo: Path, head: str, text: str = body(), author: str = "ada"
) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ["PATH"], "PR_AUTHOR": author, "HEAD_SHA": head, "PR_BODY": text}
    argv = [sys.executable, "-I", "scripts/check_pull_request.py"]
    return subprocess.run(  # noqa: S603 - fixed script in a temporary repository
        argv, cwd=repo, env=env, capture_output=True, text=True, check=False
    )


CODE = {"src/spendgate/core/cost.py": "A = 2\n"}


def test_the_script_passes_a_complete_pull_request_only(repo: Path) -> None:
    head = merged(repo, CODE | {"CHANGELOG.md": ADDED})
    done = run(repo, head)
    assert (done.returncode, done.stderr) == (0, "")
    assert run(repo, head, text="").returncode == 1


def test_the_script_fails_a_source_change_without_an_entry(repo: Path) -> None:
    done = run(repo, merged(repo, CODE))
    assert done.returncode == 1
    assert "CHANGELOG.md gains nothing" in done.stderr


def test_another_pull_requests_entry_on_main_does_not_count(repo: Path) -> None:
    assert run(repo, merged(repo, CODE, {"CHANGELOG.md": ADDED})).returncode == 1


def test_an_entry_the_merge_puts_under_a_released_version_fails(repo: Path) -> None:
    # Added under Unreleased on the branch, while main released that section.
    cut = BEFORE.replace("## [Unreleased]\n", "## [Unreleased]\n\n## [1.1.0] - 2026-02-01\n")
    head = merged(repo, CODE | {"CHANGELOG.md": ADDED}, {"CHANGELOG.md": cut})
    assert run(repo, head).returncode == 1


def test_a_file_moved_out_of_src_is_a_source_change(repo: Path) -> None:
    git(repo, "mv", "src/spendgate/core/cost.py", "cost.py")
    assert run(repo, merged(repo, {})).returncode == 1


def test_the_bots_descriptions_are_not_checked(repo: Path) -> None:
    head = merged(repo, {pr.PRICE_FILE: "x\n", "uv.lock": "x\n"})
    assert run(repo, head, "", "github-actions[bot]").returncode == 0
    assert run(repo, head, "", "dependabot[bot]").returncode == 1  # the catalog needs an entry
    assert run(repo, head, "", "dependabot").returncode == 1


def test_dependabot_passes_and_a_person_with_its_text_does_not(repo: Path) -> None:
    head = merged(repo, {"uv.lock": "x\n"})
    assert run(repo, head, "Bumps x from 1 to 2.", "dependabot[bot]").returncode == 0
    for person in ("ada", "dependabot", "ada-bot", ""):
        assert run(repo, head, "Bumps x from 1 to 2.", person).returncode == 1


def test_anything_but_the_pull_requests_merge_commit_cannot_be_checked(repo: Path) -> None:
    head = merged(repo, CODE | {"CHANGELOG.md": ADDED})
    assert run(repo, "0" * 40).returncode == 2
    git(repo, "switch", "-q", "work")
    assert run(repo, head).returncode == 2


def test_the_description_is_never_run(repo: Path) -> None:
    head = merged(repo, {"uv.lock": "x\n"})
    marker = repo / "ran"
    hostile = f"$(touch {marker}) `touch {marker}`; touch {marker} || ${{IFS}}"
    assert run(repo, head, hostile + "\n" + body()).returncode == 0
    assert not marker.exists()


def test_ci_passes_the_description_by_environment_only() -> None:
    flow = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text("utf-8"))
    job = flow["jobs"]["commit-messages"]
    assert job["permissions"] == {"contents": "read"}
    assert "commit-messages" in flow["jobs"]["gate"]["needs"]
    checkout, *_, step = job["steps"]
    assert checkout["with"] == {"fetch-depth": 0, "persist-credentials": False}
    assert step["run"] == "python3 -I scripts/check_pull_request.py"
    assert step["if"] == "github.event_name == 'pull_request'"
    assert set(step["env"]) == {"HEAD_SHA", "PR_AUTHOR", "PR_BODY"}
