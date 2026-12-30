"""Token and cost accounting."""

from __future__ import annotations

import threading

import pytest

from pyptr._errors import BudgetExceeded, ConfigError
from pyptr._providers import _catalog
from pyptr._types import Message, ModelInfo, Text, Usage
from pyptr._usage import Ledger, of_reply, price


def usage(input=10, output=5, cache_read=0, cache_write=0, cost=0.01):
    return Usage(input, output, cache_read, cache_write, cost)


def test_totals():
    ledger = Ledger()
    assert ledger.totals() == Usage(0, 0, 0, 0, 0.0)
    ledger.add(usage())
    ledger.add(usage(input=1, cache_read=100))
    total = ledger.totals()
    assert (total.input, total.output, total.cache_read, total.total) == (11, 10, 100, 121)
    assert total.cost == pytest.approx(0.02)


def test_unknown_stays_unknown():
    ledger = Ledger()
    ledger.add(usage())
    ledger.add(Usage(output=3))
    total = ledger.totals()
    assert (total.input, total.output, total.cost) == (None, 8, None)


def test_a_ledger_is_its_rows():
    ledger = Ledger()
    assert list(ledger) == [] and len(ledger) == 0 and repr(ledger) == "Ledger(0 requests, 0 tokens, $0.00)"
    rows = [usage(input=12_000, cost=1.5)]
    ledger.add(rows[0])
    assert repr(ledger) == "Ledger(1 request, 12k tokens, $1.50)"
    rows.append(Usage())
    ledger.add(rows[1])
    assert list(ledger) == rows and len(ledger) == 2
    for _ in ledger:  # over a copy: a run may add rows meanwhile
        ledger.add(usage())
    assert len(ledger) == 4 and repr(ledger).endswith("cost unknown)")


def test_children_add_to_parents_once():
    root = Ledger()
    child = Ledger(root)
    grandchild = Ledger(child)
    grandchild.add(usage())
    child.add(usage())
    root.add(usage())
    assert [len(x.rows) for x in (root, child, grandchild)] == [3, 2, 1]


def test_threads():
    root = Ledger()

    def work():
        child = Ledger(root)
        for _ in range(500):
            child.add(usage(input=1))

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert root.totals().input == 4000


def test_budget():
    ledger = Ledger()
    ledger.add(usage(input=1000, output=500, cost=1.25))
    ledger.check(None)
    ledger.check({})
    ledger.check({"tokens": 1501, "cost": 1.26, "turns": 2, "runs": 1})
    ledger.check({"cost": None})
    for kind, limit, text in (
        ("tokens", 1500, "1,500 of 1,500"),
        ("cost", 1.0, r"\$1\.25 of \$1\.00"),
        ("turns", 1, "1 of 1"),
    ):
        with pytest.raises(BudgetExceeded, match=text) as error:
            ledger.check({kind: limit})
        assert (error.value.kind, error.value.limit) == (kind, limit)
    with pytest.raises(ConfigError, match="token"):
        ledger.check({"token": 5})


def test_budget_counts_what_is_known():
    ledger = Ledger()
    ledger.add(Usage())
    ledger.check({"tokens": 1, "cost": 0.01})
    ledger.add(Usage(output=5))
    with pytest.raises(BudgetExceeded):
        ledger.check({"tokens": 1})


def test_budget_counts_rows_that_come_after_a_check():
    ledger = Ledger()
    limits = {"tokens": 46, "cost": 0.031, "turns": 4}
    for _ in range(3):
        ledger.add(usage())
        ledger.check(limits)
        ledger.check(limits)
    ledger.rows += [Usage(input=1)]
    for kind, limit, used in (("tokens", 46, 46), ("turns", 4, 4), ("cost", 0.03, 0.03)):
        with pytest.raises(BudgetExceeded) as error:
            ledger.check({kind: limit})
        assert error.value.used == pytest.approx(used)


