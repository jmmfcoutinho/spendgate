"""The bundled OpenAI regional entries follow the published uplift (ADR-0051, M-45).

Sources, read 2026-12-02: the pricing page (developers.openai.com/api/docs/pricing) says
"Regional processing (data residency) endpoints are charged a 10% uplift for models released on
or after March 5, 2026" and "FedRAMP endpoints are also charged a 10% uplift" (no cut-off); the
data residency guide (developers.openai.com/api/docs/guides/data-residency) lists the hosts and
says "Data residency endpoints are charged a 10% uplift for models released on or after March 5,
2026"; the FedRAMP help article names `gov.api.openai.com`.

A model is exempt from the regional uplift only when a dated snapshot shows it was released
before the cut-off (`BEFORE_CUT_OFF`, with the snapshot that shows it). Every other model, dated
on or after the cut-off or undated, takes the uplift: an undated model is priced at the higher
rate, never below what OpenAI may bill.
"""

from decimal import Decimal
from importlib import resources

from spendgate.config.yamlio import load_yaml_bytes

RESIDENCY = ("ae", "au", "ca", "eu", "gb", "in", "jp", "kr", "sg", "us")
FEDRAMP = ("gov",)
UPLIFT = Decimal("1.1")
# Model -> the dated snapshot (data residency guide, or the model page for o3-pro) before
# 2026-03-05 that the id serves.
BEFORE_CUT_OFF = {
    "gpt-5.2": "gpt-5.2-2025-12-11",
    "gpt-5.2-pro": "gpt-5.2-pro-2025-12-11",
    "gpt-5.1": "gpt-5.1-2025-11-13",
    "gpt-5": "gpt-5-2025-08-07",
    "gpt-5-mini": "gpt-5-mini-2025-08-07",
    "gpt-5-nano": "gpt-5-nano-2025-08-07",
    "gpt-5-pro": "gpt-5-pro-2025-10-06",
    "gpt-4.1": "gpt-4.1-2025-04-14",
    "gpt-4.1-mini": "gpt-4.1-mini-2025-04-14",
    "gpt-4o": "gpt-4o-2024-11-20",
    "gpt-4o-mini": "gpt-4o-mini-2024-07-18",
    "o3": "o3-2025-04-16",
    "o3-pro": "o3-pro-2025-06-10",
}
# Everything a regional entry copies from the region-less one, unchanged.
COPIED = (
    "mode",
    "currency",
    "effective_from",
    "deployment_type",
    "service_tiers",
    "meters",
    "long_context",
)
COPIED_TOO = ("limits", "deprecation_date")


def openai_entries() -> list[dict[str, object]]:
    blob = (resources.files("spendgate.catalog") / "prices.yaml").read_bytes()
    doc = load_yaml_bytes(blob)
    assert isinstance(doc, dict)
    return [e for e in doc["models"] if str(e["id"]).startswith("openai/")]


def multiplier(entry: dict[str, object]) -> Decimal:
    return Decimal(str(entry.get("price_multiplier", "1")))


def test_m45_every_openai_model_is_priced_on_every_residency_and_fedramp_host() -> None:
    entries = openai_entries()
    # Image models are not priced on these hosts, so they are refused there (ADR-0065).
    plain = {
        (e["id"], e["effective_from"]): e
        for e in entries
        if "regions" not in e and e["mode"] != "image"
    }
    for (model_id, since), base in plain.items():
        scoped = [
            e
            for e in entries
            if (e["id"], e.get("effective_from")) == (model_id, since) and "regions" in e
        ]
        listed = sorted(r for e in scoped for r in e["regions"])  # type: ignore[attr-defined]
        assert listed == sorted(RESIDENCY + FEDRAMP), (model_id, since)
        for entry in scoped:
            for field in COPIED + COPIED_TOO:
                assert entry.get(field) == base.get(field), (model_id, field)
            assert multiplier(base) == 1 and entry["verified"] is True, model_id


def test_m45_the_uplift_is_10_percent_unless_a_dated_snapshot_predates_the_cut_off() -> None:
    entries = [e for e in openai_entries() if "regions" in e]
    assert {str(e["id"]).removeprefix("openai/") for e in entries} >= set(BEFORE_CUT_OFF)
    for entry in entries:
        model = str(entry["id"]).removeprefix("openai/")
        regions = tuple(str(r) for r in entry["regions"])  # type: ignore[attr-defined]
        exempt = model in BEFORE_CUT_OFF and set(regions) <= set(RESIDENCY)
        assert multiplier(entry) == (1 if exempt else UPLIFT), (model, regions)
        assert set(regions) in ({*RESIDENCY}, {*FEDRAMP}, {*RESIDENCY, *FEDRAMP}), model
