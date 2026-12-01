"""The security triage is where contributors and assistants meet it, and matches SECURITY.md."""

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
FORMS = ("bug_report", "feature_request", "price_report")


def _flat(path: str) -> str:
    return " ".join((REPO / path).read_text().split())


def test_agents_md_names_every_category_of_the_security_scope() -> None:
    found = re.search(r"\*\*Scope\*\*: (.+?)\. Out of scope", _flat("SECURITY.md"))
    assert found is not None, "SECURITY.md has no scope sentence"
    categories = found[1].split(", ")
    assert len(categories) >= 6
    triage = _flat("AGENTS.md").partition("## Security triage")[2]
    assert [c for c in categories if c not in triage] == []


def test_agents_md_keeps_an_unsure_finding_private() -> None:
    rule = (
        "**In scope, or unsure: keep it private.** Tell the maintainer and wait for their decision."
    )
    assert rule in _flat("AGENTS.md")


def test_nothing_is_public_before_the_merge_from_the_advisory_page() -> None:
    triage = _flat("AGENTS.md").partition("## Security triage")[2]
    merge = "Nothing about it is public before the maintainer merges it from the advisory page"
    assert f"{merge}, and nothing is added between that merge and the advisory's" in triage
    assert "publication beyond what `docs/releasing.md` allows" in triage
    listed = _flat("docs/releasing.md")
    assert "Public items only: until its advisory is published, what is in the" in listed
    release = listed.partition("## Security release")[2]
    assert "is public before the maintainer merges its fix from the advisory page" in release


def test_every_issue_form_requires_the_security_check() -> None:
    for form in FORMS:
        data = yaml.safe_load((REPO / f".github/ISSUE_TEMPLATE/{form}.yml").read_text())
        boxes = [b for b in data["body"] if b["type"] == "checkboxes"]
        options = [o for b in boxes for o in b["attributes"]["options"]]
        assert any("SECURITY.md" in o["label"] and o.get("required") for o in options), form


def test_the_pull_request_template_asks_for_the_security_check() -> None:
    template = _flat(".github/pull_request_template.md")
    line = "- [ ] Compared with the scope in SECURITY.md: not a security fix, or its advisory is"
    assert f"{line} already published" in template
