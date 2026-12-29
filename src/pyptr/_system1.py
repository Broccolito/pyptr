"""System 1: a typed decision model answers one question about each input, with a probability."""

from __future__ import annotations

import base64
import contextvars
import hashlib
import json
import math
import os
import re
import secrets
import sys
import threading
import time
import warnings
import weakref
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, KeysView, Mapping, ValuesView
from concurrent.futures import FIRST_EXCEPTION, Future, ThreadPoolExecutor, wait
from contextlib import suppress
from copy import copy
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import date, datetime, timedelta
from datetime import time as clock
from decimal import Decimal
from enum import Enum
from functools import partial
from itertools import islice
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any, Literal, get_args, get_origin

from . import _config, _providers
from ._errors import ConfigError, NoAnswerError, ProviderError, ReplayError, SetupError
from ._providers import _catalog, _http
from ._redact import redact
from ._types import Delta, Image, Message, ModelInfo, Provider, Request, Text, Usage
from ._usage import Ledger, price

if TYPE_CHECKING:
    from ._session import Session

MAX_CHOICES, MAX_LEVELS = 255, 10  # Jev's limits; a model's own `max_options` replaces both
OLLAMA = "ollama"
HOPELESS = (401, 402, 404)  # key, credit, model or address: the other inputs would fail the same way
ABOUT_INPUT = (400, 403, 409, 413, 422)  # the server refused this input: another one may pass
GIVE_UP = 20  # so many failures in a row that are not about the input end a batch
PICTURE = re.compile(rb"\x89PNG\r\n\x1a\n|\xff\xd8\xff|RIFF....WEBP", re.S)  # how the images Ollama takes begin
LOGICAL = ("TRUE", "true", "True", "T", "FALSE", "false", "False", "F")


ROWS_TEXT = (
    "Each of the {:,} rows of the table is judged on its own. To judge it as one input, name it in a dict: "
    'peter("...", {{"table": df}}).'
)


# ---------------------------------------------------------------- values


class Decision:
    """One answer of a System 1 model. It is also an int (yes or no), a str (a choice) or a float (a score).

    Attributes:
        prob: The probability of yes, or of the chosen option. For a score, its confidence. None when unknown.
        probs: The probability of every option, by option. Empty when unknown.
        confidence: From 0 to 1, how far the probabilities are from undecided. Not the chance of being right.
        meta: What is known about the call: `ref`, `model`, `question`, `calibrated` (None: unknown), `date`,
            `cached`, `errors`, `requests` and `usage`. All answers of one call share it.

    Examples:
        >>> answer = peter("Is it about a dog?", text, model="jev")
        >>> if answer: print(answer.prob)
    """

    prob: float | None = None
    probs: Mapping[Any, float] = {}
    confidence: float | None = None
    meta: Mapping[str, Any] = {}


class YesNo(Decision, int):
    """Yes (1) or no (0)."""

    def __repr__(self) -> str:
        return f"{bool(self)} (p={_show(self.prob)})"


class Choice(Decision, str):
    """The chosen label. `member` is the Enum member or Literal value it stands for."""

    member: Any = None

    def __repr__(self) -> str:
        return f"{self} (p={_show(self.prob)})"


class Score(Decision, float):
    """The expected level: 0 is the first of `levels`, and it is not rounded."""

    def __repr__(self) -> str:
        return f"{float(self):.2f} (confidence {_show(self.confidence)})"


class NoAnswer(Decision):
    """No usable answer: the request failed, or the confidence is below `min_confidence`. `reason` says which."""

    reason: str = "no reason given"

    def __bool__(self) -> bool:
        raise NoAnswerError(
            f"System 1 gave no usable answer: {self.reason}",
            hint="Test isinstance(answer, pyptr.NoAnswer) first, or give uncertain= a value to use instead.",
        )

    def __repr__(self) -> str:
        return f"no answer (p={_show(self.prob)})"


class Decisions(list[Any]):
    """The answers to one question about several inputs, in their order. A slice keeps the probabilities.

    As a filter of a pandas table, give `answers.to_pandas()` or `answers.to_numpy()`: a list of yes and no would be
    read as column names.

    Attributes:
        meta: What is known about the call, as in `Decision.meta`.
    """

    kind: str = "noul"
    options: list[str] = []
    meta: Mapping[str, Any] = {}

    @property
    def prob(self) -> list[float | None]:
        """The `prob` of every answer."""
        return [answer.prob for answer in self]

    def to_numpy(self) -> Any:
        """The plain values as an array: bool, object (labels) or float. No answer is None, or NaN for scores."""
        import numpy as np

        values = self._values()
        plain = {"noul": bool, "score": float}.get(self.kind, object)
        return np.array(values, dtype=object if None in values and plain is bool else plain)

    def to_pandas(self) -> Any:
        """The plain values as a pandas Series: nullable boolean, categorical or float."""
        import pandas  # noqa: F401  (loads the module _series looks up)

        return _series("pandas", self)

    def _values(self) -> list[Any]:
        plain: Any = {"noul": bool, "choice": str, "score": float}[self.kind]
        return [None if isinstance(answer, NoAnswer) else plain(answer) for answer in self]

    def __array__(self, dtype: Any = None, copy: bool | None = None) -> Any:
        import numpy as np

        values = self.to_numpy()  # without this NumPy would read yes and no as the positions 1 and 0
        if self.kind == "noul" and values.dtype == object and (dtype is None or np.dtype(dtype).kind == "b"):
            pandas = sys.modules.get("pandas")  # both stand-ins refuse to be true or false; None counts as false
            values[[value is None for value in values]] = pandas.NA if pandas else NoAnswer()
        return values if dtype is None else values.astype(dtype)

    def __getitem__(self, at: Any) -> Any:
        got = super().__getitem__(at)
        if isinstance(at, slice):
            got = Decisions(got)
            got.__dict__.update(self.__dict__)
        return got

    def __repr__(self) -> str:
        lines = [repr(answer) for answer in islice(self, 20)]
        if len(self) > 20:
            lines.append(f"... {len(self) - 20:,} more")
        if self.meta:
            sure = "uncalibrated" if self.meta["calibrated"] is False else "calibration unknown"
            lines.append(f"{self.meta['model']}, {sure}, {self.meta['date']}")
        return "\n".join(lines) or "no answers"


def _show(p: float | None) -> str:
    return "unknown" if p is None else f"{p:.2f}"


_kept: dict[int, tuple[Any, Decisions, Any]] = {}  # id of a Series peter() returned -> its copy, answers and index


