"""The shipped model catalogue (`data/models.json.gz`, built by `dev/catalog.py`). Read on first use."""

from __future__ import annotations

import gzip
import json
from collections.abc import Iterator
from dataclasses import fields
from datetime import date
from functools import cache
from pathlib import Path
from typing import Any

from .._errors import ConfigError
from .._types import ModelInfo

LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
_FIELDS = frozenset(f.name for f in fields(ModelInfo))


@cache
def _data() -> dict[str, Any]:
    return json.loads(gzip.decompress((Path(__file__).parents[1] / "data/models.json.gz").read_bytes()))


@cache
def _index(provider: str) -> dict[str, str]:
    """Normalised model id to model id."""
    return {norm(id): id for id in _data()["models"].get(provider, {})}


def norm(id: str) -> str:
    """`Claude_Sonnet.5.5` and `claude-sonnet-5-5` are the same id."""
    return id.lower().replace(".", "-").replace("_", "-")


def aliases() -> dict[str, str]:
    """Short names to refs: `sonnet` is `anthropic/claude-sonnet-5-5`."""
    return _data()["aliases"]


def find(provider: str, id: str) -> ModelInfo | None:
    """The catalogue entry of a model, whatever its case and punctuation."""
    known = _index(provider).get(norm(id))
    return None if known is None else _info(provider, known)


def listing(provider: str) -> Iterator[ModelInfo]:
    """Every catalogue model of one provider."""
    return (_info(provider, id) for id in _data()["models"].get(provider, {}))


def facts(model: ModelInfo) -> dict[str, Any]:
    """What the catalogue knows beyond ModelInfo; keys are described in `dev/catalog.py`. {} when unlisted."""
    return _data()["models"].get(model.provider, {}).get(model.id, {})


def rates(model: ModelInfo, prompt: int = 0) -> tuple[float | None, ...]:
    """USD per million tokens for a prompt of that size: input, output, cache read, cache write.

    The prices on `model` win over the catalogue's, so a declared price is never replaced.
    """
    own = (model.price_in, model.price_out, model.price_cache_read, model.price_cache_write)
    prices = facts(model).get("prices", [])
    return _row(prices, prompt) if own == _row(prices, 0) else own


def _row(prices: list[list[Any]], prompt: int) -> tuple[float | None, ...]:
    today = date.today().isoformat()
    rows = [p for p in prices if p[0] <= today and p[1] < max(prompt, 1)]
    return tuple(max(rows, key=lambda p: (p[0], p[1]))[2:]) if rows else (None,) * 4


def level(model: ModelInfo, wanted: str | None) -> str | None:
    """The thinking level to send: the wanted one if the model takes it, else the next higher, else the next lower.

    None sends nothing: no level was asked for, or the model does not think.
    """
    if wanted is not None and wanted not in LEVELS:
        raise ConfigError(f"Unknown thinking level {wanted!r}.", hint=f"Use one of {', '.join(LEVELS)}.")
    listed = facts(model)
    known = listed.get("levels")
    if listed and known is None and not model.thinking:
        return None
    if wanted is None or known is None or wanted in known:
        return wanted
    rank = LEVELS.index(wanted)
    higher = [x for x in LEVELS[rank:] if x in known]
    return higher[0] if higher else [x for x in LEVELS[:rank] if x in known][-1]


def _info(provider: str, id: str) -> ModelInfo:
    row = _data()["models"][provider][id]
    info = ModelInfo(provider, id, **{k: v for k, v in row.items() if k in _FIELDS})
    info.price_in, info.price_out, info.price_cache_read, info.price_cache_write = _row(row.get("prices", []), 0)
    return info
