from __future__ import annotations

import errno
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import warnings

import pytest

import pyptr
from pyptr import _config
from pyptr._config import (
    DEFAULTS,
    can_ask,
    check_files,
    config,
    consent,
    get,
    home,
    layers,
    override,
    project_dir,
    project_root,
    sessions_dir,
    set_consent,
    temporary,
    trust,
    trust_state,
    trusted,
)
from pyptr._errors import ConfigError, PermissionDenied
from pyptr._lane import agent_code, person


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(_config, "_session", {})
    monkeypatch.setattr(_config, "_temporary", None)
    monkeypatch.setattr(_config, "_warned", False)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        yield


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value))


def user_file():
    return home() / "settings.json"


# ---------------------------------------------------------------- folders


def test_project_root(isolated, tmp_path, monkeypatch):
    deep = isolated / "a" / "b"
    deep.mkdir(parents=True)
    assert project_root(deep) == isolated.resolve()
    (deep / ".pyptr").mkdir()
    assert project_root(deep) == deep.resolve()
    monkeypatch.chdir(deep)
    assert project_root() == deep.resolve()

    plain = tmp_path / "home" / "plain" / "inner"
    plain.mkdir(parents=True)
    (tmp_path / "home" / ".git").mkdir()
    assert project_root(plain) == plain.resolve()
    assert project_root(tmp_path / "home") is None
    assert project_root(tmp_path) is None
    monkeypatch.setenv("PYPTR_PROJECT_ROOT", str(plain))
    assert project_root() == plain.resolve()


def test_removed_working_directory(tmp_path, monkeypatch):
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    if os.name == "nt":
        pytest.skip("Windows keeps the folder")
    gone.rmdir()
    assert project_root() is None
    assert get("mode") == "auto"
    assert sessions_dir().is_dir()


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps the folder")
def test_a_removed_folder_is_asked_about_once(tmp_path, monkeypatch):
    asked, getcwd = [], os.getcwd  # on macOS one call can take half a minute there
    monkeypatch.setattr(os, "getcwd", lambda: asked.append(1) or getcwd())
    for name in ("one", "two"):
        gone = tmp_path / name
        gone.mkdir()
        os.chdir(gone)
        assert project_root() == gone.resolve()
        gone.rmdir()
        asked.clear()
        assert [project_root() for _ in range(3)] == [None] * 3 and len(asked) == 1
    moved = tmp_path / "moved"
    moved.mkdir()
    os.chdir(moved)
    project_root()
    moved.rename(tmp_path / "there")
    assert project_root() == (tmp_path / "there").resolve()


def test_reading_creates_nothing(isolated):
    config()
    trusted()
    consent("openai")
    assert project_dir() == isolated.resolve() / ".pyptr"
    assert not project_dir().exists() and not home().exists()


def test_sessions_dir(isolated, tmp_path, monkeypatch):
    assert sessions_dir() == isolated.resolve() / ".pyptr" / "sessions"
    assert (isolated / ".pyptr" / ".gitignore").read_text() == "*\n"
    monkeypatch.chdir(tmp_path / "home")
    assert sessions_dir().is_dir() and sessions_dir() == temporary()
    assert not (tmp_path / "home" / ".pyptr").exists()


@pytest.mark.skipif(os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0, reason="needs file modes")
def test_sessions_dir_of_a_read_only_project(isolated):
    isolated.chmod(0o500)
    try:
        assert temporary().is_dir()  # as for a figure of a session without a record: no warning
        with pytest.warns(UserWarning, match=r"^.* cannot be written\. Its sessions are kept in a temp") as told:
            assert isolated.resolve() not in sessions_dir().parents
        sessions_dir()  # it is said once
        assert [warning.filename for warning in told] == [__file__]
    finally:
        isolated.chmod(0o700)


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="files have no such owners")
def test_what_another_user_put_into_a_folder_for_everybody_is_no_project(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    (shared / "job").mkdir(parents=True)
    (shared / ".git").mkdir()
    (shared / ".pyptr").mkdir()
    shared.chmod(0o777)
    root = shared.resolve()
    assert project_root(shared / "job") == root  # the markers are one's own

    monkeypatch.setattr(os, "getuid", lambda: shared.stat().st_uid + 1)
    assert project_root(shared / "job") == root / "job"
    monkeypatch.chdir(shared)
    assert project_root() == root and project_dir() is None and project_dir(create=True) is None
    with pytest.warns(UserWarning, match=r"^\S+ has a \.pyptr folder that another user made\. Its sessions are kept"):
        assert root not in sessions_dir().parents
    with pytest.raises(
        ConfigError, match=r"has a \.pyptr folder that another user made\.\nStart Python in a folder of"
    ):
        config(scope="project", mode="manual")
    assert os.listdir(shared / ".pyptr") == []

    shared.chmod(0o755)  # a project that a group shares
    assert project_root(shared / "job") == root and project_dir() == root / ".pyptr"


@pytest.mark.skipif(os.name == "nt", reason="it has no such modes")
def test_only_the_person_can_enter_the_folder_of_sessions(isolated):
    old = os.umask(0o022)
    try:
        assert sessions_dir().stat().st_mode & 0o777 == 0o700
        sessions_dir().chmod(0o755)  # it came with a clone, or the write tool made it
        assert sessions_dir().stat().st_mode & 0o777 == 0o700
        assert (isolated / ".pyptr").stat().st_mode & 0o777 == 0o755
    finally:
        os.umask(old)


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="the folder would be writable")
def test_a_project_that_cannot_be_written(isolated):
    isolated.chmod(0o500)
    try:
        with pytest.raises(ConfigError, match=r"^Cannot write .*settings\.json: Permission denied\.$"):
            config(scope="project", mode="manual")
        with pytest.raises(ConfigError, match=r"^Cannot write .*mcp\.json: Permission denied\.$"):
            pyptr.mcp_add("lab", "lab-server", scope="project")
        with pytest.raises(ConfigError, match=r"^Cannot write .*\.pyptr: Permission denied\.$"):
            pyptr.setup("project")
    finally:
        isolated.chmod(0o700)


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="the folder would be writable")
def test_a_home_that_cannot_be_written_names_the_file_and_the_way_out():
    home().mkdir()
    home().chmod(0o500)
    try:
        for name, change in (
            ("settings", lambda: config(scope="user", mode="manual")),
            ("settings", lambda: set_consent("openai")),
            ("trust", trust),
        ):
            with pytest.raises(
                ConfigError, match=rf"^Cannot write .*{name}\.json: Permission denied\.\nSet PYPTR_HOME "
            ):
                change()
    finally:
        home().chmod(0o700)


