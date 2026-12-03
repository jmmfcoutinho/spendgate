"""Drive `steps.prepare` and `translate` for every adapter and weigh what would be sent.

Uses only names older releases have too, so the same tests show the fault on the code before M-42.
"""

import json
import tracemalloc
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from spendgate.config import Settings, load
from spendgate.core.cost import Estimate, worst_case
from spendgate.core.errors import Refusal
from spendgate.core.heuristic import heuristic_tokens
from spendgate.core.policy import KeyPolicy
from spendgate.pipeline import intake, steps
from spendgate.pipeline.adapters import build_providers
from spendgate.pipeline.model import ENDPOINTS
from spendgate.providers.bedrock import Bedrock
from spendgate.providers.port import AuthMode, Deployment, UpstreamRequest
from tests.integration.harness import AWS_EXAMPLE, CHAT, ENV, MESSAGES_PATH, NOW_MS

RESPONSES, SPEECH = "/v1/responses", "/v1/audio/speech"
EMBEDDINGS, TRANSCRIPTIONS = "/v1/embeddings", "/v1/audio/transcriptions"
CONFIG = """\
server: {listen: "127.0.0.1:8080", key_pepper: "env:TEST_PEPPER"}
ledger: {currency: USD, backend: {kind: sqlite, path: ./l.db}}
catalog: {paths: [./o.yaml]}
elevenlabs: {voices: {"aaaaaaaaaaaaaaaaaaaa": 1}}
"""
ROUTES = {
    "openai": "openai/gpt-6-luna",
    "azure": "azure_openai/gpt-6-luna",
    "anthropic": "anthropic/claude-haiku-5-5",
    "google": "google/gemini-4-carbon",
    "bedrock": "bedrock/anthropic.claude-haiku-5-5",
    "embed": "openai/text-embedding-3-small",
    "tts": "openai/tts-test",
    "eleven": "elevenlabs/tts-test",
    "stt": "openai/stt-test",
    "azure-stt": "azure_speech/stt-test",
}
MODELS = "models:\n" + "".join(
    f"  {alias}: {{catalog_id: {model}, deployments: [{{provider: {model.split('/')[0]}"
    + ', base_url: "https://u.test", '
    + ("auth: sigv4, region: eu-west-1" if alias == "bedrock" else 'credential: "env:OPENAI_KEY"')
    + "}]}\n"
    for alias, model in ROUTES.items()
)
_ROW = '  - {id: "%s", mode: %s, currency: USD, effective_from: "2026-11-01", source_url: "https://example.test", verified: true, meters: {%s}}\n'  # noqa: E501
CATALOG = "catalog_version: 1\nmodels:\n" + "".join(
    _ROW % row
    for row in (
        ("openai/tts-test", "speech", 'per_1k_characters: "0.015"'),
        ("elevenlabs/tts-test", "speech", 'per_1k_characters: "0.015"'),
        ("openai/stt-test", "transcription", 'audio_input_per_minute: "0.006"'),
        ("azure_speech/stt-test", "transcription", 'audio_input_per_minute: "0.006"'),
    )
)
CEILING = 16
# Where each wire shape carries what a provider may render as JSON, whole: names, descriptions,
# framing and escapes are billed there, not only the schema (the pass that proved it: review p8).
_JSON_KEYS = {"functionCall", "functionResponse", "toolUse", "tools", "toolConfig", "outputConfig"}
_JSON_KEYS |= {"responseJsonSchema", "response_format"}
_IMAGE_KEYS = ("inlineData", "image_url", "source", "image")


