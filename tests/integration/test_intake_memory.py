"""Body memory at intake: what a request body is charged against the process gate, and when.

A caller with no key never reads a byte; JSON has its own small cap because it is parsed into many
copies; a body is charged as its bytes arrive, and one key cannot take more than its share.
"""

import asyncio
import json
import tracemalloc
from pathlib import Path

import pytest

from spendgate.config.schema import DEFAULT_MAX_JSON_BODY_BYTES
from spendgate.core.errors import ErrorCode
from spendgate.ledger.key_types import KeySpec
from spendgate.pipeline import intake
from spendgate.pipeline.model import CHAT
from tests.integration.harness import NOW_MS, async_test, open_stack
from tests.integration.uploads import MIB, Body, auth, bearer, read_or_refused, second_key


# T-DOS-01
@async_test
async def test_sr_01_an_unauthenticated_25_mib_json_body_is_refused_unread(tmp_path: Path) -> None:
    """SR-01: no key, no read and no gate place, however big the declared body."""
    async with open_stack(tmp_path) as s:
        body = Body([b"[" + b"{}," * 8 * MIB])  # about 25 MiB
        headers = {"content-type": "application/json", "content-length": str(25 * MIB)}
        reply = await s.pipeline.serve(CHAT, headers, body)
        assert reply.status == 401 and body.pulled == 0
        assert s.pipeline.gate.in_flight == 0
        s.assert_no_contact()


# T-DOS-01, T-DOS-03
@async_test
async def test_sr_01_json_has_its_own_small_cap_checked_before_the_read(tmp_path: Path) -> None:
    """SR-01: the JSON cap is checked on Content-Length before any read, and again while reading."""
    async with open_stack(tmp_path) as s:
        cap = s.settings.config.server.max_json_body_bytes
        assert cap < s.settings.config.server.max_body_bytes
        body = Body([b"x"])
        headers = bearer(s) | {"content-length": str(cap + 1)}  # over the JSON cap, under 25 MiB
        reply = await s.pipeline.serve(CHAT, headers, body)
        assert reply.status == 413 and body.pulled == 0
        chunked = Body([b" " * cap, b" "])  # no Content-Length: the read cap stops it
        assert (await s.pipeline.serve(CHAT, bearer(s), chunked)).status == 413


def _padded(size: int) -> bytes:
    """A small chat request padded with JSON whitespace to exactly `size` bytes."""
    head = b'{"model":"alpha","max_tokens":10,"messages":[{"role":"user","content":"hi"}]'
    return head + b" " * (size - len(head) - 1) + b"}"


# T-DOS-03
@async_test
async def test_a_json_body_over_the_default_cap_is_refused_before_it_is_read(
    tmp_path: Path,
) -> None:
    """With no `server.max_json_body_bytes` set, JSON bodies are capped at 1 MiB (ADR-0055)."""
    cap = MIB
    async with open_stack(tmp_path) as s:
        assert s.settings.config.server.max_json_body_bytes == cap
        body = Body([b"x"])
        reply = await s.pipeline.serve(CHAT, bearer(s) | {"content-length": str(cap + 1)}, body)
        assert reply.status == 413 and body.pulled == 0
        error = json.loads(reply.body)["error"]
        assert (error["code"], error["details"]) == ("request_too_large", {"max_body_bytes": cap})
        at_cap = await s.client.post(CHAT.path, content=_padded(cap), headers=bearer(s))
        assert at_cap.status_code == 200
        over = await s.client.post(CHAT.path, content=_padded(cap + 1), headers=bearer(s))
        assert over.status_code == 413


# T-DOS-03
@async_test
async def test_max_json_body_bytes_raises_the_json_cap_and_the_gate_with_it(
    tmp_path: Path,
) -> None:
    """An operator can raise the JSON cap; the gate's memory grows to one such body's charge."""
    raised = 8 * MIB  # 448 MiB of gate, past the 384 MiB default
    assert raised * intake.JSON_AMPLIFICATION > intake.DEFAULT_MEMORY_BYTES
    async with open_stack(tmp_path, max_json_body=raised) as s:
        above_default = _padded(DEFAULT_MAX_JSON_BODY_BYTES + MIB)
        reply = await s.client.post(CHAT.path, content=above_default, headers=bearer(s))
        assert reply.status_code == 200
        gate = max(intake.DEFAULT_MEMORY_BYTES, raised * intake.JSON_AMPLIFICATION)
        assert s.pipeline.gate.memory_bytes == gate
        assert s.pipeline.gate.buffered_bytes == 0


def test_sr_01_default_gate_memory_stays_under_the_reference_container_limit() -> None:
    """SR-01: the default gate fits a 512 MiB container."""
    assert intake.DEFAULT_MEMORY_BYTES <= 400 * MIB < 512 * MIB


