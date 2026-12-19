# ADR-0065: Image generation through the OpenAI Images API shape

**Status:** Proposed
**Date:** 2026-12-18

## Context

Issue #202: an app that makes pictures had to call the provider directly, so its image spend never
reached a hold, a budget or a usage report. Two providers were asked for: OpenAI's Images API and
the Gemini API's image models.

What the providers publish (read 2026-12-18; the agents that read the pages reported which lines
were verbatim, and only those are relied on here):

- **OpenAI** (developers.openai.com/api/docs/pricing, /guides/image-generation,
  /reference/resources/images, /docs/models/gpt-image-2.6-sunburst and -flare, /docs/models/gpt-image-2):
  `POST /v1/images/generations` (JSON) and `POST /v1/images/edits` (multipart, `image[]` up to 16
  files, optional `mask`). GPT Image 2, 2.5 and 2.6 (Sunburst and Flare) bill text input at USD 5,
  image input at 8 and image output at 30 per million tokens; the cached rates "apply only to the
  image generation tool in the Responses API". `n` is 1 to 10; the prompt at most 32,000
  characters; quality low, medium, high (and xhigh, max on 2.5 and 2.6), default `auto`; size
  `auto` or WIDTHxHEIGHT. "Each partial image will incur an additional 100 image output tokens."
  The answer's `usage` has `input_tokens`, `input_tokens_details {text_tokens, image_tokens}`,
  `output_tokens` and, optionally, `output_tokens_details {image_tokens, text_tokens}`. **No table
  of output tokens per size and quality is published for 2.5 and 2.6**: the guide has an
  interactive calculator whose data is not on the page. For `gpt-image-2` (deprecated, shutdown
  2027-02-10) the guide keeps a "Historical output costs" table in USD per image at three sizes.
  No page gives how many input tokens a reference image costs on GPT Image models.
- **Gemini API** (aistudio.google.com/docs/models/gemini-nano-banana-3, gemini-3.1-flash-image,
  gemini-3-pro-image; /docs/image-generation; /api-reference/generate-content):
  `generateContent` with `generationConfig.responseModalities` and `imageConfig {imageSize,
  aspectRatio}`; `imageSize` 512 (3.1 Flash Image only), 1K (default), 2K, 4K. Output is priced per
  token, text and thinking at one rate and images at another; the pages give the tokens per image
  for each size (for example 1,120 / 1,680 / 3,780 at 1K / 2K / 4K on Nano Banana 3, at USD 30 per
  million: 0.0336 / 0.0504 / 0.113). `usageMetadata.candidatesTokensDetails` splits the output by
  modality. Nothing in the request bounds how many images the model makes.

## Decision

