"""What the published docs quote exists: CLI commands, metric series, two admin API bodies and
the errors and request fields the docs describe."""

import argparse
import re
import shlex
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from spendgate.cli.entry import build_parser
from spendgate.core import estimate
from spendgate.gateway.metrics import Histogram, Metrics
from spendgate.ledger.usage import UsageFilters, UsageQuery
from spendgate.providers.openai_shapes import TRANSCRIPTIONS, validate
from tests.docs.test_docs_links import PAGES, REPO
from tests.fakes import ABSURD_USAGE, FakeUpstream, Script
from tests.integration.harness import async_test
from tests.integration.test_admin_openapi import SPEC, Run, usd
from tests.integration.test_admin_support import open_admin

LOCAL, COMPOSE = REPO / "docs" / "deploy" / "local.md", REPO / "deploy" / "compose" / "README.md"
GUIDES = [*PAGES, LOCAL, COMPOSE]  # the pages a reader copies commands from
DOCS = sorted({*GUIDES, *REPO.glob("docs/*.md")})
SHELL = re.compile(r"^[ ]*```(?:bash|sh|shell|console)\n(.*?)^[ ]*```", re.DOTALL | re.MULTILINE)
INLINE = re.compile(r"`(spendgate [^`]+)`")
PLACEHOLDER = re.compile(r"<[^\s<>][^<>]*>")  # `<commit-sha>`; not a redirection
SERIES = re.compile(r"\b(spendgate_\w+)(?:\{([^}]*)\})?")
SELECTOR = re.compile(r'(\w+)\s*(?:=~|!~|!=|=)\s*"[^"]*"')
SERIES_ROW = re.compile(r"^\| ((?:`spendgate_[^`]+`(?:, )?)+) \|", re.MULTILINE)
NOT_METRICS = {"spendgate_key_pepper", "spendgate_database_url"}  # the Compose secret files
ERROR_PARAM = re.compile(r"`param` `(\w+)`")


# --- commands --------------------------------------------------------------------------------


def _leaves(parser: argparse.ArgumentParser, path: tuple[str, ...] = ()) -> set[tuple[str, ...]]:
    """Every command of the CLI, such as `("keys", "create")`; turns abbreviated options off."""
    parser.allow_abbrev = False
    subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not subs:
        return {path}
    return {
        leaf
        for action in subs
        for name, child in action.choices.items()
        for leaf in _leaves(child, (*path, name))
    }


