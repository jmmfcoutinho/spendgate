"""CONTRIBUTING.md section 4: every ADR is in the index, and CHANGELOG.md is well formed."""

import re
import tomllib
from datetime import date
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CHANGELOG = (REPO / "CHANGELOG.md").read_text("utf-8")
VERSION: str = tomllib.loads((REPO / "pyproject.toml").read_text("utf-8"))["project"]["version"]
ORDER = ["Added", "Changed", "Deprecated", "Removed", "Fixed", "Security"]
RELEASE = re.compile(r"\[(\d+)\.(\d+)\.(\d+)\] - (\d{4}-\d{2}-\d{2})")
ADRS = sorted(path.name for path in (REPO / "docs/adr").glob("*.md"))
INDEX = (REPO / "docs/architecture.md").read_text("utf-8").partition("\n## 6. Decisions\n")[2]


def adr_index_problems(files: list[str], index: str) -> list[str]:
    listed = re.findall(r"^- \[ADR-(\d{4})\]\(adr/([^)]+)\): \S", index, re.M)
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
    return problems


def changelog_problems(text: str, version: str) -> list[str]:
    parts = re.split(r"^## (.+)$", text, flags=re.M)
    headings, texts = parts[1::2], parts[2::2]
    if headings[:1] != ["[Unreleased]"]:
        return ["the first section is not [Unreleased]"]
    found = [RELEASE.fullmatch(heading) for heading in headings[1:]]
    if not all(found):
        return ["a section after [Unreleased] is not `[X.Y.Z] - YYYY-MM-DD`"]
    versions = [tuple(map(int, match.groups()[:3])) for match in found if match]
    days = [date.fromisoformat(match[4]) for match in found if match]
    problems = []
    if versions != sorted(set(versions), reverse=True):
        problems.append("the versions are not in descending order, or one has two sections")
    if days != sorted(days, reverse=True):
        problems.append("the dates are not in descending order")
    if versions[:1] != [tuple(map(int, version.split(".")))]:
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
    ],
)
def test_a_malformed_changelog_is_caught(old: str, new: str) -> None:
    assert changelog_problems(GOOD, "1.1.0") == []
    assert old in GOOD
    assert changelog_problems(GOOD.replace(old, new, 1), "1.1.0")


def test_a_release_whose_section_was_left_unreleased_is_caught() -> None:
    assert changelog_problems(GOOD, "1.2.0")
