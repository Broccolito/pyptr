"""Token and cost accounting. Unknown counts stay None and never read as zero."""

from __future__ import annotations

import threading
from collections.abc import Iterator, Mapping
from dataclasses import replace
from typing import Any

from ._errors import BudgetExceeded, ConfigError
from ._providers import _catalog
from ._text import count, money
from ._types import Message, ModelInfo, Usage

BUDGET_KINDS = ("tokens", "cost", "turns", "runs")


class Ledger:
    """The model requests of a session, one row each. A row also goes to every ledger above it."""

    def __init__(self, parent: Ledger | None = None) -> None:
        self.rows: list[Usage] = []
        self.parent = parent
        self._lock = threading.Lock()
        self._summed, self._tokens, self._cost = 0, 0, 0.0  # how many rows check() has added up, and their sums

    def add(self, usage: Usage) -> None:
        """Record one request here and in every parent."""
        ledger: Ledger | None = self
        while ledger is not None:
            with ledger._lock:
                ledger.rows.append(usage)
            ledger = ledger.parent

    def __iter__(self) -> Iterator[Usage]:
        with self._lock:
            return iter(list(self.rows))

    def __len__(self) -> int:
        return len(self.rows)

    def __repr__(self) -> str:
        n, total = len(self), self.totals()
        cost = "cost unknown" if total.cost is None else money(total.cost)
        return f"Ledger({n} request{'s' * (n != 1)}, {count(total.total)} tokens, {cost})"

    def totals(self) -> Usage:
        """The sum of all rows. A field that is unknown in any row is unknown in the total."""

        def add(name: str, zero: float = 0) -> Any:
            values = [getattr(usage, name) for usage in rows]
            return None if None in values else sum(values, zero)

        rows = list(self)
        return Usage(
            input=add("input"),
            output=add("output"),
            cache_read=add("cache_read"),
            cache_write=add("cache_write"),
            cost=add("cost", 0.0),
        )

    def check(self, budget: Mapping[str, float] | None) -> None:
        """Raise BudgetExceeded when a limit is reached. Only what is known counts towards a limit.

        Args:
            budget: Limits by kind: `tokens`, `cost` (USD) and `turns` (model requests). `runs` is for loops
                and is ignored here.
        """
        if not budget:
            return
        if unknown := set(budget) - set(BUDGET_KINDS):
            raise ConfigError(f"Unknown budget {sorted(unknown)[0]!r}.", hint=f"Use {', '.join(BUDGET_KINDS)}.")
        with self._lock:
            new = self.rows[self._summed :]  # rows are only added
            self._summed += len(new)
            self._tokens += sum(u.total or 0 for u in new)
            self._cost += sum(u.cost or 0 for u in new)
            used = {"tokens": self._tokens, "cost": self._cost, "turns": self._summed}
        for kind, spent in used.items():
            limit = budget.get(kind)
            if limit is not None and spent >= limit:
                now, most = (money(x) if kind == "cost" else f"{x:,.0f}" for x in (spent, limit))
                raise BudgetExceeded(
                    f"The run stopped at its {kind} budget: {now} of {most} used.",
                    hint=f'To go on, raise it: budget={{"{kind}": ...}}.',
                    kind=kind,
                    limit=limit,
                    used=spent,
                )


def of_reply(reply: Message, model: ModelInfo) -> Usage | None:
    """What a reply used, with the provider, the model and the cost. None for a failed or empty reply without counts.

    Any other reply without counts may be billed, so its counts are unknown.
    """
    usage = reply.usage
    if usage is None:
        if reply.stop_reason == "error" or not reply.content:
            return None
        usage = Usage()
    usage = replace(usage, provider=usage.provider or model.provider, model=usage.model or model.id)
    if usage.cost is None:
        usage.cost = price(usage, model)
    return usage


def price(usage: Usage, model: ModelInfo, *, hour_write: int = 0) -> float | None:
    """USD cost of one request, or None when a count or a price it needs is unknown.

    Args:
        usage: Token counts; `input` excludes cached tokens.
        model: The model that answered. Prices that depend on the prompt size come from the catalog.
        hour_write: How many of the `cache_write` tokens were stored for one hour, which costs twice the input price.
    """
    prompt = sum(n or 0 for n in (usage.input, usage.cache_read, usage.cache_write))
    fresh, out, read, write = _catalog.rates(model, prompt)
    if fresh is not None:  # the usual rates where the catalog has none
        read = 0.1 * fresh if read is None else read
        write = 1.25 * fresh if write is None else write
    total = 0.0
    short_write = None if usage.cache_write is None else usage.cache_write - hour_write
    double = None if fresh is None else 2 * fresh
    counts = (usage.input, usage.output, usage.cache_read, short_write, hour_write)
    for n, rate in zip(counts, (fresh, out, read, write, double), strict=True):
        if n == 0 or rate == 0:
            continue
        if n is None or rate is None:
            return None
        total += n * rate
    return total / 1e6
