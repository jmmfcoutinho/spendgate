"""M-21 and M-22 without a ledger: what is refused where it enters, and the sums that stop at int64
(T-INT-03)."""

import math
from dataclasses import replace
from decimal import Decimal
from importlib import resources
from pathlib import Path

import pytest
import yaml
from hypothesis import given
from hypothesis import strategies as st

from spendgate.cli.client import CliError
from spendgate.cli.commands import amount
from spendgate.client.session import SessionContext
from spendgate.config import ConfigError, load
from spendgate.core.budgets import (
    Budget,
    Grant,
    Period,
    PeriodState,
    check_admission,
    effective_cap,
    normalise_excess,
)
from spendgate.core.catalog import CatalogError, parse
from spendgate.core.money import FxSnapshot, MoneyError, parse_amount
from spendgate.local import GuardError, guard
from spendgate.local.principal import session_defaults
from spendgate.local.setup import prepare_directory
from tests.integration.harness import ENV

TOP = 2**63 - 1
MOST = "9223372036.854775807"
OVER = "9223372036.854775808"
TOO_LARGE = (OVER, "10000000000", "1" + "0" * 30, "9" * 5000, "9" * 400 + ".5", MOST + "1")


# --- budgets ---------------------------------------------------------------------------------


def budget(cap: int, *grants: tuple[int, int, int]) -> Budget:
    return Budget("b", "s", Period.NONE, cap, grants=tuple(Grant(*g) for g in grants))


@given(
    cap=st.integers(0, 50),
    grants=st.lists(
        st.tuples(st.integers(1, 50), st.integers(0, 30), st.integers(1, 30)), max_size=6
    ),
    now=st.integers(0, 40),
)
def test_m21_the_peak_cap_is_the_largest_effective_cap_from_now_on(
    cap: int, grants: list[tuple[int, int, int]], now: int
) -> None:
    from spendgate.core.budgets import peak_cap  # noqa: PLC0415

    b = budget(cap, *((amount, start, start + length) for amount, start, length in grants))
    assert peak_cap(b, now) == max(effective_cap(b, t) for t in range(now, 100))


def test_m21_a_cap_or_a_grant_the_ledger_cannot_store_is_refused() -> None:
    assert budget(TOP, (TOP, 0, 1)).cap_nano == TOP
    for bad in (TOP + 1, 10**30):
        with pytest.raises(ValueError, match="at most"):
            budget(bad)
        with pytest.raises(ValueError, match="at most"):
            budget(1, (bad, 0, 1))


def test_m22_the_effective_cap_and_the_excess_stop_at_int64() -> None:
    assert effective_cap(budget(TOP, (TOP, 0, 10)), 5) == TOP
    assert normalise_excess(PeriodState(TOP, 5), 0) == TOP
    assert normalise_excess(PeriodState(TOP, TOP), 0, allow_shrink=True) == TOP


@pytest.mark.parametrize(("spent", "held"), [(TOP, 0), (TOP, 9), (0, TOP), (TOP - 1, 1)])
def test_m22_a_period_at_int64_admits_nothing_not_even_a_hold_of_zero(
    spent: int, held: int
) -> None:
    stacked = budget(TOP, (TOP, 0, 10))  # stored before it was refused
    for worst in (0, 1, TOP, 2**70):
        for b in (budget(TOP), stacked):
            verdict = check_admission(b, PeriodState(spent, held), worst, 0, "EUR")
            assert verdict.refusal is not None
            assert verdict.refusal.code.value == "budget_exhausted"


def test_m22_a_period_one_below_int64_still_admits_what_fits() -> None:
    state = PeriodState(TOP - 2, 1)
    assert check_admission(budget(TOP), state, 1, 0, "EUR").refusal is None
    assert check_admission(budget(TOP), state, 2, 0, "EUR").refusal is not None


# --- amounts typed by an operator --------------------------------------------------------------


