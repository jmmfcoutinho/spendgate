"""Cache writes a LiteLLM proxy reports for an Anthropic model are read and booked (M-50, T-PRV-04).

A LiteLLM proxy answers in the OpenAI chat shape. Where it counts the writes depends on its version
(read in its source, `AnthropicConfig.calculate_usage` and `types/utils.py`):

- 1.95.0 and later: `prompt_tokens_details.cache_write_tokens` and `cache_creation_tokens`, the
  split by lifetime in `cache_creation_token_details`, and `cache_creation_input_tokens` at the top;
- 1.80.0 to 1.94.0: the same without `cache_write_tokens`;
- 1.72.0 and 1.76.0: only the top-level field, and `prompt_tokens` leaves the writes out;
- 1.60.0: only the top-level field, and `prompt_tokens` counts them in.

Reads are in `cached_tokens` in every one. Anthropic bills a write at 1.25 times the input price for
5 minutes and twice for 1 hour; the bundled Sonnet 5.5 entry stores the 1-hour price.
"""

import json
from decimal import Decimal

import pytest

from spendgate.core.catalog import PriceEntry, parse
from spendgate.core.cost import Usage, actual_cost, parts_above_input
from spendgate.providers import openai_shapes as shapes
from spendgate.providers.openai import OpenAIProvider
from spendgate.providers.openai_usage import parse_usage
from spendgate.providers.port import CleanRequest, Json, SseEvent, UpstreamResponse
from spendgate.providers.sse import serialise

REQ = CleanRequest(shapes.CHAT, "anthropic/claude-sonnet-5-5", {})
PLAIN, READ, FIVE_MIN, ONE_HOUR, OUT = 1_000, 3_000, 4_000, 2_000, 500
WRITTEN = FIVE_MIN + ONE_HOUR
# The usage the proxy should report: writes and reads inside the input total.
EXPECTED = Usage(
    input_tokens=PLAIN + READ + WRITTEN,
    output_tokens=OUT,
    cached_input_tokens=READ,
    cache_write_tokens=WRITTEN,
)


def litellm_usage(  # noqa: PLR0913 - one count per part
    version: str,
    *,
    plain: int = PLAIN,
    read: int = READ,
    five_min: int = FIVE_MIN,
    one_hour: int = ONE_HOUR,
    out: int = OUT,
) -> dict[str, Json]:
    """The `usage` object a LiteLLM proxy of `version` gives for the same Anthropic answer."""
    written = five_min + one_hour
    inside = plain + read + written
    top: dict[str, Json] = {"cache_creation_input_tokens": written, "cache_read_input_tokens": read}
    details: dict[str, Json] = {"cached_tokens": read}
    if version in {"1.95", "1.80"}:
        split = {"ephemeral_5m_input_tokens": five_min, "ephemeral_1h_input_tokens": one_hour}
        details |= {"cache_creation_tokens": written, "cache_creation_token_details": split}
        details["text_tokens"] = plain
    if version == "1.95":
        details["cache_write_tokens"] = written
    prompt = inside - written if version in {"1.72", "1.76"} else inside
    counts = {"prompt_tokens": prompt, "completion_tokens": out, "total_tokens": prompt + out}
    return counts | {"prompt_tokens_details": details} | top


VERSIONS = ("1.95", "1.80", "1.76", "1.60")


def answer(usage: Json) -> UpstreamResponse:
    choice = {
        "index": 0,
        "message": {"role": "assistant", "content": "Hi"},
        "finish_reason": "stop",
    }
    body = {"id": "c", "object": "chat.completion", "choices": [choice], "usage": usage}
    return UpstreamResponse(200, {}, json.dumps(body).encode())


