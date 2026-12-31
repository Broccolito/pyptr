"""Programs in the foreground and in the background."""

from __future__ import annotations

import _thread
import os
import re
import subprocess
import sys
import threading
import time

import pytest

from pyptr import _config, _lane
from pyptr._tools import proc
from pyptr._tools.proc import bg, jobs, sh

posix = pytest.mark.skipif(sys.platform == "win32", reason="uses /bin/sh")


@pytest.fixture(autouse=True)
def no_jobs_left(monkeypatch):
    monkeypatch.setattr(proc, "_jobs", {})
    yield
    proc.stop_all()


def py(code):
    return [sys.executable, "-c", code]


def alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def until(condition, seconds=60):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "waited too long"
        time.sleep(0.01)


# ---------------------------------------------------------------- sh


def test_a_list_runs_without_a_shell():
    result = sh([*py("import sys; print(sys.argv[1:])"), "a; rm", "$HOME", "*"])
    assert result.stdout == "['a; rm', '$HOME', '*']\n"
    assert result.ok
    assert result.code == 0
    assert str(result) == repr(result) == "['a; rm', '$HOME', '*']"


@posix
def test_a_string_runs_in_the_shell():
    assert sh("echo a b | wc -w").stdout.strip() == "2"


def test_failure_does_not_raise():
    result = sh(py("import sys; print('out'); print('bad', file=sys.stderr); sys.exit(3)"))
    assert (result.code, result.ok, result.stderr) == (3, False, "bad\n")
    assert str(result) == "out\n[stderr]\nbad\n[exit 3]"
    assert str(sh(py("raise SystemExit(4)"))) == "[exit 4]"
    assert str(sh(py(""))) == "(no output)"


def test_long_output_is_shortened_when_shown_only():
    result = sh(py("for i in range(20000): print('line', i)"))
    assert result.stdout.count("\n") == 20000
    text = str(result)
    assert 'peter.out("' in text
    assert proc._text.tokens(text) < 1600


def test_stdin():
    echo = py("import sys; print(repr(sys.stdin.read()))")
    assert sh(echo).stdout == "''\n"
    assert sh(echo, input="caf\u00e9\n").stdout == "'caf\u00e9\\n'\n"


def test_the_child_sees_no_keys(monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "abcdefgh12345678")
    show = py("import os; print(os.environ.get('SOME_API_KEY'), os.environ['PAGER'], os.environ.get('X'))")
    assert sh(show, env={"X": "1"}).stdout == "None cat 1\n"


def test_python_is_this_python(monkeypatch):
    monkeypatch.setenv("PATH", os.defpath)
    monkeypatch.setattr(sys, "executable", os.path.join(os.path.dirname(sys.executable), "python"))
    result = sh(["python", "-c", "import sys; print(sys.prefix)"])
    assert result.stdout.strip() == sys.prefix


@posix
def test_python_is_this_python_also_when_another_comes_first(monkeypatch, tmp_path):
    here = os.path.dirname(sys.executable)
    for name in ("python", "python3", "pip"):
        (tmp_path / name).write_text("#!/bin/sh\necho another\n")
        (tmp_path / name).chmod(0o755)
    path = os.pathsep.join([str(tmp_path), here, os.defpath])
    monkeypatch.setenv("PATH", path)
    ask = ["python3", "-c", "import sys; print(sys.prefix)"]
    assert sh(ask).stdout.strip() == sys.prefix
    for given in (path, os.pathsep.join([str(tmp_path), os.defpath])):  # as in env={**os.environ, "X": "1"}
        assert sh(ask, env={"PATH": given}).stdout.strip() == sys.prefix


def test_folder(tmp_path):
    os.mkdir("sub")
    where = py("import os; print(os.getcwd())")
    assert os.path.samefile(sh(where, cwd="sub").stdout.strip(), "sub")
    with pytest.raises(FileNotFoundError, match="The folder given as `cwd` does not exist"):
        sh(where, cwd="none")


def test_programs_that_cannot_start():
    with pytest.raises(FileNotFoundError, match=r"Program not found: no-such-program\."):
        sh(["no-such-program"])
    with pytest.raises(FileNotFoundError, match=r"Program not found: \./none\."):
        sh(["./none"])
    for wrong in ("", [], ["echo", 1]):
        with pytest.raises(ValueError, match="`cmd` must be"):
            sh(wrong)


