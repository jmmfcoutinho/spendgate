# How to add a provider adapter

An adapter teaches spendgate one provider's wire format. It does not touch money: the pipeline
holds, sends, settles and refunds; the adapter only validates, translates, reads usage and maps
errors. That keeps an adapter small, and a new one cannot weaken a money rule unless it reports
usage wrongly or forwards an output ceiling other than the held one. Read [architecture](architecture.md) and the [wire protocol](protocol.md) first.

## The port

An adapter implements `Provider` in
[`src/spendgate/providers/port.py`](../src/spendgate/providers/port.py): plain data in, plain data
out, no HTTP client.

| Member | Job |
|---|---|
| `name` | The provider slug; equal to the module name |
| `validate(req)` | Pure checks of endpoint, body, headers and files against an allowlist, once, before routing. Returns a refusal or `None` |
| `prepare(deployment)` | Async, awaited just before each `translate`. Ready the credential without blocking the event loop: a token refresh (a blocking network call) runs in a worker thread, one at a time per credential (`providers.refresh.Refreshes`). A static-key adapter does nothing. Raises on a credential fault, like `translate` |
| `render(req)` | The upstream body in full but for the model name, as `core.sent.Sent` (the body to count and how to encode it, `partial(wire_json, body)`): pure, after `validate` and before limits and hold. The hold is sized on it. A converting adapter names its free-form JSON keys (`json_fields`) and marks image payloads with `ImageData`; bound any field you copy. Raises `Untranslatable` for a request this provider cannot carry |
| `translate(req, deployment)` | Send `req.wire` (render first when it is empty), adding only the model name (`with_field`) and fields fixed by the deployment, such as `service_tier` on OpenAI's own hosts (ADR-0053): the pipeline refuses a body larger than `max_sent_bytes`. URL is the configured base plus a fixed path, never anything from the client; adds the credential. Raises `Untranslatable` for a request this provider cannot carry |
| `response(req, resp)` | A non-streamed answer in the client's shape (identity unless you convert) |
| `relay(req, limits)` | A per-request `StreamRelay` that turns upstream bytes into client bytes and remembers usage, enforcing `SseLimits` |
| `usage(req, resp)` | Normalised `Usage` of a non-streamed answer, or `None` if absent or unreadable |
| `error(resp)` | Map an error answer to an `UpstreamError` (`sent`, `status`, `retry_after_seconds`); set `deployment_fault` only for a provider code that says our key, account or configured model is wrong, never for an answer to one caller's request, and only for a code a provider page, SDK or live answer shows (ADR-0033 keeps each code's source); set `by_code_only` when the provider also answers 401 for what a caller sent, so that its 401 counts by that code alone (ADR-0048) |

Rules the pipeline relies on:

- **Usage is normalised into core `Usage`:** cached and cache-write tokens are subsets of
  `input_tokens`, reasoning tokens a subset of `output_tokens`, audio counters separate. If you
  cannot tell, resolve to the dearer meter. Return `None` when usage is missing: the pipeline then
  charges the full hold. Never invent a number: a required counter (input and output tokens, or
  whatever the meter bills) that is absent makes the usage `None`, not 0. Optional counters
  (cached, reasoning, audio) may be absent, but a present one must be a non-negative int. A
  `null` optional counter is unreadable too, unless it can only lower the cost (cache reads):
  reading that one as 0 over-charges, which is safe. A null counter that can raise the cost
  (audio, cache writes, reasoning) or a null required counter makes the usage `None`. Where an
  answer can count one thing in several fields (OpenAI-shaped cache writes, M-50), take the largest;
  behind an OpenAI-compatible server, parts counted inside a total that add up to more than the
  total make the call cost at least the hold (`core.cost.parts_above_input`, M-50).
- **A relay's `usage()` returns final usage only.** That is the end-of-stream usage (a usage-only
  chunk, a terminal event, the totals sent with the finish reason), never a running total from
  mid-stream: a stream cut, cancelled or stopped before the final usage arrived must return
  `None`, so it is charged the full hold (M-13). Usage followed by more answer (odd order) is
  not final either, nor is one that a later final usage lowers or that something unreadable follows:
  such a usage is still returned, at the most each part was, and `least()` is the hold
  (`providers.final_usage`, M-39), so the larger of the two is charged. For OpenAI and Azure OpenAI this means an OpenAI-compatible upstream must
  send the usage-only chunk (`stream_options.include_usage`, which the gateway forces upstream)
  or a terminal Responses event with usage; one that does not is charged the full hold on every
  streamed call.
- **A price tier the answer names goes in `Usage.service_tier`** (M-46,
  [ADR-0053](adr/0053-a-call-is-booked-at-the-tier-it-ran-at.md)): the string the answer gives
  where the provider bills tiers apart, `UNNAMED` (`""`) where the answer names none, `UNKNOWN`
  where what it names cannot be read (or two parts of a stream disagree), and `None` only where the
  provider's answers never name one (`core/service_tiers.py`). Read it from where the provider says
  what served the call, not from an echo of the request. The catalog's `service_tiers` prices it;
  an unknown tier costs the dearest one, and what `UNNAMED` costs is decided by
  `core.cost.unnamed_tier` alone. A stream relay's `tier()` says what a stream named before it
  ended without usage. If your provider bills a tier the account can choose, the adapter must
  either ask for the standard one or report it.