def test_a_budget_check_does_not_read_the_rows_again():
    class Row(Usage):
        reads = 0

        @property
        def total(self):
            Row.reads += 1
            return 1

    ledger = Ledger()
    for _ in range(50):
        ledger.add(Row())
        ledger.check({"cost": 1})
    assert Row.reads == 50


MODEL = ModelInfo("mine", "m", price_in=2.0, price_out=10.0)


def test_the_usage_of_a_reply():
    text = [Text("Hi.")]
    given = Usage(1_000_000, 0, 0, 0)
    used = of_reply(Message("assistant", text, usage=given), MODEL)
    assert used == Usage(1_000_000, 0, 0, 0, 2.0, "mine", "m") and given.cost is None
    told = Usage(1, 1, 0, 0, 0.5, "router", "other")
    assert of_reply(Message("assistant", text, usage=told), MODEL) == told
    assert of_reply(Message("assistant", text), MODEL) == Usage(provider="mine", model="m")  # it may be billed: unknown
    assert of_reply(Message("assistant"), MODEL) is None
    assert of_reply(Message("assistant", text, stop_reason="error", error="x"), MODEL) is None
    assert of_reply(Message("assistant", stop_reason="error", usage=given), MODEL).cost == 2.0  # what is told counts


def test_price():
    million = 1_000_000
    assert price(usage(million, million), MODEL) == pytest.approx(12)
    # rates the provider does not list: reading 0.1, writing 1.25, writing for an hour 2 times the input price
    assert price(usage(0, 0, million), MODEL) == pytest.approx(0.2)
    assert price(usage(0, 0, 0, million), MODEL) == pytest.approx(2.5)
    assert price(usage(0, 0, 0, million), MODEL, hour_write=million) == pytest.approx(4)
    assert price(usage(0, 0, million), ModelInfo("mine", "m", price_in=2, price_out=2, price_cache_read=0)) == 0


def test_price_unknown():
    assert price(usage(), ModelInfo("mine", "m")) is None
    assert price(Usage(input=5), MODEL) is None
    assert price(usage(0, 0), ModelInfo("mine", "m")) == 0
    assert price(Usage(), ModelInfo("mine", "m", price_in=0, price_out=0)) == 0


def test_price_depends_on_the_prompt_size():
    model = _catalog.find("anthropic", "claude-haiku-5-5")
    assert price(usage(100_000, 0), model) == pytest.approx(0.01)
    assert price(usage(100_001, 0), model) == pytest.approx(0.0500005)
    assert price(usage(1, 0, 100_000), model) == pytest.approx((0.5 + 0.05 * 100_000) / 1e6)
    model.price_in = 1.0  # a price of one's own is not replaced
    assert price(usage(200_000, 0), model) == pytest.approx(0.2)


def test_a_price_that_starts_later(monkeypatch):
    class Day(_catalog.date):
        @classmethod
        def today(cls):
            return cls(*day)

    monkeypatch.setattr(_catalog, "date", Day)
    day = (2026, 12, 31)
    assert _catalog.find("google", "gemini-3.8-flash").price_in == 0.75
    day = (2027, 1, 1)
    assert _catalog.find("google", "gemini-3.8-flash").price_in == 1.5


def test_small_limits_are_readable():
    ledger = Ledger()
    ledger.add(usage(input=1_500_000, cost=0.0125))
    with pytest.raises(BudgetExceeded, match=r"\$0\.0125 of \$0\.0100"):
        ledger.check({"cost": 0.01})
    with pytest.raises(BudgetExceeded, match=r"1,500,005 of 1,000,000 used"):
        ledger.check({"tokens": 1e6})


def test_every_catalogue_model_has_a_price_or_none():
    for provider in _catalog._data()["models"]:
        for model in _catalog.listing(provider):
            cost = price(usage(1000, 1000, 1000, 1000), model)
            assert cost is None or 0 <= cost < 10, model.ref
            assert (cost is None) == (model.price_in is None or model.price_out is None), model.ref
