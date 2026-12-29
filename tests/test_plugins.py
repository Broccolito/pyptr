"""Plugins: folders and packages, trust, failures that leave nothing behind, and what the listing says."""

from __future__ import annotations

import json
import subprocess
import sys
from types import ModuleType, SimpleNamespace

import pytest

from pyptr import _config, _lane, _loop, _plugins, _providers, _registry, _skills, _team
from pyptr._errors import ConfigError, PermissionDenied
from pyptr._gateway import peter
from pyptr._providers.fake import fake

TOOL = """
from pyptr._registry import command, tool

@tool
def {name}(n: int = 1) -> int:
    "Count {name}."
    return n + 1
"""
GOOD = "---\nname: {0}\ndescription: Does {0}\n---\nDo it."


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    """No plugins of another test; a run prepares its session as the loop does."""
    for name in ("_known", "_told", "_given", "_news"):
        monkeypatch.setattr(_plugins, name, type(getattr(_plugins, name))())
    monkeypatch.setattr(_team, "_defined", {})
    monkeypatch.setattr(_registry, "_tables", dict(_registry._tables))
    monkeypatch.setattr(_providers, "_registered", dict(_providers._registered))
    monkeypatch.setattr("importlib.metadata.entry_points", lambda group: [])
    for_run = _loop._tools.for_run

    def prepared(run):
        run._notices += _plugins.prepare(run.session)
        return for_run(run)

    monkeypatch.setattr(_loop._tools, "for_run", prepared)
    yield
    for name in [name for name in sys.modules if name.startswith("pyptr_plugin_")]:
        del sys.modules[name]


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, "utf-8")
    return path


def plugin(folder, manifest=None, **files):
    """A plugin folder. The names of files have `__` for `/`."""
    if manifest is not None:
        write(folder / "plugin.json", json.dumps(manifest))
    for name, text in files.items():
        write(folder / name.replace("__", "/").replace("_py", ".py").replace("_md", ".md"), text)
    return folder


def user(isolated):
    return isolated.parent / "home/.pyptr/plugins"


def row(name):
    return next(row for row in _plugins.plugins() if row["name"] == name)


def notices(person):
    return [event.data["text"] for event in person.events if event.type == "notice"]


# ---------------------------------------------------------------- folders


def test_a_plugin_of_the_person_loads_with_the_first_session(isolated):
    plugin(
        user(isolated) / "lab",
        {"name": "lab", "version": "1.2", "pyptr": {"api": ">= 1.0, < 2"}},
        extensions__count_py=TOOL.format(name="count_mice"),
        skills__units__SKILL_md=GOOD.format("units"),
        agents__chemist_md=GOOD.format("chemist"),
        prompts__weigh_md="Weigh $1.",
    )
    assert row("lab")["state"] == "found" and "count_mice" not in _registry.tools()  # no code has run
    model = fake([{"name": "count_mice", "args": {"n": 2}}, "ok"])
    s = peter("Go", ns={}, model=model)
    assert s.messages[2].text == "3" and "- units: Does units" in model.requests[0].messages[0].text
    assert "- chemist: Does chemist" in model.requests[0].messages[0].text
    found = row("lab")
    assert (found["state"], found["version"], found["source"], found["error"]) == ("loaded", "1.2", "user", None)
    assert found["registered"] == "tool count_mice, skill units, agent chemist, /weigh"


def test_a_plugin_of_the_project_needs_trust(isolated):
    folder = plugin(isolated / ".pyptr/plugins/lab", extensions__a_py=TOOL.format(name="count_mice"))
    plugin(folder, skills__units__SKILL_md=GOOD.format("units"))
    peter("Go", ns={}, model=fake(["ok"]))
    assert row("lab")["state"] == "untrusted" and "count_mice" not in _registry.tools()
    assert "pyptr.trust()" in repr(_plugins.plugins()) and _skills.resolve("units") is None
    for name in ("lab", "./.pyptr/plugins/lab"):
        with pytest.raises(ConfigError) as caught:
            peter("Go", ns={}, plugins=[name], model=fake(["ok"]))
        assert "pyptr.trust()" in str(caught.value)
    _config.trust()
    peter("Go", ns={}, model=fake(["ok"]))
    assert row("lab")["state"] == "loaded" and "count_mice" in _registry.tools() and _skills.resolve("units")


def test_a_folder_named_in_a_call(isolated, tmp_path):
    plugin(isolated / "lab", extensions__a_py=TOOL.format(name="count_mice"))
    plugin(tmp_path / "far", extensions__a_py=TOOL.format(name="count_rats"))
    with pytest.raises(ConfigError, match="not trusted"):
        peter("Go", ns={}, plugins=["./lab"], model=fake(["ok"]))
    model = fake([{"name": "count_rats", "args": {}}, "ok"])
    assert peter("Go", ns={}, plugins=str(tmp_path / "far"), model=model).messages[2].text == "2"
    _config.trust()
    peter("Go", ns={}, plugins=["./lab"], tools=["count_mice"], model=(model := fake(["ok"])))
    assert "count_mice" in [tool.name for tool in model.requests[0].tools]
    for name, text in (("./none", "no folder"), ("labb", 'Did you mean "lab"')):
        with pytest.raises(ConfigError, match=text):
            peter("Go", ns={}, plugins=[name], model=fake(["ok"]))