@pytest.mark.parametrize("text", TOO_LARGE)
def test_t_int_03_m21_an_amount_the_ledger_cannot_store_is_refused_where_it_is_typed(
    text: str,
) -> None:
    with pytest.raises(CliError, match="at most"):
        amount(f"{text} USD")
    with pytest.raises(MoneyError, match="at most"):
        guard(f"{text} USD", provider_keys={"openai": "sk-test-not-real"})
    with pytest.raises(ValueError, match="at most"):
        session_defaults(SessionContext("s", f"{text} USD"), "USD")


def test_m21_the_largest_amount_that_fits_is_accepted() -> None:
    assert amount(f"{MOST} USD") == {"amount": MOST, "currency": "USD"}
    found = session_defaults(SessionContext("s", f"{MOST} USD", TOP, 1.5, 2), "USD")
    assert (found.budget_nano, found.max_steps, found.max_seconds) == (TOP, TOP, 2)
    assert amount("0" * 100 + "1 USD")["amount"] == "1.000000000"
    assert parse_amount(f"{OVER} USD").nano == TOP + 1  # only a configured amount is bounded


@pytest.mark.parametrize("value", [2**63, 10**30, math.inf, math.nan, 1e30])
@pytest.mark.parametrize("name", ["max_steps", "max_seconds", "idle_seconds"])
def test_t_int_03_m21_a_library_session_limit_that_does_not_fit_is_refused_at_the_call(
    name: str, value: float
) -> None:
    ctx = replace(SessionContext("s"), **{name: value})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="at most"):
        session_defaults(ctx, "USD")


def test_m21_guard_refuses_a_concurrency_that_does_not_fit(tmp_path: Path) -> None:
    with pytest.raises(GuardError, match="concurrency"):
        guard("5 USD", ledger_path=tmp_path / "l.db", concurrency=2**63)


# --- config ------------------------------------------------------------------------------------

CONFIG = """\
server: {listen: "127.0.0.1:8080", key_pepper: "env:TEST_PEPPER"}
ledger: {currency: %s, backend: {kind: sqlite, path: ./ledger.db}}
providers: {openai: {base_url: "https://openai.upstream.test", credential: "env:OPENAI_KEY"}}
models: {alpha: {catalog_id: openai/gpt-6-luna, deployments: [{provider: openai}]}}
"""
BOOT = 'bootstrap: {scopes: ["org:a"], '


def loaded(tmp_path: Path, extra: str, currency: str = "USD") -> None:
    path = tmp_path / "c.yaml"
    path.write_text(CONFIG % currency + extra)
    load(path, env=ENV)


def refused(tmp_path: Path, where: str, extra: str, currency: str = "USD") -> None:
    with pytest.raises(ConfigError) as caught:
        loaded(tmp_path, extra, currency)
    assert any(p.startswith(where) for p, _ in caught.value.issues), caught.value.issues


def cap(text: str) -> str:
    return BOOT + f'budgets: [{{id: b, scope: "org:a", period: none, cap: "{text} USD"}}]}}\n'


def key(fields: str) -> str:
    return BOOT + f'keys: [{{name: k, scope: "org:a", {fields}}}]}}\n'


@pytest.mark.parametrize("text", TOO_LARGE)
def test_t_int_03_m21_a_bootstrap_amount_that_does_not_fit_stops_the_load(
    tmp_path: Path, text: str
) -> None:
    refused(tmp_path, "bootstrap.budgets.0.cap", cap(text))
    session = key(f'session_defaults: {{budget: "{text} USD"}}')
    refused(tmp_path, "bootstrap.keys.0.session_defaults.budget", session)


def test_t_int_03_m21_a_config_limit_that_does_not_fit_stops_the_load(tmp_path: Path) -> None:
    big = 10**30
    for name in ("rpm", "tpm", "concurrency"):
        refused(tmp_path, f"bootstrap.keys.0.limits.{name}", key(f"limits: {{{name}: {big}}}"))
        refused(tmp_path, f"defaults.limits.{name}", f"defaults: {{limits: {{{name}: {big}}}}}\n")
    for name in ("max_steps", "max_seconds", "idle_seconds", "max_new_sessions_per_hour"):
        session = key(f"session_defaults: {{{name}: {big}}}")
        refused(tmp_path, f"bootstrap.keys.0.session_defaults.{name}", session)
    refused(tmp_path, "bootstrap.keys.0.max_output_tokens", key(f"max_output_tokens: {big}"))