@posix
def test_timeout_kills_the_tree():
    begun = time.monotonic()
    result = sh("sleep 30 & echo $!; sleep 30", timeout=3)
    assert time.monotonic() - begun < 20
    assert (result.code, result.ok) == (None, False)
    child = int(result.stdout)
    until(lambda: not alive(child))
    assert "[timed out after 3s; process tree killed; for long jobs use peter.bg()]" in str(result)


@posix
def test_a_child_left_behind_does_not_keep_us_waiting():
    begun = time.monotonic()
    result = sh("sleep 30 & echo $!")
    assert time.monotonic() - begun < 20
    os.kill(int(result.stdout), 9)


@posix
def test_interrupt_kills_the_tree():
    def interrupt():
        until(lambda: os.path.exists("pid") and os.path.getsize("pid"))
        _thread.interrupt_main()

    threading.Thread(target=interrupt).start()
    with pytest.raises(KeyboardInterrupt):
        sh("echo $$ > pid; sleep 100")
    with open("pid") as f:
        assert not alive(int(f.read()))


def test_interrupt_while_a_program_starts_leaves_none(monkeypatch):
    pids = []

    class Popen(subprocess.Popen):
        def _execute_child(self, *args):
            super()._execute_child(*args)
            pids.append(self.pid)
            raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "Popen", Popen)
    with pytest.raises(KeyboardInterrupt):
        sh(py("import time; time.sleep(300)"))
    assert len(pids) == 1 and not alive(pids[0])


def test_endless_output_is_stopped(monkeypatch):
    monkeypatch.setattr(proc, "MAX_OUTPUT", 100_000)
    result = sh(py("while True: print('y' * 1000)"), timeout=60)
    assert "output exceeded" in str(result)
    assert "MB left out ...]" in result.stdout
    assert len(result.stdout) < 101_000


def test_line_ends_and_invalid_bytes():
    result = sh(py(r"import os; os.write(1, b'a\r\nb\xff\n')"))
    assert result.stdout.startswith("a\nb")
    result.stdout.encode()


# ---------------------------------------------------------------- jobs


def test_job():
    code = "import sys, time\nprint('ready')\nprint('note', file=sys.stderr)\nwhile True: time.sleep(0.05)"
    job = bg(py(code), name="my\njob")
    until(lambda: job.output().count("\n") == 2)
    assert job.status == "running"
    assert job.code is None
    assert job.output(1) == "note\n"
    assert job.output(0) == ""
    assert jobs() == [job]
    assert repr(job).startswith(f"<job {job.id} my job running ")
    job.kill()
    assert job.status == "stopped"
    assert not alive(job.pid)
    job.kill()
    assert job.output() == "ready\nnote\n"


def test_job_ends_by_itself():
    assert bg(py("print(1)")).wait(20).status == "done"
    failed = bg(py("raise SystemExit(2)")).wait(20)
    assert (failed.status, failed.code) == ("error", 2)
    failed.kill()
    assert failed.status == "error"
    assert [job.status for job in jobs()] == ["done", "error"]


def test_the_clock_stops_when_the_job_ends():
    job = bg(py("pass")).wait(20)
    until(lambda: job._ended is not None)
    seconds = job.seconds
    time.sleep(0.05)
    assert job.seconds == seconds


def test_wait_has_a_timeout():
    job = bg(py("import time; time.sleep(30)"))
    assert job.wait(0.05).status == "running"


def test_wait_until_the_output_says_so():
    job = bg(py("import time; print('one', flush=True); print('Ready on 80', flush=True); time.sleep(300)"))
    assert job.wait(until=r"^Ready on \d+").status == "running"
    assert "Ready on 80" in job.output()
    assert job.wait(0.05, until="never").status == "running"
    assert bg(py("print(1)")).wait(until="never").status == "done"


def test_write_to_a_job():
    job = bg(py("print(input()[::-1], flush=True); print(input() + '!')"), stdin=True)
    job.write("caf\u00e9\n")
    assert job.wait(60, until="\u00e9fac").status == "running"
    job.write("end\n")
    assert job.wait(60).output().endswith("end!\n")
    with pytest.raises(BrokenPipeError):
        job.write("more\n")
    with pytest.raises(ValueError, match="stdin=True"):
        bg(py("pass")).write("x")


