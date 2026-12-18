# ADR-0065: Pictures made by GPT Image are held by OpenAI's own token rule

**Status:** Proposed
**Date:** 2026-12-18

## Context

Issue #202 asks for image generation: OpenAI's Images API and Gemini's image models. Neither was
served. The proxy refused `/v1/images/*` as an unknown endpoint, and the bundled catalog listed no
image model ("not served").

The current GPT Image models (`gpt-image-2.6-sunburst`, `gpt-image-2.6-flare`,
`gpt-image-2.5-sunburst`, `gpt-image-2.5-flare`, their dated snapshots, and `gpt-image-2`, which
shuts down on 2027-02-10) bill by the token. Their prices on OpenAI's pricing page and model pages,
read 2026-12-18, are the same on every model: text input 5, image input 8 and image output 30 USD
per million tokens. There is no text output, and the Images API applies no cached input.
LiteLLM's price map (1.114.1) has the same numbers.

What a spend guard needs, and the pricing page does not give, is a bound on the output: how many
tokens one picture can cost before it is made. OpenAI publishes per-image prices only for
`gpt-image-2`. For the newer models, the image generation guide
(developers.openai.com/api/docs/guides/image-generation, "Calculating costs", read 2026-12-18)
gives a calculator. Its script (`GptImageTokenCalculator`) holds the rule:

- Patches by quality: `gpt-image-2.6` and `gpt-image-2.5` (both labelled "Sunburst and Flare") take
  `{low: 16, medium: 24, high: 48, xhigh: 64, max: 96}`. `gpt-image-2` takes
  `{low: 16, medium: 48, high: 96}`.
- For width `w` and height `h`, with `L = max(w, h)`, `S = min(w, h)` and `o` patches: the count is
  `ceil(o * round(o * S / L) * (2,000,000 + w * h) / 4,000,000)`. The `round` is JavaScript's
  `Math.round` on a value that is never exactly half in the allowed sizes; spendgate rounds half
  to even on exact fractions.
- GPT Image 2.6 multiplies the count by 4.2 at low quality and 3.3 at medium, rounding up.
- Allowed sizes: each edge a multiple of 16 and at most 3840 pixels, 655,360 to 8,294,400 pixels
  in all, an aspect ratio of at most 3:1.

Checks made for this record:

- The rule gives `gpt-image-2`'s nine published per-image prices (three sizes by three qualities)
  to the cent at 30 USD per million output tokens. For example, high quality at 1024x1024 comes to
  7,024 tokens, which is 0.21072 USD against a published 0.211.
- One real call to `gpt-image-2.6-flare` (low quality, 1024x1024, one picture, 2026-12-18) reported
  `output_tokens: 824`. The rule gives exactly 824.

The guide also calls the count an estimate ("The models can use different token counts for the
same quality setting"). No public number bounds the input tokens of a reference picture in an edit.

## Decision

1. **A new catalog mode, `image`,** with two new meters: `image_input_per_mtok` for the tokens of
   reference pictures and masks, and `image_output_per_mtok` for the pictures made. An `image`
   entry needs `input_per_mtok` (the prompt), `image_output_per_mtok` and `limits.image_output`.
   It may price nothing else. No other mode may price the two new meters or set
   `limits.image_output`.

2. **`limits.image_output` holds the calculator's parameters,** not a table of sizes:
   `patches` by quality (at least one), and optional `multipliers` by quality (absent means 1;
   only qualities that have patches). The rule and the accepted sizes are code
   (`core/image_output.py`); a model's numbers are data. A quality the entry does not list is
   refused as `model_not_priced`. A size outside the accepted ones is refused as
   `invalid_request` before any provider contact.

3. **The hold (M-55):**
   - **Output:** `n` pictures (1 to 10, default 1), each at the calculator's count plus the
     default safety margin (25 percent), rounded up. The count is taken at the dearest size and
     quality the request allows. A size left to the model (`auto` or unset) is held at 2880x2880:
     the most pixels the API takes, which a test checks gives the most tokens of every allowed
     size at every quality. A quality left to the model is held at the dearest one the entry
     lists. These tokens are priced at the dearer of the output meters.
   - **Input:** the prompt is held like any text, and each reference picture and mask at
     `limits.max_image_tokens`, or the estimator's default of 61,000 tokens when that is unset.
     That default is the largest documented per-image vision cost plus 25 percent; it is an
     assumption for GPT Image, which documents none. The input is priced at the dearer of the
     input meters.

4. **Booking:** the response's `usage` gives `input_tokens_details.text_tokens` and `image_tokens`
   and `output_tokens`. Input that is not called text is booked as image input (the dearer
   meter), and every output token as image output. A response without readable usage is booked
   at its full hold (as every endpoint does). The ledger keeps one input and one output count per
   call: image tokens are added to `tokens_in` and `tokens_out`, so no migration is needed. The
   `call` log line and `spendgate_tokens_total` count them the same way.

5. **Endpoints:** `/v1/images/generations` (JSON) and `/v1/images/edits` (multipart: `image`,
   repeated `image[]` up to 16, and an optional PNG `mask`). Only OpenAI serves them. Requests are
   checked against an allowlist of fields. `stream` and `partial_images` are refused: partial
   pictures bill 100 extra output tokens each, and a stream's usage arrives last. `input_fidelity`
   is refused because it changes the price. `markup` and `response_format` (DALL-E only) are
   refused too, and so is an output format other than PNG, JPEG or WebP.

6. **Gemini image models come later,** in a separate change on the same mode. Clients will call
   `/v1/images/generations` with a `google/...` model, and the Google adapter will translate the
   call to `generateContent` with image output. That change needs its own calculator data or
   per-image bound, and this record will be amended for it.

## Consequences

- A caller can make and edit pictures through the proxy, and a call that could exceed a budget is
  refused before it reaches OpenAI.
- Holds are high for requests that leave size and quality to the model. An `auto` request on GPT
  Image 2.6 is held at max quality and 2880x2880: 23,719 tokens, 29,649 with the margin, about
  0.89 USD per picture. A caller who names size and quality gets a hold close to the bill.
- An edit with many reference pictures is held at 61,000 tokens per picture (about 0.49 USD each)
  until a cited or measured bound lowers it.
- The bundled entries depend on a calculator script, not a price table. If OpenAI changes the
  script, the entries' parameters must be read again. The LiteLLM cross-check lists them as having
  no LiteLLM entry (it does not map LiteLLM's `image_generation` mode), so only reading OpenAI's
  pages again catches a price change.
- On OpenAI's data residency and FedRAMP hosts the image entries carry the 10 percent uplift, as
  every OpenAI model released after 2026-03-05 does (ADR-0051). Whether those hosts serve the
  Images API was not checked; a rejection there is charged as M-28 charges any rejection.

## Rejected

- **A table of tokens per size and quality in the catalog.** The Images API takes any size within
  its rules, so the table would refuse valid sizes or need thousands of rows.
- **Holding by per-image price.** OpenAI publishes per-image prices only for `gpt-image-2`, and
  the bill is per token.
- **A ledger column for image tokens.** The cost is exact without it. Reporting by modality can
  come later as its own change.