@dataclass(frozen=True)
class Weighed:
    raw: int  # bytes the client sent
    sent: bytes  # the upstream body
    estimate: Estimate

    @property
    def growth(self) -> float:
        return len(self.sent) / self.raw

    def sent_text_bytes(self) -> int:
        """The upstream body as compact UTF-8 JSON, image payloads taken out."""
        doc = json.loads(self.sent)
        return len(json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode()) - sum(
            len(s) for s in _leaves(doc, images=True)
        )

    def sent_tokens(self) -> int:
        """What the heuristic and its 25 percent say about the billed text that was sent."""
        doc = {k: v for k, v in json.loads(self.sent).items() if k not in _CONFIG_KEYS}
        return -(-sum(heuristic_tokens(t) for t in _leaves(doc)) * 125 // 100)


_CONFIG_KEYS = {"model", "store", "stream", "stream_options", "max_tokens"}
_CONFIG_KEYS |= {"max_completion_tokens", "max_output_tokens", "inferenceConfig"}


def _leaves(node: Any, *, images: bool = False) -> list[str]:  # noqa: ANN401
    """Texts (not keys) of a body this rig built, image payloads left out, or they alone."""
    if isinstance(node, str):
        return [] if images else [node]
    if isinstance(node, list):
        return [t for item in node for t in _leaves(item, images=images)]
    if not isinstance(node, Mapping):
        return []
    out: list[str] = []
    for key, value in node.items():
        if key in _JSON_KEYS:
            text = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
            out += [] if images else [text]
        elif key in _IMAGE_KEYS:
            blob = json.dumps(value)
            payload = blob.rpartition(PIXELS)[1]
            out += [payload] if images else []
        else:
            out += _leaves(value, images=images)
    return out


PIXELS = "iVBORw0KGgo" * 40  # a base64 payload, recognisable in any shape
DATA_URL = "data:image/png;base64," + PIXELS
DEPLOYMENTS = {
    "bedrock": Deployment("bedrock", "https://b.test", "m", AuthMode.SIGV4, region="eu-west-1")
}


class Rig:
    """Settings and adapters; `weigh` answers what an accepted request sends, or its refusal."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "o.yaml").write_text(CATALOG)
        (tmp_path / "c.yaml").write_text(CONFIG + MODELS)
        self.settings: Settings = load(tmp_path / "c.yaml", env=ENV)
        self.providers = build_providers(self.settings) | {"bedrock": Bedrock(lambda: AWS_EXAMPLE)}
        self._seen: list[Estimate] = []
        real = worst_case

        def spy(entry: Any, estimate: Estimate) -> Any:  # noqa: ANN401
            self._seen.append(estimate)
            return real(entry, estimate)

        monkeypatch.setattr(steps, "worst_case", spy)

    def prepare(self, path: str, raw: bytes, media: str) -> steps.Prepared | Refusal:
        inbound = intake.parse_body(ENDPOINTS[path], {"content-type": media}, raw)
        if isinstance(inbound, Refusal):
            return inbound
        key = KeyPolicy(id="k", scope_id="s")
        ctx = steps.Context(self.settings, self.providers, inbound, key, "sg_req_1", NOW_MS)
        return steps.prepare(ctx)

    def weigh_raw(self, path: str, raw: bytes, media: str = "application/json") -> Any:  # noqa: ANN401
        prepared = self.prepare(path, raw, media)
        if isinstance(prepared, Refusal):
            return prepared
        upstream = self.translate(prepared)
        return Weighed(len(raw), upstream.body, self._seen[-1])

    def translate(self, prepared: steps.Prepared) -> UpstreamRequest:
        slug = prepared.route.catalog_id.partition("/")[0]
        plain = Deployment(slug, "https://u.test", "m", credential="fake-credential-0000")
        return prepared.provider.translate(prepared.request, DEPLOYMENTS.get(slug, plain))

    def weigh(self, path: str, body: Mapping[str, object]) -> Any:  # noqa: ANN401
        text = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        return self.weigh_raw(path, text.encode("utf-8", "surrogatepass"))

    def peak(self, path: str, raw: bytes) -> float:
        """Peak memory of steps 1 to 8 (without the send), in multiples of the client's body."""
        tracemalloc.start()
        try:
            result = self.weigh_raw(path, raw)
            assert result is not None
            return tracemalloc.get_traced_memory()[1] / len(raw)
        finally:
            tracemalloc.stop()


def accepted(result: object) -> Weighed:
    assert isinstance(result, Weighed), result
    return result


def chat(model: str, *messages: object, **extra: object) -> dict[str, object]:
    path = {"messages": list(messages) or [{"role": "user", "content": "hi"}]}
    return {"model": model, "max_tokens": CEILING, **path, **extra}


def tool_loop(arguments: str, results: list[str], name: str = "f") -> list[object]:
    """One tool call with `arguments`, answered by as many tool messages as there are results."""
    call = {"id": "c", "type": "function", "function": {"name": name, "arguments": arguments}}
    tail = [{"role": "tool", "tool_call_id": "c", "content": r} for r in results]
    return [{"role": "user", "content": "hi"}, {"role": "assistant", "tool_calls": [call]}, *tail]


__all__ = ["CHAT", "MESSAGES_PATH", "accepted", "chat", "tool_loop"]