def prob(x: Any, what: Literal["prob", "confidence", "probs"] = "prob") -> Any:
    """The probabilities of System 1 answers.

    Args:
        x: What `peter()` returned: one answer, several, or a pandas or polars Series. A Series made from it (a
            filtered one, a column of a table) or changed in place does not carry them: filter the probabilities the
            same way.
        what: `prob` (of yes, or of the chosen option), `confidence` (from 0 to 1, how far from undecided), or
            `probs` (of every option).

    Returns:
        For one answer a float, or a dict with `probs`; for several a list of these. For a Series a Series aligned to
        it, or with `probs` a table with one column per option. None or a missing value where unknown.

    Raises:
        ConfigError: `x` carries no probabilities.

    Examples:
        >>> answers = peter("Is this a randomised trial?", papers["abstract"], model="jev")
        >>> papers["p"] = pyptr.prob(answers)
        >>> papers[pyptr.prob(answers, "confidence") < 0.5]
    """
    if what not in ("prob", "confidence", "probs"):
        raise ConfigError(f"what= is prob, confidence or probs, not {what!r}.")
    if isinstance(x, Decision):
        return dict(x.probs) if what == "probs" else getattr(x, what)
    if isinstance(x, Decisions):
        return [prob(answer, what) for answer in x]
    given, answers, index = _kept.get(id(x), (None, Decisions(), None))
    if given is None or not x.equals(given):  # sorted or changed in place, it no longer matches them
        raise ConfigError(
            f"This {type(x).__name__} carries no System 1 probabilities.",
            hint="Pass the answers as peter() returned them, then filter both: p = pyptr.prob(answers); p[answers].",
        )
    library = "pandas" if index is not None else "polars"
    module: Any = sys.modules[library]
    if what == "probs":
        options: list[Any] = answers.options or [False, True]
        columns = {option: [answer.probs.get(option) for answer in answers] for option in options}
        if library == "pandas":
            return module.DataFrame(columns, index, dtype="float64")
        return module.DataFrame({str(name): column for name, column in columns.items()}, strict=False).cast(
            module.Float64
        )
    values = prob(answers, what)
    if library == "pandas":
        return module.Series(values, index, "float64", what)
    return module.Series(what, values, module.Float64)


def _series(library: str, answers: Decisions, index: Any = None) -> Any:
    """The answers as a Series of a loaded library, kept for prob()."""
    module: Any = sys.modules[library]
    values, kind, meta = answers._values(), answers.kind, answers.meta
    made: Any
    if library == "pandas":
        types = {"noul": "boolean", "score": "float64"}
        made = module.Series(values, index, types.get(kind) or module.CategoricalDtype(answers.options), "answer")
        about = {key: meta.get(key) for key in ("ref", "model", "calibrated", "question", "date")}
        about["cached"] = sum(meta.get("cached", ()))
        # by position, as text: a table with other keys cannot be written to parquet
        about["errors"] = {str(i): error for i, error in meta.get("errors", {}).items()}
        made.attrs["pyptr"] = about
    else:
        types = {"noul": module.Boolean, "score": module.Float64}
        made = module.Series("answer", values, types.get(kind) or module.Enum(answers.options))
    _kept[id(made)] = copy(made), answers, made.index if library == "pandas" else None
    weakref.finalize(made, _kept.pop, id(made), None).atexit = False
    return made


# ---------------------------------------------------------------- the question


@dataclass
class _Question:
    wire: dict[str, Any]
    threshold: float = 0.5
    options: list[str] = field(default_factory=list)  # labels or levels
    members: dict[str, Any] = field(default_factory=dict)  # label -> what it stands for

    @property
    def kind(self) -> str:
        return self.wire["type"]

    @property
    def keys(self) -> list[str]:
        """The names of the options in the probabilities of a reply."""
        return self.options if self.kind == "choice" else [str(i) for i in range(len(self.options))]


def _question(
    text: str, *, choices: Any, levels: Any, returns: Any, threshold: float | None, most: int | None
) -> _Question:
    """The question as sent, without the sentence that names the inputs."""
    if not isinstance(text, str) or not text.strip():
        raise ConfigError("A System 1 question is a text.", hint='Example: peter("Is it about a dog?", text)')
    if sum(x is not None for x in (choices, levels, returns)) > 1:
        raise ConfigError("Give one of choices=, levels= and returns=.")
    if returns is not None and returns is not bool:
        if not _is_enum(returns) and get_origin(returns) is not Literal:
            raise ConfigError("For a decision model, returns= is bool, an Enum or a Literal.")
        choices = returns
    if threshold is not None:
        if choices is not None or levels is not None:
            raise ConfigError("threshold= is for yes or no questions.", hint="For the others use min_confidence=.")
        if not _is_number(threshold) or not 0 < threshold < 1:
            raise ConfigError(f"threshold= is a number between 0 and 1, not {threshold!r}.")
    wire: dict[str, Any] = {"type": "noul", "instructions": redact(text)}
    if choices is not None:
        limit = most or MAX_CHOICES
        members, notes = _labels(choices)
        if not 2 <= len(members) <= limit or not all(members):
            raise ConfigError(f"choices= holds 2 to {limit} different labels that are not empty.")
        if taken := [label for label in members if label in LOGICAL]:
            raise ConfigError(
                f"A choice cannot be called {', '.join(taken)}: every label counts as true in an if.",
                hint='Use words such as "yes" and "no", or ask without choices=.',
            )
        wire |= {"type": "choice", "criteria": notes}
        return _Question(wire, options=list(members), members=members)
    if levels is not None:
        limit = most or MAX_LEVELS
        texts = [] if isinstance(levels, str | Mapping) or not isinstance(levels, Iterable) else list(levels)
        fine = all(isinstance(level, str) and level for level in texts) and len(set(texts)) == len(texts)
        if not fine or not 2 <= len(texts) <= limit:
            raise ConfigError(f"levels= is a list of 2 to {limit} different descriptions, from low to high.")
        wire |= {"type": "score", "criteria": [redact(level) for level in texts]}
        return _Question(wire, options=texts)
    return _Question(wire, 0.5 if threshold is None else threshold)


def _is_enum(x: Any) -> bool:
    return isinstance(x, type) and issubclass(x, Enum)


def _label(x: Any) -> str:
    if isinstance(x, Enum):
        return x.value if isinstance(x.value, str) else x.name
    return str(x)


def _labels(choices: Any) -> tuple[dict[str, Any], dict[str, str | None]]:
    """What each label stands for, and its description. A label given twice is an error."""
    if isinstance(choices, str) or not isinstance(choices, Iterable):
        raise ConfigError(f"choices= is a list of labels, not {choices!r}.")
    given = list(get_args(choices) if get_origin(choices) is Literal else choices)
    members = {_label(x): x for x in given}
    if len(members) < len(given):
        raise ConfigError("choices= holds the same label twice.")
    notes = choices if isinstance(choices, Mapping) else {}
    return members, {label: redact(str(notes.get(x) or "")) or None for label, x in members.items()}


