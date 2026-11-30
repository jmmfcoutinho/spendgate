"""Check that a pull request says what it should (CONTRIBUTING.md section 4). Standard library only.

CI runs it on the pull request's merge commit, with the description in `PR_BODY`, the account that
opened it in `PR_AUTHOR` and its head commit in `HEAD_SHA`:

- the description has every section of the template, each filled in, and every checklist item is
  ticked or carries `(n/a: <reason>)`;
- a change under `src/` adds lines to `## [Unreleased]` in CHANGELOG.md (or to a version section the
  pull request itself adds), unless the CHANGELOG item carries `(n/a: <reason>)`.

The description is untrusted: it is only read from the environment and matched against patterns,
never passed to a shell. Exit codes: 0 fine, 1 problems found, 2 the check itself could not run.
"""

import os
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TEMPLATE = REPO / ".github/pull_request_template.md"
# GitHub sets these logins; a contributor cannot take one. Their descriptions are generated.
BOTS = frozenset({"dependabot[bot]", "github-actions[bot]"})
# The price watch leaves CHANGELOG.md to the release commit (docs/releasing.md, Price updates).
PRICE_BOT = "github-actions[bot]"
PRICE_FILE = "src/spendgate/catalog/prices.yaml"

COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)$")
ITEM = re.compile(r"- \[([ xX])\] (.+)$")
REASON = re.compile(r"\(n/a: +\S+(?: +\S+){2,}", re.IGNORECASE)  # at least three words
EMPTY = frozenset({"", "todo", "tbd", "tba", "wip", "...", "-", "?"})
NOT_APPLICABLE = frozenset({"n/a", "n/a.", "na", "none", "none."})
MAY_BE_NOT_APPLICABLE = frozenset({"ADR"})
CHECKLIST = "Checklist"
CHANGELOG_ITEM = "CHANGELOG.md updated"


def sections(text: str, level: str = "## ") -> dict[str, str]:
    """Heading to text, for the headings of one level outside code fences; comments are dropped."""
    found: dict[str, list[str]] = {}
    current: list[str] = []
    fence = ""
    for line in COMMENT.sub("", text).splitlines():
        mark = FENCE.match(line)
        if mark and not fence:
            fence = mark[1]
        elif mark and mark[1].startswith(fence) and not mark[2].strip():
            fence = ""
        elif not fence and line.startswith(level):
            current = found.setdefault(line[len(level) :].strip(), [])
            continue
        current.append(line)
    return {heading: "\n".join(lines).strip() for heading, lines in found.items()}


def items(checklist: str) -> list[tuple[bool, str]]:
    """Each checklist item as (ticked, text)."""
    matches = (ITEM.match(line.strip()) for line in checklist.splitlines())
    return [(m[1] != " ", m[2].strip()) for m in matches if m]


def body_problems(body: str, template: str) -> list[str]:
    """What the description lacks, compared with the template."""
    wanted, given = sections(template), sections(body)
    problems = []
    for heading in wanted:
        text = given.get(heading)
        plain = (text or "").strip("*_ ").lower()
        if text is None:
            problems.append(f'section "## {heading}" is missing')
        elif plain in EMPTY:
            problems.append(f'section "## {heading}" is not filled in')
        elif plain in NOT_APPLICABLE and heading not in MAY_BE_NOT_APPLICABLE:
            problems.append(f'section "## {heading}" says only "{text}": say what or why')
    answered = items(given.get(CHECKLIST, ""))
    for _, item in items(wanted.get(CHECKLIST, "")):
        answer = next((a for a in answered if a[1].startswith(item)), None)
        if answer is None:
            problems.append(f'checklist item "{item}" is missing')
        elif not answer[0] and not REASON.search(answer[1][len(item) :]):
            problems.append(f'checklist item "{item}" is neither ticked nor "(n/a: <reason>)"')
    return problems


def new_changelog_lines(before: str, after: str) -> list[str]:
    """Lines `after` has and `before` lacks, under Unreleased or a section `before` does not have.

    A line that landed in an already released section does not count: that is where a branch made
    before a release puts its entry.
    """
    old = {line.strip() for line in before.splitlines()}
    old_headings = sections(before)
    lines = [
        line.strip()
        for heading, text in sections(after).items()
        if heading == "[Unreleased]" or heading not in old_headings
        for line in text.splitlines()
    ]
    return [line for line in lines if line and not line.startswith("#") and line not in old]


def changelog_problems(
    paths: Sequence[str], author: str, body: str, before: str, after: str
) -> list[str]:
    """A change under `src/` needs a CHANGELOG line, or a reason in the checklist."""
    source = [path for path in paths if path.startswith("src/")]
    if not source or (author == PRICE_BOT and source == [PRICE_FILE]):
        return []
    if new_changelog_lines(before, after):
        return []
    for _, item in items(sections(body).get(CHECKLIST, "")):
        if item.startswith(CHANGELOG_ITEM) and REASON.search(item[len(CHANGELOG_ITEM) :]):
            return []
    return [
        f"{len(source)} file(s) under src/ change but CHANGELOG.md gains nothing under "
        f'"## [Unreleased]": add an entry, or write "{CHANGELOG_ITEM} (n/a: <reason>)" in the '
        "checklist"
    ]


def git(*args: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed arguments, no shell, nothing from the description
        ["git", "-C", str(REPO), *args],  # noqa: S607 - git from PATH, as every script here
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="surrogateescape",
    ).stdout


def check(body: str, author: str, head: str) -> list[str]:
    # CI checks out the merge commit: its parents are the base and the pull request's head, so the
    # diff from the first parent is what would land.
    if git("rev-parse", "--verify", "HEAD^2").strip() != head:
        raise ValueError("the checkout is not the merge commit of HEAD_SHA")
    changed = git("diff", "--no-renames", "--name-only", "-z", "HEAD^1", "HEAD")
    paths = [path for path in changed.split("\0") if path]
    before = git("show", "HEAD^1:CHANGELOG.md")
    after = git("show", "HEAD:CHANGELOG.md")
    problems = changelog_problems(paths, author, body, before, after)
    if author not in BOTS:
        problems = body_problems(body, TEMPLATE.read_text("utf-8")) + problems
    return problems


def main() -> int:
    try:
        env = os.environ
        problems = check(env["PR_BODY"], env["PR_AUTHOR"], env["HEAD_SHA"])
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"check_pull_request: cannot check: {exc!r}", file=sys.stderr)
        return 2
    for problem in problems:
        print(f"pull request: {problem}", file=sys.stderr)
    if problems:
        hint = "See CONTRIBUTING.md section 4. After editing the description, push or reopen."
        print(hint, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
