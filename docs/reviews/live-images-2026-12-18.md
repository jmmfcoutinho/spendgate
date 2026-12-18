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
- A 1024x1024 reference picture cost 1,024 input tokens. The hold assumes 61,000 per picture, about
  60 times that; a cited or measured bound in `limits.max_image_tokens` would lower it (ADR-0065).
- The first run showed the `call` log line with `output_tokens: 0` and only the text input: the log
  and `spendgate_tokens_total` counted text tokens only, while the ledger counts the picture tokens
  too. Fixed in the same change (`test_m55_the_call_log_and_metrics_count_picture_tokens_as_the_ledger_does`).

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
