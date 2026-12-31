"""Tab completes only after a trigger, never in plain words."""

from __future__ import annotations

import os
import re
import rlcompleter
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path

from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document

from .grammar import mentions

_WORD = re.compile(r"""[^\s"'`><=%;,|&{()}\[\]!]*\Z""")


def triggered(text: str) -> tuple[str, str] | None:
    """What opens the completion (`/`, `@`, `$`, `peter.`, or `!` for a line of Python) and the word, or None."""
    found = _WORD.search(text)
    word = found[0] if found else ""
    if text.startswith(("!", "```")):
        return "!", word
    if text.startswith("/") and not re.search(r"\s", text):
        return "/", text[1:]
    if word.startswith("peter."):
        return "peter.", word
    return (word[0], word[1:]) if word[:1] in ("@", "$") else None


class TriggerCompleter(Completer):
    """Completes commands, objects and files, skills, members of `peter`, and Python."""

    def __init__(
        self,
        ns: Callable[[], Mapping[str, object]],
        commands: Callable[[], Iterable[str]],
        skills: Callable[[], Iterable[str]],
    ) -> None:
        self.ns, self.commands, self.skills = ns, commands, skills

    def get_completions(self, document: Document, event: CompleteEvent) -> Iterator[Completion]:
        if (found := triggered(document.text_before_cursor)) is None:
            return
        kind, word = found
        options: dict[str, Callable[[], Iterable[str]]] = {
            "/": self.commands,
            "$": self.skills,
            "@": lambda: [*self._python(word), *_files(word)],
        }
        for option in dict.fromkeys(options.get(kind, lambda: self._python(word))()):
            if option.startswith(word) and option.isprintable():
                named = kind != "@" or mentions(f"@{option}") == [("@", option)]
                yield Completion(option if named else f'"{option}"', start_position=-len(word), display=option)

    def _python(self, word: str) -> list[str]:
        from .._gateway import peter

        ns = {"peter": peter, **self.ns()}  # a copy: the agent may change it meanwhile
        names = rlcompleter.Completer(ns).attr_matches(word) if "." in word else [n for n in ns if n.startswith(word)]
        private = word.rpartition(".")[2][:1] == "_"
        return sorted(n.rstrip("()") for n in names if private or not n.rpartition(".")[2].startswith("_"))


def _files(word: str) -> list[str]:
    folder, _, name = word.rpartition("/")
    try:
        found = sorted(Path(folder + "/" if folder or word[:1] == "/" else ".").expanduser().iterdir())
    except (OSError, RuntimeError):
        return []
    head = word[: len(word) - len(name)]
    return [head + p.name + "/" * os.path.isdir(p) for p in found if p.name[:1] != "." or name[:1] == "."]
