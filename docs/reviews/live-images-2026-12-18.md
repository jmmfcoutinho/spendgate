# Live check: GPT Image through the gateway (2026-12-18)

Issue #202 asks for one `images.generate` call and one `images.edit` call with two reference
pictures through the proxy, each held before it is sent, settled once, shown by
`spendgate usage --by model` and charged what the provider's usage block says, to the cent. This
records that check. Code: the working tree of the M-55 change on top of `e852f27`, before the log
fix below, run through a local `spendgate serve`
(SQLite ledger in USD, one budget of 3 USD, the bundled catalog). The OpenAI key was held by the
session's network proxy, not by spendgate or the client; the client held only a spendgate key.

**Total spend: 0.066069 USD** (ledger, 2 calls), nothing left held.

| Call | Size, quality | Hold (USD) | Usage | Charged (USD) |
|---|---|---|---|---|
| `images.generate`, `gpt-image-2.6-flare`, n 1 | 1024x1024, low | 0.031284 | 16 text in, 824 image out | 0.024800 |
| `images.edit`, two reference pictures (the generated one, twice) | 1024x1024, low | 1.007236 | 33 text in, 2,048 image in, 824 image out | 0.041269 |

Every charge was checked by hand against tokens times the catalog price (text input 5, image input
8, image output 30 USD per 1M tokens):

- generate: 16 x 0.000005 + 824 x 0.00003 = 0.00008 + 0.02472 = 0.0248 USD;
- edit: 33 x 0.000005 + 2,048 x 0.000008 + 824 x 0.00003 = 0.000165 + 0.016384 + 0.02472 =
  0.041269 USD.

