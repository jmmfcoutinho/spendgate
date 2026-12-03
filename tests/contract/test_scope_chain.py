"""M-24: every rule on the scope chain sees the whole chain, or the call is refused.

T-ADM-13: no key is ever placed on a session scope, and one that already is cannot spend, whatever
its chain looks like, but stays listable, changeable and revocable. Rows an older release could
write, and rows no release writes (a cycle, a chain too deep), are put in the tables directly.
"""

from dataclasses import replace

import pytest

from spendgate.core.budgets import Period, ScopeKind
from spendgate.core.errors import ErrorCode
from spendgate.core.policy import KeyPolicy, KillSwitch, KillTarget
from spendgate.core.sessions import SessionDefaults
from spendgate.ledger.admin_port import AdminLedger, KeyFilters
from spendgate.ledger.engine import LedgerEngine
from spendgate.ledger.key_types import KeyChange, KeySpec
from spendgate.ledger.port import Held, Refused, ScopeRow
from spendgate.ledger.sql import KEY_INSERT, Flow, Value, q
from tests.contract.rig import T0, E, Rig, World

PEPPER = b"contract-pepper-0123456789abcdef"
KINDS = (ScopeKind.ORG, ScopeKind.PROJECT, ScopeKind.SERVICE, ScopeKind.USER)


def sql(rig: Rig, text: str, **params: Value) -> None:
    def flow() -> Flow[None]:
        yield q(text, **params)

    assert isinstance(rig.ledger, LedgerEngine)
    rig.run(rig.ledger._run(flow))


def old_key(rig: Rig, key_id: str, scope_id: str) -> None:
    """A key on a scope no release after 0.6.1 would put it on."""
    sql(rig, KEY_INSERT, id=key_id, scope_id=scope_id, now=T0)


