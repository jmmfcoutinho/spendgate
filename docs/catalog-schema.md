# Price catalog schema

Prices and model metadata are validated data, never code. Files: `catalog/prices.yaml` (bundled),
`catalog/schema.json` (here: [catalog-schema.json](../src/spendgate/catalog/schema.json), JSON Schema 2020-12), an
optional local override file. [catalog-example.yaml](catalog-example.yaml) is the example and holds every
price of a private tool that predates spendgate, except Realtime (on the roadmap). Consumers: `core/catalog.py`, `core/cost.py`.
`spendgate.config` reads the YAML files and computes their sha256; `core.catalog.parse(dicts, sha)` validates and
resolves them (core never reads files). No remote fetch at serve time: `spendgate catalog import` downloads
LiteLLM's price file only when an operator runs it, to draft an override file ([ADR-0014](adr/0014-catalog-import-command.md)), and
`spendgate catalog draft` writes a `verified: false` stand-in priced like another entry ([how-to section 9](catalog-how-to.md#9-when-a-model-has-no-price)).

```
uvx check-jsonschema --schemafile src/spendgate/catalog/schema.json docs/catalog-example.yaml   # from the repository root
```

## 1. Conventions

- **Decimal strings.** Every price and multiplier is a quoted string (`"0.012"`). YAML floats are
  rejected by the schema; the loader parses with `Decimal`.
- **Units in field names.** `_per_mtok` = per 1,000,000 tokens; `_per_minute` = per audio minute;
  `per_1k_characters`; `per_image`. All prices are in the entry's `currency`.
- **Money out.** Cost is computed exactly in the native currency, then converted once to integer
  nano-units of the ledger currency (`ledger.currency`) with ceiling rounding (section 5).
- **Provider part of `id`** is the slug = adapter module name (`openai`, `azure_openai`, `anthropic`, `bedrock`,
  `google`, `azure_speech`, `elevenlabs`); the model part is what the caller sends. There is no `vertex` slug:
  Vertex is an auth mode of `google`. Hyphenated slugs fail the schema.

## 2. Entry fields

| Group | Field | Type / values | Required | Meaning |
|---|---|---|---|---|
| Identity | `id` | `provider/model` | yes | Lookup key |
| | `mode` | chat, responses, messages, embedding, transcription, speech, image | yes | Endpoint family; decides which meters are mandatory and which endpoints the model may be sent to ([ADR-0033](adr/0033-caller-caused-errors-do-not-open-the-breaker.md)) |
| Price | `currency` | USD, EUR | yes | Currency of all meters |
| | `effective_from` | date | yes | First day this entry applies |
| | `source_url` | https URL | yes | Provider's official page |
| | `verified` | bool | yes | A person compared every price to `source_url` |
| | `checked_on`, `note` | date, text | no | Audit trail |
| | `deployment_type` | global, data_zone, regional, standard, batch, flex, priority, provisioned | no | Documentation of what the price is for |
| | `region` | slug | no | Documentation (for example `swedencentral`); never used for lookup |
| | `regions` | list of slugs, at least one, no repeats | no | The deployment Regions this entry prices, and only those (section 3, [ADR-0028](adr/0028-price-coverage-and-regional-prices.md)). Absent: every Region no entry in force lists, and deployments without a `region` |
| | `price_multiplier` | decimal > 0, default `"1"` | no | Applied to every meter, for example Data Zone over Global |
| | `service_tiers` | map of tier name (lower-case, up to 32 letters, digits or `_`; not `default`) to decimal > 0 | no | What each service tier other than the standard one multiplies every meter by, with `price_multiplier`. An OpenAI or Azure OpenAI chat or Responses answer is booked at the tier it names; see `service_tiers` below ([ADR-0053](adr/0053-a-call-is-booked-at-the-tier-it-ran-at.md), M-46) |
| Meters | `meters` | object, at least one | yes | See below; all members optional, subject to mode rules |
| Long context | `long_context` | `threshold_input_tokens`, `input_multiplier`, `output_multiplier` | no | Per model, never global |
| Limits | `limits.max_output_tokens` | int | **yes** for chat, responses, messages, and for a transcription or speech entry with an output meter (`output_per_mtok`, `reasoning_per_mtok` or `audio_output_per_mtok`) | Last link of the output-ceiling precedence (request, key, catalog; none means refuse, protocol 2.1); used by worst-case estimation. A token-billed transcription or speech call is held at this value alone: no request field bounds the transcript or the audio, so it must be the model's documented output limit ([ADR-0031](adr/0031-transcription-output-ceiling.md), M-19; [ADR-0042](adr/0042-hold-covers-every-meter.md), M-26). |
| | `limits.context_window` | int | no | Request validation |
| | `limits.max_image_tokens` | int | no | Input tokens the hold assumes for each image part: the most the model bills for one image at any detail level a client can request, plus a margin. Unset means the conservative default of 61,000 (the largest per-image cost a provider documents, 48,169, plus 25 percent). Set it only to lower the hold, citing the provider page and the date it was read in the entry's `note` or a comment above the entry (M-14). Where the provider documents no rule (GPT Image), a measurement recorded under `docs/reviews/`, with its script and request ids, may stand in ([ADR-0065](adr/0065-image-generation-mode.md)). `tests/unit/test_catalog.py` keeps a per-provider minimum table that every bundled entry must meet |
| | `limits.image_output` | either `patches` (quality to int, at least one) and `multipliers` (quality to decimal string, optional), or `sizes` (`512`, `1K`, `2K`, `4K` to int, at least one) and `extra_tokens` (int, 0 to 1,000,000, default 0) | **yes** for image, refused elsewhere | GPT Image: the parameters of OpenAI's token calculator for this model: patches along the longer edge by quality (`low`, `medium`, `high`, `xhigh`, `max`), and what a quality's count is multiplied by, rounded up (absent: 1; only qualities that have patches). A quality without patches is refused as `model_not_priced` (M-55, [ADR-0065](adr/0065-image-generation-mode.md)). Gemini: the output tokens of one picture by `imageSize`, from Google's pricing page, and the output allowed beside it (thinking, text); the picture's tokens plus `extra_tokens` are sent as `maxOutputTokens` and held. A size without tokens is refused as `model_not_priced`; such an entry must price `output_per_mtok`, at most `image_output_per_mtok`, and no `image_input_per_mtok`. `sizes` loads only on `google` entries and `patches` only on `openai` ones, the adapters that enforce them (M-56, [ADR-0066](adr/0066-gemini-image-models.md)) |
| Lifecycle | `deprecation_date` | date | no | First day the model is refused (set it to the provider's shutdown date) |

### Meters

| Meter | Unit | Billed on usage field |
|---|---|---|
| `input_per_mtok` | per 1M tokens | `input_tokens` (text or other non-audio input) |
| `cached_input_per_mtok` | per 1M | `cached_input_tokens` (subset of `input_tokens`) |
| `cache_write_per_mtok` | per 1M | `cache_write_tokens` (subset of `input_tokens`) the answer does not split by lifetime; at least each of the two below |
| `cache_write_5m_per_mtok` | per 1M | `cache_write_5m_tokens` (subset of `cache_write_tokens`): writes the answer reports as 5-minute writes; needs `cache_write_per_mtok` |
| `cache_write_1h_per_mtok` | per 1M | `cache_write_1h_tokens` (subset of `cache_write_tokens`): writes the answer reports as 1-hour writes; needs `cache_write_per_mtok`; with it a `ttl: 1h` cache mark is accepted |
| `output_per_mtok` | per 1M | `output_tokens` |
| `reasoning_per_mtok` | per 1M | `reasoning_tokens` (subset of `output_tokens`) |
| `audio_input_per_mtok` | per 1M | `audio_input_tokens` (disjoint from `input_tokens`) |
| `cached_audio_input_per_mtok` | per 1M | `cached_audio_input_tokens` (disjoint) |
| `audio_output_per_mtok` | per 1M | `audio_output_tokens` (disjoint from `output_tokens`) |
| `audio_input_per_minute` | per audio minute | `audio_seconds` |
| `audio_granularity_seconds` | seconds, default 1 | rounding unit for `audio_seconds`, rounded UP, minimum one unit |
| `per_1k_characters` | per 1,000 characters | `characters` |
| `per_image` | per image | `images` (refused in every mode: see the mode rules) |
| `image_input_per_mtok` | per 1M | `image_input_tokens` (disjoint from `input_tokens`): the reference pictures and mask of an image edit; mode image only |
| `image_output_per_mtok` | per 1M | `image_output_tokens` (disjoint from `output_tokens`): the pictures made; mode image only |

Fallbacks when a meter is absent (never free): cached tokens bill at `input_per_mtok`; cache-write
tokens at `input_per_mtok`, which is below the bill of a provider that charges a premium for writes; on
an `openai` deployment off OpenAI's own hosts (a LiteLLM proxy) such a call costs at least its hold as well,
and `check-config` and `serve` warn about the route (M-50). Price the meter for such a model, an `openai/...` override for a model behind a LiteLLM proxy
included (an `anthropic` entry must; give the 1-hour price, which nothing checks, M-27; writes the answer
does not split by lifetime are booked at it, M-50). The 5-minute and 1-hour writes an answer reports
(Anthropic's `usage.cache_creation`, a LiteLLM proxy's `cache_creation_token_details`) are booked at
`cache_write_5m_per_mtok` and `cache_write_1h_per_mtok` where the entry has them, else at
`cache_write_per_mtok`; an entry that sets either must set `cache_write_per_mtok` at least as high, or it
does not load (M-54, [ADR-0064](adr/0064-cache-write-prices-per-ttl.md)). Reasoning tokens stay inside
`output_tokens` at `output_per_mtok`.
Provider adapters normalise usage into this partition (text counters include their cached subsets;
audio counters are separate), so no token is billed twice. An unknown audio/text split is the adapter's
job to resolve to the dearer meter.

Mode rules (enforced by the schema): chat/responses/messages need `input_per_mtok` and `output_per_mtok`;
embedding needs `input_per_mtok`; transcription needs `audio_input_per_minute` or `audio_input_per_mtok`,
and `limits.max_output_tokens` when it has an output meter (the transcript is billed per token, M-19);
speech needs `per_1k_characters` or `audio_output_per_mtok`, not both, and `limits.max_output_tokens` when
it has an output meter (M-26); image needs `input_per_mtok`, `image_output_per_mtok` and `limits.image_output` (M-55), and `output_per_mtok` when, and only when, `limits.image_output` gives `sizes` (M-56). An `anthropic` entry needs `cache_write_per_mtok` (M-27; presence only, the price is not checked).

**An entry prices only the meters its mode's hold counts** ([ADR-0042](adr/0042-hold-covers-every-meter.md),
M-25); any other meter, even at price `"0"`, is a load error:

| Mode | Meters it may price |
|---|---|
| chat, responses, messages, transcription | input, cached input, cache write, output, reasoning, audio output, audio input, cached audio input (`_per_mtok`), `audio_input_per_minute` |
| embedding | input, cached input, cache write |
| speech per character | `per_1k_characters` |
| speech per token | input, cached input, cache write, output, reasoning, audio output |
| image | input, image input, image output (`_per_mtok`); output (`output_per_mtok`) only with `limits.image_output.sizes` (Gemini) |

`per_image` is in no mode: no adapter reads a billed image count. GPT Image bills pictures by the token, and
the hold counts them with OpenAI's calculator (`limits.image_output`), whose `patches` must list every quality the model offers: a quality left to the model is held at the dearest one listed. Gemini bills a picture by the token too, at a count per size (`limits.image_output.sizes`); a size left to the model is held at the largest one listed. An image in a request is held as input tokens (`limits.max_image_tokens`). A transcription model with both minute
and token meters (gpt-4o-transcribe) uses tokens when the reply reports usage and the minute rate for
the reservation and when usage is missing.

### `long_context`

If the request's `input_tokens` is **strictly greater** than `threshold_input_tokens`, the whole request
is priced at the higher rates: `input_multiplier` multiplies input, cached input, cache-write and audio-input
meters; `output_multiplier` multiplies output, reasoning and audio-output meters. Per-minute and
per-character meters are untouched. The earlier guard's rule (272,000; x2; x1.5) is written on each of its
three models, not in code. The hold takes the higher rates earlier: once the input estimate, which already
carries the 25% safety margin, reaches 80% of the threshold (`input_tokens x 1.25 >= threshold`; for text
alone, a raw count x 1.5625 >= threshold), or once the byte bound does: the UTF-8 bytes of the input text
(tool-call JSON at its widest rendering and opaque inputs such as signatures included), which no byte-level
tokenizer exceeds, plus the request, message, tool and structured-output overheads and the catalog image
ceiling (`limits.max_image_tokens`, else `DEFAULT_IMAGE_TOKENS`) per image. The bytes are a proof; the
overheads and the image ceiling are assumptions about hidden provider prompts and image billing. Settlement uses the reported count and the rule above.

### `service_tiers`

OpenAI and Azure OpenAI run a chat or Responses call at a service tier (Standard, Fast or priority,
Flex, ...) that the request or the account chooses, and the answer names it (`service_tier`). The
meters are the Standard price (`default`); `service_tiers` lists the others:

```yaml
    service_tiers: { fast: "2", priority: "2", flex: "0.5" }
```

- A tier the entry lists costs its multiplier on every meter, after long context and with
  `price_multiplier`. `default` costs the meters.
- A tier the entry does not list, or one named oddly (not a string, or two that disagree in one
  stream), costs the dearest listed tier (never below 1).
- An answer that names no tier costs the dearest listed tier on OpenAI's own hosts
  (`api.openai.com`, `*.api.openai.com`), where the gateway asks for `default` and every answer
  names its tier, and the standard tier on Azure and every other host. If your account runs a
  dearer tier there by default, declare it with an override
  ([catalog how-to](catalog-how-to.md#account-defaults-that-change-the-price)).
- Without `service_tiers` the entry knows no tier: an answer that names none costs the meters; one
  that names anything but `default` costs the larger of its hold and its usage (as M-39).
  `service_tiers: {}` says the model has only the standard tier.
- Answers of other providers and endpoints name no tier and cost the meters.

The hold is the Standard price: a client may not name a tier (protocol sections 2.2 and 2.3), and on OpenAI's own
hosts the gateway asks for `default`. A dearer tier the account chose (an Azure deployment set to
priority processing) is booked above the hold.

### `settlement` (per provider, optional, top-level `providers:`)

Deliberately tiny. `free_statuses`: a subset of `[429, 529]` (throttling only); a reply with one of these statuses
means the provider rejected the call before processing it. Together with "the request was never sent" it defines the
core predicate `not_processed(attempt)` ([ledger-state-machine.md](./ledger-state-machine.md)): such an attempt costs 0 and
the request may fail over to the next deployment; anything else after send is charged per money rule M-13. Default `[429]`
for every provider when omitted (schema default); `anthropic` sets `[429, 529]`.
Any other status is a schema error, and 529 is a load error for any provider but `anthropic`, the only one that
documents it as not charged. A status left out (`[]`) is charged the full hold, never fails over and is not retried; a 529 is free only while every host of the alias is Anthropic's own ([ADR-0044](adr/0044-rejected-calls-cost-what-they-may-be-billed.md)). There is **no** zero-charge option for a reply without usage: such a call
settles as `ok_no_usage` and charges the full reservation. Catalog data cannot fail open; every fail-open
behaviour lives in `spendgate.yaml` under `fail_open:` and is logged at start (ADR-0003). Everything else is core
behaviour, not data.

## 3. Resolution rules

A lookup takes the catalog id and the deployment's Region (its `region`, or its provider's; none if
neither is set).

1. Candidates: entries with the requested `id` and `effective_from <= today` (UTC date of the call).
2. Region tier: if any candidate lists the deployment's Region in `regions`, only those candidates count.
   Otherwise only the candidates without `regions` count. A deployment without a Region matches only
   entries without `regions`; a Region-scoped entry is never used for a Region it does not list. A route
   with a Vertex AI deployment (`google` with `auth: bearer_token`) never takes an entry without `regions`
   ([ADR-0034](adr/0034-vertex-unlisted-region.md)).
3. The **newest** `effective_from` among the counted candidates wins. Older entries stay for history and replay.
4. If the winner has `deprecation_date <= today`, the model is **refused** (no fallback to an older entry).
5. No candidate, or an expired winner: error code **`model_not_priced`**, no upstream call.
6. Two entries with the same `id`, `effective_from` and `regions` in one file are a load error. Entries
   of one `id` and `effective_from` must not list the same Region (in one file or across files), and at most
   one of them may omit `regions`.
7. Override file: same schema; its entries are merged by `(id, effective_from, regions)` (the set of Regions,
   in any order), an override replaces the bundled one. Its `providers` keys replace the bundled block for that
   provider. To retire a bundled model locally, add an entry with a newer `effective_from` and a past
   `deprecation_date`. Rule 3 holds across files: a bundled entry dated after an override entry of the
   same id (in the same Region tier) wins from its date until the next entry of that tier, even when
   only its date changed. `check-config`, `serve` and library mode warn about each such override whose
   window is open on that day or later (T-CAT-06). A Region-scoped bundled entry wins over a region-less
   override in its Regions by rule 2, whatever the dates; the same commands warn about it too, for Regions
   a routed deployment of the id uses, while it applies on that day or later, naming both entries and those
   Regions, except Regions an override file lists and Vertex AI deployments (a region-less `google`
   entry never prices them, ADR-0034).
8. One route, one price: every deployment of a `models:` route must resolve to the same entry, today and on
   every later `effective_from` already in the catalog. `check-config` and `serve` refuse a route whose
   deployments resolve to different entries (a configuration error, exit 3), naming the route and the Regions;
   the request path refuses it too (`model_not_priced`). So the hold and the charge use one entry per request.
9. The loader validates against the schema at startup and refuses to start on any error. It records
   the catalog sha256 (`catalog_sha`) and the chosen entry (`price_id`) on every `calls` row (T-CAT-05):
   `<id>@<effective_from>`, plus `~<region>` (the serving deployment's Region) when a Region-scoped entry
   priced the call, for example `azure_openai/gpt-x@2026-11-01~swedencentral`. Region sets of one id and date
   are disjoint, so the suffix names exactly one entry.

Two entries for one id (illustrative numbers):

```yaml
- {id: openai/example, effective_from: "2026-01-01", meters: {input_per_mtok: "2", output_per_mtok: "8"}, ...}
- {id: openai/example, effective_from: "2026-09-01", meters: {input_per_mtok: "1", output_per_mtok: "4"}, ...}
```

## 4. Mapping: earlier guard constant to catalog field

| Earlier guard (file / constant) | Catalog |
|---|---|
| `pricing.RATES[m].input` (USD per 1M) | `meters.input_per_mtok` x `price_multiplier` |
| `RATES[m].cached` | `meters.cached_input_per_mtok` |
| `RATES[m].output` | `meters.output_per_mtok` |
| Data Zone x 1.20 (comment) | `deployment_type: data_zone`, `price_multiplier: "1.20"`; stored meters are the Global prices |
| `LONG_CONTEXT_THRESHOLD = 272_000` | `long_context.threshold_input_tokens` |
| `_LONG_INPUT_FACTOR = 2` (input and cached) | `long_context.input_multiplier` |
| `_LONG_OUTPUT_FACTOR = 1.5` | `long_context.output_multiplier` |
| `AUDIO_RATES[m].usd_per_minute` | `meters.audio_input_per_minute` |
| `AUDIO_RATES[m].tokens` (audio in, text in, text out) | `audio_input_per_mtok`, `input_per_mtok`, `output_per_mtok` |
| `billed_seconds` (whole seconds, round up, min 1) | `audio_granularity_seconds` (default 1) |
| `RealtimeRates.*` | not in v0.1 (Realtime is on the roadmap); the meters stay in the schema for it |
| `ELEVEN_RATES[m]` (USD per 1,000 chars) | `meters.per_1k_characters` |
| `model-prices.yaml` `input_per_million` etc. | same meters; the `<model>:audio` split rows merge into one entry |
| `model-prices.yaml` `per_minute` | `audio_input_per_minute` |
| `model-prices.yaml` `source`, `checked_at`, `estimated` | `source_url` + `note`, `checked_on`, `verified` |
| `USD` implicit everywhere; `usd_to_eur` argument | `currency` per entry; FX rate from the `spendgate.yaml` `fx` block (`rates`, `as_of`, `source`), stored per call as `fx_rate_nano`; refuse to start when a catalog currency differs from the ledger currency and no rate is configured (library quick start: the ledger currency follows the cap's currency, so a USD cap needs no rate) |
| `RATES[model]` KeyError for unknown models | `model_not_priced` |
| `_to_nano` ROUND_CEILING | unchanged rule, section 5 |

Not prices, so not in the catalog (they belong to estimation): `REALTIME_SESSION_TOKENS` and
`realtime_output_cap` (Realtime), the 1-token-per-2-characters text estimate, `TTS_MAX_INPUT_CHARS`,
`billed_characters` (max of text length and the provider's reported cost).

Every price of the earlier guard is expressible; the one conceptual change is the Azure OpenAI deployment-zone models, which move from
"final rate" to "Global rate x multiplier" (same product, exact in Decimal). Provenance of
[catalog-example.yaml](catalog-example.yaml) only: entries with a URL in the earlier guard's code (ElevenLabs)
are `verified: true`; every other price keeps the earlier guard's number with the provider's official page and
`verified: false`.

## 5. Cost formula and worked examples

```
native   = sum(units_i * rate_i) * (long_context factor per meter) * price_multiplier * service tier
usage_cost_nano = ceil( native * fx_to_ledger * 1_000_000_000 )      # one ceiling, at the end
```

`fx_to_ledger` is 1 when `currency` equals the ledger currency; otherwise the rate from the config `fx` block
(`fx: {rates: {USD: "0.92"}, as_of, source}`), stored on the `calls` row as `fx_rate_nano`. A missing rate is a startup error (T-MON-07). Never round per meter.

**Example 1: `azure_openai/gpt-6-luna`** (USD, Data Zone x 1.20), 10,000 input tokens of which 4,000 cached,
2,000 output, FX 0.9137 EUR per USD. Effective rates per 1M: input 0.10 x 1.20 = 0.12, cached 0.012,
output 0.60. Input 10,000 is below 272,000, so no long-context factor.

- uncached 6,000 x 0.12 = 720; cached 4,000 x 0.012 = 48; output 2,000 x 0.60 = 1,200; sum 1,968 (USD x 1e-6)
- native = 0.001968 USD
- EUR = 0.001968 x 0.9137 = 0.0017981616; nano = 1,798,161.6
- **ceiling -> 1,798,162 nano-EUR**

**Example 2: `azure_openai/whisper`** (USD, `audio_input_per_minute` 0.00792), a 95.3 s clip, same FX.
Granularity 1 s: 95.3 s rounds up to 96 s = 1.6 min.

- native = 1.6 x 0.00792 = 0.012672 USD
- EUR = 0.012672 x 0.9137 = 0.01157840640; nano = 11,578,406.4
- **ceiling -> 11,578,407 nano-EUR**

Long-context check (same entry, 300,000 input, none cached, 1,000 output): input rate 0.12 x 2 = 0.24,
output rate 0.60 x 1.5 = 0.90; native = (300,000 x 0.24 + 1,000 x 0.90) / 1e6 = 72,900 / 1e6 = 0.0729 USD.

Worst case (`worst_case`) uses the same formula with every estimated input token uncached at
the dearest applicable input meter, the output ceiling at the dearest output meter (output, reasoning or
audio output), long-context applied once the margined input estimate reaches 80% of the threshold
(`input_tokens x 1.25 >= threshold`, `LONG_CONTEXT_MARGIN_PERCENT`) or the estimate's byte bound
(`input_tokens_bound`: one token per UTF-8 byte of the text, plus the assumed overheads and image ceiling)
reaches it (the estimate is counted without the provider's tokenizer, so the real count may be above it; the
bytes of the text cannot be: M-14), and the dearer of minute vs
token meters for audio, with that tier applied. A clip's tokens are also priced at the dearest text input
meter, because an answer may report them unsplit, all as input tokens, and count towards the tier whether or
not they are billed (M-25). Neither adds audio to the TPM count at admission. An entry's output
limit (transcription, speech) counts towards TPM at admission.

## 6. Open points

- `deprecation_date` doubles as the refusal date; providers announce deprecation before shutdown, so the
  catalog should hold the shutdown date. A separate `warn_from` is not proposed for v0.1.
- `cached_audio_input_per_mtok` is kept for Realtime and Gemini audio; `audio_granularity_seconds`
  extends the meter list for the earlier guard's whole-second rounding.
- Batch/flex/priority prices: one entry per variant, each with its own `id`; how an adapter selects a
  variant (an id suffix is the likely answer) is left to the implementation.
