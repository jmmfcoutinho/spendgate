# ADR-0053: A call is booked at the service tier it ran at

**Status:** Accepted
**Date:** 2026-12-02

## Context

OpenAI bills one model at several processing tiers: Standard, Fast (named Priority until
2026-07-30), Flex and, for a few models, Ultrafast. A chat or Responses request chooses one with
`service_tier`; a request that names none runs at the project's default, which an organisation can
set to Fast. Azure OpenAI does the same per deployment: a Global Standard or US Data Zone deployment
set to priority processing bills its priority meters for every call that names no tier. On the
pricing page (read 2026-12-02) Fast costs 2 times Standard on most current models, 2.5 times on
`gpt-5.5` and 1.7 to 1.8 times on older ones; Flex is half; Ultrafast is 6 times (3 times
on `gpt-6.2-astra` and `gpt-6.2-sol` through 2027-02-28). Azure's priority meters are 1.75 to 2.5
times its standard ones (Azure Retail Prices API, read 2026-12-02).

OpenAI's answer names the tier that served the call. Measured (live calls to `api.openai.com`,
2026-12-02): `service_tier` is on a plain chat or Responses answer, on every chat stream chunk, the
usage chunk included, and on the terminal Responses event (`response.completed`,
`response.incomplete`). The earlier Responses events (`response.created`, `response.in_progress`)
repeat what the request asked for (`auto` when it named nothing), not what served it. OpenAI's
reference says the answer carries the field when the request set `service_tier`; it does not say
so when the request names none. OpenAI reports Fast as `fast`, or as `priority` for GPT-5.6 and
earlier models ("the response returns priority whether the request specifies priority or fast",
Fast guide). No header names the tier.

Azure is believed, not measured: no Azure answer was read (no key). Microsoft's priority processing
page shows `service_tier` with `priority` or `default` in the answers of deployments that have
priority processing; whether every Azure answer, stream chunk and `api-version` carries the field is
not known. The Azure fixtures were edited by hand to that page's shape.

spendgate refused `service_tier` from callers, because it changes the price and the hold is sized
at the catalog's (Standard) price. It did not send one either, and it did not read the one the
answer named. So on a project or deployment whose default is a dearer tier, every call was held and
booked at the Standard price while the provider billed up to 2.5 times that, and a budget could be
passed by the difference.

Anthropic has a similar account setting: a workspace's `default_inference_geo`. A request that
names no `inference_geo` runs at that default, and `us` costs 1.1 times the standard rate on every
token meter of Claude 4.6 and later models (data residency page, read 2026-12-02). Organisations that
had opted out of global routing were moved to exactly that default. The answer names it in
`usage.inference_geo`.

## Decision

1. **The answer's tier prices the call** (M-46), on every OpenAI-shaped chat and Responses answer
   (`openai` and `azure_openai`). A catalog entry's meters are the Standard price; its new
   `service_tiers` field lists what each other tier multiplies every meter by, applied with
   `price_multiplier`. `default` costs the entry's prices; a listed tier costs its multiplier. A
   stream is read where the tier is said: the usage chunk of a chat stream (two chunks that name
   different tiers leave it unknown; a chunk that names none, such as the content-filter chunk Azure
   documents, says nothing of it), the terminal event of a Responses stream. A stream that ends
   before its usage (cut, left by its client, stopped by the gateway) is charged its hold (M-13)
   times the tier it had named, never less than the hold: the provider bills what it generated at
   that tier. A chat stream names it on every chunk; a Responses stream only in its last event, so
   before that the tier its first events echo counts when the request set one (`auto`, and the
   `default` the gateway sends, name none). A completed Responses stream whose last event names no
   tier takes the same echo, so finishing never costs less than being cut. A plain answer (or a
   5xx or a timeout after the call was sent) without usable usage is charged its hold at the tier
   it names, the same way; a 4xx keeps its own minimum
   ([ADR-0044](0044-rejected-calls-cost-what-they-may-be-billed.md)).