1. **A new request kind and catalog mode, `image`**, served on `POST /v1/images/generations`
   (JSON) and `POST /v1/images/edits` (multipart). The client protocol is OpenAI's Images API for
   both providers: the OpenAI adapter forwards it, the Google adapter translates it to
   `generateContent` and the answer back to `{created, data[].b64_json, usage}` (the "same shape"
   option of #202; no native Gemini route). Azure OpenAI and every other adapter refuse the
   endpoints. `sg.openai(...)` clients work unchanged (`client.images.generate` and `.edit`).
2. **Two meters and one limit.** `image_input_per_mtok` (reference images) and
   `image_output_per_mtok` (generated images) are new meters, allowed in the image mode only, which
   prices nothing else but `input_per_mtok` (the prompt) and `output_per_mtok` (text and thinking).
   `limits.image_output_tokens` lists the output tokens of one image by `<size>` or
   `<size>/<quality>`. `core.cost.Usage` gains `image_input_tokens` and `image_output_tokens`,
   apart from the text counters, each priced at its meter only: an answer that reports image tokens
   an entry cannot price charges the hold (ADR-0042).
3. **The hold (M-55).**
   - Prompt: as text, at the input price. Reference images: `limits.max_image_tokens` each (the
     estimator's 61,000 when unset), at `image_input_per_mtok` where the entry has it, else as input.
   - Output, OpenAI (no `max_output_tokens` on the entry): `n` times the listed tokens for the
     request's size and quality. `size` must be explicit: `auto` or none is refused, because the
     model may pick a size nothing lists. A missing or `auto` quality is held at the dearest
     quality listed for that size; an entry must therefore list every quality the model offers. A
     size or quality not listed is `model_not_priced`, as is an entry with no list.
   - Output, Gemini (the entry has `max_output_tokens`): the model's output token limit at the
     dearest output meter, the image price, sent as `maxOutputTokens`. A size the request names must
     still be listed; `n` must be 1.
4. **Refused, never dropped:** streaming and `partial_images` (100 extra tokens each),
   `output_format` gif and svg (frames, and an SVG model's own usage), `complexity`, `svg`,
   `markup`, the legacy `response_format` and `style`, a JSON `images` array; on Gemini every field
   but `prompt`, `n`, `size`, `aspect_ratio` and `user`, and a mask. Edit files must be PNG, JPEG or
   WebP by their signature; what is sent upstream is named and typed from those bytes.
5. **Settlement** from the answer's usage. OpenAI: input and output split by their details; a total
   whose split is missing, or larger than the split, is booked as image tokens (the dearer meter).
   Text output has no OpenAI price, so it charges the hold. Gemini: `promptTokenCount` as input,
   image output from `candidatesTokensDetails` (modality `IMAGE`), the rest of the candidates and
   the thoughts as text output; without a readable split every candidate token is an image token.
   Missing usage charges the hold, as everywhere.
6. **The ledger keeps its columns.** Image tokens are added to `tokens_in` and `tokens_out` of the
   call row; the cost is priced from the split first. No migration.
7. **Catalog.** `gpt-image-2` with its three sizes from the historical table (tokens = USD per
   image plus the half-cent rounding, divided by the price), `gpt-image-2.5-*` and `gpt-image-2.6-*`
   priced but with no sizes (so refused until an override lists them), and the three Gemini models
   with their per-size tokens and output limits.

## Consequences

- A guarded app can make pictures; each call is held before it is sent and settled once.
- GPT Image 2.5 and 2.6 need an operator override before they serve (see open question 1).
- Gemini holds are large next to the bill (Nano Banana 3: about USD 1.97 held for a 2K image billed
  about 0.05; Pro: about 3.93), because the request cannot bound the number of images.
- `GET /admin/v1/usage` and `spendgate usage` show image tokens inside the token totals, not apart.

## Open questions for the maintainer

1. **GPT Image 2.5 and 2.6 sizes.** The issue suggests encoding ceilings per size and quality; no
   page publishes them. One reading from the issue (high, 1152x1536: 1,629 output tokens) is not a
   table. The conservative choice is taken: no bundled sizes, so the models are refused until an
   operator lists tokens per size and quality (for example from their own usage readings) in an
   override. Should the calculator's numbers be read by hand and bundled, and with what margin?
2. **`size: auto` and quality `xhigh` / `max`.** Refused when not listed. If OpenAI publishes the
   largest output of `auto`, it could be held at that instead.
3. **Gemini per-image holds.** The issue asks for a 2K call to be held at the 2K ceiling. That holds
   only if the model makes one image, which no page promises (`maxOutputTokens` is also not
   documented to bound image tokens). The conservative choice is taken: the model's output limit
   at the image price. Holding one image at its size plus thinking at the text price would cut the
   hold by about 75% (Nano Banana 3) and risks an overrun when a prompt asks for several pictures.
4. **8K on Nano Banana 3** is in the guide but not in the reference's `imageSize` values: not listed,
   so refused.
5. **Reference images** are held at 61,000 input tokens each (the estimator default) on the OpenAI
   models and two of the Gemini ones: no input count is published. The issue's reading (about 1,536
   image input tokens for a 1536x1024 reference) would lower it a lot if a source confirms it.
6. **Data residency hosts** (10% uplift for these models) have no regional image entries, so image
   calls there are refused (ADR-0051).
7. **Separate ledger columns** for image tokens (a migration) were not added; say if reports should
   show them apart.
8. **Gemini through Vertex AI** has no image entries (the Vertex price generator does not list these
   SKUs), so image calls to a Vertex deployment are refused.