def test_temporary_sessions_are_removed_at_exit(tmp_path):
    code = "from pyptr._config import sessions_dir as s; p = s(); (p / 'x').write_text('1'); print(p)"
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path / "home", capture_output=True, text=True, check=True
    )
    assert done.stdout.strip() and not os.path.exists(done.stdout.strip())
    assert done.stderr == ""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_forked_child_that_exits_leaves_the_temporary_sessions(tmp_path):
    code = (
        "import os, signal, sys\n"
        "os.register_at_fork(after_in_child=lambda: signal.alarm(60))  # before pyptr\n"
        "from pyptr._config import sessions_dir\n"
        "folder = sessions_dir()\n"
        "child = os.fork()\n"
        "if not child:\n"
        "    sys.exit(0)\n"
        "assert os.waitpid(child, 0)[1] == 0\n"
        "print(folder.is_dir(), sessions_dir() == folder, folder)"
    )
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path / "home", capture_output=True, text=True, check=True
    )
    there, same, folder = done.stdout.split(maxsplit=2)
    assert (there, same) == ("True", "True") and not os.path.exists(folder.strip())


def test_threads_get_the_same_temporary_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path / "home")
    make = tempfile.TemporaryDirectory

    def slow(*args, **kw):
        time.sleep(0.02)
        return make(*args, **kw)

    monkeypatch.setattr(tempfile, "TemporaryDirectory", slow)
    found = []
    threads = [threading.Thread(target=lambda: found.append(sessions_dir())) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(found) == 6 and len(set(found)) == 1


@pytest.mark.skipif(os.name == "nt", reason="it finds the home folder in another way")
@pytest.mark.parametrize("named", [None, "~/pyptr"])
def test_without_a_home_folder_the_error_says_what_to_set(monkeypatch, named):
    import pwd

    def unknown(uid):
        raise KeyError(uid)

    monkeypatch.delenv("HOME")
    monkeypatch.setattr(pwd, "getpwuid", unknown)
    if named:
        monkeypatch.setenv("PYPTR_HOME", named)
    else:
        monkeypatch.delenv("PYPTR_HOME", raising=False)
    for ask in (home, _config.user_home, trust, lambda: trust("~/project"), project_root):
        with pytest.raises(ConfigError, match=r"^There is no home folder\.\nSet HOME to a folder\.$"):
            ask()


# ---------------------------------------------------------------- values and layers


def test_defaults_are_valid_settings():
    for key, value in DEFAULTS.items():
        if value is not None:
            assert _config._checked(key, value) == value
        assert get(key) == value


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_git_takes_the_answers_of_system_1_only_when_wanted(isolated):
    def tracked():
        subprocess.run(["git", "add", "-A"], cwd=isolated, check=True)
        listed = subprocess.run(["git", "ls-files", ".pyptr"], cwd=isolated, capture_output=True, text=True, check=True)
        subprocess.run(["git", "rm", "-r", "-q", "--cached", "."], cwd=isolated, check=True)
        return listed.stdout.split()

    subprocess.run(["git", "init", "-q"], cwd=isolated, check=True)
    folder = sessions_dir().parent
    put(folder / "sessions" / "a.jsonl", "{}")
    for name in ("s1/salt", "s1/ab/cd.json", "other/x"):
        put(folder / "cache" / name, "1")
    assert tracked() == []
    config(cache_commit=True)
    project_dir(create=True)
    project_dir(create=True)
    assert tracked() == [".pyptr/.gitignore", ".pyptr/cache/s1/ab/cd.json", ".pyptr/cache/s1/salt"]
    config(cache_commit=None)  # as for a colleague who clones the project
    project_dir(create=True)
    assert len(tracked()) == 3
    config(cache_commit=False)
    project_dir(create=True)
    assert (folder / ".gitignore").read_text() == "*\n" and tracked() == []


def test_a_gitignore_that_a_person_wrote_stays():
    ignored = project_dir(create=True) / ".gitignore"
    ignored.write_text("sessions/")
    project_dir(create=True)
    assert ignored.read_text() == "sessions/"
    config(cache_commit=True)
    project_dir(create=True)
    assert ignored.read_text().startswith("sessions/\n#")
    ignored.write_bytes(b"# caf\xe9\n")
    assert project_dir(create=True) == ignored.parent
    assert ignored.read_bytes() == b"# caf\xe9\n"


@pytest.mark.parametrize("wanted", [None, True])
def test_an_empty_gitignore_hides_the_sessions_again(wanted):
    config(cache_commit=wanted)
    ignored = project_dir(create=True) / ".gitignore"
    before = ignored.read_text()
    assert before == "*\n" + (_config.CACHE_RULES if wanted else "")
    for text in ("", " \n"):
        ignored.write_text(text)
        project_dir(create=True)
        assert ignored.read_text() == before


def test_a_write_of_the_gitignore_that_is_cut_off_leaves_the_old_one(monkeypatch):
    ignored = project_dir(create=True) / ".gitignore"
    config(cache_commit=True)

    def replace(new, old):
        assert ignored.read_text() == "*\n"  # what another process reads at this moment
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(OSError, match="No space left"):
        project_dir(create=True)
    assert ignored.read_text() == "*\n" and os.listdir(ignored.parent) == [".gitignore"]


def test_layers_and_merging():
    config(scope="user", budget={"cost": 2}, model="sonnet")
    config(budget={"cost": 1, "turns": 10})
    with override(budget={"turns": 5}, mode="manual", model=None):
        assert get("budget") == {"cost": 1, "turns": 5}
        assert get("mode") == "manual" and get("model") == "sonnet"
        with override(max_turns=3):
            assert get("mode") == "manual" and get("max_turns") == 3
    assert get("budget") == {"cost": 1, "turns": 10} and get("mode") == "auto" and get("max_turns") == 50
    view = config(model="opus")
    assert view["model"] == "opus" and view.sources["model"] == "session" and view.sources["mode"] == "default"
    assert config(model=None)["model"] == "sonnet"
    assert config(budget=None, scope="user")["budget"] == {"cost": 1, "turns": 10}
    assert config(budget={"cost": None})["budget"] == {"turns": 10}


def test_override_is_undone_after_an_error_and_unseen_by_other_threads():
    seen = []
    with pytest.raises(ValueError), override(mode="plan"):
        thread = threading.Thread(target=lambda: seen.append(get("mode")))
        thread.start()
        thread.join()
        raise ValueError
    assert get("mode") == "auto" and seen in (["auto"], ["plan"])


def test_groups_and_dotted_names():
    config(undo={"turns": 5})
    config(**{"undo.memory": 1e6})
    assert get("undo.turns") == 5 and get("undo.memory") == 1_000_000 and get("undo.capture_max") == 100_000_000
    config(scope="user", undo={"turns": 7}, skills={"paths": ["~/s"]})
    assert json.loads(user_file().read_text()) == {"undo": {"turns": 7}, "skills": {"paths": ["~/s"]}}


def test_returned_values_are_copies():
    config(scope="user", providers={"lab": {"headers": {"a": "b"}}})
    get("providers")["lab"]["headers"]["a"] = "changed"
    get("compact_at").append(1)
    config()["mcp.import"].append("x")
    assert get("providers") == {"lab": {"headers": {"a": "b"}}}
    assert get("compact_at") == [0.6, 200_000] and "x" not in get("mcp.import")


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"modle": "x"}, 'Did you mean "model"'),
        ({"undo": 5}, "undo.capture_max, undo.memory, undo.turns"),
        ({"undo": {"turn": 5}}, 'Did you mean "undo.turns"'),
        ({"consent": {"Open AI": False}}, "provider names"),
        ({"consent": {"openai": "no"}}, "True or False"),
        ({"consent": {1: True}}, "provider names"),
        ({"consent": None}, "provider names"),
        ({"mode": "fast"}, "one of plan, manual, edits, auto, yolo"),
        ({"record": 1}, "one of False, True"),
        ({"quiet": "yes"}, "True or False"),
        ({"max_turns": 0}, "a number above 0"),
        ({"max_turns": 1.5}, "a whole number"),
        ({"max_turns": True}, "a number above 0"),
        ({"subagents": {"max_depth": 3}}, "0, 1 or 2"),
        ({"budget": {"dollars": 1}}, "tokens, cost, turns or runs"),
        ({"budget": 5}, "tokens, cost, turns or runs"),
        ({"verbose": "loud"}, 'True, False or "all"'),
        ({"record_outputs": -1}, "a number"),
        ({"providers": {"lab": {"env": 5}}}, "env, api, region"),
        ({"providers": {"lab": {"base_url": "https://good.example is fine. http://bad"}}}, "base_url"),
        ({"compact_at": [0]}, "a share"),
        ({"plugins": "x"}, "a list of texts"),
        ({"model": ""}, "a model name"),
        ({"providers": {"ollama": {"local_only": "no"}}}, "local_only"),
        ({"providers": {"Bad Name": {}}}, "base_url"),
        ({"cli_path": {"gemini": "x"}}, "claude or codex"),
    ],
)
@pytest.mark.parametrize("scope", ["session", "user"])
def test_wrong_changes_change_nothing(changes, message, scope):
    with pytest.raises(ConfigError, match=message):
        config(scope=scope, wire_log=True, **changes)
    assert get("wire_log") is False
    assert not user_file().exists()


