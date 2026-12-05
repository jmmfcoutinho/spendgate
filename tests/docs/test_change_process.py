"""CONTRIBUTING.md section 4: every ADR is in the index, CHANGELOG.md is well formed, CI runs the
pull request check, and a price-only release is what the price watch makes."""

import re
import tomllib
from datetime import date
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
CHANGELOG = (REPO / "CHANGELOG.md").read_text("utf-8")
VERSION: str = tomllib.loads((REPO / "pyproject.toml").read_text("utf-8"))["project"]["version"]
ORDER = ["Added", "Changed", "Deprecated", "Removed", "Fixed", "Security"]
# Pre-releases as release.yml takes them: 0.2.0a1, 0.2.0b2, 0.2.0rc1.
RELEASE = re.compile(r"\[((\d+)\.(\d+)\.(\d+)(?:(a|b|rc)(\d+))?)\] - (\d{4}-\d{2}-\d{2})")
STAGES = {"a": 0, "b": 1, "rc": 2, None: 3}
COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
FENCED = re.compile(r"^```.*?^```", re.DOTALL | re.MULTILINE)
ADRS = sorted(path.name for path in (REPO / "docs/adr").glob("*.md"))
INDEX = (REPO / "docs/architecture.md").read_text("utf-8").partition("\n## 6. Decisions\n")[2]


def adr_index_problems(files: list[str], index: str) -> list[str]:
    shown = FENCED.sub("", COMMENT.sub("", index))
    listed = re.findall(r"^- \[ADR-(\d{4})\]\(adr/([^)]+)\): \S", shown, re.M)
    names = [name for _, name in listed]
    numbers = [name[:4] for name in files]
    problems = [f"{name} is not in the index" for name in files if name not in names]
    problems += [f"the index lists {name}: no such file" for name in names if name not in files]
    problems += [f"ADR-{num} links to {name}" for num, name in listed if name[:4] != num]
    problems += [f"two ADRs are numbered {num}" for num in set(numbers) if numbers.count(num) > 1]
    if names != sorted(set(names)):
        problems.append("the index is not in order, or lists an ADR twice")
    return problems


def test_every_adr_is_in_the_index() -> None:
    assert len(ADRS) > 30
    assert adr_index_problems(ADRS, INDEX) == []


@pytest.mark.parametrize("name", ADRS)
def test_an_adr_dropped_from_the_index_is_caught(name: str) -> None:
    without = "".join(x for x in INDEX.splitlines(keepends=True) if f"(adr/{name})" not in x)
    assert f"{name} is not in the index" in adr_index_problems(ADRS, without)


def test_a_wrong_index_line_is_caught() -> None:
    line = "- [ADR-0001](adr/0001-ports-and-adapters.md): ports and adapters.\n"
    assert line in INDEX
    for doctored in (
        line + line,
        line.replace("ADR-0001", "ADR-0002"),
        line.replace("ports-and-adapters.md", "gone.md"),
        line.replace(": ports and adapters.", ""),
        f"<!-- hidden\n{line}-->\n",
        f"```text\n{line}```\n",
    ):
        assert adr_index_problems(ADRS, INDEX.replace(line, doctored)), doctored
    assert adr_index_problems(ADRS, INDEX.replace(line, "") + line)
    assert adr_index_problems([*ADRS, "0001-another.md"], INDEX + line)


def section_problems(heading: str, text: str) -> list[str]:
    kinds = re.findall(r"^### (.+)$", text, re.M)
    # A security release may put its Security entries first (0.5.0).
    rest = kinds[1:] if kinds[:1] == ["Security"] else kinds
    problems = [f"{heading}: unknown heading {kind!r}" for kind in kinds if kind not in ORDER]
    if len(set(kinds)) != len(kinds):
        problems.append(f"{heading}: a heading appears twice")
    if not problems and rest != sorted(rest, key=ORDER.index):
        problems.append(f"{heading}: the headings are not in the order {ORDER}")
    entries = re.split(r"^### .+$", text, flags=re.M)[1:]
    if any(not re.search(r"^- \S", entry, re.M) for entry in entries):
        problems.append(f"{heading}: a heading has no entry")
    if heading != "[Unreleased]" and not entries:
        problems.append(f"{heading}: no entries")
    if heading != "[Unreleased]" and len(re.findall(r"^\*\*Upgrading", text, re.M)) > 1:
        problems.append(f"{heading}: more than one upgrade note")
    return problems


