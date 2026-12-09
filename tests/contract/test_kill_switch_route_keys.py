"""A model kill switch on a route key stops the calls of that route's model, on every ledger (M-49).

Since ADR-0057 a route key may be the catalog id of another entry: a LiteLLM app sends
`anthropic/claude-sonnet-5-5`, routed to the catalog id `openai/anthropic/claude-sonnet-5-5`. The
admin API accepts a model switch on `anthropic/claude-sonnet-5-5` (a bundled catalog id), so the
hold, which is where a switch is enforced behind its fence (M-29), must stop that route's calls.
"""

from dataclasses import replace

from spendgate.core.policy import KillSwitch, KillTarget
from spendgate.ledger.port import Held, Refused
from tests.contract.rig import T0, Rig, World

CATALOG_ID = "openai/anthropic/claude-sonnet-5-5"
ROUTE_KEY = "anthropic/claude-sonnet-5-5"


def hold(rig: Rig, w: World, rid: str, route_keys: tuple[str, ...]) -> Held | Refused:
    request = replace(rig.request(w, rid, "1", T0 + 1, model=CATALOG_ID), route_keys=route_keys)
    return rig.run(rig.ledger.hold(request))


def test_t_kil_15_m49_a_model_switch_on_a_route_key_stops_the_hold_of_that_routes_model(
    rig: Rig,
) -> None:
    w = rig.world("10")
    switch = KillSwitch(KillTarget.MODEL, ROUTE_KEY)
    made = rig.run(rig.ledger.engage_kill_switch(switch, actor="ops", reason="r", now=T0))
    refused = hold(rig, w, "A", (ROUTE_KEY, "sonnet"))
    assert isinstance(refused, Refused)
    assert refused.refusal.code.value == "kill_switch"
    assert isinstance(hold(rig, w, "B", ("sonnet",)), Held)  # another model's routes: not named
    rig.run(rig.ledger.lift_kill_switch(made, actor="ops", now=T0 + 2))
    assert isinstance(hold(rig, w, "C", (ROUTE_KEY,)), Held)


def test_t_kil_15_m49_a_model_switch_on_the_catalog_id_still_stops_every_route_to_it(
    rig: Rig,
) -> None:
    w = rig.world("10")
    switch = KillSwitch(KillTarget.MODEL, CATALOG_ID)
    rig.run(rig.ledger.engage_kill_switch(switch, actor="ops", reason="r", now=T0))
    for rid, keys in (("A", (ROUTE_KEY,)), ("B", ())):
        assert isinstance(hold(rig, w, rid, keys), Refused)
