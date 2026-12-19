# Live check: Gemini image models, bounds and usage (2026-12-19)

Issue #202 asks for Gemini image models behind the image mode (ADR-0065 point 7). Google publishes
the tokens of one output picture per size, but a hold also needs a bound on everything else a call
may bill: thinking, text, and output the answer does not call IMAGE. Google documents none: its
image generation page says the Interactions API takes no `max_output_tokens` for these models
(read 2026-12-19). So these calls, made directly against the Gemini API (`generateContent`, API key,
not through the gateway), measured what `maxOutputTokens` does, what a reference picture costs,
and which sizes and aspect ratios each model takes. The ids are Google's `responseId`s.

**Total spend: 0.169047 USD** at list prices (aistudio.google.com/docs/pricing, read 2026-12-19),
computed from each answer's `usageMetadata` the way spendgate charges it: candidate tokens that
`candidatesTokensDetails` does not call TEXT at the picture price, thoughts at the text price.
The cap for the whole task was 1.00 USD.

Prices used (USD per 1M tokens: input, text and thinking out, picture out):
`gemini-3.1-flash-lite-image` 0.25, 1.50, 30; `gemini-3.1-flash-image` 0.50, 3, 60;
`gemini-nano-banana-2.1` 1.50, 7.50, 30. The four one-token probes of other models used the
prices the pricing page summary gives (`gemini-2.5-flash-image` 0.30, 2.50, about 30;
`gemini-3-pro-image` 2, 12, 120; from a summary of the page, not read word for word; they
cost under 0.0001 USD together and are not encoded).

Prompts: "A red circle on a white background." (rows 1 to 10 and 33), "A red circle." (probes),
"Add a small red circle in the centre." (edits). Reference pictures: plain RGB gradients made with
Pillow, sent inline as PNG.

