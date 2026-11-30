"""Check that a pull request says what it should (CONTRIBUTING.md section 4). Standard library only.

CI runs it on the pull request's merge commit, with the description in `PR_BODY`, the account that
opened it in `PR_AUTHOR` and its head commit in `HEAD_SHA`:

- the description has every section of the template, each filled in, and every checklist item is
  ticked or carries `(n/a: <reason>)`;
- a change under `src/` adds an entry to `## [Unreleased]` in CHANGELOG.md (or to a version section
  the pull request itself adds), unless the CHANGELOG item carries `(n/a: <reason>)`.

The description is untrusted: it is only read from the environment and matched against patterns,
never passed to a shell. Exit codes: 0 fine, 1 problems found, 2 the check itself could not run.
"""

import html
import os
import re
import subprocess
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TEMPLATE = REPO / ".github/pull_request_template.md"
# GitHub sets these logins; a contributor cannot take one. Their descriptions are generated.
BOTS = frozenset({"dependabot[bot]", "github-actions[bot]"})
# The price watch leaves CHANGELOG.md to the release commit (docs/releasing.md, Price updates).
PRICE_BOT = "github-actions[bot]"
PRICE_FILE = "src/spendgate/catalog/prices.yaml"

# A backtick fence has no backtick after it (that is a code span); lists indent fences, so any
# indent counts.
FENCE = re.compile(r"\s*(?:(`{3,})[^`]*|(~{3,}).*)$")
FENCE_END = re.compile(r"\s*(`{3,}|~{3,})\s*$")
CODE_OR_COMMENT = re.compile(r"`+|<!--")
ITEM = re.compile(r"[-*+] +\[([ xX])\] +(\S.*)$")
REASON = re.compile(r"\(n/a: (.+)", re.IGNORECASE)
REASON_WORDS = 3
MARKUP = re.compile(r"</?[a-zA-Z][^<>:]*>|^\[[^\]\n]*\]:.*$", re.MULTILINE)
UNFILLED = frozenset({"todo", "tbd", "tba", "wip"})
NOT_APPLICABLE = frozenset({"n a", "na", "none", "not applicable"})
MAY_BE_NOT_APPLICABLE = frozenset({"ADR"})
MUST_BE_TICKED = ("No secrets", "Compared with the scope in SECURITY.md")
CHECKLIST = "checklist"
CHANGELOG_ITEM = "CHANGELOG.md updated"
VERSION_HEADING = re.compile(r"\[\d+\.\d+\.\d+")


def uncomment(line: str, hidden: bool) -> tuple[str, bool]:
    """The line without HTML comments (code spans kept), and whether one is still open after it."""
    shown, pos = [], 0
    # Where each run of backticks was last seen: one never repeated is not searched for, so a
    # hostile line costs no more than its length.
    last = {token[0]: token.start() for token in CODE_OR_COMMENT.finditer(line)}
    while pos < len(line):
        if hidden:
            end = line.find("-->", pos)
            hidden, pos = end < 0, len(line) if end < 0 else end + 3
            continue
        token = CODE_OR_COMMENT.search(line, pos)
        if token is None:
            shown.append(line[pos:])
            break
        stop = token.end()
        if token[0] == "<!--":
            hidden, stop = True, token.start()
        elif last[token[0]] > token.start():
            close = re.compile(f"(?<!`){token[0]}(?!`)").search(line, stop)
            stop = close.end() if close else stop
        shown.append(line[pos:stop])
        pos = token.start() + 2 if hidden else stop  # `<!-->` is a whole comment
    return "".join(shown), hidden


def visible(text: str) -> Iterator[tuple[str, bool]]:
    """Each line as (what a reader sees of it, whether it is inside a code fence)."""
    fence, hidden = "", False
    for line in text.splitlines():
        if fence:
            end = FENCE_END.match(line)
            closes = end is not None and end[1].startswith(fence)
            yield "" if closes else line, True
            fence = "" if closes else fence
        elif not hidden and (mark := FENCE.match(line)):
            fence = mark[1] or mark[2]
            yield "", True
        else:
            shown, hidden = uncomment(line, hidden)
            yield shown, False