def test_m21_the_largest_configured_values_load(tmp_path: Path) -> None:
    loaded(tmp_path, cap(MOST))
    loaded(tmp_path, key(f"limits: {{rpm: {TOP}}}, max_output_tokens: {TOP}"))


# --- exchange rates and prices -------------------------------------------------------------------


@pytest.mark.parametrize("rate", TOO_LARGE)
def test_t_int_03_m21_an_exchange_rate_that_does_not_fit_stops_the_load(
    tmp_path: Path, rate: str
) -> None:
    fx = f'fx: {{rates: {{USD: "{rate}"}}, as_of: "2026-11-01", source: t}}\n'
    refused(tmp_path, "fx.rates.USD", fx, currency="EUR")
    with pytest.raises(MoneyError, match="at most"):
        FxSnapshot.of("USD", "EUR", rate, "2026-11-01", "t")


def entry(**changes: object) -> dict[str, object]:
    made: dict[str, object] = {
        "id": "openai/dear", "mode": "chat", "currency": "USD", "effective_from": "2026-11-01",
        "source_url": "https://example.test/pricing", "verified": True,
        "meters": {"input_per_mtok": "1", "output_per_mtok": "1"},
        "limits": {"max_output_tokens": 100},
    }  # fmt: skip
    return made | changes


def priced(fx: str = "1", **changes: object) -> None:
    text = (resources.files("spendgate.catalog") / "prices.yaml").read_text(encoding="utf-8")
    extra = {"catalog_version": 1, "models": [entry(**changes)]}
    rate = FxSnapshot.of("USD", "EUR", fx, "2026-11-01", "t")
    parse([yaml.safe_load(text), extra], "0" * 64, ledger_currency="EUR", fx=(rate,))


def meters(price: str, name: str = "output_per_mtok") -> dict[str, str]:
    return {"input_per_mtok": "1", "output_per_mtok": "1", name: price}


LONG = {"threshold_input_tokens": 1, "input_multiplier": "1", "output_multiplier": "2"}


@pytest.mark.parametrize(
    ("fx", "changes"),
    [
        ("1", {"meters": meters("1" + "0" * 30)}),
        ("1", {"meters": meters(OVER)}),
        ("1", {"meters": meters("9" * 5000)}),
        ("1", {"meters": meters(OVER, "per_image")}),
        ("2", {"meters": meters("5000000000")}),  # only in the ledger currency
        ("0.1", {"meters": meters("90000000000")}),  # only in the entry's own
        ("1", {"meters": meters("5000000000"), "price_multiplier": "2"}),
        ("1", {"meters": meters("5000000000"), "long_context": LONG}),
        ("1", {"meters": meters("5000000000"), "service_tiers": {"fast": "2"}}),  # M-46
        ("1", {"meters": meters("1"), "price_multiplier": "9" * 2000}),
        ("1", {"limits": {"max_output_tokens": 10**30}}),
    ],
)
def test_t_int_03_m21_a_price_the_ledger_cannot_store_stops_the_load(
    fx: str, changes: dict[str, object]
) -> None:
    with pytest.raises(CatalogError):
        priced(fx, **changes)


def test_m21_the_dearest_price_that_fits_is_accepted() -> None:
    priced("1", meters=meters(MOST))
    priced("2", meters=meters(str(Decimal(MOST) // 2)))
    priced("1", meters=meters(MOST), price_multiplier="0.5")
    priced("1", meters=meters(MOST), service_tiers={"flex": "0.5"})


def test_m21_prepare_directory_is_not_reached_by_a_cap_that_does_not_fit(tmp_path: Path) -> None:
    """The guard refuses before it makes a folder or a ledger file."""
    path = tmp_path / "new" / "l.db"
    with pytest.raises(MoneyError):
        guard(f"{OVER} USD", ledger_path=path, provider_keys={"openai": "sk-test-not-real"})
    assert not path.parent.exists()
    prepare_directory(path)
    assert path.parent.exists()
