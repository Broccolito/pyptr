"""Which MCP servers pyptr finds, in its own files and in those of other agents."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import warnings
from pathlib import Path

import pytest

from pyptr import _config, _lane, _mcp, _redact
from pyptr._errors import ConfigError, McpError, PermissionDenied
from pyptr._mcp.config import current, expand, load

AGENTS = ["claude-code", "claude-desktop", "codex", "cursor", "vscode", "pi", "gptr"]


@pytest.fixture(autouse=True)
def places(monkeypatch):
    for name in ("CODEX_HOME", "XDG_CONFIG_HOME", "R_USER_CONFIG_DIR", "APPDATA"):
        monkeypatch.delenv(name, raising=False)
    with _config.override(**{"mcp.import": AGENTS}):
        yield
    _mcp.close_all()


def put(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")


def servers(**entries):
    return {"mcpServers": entries}


def test_import_is_light():
    code = "import sys, pyptr._mcp; print([m for m in sys.argv[1:] if m in sys.modules])"
    heavy = ["httpx2", "rich", "prompt_toolkit", "yaml", "asyncio", "numpy", "pandas", "pyptr._auth"]
    done = subprocess.run([sys.executable, "-c", code, *heavy], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


# ---- placeholders


def test_placeholders(monkeypatch, isolated):
    monkeypatch.setenv("A", "${B}")
    monkeypatch.setenv("B", "wrong")
    assert expand("x ${A} y") == "x ${B} y"
    assert expand("${UNSET:-${workspaceFolder}/d.db}") == f"{isolated.resolve()}/d.db"
    assert expand("${env:B}${UNSET}!") == "wrong!"
    assert expand("${userHome}/x") == f"{Path.home()}/x"
    assert expand("${B:-other} ${UNSET:-{}} ${UNSET:-a{b}") == "wrong {} ${UNSET:-a{b}"
    unset = []
    assert expand("${UNSET}${NOR_THIS:-}${B:-${NOR_THAT}}${ALSO:-${UNSET2}}${workspaceFolder}", unset)
    assert unset == ["UNSET", "UNSET2"]
    assert expand("${input:key} $B {B}") == "${input:key} $B {B}"


@pytest.mark.skipif(os.name == "nt", reason="it finds the home folder in another way")
@pytest.mark.parametrize("ask", [load, lambda: expand("${userHome}")])
def test_without_a_home_folder_the_error_says_what_to_set(monkeypatch, ask):
    import pwd

    def unknown(uid):
        raise KeyError(uid)

    monkeypatch.delenv("HOME")
    monkeypatch.setattr(pwd, "getpwuid", unknown)
    with pytest.raises(ConfigError, match=r"^There is no home folder\.\nSet HOME to a folder\.$"):
        ask()


# ---- reading


def test_codex():
    put(
        Path.home() / ".codex/config.toml",
        """
        [mcp_servers.db]
        command = "db"
        args = ["--port", 8080]
        env_vars = ["K"]
        tool_timeout_sec = 90
        enabled_tools = ["a", "b"]
        disabled_tools = ["b"]
        [mcp_servers.web]
        url = "https://example.com/mcp"
        bearer_token_env_var = "T"
        env_http_headers = {X-Org = "ORG"}
        """,
    )
    found = load()
    db, web = found["db"], found["web"]
    assert (db.transport, db.args, dict(db.env), db.timeout) == ("stdio", ("--port", "8080"), {"K": "${K}"}, 90)
    assert [db.exposed(tool) for tool in "abc"] == ["python", "hidden", "hidden"]
    assert dict(web.headers) == {"X-Org": "${ORG}", "Authorization": "Bearer ${T}"}
    assert web.source == "codex:user" and not web.own


def test_time_units():
    put(Path.home() / ".claude.json", servers(a={"command": "a", "timeout": 30000}))
    put(
        Path.home() / ".cursor/mcp.json",
        servers(b={"command": "b", "timeout": 30000}, c={"command": "c", "timeout": 45}),
    )
    put(
        _config.home() / "mcp.json", servers(d={"command": "d", "timeout": 2000}, e={"command": "e", "timeout": "soon"})
    )
    assert {name: spec.timeout for name, spec in load().items()} == {"a": 30, "b": 30, "c": 45, "d": 2000, "e": 60}


def test_every_agent_is_read(monkeypatch, tmp_path, isolated):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(sys, "platform", "linux")
    put(tmp_path / "xdg/Claude/claude_desktop_config.json", servers(desktop={"command": "1"}))
    put(tmp_path / "xdg/Code/User/mcp.json", {"servers": {"code": {"type": "http", "url": "http://x/mcp"}}})
    put(tmp_path / "xdg/R/gptr/mcp.json", servers(r={"command": "2", "exposure": "r"}))
    put(Path.home() / ".pi/agent/mcp.json", servers(pi={"command": "3"}))
    local = {str(isolated.resolve()): servers(local={"command": "4"}), "/elsewhere": servers(other={"command": "5"})}
    put(Path.home() / ".claude.json", {"projects": local} | servers(claude={"command": "6"}))
    found = {name: spec.source for name, spec in load().items()}
    assert found == {
        "local": "claude-code:local",
        "claude": "claude-code:user",
        "desktop": "claude-desktop:user",
        "code": "vscode:user",
        "pi": "pi:user",
        "r": "gptr:user",
    }
    assert load()["r"].exposure == "python"
    with _config.override(**{"mcp.import": ["pi"]}):
        assert list(load()) == ["pi"]


def test_merging():
    put(
        Path.home() / ".codex/config.toml", '[mcp_servers.same]\ncommand = "x"\n[mcp_servers.tool]\ncommand = "codex"\n'
    )
    put(Path.home() / ".cursor/mcp.json", servers(again={"command": "x", "env": {}}, tool={"command": "cursor"}))
    put(Path.home() / ".pi/agent/mcp.json", servers(cursor_tool={"command": "1"}, tool={"command": "2"}))
    put(_config.home() / "mcp.json", servers(tool={"command": "mine"}))
    found = load()
    assert list(found) == ["tool", "same", "codex_tool", "cursor_tool", "pi_cursor_tool", "pi_tool"]
    assert found["same"].also_in == ("cursor:user",)
    assert found["cursor_tool"].command == "cursor"


def test_a_project_needs_trust(isolated):
    put(".pyptr/mcp.json", servers(db={"command": "project", "trusted": True}, only={"command": "here"}))
    put(".mcp.json", servers(team={"command": "team"}))
    put(_config.home() / "mcp.json", servers(db={"command": "user", "trusted": True}))
    found = load()
    assert found["db"].command == "user" and found["db"].trusted
    assert found["only"].problem[0] == "untrusted"
    with pytest.raises(McpError, match=r"you have not trusted; run pyptr.trust"):
        current("team")
    _config.trust()
    found = load()
    assert found["db"].command == "project" and not found["db"].trusted  # only the user file can vouch for a server
    assert current("team").command == "team"


def test_keys_written_in_the_files_are_known_to_redaction(isolated):
    put(
        _config.home() / "mcp.json", servers(a={"command": "a", "env": {"DB_PASS": "two words 1", "MODE": "ordinary1"}})
    )
    put(
        Path.home() / ".cursor/mcp.json",
        servers(b={"url": "http://x", "headers": {"X-Api-Key": "q8Vtq8Vt", "Authorization": "Lab m4Kpm4Kp"}}),
    )
    put(".mcp.json", servers(c={"command": "c", "env": {"API_KEY": "treatment", "B_TOKEN": "${B:-placeholder}"}}))
    load()
    shown = _redact.redact("two words 1, ordinary1, q8Vtq8Vt, m4Kpm4Kp, Lab, treatment, placeholder")
    assert shown == (
        "[secret:DB_PASS], ordinary1, [secret:X-Api-Key], [secret:Authorization], Lab, treatment, placeholder"
    )  # a project without trust cannot have words replaced
    _config.trust()
    load()
    assert _redact.redact("treatment, ${B:-placeholder}") == "[secret:API_KEY], ${B:-placeholder}"


def test_keys_in_an_address_are_known_to_redaction(isolated):
    url = "http://x/mcp?profile=ordinary1&api_key={}&exaApiKey=m4K%2Fp+m4Kp&empty#top"
    put(Path.home() / ".claude.json", servers(a={"url": url.format("q8Vtq8Vt")}, b={"url": "http://[broken?token="}))
    put(".mcp.json", servers(c={"url": url.format("treatment")}, d={"url": "http://x?token=${T:-placeholder}"}))
    load()
    assert _redact.redact(f"{url.format('q8Vtq8Vt')} m4K/p+m4Kp treatment") == (
        "http://x/mcp?profile=ordinary1&api_key=[secret:api_key]&exaApiKey=[secret:exaApiKey]&empty#top "
        "[secret:exaApiKey] treatment"
    )  # a project without trust cannot have words replaced
    _config.trust()
    load()
    assert _redact.redact("treatment ${T:-placeholder}") == "[secret:api_key] ${T:-placeholder}"


def test_servers_of_plugins(isolated):
    lab = _config.home() / "plugins/lab"
    script = {"command": "${CLAUDE_PLUGIN_ROOT}/serve", "args": ["--db", "${DB}"], "env": {"K": "${K}"}}
    put(lab / ".mcp.json", servers(db=script, mine={"command": "x"}, same={"command": "y"}, odd=[1]))
    put(_config.home() / "mcp.json", servers(mine={"command": "own"}, same={"command": "y"}))
    put(Path.home() / ".cursor/mcp.json", servers(db={"command": "cursor"}))
    put(".pyptr/plugins/bio/.claude-plugin/plugin.json", {"name": "bio", "mcpServers": servers()["mcpServers"]})
    put(".pyptr/plugins/bio/.mcp.json", {"genes": {"url": "http://localhost/mcp"}})
    found = load()
    assert list(found) == ["mine", "same", "db", "lab_mine", "cursor_db"]
    assert found["db"].command == f"{lab.resolve()}/serve" and found["db"].args == ("--db", "${DB}")
    assert found["db"].source == "plugin:lab" and found["db"].problem is None and not found["db"].trusted
    assert found["mine"].command == "own" and found["same"].also_in == ("plugin:lab",)
    assert "db: tools not listed yet" in _mcp.catalog() and "cursor" not in _mcp.catalog()
    _config.trust()
    assert load()["genes"].source == "plugin:bio" and "plugin:bio" in repr(_mcp.mcp())
    with _config.override(plugins=["-lab"]):
        assert list(load()) == ["mine", "same", "genes", "db"]


def test_what_cannot_be_used():
    entries = {
        "off": {"enabled": False},
        "off2": {"command": "x", "disabled": True},
        "old": {"type": "sse", "url": "http://x/sse"},
        "asks": {"command": "x", "env": {"K": "${input:key}"}},
        "empty": {},
        "odd": {"command": "x", "args": "no list", "env": ["no"], "protocol": "x", "toolExposure": 1},
    }
    put(_config.home() / "mcp.json", servers(**entries, text="no object"))
    found = load()
    problems = {name: spec.problem and spec.problem[0] for name, spec in found.items()}
    assert problems == {
        "off": "disabled",
        "off2": "disabled",
        "old": "unsupported (sse)",
        "asks": "needs input",
        "empty": "incomplete",
        "odd": None,
    }
    assert "Streamable HTTP endpoint" in found["old"].problem[1]
    assert (found["odd"].args, found["odd"].protocol, found["odd"].exposure) == ((), "auto", None)


def test_an_unknown_exposure_is_read_as_hidden():
    file, locked = _config.home() / "mcp.json", {"command": "a", "exposure": "locked", "toolExposure": {"rm": "never"}}
    put(file, servers(s=locked, plain={"command": "b"}))
    put(Path.home() / ".claude.json", servers(other=locked | {"command": "c"}))
    with pytest.warns(UserWarning) as seen:
        found = load()
        load()  # the file is as it was
    assert [str(each.message) for each in seen] == [
        f'{file}: the exposure {word!r} is not one of python, direct, deferred, hidden; it is read as "hidden".'
        for word in ("locked", "never")
    ]
    assert (found["s"].exposure, found["s"].tool_exposure) == ("hidden", {"rm": "hidden"})
    assert found["plain"].exposure is None
    assert (found["other"].exposure, found["other"].tool_exposure) == (None, {})
    put(file, servers(plain={"command": "b"}) | {"defaults": {"exposure": "hiden"}})
    with pytest.warns(UserWarning, match="'hiden' is not one of"):
        assert load()["plain"].exposure == "hidden"


def test_defaults_count_in_own_files_only():
    defaults = {"defaults": {"timeout": 5, "exposure": "deferred", "command": "no"}}
    put(_config.home() / "mcp.json", servers(a={"command": "a"}, b={"command": "b", "timeout": 9}) | defaults)
    put(Path.home() / ".cursor/mcp.json", servers(c={"command": "c"}) | defaults)
    assert [(spec.timeout, spec.exposure) for spec in load().values()] == [
        (5, "deferred"),
        (9, "deferred"),
        (60, None),
    ]


def test_odd_values_do_not_end_the_listing():
    put(
        _config.home() / "mcp.json",
        servers(a={"command": "a", "timeout": True, "env": {"A": None, "B": 1}}) | {"defaults": [1]},
    )
    put(Path.home() / ".claude.json", {"projects": [1], "mcpServers": {"b": {"command": ["b"], "cwd": 3, "oauth": []}}})
    put(Path.home() / ".cursor/mcp.json", servers(**{"": {"command": "c"}, "\u00e9 x": {"command": "d"}}))
    found = load()
    assert list(found) == ["a", "b", "", "\u00e9 x"]
    assert dict(found["a"].env) == {"B": "1"} and found["a"].timeout == 60
    assert dir(_mcp.namespace()) == ["a", "b", "t_", "t___x"]
    assert len(repr(_mcp.mcp()).splitlines()) == 6


def test_a_broken_file_is_a_warning():
    put(Path.home() / ".cursor/mcp.json", "{oops")
    put(Path.home() / ".codex/config.toml", "= 1")
    put(_config.home() / "mcp.json", servers(a={"command": "a"}))
    with pytest.warns(UserWarning, match="are not used") as seen:
        assert list(load()) == ["a"]
    assert [each.filename for each in seen] == [__file__] * 2  # the warnings point at the call


def test_a_changed_file_is_read_again():
    file = _config.home() / "mcp.json"
    put(file, servers(a={"command": "a"}))
    assert list(load()) == ["a"]
    put(file, servers(a={"command": "a"}, bb={"command": "b"}))
    assert list(load()) == ["a", "bb"]


# ---- writing


def test_add_and_remove():
    put(_config.home() / "mcp.json", {"note": 1, "mcpServers": {"a": {"command": "a", "extra": 2}}})
    spec = _mcp.mcp_add(
        "web", url="https://x/mcp", headers={"Authorization": "Bearer ${T}"}, exposure="direct", timeout=5
    )
    assert spec == load()["web"]
    written = json.loads((_config.home() / "mcp.json").read_text())
    assert written["note"] == 1 and written["mcpServers"]["a"] == {"command": "a", "extra": 2}
    assert _mcp.mcp_remove("web") is True
    assert _mcp.mcp_remove("web") is False
    assert list(load()) == ["a"]


def test_adding_again_keeps_what_has_no_argument():
    file = _config.home() / "mcp.json"
    kept = {"toolExposure": {"die": "hidden"}, "cwd": "/data", "protocol": "legacy", "oauth": {"clientId": "x"}}
    put(file, servers(s={"command": "a", "enabled": False, "trusted": True, "env": {"A": "1"}} | kept))
    spec = _mcp.mcp_add("s", "a", timeout=30)
    assert spec == load()["s"] and spec.trusted and spec.enabled and spec.timeout == 30
    assert spec.exposed("die") == "hidden" and (spec.cwd, spec.protocol) == ("/data", "legacy") and not spec.env
    spec = _mcp.mcp_add("s", "a", ["--other"])  # another program: the person has not vouched for it
    assert spec == load()["s"] and not spec.trusted and spec.exposed("die") == "hidden"


def test_options_are_given_by_name():
    with pytest.raises(TypeError):
        _mcp.mcp_add("a", "a", [], "http://x")
    with pytest.raises(TypeError):
        _mcp.mcp_remove("a", "project")


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="the folder would be writable")
def test_a_project_that_cannot_be_written(isolated):
    isolated.chmod(0o500)
    try:
        with pytest.raises(ConfigError, match=r"^Cannot write .*mcp\.json: Permission denied\.$"):
            _mcp.mcp_add("lab", "lab-server", scope="project")
    finally:
        isolated.chmod(0o700)


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="files have no such owners")
def test_a_project_folder_of_another_user_stays_as_it_is(isolated, monkeypatch):
    file = Path(".pyptr/mcp.json")
    put(file, servers(theirs={"command": "a"}))
    isolated.chmod(0o777)  # as /tmp is
    monkeypatch.setattr(os, "getuid", lambda: isolated.stat().st_uid + 1)
    before = file.read_bytes()
    for change in (lambda: _mcp.mcp_add("a", "a", scope="project"), lambda: _mcp.mcp_remove("theirs", scope="project")):
        with pytest.raises(ConfigError, match=r"has a \.pyptr folder that another user made\."):
            change()
    assert file.read_bytes() == before and os.listdir(".pyptr") == ["mcp.json"]


def test_adding_to_a_project_keeps_its_trust():
    with pytest.warns(UserWarning, match="once you trust this project") as seen:
        spec = _mcp.mcp_add("db", "db", scope="project")
    assert seen[0].filename == __file__  # the warning points at the call
    assert not spec.startable and Path(".pyptr/.gitignore").read_text() == "*\n"
    _config.trust()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert _mcp.mcp_add("db2", "db2", ["x"], scope="project").startable
    assert _config.trusted()
    put(".mcp.json", servers(new={"command": "new"}))
    with pytest.warns(UserWarning):
        _mcp.mcp_add("db3", "db3", scope="project")
    assert not _config.trusted()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"name": "a b", "command": "x"}, "1 to 64 letters"),
        ({"name": "a", "command": "x", "url": "http://x"}, "either command"),
        ({"name": "a"}, "either command"),
        ({"name": "a", "command": "x", "args": "-y"}, "args is a list"),
        ({"name": "a", "command": "x", "args": [1]}, r"args\[0\] is a text"),
        ({"name": "a", "command": Path("x")}, "command is a text"),
        ({"name": "a", "command": "x", "exposure": "r"}, "exposure is one of"),
        ({"name": "a", "command": "x", "timeout": 0}, "timeout is"),
        ({"name": "a", "command": "x", "scope": "session"}, "scope is"),
        ({"name": "a", "command": "x", "env": {"K": "sk-abcdefghij0123456789abcd"}}, r'env\["K"\] looks like a secret'),
        ({"name": "a", "command": "x", "env": {"API_KEY": "hunter2hunter2"}}, r"write it as a \$\{VAR\}"),
        ({"name": "a", "url": "http://x", "headers": {"X-Api-Key": "hunter2hunter2"}}, "looks like a secret"),
        ({"name": "a", "url": "http://x", "headers": {"Authorization": "Bearer hunter2 ${T}"}}, "looks like a secret"),
        ({"name": "a", "command": "x", "args": ["--key=sk-abcdefghij0123456789abcd"]}, r"args\[0\] looks like"),
        ({"name": "a", "command": "x", "args": ["--api-key=hunter2hunter2"]}, r"args\[0\] looks like"),
        ({"name": "a", "command": "x", "args": ["--token", "hunter2hunter2"]}, r"args\[1\] looks like"),
        ({"name": "a", "command": "x", "env": {"API_KEY": "${K:-hunter2hunter2}"}}, "looks like a secret"),
        ({"name": "a", "command": "x", "env": {"DB_PASS": "hunter2hunter2"}}, "looks like a secret"),
        ({"name": "a", "url": "https://x/mcp?api_key=hunter2hunter2"}, "url looks like a secret"),
    ],
)
def test_add_refuses(args, message):
    with pytest.raises(ConfigError, match=message) as error:
        _mcp.mcp_add(**args)
    assert "hunter2" not in str(error.value) and "sk-abc" not in str(error.value)
    assert not (_config.home() / "mcp.json").exists()


def test_add_takes_what_is_no_secret():
    args = [
        "-y",
        "@scope/token-server",
        "--token-file",
        "/home/me/token.txt",
        "--token=${T}",
        "--no-token",
        "--verbose-output",
    ]
    assert _mcp.mcp_add("a", "npx", args, env={"API_KEY": "${env:K}", "PATH_X": "/a/long/path"}).args == tuple(args)
    assert _mcp.mcp_add("b", url="https://x/mcp?token=${T}&project=laboratory").transport == "http"


def test_a_file_that_is_no_object_stays():
    file = _config.home() / "mcp.json"
    for text in ("[1]", '{"mcpServers": [1]}'):
        put(file, text)
        with pytest.raises(ConfigError):
            _mcp.mcp_add("a", "a")
        assert file.read_text() == text
    put(file, "  \n")
    assert _mcp.mcp_add("a", "a").command == "a"


def test_the_model_cannot_change_the_configuration():
    with _lane.agent_code():
        with pytest.raises(PermissionDenied):
            _mcp.mcp_add("a", "a")
        with pytest.raises(PermissionDenied):
            _mcp.mcp_remove("a")


# ---- the listing


def test_listing_starts_nothing(monkeypatch):
    monkeypatch.setattr(sys.modules["pyptr._mcp.namespace"], "connection", lambda spec: pytest.fail("connected"))
    _mcp.mcp_add("a", "no-such-program")
    put(Path.home() / ".cursor/mcp.json", servers(old={"type": "sse", "url": "http://x"}))
    rows = _mcp.mcp()
    assert rows[0] == {
        "name": "a",
        "source": "pyptr:user",
        "transport": "stdio",
        "era": None,
        "status": "configured",
        "tools": None,
        "exposure": "python",
        "tokens": None,
        "trusted": False,
    }
    assert rows[1]["status"] == "unsupported (sse)"
    assert [row["name"] for row in _mcp.mcp("old")] == ["old"]
    lines = repr(rows).splitlines()
    assert lines[0].split() == list(rows[0]) and lines[-1].startswith("pyptr.mcp(tools=True) lists tools")
    with pytest.raises(McpError, match="No MCP server named b"):
        _mcp.mcp("b")
