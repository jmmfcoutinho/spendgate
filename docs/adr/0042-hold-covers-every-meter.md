# ADR-0042: An entry prices only the meters its hold counts

**Status:** Accepted
**Date:** 2026-11-30

## Context

A call may start only if its worst case fits every budget, so the hold must be at least what the
provider can bill for the request it was sent. ADR-0031 fixed one case where it was not: a
token-billed transcription held no output. The rest of the catalog schema was then compared with
the estimator, mode by mode and meter by meter, for every adapter and every place an output ceiling
can come from. No bundled entry prices a meter its mode does not hold. A custom catalog
(`catalog.paths`) could:

- **Token-billed speech.** No speech field bounds the audio, but a key's `max_output_tokens` (or
  `defaults.max_output_tokens`) lowered the hold, and stood in for a missing catalog limit. A speech
  answer carries no usage, so the lowered hold was also what was booked.
- **Meters a mode never counts.** An entry could price output tokens on an embedding or on
  character-billed speech, characters outside speech, minutes on speech, or images. The hold left
  them out, and for most of them no adapter reads the billed amount back either.
- **Speech priced both per character and per token** was held for both and booked by its characters
  alone.
- **Anthropic entries without `cache_write_per_mtok`.** A caller's `cache_control` makes Anthropic
  bill the write at 1.25 times (5 minutes) or twice (1 hour) the input price; the fallback price is
  the plain input price.
- **Transcription corners:** a prompt priced only by a cache meter was not held; the dearer of the
  minute and token prices was chosen before the long-context multiplier; and an answer that does not
  split audio from text tokens could take the long-context tier, or a dearer text price, that the
  hold had not. Text, or a clip, that is not billed per token did not count towards the tier of the
  output.

Who controls what: the operator writes the catalog. The key's ceiling is set by the operator (bootstrap)
or by an admin key with `keys:write`. No caller can create any of these entries or ceilings, but a
caller with a key for such a model could spend past its budget with ordinary requests.

## Decision

- **An entry may price only the meters its mode's hold counts** (M-25); any other is a load error
  that names the meter. `core/held_meters.py` has the list, and `schema.json` says the same:
  - chat, responses, messages and transcription: input, cached input, cache write, output,
    reasoning, audio output and the audio input meters;
  - embedding: input, cached input and cache write;
  - speech: `per_1k_characters` alone, or the input and output token meters;
  - `per_image` in no mode: the hold counts the images a request carries, never the ones a model
    generates, and no adapter reads a billed image count.
- **A token-billed speech entry must set `limits.max_output_tokens`, and the hold takes it in full**
  whatever the key, the defaults or the request say (M-26), exactly as ADR-0031 decided for
  transcription. The rule is now one: a kind whose forwarded request has no output-ceiling field is
  held at the entry's own limit. Only chat, responses and messages, where the ceiling is forwarded
  (M-15), may be lowered by a key.
- **An Anthropic entry must price `cache_write_per_mtok`** (M-27). Presence only: the price is not
  checked, so `"0"` or the 5-minute price loads. A contract may price writes otherwise, so the loader
  does not judge; the importer, whose prices come from a third party, does: `spendgate catalog import`
  skips an Anthropic model whose drafted write price is below twice its input price, because LiteLLM
  lists only the 5-minute price for some. A model without one of the two prices is skipped by the
  entry rules. The comparison is exact, between the prices as drafted.
- **The hold of a transcription** counts its prompt under any input meter, its audio tokens at the
  dearest of the audio and text prices and towards the long-context tier, and compares the minute
  and token prices with that tier applied. Text and audio that are not billed per token still count
  towards the tier. All of these only raise a hold. The TPM count at admission gains
  only the prompt of an entry that prices text by a cache meter alone; audio counts there only when the entry
  prices audio tokens, as before.
- **A table stays in the test suite.** `tests/unit/test_hold_table.py` generates it from the schema
  and `tests/integration/test_hold_table.py` sends each adapter what the gateway forwards. A new
  mode, meter, usage counter, adapter or endpoint fails them until its hold is decided. They compare
  the hold with a yardstick (`tests/unit/hold_bill.py`) for generated requests of common words or dense
  text and silent clips: they show which meters, tiers and ceilings a hold counts. How many units it counts
  rests on the input estimate (M-14: chosen text can reach about 1.6 times it), the audio rate and
  each provider counting as the yardstick does.

Bills are never clamped, and no bundled hold or booking changes.

## Consequences

- **A custom catalog that loads today may not.** `check-config` and `serve` refuse it (exit 3) and
  name the entry's problem; the CHANGELOG lists the cases and what to do. A
  `spendgate catalog import` from LiteLLM skips such a model and says why.
- A token-billed speech call costs its full output ceiling, because the answer reports no usage. Set
  `limits.max_output_tokens` to the model's documented limit, not below it. At admission the limit
  counts towards the key's `tpm`, and its price towards the key's per-call ceiling, whatever the
  key's `max_output_tokens`: a key whose `tpm` is below the limit plus the estimated input, or whose
  ceiling is below the hold, is refused every call (413 `request_too_large`). Where the key or the
  defaults set a lower `max_output_tokens`, 0.6.1 could answer 200.
- A custom transcription whose hold rises can pass a key's per-call ceiling and be refused the same
  way (413; 0.6.1 could answer 200).
- The TPM counts above are admission counts; how they are corrected at settle is unchanged.
- A zero price counts as a price: an embedding entry that lists `output_per_mtok: "0"` must drop it.
- How a transcription answer's cached tokens divide between audio and text is not modelled, as before.
  No bundled transcription entry has a cached meter.
- Not guaranteed: that prices are right. An entry that gives the 5-minute cache-write price, or that
  leaves `cache_write_per_mtok` out for an OpenAI or Azure OpenAI model that bills writes, is still
  held and booked below the bill. So is a model whose documented output limit is understated, or an
  OpenAI-compatible server that ignores `max_completion_tokens` (protocol.md section 2.1).