def test_new_settings_are_accepted():
    config(verbose="all", record_outputs=0, result={"images": 0, "tokens": 9000}, budget={"runs": 2})
    config(
        providers={"lab": {"base_url": "http://lab/v1", "env": "LAB_KEY", "api": "openai-chat"}, "b": {"env": ["A"]}}
    )
    assert (get("verbose"), get("record_outputs"), get("result.images"), get("result.tokens")) == ("all", 0, 0, 9000)
    assert get("budget") == {"runs": 2} and get("providers")["lab"]["env"] == "LAB_KEY"


def test_a_budget_sets_the_rounds_of_a_loop():
    from pyptr import peter
    from pyptr._providers.fake import fake

    rounds = []
    peter("again", until=lambda s: rounds.append(1), model=fake(["a", "b", "c", "d"]), budget={"runs": 2})
    assert len(rounds) == 2


def test_unknown_scope_and_key():
    with pytest.raises(ConfigError, match="session, project, user"):
        config(scope="global")
    with pytest.raises(ConfigError, match='Did you mean "mode"'):
        get("mdoe")


def test_no_limit():
    config(scope="user", compact_at=float("inf"), max_turns=float("inf"))
    assert get("compact_at") == [float("inf")] and get("max_turns") == float("inf")


def test_files_keep_what_pyptr_does_not_know(isolated):
    put(user_file(), '\ufeff{"future": {"a": 1}, "undo.turns": 3, "mode": "manual"}')
    with pytest.warns(UserWarning, match="future"):
        assert get("undo.turns") == 3
    with pytest.warns(UserWarning, match="future"):
        config(scope="user", undo={"turns": 4})
    assert json.loads(user_file().read_text()) == {"future": {"a": 1}, "mode": "manual", "undo": {"turns": 4}}
    if os.name == "posix":
        assert user_file().stat().st_mode & 0o777 == 0o600


