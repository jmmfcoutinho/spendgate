"""Worst-case request estimates: what a call may consume before it is sent.

The hold is sized from this, so every rule errs high. Nothing here trusts the caller: audio length
is measured from the bytes, images are counted per part, and the output ceiling is resolved from
the request, the key and the catalog (protocol.md section 2.1). Pure: no I/O, no clock.

Text input is counted by an injected `tokenizer` or, without one, by `heuristic_tokens`
(core/heuristic.py). No caller passes a tokenizer yet, so the optional `tokenizer` extra has no
effect. Both get the per-message overhead and the `safety` percentage, because the provider's own
tokenizer can differ from the one we hold. Neither is a proof, so the estimate also carries a hard
bound, one token per UTF-8 byte, from which `worst_case` chooses a long-context tier (M-14).
"""

import base64
import binascii
import json
from collections.abc import Callable, Mapping
from decimal import ROUND_CEILING, Decimal
from enum import StrEnum

from spendgate.core.audio import AudioError, measure
from spendgate.core.catalog import PriceEntry
from spendgate.core.cost import Estimate
from spendgate.core.errors import ErrorCode, Refusal
from spendgate.core.held_meters import AUDIO_TOKEN_METERS, INPUT_METERS, OUTPUT_METERS
from spendgate.core.heuristic import utf8_bound
from spendgate.core.image_output import held_output, picture_count
from spendgate.core.input_count import Input, input_counts, new_input
from spendgate.core.sent import Sent, count_sent, image_bytes
from spendgate.core.text_count import MAX_DEPTH, Counter, Tokenizer

type Body = Mapping[str, object]


class RequestKind(StrEnum):
    """An endpoint's kind. Values are catalog modes; `core.modes.serves` says which entries fit."""

    CHAT = "chat"
    RESPONSES = "responses"
    MESSAGES = "messages"
    EMBEDDING = "embedding"
    TRANSCRIPTION = "transcription"
    SPEECH = "speech"
    IMAGE = "image"


# Extra percentage on the counted text; 25 matches the ledger's default safety factor (1.25).
DEFAULT_SAFETY_PERCENT = 25
# Per image part, whatever its size, when the entry sets no `limits.max_image_tokens`: the largest
# per-image cost any provider documents, plus 25 percent. The OpenAI vision guide (read 2026-11-22)
# lists up to 48,169 tokens for one image (gpt-4o-mini, high detail; gpt-6-astra "original" is
# 36,000). An entry may only lower it, with a cited source. Only images reach the estimate (M-14).
DEFAULT_IMAGE_TOKENS = 61_000
# A margin over 32/s (Gemini, aistudio.google.com/docs/audio) and 10/s (OpenAI Realtime user audio,
# developers.openai.com/api/docs/guides/realtime-costs), read 2026-12-01; no documented bound for
# the transcription models: neither page gives their rate.
AUDIO_TOKENS_PER_SECOND = 50

_ZERO = Decimal(0)

# Request fields that carry the output ceiling, per kind.
_CEILING_FIELDS: Mapping[RequestKind, tuple[str, ...]] = {
    RequestKind.CHAT: ("max_tokens", "max_completion_tokens"),
    RequestKind.RESPONSES: ("max_output_tokens",),
    RequestKind.MESSAGES: ("max_tokens",),
}
# Top-level fields that are configuration, not input.
_IGNORED = frozenset(
    {"model", "stream", "store", "max_tokens", "max_completion_tokens", "max_output_tokens"}
)
# What `rebuild` forces on a streamed chat call: ours, and not input.
_FORCED = frozenset({"stream_options"})
# Billed as input text in their JSON form (schemas, tool definitions, output formats).
_STRUCTURED = frozenset({"tools", "tool_choice", "response_format", "text", "output_config"})
_IMAGE_PARTS = frozenset({"image_url", "input_image", "image"})
# Fields that hold content parts: a message's or item's `content`, a Responses
# `function_call_output.output`, an Anthropic `tool_result.content`.
_PART_LISTS = ("content", "output")
# Encrypted or signed fields the validators accept, per part type: opaque to any tokenizer, so
# counted at their bytes (the plaintext's tokens are at most its bytes, at most the ciphertext's).
_OPAQUE = {"thinking": "signature", "redacted_thinking": "data", "reasoning": "encrypted_content"}
# Chat history fields an app sends back as LiteLLM returned them (ADR-0061): thinking text, signed
# thinking blocks and Gemini's thought signatures. A provider may bill the thinking a signature
# stands for, so each whole value is held at the larger of its bytes and the margined count (M-42).
_OPAQUE_FIELDS = frozenset({"reasoning_content", "thinking_blocks", "thought_signature"})