def test_the_setting(isolated, tmp_path, person):
    plugin(user(isolated) / "lab", extensions__a_py=TOOL.format(name="count_mice"))
    plugin(tmp_path / "far", extensions__a_py=TOOL.format(name="count_rats"))
    with _config.override(plugins=["-lab", str(tmp_path / "far"), "~nobody/none", "/no\0ne"]):
        for _ in range(2):
            peter("Go", ns={}, model=fake(["ok"]))
        assert row("lab")["state"] == "off" and row("far")["state"] == "loaded"
        assert [text.split("not used: ")[1][:18] for text in notices(person)] == ["There is no folder"] * 2  # said once
        peter("Go", ns={}, plugins=["lab"], model=fake(["ok"]))
        assert row("lab")["state"] == "loaded"


def test_a_path_in_the_settings_starts_at_the_project(isolated, monkeypatch):
    plugin(isolated / "tools/lab", extensions__a_py=TOOL.format(name="count_mice"))
    (isolated / "sub").mkdir()
    _config.trust()
    monkeypatch.chdir(isolated / "sub")
    with _config.override(plugins=["tools/lab"]):
        peter("Go", ns={}, model=fake(["ok"]))
    assert row("lab")["state"] == "loaded"


def test_the_first_of_a_name_is_used(isolated):
    plugin(user(isolated) / "a", {"name": "lab"}, extensions__a_py=TOOL.format(name="first_one"))
    plugin(user(isolated) / "b", {"name": "lab"}, extensions__a_py=TOOL.format(name="second_one"))
    peter("Go", ns={}, model=fake(["ok"]))
    assert [found["state"] for found in _plugins.plugins()] == ["loaded", "hidden"]
    assert "first_one" in _registry.tools() and "second_one" not in _registry.tools()


# ---------------------------------------------------------------- failures


BROKEN = """
import pyptr._registry as registry
from pyptr import _providers, _team

registry.command("lab", lambda chat, args: None)
registry.prompt_block("lab", lambda session: "text")
registry.hook("run_start", lambda event: None)
_providers.register("labmodel", lambda: None)
_team.agent("chemist", system="x")
raise {error}
"""


@pytest.mark.parametrize("error", ["ValueError('no scale')", "SystemExit(3)"])
def test_a_plugin_that_fails_half_way_leaves_nothing(isolated, person, error):
    folder = plugin(
        user(isolated) / "lab",
        extensions__a_py=TOOL.format(name="count_mice"),
        extensions__b_py=BROKEN.format(error=error),
        skills__units__SKILL_md=GOOD.format("units"),
    )
    before = _registry.listing()
    s = peter("Go", ns={}, model=fake(["ok"]))
    assert s.text == "ok" and [x for x in _registry.listing() if x not in before] == []
    assert "labmodel" not in _providers._registered and "chemist" not in _team._defined
    assert not [name for name in sys.modules if name.startswith("pyptr_plugin_")] and not _skills.resolve("units")
    (text,) = notices(person)
    assert text.startswith('The plugin "lab" is not used: ') and error.split("(")[0] in text
    assert row("lab")["state"] == "failed" and row("lab")["registered"] == ""
    peter("Go", ns={}, model=fake(["ok"]))
    assert len(notices(person)) == 1
    peter("Go", ns={}, plugins="lab", model=fake(["ok"]))
    assert len(notices(person)) == 2  # asked for, and still broken
    (folder / "extensions/b.py").write_text("")  # repaired
    peter("Go", ns={}, plugins="lab", model=fake(["ok"]))
    assert row("lab")["state"] == "loaded" and "count_mice" in _registry.tools()


@pytest.mark.parametrize(
    ("manifest", "problem"),
    [
        ("[1]", "not a JSON object"),
        ("{", "cannot be read"),
        ('{"pyptr": {"api": ">= 2"}}', "needs version >= 2"),
        ('{"pyptr": {"api": "< 1.0"}}', "needs version"),
        ("{}", "no skills, agents, prompts or extensions"),
    ],
)
def test_a_manifest_that_cannot_be_used(isolated, manifest, problem):
    write(user(isolated) / "lab/plugin.json", manifest)
    peter("Go", ns={}, model=fake(["ok"]))
    assert problem in row("lab")["error"] and row("lab")["state"] == "failed"


def test_what_cannot_be_read_stops_nothing(isolated):
    names = ["a\0b", "x" * 5000, "\ud800"]
    plugin(user(isolated) / "lab", {"skills": names}, prompts__weigh_md="Weigh $1.")
    assert row("lab")["registered"] == "/weigh"
    user(isolated).chmod(0)
    try:
        assert peter("Go", ns={}, model=fake(["ok"])).text == "ok" and _plugins.plugins() == []
    finally:
        user(isolated).chmod(0o700)


