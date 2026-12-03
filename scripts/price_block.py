"""Checks a generated catalog block before an importer writes it (maintainer scripts; the proxy
never runs it). Price lists are downloaded text: whatever one says, the block must hold the entries
the importer built and nothing else.
"""

import json
from collections.abc import Mapping, Sequence
from typing import Any

import yaml

from spendgate.config.yamlio import load_yaml_bytes

Entry = Mapping[str, Any]  # every field the entry must have, as the catalog reads it


def reads_back(block: str, built: Sequence[Entry]) -> bool:
    """Whether `block` loads to the whole entries in `built`, in order, and to nothing else."""
    if any(line and not line.startswith("  ") for line in block.splitlines()):
        return False  # a top-level key, which would end or replace the list of models
    try:
        doc = load_yaml_bytes(f"models:\n{block}".encode())
        return isinstance(doc, dict) and _text(doc["models"] or []) == _text(built)
    except (yaml.YAMLError, TypeError, ValueError):
        return False


def _text(entries: object) -> str:
    """JSON, so that `1` is not `true` and a bare date is refused."""
    return json.dumps(entries, sort_keys=True)