class _Invalid(Exception):
    def __init__(self, param: str, message: str) -> None:
        super().__init__(message)
        self.refusal = Refusal(ErrorCode.INVALID_REQUEST, message, param=param)


def _measure_audio(raw: bytes, param: str) -> Decimal:
    try:
        return Decimal(measure(raw).duration_ms) / 1000
    except AudioError as exc:
        raise _Invalid(param, f"{param} is not audio of a measurable length: {exc}") from exc
    except ArithmeticError as exc:  # a duration too large to represent (SR-07)
        raise _Invalid(param, f"{param} is not audio of a measurable length") from exc


def _audio_part(part: Mapping[str, object], acc: Input, param: str) -> None:
    inner = part.get("input_audio")
    data = inner.get("data") if isinstance(inner, Mapping) else None
    if not isinstance(data, str):
        raise _Invalid(param, "input_audio needs base64 data")
    try:
        raw = base64.b64decode(data, validate=True)
    except binascii.Error as exc:
        raise _Invalid(param, "input_audio data is not valid base64") from exc
    acc.audio_seconds += _measure_audio(raw, param)


def _json_text(value: object, acc: Input, param: str, *, structured: bool = False) -> None:
    """Free-form JSON: compact in the estimate, its widest rendering in the bound."""
    try:
        (acc.structured if structured else acc.plain).add_json(value)
    except (TypeError, ValueError) as exc:
        raise _Invalid(param, f"{param} is not valid JSON: {exc}") from exc


def _opaque(value: object, acc: Input, param: str, depth: int) -> None:
    """Every key and leaf below `value` into the opaque text, each counted apart (ADR-0061)."""
    if depth > MAX_DEPTH:
        raise _Invalid(param, f"{param} is nested too deeply")
    if isinstance(value, str):
        acc.add_opaque(value)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            acc.add_opaque(str(key))
            _opaque(item, acc, param, depth + 1)
    elif isinstance(value, list | tuple):
        for item in value:
            _opaque(item, acc, param, depth + 1)
    else:  # a number, boolean or null: counted as the text it serialises to
        acc.add_opaque(json.dumps(value))


def _walk(value: object, acc: Input, param: str, depth: int = 0, *, part: bool = False) -> None:
    """Add every billable leaf below `value`: strings, keys, numbers, images, audio.

    `part` is true only where the validators accept a content part (an element of a message's
    `content`, a Responses item's `output`, or an Anthropic `tool_result.content`). Elsewhere an
    object that merely says `"type": "image"` (tool input, arguments, citations) is text, so a
    client cannot hide text behind an image label and have it held as one image (M-14).
    """
    if depth > MAX_DEPTH:
        raise _Invalid(param, f"{param} is nested too deeply")
    if isinstance(value, str):
        acc.plain.add(value)
    elif isinstance(value, Mapping):
        part_type = value.get("type") if part else None
        if part_type in _IMAGE_PARTS:
            acc.images += 1  # the pixels are not text: never walk a data URL
            acc.image_bytes += image_bytes(value)
        elif part_type == "input_audio":
            _audio_part(value, acc, param)
        else:
            lists = ("content",) if part_type == "tool_result" else ()
            _walk_fields(value, acc, param, depth, lists)
    elif isinstance(value, list | tuple):
        for item in value:
            _walk(item, acc, param, depth + 1)
    else:  # a number, boolean or null: counted as the text it serialises to
        acc.plain.add(json.dumps(value))


