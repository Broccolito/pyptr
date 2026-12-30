"""Build src/pyptr/data/models.json.gz from the list of models.dev (MIT) and the reviewed facts below.

    uv run python dev/catalog.py            fetch https://models.dev/api.json
    uv run python dev/catalog.py api.json   use a copy

`pyptr.models(refresh=True)` does the same on the person's computer, with the reviewed facts of the shipped file.
"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

from pyptr._providers import _catalog

OUT = Path(__file__).parents[1] / "src/pyptr/data/models.json.gz"
# a short name to a provider and the family whose newest release it means, or to one model
FAMILIES = {
    "sonnet": ["anthropic", "claude-sonnet"],
    "opus": ["anthropic", "claude-opus"],
    "haiku": ["anthropic", "claude-haiku"],
    "gemini": ["google", "gemini"],
    "flash": ["google", "gemini-flash"],
    "gpt": ["openai", "gpt-sol"],
    "jev": ["typesafe", "jev-latest"],
}
# platform.claude.com/docs/en/build-with-claude/mid-conversation-system-messages, read 2026-12-29
MID_SYSTEM = (
    *("claude-fable-5-2", "claude-fable-5-1", "claude-fable-5", "claude-opus-5-6", "claude-opus-5-5", "claude-opus-5"),
    *("claude-opus-4-8", "claude-sonnet-5-6", "claude-sonnet-5-5", "claude-haiku-5-5"),
)
DECISION: dict[str, Any] = {"kind": "decision", "tools": False}
JEV: dict[str, Any] = {**DECISION, "context_window": 64000, "prices": [["", 0, 0.042, 0, 0, None]]}
CLEF: dict[str, Any] = {
    **DECISION,
    "images": True,
    "decision": {"max_options": 26},
    "local": True,
    "prices": [["", 0, 0, 0, 0, 0]],
}
REVIEWED: dict[str, dict[str, dict[str, Any]]] = {
    "anthropic": {
        **{id: {"mid_system": True} for id in MID_SYSTEM},
        "claude-mythos-5-2": {
            "name": "Claude Mythos 5.2",
            "context_window": 1000000,
            "max_output": 128000,
            "images": True,
            "thinking": True,
            "prices": [["", 0, 8, 40, 0.2, 10]],
            "levels": ["low", "medium", "high", "xhigh", "max"],
            "effort": True,
            "mid_system": True,
            "structured": True,
            "owner": "anthropic",
        },
    },
    # the lower price ends with the year
    "google": {
        "gemini-3.8-flash": {"prices": [["", 0, 0.75, 3.75, 0.075, None], ["2027-01-01", 0, 1.5, 7.5, 0.15, None]]},
        # writes to the cache are billed from that day
        "gemini-4-carbon": {"prices": [["", 0, 4, 20, 0.2, None], ["2027-01-12", 0, 4, 20, 0.2, 5]]},
        "gemini-4-hydrogen": {"prices": [["", 0, 1.5, 7.5, 0.075, None], ["2027-01-12", 0, 1.5, 7.5, 0.075, 1.875]]},
        "gemini-4-neon": {"prices": [["", 0, 3, 15, 0.15, None], ["2027-01-12", 0, 3, 15, 0.15, 3.75]]},
        **{id: {"levels": ["minimal", "high"]} for id in ("gemma-4-31b-it", "gemma-4-26b-a4b-it")},
    },
    "typesafe": {
        "jev-1.13.0": {"name": "Jev 1.13", **DECISION, "context_window": 64000},
        "jev-1.14.0": {"name": "Jev 1.14", **JEV},
        "jev-latest": {"name": "Jev", **JEV},
    },
    "ollama": {"clef": {"name": "Clef", **CLEF}, "clef-flash": {"name": "Clef Flash", **CLEF}},
}


def main(source: str | None = None) -> None:
    if source:
        data = Path(source).read_bytes()
    else:
        request = urllib.request.Request(_catalog.SOURCE, headers={"user-agent": "pyptr"})
        with urllib.request.urlopen(request, timeout=60) as reply:
            data = reply.read()
    made = _catalog.convert(json.loads(data), FAMILIES, REVIEWED)
    OUT.write_bytes(_catalog.packed(made))
    count = sum(map(len, made["models"].values()))
    print(f"{count} models, {OUT.stat().st_size} bytes, aliases {made['aliases']}")


if __name__ == "__main__":
    main(*sys.argv[1:])
