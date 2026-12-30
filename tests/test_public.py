"""`import pyptr`: the public names, and what an import costs."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

import pyptr
from conftest import contract_names

HEAVY = {"httpx2", "rich", "prompt_toolkit", "yaml", "asyncio", "numpy", "pandas"}
HEAVY |= {"pyptr._evaluate", "pyptr._undo", "pyptr._session"}


def fresh(code):
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout


def test_import_loads_nothing_heavy_and_is_quick():
    code = (
        "import sys, time\nbefore = time.process_time()\nimport pyptr\nspent = time.process_time() - before\n"
        "dir(pyptr)\nprint(spent)\nprint(*sys.modules)"
    )
    for _ in range(3):  # a busy machine makes one run slow
        spent, loaded = fresh(code).splitlines()
        assert not HEAVY & set(loaded.split())
        if float(spent) < 0.05:
            return
    pytest.fail(f"import pyptr took {spent} s, the third time too")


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


def test_every_public_name_has_a_docstring_of_its_own():
    """A dataclass without one gets its signature, which explains no field."""
    texts = {name: getattr(pyptr, name).__doc__ or "" for name in pyptr.__all__}
    assert not [name for name, text in texts.items() if not text.strip() or text.startswith(f"{name}(")]


def test_the_repr_of_an_image_leaves_out_its_bytes():
    assert len(repr(pyptr.Image(b"x" * 100_000))) < 100


def test_the_contract_names_every_public_name():
    classes = {name for name, place in pyptr._PUBLIC.items() if place.startswith(("_errors:", "_types:"))}
    assert set(pyptr.__all__) - classes <= contract_names() <= set(pyptr.__all__)


def test_a_type_checker_sees_every_public_name():
    tree = ast.parse(Path(pyptr.__file__).read_text(encoding="utf-8"))
    block = next(node for node in tree.body if isinstance(node, ast.If) and ast.unparse(node.test) == "TYPE_CHECKING")
    seen = set()
    for node in block.body:
        if isinstance(node, ast.ImportFrom):
            seen |= {alias.asname or alias.name for alias in node.names}
        elif isinstance(node, ast.Assign):
            seen |= {target.id for target in node.targets if isinstance(target, ast.Name)}
    assert {name for name in seen if name[0] != "_"} == set(pyptr._PUBLIC)


def test_ipython_finds_the_extension():
    assert callable(pyptr.load_ipython_extension) and "load_ipython_extension" not in pyptr.__all__


def test_the_module_can_be_reloaded():
    fresh("import importlib, pyptr\npyptr.peter\nimportlib.reload(pyptr)\nfrom pyptr import peter")


def test_star_import():
    assert "peter" in fresh("from pyptr import *\nprint(sorted(name for name in dir() if name == 'peter'))")
