"""Token and cost accounting."""

from __future__ import annotations

import threading

import pytest

from pyptr._errors import BudgetExceeded, ConfigError
from pyptr._providers import _catalog
from pyptr._types import ModelInfo, Usage
from pyptr._usage import Ledger, price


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


MODEL = ModelInfo("mine", "m", price_in=2.0, price_out=10.0)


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