class Deep:
    """org/project/service/user, a budget on the user and on the org, a key with sessions."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.scopes: list[ScopeRow] = []
        for kind in KINDS:
            parent = self.scopes[-1].id if self.scopes else None
            self.scopes.append(
                rig.run(rig.ledger.create_scope(kind, kind.value, parent, now=T0))
            )  # fmt: skip
        org, user = self.scopes[0], self.scopes[-1]
        self.org_budget = rig.run(rig.ledger.create_budget(org.id, Period.NONE, E("5"), now=T0))
        self.budget = rig.run(rig.ledger.create_budget(user.id, Period.NONE, E("100"), now=T0))
        rig.run(rig.ledger.add_key_record("key-1", user.id, now=T0))
        self.key = KeyPolicy("key-1", user.id, session_defaults=SessionDefaults(budget_nano=E("9")))
        self.world = World(user, self.budget, self.key, org)

    def hold(self, rid: str, cost: str, session: str | None) -> Held | Refused:
        return self.rig.hold(self.world, rid, cost, session=session)


def reason(result: Held | Refused) -> str:
    assert isinstance(result, Refused)
    assert "session:" not in str(result.refusal.details)  # another key's session is never named
    assert result.refusal.code is ErrorCode.FORBIDDEN
    return str(result.refusal.details["reason"])


def code(result: Held | Refused) -> ErrorCode:
    assert isinstance(result, Refused)
    return result.refusal.code


@pytest.mark.parametrize("session", [None, "s1"], ids=["plain", "session"])
def test_m24_the_org_binds_a_call_at_the_deepest_chain(rig: Rig, session: str | None) -> None:
    """Five links with a session: one link fewer in the walk and the org would not be there."""
    d = Deep(rig)
    held = d.hold("A", "1", session)
    assert isinstance(held, Held)
    assert {d.org_budget.id, d.budget.id} <= {item.budget_id for item in held.items}
    assert code(d.hold("B", "4.5", session)) is ErrorCode.BUDGET_EXHAUSTED  # the org's 5, held 1
    for scope in d.scopes:
        switch = KillSwitch(KillTarget.SCOPE, scope.id)
        made = rig.run(rig.ledger.engage_kill_switch(switch, actor="a", reason="r", now=T0))
        assert code(d.hold(f"K{scope.id}", "1", session)) is ErrorCode.KILL_SWITCH
        rig.run(rig.ledger.lift_kill_switch(made, actor="a", now=T0))
    rig.run(rig.ledger.disable_scope(d.scopes[0].id, actor="a", now=T0))
    assert reason(d.hold("C", "1", session)) == "scope_disabled"


@pytest.mark.parametrize("session", [None, "s1"], ids=["plain", "session"])
@pytest.mark.parametrize("damage", ["cycle", "order", "deep", "self"])
def test_m24_a_chain_that_cannot_be_read_in_full_refuses_the_call(
    rig: Rig, damage: str, session: str | None
) -> None:
    d = Deep(rig)
    _, project, _, user = d.scopes
    parents = {
        "cycle": [(project.id, user.id)],
        "self": [(user.id, user.id)],
    }
    if damage == "order":  # a user above a service
        sql(rig, "UPDATE scopes SET kind = 'user' WHERE id = :id", id=project.id)
    if damage == "deep":
        for n in range(4):  # user under user under user: longer than any walk
            above = user.id if n == 0 else f"deep-{n - 1}"
            sql(
                rig,
                "INSERT INTO scopes (id, kind, parent_id, name, path, created_at, step_count) "
                "VALUES (:id, 'user', :above, :id, :id, :now, 0)",
                id=f"deep-{n}", above=above, now=T0,
            )  # fmt: skip
        d.key = replace(d.key, scope_id="deep-3")
        d.world = replace(d.world, key=d.key)
        rig.run(rig.ledger.create_budget("deep-3", Period.NONE, E("100"), now=T0))
    for child, parent in parents.get(damage, []):
        sql(rig, "UPDATE scopes SET parent_id = :p WHERE id = :c", p=parent, c=child)
    assert reason(d.hold("A", "1", session)) == "scope_chain"
    assert rig.run(rig.ledger.get_reservation("A")) is None
    sessions = rig.ledger.list_scopes(kind=ScopeKind.SESSION, parent_id=None, after="", limit=9)
    assert rig.run(sessions) == ()  # nothing is left behind
    for budget in (d.org_budget, d.budget):
        (totals,) = rig.run(rig.ledger.totals(budget.scope_id, T0))
        assert totals.held_nano == 0


def test_m24_a_session_row_that_hangs_from_another_scope_refuses_the_call(rig: Rig) -> None:
    d = Deep(rig)
    held = d.hold("A", "1", "s1")
    assert isinstance(held, Held) and held.session_scope_id is not None
    other = rig.run(rig.ledger.create_scope(ScopeKind.ORG, "other", None, now=T0))
    rig.run(rig.ledger.create_budget(other.id, Period.NONE, E("100"), now=T0))
    sql(
        rig, "UPDATE scopes SET parent_id = :p WHERE id = :c", p=other.id, c=held.session_scope_id
    )  # fmt: skip
    assert reason(d.hold("B", "1", "s1")) == "scope_chain"


def nested(rig: Rig, d: Deep, levels: int) -> list[KeyPolicy]:
    """What 0.6.0 let `keys:write` build: key, session, key on that session, and so on."""
    above, keys = d.scopes[-1], []
    for n in range(levels):
        name = f"session:key-{n}:s"
        sql(
            rig,
            "INSERT INTO scopes (id, kind, parent_id, name, path, created_at, step_count, "
            "started_at, last_activity_at) VALUES (:id, 'session', :above, :name, :path, :now, 1, "
            ":now, :now)",
            id=f"ses-{n}", above=above.id, name=name, path=f"{above.path}/{name}", now=T0,
        )  # fmt: skip
        found = rig.run(rig.ledger.get_scope(f"ses-{n}"))
        assert found is not None
        above = found
        old_key(rig, f"nest-{n}", above.id)
        rig.run(rig.ledger.create_budget(above.id, Period.NONE, E("100"), now=T0))
        keys.append(KeyPolicy(f"nest-{n}", above.id, session_defaults=SessionDefaults()))
    return keys


def test_t_adm_13_m24_a_key_already_on_a_session_scope_never_spends(rig: Rig) -> None:
    d = Deep(rig)
    for n, key in enumerate(nested(rig, d, 5)):
        for session in (None, "s", "fresh"):
            result = rig.hold(d.world, f"{n}{session}", "1", key=key, session=session)
            assert reason(result) == "key_on_session"
    assert isinstance(d.hold("honest", "1", None), Held)  # nobody else is touched


def test_t_adm_13_the_operator_finds_and_stops_the_keys_on_session_scopes(rig: Rig) -> None:
    d = Deep(rig)
    keys = nested(rig, d, 3)
    ledger: AdminLedger = rig.ledger
    found = rig.run(ledger.list_keys_page(KeyFilters(on_session=True), offset=0, limit=9))
    assert [k.id for k in found] == [k.id for k in keys]
    assert {k.id for k in found} < {k.id for k in rig.run(ledger.list_keys())}
    assert [k.id for k in rig.run(ledger.list_keys(keys[1].scope_id))] == ["nest-1"]
    changed = rig.run(
        ledger.update_key("nest-0", lambda _: KeyChange(None, None, True, T0), actor="a", now=T0)
    )
    assert changed.expires_at == T0
    with pytest.raises(ValueError, match="session scope"):  # a rotation would make a new one
        rig.run(ledger.rotate_key("nest-1", grace_ms=0, pepper=PEPPER, actor="a", now=T0))
    for key in keys:
        assert rig.run(ledger.revoke_key(key.id, actor="a", now=T0)).revoked_at == T0


def test_t_adm_13_no_key_is_made_on_a_session_scope(rig: Rig) -> None:
    d = Deep(rig)
    held = d.hold("A", "1", "s1")
    assert isinstance(held, Held) and held.session_scope_id is not None
    before = rig.run(rig.ledger.list_keys())
    with pytest.raises(ValueError, match="session scope"):
        spec = KeySpec(held.session_scope_id, "k")
        rig.run(rig.ledger.create_key(spec, pepper=PEPPER, actor="a", now=T0))
    with pytest.raises(ValueError, match="session scope"):
        rig.run(rig.ledger.add_key_record("k", held.session_scope_id, now=T0))
    assert rig.run(rig.ledger.list_keys()) == before
    for kind in KINDS:  # nor a scope under one
        with pytest.raises(ValueError, match=r"below its parent|only an org"):
            parent = None if kind is ScopeKind.PROJECT else held.session_scope_id
            rig.run(rig.ledger.create_scope(kind, "x", parent, now=T0))


def test_t_adm_13_a_rotation_of_a_normal_key_still_works(rig: Rig) -> None:
    d = Deep(rig)
    made = rig.run(
        rig.ledger.create_key(KeySpec(d.scopes[-1].id, "k"), pepper=PEPPER, actor="a", now=T0)
    )
    new = rig.run(
        rig.ledger.rotate_key(made.record.id, grace_ms=0, pepper=PEPPER, actor="a", now=T0)
    )
    key = KeyPolicy(new.record.id, d.scopes[-1].id)
    assert isinstance(rig.hold(d.world, "A", "1", key=key), Held)
