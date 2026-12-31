"""Run programs: `sh` waits for the result, `bg` starts a job."""

from __future__ import annotations

import atexit
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from pyptr import _config, _lane, _redact, _text
from pyptr._tools.files import resolve
from pyptr._tools.output import cap, clean

MAX_OUTPUT = 64 << 20
SHOWN_TOKENS = 1500  # of a result that is printed
WINDOWS = sys.platform == "win32"

Command = str | Sequence[str]


@dataclass(slots=True, repr=False)
class ShResult:
    """What a program did. Prints as the output and, after a failure, the exit code."""

    stdout: str
    stderr: str
    code: int | None  # None: it did not end by itself
    elapsed: float
    note: str = ""  # why it was stopped

    @property
    def ok(self) -> bool:
        """Whether the program ended with exit code 0."""
        return self.code == 0

    def __str__(self) -> str:
        budget = SHOWN_TOKENS
        parts = []
        errors = clean(self.stderr).strip("\n")
        if errors:
            errors = cap(errors, budget // 4)
            budget -= _text.tokens(errors)
        if output := clean(self.stdout).strip("\n"):
            parts.append(cap(output, budget))
        if errors:
            parts.append(f"[stderr]\n{errors}")
        if self.code != 0:
            parts.append(f"[{self.note or f'exit {self.code}'}]")
        return "\n".join(parts) or "(no output)"

    __repr__ = __str__


def sh(
    cmd: Command,
    *,
    timeout: float | None = None,
    cwd: str | os.PathLike[str] | None = None,
    input: str | None = None,
    env: Mapping[str, str] | None = None,
) -> ShResult:
    """Run a program and wait for it.

    Args:
        cmd: A list runs one program with exactly these arguments, without a shell. A string runs in the
            platform's shell.
        timeout: Seconds after which the program and everything it started are killed.
        cwd: The folder to run in.
        input: Text for its standard input, which is empty otherwise.
        env: Extra environment variables. Variables that hold keys are not passed on by themselves.

    Returns:
        The result, with `stdout`, `stderr`, `code` and `ok`. A failing program does not raise.

    Raises:
        FileNotFoundError: The program or the folder does not exist.

    Examples:
        >>> peter.sh(["git", "status", "--short"])  # doctest: +SKIP
    """
    begun = time.monotonic()
    code: int | None = None
    note = ""
    # files instead of pipes: a child left in the background cannot keep us waiting
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err, tempfile.TemporaryFile() as source:
        if input is not None:
            source.write(input.encode("utf-8", "surrogateescape"))
            source.seek(0)
        process = spawn(cmd, cwd, env, stdin=subprocess.DEVNULL if input is None else source, stdout=out, stderr=err)
        try:
            _waited[process] = os.getpid()
            while (code := process.poll()) is None:
                spent = time.monotonic() - begun
                if timeout is not None and spent >= timeout:
                    note = f"timed out after {timeout:g}s; process tree killed; for long jobs use peter.bg()"
                    break
                if max(os.fstat(f.fileno()).st_size for f in (out, err)) > MAX_OUTPUT:
                    note = "output exceeded 64 MB; process tree killed"
                    break
                time.sleep(min(0.05, 0.001 + spent / 10))
        finally:
            if code is None:
                kill(process)
            _waited.pop(process, None)
        return ShResult(_content(out), _content(err), code, time.monotonic() - begun, note)


def spawn(cmd: Command, cwd: Any, env: Mapping[str, str] | None, **streams: Any) -> subprocess.Popen[bytes]:
    """Start a program in a process group of its own, away from the terminal."""
    if not cmd or not (isinstance(cmd, str) or all(isinstance(arg, str) for arg in cmd)):
        raise ValueError("`cmd` must be a command line or a list of strings that starts with a program.")
    folder = None if cwd is None else resolve(cwd)
    if folder and not folder.is_dir():
        raise FileNotFoundError(f"The folder given as `cwd` does not exist: {folder}")
    environment = _redact.child_env(env)
    if _lane.in_agent():  # a second Python then changes no stored settings
        environment[_config.AGENT_ENV] = "1"
    # `python` and `pip` mean the ones of this process, also when its environment is not activated or comes later
    here = os.path.dirname(sys.executable or "")
    path = environment.get("PATH", os.defpath)
    if here:
        own = {name: shutil.which(name, path=here) for name in ("python", "python3", "pip")}
        listed = here in path.split(os.pathsep)
        if not listed or any(file and file != shutil.which(name, path=path) for name, file in own.items()):
            environment["PATH"] = path = here + os.pathsep + path
    if not isinstance(cmd, str):
        program = cmd[0]
        if not os.path.dirname(program) and not (program := shutil.which(program, path=path) or ""):
            raise FileNotFoundError(f"Program not found: {cmd[0]}.")
        # cmd.exe reads the arguments of a batch file again
        if WINDOWS and program.lower().endswith((".bat", ".cmd")) and re.search(r'[%^&|<>"!\r\n]', "".join(cmd[1:])):
            raise ValueError(f'{cmd[0]} is a batch file and cannot take arguments with any of % ^ & | < > " !')
        cmd = [program, *cmd[1:]]
    group: dict[str, Any] = {"start_new_session": True}
    if WINDOWS:
        group = {"creationflags": 0x08000200}  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    process: Any = subprocess.Popen.__new__(subprocess.Popen)
    try:
        process.__init__(cmd, shell=isinstance(cmd, str), cwd=folder, env=environment, **group, **streams)
    except FileNotFoundError:
        raise FileNotFoundError(f"Program not found: {cmd if isinstance(cmd, str) else cmd[0]}.") from None
    except BaseException:
        if getattr(process, "pid", None) and process.returncode is None:  # a Ctrl-C while it was starting
            kill(process)
        raise
    return process


def kill(process: subprocess.Popen[bytes]) -> None:
    """Kill a program and what it started, and wait briefly until it is gone."""
    try:
        if WINDOWS:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, timeout=10)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        process.kill()
    with suppress(subprocess.TimeoutExpired):
        process.wait(5)