def _is_number(x: Any) -> bool:
    return isinstance(x, int | float) and not isinstance(x, bool)


def _given(value: Any, q: _Question) -> Any:
    """A value for an uncertain answer, checked to be of the answer's type."""
    if q.kind == "noul" and type(value).__name__ in ("bool", "bool_", "YesNo"):
        return bool(value)
    if q.kind == "choice" and _label(value) in q.members:
        return _label(value)
    if q.kind == "score" and _is_number(value) and 0 <= value <= len(q.options) - 1:
        return float(value)
    wanted = {"noul": "True or False", "choice": "one of the choices"}.get(q.kind, "a level's number")
    raise ConfigError(f"The value of uncertain= must be {wanted} or None, not {value!r}.")


# ---------------------------------------------------------------- the inputs


def _library(x: Any) -> tuple[str, str] | None:
    """The library and class name of a pandas or polars Series or DataFrame."""
    for library in ("pandas", "polars"):
        module = sys.modules.get(library)
        for name in ("Series", "DataFrame"):
            if module is not None and isinstance(x, getattr(module, name, ())):
                return library, name
    return None


def _elements(x: Any, most: int) -> list[Any] | None:
    """The inputs a value holds, or None when it is one input itself."""
    found = _library(x)
    listed = isinstance(x, list | tuple | range | Iterator | KeysView | ValuesView) and not hasattr(x, "_fields")
    if not listed and found is None and getattr(x, "ndim", 0) != 1:
        return None
    if isinstance(x, Iterator):
        x = list(islice(x, most + 1))
    if len(x) > most:
        raise ConfigError(
            f"One System 1 call takes at most {most:,} inputs.",
            hint="Split them, or raise it: pyptr.config(s1_max_elements=...).",
        )
    if found is None:
        return list(x)
    return _records(x) if found[1] == "DataFrame" else x.to_list()


def _records(table: Any) -> list[dict[str, Any]]:
    """One dict per row of a pandas or polars table."""
    names = [str(name) for name in table.columns]
    if len(set(names)) < len(names):
        twice = Counter(names).most_common(1)[0][0]
        raise ConfigError(f"The table has more than one column named {twice!r}. Rename or drop one.")
    rows = table.itertuples(index=False, name=None) if hasattr(table, "itertuples") else table.iter_rows()
    return [dict(zip(names, row, strict=True)) for row in rows]


def _plain(x: Any, depth: int = 0) -> Any:
    """A value as JSON: small plain data as it is, anything else as its description."""
    if x is None or isinstance(x, NoAnswer) or type(x).__name__ in ("NAType", "NaTType"):
        return None
    if isinstance(x, Enum):
        return _plain(x.value, depth)
    if isinstance(x, str):
        return redact(x)
    if isinstance(x, bool | YesNo):
        return bool(x)
    if isinstance(x, int):
        return int(x)
    if isinstance(x, float):
        return float(x) if math.isfinite(x) else None if math.isnan(x) else str(float(x))
    if isinstance(x, datetime | date | clock):
        return x.isoformat()
    if isinstance(x, Image):
        raise ConfigError("An image is an input of its own.", hint="Give it as one, or a list that holds only images.")
    if isinstance(x, Decimal | timedelta | PurePath):
        return redact(str(x))
    session = sys.modules.get("pyptr._session")
    if session is not None and isinstance(x, session.Session):
        why = f" ({x.reason})" if x.reason else ""
        value = "" if x.value is None else f"\nValue: {type(x.value).__name__}"
        text = f"Status: {x.status}{why}{value}\nAnswer: {x.text or '(no answer yet)'}"
        return redact(text if len(text) <= 2000 else text[:1997] + "...")
    axes, found, most = getattr(x, "ndim", None), _library(x), 100 if depth else 1000
    if axes == 0 and hasattr(x, "item"):  # a NumPy scalar, or a tensor of one number
        if getattr(x.dtype, "kind", None) in ("m", "M"):  # item() would give nanoseconds
            return None if str(x) == "NaT" else str(x)
        item = x.item()
        return str(x) if type(item) is type(x) else _plain(item, depth)
    if found is not None and len(x) <= (50 if found[1] == "DataFrame" else most):
        x = _records(x) if found[1] == "DataFrame" else x.to_list()
    elif axes and hasattr(x, "tolist") and math.prod(x.shape) <= most:
        x = list(x)
    elif is_dataclass(x) and not isinstance(x, type):
        x = {item.name: getattr(x, item.name) for item in fields(x)}
    elif hasattr(x, "_asdict"):
        x = x._asdict()
    if isinstance(x, Mapping | list | tuple) and len(x) <= most and depth < 4:
        if isinstance(x, Mapping):
            return {str(name): _plain(value, depth + 1) for name, value in x.items()}
        return [_plain(value, depth + 1) for value in x]
    from ._describe import describe

    return redact(describe(x))


def _states(data: tuple[Any, ...], named: Mapping[str, Any]) -> tuple[list[dict[str, Any]], bool, Any, list[str]]:
    """The inputs as the model gets them.

    Returns:
        One state per answer; whether the answer is a sequence; the table or Series it is aligned to; the labels.
    """
    inputs = [("input", x) for x in data] + [(re.sub(r"[^A-Za-z0-9_]", "_", name)[:60], x) for name, x in named.items()]
    if not inputs:
        raise ConfigError(
            "A System 1 call needs an input to judge.", hint='Example: peter("Is it about a dog?", text, model="jev")'
        )
    most = _config.get("s1_max_elements")
    times, seen = Counter(name for name, _ in inputs), Counter[str]()
    columns: dict[str, list[Any]] = {}
    split: list[Any] = []
    for name, x in inputs:
        seen[name] += 1
        label = name if times[name] == 1 else f"{name}_{seen[name]}"
        while label in columns:
            label += "_"
        elements = _elements(x, most)
        if elements is not None:
            split.append(x)
        columns[label] = [x] if elements is None else elements
    sizes = {len(column) for column in columns.values()}
    n = max(sizes) if 0 not in sizes else 0
    if sizes - {1, n}:
        raise ConfigError(
            f"The inputs have {', '.join(str(len(c)) for c in columns.values())} elements.",
            hint="Give inputs of one length, or of length 1.",
        )
    tables = [x for x in split if _library(x) and len(x) == n]
    indexes = [x.index for x in tables if hasattr(x, "index")]
    if any(not index.equals(indexes[0]) for index in indexes[1:]):
        raise ConfigError("The inputs have different indexes, so their rows may not belong together. Align them first.")
    ready = {label: [x if isinstance(x, Image) else _plain(x) for x in column] for label, column in columns.items()}
    states = [{label: column[i % len(column)] for label, column in ready.items()} for i in range(n)]
    return states, bool(split), tables[0] if tables else None, list(columns)