def release_day(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def changelog_problems(text: str, version: str) -> list[str]:
    parts = re.split(r"^## (.+)$", FENCED.sub("", text), flags=re.M)
    headings, texts = parts[1::2], parts[2::2]
    if headings[:1] != ["[Unreleased]"]:
        return ["the first section is not [Unreleased]"]
    if re.search(r"^(- |#{2,} )", parts[0], re.M):
        return ["something stands above [Unreleased]"]
    found = [RELEASE.fullmatch(heading) for heading in headings[1:]]
    if not all(found):
        return ["a section after [Unreleased] is not `[X.Y.Z] - YYYY-MM-DD`"]
    versions = [(int(m[2]), int(m[3]), int(m[4]), STAGES[m[5]], int(m[6] or 0)) for m in found if m]
    days = [release_day(m[7]) for m in found if m]
    problems = []
    if versions != sorted(set(versions), reverse=True):
        problems.append("the versions are not in descending order, or one has two sections")
    real = [day for day in days if day]
    if len(real) != len(days):
        problems.append("a section has a date that does not exist")
    if real != sorted(real, reverse=True):
        problems.append("the dates are not in descending order")
    if [m[1] for m in found[:1] if m] != [version]:
        problems.append(f"the newest section is not the project version {version}")
    for heading, body in zip(headings, texts, strict=True):
        problems += section_problems(heading, body)
    return problems


def test_the_changelog_is_well_formed() -> None:
    assert changelog_problems(CHANGELOG, VERSION) == []


GOOD = """# Changelog

## [Unreleased]

## [1.1.0] - 2026-02-01

### Security

- A fix.

### Added

- A thing.

## [1.0.0] - 2026-01-01

### Added

- The first thing.
"""


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("## [Unreleased]\n\n", ""),  # the release commit forgot the fresh one
        ("## [Unreleased]\n", "## [Unreleased]\n\n## [Unreleased]\n"),
        ("## [Unreleased]\n", "## [Unreleased]\n\n### Fixed\n"),  # a heading with nothing under it
        ("## [1.1.0] - 2026-02-01", "## 1.1.0 - 2026-02-01"),
        ("## [1.1.0] - 2026-02-01", "## [1.1.0] - 2026-2-1"),
        ("## [1.1.0] - 2026-02-01", "## [1.1.0] - 2025-02-01"),  # older than 1.0.0
        ("## [1.1.0]", "## [1.0.0]"),  # two sections for one version
        ("## [1.1.0]", "## [1.2.0]"),  # not the project version
        ("### Security", "### Hardening"),
        ("### Security", "### Fixed"),  # Fixed before Added
        ("### Security", "### Added"),  # twice in one version
        ("- A thing.", ""),
        ("### Added\n\n- The first thing.\n", ""),
        ("## [Unreleased]", "- Lost.\n\n## [Unreleased]"),
        ("## [Unreleased]", "### Fixed\n\n- Lost.\n\n## [Unreleased]"),
        ("### Security", "**Upgrading from 1.0.0:** a\n\n**Upgrading:** b\n\n### Security"),
        ("2026-02-01", "2026-02-31"),
        ("## [1.1.0]", "## [1.1.0rc1]"),  # not the project version
        ("## [1.0.0]", "## [1.1.1rc1]"),  # newer than 1.1.0
    ],
)
def test_a_malformed_changelog_is_caught(old: str, new: str) -> None:
    assert changelog_problems(GOOD, "1.1.0") == []
    assert old in GOOD
    assert changelog_problems(GOOD.replace(old, new, 1), "1.1.0")


def test_pre_releases_are_versions_and_sort_before_their_release() -> None:
    text, version = GOOD, "1.1.0"
    for newer in ("1.2.0a1", "1.2.0a2", "1.2.0b1", "1.2.0rc1", "1.2.0rc10", "1.2.0"):
        section = f"## [{newer}] - 2026-03-01\n\n### Added\n\n- A thing.\n\n"
        text, version = text.replace(f"## [{version}]", section + f"## [{version}]"), newer
        assert changelog_problems(text, newer) == [], newer
    assert changelog_problems(text.replace("[1.2.0rc10]", "[1.2.0rc0]"), "1.2.0")
    for bad in ("1.2.0dev1", "1.2.0-rc1", "1.2.0rc"):
        assert changelog_problems(GOOD.replace("1.1.0", bad), bad), bad


def test_a_heading_quoted_in_a_code_fence_is_text() -> None:
    quoted = GOOD.replace("- A thing.", "- A thing:\n\n```text\n### Other\n## Other\n```")
    assert changelog_problems(quoted, "1.1.0") == []


def test_a_release_whose_section_was_left_unreleased_is_caught() -> None:
    assert changelog_problems(GOOD, "1.2.0")


def test_ci_runs_the_check_exactly_so() -> None:
    flow = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text("utf-8"))
    triggers = flow.get("on", flow.get(True))  # PyYAML reads a bare `on` as True
    assert set(triggers) == {"pull_request", "push", "schedule", "workflow_dispatch"}
    assert triggers["pull_request"] is None
    job = flow["jobs"]["commit-messages"]
    assert {k: v for k, v in job.items() if k != "steps"} == {
        "runs-on": "ubuntu-24.04",
        "timeout-minutes": 5,
        "permissions": {"contents": "read"},
    }
    checkout, messages, check = job["steps"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"] == {"fetch-depth": 0, "persist-credentials": False}
    assert set(messages) == {"name", "env", "run"}
    assert check == {
        "name": "The description is filled in, and a change under src/ has its CHANGELOG entry",
        "if": "github.event_name == 'pull_request'",
        "env": {
            "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
            "PR_AUTHOR": "${{ github.event.pull_request.user.login }}",
            "PR_BODY": "${{ github.event.pull_request.body }}",
        },
        "run": "python3 -I scripts/check_pull_request.py",
    }
    gate = flow["jobs"]["gate"]
    assert (gate["name"], gate["if"]) == ("CI gate", "always()")
    assert "commit-messages" in gate["needs"]
    assert 'if [ "$result" = success ]; then' in gate["steps"][0]["run"]
    assert "failed=1" in gate["steps"][0]["run"]
    assert gate["steps"][0]["run"].rstrip().endswith('exit "$failed"')


def test_a_price_only_release_is_made_of_the_file_the_price_watch_changes() -> None:
    releasing = " ".join((REPO / "docs/releasing.md").read_text("utf-8").split())
    rule = re.search(
        r"A \*\*price-only\*\* patch release .*? change nothing but `([^`]+)`", releasing
    )
    assert rule is not None, "releasing.md does not say what a price-only release is"
    watch = (REPO / ".github/workflows/price-watch.yml").read_text("utf-8")
    assert re.findall(r"^\s*git add (\S+)$", watch, re.M) == [rule[1]]
    check = (REPO / "scripts/check_pull_request.py").read_text("utf-8")
    assert f'PRICE_FILE = "{rule[1]}"' in check
