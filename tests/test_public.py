"""`import pyptr`: the public names, and what an import costs. And what the workflows put before the public."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import pyptr
from conftest import contract_names

HEAVY = {"httpx2", "rich", "prompt_toolkit", "yaml", "asyncio", "numpy", "pandas"}
HEAVY |= {"pyptr._evaluate", "pyptr._undo", "pyptr._session"}
WORKFLOWS = Path(__file__).parents[1] / ".github/workflows"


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


def test_the_site_is_deployed_from_main_alone():
    workflow = yaml.safe_load((WORKFLOWS / "docs.yml").read_text())
    jobs, main = workflow["jobs"], "github.ref == 'refs/heads/main'"  # of a pull request it is refs/pull/<n>/merge
    assert set(workflow[True]) == {"push", "pull_request", "workflow_dispatch"}  # YAML reads the key `on` as true
    (upload,) = [step for step in jobs["build"]["steps"] if "upload-pages-artifact" in step.get("uses", "")]
    assert upload["if"] == jobs["deploy"]["if"] == main and jobs["deploy"]["needs"] == "build"
    assert workflow["permissions"] == {"contents": "read"} and "permissions" not in jobs["build"]
    assert jobs["deploy"]["permissions"] == {"pages": "write", "id-token": "write"}
    # Two runs for main wait for each other, and none is cancelled in the middle of a deploy.
    rules = workflow["concurrency"]
    assert rules["group"] == "docs-${{ github.ref }}"
    assert rules["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"


def test_pypi_gets_no_file_without_an_attestation():
    """A published version takes none afterwards."""
    job = yaml.safe_load((WORKFLOWS / "release.yml").read_text())["jobs"]["pypi"]
    setup, publish = job["steps"]
    assert "--preview-features pypi-attestations --attestations always" in publish["run"]
    assert setup["with"]["version"] and job["permissions"]["id-token"] == "write"  # another uv may drop the preview


@pytest.mark.parametrize("there", [False, True])
def test_a_release_has_the_files_and_the_text_of_its_version(tmp_path, there):
    """Also when its tag was deleted and pushed again: GitHub had made it a draft."""
    step = yaml.safe_load((WORKFLOWS / "release.yml").read_text())["jobs"]["github"]["steps"][-1]
    sections = "# Changelog\n\n## 0.2.0\n\nLater.\n\n## 0.1.0\n\nThe first.\n\n### Limits\n\nSome.\n\n## 0.1.0rc1\n\nEarlier.\n"
    (tmp_path / "all.md").write_text(sections)
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist/a.whl").touch()
    gh = f'echo "$*" >> calls\ncase "$1 $2" in api*) cat all.md;; "release view") exit {int(not there)};; esac'
    for name, code in {"gh": gh, "curl": "printf 404"}.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{code}\n")
        (tmp_path / name).chmod(0o755)
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "GITHUB_REF_NAME": "v0.1.0", "GH_REPO": "o/r"}
    subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, env=env, check=True)
    asked, _, *made, upload, edit = (tmp_path / "calls").read_text().splitlines()
    assert "repos/o/r/contents/docs/changelog.md?ref=v0.1.0" in asked
    assert made == ["release create v0.1.0 --verify-tag --draft"] * (not there)
    assert upload == "release upload v0.1.0 dist/a.whl --clobber"
    assert edit == "release edit v0.1.0 --draft=false --title pyptr 0.1.0 --notes-file notes.md"
    assert (tmp_path / "notes.md").read_text().strip() == "The first.\n\n### Limits\n\nSome."
