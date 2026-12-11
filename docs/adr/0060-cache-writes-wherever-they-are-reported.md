# ADR-0060: Cache writes are read wherever an answer reports them

**Status:** Proposed (extends [ADR-0042](0042-hold-covers-every-meter.md) and
[ADR-0048](0048-provider-answers-read-on-the-safe-side.md)); decision 3 amended by
[ADR-0064](0064-cache-write-prices-per-ttl.md): the split by lifetime is priced where the entry has
a price for each
**Date:** 2026-12-09

## Context

An `openai` deployment can point at a LiteLLM proxy, which answers in the OpenAI chat shape for any
model it serves ([litellm-comparison.md](../litellm-comparison.md)). For an Anthropic model it may
cache the prompt by itself, through its own config or automatic caching, even though spendgate's
chat allowlist refuses a caller's `cache_control`. Anthropic bills a cache write at 1.25 times the
input price for 5 minutes and twice for 1 hour.

The OpenAI usage reader took writes only from `prompt_tokens_details.cache_write_tokens`. LiteLLM
puts them elsewhere, depending on its version. Read in its source (`AnthropicConfig.calculate_usage`
and `types/utils.py` of the published wheels), not tested against a running proxy:

- 1.95.0 and 1.113.0: `prompt_tokens_details.cache_write_tokens` and `cache_creation_tokens` (kept
  equal), the split by lifetime in `cache_creation_token_details` (`ephemeral_5m_input_tokens`,
  `ephemeral_1h_input_tokens` and others), and `cache_creation_input_tokens` at the top level;
  `prompt_tokens` counts the writes and the reads.
- 1.80.0 to 1.94.0 (1.80, 1.85, 1.90 to 1.94 read): the same without `cache_write_tokens`.
- 1.72.0 and 1.76.0: only the top-level `cache_creation_input_tokens`, and `prompt_tokens` leaves the
  writes out. 1.60.0: only the top-level field, and `prompt_tokens` counts them in.

Reads are in `cached_tokens` in every one. So behind LiteLLM before 1.95.0, writes were booked at the
plain input price (1.80.0 to 1.94.0, and 1.60.0) or not at all (1.72.0, 1.76.0).

A second gap is in the catalog. The operator prices a model behind the proxy with an `openai/...`
override (ADR-0057), and an `openai` entry need not price `cache_write_per_mtok` (M-27 asks it of
`anthropic` entries only). Reported writes on such an entry fell back to the input price, below the
bill even once read. ADR-0042 listed this as not guaranteed.

## Decision

1. **The reader takes the largest count of writes** that the answer gives: `cache_write_tokens`,
   `cache_creation_tokens`, the top-level `cache_creation_input_tokens`, and the sum of the
   `*_tokens` counts in `cache_write_tokens_details` or `cache_creation_token_details`. Each is a
   counter that raises the cost: present, it must be a count (a null or anything else makes the
   usage unreadable, so the hold is charged), as ADR-0048 decided for the other such counters.
2. **Writes named only at the top level are added to the input total.** Whether `prompt_tokens`
   counts them differs between versions; taking them as outside books 1.60.0's too high by their
   input price and never books 1.72.0's or 1.76.0's too low.
3. **Writes are priced at `cache_write_per_mtok`.** The catalog keeps one write price; for a
   provider that bills writes by lifetime it is the dearest one (Anthropic: the 1-hour price, M-27),
   so the split is read only as a count, and all writes are booked at that price.
4. **Behind an OpenAI-compatible server, reported writes on an entry without
   `cache_write_per_mtok` cost at least the hold** (M-50): the larger of the hold and the usage with
   the writes at the input price, as a service tier that the entry cannot price does (M-46). This
   applies to an `openai` deployment on a host other than OpenAI's own (`billing.openai_host`): a
   LiteLLM proxy or another compatible server, which may serve a model that bills writes above the
   input price. OpenAI's own hosts, Azure OpenAI, Bedrock and the other adapters keep the input
   price as the fallback (ADR-0042). `core.cost.unpriced_writes` is the rule and
   `core.cost.compatible_server` the one condition that scopes it and point 6;
   `pipeline.settle.read_usage` applies both.
5. **The hold is unchanged.** It prices the input estimate at the dearest input meter, the write
   price included, so a prompt written to the cache in full stays within it (ADR-0042, M-25).
