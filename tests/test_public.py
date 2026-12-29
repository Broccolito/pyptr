"""`import pyptr`: the public names, and what an import costs."""

from __future__ import annotations

import subprocess
import sys

import pytest

import pyptr
from conftest import contract_names

HEAVY = {"httpx2", "rich", "prompt_toolkit", "yaml", "asyncio", "numpy", "pandas"}
HEAVY |= {"pyptr._evaluate", "pyptr._undo", "pyptr._session"}


def fresh(code):
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout


def test_import_loads_nothing_heavy_and_is_quick():
    out = fresh(
        "import sys, time\nbefore = time.process_time()\nimport pyptr\nspent = time.process_time() - before\n"
        "dir(pyptr)\nprint(spent)\nprint(*sys.modules)"
    )
    spent, loaded = out.splitlines()
    assert not HEAVY & set(loaded.split())
    assert float(spent) < 0.05


def test_no_public_name_needs_a_third_party_module():
    out = fresh("import sys, pyptr\nfor name in pyptr.__all__: getattr(pyptr, name)\nprint(*sys.modules)")
    assert not {"httpx2", "rich", "prompt_toolkit", "yaml", "numpy", "pandas"} & set(out.split())


def test_every_public_name_is_there():
    assert len(set(pyptr.__all__)) == len(pyptr.__all__)
    for name in pyptr.__all__:
        assert getattr(pyptr, name) is getattr(pyptr, name) is not None
        assert name in dir(pyptr)
    with pytest.raises(AttributeError, match="no attribute 'peeter'"):
        _ = pyptr.peeter
    assert pyptr.describer is pyptr.describe.register


def test_the_contract_names_every_public_name():
    classes = {name for name, place in pyptr._PUBLIC.items() if place.startswith(("_errors:", "_types:"))}
    assert set(pyptr.__all__) - classes <= contract_names() <= set(pyptr.__all__)


def test_ipython_finds_the_extension():
    assert callable(pyptr.load_ipython_extension) and "load_ipython_extension" not in pyptr.__all__


def test_the_module_can_be_reloaded():
    fresh("import importlib, pyptr\npyptr.peter\nimportlib.reload(pyptr)\nfrom pyptr import peter")


def test_star_import():
    assert "peter" in fresh("from pyptr import *\nprint(sorted(name for name in dir() if name == 'peter'))")