def _walk_fields(
    obj: Mapping[object, object], acc: Input, param: str, depth: int, lists: tuple[str, ...]
) -> None:
    """Keys and values of `obj`; the lists named in `lists` hold content parts."""
    obj_type = obj.get("type")
    opaque = _OPAQUE.get(obj_type) if isinstance(obj_type, str) else None
    for key, item in obj.items():
        if isinstance(key, str):
            acc.plain.add(key)
        if key in lists and isinstance(item, list):
            for element in item:
                _walk(element, acc, param, depth + 2, part=True)
        elif key == opaque and isinstance(item, str):
            acc.fixed_tokens += utf8_bound(item)  # ciphertext bytes bound the plaintext's tokens
        elif key in _OPAQUE_FIELDS:
            _opaque(item, acc, param, depth + 1)
        elif obj_type == "tool_use" and key == "input":
            _json_text(item, acc, param)  # any JSON, image-shaped or not: its text is billed
        else:
            _walk(item, acc, param, depth + 1)


def _structured_output(key: str, value: object) -> bool:
    """A JSON-schema or JSON-mode output format (chat, Responses and Messages spellings)."""
    if not isinstance(value, Mapping):
        return False
    if key == "output_config":
        return value.get("format") is not None
    fmt = value.get("format") if key == "text" else value
    return isinstance(fmt, Mapping) and fmt.get("type") in ("json_schema", "json_object")


def _collect_text_kind(body: Body, acc: Input) -> None:
    for key, value in body.items():
        if key in _IGNORED:
            continue
        if key in _STRUCTURED:
            if key == "tools" and isinstance(value, list):
                acc.tools += len(value)
            acc.structured_output |= _structured_output(key, value)
            _json_text(value, acc, key, structured=True)
            continue
        if key in ("messages", "input") and isinstance(value, list):
            acc.messages += len(value)
            for entry in value:  # a message or input item: its content lists hold the parts
                if isinstance(entry, Mapping):
                    _walk_fields(entry, acc, key, 1, _PART_LISTS)
                else:
                    _walk(entry, acc, key, 1)
            continue
        _walk(value, acc, key)


def _int_param(body: Body, name: str) -> int | None:
    value = body.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _Invalid(name, f"{name} must be a positive integer")
    return value


def _embedding_input(body: Body, acc: Input) -> None:
    value = body.get("input")
    if isinstance(value, str):
        items: list[object] = [value]
    elif isinstance(value, list) and value:
        items = list(value)
    else:
        raise _Invalid("input", "input must be a string or a non-empty array")
    for item in items:
        if isinstance(item, str):
            acc.plain.add(item)
        elif isinstance(item, int) and not isinstance(item, bool):
            acc.fixed_tokens += 1  # one id of a flat token array
        elif isinstance(item, list) and all(isinstance(i, int) for i in item):
            acc.fixed_tokens += len(item)
        else:
            raise _Invalid("input", "input items must be strings or token arrays")


def _text_param(body: Body, name: str, acc: Input, *, required: bool = False) -> int:
    """Add a string field to the text; returns its length in characters."""
    value = body.get(name)
    if value is None and not required:
        return 0
    if not isinstance(value, str) or not value:
        raise _Invalid(name, f"{name} must be a non-empty string")
    acc.plain.add(value)
    return len(value)


def resolve_output_ceiling(
    kind: RequestKind,
    body: Body,
    *,
    entry: PriceEntry,
    key_max_output_tokens: int | None = None,
) -> int | Refusal:
    """The output tokens the hold assumes and the gateway injects (protocol.md section 2.1).

    A request value may lower the ceiling but not raise it above the smaller of the key's and the
    catalog's (`request_too_large`); with no request value the smaller of those two applies; with
    none of the three the request is refused (M-09). A kind whose requests carry no ceiling field
    (transcription, speech, embedding) holds the catalog's ceiling alone (M-19, M-26), or 0 when
    its entry bills no output tokens.
    """
    try:
        return _resolve_ceiling(kind, body, entry, key_max_output_tokens)
    except _Invalid as exc:
        return exc.refusal


