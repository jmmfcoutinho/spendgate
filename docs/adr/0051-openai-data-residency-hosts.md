# ADR-0051: An OpenAI data residency or FedRAMP host is priced with its uplift

**Status:** Accepted (amends [ADR-0028](0028-price-coverage-and-regional-prices.md), point 3, as
[ADR-0034](0034-vertex-unlisted-region.md) does for Vertex AI)
**Date:** 2026-12-02

## Context

OpenAI serves its API on a global host (`api.openai.com`) and on data residency hosts named
`<region>.api.openai.com`, and FedRAMP organisations call `gov.api.openai.com`. Its pricing page
(read 2026-12-02) says: "Regional processing (data residency) endpoints are charged a 10% uplift for
models released on or after March 5, 2026" and "FedRAMP endpoints are also charged a 10% uplift".
Its data residency guide lists the hosts: `us`, `eu`, `au`, `jp`, `in` and `ae` with regional
processing, and `ca`, `gb`, `kr` and `sg` with regional storage only; it says "Data residency
endpoints are charged a 10% uplift for models released on or after March 5, 2026". The FedRAMP help
article names `gov.api.openai.com`. No page limits the uplift to some meters. Sources:
[pricing](https://developers.openai.com/api/docs/pricing),
[data residency](https://developers.openai.com/api/docs/guides/data-residency),
[FedRAMP](https://help.openai.com/en/articles/20001070-chatgpt-enterprise-and-api-platform-for-fedramp).

spendgate took the catalog price for the `openai` provider whatever the `base_url`, and the bundled
catalog has only the global prices. A deployment on `eu.api.openai.com` was held and booked 10% low
on every call of a model the uplift covers (200K input and 100K output tokens of `gpt-6-luna`: 0.070
USD booked where OpenAI bills 0.077), so a budget could be passed by up to 10%. Nothing warned.

The catalog can already express the price: an entry scoped to `regions` with a `price_multiplier`
(ADR-0028; Azure's Data Zone entries use the multiplier). What was missing is the deployment's
region: an `openai` deployment had one only if the operator wrote `region:`.

## Decision

- **The host names the region.** An `openai` deployment whose `base_url` host is
  `<label>.api.openai.com` has the region `<label>` (`eu`, `gov`, ...), compared without case and a
  trailing dot. The host is read once, by `core.hosts.url_host`, for this and for whether a rejected
  call came from the provider's own host (ADR-0044), so a host with the regional price is OpenAI's own
  there too. A `region` that says otherwise is a load error; the same one, or none, is accepted.
  Every other host, `api.openai.com` included, keeps the configured `region` (an egress proxy in front
  of a regional host: set `region:` to price it as that host).
- **Such a route is priced only by entries that list its region**, as a Vertex AI route is
  (ADR-0034). A host no entry lists (a region OpenAI adds, a mistyped label) is refused at start (exit
  3, naming the route and the region), and a call is refused with `model_not_priced` while no entry for
  it is in force. It is never booked at the global price. A route that mixes the global host and a
  regional one is refused (one route, one price, ADR-0028 point 4).
- **An operator's region-less override is not skipped without a word.** An entry that lists a
  deployment's region always wins over a region-less one (ADR-0028), and a data residency route
  takes nothing else, so a `catalog.paths` entry of an `openai` id without `regions` prices only the
  deployments without a region. For every `openai` route whose deployments have a region (a data
  residency or FedRAMP host, or `region:` on any other host): when that override is the region-less
  entry in force on some date from today on (without a clock, from the operator's newest entry of
  the id on) and it is at least as new as a bundled regional entry then in force for the region,
  start-up refuses the route (exit 3). The error says to keep the override for the global host and
  add a copy for the region at the bundled regional entry's multiplier (1.1 where the uplift
  applies, 1 for an exempt model), and prints the command:
  `spendgate catalog draft --config <config> --like openai/<model> --as openai/<model> --regions
  <region> --multiplier <m> --out <file>`. Copying at 1, or moving the override to `regions`, would
  book the regional host without the uplift or drop the override from the global host. A regional
  entry of the operator's own for that region means the region was priced on purpose; an override
  file that restates a bundled regional entry word for word counts as one. When that own regional
  entry is older than the own region-less entry in force with it (the global price was raised and
  the regional copy forgotten), start-up does not refuse, since a region may be priced differently on
  purpose, but warns (`check-config`, `serve` and library mode), naming both entries and the same
  command. Library mode loads a config file with its clock, as `serve` does, so it refuses what
  `serve` refuses.
- **The host is read as the HTTP client reads it** (`httpx`), so a host written with other full
  stops (`eu。api。openai。com`, which IDNA turns into `eu.api.openai.com`) is the same host.
- **The bundled catalog prices every OpenAI model on every listed host** (`ae au ca eu gb in jp kr sg
  us`, and `gov`), with one Region-scoped entry per model that copies its region-less entry and adds
  `price_multiplier: "1.1"`, which scales every meter. A model is exempt on the data residency hosts
  only when a dated snapshot (on the data residency guide or the model page) shows it was released
  before 2026-03-05; on `gov` no model is exempt. A model without a dated snapshot takes the uplift:
  when the source does not say, the higher rate. The storage-only hosts take the uplift too, as the
  data residency guide says of every data residency endpoint.
- No new config key, error code, endpoint, ledger or catalog schema change. Library mode without a
  config file always calls `api.openai.com` and is unchanged.

## Consequences

- A route on a data residency or FedRAMP host is held and booked 10% higher for the covered models
  after the upgrade, and its call rows carry the region (`openai/gpt-6-luna@2026-11-13~eu`).
- A route on a host the catalog does not list stops starting (exit 3). Price it in a `catalog.paths`
  file (`regions: [<label>]`), for example with `spendgate catalog draft --like openai/<model>
  --region eu --as openai/<model> --regions <label>`.
- An operator-priced `openai/*` id with only a region-less entry is refused on a regional host until
  an entry lists that host, and so is an override of a bundled id that is at least as new as its
  regional entry (a `catalog import` from LiteLLM writes such overrides).
- A deployment on any other host that sets `region` to one of the labels above takes that regional
  entry, as `region` always selected a Region-scoped entry (ADR-0028); another `region` on an `openai`
  deployment now gets the start-up warning that no entry of its id lists it.
- Models with no dated snapshot (`gpt-6-*`, `gpt-5.6-*`, `chat-latest`, `gpt-5.3-codex`, the
  embedding, speech and transcription models) are booked at the uplift on the data residency hosts.
  For the older embedding and audio models that may be 10% more than OpenAI bills; a dated source
  would let us drop it.
- Every OpenAI price change must now be made in two entries;
  `tests/unit/test_openai_residency_catalog.py` fails until both agree.