def sections(text: str) -> dict[str, str]:
    """Heading to text, for the `## ` headings outside code fences and comments."""
    found: dict[str, list[str]] = {}
    current: list[str] = []
    for line, code in visible(text):
        if not code and re.match(r" {0,3}## ", line):
            current = found.setdefault(line.strip()[3:].rstrip("# ").strip(), [])
        else:
            current.append(line)
    return {heading: "\n".join(lines).strip() for heading, lines in found.items()}


def described(body: str) -> dict[str, str]:
    return {heading.casefold(): text for heading, text in sections(body).items()}


def items(checklist: str) -> list[tuple[bool, str]]:
    """Each checklist item as (ticked, text), without bold and code marks."""
    matches = (ITEM.match(line.strip()) for line in checklist.splitlines())
    return [(m[1] != " ", re.sub("[`*]", "", m[2]).strip()) for m in matches if m]


def words(text: str) -> str:
    """The words a reader sees, lower case, without markup or punctuation."""
    return re.sub(r"[\W_]+", " ", html.unescape(MARKUP.sub("", text))).strip().lower()


def says_something(text: str) -> bool:
    return len(words(text)) > 1 and words(text) not in UNFILLED


def has_reason(text: str) -> bool:
    found = REASON.search(text)
    return found is not None and len(words(found[1]).split()) >= REASON_WORDS


def item_problem(item: str, answers: list[tuple[bool, str]]) -> str | None:
    answer = next((a for a in answers if a[1].startswith(item)), None)
    if answer is None:
        return f'checklist item "{item}" is missing'
    if answer[0]:
        return None
    if item.startswith(MUST_BE_TICKED):
        return f'checklist item "{item}" must be ticked'
    if not has_reason(answer[1][len(item) :]):
        return (
            f'checklist item "{item}" is neither ticked nor ends with "(n/a: <reason>)", the '
            f"reason at least {REASON_WORDS} words on the same line"
        )
    return None


def body_problems(body: str, template: str) -> list[str]:
    """What the description lacks, compared with the template."""
    wanted, given = sections(template), described(body)
    problems = []
    for heading in wanted:
        text = given.get(heading.casefold())
        if text is None:
            problems.append(
                f'section "## {heading}" is missing, or hidden by an unclosed comment or code fence'
            )
        elif not says_something(text):
            problems.append(f'section "## {heading}" is not filled in')
        elif words(text) in NOT_APPLICABLE and heading not in MAY_BE_NOT_APPLICABLE:
            problems.append(f'section "## {heading}" says only that it does not apply: say why')
    answers = items(given.get(CHECKLIST, ""))
    found = (item_problem(item, answers) for _, item in items(described(template)[CHECKLIST]))
    return problems + [problem for problem in found if problem]


def new_changelog_entries(before: str, after: str) -> list[str]:
    """Entries `after` has and `before` lacks, under Unreleased or a version `before` does not have.

    An entry that landed in an already released section does not count: that is where a branch made
    before a release puts it.
    """
    old = {line.strip() for line, _ in visible(before)}
    released = {heading for heading in sections(before) if VERSION_HEADING.match(heading)}
    lines = [
        line.strip()
        for heading, text in sections(after).items()
        if heading == "[Unreleased]" or (VERSION_HEADING.match(heading) and heading not in released)
        for line in text.splitlines()
    ]
    return [x for x in lines if x.startswith("- ") and says_something(x) and x not in old]


def changelog_problems(
    paths: Sequence[str], author: str, body: str, before: str, after: str
) -> list[str]:
    """A change under `src/` needs a CHANGELOG entry, or a reason in the checklist."""
    source = [path for path in paths if path.startswith("src/")]
    if not source or (author == PRICE_BOT and source == [PRICE_FILE]):
        return []
    if new_changelog_entries(before, after):
        return []
    for _, item in items(described(body).get(CHECKLIST, "")):
        if item.startswith(CHANGELOG_ITEM) and has_reason(item[len(CHANGELOG_ITEM) :]):
            return []
    return [
        f"{len(source)} file(s) under src/ change but CHANGELOG.md gains no entry (a line that "
        f'starts with "- ") under "## [Unreleased]": add one, or write "{CHANGELOG_ITEM} (n/a: '
        f'<reason>)" in the checklist, the reason at least {REASON_WORDS} words on the same line'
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
