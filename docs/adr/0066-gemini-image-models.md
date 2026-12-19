# ADR-0066: Gemini image models are held at the output cap the gateway sends

**Status:** Proposed (extends [ADR-0065](0065-image-generation-mode.md), whose point 7 it fulfils)
**Date:** 2026-12-19

## Context

ADR-0065 added the catalog mode `image` and served GPT Image through `/v1/images/generations` and
`/v1/images/edits`. Its point 7 left Gemini's image models for a later change, on the same mode,
through the same OpenAI request shape, translated by the Google adapter to `generateContent` with
picture output.

What Google publishes (aistudio.google.com/docs/pricing, Standard, Paid tier, read 2026-12-19; the
`ai.google.dev/gemini-api/docs/pricing` address redirects there):

| Model | Input | Text and thinking out | Picture out | Tokens of one picture |
|---|---|---|---|---|
| `gemini-3.1-flash-lite-image` | 0.25 | 1.50 | 30 | 1K: 1,120 |
| `gemini-3.1-flash-image` | 0.50 | 3 | 60 | 512: 747, 1K: 1,120, 2K: 1,680, 4K: 2,520 |
| `gemini-nano-banana-2.1` | 1.50 | 7.50 | 30 | 1K: 1,120, 2K: 1,680, 4K: 3,780 |
| `gemini-nano-banana-3` | 1.50 | 7.50 | 30 | as 2.1, and 8K: 11,340 |

Prices are USD per 1M tokens. The page also lists `gemini-3-pro-image` and
`gemini-2.5-flash-image`; those two rows were read only in summary, not word for word.

A picture's tokens are not the whole bill. The models think by default ("This feature is enabled
by default and cannot be disabled in the API", image generation page, read 2026-12-19), and
thinking is billed at the text output price. The same page says the image models take no
`max_output_tokens` on the Interactions API, and documents no bound on thinking.

So it was measured on `generateContent`, the API the Google adapter already uses
(`docs/reviews/live-gemini-images-2026-12-19.md`, 33 calls, 0.169 USD):

- `maxOutputTokens` bounds the whole output, thoughts included: a cap of 100 billed exactly 100
  candidate tokens on 3.1 Flash Lite Image, and a cap of 600 billed 112 candidate and 398 thought
  tokens on Nano Banana 2.1; both stopped with no picture. With a cap of 1, 3.1 Flash Image,
  3.1 Flash Lite Image, Nano Banana 2.1, 3 Pro Image and 2.5 Flash Image billed at most one output
  token.
- Nano Banana 3 refuses the cap: 400, "max_output_tokens is not supported for this model".
- Beside a 1K picture's 1,120 IMAGE tokens, an answer bills more candidate tokens that its details
  do not attribute: 328 on lite, 136 on 2.1 (with 735 thought tokens). 3.1 Flash Image at 512 billed
  283 beside its 747.
- A reference picture costs a fixed count whatever its size, from 256x256 to 4000x1000: 1,120 on
  lite and 2.1, 258 on 3.1 Flash Image.
- The sizes each model takes, and the aspect ratios the API takes, come from its 400 answers.

## Decision

