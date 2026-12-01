# spendgate design at a glance

**spendgate** is a small, auditable LLM spend guard: a Python SDK plus an OpenAI/Anthropic-compatible proxy. The proxy holds the provider keys and refuses any call that could break a budget, before the provider is contacted. It is built and tested locally; cloud patterns come later (see the [roadmap](../ROADMAP.md)).

## What it guarantees

1. **Hard budgets.** Before forwarding, the worst-case cost is held in every budget the call belongs to (org → project → service → user → session), in one database transaction. Afterwards the real cost is settled once. Invariant: `spent + held ≤ effective cap + recorded overrun + recorded excess`. Overruns (real cost above the hold) are recorded, exposed as metrics and shown in status. By default they block the budget until acknowledged. A call is free only if it never reached the provider, the provider throttled it (429), or the provider rejected it with an error and no usage. Anything else after sending (5xx, timeout, stream cut, client cancel) is charged the full hold unless usage came back, so the provider can never bill something we didn't book.
2. **Fail closed.** The guard refuses before any upstream contact on any of these:
   - unknown or unpriced model
   - missing FX rate or output ceiling
   - unreachable ledger
   - kill switch
   - bad key

   Price data cannot switch this off. Any opt-out lives in `spendgate.yaml` under `fail_open:` and is logged at start.
3. **Agent sessions are bounded.** A call that sends `X-Spendgate-Session` gets that session's budget, step limit, time limit and idle expiry, taken from the key's defaults. A runaway loop gets `session_limit_reached`. A call without the header has no session limits (the key's parent budgets are the backstop) unless the key sets `session_required`, which refuses it; `max_new_sessions_per_hour` (60 by default) bounds how fast ids can be minted.
4. **Provider throttling handled.** A provider 429 cools that deployment down: for `Retry-After` when given, else for a short random 250 to 500 ms ([ADR-0021](adr/0021-short-throttle-cooldown.md)). The guard then tries the next deployment of the same model within the same reservation, and a call that finds every deployment cooling waits up to 1 s for one to come back. Failover happens only when the provider did not process the attempt, so it is free and never double-charged. If none is left, it returns `upstream_throttled`, never `budget_exhausted`.
5. **Traceable.** Every call records key, scopes, session, user, tags, model, deployment, tokens, price row, catalog checksum, cost, FX and latency. `spendgate usage --by service,model --since 7d` answers who spent what.
6. **Unbypassable when deployed with the perimeter.** In Docker Compose, apps sit on an internal network and only the guard has provider keys and internet access. Automated tests prove it.

## How it is built

- **Pure core:** money as integer nano-units, prices, cost, estimates, policy, limits and settlement rules.
- **One I/O-free `pipeline` package** with 10 ordered steps. It is driven by the HTTP `gateway` (proxy mode) or by an httpx transport (`local`, SDK mode). The SDK quick start is one call, `spendgate.local.guard(cap="5 USD")`; a cap in another currency needs an FX rate.
- **Providers:** one small adapter per provider (OpenAI, Azure OpenAI, Anthropic, Bedrock, Google, Azure Speech, ElevenLabs).
- **Ledger:** SQLite for one host, Postgres for shared use, behind one contract tested identically on both.
- **Prices are data:** `catalog/prices.yaml`, with a JSON Schema. A new model is a data edit.
- **Small and auditable** (hard limits checked in CI): modules ≤ 400 formatted lines and functions ≤ 50, with `# fmt: skip` on tables only (the total-size limit was dropped by [ADR-0007](adr/0007-drop-the-total-size-limit.md)), ≤ 6 base dependencies, no ORM, no Redis, no telemetry, and a one-page `how-money-is-protected.md` naming the files and tests behind each guarantee.

## Design documents

| Doc | What it fixes |
|---|---|
| [decisions.md](./decisions.md) | Name, Apache-2.0 licence, hosting, ledger currency, no telemetry, providers, Python 3.13+, local-first |
| [architecture.md](./architecture.md) + [ADRs](./adr/) | Packages, import rules, pipeline order, Starlette, fail closed, integer money, SQLite + Postgres |
| [protocol.md](./protocol.md) + [admin-openapi.yaml](./admin-openapi.yaml) | Endpoints, allowlists, headers, error codes and statuses, admin API |
| [data-model.md](./data-model.md) + [ledger-state-machine.md](./ledger-state-machine.md) | Tables (SQL), reservation states, 19 money scenarios (simulated in SQLite) |
| [catalog-schema.md](./catalog-schema.md) (+ `.json`, example) | Price file format; every price of a private tool that predates spendgate, expressed as data |
| [threat-model.md](./threat-model.md) | Threats, controls, test ids, accepted risks |
| [CONTRIBUTING.md](../CONTRIBUTING.md) + `lightweight_report.py` | Code style, tests, quality gates, size report, release process |
| [reviews/](reviews/) | Code, security, load, verification and live-smoke reviews of v0.1 and the v0.2 live smoke test, with findings and severities |

## Accepted risks

| Risk | Why accepted |
|---|---|
| The guard itself may reach any internet host (no egress allowlist yet) | Network perimeter still blocks apps; allowlist is on the roadmap |
| Whoever controls the host (root) can read keys and edit the ledger | Out of scope for an application; protect the host |
| A key holder can mislabel user, tags or session inside its own scope | Labels never move money to another budget |
| Provider-reported usage is billed as reported | Absurd numbers are flagged and alerted, never silently capped |
| A key holder can lock its own budget with open holds until leases expire | Limits per key bound it; leases expire |
| Failed authentication is not throttled per caller address | A fake key costs one indexed ledger read and nothing else; many callers can share one address |

Also by design: SDK-only (library) mode is cooperative. Code holding a provider key can skip it; the proxy plus perimeter is the enforced mode.

## Name check

The name check is done: the trademark registers (USPTO; EUIPO, UK IPO and national offices through TMview) were searched on 2026-11-20 with no result for "spendgate"; see [decisions.md](decisions.md).