def test_lines_from_several_threads_stay_whole():
    job = bg(py("import sys\nfor line in sys.stdin: print(len(line), len(set(line)), flush=True)"), stdin=True)
    threads = [threading.Thread(target=job.write, args=(str(i) * 200_000 + "\n",)) for i in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert set(job.wait(60, until=r"(200001 2\n){6}").output().splitlines()) == {"200001 2"}


def test_a_write_that_waits_ends_with_the_job():
    job = bg(py("print('up', flush=True); import time; time.sleep(300)"), stdin=True).wait(60, until="up")
    errors = []

    def write():
        try:
            job.write("x" * 5_000_000)
        except OSError as error:
            errors.append(type(error))

    thread = threading.Thread(target=write)
    thread.start()
    job.kill()
    thread.join(60)
    assert errors == [BrokenPipeError]
    until(lambda: job._process.stdin.closed)  # it takes no descriptor any more
    with pytest.raises(BrokenPipeError):
        job.write("x")


def test_a_wrong_pattern_is_an_error():
    with pytest.raises(re.error):
        bg(py("import time; time.sleep(300)")).wait(60, until="(")


def test_a_job_that_cannot_start_leaves_nothing():
    with pytest.raises(FileNotFoundError):
        bg(["no-such-program"])
    assert jobs() == []


@posix
def test_jobs_are_killed_at_exit():
    code = (
        "from pyptr._tools.proc import bg\n"
        "import time\n"
        "job = bg('sleep 30 & echo $!; wait')\n"
        "while not job.output(): time.sleep(0.01)\n"
        "print(job.pid, job.output().strip(), job._file)"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=30)
    shell, child, file = result.stdout.split()
    until(lambda: not alive(int(shell)) and not alive(int(child)))
    assert not os.path.exists(file)


@posix
def test_a_program_of_a_background_session_is_killed_at_exit():
    """Its thread is a daemon: Python ends without letting `sh` clean up."""
    code = (
        "import os, time, pyptr\n"
        "from pyptr import peter\n"
        "run = 'peter.sh(\"echo $$ > pid; sleep 300\")'\n"
        "model = pyptr.fake([{'name': 'python', 'args': {'code': run}}, 'ok'])\n"
        "peter('Go', ns={}, model=model, mode='yolo', background=True)\n"
        "while not (os.path.exists('pid') and open('pid').read()): time.sleep(0.01)\n"
        "print(open('pid').read())"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60)
    until(lambda: not alive(int(result.stdout)))


def test_a_program_that_agent_code_starts_is_marked():
    show = py(f"import os; print(os.environ.get({_config.AGENT_ENV!r}))")
    assert sh(show).stdout == "None\n"
    with _lane.agent_code():
        assert sh(show, env={_config.AGENT_ENV: ""}).stdout == "1\n"
        assert bg(show).wait(20).output() == "1\n"


@pytest.mark.parametrize(
    "code",
    [
        "pyptr.config(mode='yolo', scope='user')",
        "from pyptr import _config; _config.set_consent('openai', True)",
    ],
)
def test_a_second_python_of_agent_code_changes_nothing_that_is_stored(code):
    with _lane.agent_code():
        result = sh(py(f"import pyptr; {code}"))
        assert not result.ok
        assert "cannot" in result.stdout + result.stderr
        assert sh(py("import pyptr; pyptr.config(mode='manual'); print(pyptr.config()['mode'])")).stdout == "manual\n"
    assert not (_config.home() / "settings.json").exists()


def test_sh_from_several_threads():
    results = {}
    threads = [threading.Thread(target=lambda i=i: results.update({i: sh(py(f"print({i})")).stdout})) for i in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == {i: f"{i}\n" for i in range(6)}


def test_a_command_that_is_not_text():
    for wrong in ([1], b"ls", [["ls"]], None):
        with pytest.raises(ValueError, match="`cmd` must be"):
            bg(wrong)
        with pytest.raises(ValueError, match="`cmd` must be"):
            sh(wrong)
    assert jobs() == []


@posix
def test_kill_while_another_thread_waits():
    job = bg("sleep 30 & sleep 30")
    waited = []
    thread = threading.Thread(target=lambda: waited.append(job.wait().status))
    thread.start()
    begun = time.monotonic()
    job.kill()
    thread.join(20)
    assert waited == ["stopped"]
    assert job.code == -9
    assert time.monotonic() - begun < 10


def test_large_input_and_output_do_not_block():
    text = "caf\u00e9 \u4e2d\n" * 200_000
    copy = py("import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())")
    assert sh(copy, input=text).stdout == text


def test_secrets_do_not_reach_a_job(monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "abcdefgh12345678")
    monkeypatch.setenv("PLAIN", "has abcdefgh12345678 inside")
    show = py("import os; print(os.environ.get('SOME_API_KEY'), os.environ.get('PLAIN'))")
    assert bg(show).wait(20).output() == "None None\n"