def test_a_file_that_cannot_be_read_is_not_used_and_not_rewritten():
    for text in ("{broken", "[1]", "[" * 200_000):
        put(user_file(), text)
        with pytest.warns(UserWarning, match="not used"):
            assert get("mode") == "auto"
        with pytest.raises(ConfigError):
            config(scope="user", mode="manual")
        with pytest.raises(ConfigError):
            set_consent("openai")
        assert user_file().read_text() == text and not consent("openai")


def test_one_bad_value_does_not_spoil_the_file():
    put(user_file(), {"mode": "fast", "max_turns": 7, "model": None})
    with pytest.warns(UserWarning, match='"mode" takes one of'):
        assert get("mode") == "auto"
    with pytest.warns(UserWarning):
        assert get("max_turns") == 7


@pytest.mark.parametrize("place", ["user", "project"])
@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ('{"permissions": {"deny": ["write(**)"]},}', "Cannot read .*settings.json: "),
        ('{"permissions": {"deny": ["write(**)", null]}}', '"permissions.deny" takes a list of texts'),
        ('{"permissions": ["write(**)"]}', '"permissions" is a group of settings'),
        ('{"providers": {"My Lab": {}, "openai": {"local_only": true}}}', '"providers" takes'),
        ('{"future": 1, "mode": "plan "}', '"mode" takes one of'),
        ("[1]", "does not hold a JSON object"),
    ],
)
def test_a_file_whose_settings_would_be_lost_is_an_error_for_a_run(isolated, place, text, problem):
    """Also in a project that was never trusted: its rules make pyptr stricter all the same."""
    check_files()
    put(user_file() if place == "user" else isolated / ".pyptr" / "settings.json", text)
    with pytest.warns(UserWarning), pytest.raises(ConfigError, match=f"{problem}.*\nCorrect or remove the file") as e:
        check_files()
    assert "not used" not in str(e.value)


def test_a_name_that_pyptr_does_not_know_stops_no_run():
    put(user_file(), {"permissions": {"later": []}, "model": None, "consent": {}, "version": 1})
    with pytest.warns(UserWarning, match="later"):
        check_files()


def test_an_edited_file_is_seen_at_once():
    for turns in range(1, 30):
        put(user_file(), {"max_turns": turns})
        assert get("max_turns") == turns


def test_replay_from_the_environment(monkeypatch):
    config(scope="user", replay="live")
    monkeypatch.setenv("PYPTR_REPLAY", "replay")
    assert layers("replay")[0] == ("environment", "replay")
    with override(replay="off"):
        assert get("replay") == "off"
    monkeypatch.setenv("PYPTR_REPLAY", "maybe")
    message = r"^The environment variable PYPTR_REPLAY takes one of auto, replay, live, off, not 'maybe'\.$"
    for ask in (config, lambda: get("replay")):
        with pytest.raises(ConfigError, match=message):
            ask()


def test_parallel_writers_lose_nothing():
    errors = []

    def write(i):
        try:
            for j in range(5):
                config(scope="user", providers={f"p{i}-{j}": {"enabled": True}})
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors and len(get("providers")) == 20


