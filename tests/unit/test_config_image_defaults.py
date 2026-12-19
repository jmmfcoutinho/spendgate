"""`models.<alias>.image_defaults`: what a size or quality left to the model is sent and held at.

Load checks each value against the route's catalog entry, so a default the hold could not price
stops the start, not each call (M-55, ADR-0065).
"""

from pathlib import Path

import pytest

from spendgate.config import load
from spendgate.core.image_output import ImageOutput, default_problem
from tests.unit.test_config import ENV, failure, write

HEAD = """\
server: {listen: 127.0.0.1:8080, key_pepper: "env:SPENDGATE_KEY_PEPPER"}
ledger: {currency: USD, backend: {kind: sqlite, path: ./l.db}}
providers: {openai: {base_url: "https://api.openai.com/v1", credential: "env:OPENAI_API_KEY"}}
models:
"""


def _route(catalog_id: str, defaults: str) -> str:
    return f"""\
  pictures:
    catalog_id: {catalog_id}
    deployments: [{{provider: openai}}]
    image_defaults: {defaults}
"""


def test_m55_a_routes_image_defaults_load_in_order(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        HEAD + _route("openai/gpt-image-2.6-flare", "{size: 1024x1024, quality: medium}"),
    )
    route = load(path, env=ENV).routes["pictures"]
    assert route.image_defaults == (("size", "1024x1024"), ("quality", "medium"))


def test_m55_a_route_without_image_defaults_has_none(tmp_path: Path) -> None:
    route = (
        "  pictures: {catalog_id: openai/gpt-image-2.6-flare, deployments: [{provider: openai}]}"
    )
    path = write(tmp_path, f"{HEAD}{route}\n")
    assert load(path, env=ENV).routes["pictures"].image_defaults == ()


@pytest.mark.parametrize(
    ("catalog_id", "defaults", "where", "why"),
    [
        ("openai/gpt-image-2.6-flare", "{size: 1000x1000}", "size", "multiples of 16"),
        ("openai/gpt-image-2.6-flare", "{size: 4096x1024}", "size", "at most 3840"),
        ("openai/gpt-image-2.6-flare", "{size: auto}", "size", "not auto"),
        ("openai/gpt-image-2.6-flare", "{quality: auto}", "quality", "not auto"),
        ("openai/gpt-image-2.6-flare", "{quality: best}", "quality", "must be auto or one of"),
        ("openai/gpt-image-2", "{quality: max}", "quality", "no image output price"),
        ("openai/gpt-5.5", "{size: 1024x1024}", "size", "needs a catalog entry of mode image"),
    ],
)
def test_m55_an_image_default_the_entry_cannot_hold_stops_the_start(
    tmp_path: Path, catalog_id: str, defaults: str, where: str, why: str
) -> None:
    message = failure(write(tmp_path, HEAD + _route(catalog_id, defaults)))
    assert f"models.pictures.image_defaults.{where}" in message
    assert why in message


def test_m55_image_defaults_name_size_quality_or_both(tmp_path: Path) -> None:
    message = failure(write(tmp_path, HEAD + _route("openai/gpt-image-2.6-flare", "{}")))
    assert "give size, quality or both" in message


def test_m55_default_problem_accepts_what_the_entry_holds() -> None:
    spec = ImageOutput(patches={"low": 16, "medium": 48, "high": 96})
    assert default_problem(spec, "size", "1536x1024") is None
    assert default_problem(spec, "quality", "medium") is None
    assert default_problem(None, "quality", "medium") is not None