def streamed(usage: Json) -> Usage | None:
    relay = OpenAIProvider().relay(CleanRequest(shapes.CHAT, REQ.model, {}, stream=True))
    chunks: list[Json] = [
        {"id": "c", "choices": [{"index": 0, "delta": {"content": "Hi"}, "finish_reason": None}]},
        {"id": "c", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {"id": "c", "choices": [], "usage": usage},
    ]
    for chunk in chunks:
        relay.feed(serialise(SseEvent(None, json.dumps(chunk))))
    relay.feed(serialise(SseEvent(None, "[DONE]")))
    return relay.usage()


def read(usage: Json, stream: bool) -> Usage | None:
    return streamed(usage) if stream else OpenAIProvider().usage(REQ, answer(usage))


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("version", VERSIONS)
def test_m50_cache_writes_a_litellm_proxy_reports_are_read_wherever_it_puts_them(
    version: str, stream: bool
) -> None:
    """Every version's writes are read, and inside the input total whichever way it counts them;
    1.60.0's, named only at the top, are taken as outside it: their input price too many."""
    usage = read(litellm_usage(version), stream)
    extra = WRITTEN if version == "1.60" else 0
    # The split by lifetime is read too, in a plain answer only (M-54, ADR-0064).
    split = version in {"1.95", "1.80"} and not stream
    assert usage == EXPECTED.__class__(
        input_tokens=EXPECTED.input_tokens + extra,
        output_tokens=OUT,
        cached_input_tokens=READ,
        cache_write_tokens=WRITTEN,
        service_tier="",  # names none: priced as `pipeline.settle` decides (M-46)
        cache_write_5m_tokens=FIVE_MIN if split else 0,
        cache_write_1h_tokens=ONE_HOUR if split else 0,
    )


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "fields",
    [
        {"cache_write_tokens": 10, "cache_creation_tokens": WRITTEN},
        {"cache_write_tokens": WRITTEN, "cache_creation_tokens": 10},
        {"cache_creation_tokens": 10, "cache_creation_token_details": {"a_tokens": WRITTEN}},
        {"cache_write_tokens": 0, "cache_write_tokens_details": {"ttl_12h_tokens": WRITTEN}},
    ],
)
def test_m50_the_largest_count_of_cache_writes_is_taken(
    fields: dict[str, Json], stream: bool
) -> None:
    """Fields that disagree: the largest count of writes, a split's sum included, is booked."""
    inside = PLAIN + READ + WRITTEN
    raw: dict[str, Json] = {
        "prompt_tokens": inside,
        "completion_tokens": OUT,
        "prompt_tokens_details": {"cached_tokens": READ} | fields,
    }
    usage = read(raw, stream)
    assert usage is not None
    assert usage.cache_write_tokens == WRITTEN
    assert usage.input_tokens == inside


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("bad", [None, -1, "6000", 1.5, True])
@pytest.mark.parametrize(
    "where",
    ["cache_creation_tokens", "cache_creation_token_details", "cache_creation_input_tokens"],
)
def test_m50_a_cache_write_count_that_is_no_count_is_unreadable(
    where: str, bad: Json, stream: bool
) -> None:
    """A write counter raises the cost, so one that is not a count makes the usage unreadable (the
    hold, M-13), never 0."""
    raw = litellm_usage("1.80")
    details = raw["prompt_tokens_details"]
    assert isinstance(details, dict)
    if where == "cache_creation_input_tokens":
        raw[where] = bad
    elif where == "cache_creation_token_details":
        details[where] = {"ephemeral_1h_input_tokens": bad}
    else:
        details[where] = bad
    assert read(raw, stream) is None


SONNET = """\
catalog_version: 1
models:
  - id: openai/anthropic/claude-sonnet-5-5
    mode: chat
    currency: USD
    effective_from: "2026-11-26"
    source_url: https://platform.claude.com/docs/en/about-claude/pricing
    verified: false
    meters: {input_per_mtok: "2", cached_input_per_mtok: "0.1", cache_write_per_mtok: "4",
             output_per_mtok: "10"}
    limits: {max_output_tokens: 128000}
"""


