"""Tab completes only after a trigger, never in plain words."""

from __future__ import annotations

import re
import rlcompleter
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path

from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document

WORD = re.compile(r"""[^\s"'`><=%;,|&{()}\[\]!]*\Z""")


def triggered(text: str) -> tuple[str, str] | None:
    """The trigger (`/`, `@`, `$` or `!`) and the word it applies to, or None in plain text."""
    word = WORD.search(text)[0]  # type: ignore[index]  # matches any text
    if text.lstrip().startswith("!"):
        return "!", word
    if text.startswith("/") and " " not in text:
        return "/", text[1:]
    return (word[0], word[1:]) if word[:1] in ("@", "$") and word else None


class TriggerCompleter(Completer):
    def __init__(self, ns: Mapping[str, object], commands: Callable[[], Iterable[str]],
                 skills: Callable[[], Iterable[str]]) -> None:
        self.ns, self.commands, self.skills = ns, commands, skills

    def get_completions(self, document: Document, event: CompleteEvent) -> Iterator[Completion]:
        if (found := triggered(document.text_before_cursor)) is None:
            return
        kind, word = found
        options: dict[str, Callable[[], Iterable[str]]] = {
            "/": self.commands, "$": self.skills, "!": lambda: self._python(word),
            "@": lambda: [*self._python(word), *self._files(word)]}
        for option in dict.fromkeys(options[kind]()):
            if option.startswith(word) and option.isprintable():
                yield Completion(option, start_position=-len(word))

    def _python(self, word: str) -> list[str]:
        ns = dict(self.ns)  # a copy: the agent may change it meanwhile
        find = rlcompleter.Completer(ns)
        names = find.attr_matches(word) if "." in word else [n for n in ns if n.startswith(word)]
        return sorted(n.rstrip("()") for n in names if "_" not in (word[:1], n[:1]) or word[:1] == n[:1])

    def _files(self, word: str) -> list[str]:
        folder, _, name = word.rpartition("/")
        try:
            found = sorted(Path(folder + "/" if folder or word[:1] == "/" else ".").expanduser().iterdir())
        except OSError:
            return []
        head = word[: len(word) - len(name)]
        return [head + p.name + "/" * p.is_dir() for p in found if p.name[:1] != "." or name[:1] == "."]