def test_ctrl_c_while_a_plugin_loads(isolated):
    file = plugin(user(isolated) / "lab", extensions__b_py=BROKEN.format(error="KeyboardInterrupt")) / "extensions/b.py"
    with pytest.raises(KeyboardInterrupt):
        peter("Go", ns={}, model=fake(["ok"]))
    assert "labmodel" not in _providers._registered and "chemist" not in _team._defined
    assert row("lab")["state"] == "found"
    file.write_text(TOOL.format(name="count_mice"))
    peter("Go", ns={}, model=fake(["ok"]))
    assert row("lab")["state"] == "loaded"


def test_a_marketplace_is_no_plugin(isolated):
    write(user(isolated) / "shop/.claude-plugin/marketplace.json", "{}")
    assert "marketplace" in row("shop")["error"]


def test_paths_stay_in_the_plugin(isolated):
    write(user(isolated).parent / "outside/units/SKILL.md", GOOD.format("units"))
    manifest = {"skills": ["../../outside", "..\\..\\outside", str(isolated), "mine", 3], "prompts": {"a": 1}}
    plugin(user(isolated) / "lab", manifest, mine__weights__SKILL_md=GOOD.format("weights"))
    assert row("lab")["registered"] == "skill weights"
    assert _plugins.plugins().footer == "lab: a path outside the plugin was ignored."


# ---------------------------------------------------------------- plugins of others


def test_a_plugin_made_for_claude(isolated):
    folder = isolated.parent / "home/.claude/plugins/cache/tools/1.0"
    write(folder / ".claude-plugin/plugin.json", '{"name": "tools", "hooks": {}, "skills": "./more"}')
    write(folder / ".mcp.json", "{}")
    write(folder / "commands/tidy.md", "Tidy $ARGUMENTS.")
    write(folder / "skills/sweep/SKILL.md", GOOD.format("sweep"))
    write(folder / "more/dust/SKILL.md", GOOD.format("dust"))
    write(folder / "agents/helper.md", GOOD.format("helper"))
    old = {"installPath": str(folder.parent / "0.9"), "lastUpdated": "2026-09-01"}
    new = {"installPath": str(folder), "lastUpdated": "2026-10-01"}
    listed = {"version": 2, "plugins": {"tools@market": [old, new]}}
    write(isolated.parent / "home/.claude/plugins/installed_plugins.json", json.dumps(listed))
    assert _plugins.plugins() == []  # only when asked for
    peter("Go", ns={}, plugins=["tools"], model=fake(["ok"]))
    assert row("tools")["registered"] == "skill dust, skill sweep, agent helper, /tools:tidy"
    assert _skills.templates()["tools:tidy"].expand("a.py") == "Tidy a.py."
    assert "its hooks are not used" in _plugins.plugins().footer and "MCP servers" in _plugins.plugins().footer


def entry(name, module, attribute=None):
    def load():
        return sys.modules[module] if attribute is None else getattr(sys.modules[module], attribute)

    return SimpleNamespace(name=name, module=module, dist=SimpleNamespace(version="3.1"), load=load)


def test_installed_packages(isolated, monkeypatch, tmp_path):
    found = ModuleType("lab_plugin")
    found.__file__ = str(write(tmp_path / "lab_plugin/__init__.py", ""))
    write(tmp_path / "lab_plugin/skills/units/SKILL.md", GOOD.format("units"))
    found.setup = lambda: _registry.command("weigh", lambda chat, args: None)
    monkeypatch.setitem(sys.modules, "lab_plugin", found)
    entries = [entry("lab", "lab_plugin", "setup"), entry("gone", "lab_plugin", "missing")]
    monkeypatch.setattr("importlib.metadata.entry_points", lambda group: entries if group == "pyptr.plugins" else [])
    peter("Go", ns={}, model=fake(["ok"]))
    assert row("lab")["registered"] == "command weigh, skill units"
    assert (row("lab")["source"], row("lab")["version"], row("lab")["state"]) == ("package", "3.1", "loaded")
    assert "AttributeError" in row("gone")["error"]


# ---------------------------------------------------------------- limits


def test_code_of_the_model_loads_no_plugin(isolated, tmp_path):
    folder = plugin(tmp_path / "far", extensions__a_py=TOOL.format(name="count_rats"))
    with _lane.agent_code():
        _plugins.load()
        with pytest.raises(PermissionDenied):
            _plugins.load([str(folder)])
    peter("Go", ns={}, model=fake(["ok"]))
    assert "count_rats" not in _registry.tools() and _plugins.plugins() == []  # the refused one is forgotten
    peter("Go", ns={}, plugins=[str(folder)], model=fake(["ok"]))
    with _lane.agent_code():
        _plugins.load(["far", str(folder)])


def test_importing_loads_nothing_heavy():
    code = (
        "import sys, pyptr._team, pyptr._skills, pyptr._plugins\n"
        "heavy = 'httpx2 rich prompt_toolkit yaml asyncio numpy pandas importlib.metadata'.split()\n"
        "print([name for name in heavy if name in sys.modules])\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"