2. **What a tier the answer does not give costs.**
   - **An answer that names no tier** (no `service_tier`, or null, or `""`) is priced by one rule,
     decided in one function (`core.cost.unnamed_tier`): the entry's own prices when the entry has
     no `service_tiers` (an operator's own entry, typically), as before this ADR; the dearest tier
     the entry lists when the deployment is on OpenAI's own host (`api.openai.com`,
     `*.api.openai.com`), where the request names `default` (point 4) and every answer was measured
     to name its tier, so one that does not is not trusted; the standard tier on Azure and every
     other host, whose answers are not known to name a tier the request did not ask for. An
     operator who turned on a dearer tier there (an Azure deployment set to priority processing, an
     account default behind a compatible server) declares it with a price override
     ([catalog how-to](../catalog-how-to.md#account-defaults-that-change-the-price)). A live Azure
     check may refine the Azure branch. The rejected alternative, the dearest tier everywhere,
     booked the documented LiteLLM set-up at its whole hold on every call, and every Azure call at
     up to 2.5 times should Azure leave the field out.
   - **A tier that cannot be priced never lowers the charge.** A tier the entry does not list, one
     that is not a string, or chunks of one stream that name different tiers, are priced at the
     dearest tier the entry lists, never below 1, as M-13 and M-39 treat what cannot be read. An
     entry without `service_tiers` cannot say what such a tier costs, so the call costs the larger
     of its hold and its usage at the entry's price, as a doubtful usage does (M-39): its usage
     above the hold is still booked as reported (M-03). An entry with `service_tiers: {}` says the
     model has no tier but Standard.
3. **The bundled catalog lists every tier.** Each `openai/*` chat and Responses entry, region-less
   and regional alike, lists the tiers on OpenAI's pricing page, with Fast under both `fast` and
   `priority`; a model with none lists `{}`. Ultrafast on `gpt-6.2-astra` and `gpt-6.2-sol` is 3
   times through 2027-02-28 and 6 times from 2027-03-01 (Pacific time): each has a second, dated
   entry from 2027-03-01, a UTC date, so the first hours of that day are booked at 6. A ratio that is not exact
   (`gpt-4o-mini` Fast, 5/3) is rounded up, and a model whose meters differ takes the dearest ratio
   for all (`gpt-5.4` Flex: 0.52, its cached-input ratio, where the others are 0.5). `scripts/azure_prices.py` reads Azure's priority
   meters (it skipped them before) and writes `service_tiers: {priority: R}` on the Global and Data
   Zone entries of a model that has them, R being the largest ratio of a priority meter to its
   standard twin in any Region, rounded up. An Azure entry of a model with no priority meter (and
   the hand-written bare `azure_openai/*` ids) has no `service_tiers`: should Azure add a tier
   before the catalog does, a call at it costs at least its hold, not the Standard price.
4. **On OpenAI's own hosts the request names the Standard tier.** A chat or Responses request to
   `api.openai.com` or a data residency or FedRAMP host (`*.api.openai.com`, ADR-0051) is sent with
   `service_tier: "default"`, which overrides the project's default. The call then runs and bills
   at the price it was held at. Point 1 still reads the answer, so an account where the field had
   no effect is booked right. The field is added after the client's body is checked and is a few
   bytes, within the 8 KiB the sent body may grow by (M-42).
5. **Azure and other hosts get no field.** For Azure, the answer's tier prices the call (point 1):
   an old `api-version` may refuse the field, and a deployment set to priority processing was chosen
   by its owner. Hosts that are not OpenAI's (LiteLLM, vLLM, an egress proxy) are sent nothing new:
   they may reject an unknown field.
6. **A client still may not name a tier.** `service_tier` stays refused before routing (400,
   `param: service_tier`), so nothing is held at a price the request could raise.
7. **Anthropic is documented, not changed.** An operator whose workspace defaults to `us` prices
   it with an override entry at 1.1 times (`price_multiplier: "1.1"`, or
   `spendgate catalog draft --like anthropic/<model> --as anthropic/<model> --multiplier 1.1`):
   [catalog how-to](../catalog-how-to.md#account-defaults-that-change-the-price). spendgate does
   not send `inference_geo` (Anthropic answers 400 to it on models before 4.6 and in workspaces that
   allow only `us`) and does not read `usage.inference_geo`.

## Consequences

- An `openai` deployment on OpenAI's own host now runs every chat and Responses call at Standard,
  even where the project's default is Fast: an operator who bought Fast for latency loses it
  through spendgate. Upgrade note in the CHANGELOG.
- An `openai` deployment whose project has Scale Tier may stop drawing on its committed units:
  OpenAI's earlier reference said only `auto` (or no tier) uses them and `default` runs at the
  pay-as-you-go rate; today's reference no longer says, and it was not measured. Those calls are
  then billed per token on top of the units already paid for; spendgate books them at the Standard
  price, which is what such a call costs. There is no setting to leave the field out (this ADR adds
  no config key). Upgrade note in the CHANGELOG.
- An Azure deployment set to priority processing is booked at its priority price when its answer
  names `priority`, as Microsoft's page shows (believed; not measured). Its calls are still held at
  the Standard price, so a call can be booked above its hold (M-03), and a budget can
  be passed by at most one call's difference, as with any usage above the hold.
- An answer that names no tier is booked at the standard price on Azure and on a compatible server
  (LiteLLM, vLLM): an account there whose default is a dearer tier, and whose answers do not say
  so, is booked low until its operator declares that tier with a price override. On OpenAI's own
  hosts such an answer is booked at the model's dearest tier, up to 6 times; the request names
  `default`, so it is not expected.
- A stream that ends before its usage and named no tier (an Azure Responses stream before its last
  event, typically) is charged the hold at the standard price; near the output ceiling a priority
  deployment bills up to its multiplier times that.
- `calls` rows do not record the tier; the charge shows it.
- `catalog draft` copies `service_tiers` from its source entry. `catalog import` (LiteLLM) writes
  none, so an imported entry costs its own price on an answer that names no tier and at least its
  hold on one that names a tier other than `default`.
- No new config key, error code, endpoint or ledger change. The catalog schema gains an optional
  field, so an older spendgate refuses a catalog file that uses it.