def _commands(line: str) -> Iterator[list[str]]:
    """Arguments of each `spendgate ...` on a shell line; one with `...` is left out."""
    lexer = shlex.shlex(PLACEHOLDER.sub("X", line), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    part: list[str] = []
    for word in [*lexer, ";"]:
        if not set(word) <= set("();<>|&"):
            part.append(word)
            continue
        # The last one: `docker compose exec spendgate spendgate usage` names the service first.
        args = part[len(part) - part[::-1].index("spendgate") :] if "spendgate" in part else []
        if args and not any("..." in a or "…" in a for a in args):
            yield args
        part = []


def quoted_commands(page: Path) -> Iterator[tuple[list[str], bool]]:
    """Every quoted command with whether it is in a shell block (else it is inline code)."""
    text = page.read_text()
    lines = [
        (line, True)
        for block in SHELL.findall(text)
        for line in block.replace("\\\n", " ").splitlines()
        if "spendgate" in line and not re.search(r"<<|\$\(|^\s*#", line)
    ]
    lines += [(code, False) for code in INLINE.findall(text)]
    for line, in_block in lines:
        try:
            yield from ((args, in_block) for args in _commands(line))
        except ValueError as exc:  # an unbalanced quote would not paste into a shell either
            pytest.fail(f"{page.name}: {line!r}: {exc}")


def test_every_quoted_command_parses_and_every_command_is_quoted(
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = build_parser()
    leaves, shown = _leaves(parser), set()
    for page in GUIDES:
        for args, in_block in quoted_commands(page):
            shown |= {leaf for leaf in leaves if tuple(args[: len(leaf)]) == leaf}
            if args == ["--version"] or (tuple(args) in leaves and not in_block):
                continue  # prose may name a command without its arguments
            try:
                parsed = parser.parse_args(args)
            except SystemExit:
                pytest.fail(f"{page.name}: spendgate {' '.join(args)}: {capsys.readouterr().err}")
            if parsed.command == "usage":  # argparse takes any text for these two
                by = tuple((parsed.by or "").split(",")) if parsed.by else ()
                UsageQuery(by, filters=UsageFilters(tag=parsed.tag))
    assert leaves - shown == set(), "commands no page shows"


# --- metrics ---------------------------------------------------------------------------------


def _labels_match(quoted: str, known: tuple[str, ...]) -> bool:
    """`{op}` names every label; a PromQL selector (`{op="hold"}`) some of them."""
    if "=" in quoted:
        names = SELECTOR.findall(quoted)
        return not SELECTOR.sub("", quoted).strip(" ,") and set(names) <= set(known)
    return tuple(quoted.split(",")) == known


def test_every_quoted_metric_exists_with_its_labels() -> None:
    registry = {m.name: m for m in Metrics()._all}
    labels = {name: m.label_names for name, m in registry.items()}
    for name, metric in registry.items():
        if isinstance(metric, Histogram):
            labels |= {f"{name}_{part}": metric.label_names for part in ("sum", "count")}
            labels[f"{name}_bucket"] = (*metric.label_names, "le")
    wrong = [
        f"{page.name}: {match.group(0)}"
        for page in DOCS
        for match in SERIES.finditer(page.read_text())
        if match.group(1) not in NOT_METRICS
        and (
            match.group(1) not in labels
            or (match.group(2) and not _labels_match(match.group(2), labels[match.group(1)]))
        )
    ]
    assert wrong == []
    # The reference table lists every series, each with all its labels.
    rows = SERIES_ROW.findall((REPO / "docs" / "operations.md").read_text())
    table = {name for row in rows for name in re.findall(r"`([^`]+)`", row)}
    assert table == {
        name + (f"{{{','.join(m.label_names)}}}" if m.label_names else "")
        for name, m in registry.items()
    }


# --- admin API bodies ------------------------------------------------------------------------


def _properties(schema: dict[str, Any]) -> dict[str, Any]:
    if "$ref" in schema:
        return _properties(SPEC["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]])
    found: dict[str, Any] = dict(schema.get("properties", {}))
    for member in schema.get("allOf", []):
        found |= _properties(member)
    return found


def _differences(schema: dict[str, Any], body: object, at: str) -> list[str]:
    """Fields the spec documents and the body lacks, or the reverse, at any depth."""
    if isinstance(body, list):
        if not _properties(schema["items"]):
            return []  # a list of plain values
        assert body, f"{at} is empty: nothing to compare"
        return [d for x in body for d in _differences(schema["items"], x, f"{at}[]")]
    properties = _properties(schema)
    if not isinstance(body, dict) or not properties:
        return []
    found = [f"{at}.{name}" for name in sorted(set(body) ^ set(properties))]
    for name in set(body) & set(properties):
        found += _differences(properties[name], body[name], f"{at}.{name}")
    return found


@async_test
async def test_status_and_usage_bodies_have_exactly_the_documented_fields(tmp_path: Path) -> None:
    fake = FakeUpstream()
    fake.enqueue(Script(usage=ABSURD_USAGE))  # breaches the key's budget: an overrun review
    async with open_admin(tmp_path, fake=fake, budget="1") as a:
        run = Run(a)
        base, scope = "/admin/v1", {"scope_id": "org:acme"}
        budgets = f"{base}/scopes/{{scope_id}}/budgets"
        # One alert of each kind and a switch with a target, so every list has what to compare.
        soft = {"period": "month", "cap": usd("999999"), "soft_pct": 1}
        made = await run.hit("POST", budgets, 201, scope, json=soft)
        assert (await a.stack.chat()).status_code == 200
        spent = (await run.hit("GET", budgets, 200, scope))["data"][0]["spent"]["amount"]
        twice = {"cap": usd(str(2 * Decimal(spent)))}
        bid = {"budget_id": made["id"]}
        await run.hit("PATCH", f"{base}/budgets/{{budget_id}}", 200, bid, json=twice)
        await run.hit("POST", budgets, 201, scope, json={"cap": usd("0")})
        switch = {"target_kind": "scope", "target_ref": "org:acme", "reason": "r"}
        await run.hit("POST", f"{base}/kill-switches", 201, json=switch)
        status = await run.hit("GET", f"{base}/status", 200)
        usage = await run.hit("GET", f"{base}/usage", 200, query={"by": "model"})
    kinds = {alert["kind"] for alert in status["budget_alerts"]}
    assert kinds == {"soft_threshold", "exhausted", "overrun_review"}
    schemas = SPEC["components"]["schemas"]
    assert _differences(schemas["Status"], status, "Status") == []
    assert _differences(schemas["UsageResult"], usage, "UsageResult") == []


@async_test
async def test_a_tag_filter_without_a_value_names_the_documented_param(tmp_path: Path) -> None:
    parameters = SPEC["paths"]["/admin/v1/usage"]["get"]["parameters"]
    tag = next(p for p in parameters if p.get("name") == "tag")
    documented = ERROR_PARAM.search(tag["description"])
    assert documented is not None, "the `tag` parameter does not say which `param` its error names"
    async with open_admin(tmp_path) as a:
        refused = await Run(a).hit("GET", "/admin/v1/usage", 400, query={"tag": "import"})
    assert refused["error"]["code"] == "invalid_request"
    assert refused["error"]["param"] == documented[1]


# --- request fields --------------------------------------------------------------------------


def test_the_transcription_language_is_what_the_protocol_says() -> None:
    protocol = (REPO / "docs" / "protocol.md").read_text()
    assert "`language` (two or three lower-case letters)" in protocol
    accepted = {
        lang
        for lang in ("pt", "por", "p", "port", "PT", "pt-PT", "p1")
        if not validate(TRANSCRIPTIONS, {"model": "m", "language": lang}, {"file": b"x"})
    }
    assert accepted == {"pt", "por"}


def test_the_tokenizer_extra_is_described_as_having_no_effect_while_nothing_uses_it() -> None:
    code = {p: p.read_text() for p in (REPO / "src" / "spendgate").rglob("*.py")}
    uses = re.compile(r"^\s*(?:import|from)\s+tiktoken\b|\btokenizer=", re.MULTILINE)
    assert [p.name for p, text in code.items() if uses.search(text)] == [], (
        "a tokenizer is wired now: say what the `tokenizer` extra does, then change this test"
    )
    for where, text in (
        ("local.md", LOCAL.read_text()),
        ("pyproject.toml", (REPO / "pyproject.toml").read_text()),
        ("core/estimate.py", estimate.__doc__ or ""),
    ):
        assert "no effect" in " ".join(text.lower().split()), where
