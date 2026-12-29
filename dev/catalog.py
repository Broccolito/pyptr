"""Build src/pyptr/data/models.json.gz from gptr's catalogue, which derives from models.dev (MIT).

    python dev/catalog.py ../gptr/inst/extdata/models.json.gz

Shape: {source, generated, aliases: {name: ref}, models: {provider: {id: row}}}. A row holds the ModelInfo
fields that differ from their defaults (unknown limits are left out) and the facts adapters need:
  prices      [[from, above, input, output, cache_read, cache_write], ...], USD per million tokens; `from` is an
              ISO date or "", `above` the prompt size in tokens the row starts at
  levels      thinking levels the model takes       effort   true when it takes them by name
  budget      {min, max} of a thinking token budget  structured, temperature   true when accepted
  cache_min   smallest cacheable prompt              caps     reviewed exceptions
  decision    limits of a local decision model       owner    who made it
"""

from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path
from typing import Any

OUT = Path(__file__).parents[1] / "src/pyptr/data/models.json.gz"
SKIP = {"lmstudio"}  # the local server lists what it has


def price(p: dict[str, Any]) -> list[Any]:
    above = 0 if p["tier"] == "default" else int(p["tier"].removeprefix(">").removesuffix("k")) * 1000
    start = "" if p["from"] == "2000-01-01" else p["from"]
    return [start, above, p["input"], p["output"], p.get("cache_read"), p.get("cache_write_5m")]


def row(m: dict[str, Any]) -> dict[str, Any]:
    decision = m.get("type") == "classifier"
    out = {
        "name": m["name"],
        "kind": "decision" if decision else None,
        "context_window": m.get("context"),
        "max_output": m.get("max_output"),
        "images": "image" in m["input"],
        "thinking": m["reasoning"],
        "prices": [price(p) for p in m.get("prices") or []],
        "levels": m["thinking_levels"] if m["reasoning"] else None,
        "effort": m.get("thinking_effort") if m["reasoning"] else None,
        "budget": m.get("thinking_budget"),
        "structured": m.get("structured_output"),
        "temperature": m.get("temperature"),
        "cache_min": m.get("cache_min"),
        "caps": m.get("capabilities"),
        "decision": m.get("decision"),
        "owner": m.get("owner"),
    }
    out = {k: v for k, v in out.items() if v not in (None, False, [], {}, 0)}
    if m["provider"] == "ollama":
        out |= {"local": True, "prices": [["", 0, 0, 0, 0, 0]]}
    return out | {"tools": False} if decision or not m["tool_call"] else out


def newest(models: list[dict[str, Any]], alias: dict[str, str]) -> str:
    """The alias target: newest release of the family, active before preview, then the shortest id."""
    if "ref" in alias:
        return alias["ref"]
    family = [m for m in models if m["provider"] == alias["provider"] and m.get("family") == alias["family"]]
    family.sort(key=lambda m: len(m["id"]))
    best = max(family, key=lambda m: (m["status"] == "active", m["release_date"]))
    return f"{best['provider']}/{best['id']}"


def main(source: str) -> None:
    data = json.loads(gzip.decompress(Path(source).read_bytes()))
    kept = [m for m in data["models"] if m["provider"] not in SKIP and m["status"] != "deprecated"]
    models: dict[str, dict[str, Any]] = {}
    for m in kept:
        models.setdefault(m["provider"], {})[m["id"]] = row(m)
    aliases = {
        name: newest(kept, alias) for name, alias in data["aliases"].items() if name not in ("claude_code", "codex")
    }
    catalog = {"source": data["source"], "generated": data["generated"], "aliases": aliases, "models": models}
    text = json.dumps(catalog, separators=(",", ":"), ensure_ascii=False)
    OUT.write_bytes(gzip.compress(text.encode(), 9, mtime=0))
    print(f"{len(kept)} models, {OUT.stat().st_size} bytes, aliases {aliases}")


if __name__ == "__main__":
    main(sys.argv[1])