6. **Behind an OpenAI-compatible server, usage with less input than its parts costs at least the
   hold** (M-50). Reads and writes are taken as inside the input total, so a total below them would
   leave the plain input booked as nothing. With the scope of point 4, such usage is still booked,
   and the call costs the larger of it and the hold (`core.cost.parts_above_input`). On OpenAI's own
   hosts and Azure OpenAI it is booked as it is: whether OpenAI's counters can overlap so was not
   checked, and the rule would rest on that assumption there.
   Where a LiteLLM answer names writes at the top (`cache_creation_input_tokens`) and has
   `text_tokens`, that is the plain input (read in its source), and the input total is never taken
   below plain, reads and writes together. Without the top-level field it is not read so: OpenAI's
   own `text_tokens`, which LiteLLM 1.95 relays beside a mirrored `cache_creation_tokens`, overlaps
   its cached tokens.
7. **A route that point 4 covers and whose entry has no write price is warned about** at start, in
   `check-config` and in library mode: a chat or Responses `openai` route to a server other than
   OpenAI's own whose entry lacks `cache_write_per_mtok` (`config.settings.unpriced_write_routes`).
   Without a clock, only when no entry of the id has a write price. It is not refused.

The scope of point 4 is the maintainer's decision of 2026-12-09, not a fact about the providers. It
covers the case that was found (a LiteLLM proxy), where the upstream model's write price is above
its input price. Widening it to every adapter is one line (`compatible_server` returns True); see
Rejected.

## Consequences

- Behind a LiteLLM proxy, a call whose prompt was written to the cache is booked at the write price
  of its entry: up to twice the input price more than before for those tokens.
- An `openai/...` override for an Anthropic model should carry `cache_write_per_mtok` at the 1-hour
  price, as the bundled Anthropic entry does. Without it, a call that reports writes costs at least
  its hold: never below what was booked before, and above it when the usage was small.
- On OpenAI's own hosts, Azure OpenAI and Bedrock, an entry without a write price books reported
  writes at its input price, as before. The answers recorded in the test fixtures for those
  providers report no writes. If one of them reports writes and bills them above the input price,
  those calls are booked low by the difference until the entry carries `cache_write_per_mtok`, or
  the rule is widened.
- A 1.60.0-era proxy is booked high by the input price of its writes.
- A LiteLLM 1.113 answer for Gemini also names writes at the top when it creates a cache (1.95
  names none there); where its
  `text_tokens` then overlaps cached tokens (LiteLLM's `cacheTokensDetails` case, read in its
  source), point 6 books it high, never low.
- Not guaranteed: that the hold of an entry without a write price covers the bill. Its hold prices
  the prompt at the input price, so a call that writes most of a long prompt for 1 hour and produces
  little output can cost about twice its hold (a Sonnet override without a write price, 100,000
  prompt tokens written for 1 hour, `max_tokens` 16: about 0.20 USD held and booked, 0.40 USD
  billed). Point 7's warning is what stands against it. Writes of a lifetime the entry's one price
  does not tell apart (OpenAI's `cache_write_tokens_details` names 30 minutes and 12 hours) are
  booked at that price.
- Not guaranteed: that every short count is seen. A usage object built as a LiteLLM 1.60.0 stream
  builds it counts only the plain input in `prompt_tokens`; while that is at least its reads, the
  total looks whole, and the reads would be booked out of the plain input, low by the reads at the
  input price. The case is probably unreachable: 1.60.0's final usage chunk is made without
  `choices` (`litellm_core_utils/streaming_handler.py`), so it gets the default
  `[StreamingChoices()]` (`types/utils.py`, `ModelResponseStream`), never `choices: []`, and
  spendgate charges such a stream its full hold (M-13); read in the 1.60.0 source, not run.
  Closing it in code would book every pre-1.80 buffered answer that has reads high.

## Rejected

- **The hold rule of point 4 for every adapter.** An answer that reports writes on an entry without
  a write price would cost at least its hold wherever it comes from: the stricter fail-closed
  reading. Not taken because it would charge the hold to calls on OpenAI's own hosts, Azure OpenAI
  and Amazon Nova whose bundled entries price no writes, if their answers report writes; whether
  they do, and at what price those writes are billed, was not checked against the providers.
- **Pricing unpriced writes at twice the input price.** A multiplier from memory of one provider's
  page, applied to every provider: fail closed on what the entry does not say, rather than guess it.
- **Refusing to start with a route that point 7 warns about.** It would close the gap the hold
  leaves, but it could stop working LiteLLM routes for models that never write a cache. For 0.9.1
  the maintainer chose the warning; refusing is left to a later decision of theirs.
- **Refusing to load any `openai` entry without a write price.** Most bundled OpenAI entries price no
  writes, and the loader cannot tell which upstream an entry is for.
- **Pricing each lifetime from the split.** The catalog has one write meter; a second needs a schema
  change, which a security release should not carry.
