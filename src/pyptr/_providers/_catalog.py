"""The model catalog: `data/models.json.gz`, built by `dev/catalog.py`, or a newer one from `pyptr.models(refresh=True)`.

It is read on first use. Shape: {source, generated, families, reviewed, aliases: {name: ref}, models: {provider:
{id: row}}}. A row holds the ModelInfo fields that differ from their defaults (unknown limits are left out) and the
facts adapters need:

    prices      [[from, above, input, output, cache_read, cache_write], ...], USD per million tokens; `from` is an
                ISO date or "", `above` the prompt size in tokens the row starts at
    levels      thinking levels the model takes        effort   true when it takes them by name
    budget      {min, max} of a thinking token budget  structured   true when it takes a JSON Schema for its answer
    mid_system  true when it takes system messages inside the conversation
    decision    limits of a local decision model       owner    who made it

`reviewed` rows are added to those of models.dev or stand alone; `families` maps an alias to a provider and a family,
or to a model.
"""

from __future__ import annotations

import gzip
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field, fields, replace
from datetime import date
from functools import cache
from pathlib import Path
from typing import Any

from .. import _config
from .._errors import ConfigError, ProviderError
from .._types import ModelInfo

LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
SOURCE = "https://models.dev/api.json"
LISTED = {  # provider to its name at models.dev
    "together": "togetherai",
    "fireworks": "fireworks-ai",
    "bedrock": "amazon-bedrock",
    **{name: name for name in ("anthropic", "openai", "google", "deepseek", "mistral", "xai", "groq", "cerebras")},
    **{name: name for name in ("openrouter", "azure")},
}
UNSERVED = {  # models of models.dev that the wire format of their provider cannot reach
    "google": re.compile(r"deep-research|-live-"),  # not served by generateContent
    "bedrock": re.compile(r"google\.gemma-4|xai\.grok-4\.3$"),  # not served by Converse
}
FACTS = frozenset(("levels", "effort", "budget", "structured", "owner", "prices"))  # what a person may declare
_FIELDS = frozenset(f.name for f in fields(ModelInfo))
_NUMBERS = _FIELDS & {"context_window", "max_output"} | {name for name in _FIELDS if name.startswith("price_")}
_SHIPPED = Path(__file__).parents[1] / "data/models.json.gz"


@dataclass(slots=True)
class OwnModel(ModelInfo):
    """A model with facts that a person declared, or that the same model of another provider lends."""

    facts: dict[str, Any] = field(default_factory=dict)


def _read(path: Path) -> dict[str, Any]:
    return json.loads(gzip.decompress(path.read_bytes()))


def _refreshed() -> Path:
    return _config.home() / "cache" / "models.json"


@cache
def _data() -> dict[str, Any]:
    """The catalog in use, with `ids`: provider to normalized model id to model id."""
    data = _newest()
    return data | {"ids": {name: {norm(id): id for id in rows} for name, rows in data["models"].items()}}


def _newest() -> dict[str, Any]:
    shipped = _read(_SHIPPED)
    try:
        newer = json.loads(_refreshed().read_text("utf-8"))
        same = all(newer[key] == shipped[key] for key in ("families", "reviewed"))  # else another pyptr made it
        if same and newer["generated"] >= shipped["generated"] and newer["models"].keys() >= shipped["models"].keys():
            return newer | {"aliases": shipped["aliases"] | newer["aliases"]}
    except (OSError, ValueError, LookupError, TypeError, AttributeError):  # none, or a damaged file
        pass
    return shipped


def refresh() -> None:
    """Fetch the list of models.dev and use it from now on, in this and in later processes.

    Raises:
        ProviderError: The list cannot be had. The present one stays in use.
    """
    from ._http import send

    shipped = _read(_SHIPPED)
    try:
        made = convert(send("GET", SOURCE, timeout=60).json(), shipped["families"], shipped["reviewed"])
        _config.write_file(_refreshed(), _dumps(made))
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError):
        raise ProviderError(f"{SOURCE} did not answer with a list of models. The present one stays in use.") from None
    _data.cache_clear()