Both match the `X-Spendgate-Cost` header and the ledger to the nano-unit. The holds: the output is
1,030 tokens (824 from OpenAI's calculator plus 25 percent) at 30 USD per 1M, 0.0309 USD, plus the
prompt; the edit adds 61,000 tokens per reference picture at 8 USD per 1M (0.976 USD for two),
the estimator's default (M-14). `spendgate usage --local --by model` printed:

```text
MODEL                       CALLS  CACHE_HITS  TOKENS_IN  TOKENS_OUT  COST
openai/gpt-image-2.6-flare  2      0           2097       1648        0.066069000 USD

total 0.066069000 USD (charged)
```

Two more requests through the same gateway were refused before contact, and cost nothing (the
gateway logged no call for them, and the ledger kept 2 calls, 0 held, 0.066069 USD spent):

| Request | Result |
|---|---|
| `images.edit` with 16 reference pictures (held at about 7.8 USD; 2.93 USD left in the budget) | 402 `budget_exhausted` |
| `images.generate` with `size: 1000x1000` (not a multiple of 16) | 400 `invalid_request` |

## What it showed

- OpenAI's calculator gave the output tokens exactly (824 at low, 1024x1024), as in the direct call
  recorded in `tests/contract/providers/openai/fixtures/images_generation_live.json`.
- A 1024x1024 reference picture cost 1,024 input tokens. The hold assumed 61,000 per picture, about
  60 times that; the measurements below lowered it to 1,920 (ADR-0065).
- The first run showed the `call` log line with `output_tokens: 0` and only the text input: the log
  and `spendgate_tokens_total` counted text tokens only, while the ledger counts the picture tokens
  too. Fixed in the same change (`test_m55_the_call_log_and_metrics_count_picture_tokens_as_the_ledger_does`).

## Reference pictures and `auto`, measured (same day)

OpenAI publishes no rule for the input tokens of a GPT Image reference picture: the images-vision
guide says its rules do not cover GPT Image and to read `usage.input_tokens_details` after an edit
(read 2026-12-18). So eleven edits were made directly against OpenAI (not through the gateway),
each with one reference picture of a given size unless noted, a three-word prompt, output
1024x1024 at low quality, `n` 1. The pictures were plain gradients: what is in a picture does not
change its count, only its size.

| Reference picture | Model | Picture input tokens | Text input | Output | Cost at list price (USD) | Request id |
|---|---|---|---|---|---|---|
| 256x256 | `gpt-image-2.6-flare` | 256 | 20 | 824 | 0.026868 | `req_3cc4c74d799145d6b38c11a70bdd2015` |
| 1024x1024 | `gpt-image-2.6-flare` | 1,024 | 20 | 824 | 0.033012 | `req_8899671b25744636b8a72e52fe5a6c41` |
| 1536x1024 | `gpt-image-2.6-flare` | 1,536 | 20 | 824 | 0.037108 | `req_a0e17949e771496fb44b7023096b4acb` |
| 2048x2048 | `gpt-image-2.6-flare` | 1,521 | 20 | 824 | 0.036988 | `req_72bc89f086a94201829061e0425072ff` |
| 4000x1000 | `gpt-image-2.6-flare` | 1,452 | 20 | 824 | 0.036436 | `req_992f6ad83ba44925b8337460138c12c3` |
| 1024x1024 with a 1024x1024 mask | `gpt-image-2.6-flare` | 1,024 | 20 | 824 | 0.033012 | `req_de2ec88460b047b69b071ead39117eb5` |
| 2048x2048 | `gpt-image-2.5-flare` | 1,521 | 20 | 196 | 0.018148 | `req_6c3cba8543424d7bb89ce5f62c8e4990` |
| 2048x2048 | `gpt-image-2` | 1,521 | 10 | 196 | 0.018098 | `req_c01ed876099c48d7961a86277b1128b6` |
| 1000x4000 | `gpt-image-2.6-flare` | 1,452 | 20 | 824 | 0.036436 | `req_e717fcc3fa3249d880a72adaa92cb4ad` |
| 3840x3840 | `gpt-image-2.6-flare` | 1,521 | 20 | 824 | 0.036988 | `req_8f1a05bdd2ed4a5997c85e15c2bf2c7b` |
| two of 1536x1024 | `gpt-image-2.6-flare` | 3,072 | 30 | 824 | 0.049446 | `req_9d6dcb1dc8114d9b8a81ad4db5d3415d` |

**Total: 0.362540 USD** at list prices (text input 5, image input 8, image output 30 USD per 1M
tokens), computed from each answer's usage.

What it showed:

- No reference picture billed more than 1,536 tokens, from the smallest to the largest picture the
  API takes and at 4:1 either way; larger pictures came out at or below it. A mask billed nothing.
  Two pictures billed twice one. The three model families counted alike. The bundled entries'
  `limits.max_image_tokens` is 1,536 plus 25 percent, 1,920, and a test keeps every bundled image
  entry at or above it (`tests/unit/test_catalog.py`). Before this, each picture was held at the
  estimator default of 61,000 tokens.
- The output rule held on GPT Image 2.5 and `gpt-image-2` too: low quality at 1024x1024 billed
  196 tokens on both, as `core.image_output.tokens` gives. Until then only GPT Image 2.6 had been
  checked against a real call.
- `size` and `quality` left to the model (`auto`): the API reference says both default to `auto`
  and that the model chooses, and lists nothing that bounds the choice (read 2026-12-18). No call
  was made to sample it, as a sample cannot bound it. The fix is the route's `image_defaults`
  (ADR-0065), checked end to end in `tests/integration/test_images.py`.

The script, run with `uv run --with pillow python measure_inputs.py OUT_DIR` for the first eight
cases and again with a second argument for the last three; the key was added by the session's
network proxy, so the SDK held a placeholder:

```python
"""Measure the input tokens GPT Image edits bill per reference picture, by picture size (issue #202).

One reference picture per call, so `usage.input_tokens_details.image_tokens` is that picture's
cost. Output kept at 1024x1024, low, n 1 (the cheapest call). Calls OpenAI directly: the key is
added by the session's network proxy, so the SDK gets a placeholder.
Usage: python measure_inputs.py OUT_DIR
"""

import io
import json
import sys
from pathlib import Path

import openai
from PIL import Image

out_dir = Path(sys.argv[1])
client = openai.OpenAI(api_key="sk-placeholder-replaced-by-proxy", max_retries=0, timeout=300)


def png(width: int, height: int, alpha: bool = False) -> bytes:
    """A gradient picture: what is in it does not matter, only its size."""
    mode = "RGBA" if alpha else "RGB"
    img = Image.linear_gradient("L").resize((width, height)).convert(mode)
    if alpha:  # a mask: transparent left half marks the area to edit
        mask = Image.new("L", (width, height), 255)
        mask.paste(0, (0, 0, width // 2, height))
        img.putalpha(mask)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


CASES: list[tuple[str, str, tuple[int, int], bool]] = [] if len(sys.argv) > 2 else [
    # (label, model, reference picture size, with a mask of the same size)
    ("256x256", "gpt-image-2.6-flare", (256, 256), False),
    ("1024x1024", "gpt-image-2.6-flare", (1024, 1024), False),
    ("1536x1024", "gpt-image-2.6-flare", (1536, 1024), False),
    ("2048x2048", "gpt-image-2.6-flare", (2048, 2048), False),
    ("4000x1000", "gpt-image-2.6-flare", (4000, 1000), False),
    ("1024x1024 + mask", "gpt-image-2.6-flare", (1024, 1024), True),
    ("2048x2048 on gpt-image-2.5-flare", "gpt-image-2.5-flare", (2048, 2048), False),
    ("2048x2048 on gpt-image-2", "gpt-image-2", (2048, 2048), False),
]

if len(sys.argv) > 2:  # the second round: shapes the first did not try
    CASES = [
        ("1000x4000", "gpt-image-2.6-flare", (1000, 4000), False),
        ("3840x3840", "gpt-image-2.6-flare", (3840, 3840), False),
        ("2 x 1536x1024", "gpt-image-2.6-flare", (1536, 1024), False),
    ]

results = []
for label, model, (w, h), with_mask in CASES:
    kwargs: dict[str, object] = {}
    if with_mask:
        kwargs["mask"] = ("mask.png", png(w, h, alpha=True), "image/png")
    try:
        raw = client.images.with_raw_response.edit(
            model=model, prompt="Make it blue.", image=[(f"{i}.png", png(w, h), "image/png") for i in range(2 if label.startswith("2 x") else 1)],
            size="1024x1024", quality="low", n=1, **kwargs,  # type: ignore[arg-type]
        )
        usage = raw.parse().usage
        row = {"case": label, "model": model, "picture": f"{w}x{h}", "mask": with_mask,
               "usage": usage.model_dump() if usage else None,
               "request_id": raw.headers.get("x-request-id")}
    except openai.APIStatusError as exc:
        row = {"case": label, "model": model, "error": exc.status_code, "body": str(exc.body)[:300]}
    print(json.dumps(row), flush=True)
    results.append(row)

(out_dir / ("input_tokens_2.json" if len(sys.argv) > 2 else "input_tokens.json")).write_text(json.dumps(results, indent=1) + "\n")
```

## Two probes after review (same day)

An independent review asked two questions the calls above did not answer. Both were answered by a
direct call to OpenAI, output at low quality:

| Call | Usage | Request id |
|---|---|---|
| generate, `gpt-image-2.6-flare`, 672x1024 | 10 text in, 454 out | `req_80433aea39f849c08e2ef9cdd43e3020` |
| edit, `gpt-image-2.6-flare`, one 1024x1024 picture, `n` 2, 1024x1024 | 40 text in, 2,048 picture in, 1,643 out | `req_52f167edd3ce4b4287fadb35de621c18` |

Cost at list prices: 0.013670 and 0.065874 USD.

- At 672x1024 the calculator's `16 x 672 / 1024` is exactly 10.5. The API rounded it to even (454
  tokens; rounding up gives 500). The hold now rounds such a half up, so it covers either reading.