def anthropic_bill(five_min: int, one_hour: int) -> Decimal:
    """What Anthropic bills for the call at the bundled Sonnet 5.5 prices (its note: input 2, write
    2.50 for 5 minutes and 4 for 1 hour, hit 0.10, output 10)."""
    per = Decimal(1_000_000)
    cost = PLAIN * Decimal(2) + READ * Decimal("0.1") + OUT * Decimal(10)
    return (cost + five_min * Decimal("2.5") + one_hour * Decimal(4)) / per


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("version", VERSIONS)
def test_m50_litellm_cache_writes_are_booked_at_least_at_the_anthropic_bill(
    version: str, stream: bool
) -> None:
    """With the entry the LiteLLM guide asks for (the model's own prices, the 1-hour write price),
    the booking is never below the bill, however the writes split between 5 minutes and 1 hour."""
    import yaml  # noqa: PLC0415 - test-only

    catalog = parse([yaml.safe_load(SONNET)], "0" * 64, ledger_currency="USD")
    entry = catalog.lookup("openai", "anthropic/claude-sonnet-5-5", 1_796_000_000_000)
    usage = read(litellm_usage(version), stream)
    assert usage is not None
    booked = actual_cost(entry, usage).to_decimal()
    for five_min in (0, FIVE_MIN, WRITTEN):
        assert booked >= anthropic_bill(five_min, WRITTEN - five_min)
    assert booked >= anthropic_bill(0, WRITTEN)  # all at 1 hour: equal, or above for 1.60.0


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "split",
    [
        {"ttl_5m_tokens": FIVE_MIN, "ttl_1h_tokens": ONE_HOUR, "ttl": 999_999},
        {"ephemeral_1h_input_tokens": WRITTEN, "ephemeral_1h_input_count": 999_999},
    ],
)
def test_m50_only_token_counts_in_a_split_are_summed(split: dict[str, Json], stream: bool) -> None:
    """A split's other members (a lifetime's name, a count of something else) are not writes."""
    raw = litellm_usage("1.80")
    details = raw["prompt_tokens_details"]
    assert isinstance(details, dict)
    details["cache_creation_tokens"] = 10
    details["cache_creation_token_details"] = split
    usage = read(raw, stream)
    assert usage is not None
    assert usage.cache_write_tokens == WRITTEN


# --- usage with less input than its parts ---------------------------------------------------------


def litellm_160_stream(plain: int, read: int, written: int) -> dict[str, Json]:
    """The usage object a LiteLLM 1.60.0 stream builds: `prompt_tokens` is Anthropic's
    `input_tokens`, the plain input only; reads in `cached_tokens`; writes only at the top (read in
    its source, `anthropic/chat/handler.py` `_handle_usage` and `types/utils.py` `Usage.__init__`,
    not run). Its final chunk has no `choices: []`, so a stream of it is charged the hold anyway."""
    return {
        "prompt_tokens": plain,
        "completion_tokens": OUT,
        "total_tokens": plain + OUT,
        "prompt_tokens_details": {"cached_tokens": read},
        "cache_creation_input_tokens": written,
        "cache_read_input_tokens": read,
    }


SHORT: dict[str, dict[str, Json]] = {
    # Writes named in the details, and a total that cannot hold them.
    "writes-above-the-total": {
        "prompt_tokens": 1_000,
        "completion_tokens": OUT,
        "prompt_tokens_details": {"cache_creation_tokens": 6_000},
    },
    # Reads above the plain input: the plain input would be booked as nothing.
    "litellm-1.60-stream": litellm_160_stream(plain=1_000, read=3_000, written=WRITTEN),
    # OpenAI's naming: whether its counts overlap is not known.
    "openai-naming-overlapping": {
        "prompt_tokens": 1_000,
        "completion_tokens": OUT,
        "prompt_tokens_details": {"cached_tokens": 900, "cache_write_tokens": 1_000},
    },
}


def sonnet() -> PriceEntry:
    import yaml  # noqa: PLC0415 - test-only

    catalog = parse([yaml.safe_load(SONNET)], "0" * 64, ledger_currency="USD")
    return catalog.lookup("openai", "anthropic/claude-sonnet-5-5", 1_796_000_000_000)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("shape", list(SHORT))
def test_m50_reads_and_writes_above_the_input_are_caught_only_behind_a_compatible_server(
    shape: str, stream: bool
) -> None:
    """A total below the reads and writes taken as inside it would leave the plain input unbooked:
    behind a compatible server the call costs at least its hold (`pipeline.settle`); on OpenAI's
    own host the usage is booked as it is."""
    usage = read(SHORT[shape], stream)
    assert usage is not None
    assert parts_above_input(sonnet(), usage, openai_host=False)
    assert not parts_above_input(sonnet(), usage, openai_host=True)


