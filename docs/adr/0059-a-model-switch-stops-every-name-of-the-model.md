# ADR-0059: A model kill switch stops the model under every name a client can send

**Status:** Proposed (amends point 4 of [ADR-0057](0057-route-keys-with-slashes.md) for kill
switches; extends [ADR-0045](0045-an-accepted-stop-is-applied.md))
**Date:** 2026-12-09

## Context

Since ADR-0057 a route key may contain `/`, so it can be the catalog id of another entry: a LiteLLM
app sends `anthropic/claude-sonnet-5-5`, routed to the catalog id
`openai/anthropic/claude-sonnet-5-5` on an `openai` deployment that points at the proxy. ADR-0057
refuses a route key that is the catalog id of another *route*, but not one that is the id of an
entry no route uses, such as the bundled `anthropic/claude-sonnet-5-5`.

An operator who stops that model names it the way its clients do. The admin API checks a model
switch's `target_ref` against every catalog entry (M-30: "a known one that no deployment uses is
accepted"), so `anthropic/claude-sonnet-5-5` is accepted with 201. But a model switch matched only
the catalog id of the call's route (`core.policy.matching_kill_switch`, in the hold and at each beat),
so the calls under that name went on. A budget `model_filter` is protected against the same mistake
(refused when it matches no routed catalog id); a kill switch was not. A provider switch on
`anthropic` does not stop them either: the provider of the route is `openai`.

## Decision

1. **A model switch matches the call's catalog id or any route key to that catalog id.** The
   pipeline gives every call the keys of every route to its catalog id (`pipeline.steps.route_keys`),
   and the switch is matched against them wherever switches are: in the ledger's hold, before and
   behind its fence (M-29), and at each beat of a call in flight (M-31). So a switch named as a client
   names the model stops that model under every name: its route key, any other route key to it, and
   its catalog id.
2. **What the admin API and the CLI accept is unchanged.** `target_ref` is still a catalog id; a
   route key that is not one (`sonnet`) is refused as an unknown model, as before.
3. **A provider switch is unchanged.** It names the adapter that sends the call (`openai` for a
   LiteLLM proxy), the one whose credentials and host are used; the provider behind a proxy is not
   something spendgate sees.

## Consequences

- A switch on `anthropic/claude-sonnet-5-5` now stops the route keyed by it and every other route to
  its catalog id `openai/anthropic/claude-sonnet-5-5` (a native route to `anthropic/claude-sonnet-5-5`
  cannot exist beside that key: ADR-0057 refuses the config). A switch engaged on 0.9.0 under that
  name starts to apply on upgrade: lift it first if it is no longer wanted.
- Holds carry the route keys (`HoldRequest.route_keys`); nothing is stored and the ledger schema is
  unchanged. A switch's route keys are those of the configuration that admitted the call: a reload
  that adds a route key does not change the calls already in flight.
- Not stopped, as before: a model whose routes are neither keyed by the switch's `target_ref` nor
  priced as it. With only a route `claude` to `openai/anthropic/claude-sonnet-5-5`, a switch on
  `anthropic/claude-sonnet-5-5` names an entry no call uses; the operator switches the catalog id
  of the route. The 201 still does not say which routes a switch covers.

## Rejected

- **Refusing at create a model switch that no route serves but that is the key of a route with
  another catalog id, naming that id.** The operator would be told, but the model would run on until
  they engaged a second switch; decision 1 stops it with the first. Refusing every switch that no
  route serves would also refuse the switches engaged ahead of routing a model, which M-30 accepts on
  purpose. Listing in the 201 which routes a switch covers would help with the `claude` case above;
  it is a new field of the admin API, left for a later minor release.
- **Accepting any route key as `target_ref`.** It would widen the admin API in a security release;
  with decision 1 a key that is a catalog id already works, and a plain alias names its catalog id.
- **Matching the provider of a route key's first segment.** It would guess providers from names,
  which ADR-0057 rejected for routing.