@pytest.mark.slow
@async_test
async def test_sr_01_parallel_amplifying_json_bodies_stay_under_the_gate_budget(
    tmp_path: Path,
) -> None:
    """SR-01: eight near-cap JSON bodies parsed at once stay under the gate's memory budget.

    The bodies are the costliest shape measured (lists 95 deep in a tool's parameters, about 50
    times their size before the send), each from its own key so the per-key share does not refuse
    them first: what bounds the burst is the gate's charge per JSON byte.
    """
    async with open_stack(tmp_path) as s:
        body = _nested_tool_lists(s.settings.config.server.max_json_body_bytes - 1024)
        secrets = [s.secret]
        for n in range(7):
            made = await s.keys.create_key(KeySpec(s.scope.id, f"k{n}"), actor="t", now=NOW_MS)
            secrets.append(made.secret)
        budget = s.pipeline.gate.memory_bytes
        tracemalloc.start()
        tracemalloc.reset_peak()
        try:
            responses = await asyncio.gather(
                *[s.client.post(CHAT.path, content=body, headers=auth(k)) for k in secrets]
            )
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert peak < budget
        admitted = budget // (len(body) * intake.JSON_AMPLIFICATION)
        assert 0 < admitted < len(secrets)  # the gate, not the keys, is what refuses some
        statuses = [r.status_code for r in responses]
        assert statuses.count(429) == len(secrets) - admitted, statuses
        assert 200 in statuses and 413 not in statuses, statuses


def _nested_tool_lists(size: int) -> bytes:
    """A chat request of about `size` bytes whose tool parameters are lists 95 levels deep."""
    head = (
        b'{"model":"alpha","max_tokens":10,"messages":[{"role":"user","content":"hi"}],'
        b'"tools":[{"type":"function","function":{"name":"f","parameters":['
    )
    unit, tail = b"[" * 95 + b"]" * 95, b"]}}]}"
    body = head + b",".join([unit] * ((size - len(head) - len(tail)) // (len(unit) + 1))) + tail
    assert size - len(unit) - 1 <= len(body) <= size
    return body


def test_nf_01_an_honest_request_is_not_charged_the_worst_case_before_its_bytes_arrive() -> None:
    """NF-01: a body is charged as it arrives, not at the cap up front."""
    gate = intake.Gate(8, 4 * MIB, 384 * MIB)
    slot = gate.enter(None, max_body=4 * MIB, copies=intake.JSON_AMPLIFICATION, owner="k")
    assert isinstance(slot, intake.Slot)
    assert gate.buffered_bytes == 0  # nothing buffered yet, nothing charged (was 4 MiB x 32)
    assert slot.grow(1 * MIB) is None
    assert gate.buffered_bytes == MIB * intake.JSON_AMPLIFICATION
    slot.release()
    assert gate.buffered_bytes == 0 and gate.in_flight == 0


def test_nf_01_one_key_cannot_take_more_than_its_share_of_the_gate() -> None:
    """NF-01: a second upload of one key past its quarter is refused; other keys are untouched."""
    gate = intake.Gate(8, 4 * MIB, 384 * MIB)
    a = gate.enter(None, max_body=4 * MIB, copies=32, owner="a")
    b = gate.enter(None, max_body=4 * MIB, copies=32, owner="a")
    other = gate.enter(None, max_body=4 * MIB, copies=32, owner="b")
    assert isinstance(a, intake.Slot) and isinstance(b, intake.Slot)
    assert isinstance(other, intake.Slot)
    assert a.grow(3 * MIB) is None  # 96 MiB: the key's quarter
    refusal = b.grow(MIB)  # a second upload of the same key: over its share
    assert refusal is not None and refusal.code is ErrorCode.RATE_LIMITED
    assert other.grow(3 * MIB) is None  # another key is untouched
    assert gate.buffered_bytes == 2 * 96 * MIB


def test_nf_01_a_key_can_always_have_one_maximal_request() -> None:
    """NF-01: the share never refuses a key's only request, even one larger than the share."""
    gate = intake.Gate(8, 4 * MIB, 384 * MIB)
    slot = gate.enter(4 * MIB, max_body=4 * MIB, copies=32, owner="a")  # 128 MiB > a quarter
    assert isinstance(slot, intake.Slot)


@async_test
async def test_nf_01_three_chunked_json_uploads_no_longer_fill_the_gate(tmp_path: Path) -> None:
    """NF-01: three stalled chunked uploads are charged only their bytes; another key gets in."""
    async with open_stack(tmp_path, max_concurrent=16) as s:
        other = await second_key(s)
        bodies = [Body([b"{"], stall=True) for _ in range(3)]
        calls = [asyncio.ensure_future(s.pipeline.serve(CHAT, auth(s.secret), b)) for b in bodies]
        for call, body in zip(calls, bodies, strict=True):
            await read_or_refused(call, body)
        assert s.pipeline.gate.buffered_bytes < MIB  # the old charge was 3 x 128 MiB
        ok = await s.post("/v1/chat/completions", {
            "model": "alpha", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}],
        }, key=other)  # fmt: skip
        assert ok.status_code == 200
        for call in calls:
            call.cancel()
        await asyncio.gather(*calls, return_exceptions=True)