@pytest.mark.parametrize("stream", [False, True])
def test_m50_litellms_plain_input_is_never_booked_below_its_text_tokens(stream: bool) -> None:
    """Where LiteLLM answers for an Anthropic model (writes at the top), `text_tokens` is the plain
    input: an input total that leaves it out is raised to plain, reads and writes."""
    usage = read(litellm_usage("1.80") | {"prompt_tokens": READ + WRITTEN}, stream)
    assert usage is not None
    assert usage.input_tokens == PLAIN + READ + WRITTEN
    assert not parts_above_input(sonnet(), usage, openai_host=False)


@pytest.mark.parametrize("stream", [False, True])
def test_m50_openais_text_tokens_relayed_by_litellm_are_not_read_as_plain_input(
    stream: bool,
) -> None:
    """An OpenAI audio answer relayed by LiteLLM 1.95: it mirrors
    `cache_write_tokens` into `cache_creation_tokens`, but there are no writes at the top, and
    OpenAI's `text_tokens` overlaps its cached tokens: the total is kept, and nothing is caught."""
    raw: dict[str, Json] = {
        "prompt_tokens": 1_000,
        "completion_tokens": OUT,
        "prompt_tokens_details": {
            "cached_tokens": 800,
            "cache_write_tokens": 0,
            "cache_creation_tokens": 0,
            "text_tokens": 900,
            "audio_tokens": 100,
        },
    }
    usage = read(raw, stream)
    assert usage is not None
    assert usage.input_tokens == 900 and usage.audio_input_tokens == 100
    assert not parts_above_input(sonnet(), usage, openai_host=False)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "raw",
    [
        *(litellm_usage(v) for v in VERSIONS),
        litellm_160_stream(plain=READ, read=READ, written=WRITTEN),  # at the bound: not caught
        {
            "prompt_tokens": 1_000,
            "completion_tokens": OUT,
            "prompt_tokens_details": {"cached_tokens": 900, "text_tokens": 1_000},
        },
    ],
)
def test_m50_usage_whose_parts_fit_its_input_is_booked_as_it_is(
    raw: dict[str, Json], stream: bool
) -> None:
    """Every LiteLLM version's buffered usage, and OpenAI's own, is not caught."""
    usage = read(raw, stream)
    assert usage is not None
    assert not parts_above_input(sonnet(), usage, openai_host=False)


@pytest.mark.parametrize("stream", [False, True])
def test_m50_a_total_above_litellms_parts_is_kept_as_the_plain_input(stream: bool) -> None:
    """The plain-input floor only raises the total: a `prompt_tokens` above text, reads and writes
    (tool-use tokens, say) is booked in full, never cut to the sum of the parts."""
    raw: dict[str, Json] = {
        "prompt_tokens": 20_000,
        "completion_tokens": OUT,
        "prompt_tokens_details": {
            "cached_tokens": 3_000,
            "cache_creation_tokens": 6_000,
            "text_tokens": 1_000,
        },
        "cache_creation_input_tokens": 6_000,
        "cache_read_input_tokens": 3_000,
    }
    usage = read(raw, stream)
    assert usage is not None
    assert usage.input_tokens == 20_000  # the reported total, with reads and writes inside it


def test_m50_a_transcription_never_reads_text_tokens_as_litellms_plain_input() -> None:
    """The floor is for LiteLLM's chat answers: a transcription's `text_tokens` is the text part of
    an audio input (M-40), so it is never added up with reads and writes."""
    usage: dict[str, Json] = {
        "type": "tokens",
        "input_tokens": 1_000,
        "output_tokens": 50,
        "input_token_details": {"text_tokens": 900, "audio_tokens": 100, "cached_tokens": 500},
        "cache_creation_input_tokens": 0,
    }
    with_top = parse_usage(usage, shapes.TRANSCRIPTIONS)
    without = parse_usage(
        {k: v for k, v in usage.items() if k != "cache_creation_input_tokens"},
        shapes.TRANSCRIPTIONS,
    )
    assert with_top == without