def _dumps(x: Any) -> str:
    return json.dumps(x, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


# ---------------------------------------------------------------- replies


def _unit(x: Any) -> float | None:
    """A probability, or None when it is not one."""
    return float(x) if _is_number(x) and 0 <= x <= 1 else None


def _parse(reply: Mapping[str, Any], q: _Question, *, ollama: bool = False) -> dict[str, Any]:
    """The answer in a reply, checked against the question and in the order of its options.

    Ollama rounds to four decimals and always gives probabilities; Jev rounds to two and may leave them out.

    Raises:
        ProviderError: The reply does not answer the question.
    """

    def bad(what: str) -> ProviderError:
        return ProviderError(f"System 1 returned {what}.")

    answers = reply.get("answers")
    if not isinstance(answers, dict) or list(answers) != ["answer"]:
        raise bad("no answer to the question")
    answer = answers["answer"]
    if not isinstance(answer, dict) or answer.get("type") != q.kind:
        raise bad(f"an answer that is not a {q.kind} answer")
    if q.kind == "noul":
        if (yes := _unit(answer.get("noul"))) is None:
            raise bad("an invalid probability")
        return {"type": q.kind, "noul": yes}
    slack = 5e-5 if ollama else 0.005
    given = answer.get("probabilities")
    p: dict[str, float] | None = None
    if given or ollama:
        if not isinstance(given, dict) or set(given) != set(q.keys):
            raise bad("probabilities for other options than those asked")
        p = {key: x for key in q.keys if (x := _unit(given[key])) is not None}
        if len(p) < len(q.keys):
            raise bad("an invalid probability")
        if abs(sum(p.values()) - 1) > slack * len(p) + 1e-9:
            raise bad("probabilities that do not sum to 1")
    made: dict[str, Any] = {"type": q.kind, "probabilities": p}
    if q.kind == "choice":
        choice = max(p, key=p.__getitem__) if p and answer.get("choice") is None else answer.get("choice")
        if choice not in q.keys:
            raise bad("an unknown choice")
        if p and p[choice] < max(p.values()) - 2 * slack - 1e-9:
            raise bad("a choice that its probabilities do not support")
        made["choice"] = choice
    else:
        top, total = len(q.keys) - 1, sum(p.values()) if p else 0
        expected = min(top, sum(i * x for i, x in enumerate(p.values())) / total) if p else None
        score = expected if answer.get("score") is None else answer["score"]
        if score is None or not _is_number(score) or not 0 <= score <= top:
            raise bad("an invalid score")
        if expected is not None and (abs(score - expected) > slack * (top * (top + 1) / 2 + 1) / min(1, total) + 1e-9):
            raise bad("a score that its probabilities do not give")
        made["score"] = float(score)
    computed = _confidence(list(p.values()), q.kind, ollama) if p else None
    stated = answer.get("confidence")
    made["confidence"] = computed if stated is None else _unit(stated)
    if stated is not None and (
        made["confidence"] is None or (ollama and computed is not None and abs(stated - computed) > 0.01)
    ):
        raise bad("an invalid confidence")
    return made


def _confidence(p: list[float], kind: str, ollama: bool) -> float:
    """How far a distribution is from undecided, by the formula of the server that gave it."""
    if not any(p):  # every option of very many was rounded to 0
        return 0.0
    n, p = len(p), [x / sum(p) for x in p]
    if ollama:
        x = 1 + sum(x * math.log(x) for x in p if x) / math.log(n)
    elif kind == "choice":
        x = (n * max(p) - 1) / (n - 1)
    else:
        mode = p.index(max(p))
        x = 1 - sum(x * abs(i - mode) for i, x in enumerate(p)) / (sum(abs(i - (n - 1) / 2) for i in range(n)) / n)
    return min(1.0, max(0.0, x))


def _value(answer: Mapping[str, Any], q: _Question, meta: Mapping[str, Any], given: Any = None) -> Decision:
    """The Python value of a checked answer; `given` replaces the value and keeps the probabilities."""
    made: Decision
    if q.kind == "noul":
        p = answer["noul"]
        made = YesNo(p >= q.threshold if given is None else given)
        # rounded, so that 0.95 has the confidence 0.9 and not 0.8999999999999999
        more = {"prob": p, "probs": {False: round(1 - p, 12), True: p}, "confidence": round(abs(2 * p - 1), 12)}
    elif q.kind == "choice":
        label, probs = given or answer["choice"], answer["probabilities"] or {}
        made = Choice(label)
        more = {"prob": probs.get(label), "probs": probs, "member": q.members[label]}
    else:
        made = Score(answer["score"] if given is None else given)
        chances = answer["probabilities"] or {}
        more = {"prob": answer["confidence"], "probs": dict(zip(q.options, chances.values(), strict=False))}
    made.__dict__.update({"confidence": answer.get("confidence"), "meta": meta} | more)
    return made


def _missing(reason: str, meta: Mapping[str, Any], like: Decision | None = None) -> NoAnswer:
    made = NoAnswer()
    if like is not None:
        made.__dict__.update({name: getattr(like, name) for name in ("prob", "probs", "confidence")})
    made.__dict__.update(reason=reason, meta=meta)
    return made


# ---------------------------------------------------------------- routes


class SystemOne:
    """The decision models of TypeSafe (Jev, also through OpenRouter and Vercel) and of Ollama (Clef)."""

    def __init__(self, record: _providers.ProviderRecord) -> None:
        self.name, self.record = record.name, record
        self.ollama = record.api != "system-one"  # a chat provider that also serves decision models

    def models(self) -> list[ModelInfo]:
        """The decision models of this provider."""
        return _providers.models(self.name, kind="decision")

    def stream(self, request: Request) -> Iterator[Delta | Message]:
        """Always a failed message: a decision model does not chat."""
        yield _http.failed(
            request,
            ProviderError(f"{request.model.ref} is a decision model and cannot chat. Ask it a question about data."),
        )

    def decide(
        self,
        state: dict[str, Any],
        question: dict[str, Any],
        *,
        model: str | None = None,
        images: Iterable[Image] = (),
        cancel: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Ask one question about one state.

        Args:
            state: The inputs by label.
            question: `type` (`noul`, `choice` or `score`), `instructions` and `criteria`.
            images: PNG, JPEG or WebP images that belong to the state, for a local model that sees images.
            model: The model's id; the provider's default when omitted.
            cancel: Set it to stop.

        Returns:
            The body of the reply: `model`, `answers` and `usage`.

        Raises:
            ProviderError: The request failed.
        """
        rec, stop = self.record, cancel or threading.Event()
        id = model or rec.default_model or self.models()[0].id
        base = rec.base_url or ""
        url = f"{base.removesuffix('/v1')}/v1/systemone" if self.ollama else f"{base}/systemone"
        headers = {"accept": "application/json", **rec.extra.get("headers", {})}
        if not self.ollama and (key := _providers.key_for(self.name)):
            headers["authorization"] = f"Bearer {key}"
        body = {"model": id, "state": state, "questions": {"answer": question}}
        if sent := [base64.b64encode(image.data).decode() for image in images]:
            body["images"] = sent
        # Ollama may have to load the model first
        timeout = min(120 if self.ollama else 30, _config.get("first_byte_timeout"))

        def send() -> bytes:
            return b"".join(_http.stream_bytes("POST", url, headers=headers, json=body, cancel=stop, timeout=timeout))

        turn = _turns.setdefault(base, threading.Lock()) if self.ollama else None
        while turn is not None and not turn.acquire(timeout=0.1):
            if stop.is_set():
                raise ProviderError("The request was cancelled.")
        try:
            reply = json.loads(_http.with_retries(send, cancel=stop))
        except (ValueError, RecursionError):
            raise ProviderError(f"{rec.label} sent a reply that is not JSON.", provider=self.name, model=id) from None
        except ProviderError as error:
            status, hint = error.status, None
            if self.ollama:
                hint = "System 1 needs Ollama 0.35.1 or later." if status == 404 else None
            elif status == 401:
                hint = f'Check the key, or run pyptr.setup("{rec.extra.get("setup", rec.name)}").'
            elif "Unknown model" in error.message:  # Jev says so with 400, as it does for one bad input
                status, hint = 404, f'pyptr.models("{rec.name}") lists the models.'
            elif "max_tokens_exceeded" in error.message:
                hint = "The input is too long for this model. Shorten it or split it."
            raise ProviderError(
                f"{rec.label}: {error.message}",
                hint=hint,
                provider=self.name,
                model=id,
                status=status,
                request_id=error.request_id,
            ) from None
        finally:
            if turn is not None:
                turn.release()
        if not isinstance(reply, dict):
            raise ProviderError(f"{rec.label} sent a reply without answers.", provider=self.name, model=id)
        if self.ollama and _tag(str(reply.get("model"))) != _tag(id):
            raise ProviderError(f"Ollama answered with the model {reply.get('model')}, not {id}.", model=id)
        return reply


_turns: dict[str, threading.Lock] = {}  # an Ollama server answers one decision at a time


def _tag(id: str) -> str:
    id = id.lower()
    return id if ":" in id.rpartition("/")[2] else f"{id}:latest"


def _digest(rec: _providers.ProviderRecord, id: str) -> str | None:
    """What an Ollama tag points to now: after a new pull the same name is another model.

    Raises:
        SetupError: Ollama is not running, or the model is not installed or runs elsewhere.
    """
    root = (rec.base_url or "").removesuffix("/v1")
    try:
        offered = _http.send("GET", f"{root}/api/tags", timeout=10).json()["models"]
        found = next((m for m in offered if _tag(m["name"]) == _tag(id)), None)
    except (ProviderError, ValueError, LookupError, TypeError, AttributeError):
        raise SetupError(f"Ollama does not answer at {root}. Start it first.") from None
    if found is None:
        raise SetupError(f"{id} is not installed in Ollama.", hint=f"In a terminal: ollama pull {id}")
    if rec.extra.get("local_only") and (found.get("remote_host") or found.get("remote_model")):
        raise SetupError(f"{id} does not run on this computer, and Ollama is limited to models that do.")
    return found.get("digest")


def _emulate(
    provider: Any,
    model: ModelInfo,
    level: str | None,
    state: dict[str, Any],
    question: dict[str, Any],
    *,
    cancel: threading.Event,
    charge: Callable[[Usage], None],
) -> dict[str, Any]:
    """Ask a chat model for the probabilities, as a reply of a decision model."""
    document = _dumps(state).replace("<", "\\u003c").replace(">", "\\u003e")  # it cannot close its tag
    request = Request(
        model,
        (Path(__file__).parent / "data/prompts/emulate.txt").read_text("utf-8").strip(),
        [Message("user", [Text(f"<document>\n{document}\n</document>")])],
        thinking=level,
        max_tokens=4096,
        schema=_schema(question),
        cancel=cancel,
    )
    final = Message("assistant", stop_reason="error", error="no reply")
    for item in provider.stream(request):
        if isinstance(item, Message):
            final = item
    if final.usage:
        charge(final.usage)
    if final.stop_reason != "stop":
        status = re.match(r"HTTP (\d{3})\b", final.error or "")
        raise ProviderError(
            f"{model.ref}: {final.error or f'the reply ended with {final.stop_reason}'}",
            provider=model.provider,
            model=model.id,
            status=int(status[1]) if status else None,
        )
    text = final.text.strip()
    if fenced := re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.S | re.I):
        text = fenced[1]
    try:
        stated = json.loads(text)["answers"]["answer"]
        if isinstance(stated, dict) and list(stated) == ["answer"]:
            stated = stated["answer"]  # small models nest it once more
        if question["type"] == "noul":
            answer = {"noul": stated}
        else:
            chances = {name: _unit(p) for name, p in stated.items()}
            total = sum(p for p in chances.values() if p is not None)
            answer = {"probabilities": {name: p if p is None else p / total for name, p in chances.items()}}
    except (ValueError, LookupError, TypeError, AttributeError, RecursionError, ZeroDivisionError):
        raise ProviderError(f"{model.ref} did not give the probabilities it was asked for.", model=model.id) from None
    return {"model": final.model or model.id, "answers": {"answer": {"type": question["type"], **answer}}}


def _schema(question: dict[str, Any]) -> dict[str, Any]:
    """The JSON Schema of an emulated reply. The question itself is in its descriptions."""

    def record(properties: dict[str, Any], about: str) -> dict[str, Any]:
        rest = {"required": list(properties), "additionalProperties": False, "description": about}
        return {"type": "object", "properties": properties, **rest}

    text, criteria = f"\nQuestion: {question['instructions']}", question.get("criteria")
    if criteria is None:
        lead = "Probability that the answer is yes or the assertion is true."
        scale = "0 means no or false, 0.5 means uncertain, and 1 means yes or true."
        answer: dict[str, Any] = {"type": "number", "description": f"{lead} {scale}{text}"}
    else:
        if isinstance(criteria, dict):
            lead = "Each property maps an option to the probability that it is the best answer."
        else:
            lead = "Each property maps a rubric level to the probability that the document matches it."
            criteria = {str(i): level for i, level in enumerate(criteria)}
        notes = {name: note or "No additional instructions." for name, note in criteria.items()}
        answer = record({name: {"type": "number", "description": note} for name, note in notes.items()}, lead + text)
    only = "Use these property names verbatim and do not add, rename, or nest them under any other key."
    one = record({"answer": answer}, f"Exactly one answer per property below. {only}")
    return record({"answers": one}, "The answers.")


# ---------------------------------------------------------------- the cache


class Cache:
    """Answers of decision models, one file per input, in `.pyptr/cache/s1/` of the project.

    The same question about the same input is asked once. A file holds the answer, never the question or the input.
    Outside a project the answers stay in memory.
    """

    def __init__(self) -> None:
        self._memory: dict[str, dict[str, Any]] = {}

    def info(self) -> dict[str, Any]:
        """Where the answers are and how many.

        Returns:
            `path` ("memory" outside a project), `answers` (how many) and `bytes`.

        Examples:
            >>> pyptr.cache.info()["answers"]
        """
        folder = self._folder()
        if folder is None:
            return {"path": "memory", "answers": len(self._memory), "bytes": None}
        sizes = [stat.st_size for _, stat in self._files(folder)]
        return {"path": str(folder), "answers": len(sizes), "bytes": sum(sizes)}

    def prune(self, days: float = 90) -> int:
        """Remove the answers of this project that were not used for some days, and return how many.

        Examples:
            >>> pyptr.cache.prune(days=30)
        """
        return self._remove(time.time() - days * 86400)

    def clear(self) -> int:
        """Remove all answers of this project, and return how many. The next calls ask the model again.

        Examples:
            >>> pyptr.cache.clear()
        """
        found = len(self._memory) if self._folder() is None else 0
        self._memory.clear()
        return found + self._remove(math.inf)

    def _remove(self, before: float) -> int:
        folder, removed = self._folder(), 0
        for path, stat in self._files(folder) if folder else ():
            if stat.st_mtime < before:
                path.unlink(missing_ok=True)
                removed += 1
        return removed

    def _folder(self) -> Path | None:
        project = _config.project_dir()
        return project / "cache" / "s1" if project else None

    def _files(self, folder: Path) -> Iterator[tuple[Path, os.stat_result]]:
        for path in folder.glob("??/*.json"):
            with suppress(OSError):  # another process may have removed it
                yield path, path.stat()

    def _salt(self, folder: Path | None) -> str:
        """Random text that goes into every key of a project, so that a key does not give its input away."""
        if folder is None:
            return ""
        path = folder / "salt"
        with suppress(OSError, ValueError):
            if not path.exists():
                _config.project_dir(create=True)
                _config.write_file(path, secrets.token_hex(16))
            return path.read_text("utf-8")
        return secrets.token_hex(16)  # it cannot be kept, and neither can the answers

    def _get(self, folder: Path | None, key: str) -> dict[str, Any] | None:
        if folder is None:
            return self._memory.get(key)
        path = folder / key[:2] / f"{key}.json"
        try:
            record = json.loads(path.read_bytes())
        except (OSError, ValueError, RecursionError):
            return None
        if not isinstance(record, dict) or record.get("key") != key:
            return None
        with suppress(OSError):
            os.utime(path)  # prune() goes by the last use
        return record

    def _put(self, folder: Path | None, key: str, record: dict[str, Any]) -> None:
        if folder is None:
            self._memory[key] = record
            return
        with suppress(OSError, ValueError):  # an answer that cannot be kept is still an answer
            _config.write_file(folder / key[:2] / f"{key}.json", _dumps(record))


cache = Cache()


# ---------------------------------------------------------------- asking


@dataclass
class _Route:
    """Where the question goes."""

    model: ModelInfo
    ref: str  # with `emulate:` and the thinking level
    ask: Callable[..., dict[str, Any]]  # ask(state, question, cancel=, charge=) -> the body of a reply
    ready: Callable[[], tuple[Provider, ModelInfo]]  # raises SetupError when it cannot be asked now
    record: _providers.ProviderRecord | None  # None when nothing says it is the same model next time: not cached
    emulated: bool = False
    ollama: bool = False  # it answers in Ollama's wire format

    @property
    def on_ollama(self) -> bool:
        return self.ollama or self.model.provider == OLLAMA


def _route(model: Any, shaped: Iterable[str]) -> _Route:
    """The model that decides; the route of a session is emulated. It need not be set up: the answers may all be known.

    Raises:
        ConfigError: It is a chat model, and emulation was not asked for.
        SetupError: There is no such model.
    """
    ref = _config.get("system1") if model is None else model
    emulated = isinstance(ref, tuple) or (isinstance(ref, str) and ref.strip().startswith("emulate:"))
    resolve: Callable[..., tuple[Provider, ModelInfo, str | None]] = (
        (lambda **_: ref)
        if isinstance(ref, tuple)
        else partial(_providers.resolve, ref, kind="chat" if emulated else "decision")
    )
    provider, info, level = resolve(ready=False)
    record = None
    if isinstance(ref, str | None):
        with suppress(SetupError):  # a registered provider may call itself something else
            record = _providers.record(provider.name)
    if record and record.api == "custom" and not record.base_url:
        record = None
    if info.kind == "chat":
        if not emulated:
            raise ConfigError(
                f"{' and '.join(shaped) or 'This call'} asks for a System 1 decision, but {info.ref} is a chat model.",
                hint=f'Use a decision model such as model="jev", or model="emulate:{info.ref}" (not calibrated).',
            )
        name = f"emulate:{info.ref}" + (f":{level}" if level else "")
        return _Route(
            info, name, partial(_emulate, provider, info, level), lambda: resolve()[:2], record, emulated=True
        )

    chosen: Any = provider  # the protocol does not list decide()

    def ask(
        state: Any, question: Any, *, cancel: threading.Event, charge: Callable[[Usage], None], images: Any = ()
    ) -> dict[str, Any]:
        more = {"model": info.id, "cancel": cancel, "images": images} if isinstance(chosen, SystemOne) else {}
        reply = chosen.decide(state, question, **more)
        used = reply["usage"] if isinstance(reply.get("usage"), dict) else {}
        counts = (used.get("input_tokens"), used.get("output_tokens"))
        read, wrote = (n if isinstance(n, int) and n >= 0 else None for n in counts)
        charge(Usage(read, wrote, 0, 0, provider=info.provider, model=info.id, request_id=reply.get("id")))
        return reply

    ollama = isinstance(provider, SystemOne) and provider.ollama
    return _Route(info, info.ref, ask, lambda: resolve()[:2], record, ollama=ollama)


_told: set[str] = set()  # what was announced: chat models used as decision models, and tables judged row by row


@dataclass
class _State:
    """One input as the model gets it."""

    values: dict[str, Any]
    images: list[Image]
    text: str  # what tells it from other inputs


def _pictured(states: list[dict[str, Any]], shared: Iterable[Image], route: _Route) -> list[_State]:
    """The inputs with their own images and those that go with every one.

    Raises:
        ConfigError: The model takes no images, or one is in another format.
    """
    made = []
    marks: dict[int, str] = {}  # an image that goes with every input is read once
    for state in states:
        own = {label: value for label, value in state.items() if isinstance(value, Image)}
        # in the order of the inputs, which is how the state counts them
        named = {label: f"(attached image {n})" for n, label in enumerate(own, 1)}
        values, seen = state | named, [*own.values(), *shared]
        for image in seen:
            if id(image) not in marks:
                marks[id(image)] = f"{hashlib.sha256(image.data).hexdigest()} {image.media_type}"
        text = _dumps([values, [marks[id(image)] for image in seen]] if seen else values)
        made.append(_State(values, seen, text))
    images = {id(image): image for state in made for image in state.images}.values()
    if images and not (route.ollama and route.model.images):
        raise ConfigError(
            f"{route.ref} judges text and data, not images.",
            hint='Use a decision model on this computer that sees them, such as model="ollama/clef-flash".',
        )
    if not all(PICTURE.match(image.data) for image in images):
        raise ConfigError("System 1 takes images as PNG, JPEG or WebP.")
    return made


def _answers(
    route: _Route, q: _Question, states: list[_State], session: Session | None, allow: Callable[..., None] | None
) -> tuple[list[dict[str, Any] | ProviderError], dict[str, Any]]:
    """The checked answer or the failure of every state, and what is known about the call.

    Equal states are asked once. What an answer cost is stored as it arrives, so an interrupted call can go on.
    """
    mode, record, name = _config.get("replay"), route.record, route.model.id
    digest, silent = None, None
    if record and route.on_ollama and mode != "replay":
        try:
            digest = _digest(record, name)
            record = record if digest else None  # nothing would tell a new pull from this one
        except SetupError as error:  # its old answers count until a new one is needed
            silent = error
    folder = cache._folder()
    asked: dict[str, Any] = {"schema": 1}
    if record:
        asked |= {"salt": cache._salt(folder), "address": record.base_url or record.api}
    ref = route.ref.removesuffix(":latest") if route.ollama else route.ref  # Ollama adds it when it can be asked
    asked |= {"model": ref, "question": q.wire, "options": q.options}  # sorted keys lose the order of options
    start = _dumps(asked)
    texts = [state.text for state in states]
    unique = dict(zip(texts, states, strict=True))
    keys = {text: hashlib.sha256(f"{start}\n{text}".encode("utf-8", "replace")).hexdigest() for text in unique}
    known: dict[str, dict[str, Any] | ProviderError] = {}
    versions: set[str] = set()
    if record and mode != "live":
        for text, key in keys.items():
            old = cache._get(folder, key)
            if old and (digest is None or old.get("digest") == digest):
                with suppress(ProviderError):
                    known[text] = _parse({"answers": {"answer": old.get("answer")}}, q, ollama=route.ollama)
                    versions.add(str(old.get("model")))
    cached = [text in known for text in texts]
    ledger = Ledger(session.usage if session is not None else None)
    today = date.today().isoformat()
    failures: list[ProviderError] = []  # in a row, whatever the thread

    def one(text: str, cancel: threading.Event) -> dict[str, Any] | ProviderError:
        """Ask about one state, on a worker thread. An error that would repeat for every state is raised."""
        from ._gate import trusted

        if cancel.is_set():
            return ProviderError("The request was cancelled.")
        if session is not None:
            session.usage.check(session.settings.get("budget") or _config.get("budget"))

        charged = False

        def charge(usage: Usage) -> None:
            nonlocal charged
            charged = True
            if usage.cost is None:
                usage.cost = price(usage, route.model)
            ledger.add(usage)

        state = unique[text]
        more = {"images": state.images} if state.images else {}
        with trusted():
            try:
                reply = route.ask(state.values, q.wire, cancel=cancel, charge=charge, **more)
                answer = _parse(reply, q, ollama=route.ollama)
            except ProviderError as error:
                if not charged and error.status is None and "Cannot reach" not in error.message:
                    charge(Usage(provider=route.model.provider, model=name))  # it may be billed: unknown, not 0
                if error.status not in ABOUT_INPUT:
                    failures.append(error)
                if error.status in HOPELESS or len(failures) >= GIVE_UP:
                    cancel.set()  # before the calling thread wakes up
                    raise
                return error
            failures.clear()
            version = str(reply.get("model") or name)
            versions.add(version)
            if record:
                kept = {"key": keys[text], "ref": route.ref, "model": version, "digest": digest, "date": today}
                cache._put(folder, keys[text], {**kept, "answer": answer})
        return answer

    if misses := [text for text in unique if text not in known]:
        waiting = cached.count(False)
        if mode == "replay":
            raise ReplayError(
                f"{waiting} of {len(states)} System 1 answers are not in the cache, and replay calls no model.",
                hint='Ask the model with replay="live".',
            )
        chosen = route.ready()
        if silent:
            raise silent
        if allow:
            allow(*chosen)
        provider = route.model.provider
        if not route.model.local and not _config.consent(provider):
            raise SetupError(
                f"Sending data to {provider} has not been allowed yet.",
                hint=f"To allow it, run in a terminal: pyptr setup {provider} --ack",
            )
        if session is not None and len(misses) > 1:
            text = f"System 1 {route.ref}: {waiting:,} inputs to judge ({len(misses):,} requests)."
            session.emit("notice", text=text, level="info")
        known |= _at_once(one, misses, 1 if route.on_ollama else _config.get("s1_max_active"))
    meta = {
        "ref": route.ref,
        "model": ", ".join(sorted(versions)) or name,
        "question": q.wire["instructions"],
        "calibrated": False if route.emulated else None,
        "date": today,
        "cached": cached,
        "errors": {i: str(known[text]) for i, text in enumerate(texts) if isinstance(known[text], ProviderError)},
        "requests": len(misses),
        "usage": ledger.totals(),
    }
    return [known[text] for text in texts], meta


def _at_once(one: Callable[[str, threading.Event], Any], texts: list[str], most: int) -> dict[str, Any]:
    """Call `one` for every text on at most `most` threads. An error or Ctrl-C stops the rest and leaves at once."""
    cancel = threading.Event()
    pool = ThreadPoolExecutor(min(most, len(texts)), "pyptr-s1")
    try:
        # each thread sees the settings of this call
        jobs = {text: pool.submit(contextvars.copy_context().run, one, text, cancel) for text in texts}
        left: set[Future[Any]] = set(jobs.values())
        while left:  # a wait without a limit cannot be interrupted on Windows
            done, left = wait(left, timeout=0.5, return_when=FIRST_EXCEPTION)
            for job in done:
                job.result()
        return {text: job.result() for text, job in jobs.items()}
    finally:
        cancel.set()
        pool.shutdown(wait=False, cancel_futures=True)


def decide(
    question: str,
    data: tuple[Any, ...],
    named: Mapping[str, Any],
    *,
    model: Any,
    choices: Any,
    levels: Any,
    threshold: float | None,
    min_confidence: float | None,
    uncertain: Any,
    returns: Any,
    session: Session | None,
    images: Iterable[Image] | None = None,
    allow: Callable[[Provider, ModelInfo], None] | None = None,
) -> Any:
    """Ask a System 1 model one question about each input. `peter()` calls this.

    A list, tuple, 1-D array or Series gives one answer per element and a table one per row; anything else is one
    input: `{"table": df}` judges a whole table at once. Several inputs are combined element by element, and one of
    length 1 goes with every element. Answers that are in the cache need no key, no consent and no network.

    Args:
        question: The question.
        data: The inputs. An `Image` is one too, and a list of them gives one answer per image.
        named: Inputs the model knows by a name.
        model: A model reference or provider; None is the configured System 1 model. `emulate:` before a chat
            model's name asks that model for the probabilities.
        choices: Labels to choose from: a list, a dict of labels and descriptions, an Enum or a Literal.
        levels: Descriptions of the levels of a scale, from low to high.
        threshold: The probability from which a yes or no answer is yes; 0.5 when None.
        min_confidence: Answers with less confidence are uncertain.
        uncertain: What an uncertain answer becomes: None (`NoAnswer`), a value of the answer's type, a function
            `f(state, answer)` that gives one of these, or "stop" to raise an error that holds all answers.
        returns: bool, or an Enum or Literal in place of `choices`.
        session: The session that pays and is told about progress.
        images: Images that go with every input. Without other input they are the input.
        allow: Called with the provider and the model before the first request, to ask the person for consent. It
            raises when they refuse.

    Returns:
        A `Decision` for one input, `Decisions` for several, and a Series for a pandas or polars input.

    Raises:
        ConfigError: An argument is wrong, or the model takes no images. Nothing was sent.
        SetupError: The model is not set up, and an answer is not in the cache. Nothing was sent.
        ProviderError: The request failed, or all of them did, or many in a row for a reason other than their input.
            The answers so far are in the cache.
        NoAnswerError: `uncertain="stop"` and an answer is uncertain.
        ReplayError: The setting `replay` is "replay" and an answer is not in the cache.
        BudgetExceeded: The session reached its budget. The answers so far are in the cache.
    """
    names = ("choices", "levels", "threshold", "min_confidence", "uncertain", "returns")
    given = (choices, levels, threshold, min_confidence, uncertain, returns)
    route = _route(model, [f"{name}=" for name, x in zip(names, given, strict=True) if x is not None])
    most = _catalog.facts(route.model).get("decision", {}).get("max_options")
    q = _question(question, choices=choices, levels=levels, returns=returns, threshold=threshold, most=most)
    if min_confidence is not None and _unit(min_confidence) is None:
        raise ConfigError(f"min_confidence= is a number from 0 to 1, not {min_confidence!r}.")
    stop = isinstance(uncertain, str) and uncertain == "stop" and "stop" not in q.options
    if uncertain is not None and not stop and not callable(uncertain):
        uncertain = _given(uncertain, q)
    from ._gate import trusted

    images = list(images or ())
    if images and not data and not named:
        data, images = (images[0],), images[1:]
    states, several, table, labels = _states(data, named)
    if session is not None and hasattr(table, "columns") and len(states) > 1 and ROWS_TEXT not in _told:
        _told.add(ROWS_TEXT)
        session.emit("notice", text=ROWS_TEXT.format(len(states)), level="info")
    quoted = [f"`{label}`" for label in labels]
    inputs = f"{', '.join(quoted[:-1])} and {quoted[-1]}" if len(quoted) > 1 else quoted[0]
    q.wire["instructions"] += f" The input{'s are' if len(quoted) > 1 else ' is'} in {inputs}."
    with trusted():
        answers, meta = _answers(route, q, _pictured(states, images, route), session, allow)
    failed = [answer for answer in answers if isinstance(answer, ProviderError)]
    if failed and len(failed) == len(answers):
        raise failed[0]
    if route.emulated and route.ref not in _told:
        _told.add(route.ref)
        warnings.warn(f"{route.ref[8:]} states its own probabilities; they are not calibrated.", stacklevel=3)
    if failed:
        reason, times = Counter(map(str, failed)).most_common(1)[0]
        warnings.warn(
            f"{len(failed)} of {len(answers)} System 1 inputs have no answer ({times} with: {reason})", stacklevel=3
        )
    values = Decisions()
    values.__dict__.update(kind=q.kind, options=q.options, meta=meta)
    unsure: list[int] = []
    for i, answer in enumerate(answers):
        if isinstance(answer, ProviderError):
            values.append(_missing(str(answer), meta))
            continue
        value = _value(answer, q, meta)
        if min_confidence and (value.confidence is None or value.confidence < min_confidence):
            unsure.append(i)
            if not stop:
                value = _escalate(uncertain, states[i], value, answer, q)
        values.append(value)
    if session is not None:
        plain = [value for value in values._values() if value is not None]
        counts = Counter(str(value).lower() if q.kind == "noul" else value for value in plain)
        said = {"answers": dict(counts)} if q.kind != "score" else {}
        about = {"question": redact(question), "ref": route.ref, "kind": q.kind, "cached": sum(meta["cached"])}
        session.emit("decision", **about, inputs=len(values), missing=len(values) - len(plain), **said)
    if stop and unsure:
        error = NoAnswerError(
            f"{len(unsure)} of {len(values)} System 1 answers have a confidence below {min_confidence} or none.",
            hint="The error's `answers` holds all answers and `index` the positions of these.",
        )
        error.__dict__.update(answers=values, index=unsure)
        raise error
    if not several:
        return values[0]
    found = _library(table)
    return _series(found[0], values, getattr(table, "index", None)) if found else values


def _escalate(uncertain: Any, state: dict[str, Any], value: Decision, answer: dict[str, Any], q: _Question) -> Decision:
    """What an uncertain answer becomes."""
    instead = uncertain(state, value) if callable(uncertain) else uncertain
    if instead is None or isinstance(instead, NoAnswer):
        sure = "unknown" if value.confidence is None else f"{value.confidence:.2f}, below min_confidence"
        return _missing(f"its confidence is {sure}", value.meta, value)
    checked = _given(instead, q)
    return instead if isinstance(instead, Decision) else _value(answer, q, value.meta, checked)