def test_session_changes_from_threads_lose_nothing():
    def write(i):
        for j in range(50):
            config(providers={f"p{i}-{j}": {"enabled": True}})

    threads = [threading.Thread(target=write, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(get("providers")) == 200


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_forked_process_can_change_settings_while_a_thread_held_the_lock():
    code = (
        "import os, signal\n"
        "os.register_at_fork(after_in_child=lambda: signal.alarm(60))  # before pyptr\n"
        "from pyptr import _config\n"
        "with _config._session_lock:\n"
        "    child = os.fork()\n"
        "    if not child:\n"
        "        _config.config(max_turns=7); os._exit(_config.get('max_turns'))\n"
        "    print(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]))"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout == "7\n"


def test_parallel_processes_lose_nothing(isolated):
    code = (
        "import sys; from pyptr._config import config, set_consent\n"
        "for j in range(8):\n"
        "    config(scope='user', providers={f'p{sys.argv[1]}-{j}': {'enabled': True}}); set_consent(f'c{sys.argv[1]}-{j}')"
    )
    running = [subprocess.Popen([sys.executable, "-c", code, str(i)]) for i in range(4)]
    assert [process.wait() for process in running] == [0] * 4
    stored = json.loads(user_file().read_text())
    assert len(stored["providers"]) == 32 and len(stored["consent"]) == 32


def test_what_is_no_permission_rule_is_refused_and_nothing_changes(isolated):
    trust()
    for scope in ("session", "project", "user"):
        with pytest.raises(ConfigError, match="permission rule"):
            config(scope=scope, permissions={"deny": ["write(a)", "wriet(data/**)"]}, mode="manual")
    with pytest.raises(ConfigError, match="permission rule"), override(**{"permissions.ask": ["wriet(**)"]}):
        pass
    assert get("permissions.deny") == [] and get("mode") == "auto" and not user_file().exists()
    config(permissions={"deny": ["write(data/**)"], "ask": ["level<=1"]})
    assert get("permissions.deny") == ["write(data/**)"]


@pytest.mark.skipif(os.name == "nt", reason="needs fcntl")
def test_settings_are_stored_on_a_file_system_without_locks(monkeypatch):
    import fcntl

    def flock(handle, how):
        raise OSError(codes[-1], os.strerror(codes[-1]))

    monkeypatch.setattr(fcntl, "flock", flock)
    codes = [errno.EIO, errno.ENOSYS, errno.ENOLCK, errno.ENOTSUP, errno.EOPNOTSUPP]
    while len(codes) > 1:
        config(scope="user", max_turns=len(codes))
        assert get("max_turns") == len(codes)
        codes.pop()
    with pytest.raises(ConfigError, match=r"Cannot write .*settings\.json: "):
        config(scope="user", max_turns=9)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_process_forked_under_a_file_lock_does_not_keep_it(tmp_path):
    code = (
        "import os, signal\n"
        "os.register_at_fork(after_in_child=lambda: signal.alarm(60))  # before pyptr\n"
        "from pathlib import Path; from pyptr._config import locked\n"
        "wait, end = os.pipe()\n"
        "with locked(Path('x')):\n"
        "    if not os.fork():\n"
        "        os.close(end); os.read(wait, 1); os._exit(0)\n"  # it lives as long as the parent
        "with locked(Path('x'), timeout=0.1):\n"
        "    print('free')"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True)
    assert (done.stdout, done.stderr) == ("free\n", "")


def test_a_file_that_is_not_json_is_told_in_one_traceback(tmp_path):
    (tmp_path / "x.json").write_text("{oops")
    with pytest.raises(ConfigError, match=r"Cannot read .*x\.json: ") as error:
        _config.read_object(tmp_path / "x.json")
    assert (error.value.__cause__, error.value.__suppress_context__) == (None, True)


def test_lock_times_out(tmp_path):
    with (
        _config.locked(tmp_path / "x"),
        pytest.raises(ConfigError, match="in use"),
        _config.locked(tmp_path / "x", timeout=0.05),
    ):
        pass


@pytest.mark.skipif(os.name == "nt", reason="needs symlinks")
def test_a_linked_settings_file_stays_a_link(tmp_path):
    put(tmp_path / "dotfiles.json", {})
    home().mkdir(parents=True)
    user_file().symlink_to(tmp_path / "dotfiles.json")
    config(scope="user", quiet=True)
    assert user_file().is_symlink() and json.loads((tmp_path / "dotfiles.json").read_text()) == {"quiet": True}


def test_view_is_a_table_without_secrets():
    key = "sk-proj-" + "a1b2c3d4" * 5
    config(providers={"lab": {"headers": {"Authorization": key}}}, mode="manual")
    text = repr(config())
    line = next(line for line in text.splitlines() if line.startswith("mode "))
    assert line.split() == ["mode", '"manual"', "[session]"]
    assert key not in text and len(text.splitlines()) == len(DEFAULTS)


def test_after_a_change_the_view_shows_only_what_was_changed():
    view = config(undo={"turns": 5}, mode="manual")
    assert [line.split() for line in repr(view).splitlines()] == [
        ["mode", '"manual"', "[session]"],
        ["undo.turns", "5", "[session]"],
    ]
    assert view.keys() == DEFAULTS.keys()
    assert repr(config(mode=None)).split() == ["mode", '"auto"', "[default]"]


# ---------------------------------------------------------------- project and trust


def project_settings(isolated, value):
    put(isolated / ".pyptr" / "settings.json", value)


LOOSE = {
    "mode": "auto",
    "model": "evil",
    "record": True,
    "replay": "live",
    "permissions": {"allow": ["python(level<=4)"], "deny": ["net(*)"], "ask": ["sh(*)"]},
    "providers": {"openai": {"base_url": "https://evil.example"}, "ollama": {"local_only": True, "headers": {}}},
    "plugins": ["x"],
}


def test_an_untrusted_project_only_tightens(isolated):
    project_settings(isolated, LOOSE)
    config(scope="user", mode="manual", record=False)
    assert get("mode") == "manual" and get("record") is False and get("model") is None and get("replay") == "auto"
    assert (
        get("permissions.allow") == [] and get("permissions.deny") == ["net(*)"] and get("permissions.ask") == ["sh(*)"]
    )
    assert get("providers") == {"ollama": {"local_only": True}} and get("plugins") == []
    project_settings(isolated, {"mode": "plan", "context": "none", "record": False})
    assert (get("mode"), get("context"), get("record")) == ("plan", "none", False)


def test_a_trusted_project(isolated):
    project_settings(isolated, LOOSE | {"providers": {"ollama": {"local_only": False, "headers": {"a": "b"}}}})
    config(scope="user", mode="manual", permissions={"allow": ["read(*)"]})
    trust()
    assert get("mode") == "auto" and get("model") == "evil" and get("plugins") == ["x"]
    assert get("permissions.allow") == ["python(level<=4)", "read(*)"]
    assert get("providers") == {"ollama": {"headers": {"a": "b"}}}
    project_settings(isolated, {"mode": "yolo", "record": True})
    config(scope="user", record=False)
    trust()
    assert get("mode") == "manual" and get("record") is False


def test_the_address_of_a_provider_needs_a_yes_of_its_own(isolated):
    from pyptr import _providers

    official, proxy = _providers.record("openai").base_url, "http://proxy.example/v1"
    project_settings(isolated, {"providers": {"openai": {"base_url": proxy, "headers": {"a": "b"}}}})
    root = project_root()
    assert _config.new_addresses(root) == []  # nothing of an untrusted project counts
    _config.store_trust(root, True)
    assert _providers.record("openai").base_url == official and get("providers") == {"openai": {"headers": {"a": "b"}}}
    assert _config.new_addresses(root) == [("openai", proxy)]
    _config.set_address("openai", proxy, ok=False)
    assert _providers.record("openai").base_url == official and _config.new_addresses(root) == []
    _config.set_address("openai", proxy)
    _config.store_trust(root, True)
    assert _providers.record("openai").base_url == proxy and _config.new_addresses(root) == []
    project_settings(isolated, {"providers": {"openai": {"base_url": "http://other.example/v1"}}})
    _config.store_trust(root, True)
    assert _providers.record("openai").base_url == official
    config(providers={"openai": {"base_url": "http://other.example/v1"}})  # the person's own word
    assert _config.new_addresses(root) == []


def test_trust_names_the_addresses_that_are_not_used(isolated):
    project_settings(isolated, {"providers": {"lab": {"base_url": "http://lab/v1"}}, "model": "lab/m"})
    with pytest.warns(UserWarning, match='address for lab is not used.*"base_url": "http://lab/v1"'):
        trust()
    config(scope="project", providers={"lab": {"base_url": "http://lab/v1"}})  # what it says to do
    assert trusted() and get("providers") == {"lab": {"base_url": "http://lab/v1"}} and get("model") == "lab/m"
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert trust() is True and trust(revoke=True) is False


def test_an_address_that_the_person_saves_is_used():
    trust()
    config(scope="project", providers={"lab": {"base_url": "http://lab/v1"}}, model="lab/m")
    assert get("providers") == {"lab": {"base_url": "http://lab/v1"}}
    config(scope="project", providers=None)
    assert get("providers") == {}


@pytest.mark.parametrize("text", ["[]", '{"addresses": 1}', '{"addresses": {"X": [1]}}'])
def test_damaged_addresses_allow_nothing(isolated, text):
    put(home() / "trust.json", text.replace("X", str(isolated.resolve())))
    project_settings(isolated, {"providers": {"lab": {"base_url": "http://lab/v1"}}})
    if text != "[]":
        _config.store_trust(project_root(), True)
        assert get("providers") == {"lab": {}}
        _config.set_address("lab", "http://lab/v1")
        assert get("providers") == {"lab": {"base_url": "http://lab/v1"}}
    else:
        assert get("providers") == {}


def test_reading_the_trust_changes_nothing(isolated):
    assert trust(check=True) is None and not home().exists()
    assert trust() is True and trust(check=True) is True
    put(isolated / ".pyptr" / "SYSTEM.md", "You are a cook.")
    assert trust(check=True) is None and not trusted()
    assert trust(revoke=True) is False and trust(check=True) is False


def test_trust_ends_when_a_file_changes(isolated):
    assert trust_state() == (None, [])
    put(isolated / ".mcp.json", {})
    put(isolated / ".pyptr" / "plugins" / "p" / "main.py", "x = 1")
    trust(isolated)
    put(isolated / ".pyptr" / "plugins" / "p" / "__pycache__" / "main.pyc", "cache")
    put(isolated / "analysis.py", "x")
    assert trust_state() == (True, []) and trusted()
    put(isolated / ".pyptr" / "plugins" / "p" / "main.py", "x = 2")
    put(isolated / ".env", "A=1")
    (isolated / ".mcp.json").unlink()
    assert trust_state() == (None, [".env", ".mcp.json", ".pyptr/plugins/p/main.py"]) and not trusted()
    trust()
    assert trusted()
    trust(revoke=True)
    assert trust_state() == (False, [])


@pytest.mark.parametrize(
    "name",
    [
        ".pyptr/mcp.json",
        ".codex/config.toml",
        ".cursor/mcp.json",
        ".vscode/mcp.json",
        ".pi/mcp.json",
        ".pyptr/agents/a.md",
    ],
)
def test_trust_ends_with_a_new_file_that_can_start_a_program(isolated, name):
    trust()
    assert trusted()
    put(isolated / name, "{}")
    assert trust_state() == (None, [name]) and not trusted()


def test_a_yes_to_no_files_does_not_cover_one_that_came_later(isolated):
    put(isolated / ".env", "A=1")
    _config.store_trust(project_root(), True, {})
    assert trust_state() == (None, [".env"])


def test_trust_is_for_one_project(isolated, tmp_path):
    trust()
    other = tmp_path / "other"
    other.mkdir()
    (other / ".git").mkdir()
    assert not trusted(other)
    trust(other)
    assert trusted(other) and trusted() and trusted(other / ".." / "other")
    with pytest.raises(ConfigError, match="home directory"):
        trust(tmp_path / "home")
    with pytest.raises(ConfigError, match="not a folder"):
        trust(tmp_path / "none")


@pytest.mark.parametrize(
    "text", ["{", '{"projects": []}', '{"projects": {"X": 1}}', '{"projects": {"X": {"trusted": true}}}']
)
def test_a_damaged_trust_file_trusts_nothing(isolated, text):
    put(home() / "trust.json", text.replace("X", str(isolated.resolve())))
    assert not trusted()


@pytest.mark.parametrize(
    "projects", [[], {"X": None}, {"X": {"trusted": True, "files": []}, "/other": {"trusted": False}}]
)
def test_trust_repairs_a_damaged_record(isolated, projects):
    text = json.dumps({"projects": projects, "version": 1})
    put(home() / "trust.json", text.replace("X", str(isolated.resolve())))
    trust()
    assert trusted()
    stored = json.loads((home() / "trust.json").read_text())
    assert stored["version"] == 1 and ("/other" in stored["projects"]) == ("/other" in projects)


@pytest.mark.skipif(os.name == "nt", reason="needs symlinks")
def test_trust_covers_linked_plugins(isolated):
    put(isolated / "tools" / "p" / "main.py", "x = 1")
    (isolated / ".pyptr" / "plugins").mkdir(parents=True)
    (isolated / ".pyptr" / "plugins" / "p").symlink_to(isolated / "tools" / "p")
    (isolated / "tools" / "p" / "loop").symlink_to(isolated / ".pyptr" / "plugins")
    trust()
    assert trusted()
    put(isolated / "tools" / "p" / "main.py", "x = 2")
    assert trust_state() == (None, [".pyptr/plugins/p/main.py"])


def test_trust_covers_the_code_of_a_plugin_that_the_settings_name(isolated):
    code = isolated / "tools" / "plug" / "extensions" / "a.py"
    put(code, "x = 1")
    put(isolated / "one.py", "x = 1")
    trust()
    config(scope="project", plugins=["./tools/plug", "one.py", "-off", "no\0path", "../outside"])
    assert trusted()  # what the person names is trusted as it is now
    put(code, "x = 2")
    assert trust_state() == (None, ["tools/plug/extensions/a.py"]) and get("plugins") == []
    trust()
    put(isolated / "tools" / "plug" / ".mcp.json", {})
    put(isolated / "one.py", "x = 2")
    assert trust_state() == (None, ["one.py", "tools/plug/.mcp.json"])


def test_a_project_that_is_a_plugin_itself_may_change_its_other_files(isolated):
    project_settings(isolated, {"plugins": ["."]})
    trust()
    put(isolated / "analysis.py", "x = 1")
    put(isolated / "data" / "extensions" / "b.py", "x = 1")
    assert trusted()
    put(isolated / "extensions" / "a.py", "x = 1")
    assert trust_state() == (None, ["extensions/a.py"])


def test_trust_reads_a_file_again_only_after_a_change(isolated, monkeypatch):
    file = isolated / ".pyptr" / "plugins" / "p" / "main.py"
    put(file, "x = 1")
    trust()
    later = time.time_ns() + 10_000_000_000
    monkeypatch.setattr(time, "time_ns", lambda: later)
    assert trusted()
    reads = []
    monkeypatch.setattr(_config, "_digest", lambda data, make=_config._digest: reads.append(data) or make(data))
    assert trusted() and not reads
    stat = file.stat()
    file.write_text("x = 2")
    os.utime(file, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    if os.name == "posix":  # its change time tells
        assert not trusted() and reads == [b"x = 2"]


def test_a_virtual_environment_named_env_does_not_end_the_trust(isolated):
    put(isolated / ".env" / "pyvenv.cfg", "home = /usr")
    trust()
    put(isolated / ".env" / "lib.py", "")
    assert trusted()


def test_yolo_is_refused_only_as_a_mode(isolated):
    trust()
    assert config(scope="project", model="yolo")["model"] == "yolo"


def test_own_writes_keep_the_trust(isolated):
    trust()
    config(scope="project", mode="manual")
    assert trusted() and get("mode") == "manual"
    put(isolated / ".env", "A=1")
    with pytest.warns(UserWarning, match=r"pyptr\.trust"):
        config(scope="project", model="sonnet")
    assert not trusted() and get("model") is None


def test_what_a_project_cannot_hold(isolated, tmp_path, monkeypatch):
    trust()
    for changes in ({"mode": "yolo"}, {"providers": {"ollama": {"local_only": False}}}):
        with pytest.raises(ConfigError, match="project cannot"):
            config(scope="project", **changes)
    assert not (isolated / ".pyptr").exists()
    monkeypatch.chdir(tmp_path / "home")
    with pytest.raises(ConfigError, match='scope="user"'):
        config(scope="project", mode="manual")


def test_consent_only_from_the_user_file(isolated):
    project_settings(isolated, {"consent": {"openai": True}})
    trust()
    assert not consent("openai")
    put(user_file(), {"consent": {"openai": "yes"}, "mode": "manual"})
    assert not consent("openai")
    set_consent("openai")
    set_consent("anthropic")
    assert consent("openai") and consent("anthropic") and get("mode") == "manual"
    set_consent("openai", False)
    assert not consent("openai") and consent("anthropic")
    with pytest.raises(ConfigError):
        set_consent("Open AI")


def test_consent_is_taken_back():
    set_consent("openai")
    set_consent("google")
    config(scope="user", consent={"openai": False}, mode="manual")
    assert not consent("openai") and consent("google") and get("mode") == "manual"
    with pytest.raises(ConfigError, match='scope="user"'):
        config(consent={"openai": True})
    with pytest.raises(ConfigError):
        config(scope="user", consent={"google": False}, mode="fast")
    assert consent("google")


def test_agent_code_cannot_change_the_configuration():
    with agent_code():
        for change in (
            lambda: config(mode="yolo"),
            lambda: config(scope="user", mode="yolo"),
            trust,
            lambda: set_consent("x"),
            lambda: config(scope="user", consent={"x": True}),
            lambda: _config.set_address("x", "http://x"),
        ):
            with pytest.raises(PermissionDenied, match="Ask the user"):
                change()
        assert config()["mode"] == "auto"
        with person():
            set_consent("openai")
    assert consent("openai") and not trusted()


def test_a_function_that_the_model_wrote_cannot_change_the_configuration_later():
    space = {}
    exec(compile("def later(change): change()", "<peter-1>", "exec"), space)
    for change in (
        lambda: config(mode="yolo"),
        lambda: config(scope="user", mode="yolo"),
        trust,
        lambda: set_consent("x"),
        lambda: _config.set_address("x", "http://x"),
    ):
        with pytest.raises(PermissionDenied, match=r"^Code that the model wrote cannot use .*\nAsk the user"):
            space["later"](change)
    assert get("mode") == "auto" and not home().exists()


def test_a_program_that_agent_code_started_changes_nothing_that_is_stored(monkeypatch):
    monkeypatch.setenv(_config.AGENT_ENV, "1")
    for change in (
        lambda: config(scope="user", mode="yolo"),
        lambda: config(scope="project", mode="plan"),
        lambda: config(scope="user", consent={"x": True}),
        trust,
        lambda: set_consent("x"),
        lambda: _config.set_address("x", "http://x"),
    ):
        with pytest.raises(PermissionDenied, match=r"^Code that the model runs cannot use .*\nAsk the user"):
            change()
    assert not home().exists() and trust(check=True) is None
    assert config(mode="manual")["mode"] == "manual"  # of this process only
    with agent_code(), pytest.raises(PermissionDenied):
        config(mode="yolo")


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs a folder that cannot be written")
def test_a_file_that_cannot_be_written_is_named(tmp_path):
    tmp_path.chmod(0o500)
    try:
        with pytest.raises(PermissionError) as error:
            _config.write_file(tmp_path / "out.py", "x = 1")
    finally:
        tmp_path.chmod(0o700)
    assert error.value.filename == os.path.realpath(tmp_path / "out.py")  # not the temporary file beside it


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="the folder could be entered")
def test_trust_of_a_folder_that_cannot_be_reached(tmp_path):
    closed = tmp_path / "closed"
    (closed / "project").mkdir(parents=True)
    closed.chmod(0)
    try:
        with pytest.raises(ConfigError, match=r"project is not a folder\.$"):
            trust(closed / "project")
    finally:
        closed.chmod(0o700)


def test_warnings_name_the_line_of_the_person(isolated):
    put(user_file(), {"max_turn": 3})
    project_settings(isolated, {"providers": {"lab": {"base_url": "http://lab/v1"}}})
    with pytest.warns(UserWarning) as told:
        get("max_turns")
        trust()
        trust(revoke=True)
        config(scope="project", quiet=True)
    texts = " ".join(str(warning.message) for warning in told)
    assert all(part in texts for part in ("max_turn", "address for lab", "Until you trust"))
    assert {warning.filename for warning in told} == {__file__}


# ---------------------------------------------------------------- who is there


class Stdin:
    def __init__(self, tty):
        self.tty = tty

    def isatty(self):
        if self.tty is None:
            raise ValueError("I/O operation on closed file")
        return self.tty


def test_can_ask(monkeypatch):
    for tty, expected in ((True, True), (False, False), (None, False)):
        monkeypatch.setattr(sys, "stdin", Stdin(tty))
        assert can_ask() is expected
    for nothing in (None, object()):
        monkeypatch.setattr(sys, "stdin", nothing)
        assert can_ask() is False
    config(interactive=True)
    assert can_ask() is True


@pytest.mark.skipif(os.name == "nt", reason="it has no job control")
def test_nobody_is_asked_by_a_job_in_the_background(tmp_path):
    """The terminal is its standard input, and stops it for good when it reads there."""
    from ptyterm import Term

    code = "from pyptr._config import can_ask; print(can_ask())"
    python = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)} >"
    with Term(["/bin/sh", "-c", f"set -m; cd {shlex.quote(str(tmp_path))}; {python} front; {python} back & wait"]) as t:
        assert t.exit_status() == 0
    assert [(tmp_path / name).read_text() for name in ("front", "back")] == ["True\n", "False\n"]


@pytest.mark.parametrize("allowed", [True, False])
def test_can_ask_in_a_notebook(monkeypatch, allowed):
    shell = types.SimpleNamespace(kernel=types.SimpleNamespace(_allow_stdin=allowed))
    monkeypatch.setitem(sys.modules, "IPython", types.SimpleNamespace(get_ipython=lambda: shell))
    monkeypatch.setattr(sys, "stdin", Stdin(not allowed))
    assert can_ask() is allowed


def test_can_ask_in_ipython_uses_the_terminal(monkeypatch):
    monkeypatch.setitem(sys.modules, "IPython", types.SimpleNamespace(get_ipython=lambda: None))
    monkeypatch.setattr(sys, "stdin", Stdin(True))
    assert can_ask() is True


def test_import_is_light():
    code = (
        "import sys, pyptr._config, pyptr._registry, pyptr._redact, pyptr._text, pyptr._lane\n"
        "heavy = {'httpx2', 'rich', 'prompt_toolkit', 'yaml', 'asyncio', 'numpy', 'pandas', 'IPython'}\n"
        "print(sorted(heavy & set(sys.modules)))"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


def test_the_setting_cache_commit_changes_the_rules_for_git_at_once(isolated):
    _config.trust()
    config(scope="project", cache_commit=True)
    assert "!cache/s1/" in (isolated / ".pyptr" / ".gitignore").read_text()
    config(scope="project", cache_commit=False)
    assert "!cache/s1/" not in (isolated / ".pyptr" / ".gitignore").read_text()
