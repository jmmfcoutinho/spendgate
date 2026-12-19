# Progress: issue #202, image generation (working log, delete before merge)

A plan and log for the work on this branch, so that it survives a new session. It is not
documentation; remove it in the last commit before the pull request merges.

## Plan

1. OpenAI GPT Image: `/v1/images/generations` and `/v1/images/edits`, catalog mode `image`,
   M-55, ADR-0065. **Done**; first in draft #203, now in draft #205 from
   `feat/gpt-image-generation` (the old branch name failed the `branch-name` check).
2. Lower the two cautious holds. **Done**: reference pictures held at a measured 1,920 tokens;
   `models.<alias>.image_defaults` for size and quality left to the model.
3. CI green on #203. **In progress**, see Open below.
4. Independent security-focused review of #203 (CONTRIBUTING.md section 4), findings fixed or
   reported. **Review done**; fixes in 50e72ed, f266d85 and 93e42ba (an edit's input held once
   per picture made). A second independent review of those fixes found no new money path; its small findings are fixed.
5. Gemini image models, on the same mode, through `/v1/images/generations` translated by the
   Google adapter (ADR-0065 point 7). **Not started**: waits for #203's review, since review may
   change the mode. Needs a new session, which can read `GEMINI_API_KEY` from the environment.

## Open

- `commit-messages` check: the tool appends a footer with a link to the pull request description
  on every edit; the maintainer removes it by hand. Do not edit the description from the tool.
- Not checked: whether OpenAI's data residency hosts serve the Images API.
- Pre-existing, not this branch's: `tests/integration/test_kill_unsent.py` fails when the HTTPS
  proxy variables are set (run gates with them unset in a proxied session).

## Log

- 2026-12-18: OpenAI half implemented, gated, live-checked through the gateway (0.066 USD);
  draft #203 opened.
- 2026-12-18: eleven measured edits (0.36 USD): no reference picture above 1,536 tokens, mask
  free; bundled bound 1,920. `image_defaults` added. All gates passed on f70868b.
- 2026-12-18: CI found a new HIGH CVE in shadow-utils in the base image (fails every pull
  request); upgraded in the Dockerfile (dbdc6ec). Comment on #203 names the two blockers that
  need the maintainer.
- 2026-12-18: CI green on bbba777 except branch-name and commit-messages (both need the
  maintainer). Independent review received; fixes in 50e72ed and f266d85.
- 2026-12-19: maintainer chose to fix the edit-input finding as an ordinary pre-merge fix
  (93e42ba) and to move to `feat/gpt-image-generation`; all gates passed on 93e42ba.
- 2026-12-19: #203 closed, #205 opened from `feat/gpt-image-generation` (the old branch could not be
  deleted from the session). Second review's findings fixed; review record posted on #205.

## Gemini image models (branch `feat/gemini-image-generation`, stacked on #205)

### Plan

1. Read Google's pages (pricing, image generation, tokens), 2026-12-19. **Done.**
2. Live measurements (cap 1.00 USD in all). **Done**: 0.329605 USD (see Spend).
3. **Done** (commits 3d234c8..64472af). Design: `limits.image_output.sizes` (tokens per picture by `imageSize`) plus `extra_tokens`
   (thinking, text, unattributed output), sent as `maxOutputTokens`; ADR-0066, rule M-56.
4. Adapter: `/v1/images/generations` and `/v1/images/edits` on `google` (Gemini API only),
   translated to `generateContent`; answer as OpenAI `data[].b64_json` + `usage`.
5. Catalog: gemini-3.1-flash-lite-image, gemini-3.1-flash-image, gemini-nano-banana-2.1.
6. Tests, docs, changelog; `make check`; draft PR on base `feat/gpt-image-generation`. Code,
   tests and docs done; review record of the live calls in docs/reviews/live-gemini-images-2026-12-19.md.
7. Independent security-focused review; record it on the PR; report to the parent session.

### Findings (live, 2026-12-19)

- `maxOutputTokens` is enforced on generateContent for the 3.1 Flash Image, 3.1 Flash Lite Image,
  Nano Banana 2.1, 3 Pro Image and 2.5 Flash Image models, thoughts included (2.1 with cap 600:
  112 candidates + 398 thoughts, MAX_TOKENS, no picture). Nano Banana 3 refuses it (400
  "max_output_tokens is not supported for this model"): not served, no bound but the 65,536 limit.
- Output beyond the IMAGE count in `candidatesTokensDetails` is unattributed (lite 1K: 1,448 with
  1,120 IMAGE): charged at the image price.
- Reference pictures: 1,120 tokens each on lite and 2.1, 258 on 3.1 Flash Image, whatever the size
  (256x256 to 4000x1000).
- Accepted sizes: flash-image 512/1K/2K/4K; lite 1K only; 2.1 1K/2K/4K. Aspect ratios: the
  list in the API's own 400 message.

### Spend (live, list prices, unattributed output at the image price)

Direct calls: 0.169047 USD. Through the gateway (2K generate, 2-picture edit): 0.160558 USD.
Running total: **0.329605 USD** of 1.00. No more live calls planned.