def _unforwarded_ceiling(entry: PriceEntry) -> int | Refusal:
    """0, or the entry's own output limit, for a kind without a ceiling field (M-19, M-26).

    Nothing sent upstream can bound a transcript or an utterance, so a key or request value would
    shrink only the hold, never the bill.
    """
    if not _priced(entry, *OUTPUT_METERS):
        return 0
    cap = entry.limits.max_output_tokens if entry.limits is not None else None
    if cap is None:
        message = f"{entry.id} bills output tokens but sets no limits.max_output_tokens"
        return Refusal(ErrorCode.MODEL_NOT_PRICED, message)
    return cap


def _resolve_ceiling(
    kind: RequestKind, body: Body, entry: PriceEntry, key_cap: int | None
) -> int | Refusal:
    names = _CEILING_FIELDS.get(kind)
    if kind is RequestKind.IMAGE:  # pictures: n, size and quality bound them (M-55)
        spec = entry.limits.image_output if entry.limits is not None else None
        return held_output(spec, body, entry.id, DEFAULT_SAFETY_PERCENT)
    if names is None:
        return _unforwarded_ceiling(entry)
    catalog_cap = entry.limits.max_output_tokens if entry.limits is not None else None
    caps = [c for c in (key_cap, catalog_cap) if c is not None]
    cap = min(caps) if caps else None
    requested = {n: v for n in names if (v := _int_param(body, n)) is not None}
    for name, value in requested.items():
        if cap is not None and value > cap:
            return Refusal(
                ErrorCode.REQUEST_TOO_LARGE,
                f"{name} {value} is above the allowed maximum of {cap}",
                param=name,
                details={"max_output_tokens": cap},
            )
    if requested:
        return min(requested.values())
    if cap is None:
        return Refusal(
            ErrorCode.INVALID_REQUEST,
            f"no output ceiling: set {names[0]} (the key and the catalog set none)",
            param=names[0],
        )
    return cap


def image_tokens(entry: PriceEntry) -> int:
    """Input tokens held per image part: the entry's ceiling, else the conservative default."""
    ceiling = entry.limits.max_image_tokens if entry.limits is not None else None
    return DEFAULT_IMAGE_TOKENS if ceiling is None else ceiling


def _priced(entry: PriceEntry, *meters: str) -> bool:
    return any(getattr(entry.meters, m) is not None for m in meters)


def _collect(kind: RequestKind, body: Body, acc: Input) -> int:
    """Fill `acc` for the kind; returns the characters to bill (speech only)."""
    if kind is RequestKind.EMBEDDING:
        _embedding_input(body, acc)
    elif kind is RequestKind.TRANSCRIPTION:
        raw = body.get("file")
        if not isinstance(raw, bytes | bytearray) or not raw:
            raise _Invalid("file", "file is required")
        acc.audio_seconds = _measure_audio(bytes(raw), "file")
        _text_param(body, "prompt", acc)
    elif kind is RequestKind.SPEECH:
        characters = _text_param(body, "input", acc, required=True)
        _text_param(body, "instructions", acc)
        return characters
    elif kind is RequestKind.IMAGE:  # the prompt and each uploaded picture, per picture made
        made = picture_count(body.get("n"))  # OpenAI bills the input once per picture (M-55)
        if isinstance(made, Refusal):
            raise _Invalid("n", made.message)
        for _ in range(made):
            _text_param(body, "prompt", acc, required=True)
        acc.images += made * sum(isinstance(v, bytes | bytearray) for v in body.values())
    else:
        _collect_text_kind(body, acc)
    return 0


def _count_sent(
    kind: RequestKind, body: Body, render: Callable[[], Sent] | None, acc: Input
) -> int:
    """Count what the adapter sends besides what the client wrote; the larger is held (M-42).

    Rendered here, after the client's body was walked: the walk does not need that memory. A body in
    the client's shape shares the client's values, already walked: only what the adapter changed or
    added is counted, on top. Message, tool and schema counts stay the client's: they size the
    provider's hidden prompts. Returns the characters the adapter says the provider will bill
    (M-47), 0 when it says nothing.
    """
    if render is None:
        return 0
    sent = render()
    if sent.json_fields is not None:
        try:
            acc.sent = count_sent(sent, acc.plain.counter)
        except ValueError as exc:
            raise _Invalid("messages", str(exc)) from exc
    elif kind in _CEILING_FIELDS:  # the text kinds
        new = {k: v for k, v in sent.body.items() if v is not body.get(k) and k not in _FORCED}
        _collect_text_kind(new, acc)
    acc.wire_bytes = len(sent.wire)
    return sent.characters