- An edit's input is billed once per picture made: the one picture counted 2,048 tokens and the
  prompt twice its text tokens with `n` 2. The hold now takes the prompt, the pictures and the
  mask `n` times.

## How it was run

Config (the pepper and the OpenAI key from the environment; the key a placeholder the network proxy
replaced):

```yaml
server:
  listen: 127.0.0.1:8099
  key_pepper: env:SPENDGATE_KEY_PEPPER
ledger:
  currency: USD
  backend: { kind: sqlite, path: ./live.db }
providers:
  openai:
    base_url: https://api.openai.com/v1
    credential: env:OPENAI_API_KEY
models:
  gpt-image-2.6-flare:
    catalog_id: openai/gpt-image-2.6-flare
    deployments: [{ provider: openai }]
bootstrap:
  scopes: ["org:acme", "org:acme/project:images"]
  budgets:
    - { id: images-total, scope: "org:acme/project:images", period: none, cap: "3 USD" }
```

Then `spendgate check-config`, `spendgate migrate --bootstrap`, `spendgate serve`, `spendgate keys
create --local --scope org:acme/project:images`, and this script with the OpenAI SDK, the key in a
file beside the config:

```python
"""Live check for issue #202: one generate and one edit (2 reference pictures) through spendgate."""

import base64
import json
import sys
from pathlib import Path

import openai

here = Path(sys.argv[1])
secret = next(line.split(": ")[-1].strip() for line in (here / "key.txt").read_text().splitlines()
              if "secret" in line)
client = openai.OpenAI(base_url="http://127.0.0.1:8099/v1", api_key=secret, max_retries=0)
model = "gpt-image-2.6-flare"
out: dict[str, object] = {}

gen = client.images.with_raw_response.generate(
    model=model, prompt="A flat red circle on a plain white background.", size="1024x1024",
    quality="low", n=1,
)
parsed = gen.parse()
out["generate"] = {"usage": parsed.usage.model_dump() if parsed.usage else None,
                   "cost_header": gen.headers.get("x-spendgate-cost"),
                   "request_id": gen.headers.get("x-request-id")}
picture = base64.b64decode(parsed.data[0].b64_json or "")
(here / "generated.png").write_bytes(picture)

edit = client.images.with_raw_response.edit(
    model=model, prompt="Combine both pictures side by side.",
    image=[("a.png", picture, "image/png"), ("b.png", picture, "image/png")],
    size="1024x1024", quality="low",
)
eparsed = edit.parse()
out["edit"] = {"usage": eparsed.usage.model_dump() if eparsed.usage else None,
               "cost_header": edit.headers.get("x-spendgate-cost"),
               "request_id": edit.headers.get("x-request-id")}
print(json.dumps(out, indent=1))
```

And the refusals:

```python
"""Refusals before contact: a budget too small for the hold, and a size the API refuses."""

import sys
from pathlib import Path

import openai

here = Path(sys.argv[1])
secret = next(line.split(": ")[-1].strip() for line in (here / "key.txt").read_text().splitlines()
              if "secret" in line)
client = openai.OpenAI(base_url="http://127.0.0.1:8099/v1", api_key=secret, max_retries=0)
picture = (here / "generated.png").read_bytes()
cases = {
    "16 reference pictures (hold about 7.8 USD, budget 3 USD)": lambda: client.images.edit(
        model="gpt-image-2.6-flare", prompt="x", size="1024x1024", quality="low",
        image=[(f"{i}.png", picture, "image/png") for i in range(16)]),
    "size 1000x1000": lambda: client.images.generate(
        model="gpt-image-2.6-flare", prompt="x", size="1000x1000", quality="low"),  # type: ignore[arg-type]
}
for name, call in cases.items():
    try:
        call()
        print(name, "-> sent")
    except openai.APIStatusError as exc:
        print(name, "->", exc.status_code, exc.body.get("code") if isinstance(exc.body, dict) else exc.body)
```
