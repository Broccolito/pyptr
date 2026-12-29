"""The suite's own promise: what a test leaves in pyptr is gone before the next one, in one process and any order."""

import os
import sys

import pyptr
from pyptr import _config, _plugins, _providers, _registry, _replaying, _store
from pyptr._mcp import client
from pyptr._tools import proc


def test_what_a_test_leaves_is_taken_back(pristine):
    @pyptr.tool
    def weigh(x: int) -> int:
        """Weigh."""
        return x

    class Sample:
        pass

    pyptr.describer(Sample)(lambda x: "a sample")
    pyptr.provider("lab", lambda record: None)
    pyptr.config(mode="plan", scope="session")
    pyptr.peter("Go", ns={}, model=pyptr.fake("Done."))
    _plugins.chosen.append("folder")
    _replaying.played.set("a turn")
    os.environ["LAB_NOTE"] = "left"
    sys.ps1 = ">>> "
    assert "a sample" in pyptr.describe(Sample()) and "weigh" in _registry.tables["tool"]
    assert "lab" in _providers.registered and _store.spent.rows and _store._last is not None

    pristine.restore()
    assert "a sample" not in pyptr.describe(Sample()) and "weigh" not in _registry.tables["tool"]
    assert not _providers.registered and not _store.spent.rows and _store._last is None
    assert not _plugins.chosen and _replaying.played.get() is None and not hasattr(sys, "ps1")
    assert "LAB_NOTE" not in os.environ
    assert _config.get("mode") == _config.DEFAULTS["mode"]


def test_the_state_is_found_without_a_list(pristine):
    """A module that keeps something new is covered: these were not named anywhere."""
    for kept in (client._pool, proc._jobs, _registry.tables["tool"], _providers.registered, _store.live):
        assert id(kept) in pristine.contents
    assert not hasattr(sys, "ps1") and not client._pool and not proc._jobs
