"""Typical code of a person, for mypy alone: a name of pyptr that falls back to Any makes an unused ignore, an error."""

from __future__ import annotations

from collections.abc import Iterator

import pyptr
from pyptr import Delta, ModelInfo, Provider, Request, Session, peter


@pyptr.tool
def count(word: str) -> int:
    """Count the letters."""
    return len(word)


@pyptr.tool(readonly=True)
def weigh(word: str) -> int:
    """Weigh the word."""
    return len(word)


class Lab:
    name = "lab"

    def models(self) -> int:
        return 0

    def stream(self, request: Request) -> Iterator[Delta]:
        yield from ()


def use(models: list[ModelInfo]) -> None:
    session: Session = peter("Count the mice", model=models[0].ref)
    _ = session.txet  # type: ignore[attr-defined]
    _ = pyptr.nosuchname  # type: ignore[attr-defined]
    pyptr.sessions(projekt=False)  # type: ignore[call-arg]
    wrong: Provider = Lab()  # type: ignore[assignment]
    weigh(3)  # type: ignore[arg-type]
    peter("x", mode="atuo")  # type: ignore[arg-type]
    print(wrong, count("mouse") + 1)
    pyptr.describe(3, budgt=3)  # type: ignore[call-arg]
    pyptr.describer(3)  # type: ignore[arg-type]
    pyptr.preimage(3, 4)  # type: ignore[call-arg]