def _content(file: IO[bytes]) -> str:
    """The text of an output file; the middle of a very large one is left out."""
    size = file.seek(0, os.SEEK_END)
    file.seek(0)
    if size <= MAX_OUTPUT:
        return _decode(file.read())
    head = file.read(MAX_OUTPUT * 2 // 5)
    file.seek(size - MAX_OUTPUT * 3 // 5)
    return f"{_decode(head)}\n[... {(size - MAX_OUTPUT) >> 20} MB left out ...]\n{_decode(file.read())}"


def _decode(data: bytes) -> str:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("oem" if WINDOWS else "utf-8", "replace")
    return text.replace("\r\n", "\n")


# ---------------------------------------------------------------- jobs

_jobs: dict[str, Job] = {}
_waited: dict[subprocess.Popen[bytes], int] = {}  # the programs that `sh` waits for, and the process that started them


class Job:
    """A program that runs in the background. Made by `bg`."""

    def __init__(self, cmd: Command, name: str | None, cwd: Any, stdin: bool) -> None:
        self.id = f"j{os.urandom(3).hex()}"
        self.cmd, self._cwd = cmd, str(resolve(cwd or "."))
        handle, file = tempfile.mkstemp(prefix=f"pyptr-{self.id}-", suffix=".log")
        self._file = Path(file)
        try:
            source = subprocess.PIPE if stdin else subprocess.DEVNULL
            self._process = spawn(cmd, cwd, None, stdin=source, stdout=handle, stderr=subprocess.STDOUT)
        except BaseException:
            os.close(handle)
            self._file.unlink(missing_ok=True)
            raise
        os.close(handle)
        program = (cmd.split() or [""])[0] if isinstance(cmd, str) else cmd[0]
        self.name = " ".join((name or os.path.basename(program)).split())[:50]
        self.pid = self._process.pid
        self._begun = time.monotonic()
        self._ended: float | None = None
        self._stopped = False
        self._writing = threading.Lock()
        self._line = ""  # what was sent of a line that has not ended
        self._owner = os.getpid()
        threading.Thread(target=self._watch, name=f"pyptr-{self.id}", daemon=True).start()

    def _watch(self) -> None:
        """Note when the job ends, not when somebody looks."""
        self._process.wait()
        self._ended = time.monotonic()
        if self._process.stdin:
            with self._writing:
                self._process.stdin.close()

    @property
    def status(self) -> str:
        """`running`, `done`, `error` (an exit code other than 0) or `stopped`."""
        code = self._process.poll()
        if self._stopped:
            return "stopped"
        return "running" if code is None else "error" if code else "done"

    @property
    def code(self) -> int | None:
        """The exit code, or None while the job runs."""
        return self._process.poll()

    @property
    def seconds(self) -> float:
        """How long the job ran, or has been running."""
        return (self._ended or time.monotonic()) - self._begun

    def output(self, lines: int | None = None) -> str:
        """What the job wrote so far, standard error included.

        Args:
            lines: Only the last lines.
        """
        with open(self._file, "rb") as f:
            text = clean(_content(f))
        return text if lines is None else "".join(text.splitlines(keepends=True)[-lines:] if lines > 0 else [])

    def wait(self, timeout: float | None = None, *, until: str | None = None) -> Job:
        """Wait until the job ends or the seconds are over, and return the job.

        Args:
            timeout: Most seconds to wait.
            until: Also stop waiting when this regular expression is found in the output.
        """
        begun, seen = time.monotonic(), -1
        while self._process.poll() is None:  # in short pauses, so that a stop reaches every thread
            if until is not None and (size := self._file.stat().st_size) != seen:
                seen = size
                if re.search(until, self.output(), re.MULTILINE):
                    break
            spent = time.monotonic() - begun
            if timeout is not None and spent >= timeout:
                break
            time.sleep(min(0.05 if until is None else 0.5, 0.001 + spent / 10))
        return self

    def write(self, text: str) -> None:
        """Send text to a job that was started with `stdin=True`. A program that reads lines needs the line end.

        Raises:
            ValueError: Its input is not open.
            BrokenPipeError: The job has ended or does not read any more.
        """
        from . import gated

        pipe = self._process.stdin
        if pipe is None:
            raise ValueError("This job has no input: start it with peter.bg(..., stdin=True).")

        def send() -> None:
            data = memoryview(text.encode("utf-8", "surrogateescape"))
            with self._writing:
                if pipe.closed:
                    raise BrokenPipeError("The job has ended.")
                while data:
                    data = data[os.write(pipe.fileno(), data) :]
            self._line = re.split(r"(?<!\\)\n", self._line + text)[-1]

        gated("bg", {"cmd": self.cmd, "cwd": self._cwd, "input": self._line + text}, send)

    def kill(self) -> None:
        """Stop the job and everything it started. An ended job stays as it is."""
        if self._process.poll() is None:
            self._stopped = True
            kill(self._process)

    def __repr__(self) -> str:
        return f"<job {self.id} {self.name} {self.status} {self.seconds:.1f} s pid {self.pid}>"


def bg(cmd: Command, *, name: str | None = None, cwd: str | os.PathLike[str] | None = None, stdin: bool = False) -> Job:
    """Start a program in the background. It is killed when Python exits.

    Do not end the command with `&`: what it leaves behind when it ends is not killed.

    Args:
        cmd: A list of arguments, or a string for the shell, as in `sh`.
        name: A name for the list of jobs. The default is the program.
        cwd: The folder to run in.
        stdin: Open its standard input for `job.write()`. It is empty otherwise.

    Returns:
        The job, with `status`, `output()`, `wait()`, `write()` and `kill()`.

    Raises:
        FileNotFoundError: The program or the folder does not exist.

    Examples:
        >>> job = peter.bg(["python", "-m", "http.server"]).wait(30, until="Serving")  # doctest: +SKIP
    """
    job = Job(cmd, name, cwd, stdin)
    _jobs[job.id] = job
    return job


def jobs() -> list[Job]:
    """The background jobs of this process, oldest first.

    Examples:
        >>> peter.jobs()
        []
    """
    return list(_jobs.values())


@atexit.register
def stop_all() -> None:
    """Kill the jobs and what `sh` still waits for, at exit. A forked child has the lists too, but owns none of them."""
    for process, owner in list(_waited.items()):
        if owner == os.getpid():
            kill(process)
    for job in jobs():
        if job._owner == os.getpid():
            job.kill()
            job._file.unlink(missing_ok=True)