| # | Model | Asked | Pictures in | Cap | Status, finish | Prompt (picture) | Candidates (IMAGE) | Thoughts | Cost (USD) | Response id |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | `gemini-3.1-flash-lite-image` | 1K 1:1 | none | 100 | 200 MAX_TOKENS | 9 (0) | 100 (0) | 0 | 0.003002 | `Ys0ma5jjA76jo_UPt4j9mAs` |
| 2 | `gemini-3.1-flash-lite-image` | 1K 1:1 | none | 4000 | 200 STOP | 9 (0) | 1,448 (1,120) | 0 | 0.043442 | `bc0ma_b_C7z6wbUPru2FsAg` |
| 3 | `gemini-nano-banana-3` | 1K 1:1 | none | 100 | 400: max_output_tokens is not supported for this model. | | | | 0 | |
| 4 | `gemini-2.5-flash-image` | (none) | none | 1 | 200 MAX_TOKENS | 5 (0) | 0 (0) | 0 | 0.000002 | `iM0ma5ryG-ijo_UPk6mlsAU` |
| 5 | `gemini-3-pro-image` | (none) | none | 1 | 200 NO_IMAGE | 5 (0) | 0 (0) | 0 | 0.000010 | `ic0ma4muCJq0xdIPwLrO4AQ` |
| 6 | `gemini-3.1-flash-image` | (none) | none | 1 | 200 MAX_TOKENS | 5 (0) | 1 (0) | 0 | 0.000063 | `is0ma_HaD6ORytMPzKiNgQg` |
| 7 | `gemini-nano-banana-2.1` | (none) | none | 1 | 200 NO_IMAGE | 5 (0) | 0 (0) | 0 | 0.000008 | `i80ma9anFeKv5NoP14aosAU` |
| 8 | `gemini-3.1-flash-lite-image` | (none) | none | 1 | 200 MAX_TOKENS | 5 (0) | 1 (0) | 0 | 0.000031 | `jM0ma8DUDN2go_UP0JfhuA0` |
| 9 | `gemini-nano-banana-2.1` | 1K 1:1 | none | 600 | 200 MAX_TOKENS | 9 (0) | 112 (0) | 398 | 0.006358 | `nM0ma4OPKc_ExdIP54DzAQ` |
| 10 | `gemini-nano-banana-2.1` | 1K 1:1 | none | 4000 | 200 STOP | 9 (0) | 1,256 (1,120) | 735 | 0.043206 | `qM0ma8jbBPqHytMP7buaoAg` |
| 11 | `gemini-3.1-flash-image` | 0.5K 1:1 | none | 1 | 400: Unsupported image_size '0.5K'. Supported values are: 1K, 2K, 4K, 512,  | | | | 0 | |
| 12 | `gemini-3.1-flash-image` | 1K 1:8 | none | 1 | 200 MAX_TOKENS | 5 (0) | 1 (0) | 0 | 0.000063 | `yc0ma-2dK5_TiLMPo7aMgAM` |
| 13 | `gemini-3.1-flash-image` | 1K 7:3 | none | 1 | 400: * GenerateContentRequest.generation_config.image_config.aspect_ratio:  | | | | 0 | |
| 14 | `gemini-3.1-flash-image` | 1k 1:1 | none | 1 | 200 MAX_TOKENS | 5 (0) | 1 (0) | 0 | 0.000063 | `zc0ma-_DIa_CytMP6uyc6Ao` |
| 15 | `gemini-3.1-flash-image` | 512 1:1 | none | 1 | 200 MAX_TOKENS | 5 (0) | 1 (0) | 0 | 0.000063 | `yM0ma_r6CsvBxdIP3euX6A0` |
| 16 | `gemini-3.1-flash-image` | 8K 1:1 | none | 1 | 400: Unsupported image_size '8K'. Supported values are: 1K, 2K, 4K, 512, 51 | | | | 0 | |
| 17 | `gemini-3.1-flash-lite-image` | 1K 1:8 | none | 1 | 200 MAX_TOKENS | 5 (0) | 1 (0) | 0 | 0.000031 | `ys0ma8fBPN-AytMP3rmZgQ8` |
| 18 | `gemini-3.1-flash-lite-image` | 2K 1:1 | none | 1 | 400: Image size 2K is not supported for this model | | | | 0 | |
| 19 | `gemini-nano-banana-2.1` | 4K 21:9 | none | 1 | 200 NO_IMAGE | 5 (0) | 0 (0) | 0 | 0.000008 | `zM0ma5-AJreio_UPh_HB4Ak` |
| 20 | `gemini-nano-banana-2.1` | 512 1:1 | none | 1 | 400: Image size 512 is not supported for this model | | | | 0 | |
| 21 | `gemini-3.1-flash-image` | 1K 1:1 | 2048x2048 | 1 | 200 MAX_TOKENS | 268 (258) | 1 (0) | 0 | 0.000194 | `6c0ma6f2Ca2CytMP8Y3JkAk` |
| 22 | `gemini-3.1-flash-image` | 1K 1:1 | two of 2048x2048 | 1 | 200 MAX_TOKENS | 526 (516) | 1 (0) | 0 | 0.000323 | `8s0ma4ybD4n6wbUP45DXqQQ` |
| 23 | `gemini-3.1-flash-image` | 1K 1:1 | 256x256 | 1 | 200 MAX_TOKENS | 268 (258) | 1 (0) | 0 | 0.000194 | `5M0ma5X-NYWLytMP79jM6QU` |
| 24 | `gemini-3.1-flash-image` | 1K 1:1 | 4000x1000 | 1 | 200 MAX_TOKENS | 268 (258) | 1 (0) | 0 | 0.000194 | `7s0ma7aAB-qho_UPxrvm0AM` |
| 25 | `gemini-3.1-flash-lite-image` | 1K 1:1 | 2048x2048 | 1 | 200 MAX_TOKENS | 1,130 (1,120) | 1 (0) | 0 | 0.000313 | `580ma5uLCfeuwbUPr_qpmA8` |
| 26 | `gemini-3.1-flash-lite-image` | 1K 1:1 | two of 2048x2048 | 1 | 200 MAX_TOKENS | 2,250 (2,240) | 1 (0) | 0 | 0.000593 | `8M0ma7voF8PhytMP84H9gAg` |
| 27 | `gemini-3.1-flash-lite-image` | 1K 1:1 | 256x256 | 1 | 200 MAX_TOKENS | 1,130 (1,120) | 1 (0) | 0 | 0.000313 | `480ma8WZBsSio_UP0aj1yQo` |
| 28 | `gemini-3.1-flash-lite-image` | 1K 1:1 | 4000x1000 | 1 | 200 MAX_TOKENS | 1,130 (1,120) | 1 (0) | 0 | 0.000313 | `7M0ma9maDquuytMPz86jiQU` |
| 29 | `gemini-nano-banana-2.1` | 1K 1:1 | 2048x2048 | 1 | 200 NO_IMAGE | 1,130 (1,120) | 0 (0) | 0 | 0.001695 | `680ma7aNAvSao_UPy9uduAk` |
| 30 | `gemini-nano-banana-2.1` | 1K 1:1 | two of 2048x2048 | 1 | 200 NO_IMAGE | 2,250 (2,240) | 0 (0) | 0 | 0.003375 | `9M0ma-icF7ThytMPorm0wAs` |
| 31 | `gemini-nano-banana-2.1` | 1K 1:1 | 256x256 | 1 | 200 NO_IMAGE | 1,130 (1,120) | 0 (0) | 0 | 0.001695 | `5s0ma_C3F5bfytMPw4mToQQ` |
| 32 | `gemini-nano-banana-2.1` | 1K 1:1 | 4000x1000 | 1 | 200 NO_IMAGE | 1,130 (1,120) | 0 (0) | 0 | 0.001695 | `780ma9vCD-fgytMPsdyLkQ4` |
| 33 | `gemini-3.1-flash-image` | 512 1:1 | none | 3000 | 200 STOP | 9 (0) | 1,030 (747) | 0 | 0.061804 | `_c0ma4u-EIOAwbUPtrCH6As` |

## What it showed