def _audio_tokens(seconds: Decimal) -> int:
    """Exact Decimal arithmetic, rounded up: a fraction of a token still counts (CR-11)."""
    return int((seconds * AUDIO_TOKENS_PER_SECOND).to_integral_value(ROUND_CEILING))


def _check_knobs(safety: int, key_max_output_tokens: int | None) -> None:
    """Caller bugs, not request faults: raised, never turned into a refusal."""
    if isinstance(safety, bool) or not isinstance(safety, int) or safety < 0:
        raise ValueError("safety must be a non-negative integer percentage")
    if key_max_output_tokens is not None and key_max_output_tokens <= 0:
        raise ValueError("key_max_output_tokens must be positive")


def _held_or_resolved(
    kind: RequestKind, body: Body, entry: PriceEntry, key_cap: int | None, held: int | None
) -> int | Refusal:
    """The ceiling the caller already holds and forwards, else the one the request resolves to."""
    if held is not None:
        return held
    return resolve_output_ceiling(kind, body, entry=entry, key_max_output_tokens=key_cap)


def estimate(  # noqa: PLR0913 - keyword-only knobs of one pure function
    kind: RequestKind,
    body: Body,
    *,
    entry: PriceEntry,
    key_max_output_tokens: int | None = None,
    tokenizer: Tokenizer | None = None,
    safety: int = DEFAULT_SAFETY_PERCENT,
    output_ceiling: int | None = None,
    render: Callable[[], Sent] | None = None,
) -> Estimate | Refusal:
    """Upper bounds for one request, or the `Refusal` that stops it before any hold.

    `body` is the parsed, allowlist-validated request (transcriptions: the `file` bytes and the
    form fields as a mapping). Meters other than text tokens are set only when the entry prices
    them, so `worst_case` cannot fail on a count added out of caution. Images are always counted as
    `image_tokens(entry)` input tokens and also per image when the entry has `per_image`. Audio
    length is measured from the bytes, never read from the request, and also expressed as tokens at
    `AUDIO_TOKENS_PER_SECOND`: as audio tokens when the entry prices them, as unsplit tokens when it
    prices text (kept apart, so TPM counts only the former), and in the tier bound always. A given
    `output_ceiling` (the one the caller resolved and forwards upstream) is used as is, so hold and
    request agree (M-15). Given `render`, what the adapter sends is counted too and the larger is
    held (M-42).
    """
    _check_knobs(safety, key_max_output_tokens)
    ceiling = _held_or_resolved(kind, body, entry, key_max_output_tokens, output_ceiling)
    if isinstance(ceiling, Refusal):
        return ceiling
    acc = new_input(Counter(tokenizer), safety)
    try:
        characters = _collect(kind, body, acc)
        characters = max(characters, _count_sent(kind, body, render, acc))
    except _Invalid as exc:
        return exc.refusal
    tokens, bound = input_counts(acc, safety, image_tokens(entry))
    if kind in (RequestKind.SPEECH, RequestKind.TRANSCRIPTION) and not _priced(
        entry, *INPUT_METERS
    ):
        tokens = 0  # not billed for the text that rides along; its bound still picks the tier
    clip = _audio_tokens(acc.audio_seconds)
    return Estimate(
        input_tokens=tokens,
        input_tokens_bound=max(bound, tokens) + clip,
        max_output_tokens=ceiling,
        audio_input_tokens=clip if _priced(entry, *AUDIO_TOKEN_METERS) else 0,
        unsplit_audio_tokens=clip if _priced(entry, *INPUT_METERS) else 0,
        audio_seconds=acc.audio_seconds,
        characters=characters if _priced(entry, "per_1k_characters") else 0,
        images=acc.images if _priced(entry, "per_image") else 0,
    )
