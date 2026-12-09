"""Route keys may hold `/`, so a LiteLLM name routes as it is sent (ADR-0057, #188).

A name is looked up as a route key before it is looked up as a catalog id, so a key that is the
catalog id of another route is refused at start: it would take that id's callers to another price.
"""

from pathlib import Path

import pytest

from spendgate.config import load
from tests.unit.test_config import ENV, failure, write

HEAD = """\
server: {listen: 127.0.0.1:8080, key_pepper: "env:SPENDGATE_KEY_PEPPER"}
ledger: {currency: USD, backend: {kind: sqlite, path: ./l.db}}
providers: {openai: {base_url: "https://litellm.example.test", credential: "env:OPENAI_API_KEY"}}
models:
"""


def test_a_route_key_may_be_a_litellm_name_with_slashes(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        HEAD
        + """\
  anthropic/claude-sonnet-5-5:
    catalog_id: openai/gpt-6-luna
    deployments: [{provider: openai, model: anthropic/claude-sonnet-5-5}]
  ollama/llama-4:8b: {catalog_id: openai/gpt-6-luna, deployments: [{provider: openai}]}
""",
    )
    routes = load(path, env=ENV).routes
    route = routes["anthropic/claude-sonnet-5-5"]
    assert route.catalog_id == "openai/gpt-6-luna"
    assert route.deployments[0].model == "anthropic/claude-sonnet-5-5"
    assert "ollama/llama-4:8b" in routes


@pytest.mark.parametrize("name", ["a//b", "/a", "a/", "a b", "-a/b", "a/.b"])
def test_a_route_key_needs_a_name_in_every_segment(tmp_path: Path, name: str) -> None:
    path = write(
        tmp_path,
        HEAD
        + f'  "{name}": {{catalog_id: openai/gpt-6-luna, deployments: [{{provider: openai}}]}}\n',
    )
    assert f"models.{name}.[key]" in failure(path)


def test_a_route_key_that_is_another_routes_catalog_id_is_refused(
    tmp_path: Path,
) -> None:
    path = write(
        tmp_path,
        HEAD
        + """\
  luna: {catalog_id: openai/gpt-6-luna, deployments: [{provider: openai}]}
  openai/gpt-6-luna: {catalog_id: openai/gpt-5.5, deployments: [{provider: openai}]}
""",
    )
    message = failure(path)
    assert "models.openai/gpt-6-luna: is the catalog id of models.luna" in message


def test_a_route_key_equal_to_its_own_catalog_id_loads(tmp_path: Path) -> None:
    path = write(
        tmp_path,
        HEAD
        + """\
  luna: {catalog_id: openai/gpt-6-luna, deployments: [{provider: openai}]}
  openai/gpt-6-luna: {catalog_id: openai/gpt-6-luna, deployments: [{provider: openai}]}
""",
    )
    assert load(path, env=ENV).routes["openai/gpt-6-luna"].catalog_id == "openai/gpt-6-luna"