- **`maxOutputTokens` bounds the whole output, thoughts included.** With a cap of 100,
  `gemini-3.1-flash-lite-image` billed exactly 100 candidate tokens and stopped (`MAX_TOKENS`, no
  picture; row 1). With a cap of 600, `gemini-nano-banana-2.1`, which thinks by default, billed 112
  candidate and 398 thought tokens, 510 in all, and stopped (row 9). With a cap of 1, every model but
  Nano Banana 3 billed at most one output token (rows 4 to 8). So the cap sent is a bound on the
  output a call can bill, and spendgate holds it (M-56).
- **Nano Banana 3 refuses the cap** (row 3: 400, "max_output_tokens is not supported for this
  model"). Nothing then bounds its thinking below its 65,536-token output limit, so it is not
  served.
- **Output beside the picture.** A 1K picture billed 1,120 IMAGE tokens, as the pricing page says,
  but more candidate tokens than that: 328 more on lite (row 2), 283 more on 3.1 Flash Image at 512
  (747 IMAGE, row 33), 136 more plus 735 thoughts on 2.1 (row 10). The details do not say what the
  rest is, so it is charged at the picture price (the dearer one). The bundled `extra_tokens` (1,024
  for lite and 3.1 Flash Image, 4,096 for 2.1) leave three to five times that room, so a picture is
  not cut off at the cap in the cases measured; a prompt that makes a model think more can still
  reach the cap and come back without a picture, billed at most the cap.
- **Reference pictures cost a fixed count each, whatever their size:** 1,120 tokens on lite and on
  2.1, 258 on 3.1 Flash Image, from 256x256 to 4000x1000; two cost twice one (rows 21 to 32). The
  bundled `max_image_tokens` is that plus 25 percent: 1,400, 323 and 1,400.
- **Sizes and aspect ratios, from the API's own answers:** lite takes 1K only (row 18); 3.1 Flash
  Image takes 512, 1K, 2K and 4K ("Supported values are: 1K, 2K, 4K, 512, 512P, 512PX", rows 11 and
  16); 2.1 takes 1K, 2K and 4K, not 512 (row 20). The aspect ratios the API accepts are listed in
  its 400 answer to row 13: 1:1, 1:4, 1:8, 2:3, 3:2, 3:4, 4:1, 4:3, 4:5, 5:4, 8:1, 9:16, 16:9 and
  21:9. Lower-case `1k` was accepted (row 14) although the page says it is refused; spendgate sends
  only the upper-case labels.
- Answers came back as JPEG (`inlineData.mimeType` `image/jpeg`), with a thought signature on the
  picture part. The answer of row 2 was about 1.9 MB, most of it the signature, which spendgate
  does not pass on.

Rows 2, 9, 10 and 33 are kept, with the picture bytes, thought signatures and ids replaced by fakes,
as `tests/contract/providers/google/fixtures/gemini_image_*_live_20261219.json`.

## Script

`gem.py` (one call; prints the answer without its picture bytes):

```python
"""One generateContent call; prints status, headers of interest, the answer without image bytes."""
import json, os, sys, urllib.request, urllib.error, time
model, name = sys.argv[1], sys.argv[2]
body = json.loads(sys.argv[3])
out = "live"  # a local folder for the answers
req = urllib.request.Request(
    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
    data=json.dumps(body).encode(), method="POST",
    headers={"content-type": "application/json", "x-goog-api-key": os.environ["GEMINI_API_KEY"]})
t = time.time()
try:
    with urllib.request.urlopen(req, timeout=300) as r:
        status, raw = r.status, r.read()
except urllib.error.HTTPError as e:
    status, raw = e.code, e.read()
data = json.loads(raw)
open(f"{out}/{name}.raw.json", "wb").write(raw)
def strip(v):
    if isinstance(v, dict):
        return {k: (f"<{len(x)} b64 chars>" if k == "data" and isinstance(x, str) else
                    f"<{len(x)} chars>" if k == "thoughtSignature" else strip(x)) for k, x in v.items()}
    if isinstance(v, list): return [strip(x) for x in v]
    return v
s = strip(data)
json.dump({"request": body, "model": model, "status": status, "seconds": round(time.time()-t,1), "answer": s},
          open(f"{out}/{name}.json", "w"), indent=1)
print(status, json.dumps(s, indent=1)[:3000])
```

`edit.py` (builds an edit request with the reference pictures inline):

```python
import base64, json, subprocess, sys
model, name, cap, *files = sys.argv[1:]
parts = [{"text": "Add a small red circle in the centre."}] + [
    {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(open(f, "rb").read()).decode()}} for f in files]
body = {"contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"responseModalities": ["IMAGE"], "imageConfig": {"aspectRatio": "1:1", "imageSize": "1K"}, "maxOutputTokens": int(cap)}}
open(name + ".req.json", "w").write(json.dumps(body))
```

`mkpng.py` (the gradient pictures):

```python
import sys
from PIL import Image
w, h = int(sys.argv[1]), int(sys.argv[2])
img = Image.new("RGB", (w, h))
img.putdata([(x * 255 // w, y * 255 // h, 128) for y in range(h) for x in range(w)])
img.save(sys.argv[3])
```