- **Forward the held output ceiling, alone.** On chat, Responses and Messages the pipeline sets
  `req.output_ceiling` to the ceiling the hold was sized with. Send exactly that value in the
  provider's one ceiling field and drop every client ceiling field (`max_tokens`,
  `max_completion_tokens`, `max_output_tokens`); read it with `held_ceiling(req, param)`, which
  refuses a request without one (M-15).
- **`UpstreamError.sent` is `False` only for failures before the request left** (DNS, connect,
  TLS). Those are free and fail over. Anything else is charged by the settlement rules
  ([how money is protected](how-money-is-protected.md), M-13).
- **Throttling statuses** that mean "rejected before processing" are not decided here: they come
  from `providers.<slug>.free_statuses` in the catalog, and may only be 429 (or 529, Anthropic).
- **What an error costs** is decided by `least`, through `billing.rejected`: the input part of
  the hold; the full hold where the adapter cannot show that no output was made (`output`) or the
  answer is not from the provider's own host (`own`); nothing where the provider's own page says so
  (`free`). Quote the page, its URL and date beside
  the rule and in ADR-0044's table, and add the case to `tests/contract/providers/test_least.py`.
  Memory, a forum post or a status code is not a source (M-28).
- **Errors never echo user content or secrets.** Messages name the field, not the value. Reprs of
  deployments and requests must not show credentials.
- **Hostile responses are expected.** A stream that is malformed or too large raises
  `StreamBroken` or `StreamLimitExceeded`; it is settled at the final usage seen or the full hold.
- **Never block the event loop.** `translate` is synchronous: it signs with what `prepare`
  readied, and any refresh happens in `prepare`, single-flight per credential (a cancelled
  caller leaves the refresh running for the next one). Never hold a lock that `translate` could
  wait on across a fetch. A credential fault raises; the pipeline answers `internal_error` and
  sends nothing (fail closed).
- **Refuse, never drop.** A request field you cannot translate is `invalid_request` with `param`,
  not silently ignored.
- **Inline media is an image or nothing.** Accept inline images only through
  `core.media.inline_image` (pass the subset your provider documents) and refuse every other type:
  the estimate prices images only, at the entry's `limits.max_image_tokens` (M-14).

- **Images are an endpoint of their own** (`/v1/images/generations`, `/v1/images/edits`, M-55,
  [ADR-0065](adr/0065-image-generation.md)). An adapter that serves them reports reference images
  and generated images in `Usage.image_input_tokens` and `Usage.image_output_tokens`, apart from the
  text counters; where the answer does not split a total, the whole of it goes to the image counter
  (the dearer meter). Refuse every request field that can bill beyond the images the hold counts
  (partial images, animated or vector output). Edit files are checked with
  `core.media.image_file_type`, and the name and type sent upstream come from their bytes.

## Steps

1. **Slug and module.** Pick a lowercase slug (`my_provider`) and create
   `src/spendgate/providers/my_provider.py`. Helper modules must be prefixed with the slug
   (`my_provider_stream.py`). `providers` may import only `core`, and adapters never import each
   other (`uv run lint-imports` enforces it). The shared SSE codec is `providers/sse.py`; the
   shared off-loop credential refresh is `providers/refresh.py`.
2. **Register it.** Add the slug to the `PROVIDERS` tuple in
   `src/spendgate/core/catalog.py`, `ProviderSlug` in `src/spendgate/config/schema.py`,
   `build_providers` in `src/spendgate/pipeline/adapters.py`, the import-linter contract "provider
   adapters are independent" in `pyproject.toml`, and the expected sets in
   `tests/unit/test_layout.py` and `tests/unit/test_catalog.py`. If it needs a new `auth` mode,
   extend `AuthMode` in the port and `AuthName` in the schema.
3. **Price it.** Add catalog entries for its models and a `providers.<slug>.free_statuses` block
   ([catalog how-to](catalog-how-to.md)). Without a price the model is refused. For a model that
   takes images, set `limits.max_image_tokens` from the provider's vision docs, or leave it unset
   for the conservative default.
4. **Record real answers.** Save sanitised request and response samples, with the date, under
   `tests/contract/providers/<slug>/fixtures/` (for example `message_response_20261117.json`) and
   write contract tests beside them: allowlist accepted and refused, headers, usage for plain and
   cached cases, streaming (including a cut stream and a hostile one), error mapping, and a test
   that no secret appears in a repr or error. Existing adapters under
   `tests/contract/providers/` are the template.
5. **Teach the fake.** `tests/fakes/` speaks each provider's wire format so the whole stack runs
   without a network. Add a shape for yours in `tests/fakes/shapes_*.py` and register it in
   `tests/fakes/shapes.py`, then add a gateway test that sends a call through it.
6. **Document it.** Add the endpoint to the table in [protocol.md](protocol.md) and the matrix in
   the [README](../README.md). A new slug or a new config value is public behaviour: write an ADR
   in [`docs/adr/`](adr/).

## Size limits

Each adapter file is at most 400 non-blank lines and each function at most 50, both hard checks on
the ruff-formatted text (CONTRIBUTING). Split a big adapter into `<slug>_shapes.py` and
`<slug>_stream.py` rather than growing one file, as the OpenAI and Bedrock adapters do. Check:

```bash
uv run python scripts/lightweight_report.py
```

Then run the gates: `make check`. The layout test (`tests/unit/test_layout.py`) fails if a
provider module lacks its port or a helper does not name its adapter.