def packed(data: dict[str, Any]) -> bytes:
    """The catalog as the shipped file holds it."""
    return gzip.compress(_dumps(data).encode(), 9, mtime=0)


def _dumps(data: dict[str, Any]) -> str:
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


def convert(listed: dict[str, Any], families: dict[str, Any], reviewed: dict[str, Any]) -> dict[str, Any]:
    """The catalog made of the list of models.dev and the reviewed rows."""
    models: dict[str, dict[str, Any]] = {}
    released: dict[tuple[str, str], list[tuple[bool, str, int, str]]] = {}
    for provider, name in LISTED.items():
        rows = {id: row for id, m in sorted(listed[name]["models"].items()) if (row := _converted(m))}
        if unserved := UNSERVED.get(provider):
            rows = {id: row for id, row in rows.items() if not unserved.search(id)}
        if not rows:
            raise ValueError(provider)
        models[provider] = rows
        for id in rows:
            m = listed[name]["models"][id]
            release = not m.get("status"), str(m.get("release_date") or ""), -len(id), id
            released.setdefault((provider, str(m.get("family"))), []).append(release)
    for provider, rows in reviewed.items():
        known = models.setdefault(provider, {})
        for id, row in rows.items():
            if id in known or "name" in row:
                known[id] = known.get(id, {}) | row
    aliases = {}
    for alias, (provider, family) in families.items():
        found = released.get((provider, family), [])
        # a variant (`gpt-6.2-sol-healthcare` beside `gpt-6.2-sol`) is never what a short name means
        ids = tuple(f"{id}-" for *_, id in found)
        plain = [one for one in found if not any(one[-1].startswith(id) and one[-1][len(id)].isalpha() for id in ids)]
        id = max(plain)[-1] if plain else family
        if id in models[provider]:
            aliases[alias] = f"{provider}/{id}"
    today = date.today().isoformat()
    kept = {"families": families, "reviewed": reviewed}
    return {"source": "models.dev (MIT)", "generated": today, **kept, "aliases": aliases, "models": models}


def _converted(m: dict[str, Any]) -> dict[str, Any] | None:
    """The row of a model of models.dev, None for one that is gone or cannot run an agent."""
    takes = m.get("modalities") or {}
    if not m.get("tool_call") or m.get("status") == "deprecated" or "text" not in takes.get("output", ()):
        return None
    options = {option["type"]: option for option in m.get("reasoning_options") or ()}
    levels, efforts = None, (options.get("effort") or {}).get("values", ())
    named = [level for level in LEVELS if level in efforts]
    if m.get("reasoning"):
        levels = ["off"] * ("none" in efforts or "toggle" in options) + named if named else list(LEVELS[:5])
    limits = options.get("budget_tokens") or {}
    cost, limit = m.get("cost") or {}, m.get("limit") or {}
    above = [(tier["tier"]["size"], tier) for tier in cost.get("tiers") or () if tier["tier"]["type"] == "context"]
    if not above and "context_over_200k" in cost:
        above = [(200_000, cost["context_over_200k"])]
    row = {
        "name": m["name"],
        "context_window": limit.get("context"),
        "max_output": limit.get("output"),
        "images": "image" in takes.get("input", ()),
        "thinking": bool(m.get("reasoning")),
        "prices": [
            ["", size, *(p.get(key) for key in ("input", "output", "cache_read", "cache_write"))]
            for size, p in [(0, cost), *above]
            if p.get("input") is not None
        ],
        "levels": levels,
        "effort": bool(levels and named),
        "budget": {key: limits[key] for key in ("min", "max") if type(limits.get(key)) is int},
        "structured": bool(m.get("structured_output")),
        "owner": str(m.get("canonical_model_id") or "").partition("/")[0],
    }
    return {key: value for key, value in row.items() if value}


def norm(id: str) -> str:
    """`Claude_Sonnet.5.5` and `claude-sonnet-5-5` are the same id."""
    return id.lower().replace(".", "-").replace("_", "-")


def aliases() -> dict[str, str]:
    """Short names to refs: `sonnet` is `anthropic/claude-sonnet-5-5`."""
    return _data()["aliases"]


