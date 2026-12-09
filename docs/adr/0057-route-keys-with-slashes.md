# ADR-0057: A route key may contain `/`

**Status:** Proposed; point 4 amended by [ADR-0059](0059-a-model-switch-stops-every-name-of-the-model.md)
(a kill switch by model also matches route keys)
**Date:** 2026-12-09

## Context

An app built on the LiteLLM SDK names models the way LiteLLM does: `anthropic/claude-sonnet-5-5`,
`gemini/gemini-3.1-pro-preview`, `openai/gpt-5.5`. When its upstream is a LiteLLM proxy, which
expects the same names on an OpenAI-compatible `/v1/chat/completions`, spendgate sits between them
as an `openai` deployment with the proxy's `base_url` (#188).

Up to 0.8.0 none of these names could be routed. A route key had to match
`^[A-Za-z0-9][A-Za-z0-9._-]*$`. A name without a route of that name is looked up as a catalog id,
and a catalog id fixes the adapter (`anthropic/...` needs `anthropic` deployments, which speak the
Messages API), so every call was refused `model_not_allowed`. Catalog ids already allow `/` in their
model part, and `deployments[].model` already sets the name sent upstream: only the route key was in
the way.

## Decision

1. A route key (`models.<name>`) is one or more segments joined by `/`. Each segment starts with a
   letter or digit and goes on with letters, digits and `._:-`. Every key valid before stays valid.
2. Lookup is unchanged: the requested name is looked up as a route key, then as a catalog id
   (`pipeline.steps.find_route`). A name without a route is refused (`model_not_allowed`) before any
   hold, as before.
3. A route key that is the catalog id of another route is refused at start. The route key would win
   the lookup, so callers naming that catalog id would be sent to another route, at another price. A
   route key equal to its own route's catalog id names the same price and is allowed.
4. Nothing else changes meaning. A key's `allowed_models` matches the route key or the catalog id (a
   glob such as `anthropic/*` now also matches a route key that starts so); budget `model_filter`s,
   kill switches by model, metrics and logs use the catalog id.

## Consequences

- An app keeps the names its upstream expects. The price is an `openai/...` catalog override the
  operator writes for each model behind the proxy, as for any OpenAI-compatible server
  ([litellm-comparison.md](../litellm-comparison.md#model-names-as-a-litellm-app-sends-them)).
- An allow list written as `anthropic/*` admits such a route. That is what its author asked for (the
  same model, through another host), and it is documented beside the routing.
- A budget filter or kill switch written against the provider's own id (`anthropic/*`) does not
  match the route's catalog id (`openai/anthropic/...`). This is the existing rule that filters match
  catalog ids, not aliases; `check-config` already warns about a bootstrap filter that matches no
  routed id.

## Rejected

- **A per-route list of aliases (`match: [...]`).** One more concept beside the route key, with the
  same collision question; a key with `/` does the same with no new field.
- **Reading `<provider>/` as a hint to pick an OpenAI-compatible deployment.** It would guess routes
  from names, which fail-closed routing does not do.
- **The roadmap's generic OpenAI-compatible provider.** Still wanted, for pricing and limits per
  server, but it does not remove the need to route these names.
