"""`elevenlabs.voices`: the voices callers may name, each with its credit multiplier (ADR-0054)."""

from decimal import Decimal
from pathlib import Path

import pytest

from spendgate.config import ConfigError, check_config, load
from spendgate.config.schema import NO_VOICES
from tests.unit.test_config import ENV

NOW_MS = 1_796_000_000_000  # 2026-11-30, after the bundled ElevenLabs entries took effect
CONFIG = """\
server: {listen: 127.0.0.1:8080, key_pepper: "env:SPENDGATE_KEY_PEPPER"}
ledger: {currency: USD, backend: {kind: sqlite, path: ./l.db}}
models:
  speak:
    catalog_id: elevenlabs/eleven_flash_v2_5
    deployments:
      - {provider: elevenlabs, base_url: "https://api.elevenlabs.io",
         credential: "env:OPENAI_API_KEY"}
"""
VOICE = "sTaNdArDvOiCe1xRaTe0"


def write(tmp_path: Path, voices: str | None) -> Path:
    path = tmp_path / "spendgate.yaml"
    extra = "" if voices is None else f"elevenlabs: {{voices: {{{voices}}}}}\n"
    path.write_text(CONFIG + extra, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("written", "multiplier"),
    [("1", Decimal(1)), ('"2.25"', Decimal("2.25")), ('"100"', Decimal(100)), ("3", Decimal(3))],
)
def test_m47_a_listed_voice_keeps_its_exact_multiplier(
    tmp_path: Path, written: str, multiplier: Decimal
) -> None:
    settings = load(write(tmp_path, f"{VOICE}: {written}"), env=ENV, now_ms=NOW_MS)
    assert settings.config.elevenlabs.voices == {VOICE: multiplier}
    assert settings.override_warnings == ()


@pytest.mark.parametrize(
    "written",
    ['"0.99"', "0", '"0.5"', "2.25", '"101"', "101", '"1.12345"', "true", '"1e2"', '"-1"', '""'],
)
def test_m47_a_multiplier_below_1_above_100_or_inexact_is_refused(
    tmp_path: Path, written: str
) -> None:
    with pytest.raises(ConfigError) as info:
        load(write(tmp_path, f"{VOICE}: {written}"), env=ENV, now_ms=NOW_MS)
    assert f"elevenlabs.voices.{VOICE}" in str(info.value)


@pytest.mark.parametrize("voice", ["short", "has space here", "abc/../defghijkl", "x" * 41])
def test_m47_a_key_that_is_no_voice_id_is_refused(tmp_path: Path, voice: str) -> None:
    with pytest.raises(ConfigError) as info:
        load(write(tmp_path, f'"{voice}": 1'), env=ENV, now_ms=NOW_MS)
    assert "elevenlabs.voices" in str(info.value)


@pytest.mark.parametrize("voices", [None, ""])
def test_m47_no_voice_list_warns_at_start_for_every_elevenlabs_route(
    tmp_path: Path, voices: str | None
) -> None:
    path = write(tmp_path, voices)
    report = check_config(path, env=ENV, now_ms=NOW_MS)
    assert report.ok
    assert report.override_warnings == (f"models.speak: {NO_VOICES}",)
    assert load(path, env=ENV, now_ms=NOW_MS).override_warnings == report.override_warnings