def find(provider: str, id: str) -> ModelInfo | None:
    """The catalog entry of a model, whatever its case and punctuation."""
    data = _data()
    known = data["ids"].get(provider, {}).get(norm(id))
    return None if known is None else _info(provider, known, data["models"][provider][known])


def listing(provider: str) -> Iterator[ModelInfo]:
    """Every catalog model of one provider."""
    return (_info(provider, id, row) for id, row in _data()["models"].get(provider, {}).items())


def facts(model: ModelInfo) -> dict[str, Any]:
    """What is known of a model beyond ModelInfo, as the text at the top of this file says. {} when unlisted."""
    if isinstance(model, OwnModel):
        return model.facts
    return _data()["models"].get(model.provider, {}).get(model.id, {})


def lent(provider: str, lender: str, id: str) -> ModelInfo | None:
    """The entry of another provider's model, for one's own address of the same API. Its prices there are unknown."""
    found = find(lender, id)
    if found is None or provider == lender:
        return found
    free = dict.fromkeys(("price_in", "price_out", "price_cache_read", "price_cache_write"))
    return _with(found, facts(found), provider=provider, id=id, **free)


def _with(model: ModelInfo, facts: dict[str, Any], **changes: Any) -> OwnModel:
    return OwnModel(**{name: getattr(model, name) for name in _FIELDS} | changes, facts=facts)


def declared(model: ModelInfo, told: dict[str, Any]) -> ModelInfo:
    """A model with what a person says about it: fields of ModelInfo, and `FACTS`.

    Raises:
        ValueError: A name or a value is not usable. The message says which.
    """
    if wrong := told.keys() - _FIELDS - FACTS:
        raise ValueError(f"unknown {', '.join(sorted(map(repr, wrong)))}")
    if wrong := {name for name in _NUMBERS & told.keys() if told[name] is not None and not _number(told[name])}:
        raise ValueError(f"`{min(wrong)}` is a number")
    more = {name: told[name] for name in FACTS & told.keys()}
    levels, prices, budget = more.get("levels", []), more.get("prices", []), more.get("budget", {})
    if not isinstance(levels, list) or set(levels) - set(LEVELS):
        raise ValueError(f"`levels` holds some of {', '.join(LEVELS)}")
    if not isinstance(budget, dict) or budget.keys() - {"min", "max"} or not all(map(_number, budget.values())):
        raise ValueError('`budget` is {"min": tokens, "max": tokens}')
    if not isinstance(prices, list) or not all(map(_is_price, prices)):
        raise ValueError("a row of `prices` is [from, above, input, output, cache read, cache write]")
    model = replace(model, **{name: value for name, value in told.items() if name in _FIELDS})
    if more:
        if levels:
            more.setdefault("effort", "budget" not in more)
        if "levels" in more or budget:
            model.thinking = bool(told.get("thinking", levels or budget))
        if prices:
            model.price_in, model.price_out, model.price_cache_read, model.price_cache_write = _row(prices, 0)
        model = _with(model, facts(model) | more)
    return model


def _number(x: Any) -> bool:
    return type(x) in (int, float)


def _is_price(row: Any) -> bool:
    return (
        isinstance(row, list)
        and len(row) == 6
        and isinstance(row[0], str)
        and _number(row[1])
        and all(price is None or _number(price) for price in row[2:])
    )


def rates(model: ModelInfo, prompt: int = 0) -> tuple[float | None, ...]:
    """USD per million tokens for a prompt of that size: input, output, cache read, cache write.

    The prices on `model` win over the catalog's, so a declared price is never replaced.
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
    known = listed.get("levels") or None
    if listed and known is None and not model.thinking:
        return None
    if wanted is None or known is None or wanted in known:
        return wanted
    rank = LEVELS.index(wanted)
    higher = [x for x in LEVELS[rank:] if x in known]
    return higher[0] if higher else [x for x in LEVELS[:rank] if x in known][-1]


def _info(provider: str, id: str, row: dict[str, Any]) -> ModelInfo:
    info = ModelInfo(provider, id, **{k: v for k, v in row.items() if k in _FIELDS})
    info.price_in, info.price_out, info.price_cache_read, info.price_cache_write = _row(row.get("prices", []), 0)
    return info