1. **Served:** `/v1/images/generations` and `/v1/images/edits` on a `google` route whose entry has
   mode `image`, on the Gemini API only. The adapter makes one `generateContent` call:
   `responseModalities: ["IMAGE"]`, `imageConfig.imageSize` from `size`, `imageConfig.aspectRatio`
   from a new field, `aspect_ratio` (one of the API's 14 values), the prompt and, for an edit, each
   reference picture inline in its order. The answer comes back in the OpenAI shape: each picture
   not marked as a thought becomes `data[].b64_json`, `output_format` is set when every picture
   has the same format, and `usage` gives the tokens. An answer without a picture (stopped at the
   cap, or for safety) is `200` with an empty `data` list, and is charged its usage.

2. **`limits.image_output` takes a second form:** `sizes` (the tokens of one picture by `imageSize`:
   `512`, `1K`, `2K`, `4K`) and `extra_tokens` (the output allowed beside the picture: thinking,
   text and the unattributed rest). An entry gives either `patches` (GPT Image, ADR-0065) or `sizes`,
   never both. An entry with `sizes` must price `output_per_mtok` (text and thinking), and only
   such an entry may: mode `image` may now price `output_per_mtok`. Each form is held safely only by
   the adapter that enforces it, so `sizes` loads only on a `google` entry and `patches` only on an
   `openai` one: an `openai` route to Gemini behind another proxy would send no output cap. A `sizes`
   entry prices no `image_input_per_mtok` (prompt pictures are charged at `input_per_mtok`) and no
   `output_per_mtok` above `image_output_per_mtok` (unattributed output is charged at the picture
   price).

3. **The hold (M-56):** the ceiling is one picture's tokens at the requested size, or at the largest
   size the entry prices when the size is left to the model (unset or `auto`, and then not sent),
   plus `extra_tokens`. The adapter sends it as `maxOutputTokens`, which Google enforces; no safety
   margin is added to it, because the bill cannot pass it. It is priced at the dearer output meter
   (the picture price on every bundled entry). The prompt is held as text, and each reference
   picture at `limits.max_image_tokens`, else 61,000 tokens. Refused before the hold: `n` other
   than 1 (`generateContent` makes one picture per call), any `quality` but `auto`, a size outside
   the four (`invalid_request`) or one the entry does not price (`model_not_priced`), and, as
   ADR-0065 does, streaming, unknown fields and parts. Also refused: the GPT Image fields this API
   does not take (`background`, `output_format`, `output_compression`, `moderation`,
   `response_format`, `input_fidelity`, `partial_images`), a `mask`, an edit with more than 14
   pictures ("Mix up to 14 reference images", image generation page) and a picture that is not PNG,
   JPEG or WebP.

4. **The charge:** `usageMetadata`, read as for chat (a missing or malformed counter means the full
   hold; a missing candidate count after a picture is malformed). Prompt tokens, pictures included,
   are input at `input_per_mtok`, as Google prices both alike. Of the candidate tokens, those
   `candidatesTokensDetails` calls TEXT are text output, and the rest, pictures and the unattributed
   tokens, are picture output at `image_output_per_mtok`, the dearer meter. Thoughts are text output
   (and reasoning, as on chat), unless a thought part carries a picture: then the thoughts are
   charged at the picture price, since Google's pages do not say how an interim picture is billed.
   A malformed details list, or one that adds up to more than the candidate count, means the full
   hold.

5. **The bundled entries** are the three models whose prices were read word for word and whose
   bounds were measured: `gemini-3.1-flash-lite-image`, `gemini-3.1-flash-image` and
   `gemini-nano-banana-2.1`, with Google's picture tokens as `sizes`, `extra_tokens` 1,024, 1,024
   and 4,096 (three to five times what was measured beside one picture), and `max_image_tokens`
   1,400 on all three (1,120, the most measured, plus 25 percent; 3.1 Flash Image's 258 was
   measured with 1K output only, so it is not relied on). A test checks each against those
   figures.

6. **Vertex AI is left for later.** Its image prices and behaviour were neither read nor measured.
   A route with a Vertex deployment finds only Region-scoped entries (ADR-0034), and there are none
   of mode `image`, so it does not load; the adapter also refuses the image endpoints on a bearer
   token deployment. Nano Banana 3 (refuses the cap), 3 Pro Image and 2.5 Flash Image (prices not
   read word for word, nothing measured), and the `-preview` ids are not bundled; an operator who
   prices one in a catalog file gets the same hold, and Nano Banana 3 then answers every call 400
   (Google bills no error answer).

## Consequences

- A caller can make and edit pictures with Gemini through the same client calls as with GPT Image,
  and a call that could exceed a budget is refused before it reaches Google.
- The hold is exact in shape: a 1K picture on lite holds 2,144 tokens at 30 USD per 1M, about
  0.064 USD, where the measured call billed 0.043 USD. 2.1 at 4K holds 7,876 tokens, about 0.24 USD.
- A prompt that makes a model think past `extra_tokens` stops at the cap without a picture and is
  charged up to the cap. The room was set from simple prompts; if callers meet it, raise the
  entry's `extra_tokens` in a catalog file (a larger hold) rather than lowering anything.
- The output Google does not attribute is charged at the picture price. If it is text or thinking,
  the charge is above the bill by at most that count times the difference in price (328 tokens at
  28.5 USD per 1M on lite, under 0.01 USD a picture).
- The bound rests on Google enforcing `maxOutputTokens`, which is measured, not documented for
  these models. If Google stops enforcing it, a call can bill past its hold, and the excess is
  booked as overrun (M-14); an answer whose usage passes the cap is visible as such in the ledger.
- The reference-picture bound was measured on PNG pictures only; JPEG and WebP pictures are assumed
  to count alike. One that bills more than `max_image_tokens` is booked in full as overrun (M-14).
- `aspect_ratio` is a field OpenAI's API does not have; OpenAI's SDK sends it with `extra_body`.
  The GPT Image path refuses it as an unknown field.
- Pictures come back as JPEG. The thought signature Google attaches to a picture (about 1 MB on a
  1K picture) is not passed on, so the answer to the client is smaller than Google's.

## Rejected

- **Holding at the model's output limit (65,536 tokens) without a cap.** It bounds the bill, but
  holds about 2 to 4 USD for a 0.04 USD picture; it is what Nano Banana 3 would need, which is why
  that model is not bundled.
- **Accepting `WIDTHxHEIGHT` sizes and mapping them to an aspect ratio and size.** Google's table
  of pixels per ratio and size was not read word for word, and a size that does not map exactly
  would have to be refused anyway; the four size labels and the ratio name what Google takes.
- **`n` above 1 by several calls.** One request would become several upstream calls, each with its
  own failure; a client can make several requests.
- **The Interactions API**, which Google's page now documents for image generation. The adapter
  already speaks `generateContent`, which serves these models and enforces the cap.
