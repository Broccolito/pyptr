"""`setup()`, `login()`, `logout()` and `load_env()`: everything a person does to make a model usable."""

from __future__ import annotations

import contextlib
import getpass
import os
import re
import shlex
import subprocess
import sys
import warnings
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, TextIO

from . import _auth, _config, _lane, _providers
from ._auth import Dismissed, EnvVariable, shown, typed
from ._errors import ConfigError, NobodyToAsk, PermissionDenied, ProviderError, SetupError, warn
from ._lane import person
from ._providers import ProviderRecord, _catalog
from ._redact import child_env, redact, register_secret

# What a provider needs besides consent. One that is not listed needs its API key ("key"), or, when it was added
# in the settings, an API key if it has one ("key?").
ASKS: dict[str, tuple[str, ...]] = {
    "openrouter": ("browser", "key"),
    "azure": ("url", "key"),
    "bedrock": ("region", "key"),
    "vllm": ("url", "key?"),
    "ollama": (),
    "lmstudio": (),
    "llamacpp": (),
    "claude-code": ("cli",),
    "codex": ("cli",),
}
# command, the help page that must name the word before the status is asked, the word, the status and login commands
_CLI = {
    "claude": (["--help"], "auth", ["auth", "status"], "claude auth login"),
    "codex": (["login", "--help"], "status", ["login", "status"], "codex login"),
}
_CLI_WAIT = 15.0  # seconds for one answer of a CLI
PROJECT_TEXT = """\
<!-- pyptr reads this file as instructions for this project, once you trust it. Keep it short. -->

## Data

- Where the main data sets are, how to load them and how large they are.

## Conventions

- Coding style, preferred packages, naming rules, units.

## Do not

- What the agent must never do in this project.
"""
_BEDROCK = "https://bedrock-runtime.{}.amazonaws.com"


# ---------------------------------------------------------------- asking


class Ask(Protocol):
    """Asks the person. Questions are complete texts; None as an answer means the person cancelled."""

    @property
    def can_prompt(self) -> bool:
        """Whether a person can answer."""

    def confirm(self, q: str, default: bool = False) -> bool:
        """A yes or no question."""

    def secret(self, q: str) -> str | None:
        """An answer that is not shown while it is typed."""

    def text(self, q: str) -> str | None:
        """A line of text."""

    def choose(self, title: str, options: Sequence[str]) -> int | None:
        """The index of the chosen option, from 0."""


class Terminal:
    """Asks on the terminal, or in a notebook's input box."""

    @property
    def can_prompt(self) -> bool:
        return _config.can_ask()

    def confirm(self, q: str, default: bool = False) -> bool:
        answer = (self.text(f"{q} [{'Y/n' if default else 'y/N'}]") or "").strip().lower()
        return default if not answer else answer in ("y", "yes")

    def secret(self, q: str) -> str | None:
        from ._gate import _filters  # held while the filters change, not while the person types

        strict = warnings.catch_warnings(action="error", category=getpass.GetPassWarning)
        with _filters:
            strict.__enter__()
        try:
            return getpass.getpass(f"{q} ")
        except getpass.GetPassWarning:
            raise SetupError(
                "Typing cannot be hidden here, so nothing was read.",
                hint='Save the key in a file and give its path: pyptr.setup("<provider>", key="<file>")',
            ) from None
        except EOFError:
            return ""
        except KeyboardInterrupt:
            return None
        finally:
            with _filters:
                strict.__exit__(None, None, None)

    def text(self, q: str) -> str | None:
        _forget_typed()
        *above, line = q.split("\n")  # a prompt of many lines is garbled by editline and drawn twice by Python 3.13
        try:
            with screen() as out:
                for row in above:
                    print(row, file=out)
                if out is None:
                    return input(f"{line} ")
                print(line, end=" ", file=out, flush=True)
                return sys.stdin.readline().rstrip("\n")
        except EOFError:
            return ""
        except KeyboardInterrupt:
            return None

    def choose(self, title: str, options: Sequence[str]) -> int | None:
        from ._console.grammar import choices

        rows = "\n".join(f"{number:>3}  {option}" for number, option in enumerate(options, 1))
        question = f"{title}\n{rows}\nName or number (blank cancels):"
        while answer := choices(self.text(question) or "", list(options)):
            if answer in options:
                return options.index(answer)
            if (at := _named(answer, options)) is not None:
                return at
            question = f"{answer!r} is none of these. A name, or a number from 1 to {len(options)}; blank cancels:"
        return None


def _named(answer: str, options: Sequence[str]) -> int | None:
    """The one option that has these letters and digits, as in claude-code, else the one that has these words."""
    words = [] if answer.isdecimal() else re.findall(r"\w+", answer.lower())  # a number is a place in the list
    labels = [option.partition(" (")[0].lower() for option in options]
    same = [at for at, label in enumerate(labels) if re.sub(r"\W", "", label) == "".join(words)]
    same = same or [at for at, label in enumerate(labels) if set(words) <= set(re.findall(r"\w+", label))]
    return same[0] if words and len(same) == 1 else None


@contextlib.contextmanager
def screen() -> Iterator[TextIO | None]:
    """The terminal where a person types, when standard output goes elsewhere: nobody sees a question in a file. Also
    when standard error does, where Python's `input()` can write the question."""
    from . import _workspace
    from ._evaluate import real_stdout

    out = None
    with contextlib.suppress(Exception):  # no terminal, or Windows
        shown = real_stdout().isatty() and os.isatty(2)
        if sys.stdin.isatty() and not shown and not hasattr(_workspace.shell(), "kernel"):
            out = open(os.ttyname(sys.stdin.fileno()), "w", errors="replace")  # noqa: SIM115
    with out or contextlib.nullcontext():
        yield out


def _forget_typed() -> None:
    """Drop what was typed before the question: it is no answer to it."""
    with contextlib.suppress(Exception):  # no terminal
        if sys.platform == "win32":
            import msvcrt

            while sys.stdin.isatty() and msvcrt.kbhit():
                msvcrt.getwch()
        else:
            import termios

            termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)


# ---------------------------------------------------------------- setup()


@dataclass(repr=False)
class SetupResult:
    """What `setup()` did. True when the provider is ready; `message` says so in a few lines."""

    ready: bool
    message: str
    provider: str | None = None
    model: str | None = None

    def __bool__(self) -> bool:
        return self.ready

    def __repr__(self) -> str:
        return self.message


def setup(
    what: str | None = None,
    *,
    key: str | os.PathLike[str] | None = None,
    url: str | None = None,
    ack: bool = False,
    scope: str = "user",
    ask: Ask | None = None,
) -> SetupResult:
    """Set up a provider, the default chat model or the System 1 model.

    It asks for what is missing: your consent, the API key (hidden while you type) and, for some providers, an
    address or a model. The provider checks the key before it is saved, which costs nothing. A refused key is not
    saved, and the one you had stays.

    Args:
        what: A provider (`"openai"`), a model to use by default (`"openai/gpt-6.2-sol"`, `"sonnet"`), a System 1
            model (`"jev"`, `"ollama/clef-flash"`, `"emulate:anthropic/claude-haiku-5-5"`), or, together with
            `url`, a name for a server of your own. `"mcp:<server>"` signs in to an MCP server, and `"project"`
            makes `.pyptr/` in this project, with a file for instructions and folders for skills and agents. None
            shows a list.
        key: The path of a file that holds the key, or the key itself, which then stays in your shell or Python
            history.
        url: The address of the provider, without user, password and query, or the AWS region.
        ack: You allow sending prompts and session context to this provider. It replaces the question.
        scope: `"user"` keeps everything for later, `"session"` for this process only, and `"keyring"` puts the key
            into the system's credential store. Consent is always kept.
        ask: How to ask the person. The default is the terminal.

    Returns:
        A result that is true when the provider is ready and prints as a few lines. They say so when the key or a
        server without one could not be checked.

    Raises:
        SetupError: The key is missing or was refused, the provider is unknown, a local server does not answer, or
            nobody can answer a question.
        PermissionDenied: Code that the model wrote passed more than `what`.

    Examples:
        >>> pyptr.setup("openai", key="~/keys/openai.txt", ack=True)
        OpenAI is ready. The key is in auth.json on this computer.
        Default chat model: openai/gpt-6.2-sol
    """
    from ._gate import trusted

    by_agent = _lane.by_agent()
    if by_agent and (ack or scope != "user" or not (key is url is ask is None)):
        raise PermissionDenied(
            "Code that the model runs can only name what to set up. The key, the address and the consent are the "
            "person's to give.",
            hint=f"Ask the user to run: {_command(what)}",
        )
    _auth.check_scope(scope)
    with trusted(), person():  # the person answers and pyptr stores it, also when model code asked for the setup
        try:
            return _setup(what, key, url, ack, scope, ask or Terminal(), by_agent)
        except Dismissed as end:
            return SetupResult(False, f"{str(end).capitalize()}: the setup is not finished.")


def _command(what: str | None, *, url: bool = False, key: bool = True) -> str:
    """The command line that does a setup without questions."""
    options = " --url <address>" * url + " --key <file>" * key
    return f"pyptr setup {shlex.quote(redact(what)) if what else '<provider>'}{options} --ack"


def _names(ref: str) -> tuple[str, str]:
    """The provider and the model ('' for none) in a text such as "jev", "Claude Code" or "openai/gpt-6.2-sol:high"."""
    short, colon, level = ref.strip().partition(":")
    name, _, model = (_catalog.aliases().get(short.lower(), short) + colon + level).partition("/")
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-"), model


def _setup(
    what: str | None,
    key: str | os.PathLike[str] | None,
    url: str | None,
    ack: bool,
    scope: str,
    ask: Ask,
    by_agent: bool,
) -> SetupResult:
    if what is None:
        if not ask.can_prompt:
            raise SetupError("Nobody can answer here.", hint=f"Name the provider: {_command(None)}")
        what, url = _pick(ask, url)
        by_agent = False  # the person has chosen
    if redact(what) != what:
        raise SetupError("That is a key, not a provider.", hint="Run pyptr.setup() to choose the provider.")
    if what == "project" or what.startswith("mcp:"):
        if key is not None or url is not None:
            raise ConfigError(f'pyptr.setup("{what}") takes no key= and no url=.')
        if what != "project" and not ask.can_prompt:
            raise NobodyToAsk(f"{what} needs a person to sign in.", hint="Run it in an interactive Python session.")
        if by_agent and not (ask.can_prompt and ask.confirm(f"The agent wants to set up {what!r}. Go on?")):
            raise Dismissed("cancelled")
        if what == "project":
            return SetupResult(True, _project(ask))
        name = _login_mcp(what, "auto", scope, None, ask)
        return SetupResult(True, f"Stored the credential for {name} in {_auth.storage(name)}.", name)
    emulate = what.startswith("emulate:")
    name, model = _names(what.removeprefix("emulate:"))
    if url is not None:
        url = _full_address(name, url)

    rec = _record(name, url)
    needs = ASKS.get(name, ("key",) if rec.env else () if rec.api == "custom" else ("key?",))
    missing = {
        "ack": not (ack or _agreed(rec)),
        "url": rec.base_url is None and bool({"url", "region"} & set(needs)),
        "key": "key" in needs and key is None and not _has_key(rec),
    }
    if (by_agent or any(missing.values())) and not ask.can_prompt:
        command = _command(what, url=missing["url"] or url is not None, key=missing["key"] or key is not None)
        raise SetupError(
            f"Setting up {rec.label} needs answers, and nobody can give them here.", hint=f"Run: {command}"
        )
    if by_agent and not ask.confirm(f"The agent wants to set up {what!r}. Go on?"):
        raise Dismissed("cancelled")
    _agree(rec, ack, ask)
    # naming a model of a provider that is set up only changes the default
    asking = ask.can_prompt and (missing["url"] or missing["key"] or not model or url is not None)
    if asking and url is None and (url := _ask_address(rec, needs, ask)):
        rec = _record(name, url)
        _agree(rec, ack, ask)  # the new address may be another computer
    lines, more = [], ""
    if "cli" in needs:
        ready, line = _signed_in(rec)
        if not ready:
            return SetupResult(False, line, name)
        lines.append(line)
        if not model:
            ref = f"emulate:{name}" if emulate else name
            more = f'Other models: pyptr.models("{name}"), then model="{ref}/<model>"'
    else:
        given = _read_key(key, rec) if key is not None else _ask_key(rec, needs, ask) if asking else None
        lines.append(_save_provider(rec, given, url, scope))
    place = "session" if scope == "session" else "user"
    chosen, line = _default_model(rec, model, emulate, place, ask)
    return SetupResult(True, "\n".join(filter(None, [*lines, line, more])), name, chosen)


def _project(ask: Ask) -> str:
    """Make what a person may fill in of `.pyptr/`, and offer to trust the project. Existing files stay as they are."""
    folder = _config.project_dir()
    if folder is None:
        if root := _config.project_root():
            raise ConfigError(
                f"{root} has a .pyptr folder that another user made.", hint="Start Python in a folder of your own."
            )
        raise ConfigError("The home directory is not a project.", hint="Start Python in the folder of your project.")
    file, ignored = folder / "PETER.md", folder / ".gitignore"
    with _config.writing(folder):
        _config.project_dir(create=True)
        for name in ("skills", "agents"):
            (folder / name).mkdir(exist_ok=True)
        if not file.exists():
            _config.write_file(file, PROJECT_TEXT)
        rules = ignored.read_text("utf-8", errors="surrogateescape")
        if rules in ("*\n", "*\n" + _config.CACHE_RULES):  # what a person writes can go into Git, sessions cannot
            ours = "*\n!.gitignore\n!PETER.md\n!skills/\n!skills/**\n!agents/\n!agents/**\n"
            _config.write_file(ignored, ours + rules[2:])
    lines = [f"{folder} is ready. Tell the model about your project in {file.name}."]
    question = "Trust this project: use its instructions, settings, skills, agents, plugins and MCP servers?"
    if ask.can_prompt and _config.trust_state()[0] is not True and ask.confirm(question):
        _config.trust()
        lines.append("The project is trusted.")
    return "\n".join(lines)


def _pick(ask: Ask, url: str | None) -> tuple[str, str | None]:
    """The provider the person chooses from the list, with the address of a server of their own."""
    rows = _providers.providers()
    options = [
        row["label"] + (" (installed)" if row["why"].startswith("installed") else " (ready)" if row["ready"] else "")
        for row in rows
    ]
    at = ask.choose("What do you want to set up?", [*options, "Another OpenAI-compatible server"])
    if at is None:
        raise Dismissed("cancelled")
    if at < len(rows):
        return rows[at]["name"], url
    url = url or typed(ask.text("Address, as in https://host/v1:"))
    name = url and typed(ask.text("A short name for it, such as lab:"))
    if not name or not url:
        raise Dismissed("skipped")
    return name, url


def _record(name: str, url: str | None) -> ProviderRecord:
    """The provider as it will be with this address."""
    with _config.override(providers={name: {"base_url": url}} if url else {}):
        return _providers.record(name)


def _full_address(name: str, url: str) -> str:
    """The address as it is saved, checked. For Bedrock a region is enough."""
    url = url.strip()
    if "region" in ASKS.get(name, ()) and re.fullmatch(r"[a-z0-9-]+", url):
        return _BEDROCK.format(url)
    url = shown(url)  # settings are no place for a password
    if not re.fullmatch(r"https?://\S+", url):
        raise SetupError("That is not an address.", hint="Write it in full, as in https://host/v1.")
    return url


def _ask_address(rec: ProviderRecord, needs: Sequence[str], ask: Ask) -> str | None:
    """A new address, or None to keep the current one."""
    if "region" in needs:
        region = re.match(_BEDROCK.replace("{}", "(.+)"), rec.base_url or "")
        question = f"AWS region (blank: {region[1] if region else shown(rec.base_url)}):"
    elif "url" in needs:
        current = shown(rec.base_url)
        kind = "endpoint" if rec.name == "azure" else "address"
        question = f"{rec.label} {kind}{f' (blank: {current})' if current else ''}:"
    else:
        return None
    if answer := typed(ask.text(question)):
        return _full_address(rec.name, answer)
    if not rec.base_url:
        raise Dismissed("skipped")
    return None


def _agreed(rec: ProviderRecord) -> bool:
    return rec.local or _config.consent(rec.name)


def _agree(rec: ProviderRecord, ack: bool, ask: Ask) -> None:
    """Get the person's consent for a provider that is not on this computer, once."""
    if _agreed(rec):
        return
    question = f"Prompts and session context will go to {rec.label}. Allow this from now on?"
    if not ack and not ask.confirm(question):
        raise Dismissed("cancelled")
    _config.set_consent(rec.name)


# ---------------------------------------------------------------- the key


def _current_key(rec: ProviderRecord) -> tuple[str | None, str]:
    """The key in use now, and the environment variable it comes from, '' for a stored one."""
    for name in rec.env:
        value = os.environ.get(name, "").strip()
        if value and not value.startswith("sk-ant-oat"):  # a Claude subscription token, which the API refuses
            return value, name
    return _auth.key_of(rec), ""


def _has_key(rec: ProviderRecord) -> bool:
    return bool(_current_key(rec)[0] or _auth.key_pair(rec))


def _ask_key(rec: ProviderRecord, needs: Sequence[str], ask: Ask) -> str | None:
    """A new key from the person; None to go on with the current one, or without."""
    if not {"key", "key?"} & set(needs):
        return None
    kept = _has_key(rec)
    if "browser" in needs:
        options = ["Sign in with the browser", "Enter an API key"] + ["Keep the current key"] * kept
        at = ask.choose(rec.label, options)
        if at is None:
            raise Dismissed("cancelled")
        if at == 0:
            return _auth.openrouter_key(rec.base_url or "", ask)
        if at == 2:
            return None
    blank = "; blank keeps the current one" if kept else "; blank if it needs none" if "key?" in needs else ""
    answer = typed(ask.secret(f"{rec.label} API key (or the path of a file that holds it{blank}):"))
    if answer:
        return _read_key(answer, rec)
    if not blank:
        raise Dismissed("skipped")
    return None


def _read_key(given: str | os.PathLike[str], rec: ProviderRecord) -> str:
    """The key itself, or the one in the file it names: alone, or as in a `.env` file. Errors never show it."""
    text = os.fspath(given).strip()
    path = os.path.expanduser(text)
    if os.path.isfile(path):
        data = _auth.contents(Path(path))
        text = data.decode("utf-8-sig", "replace").strip()
        if not _auth.is_key(text) or "=" in text.rstrip("="):
            values = {line.variable: line.value for line in _auth.read_env(data)[0] if line.wins}
            text = next((values[name] for name in rec.env if values.get(name)), "" if values else text)
        if not _auth.is_key(text):
            wants = f"alone, or {rec.env[0]}=<key>" if rec.env else "alone"
            raise SetupError(f"That file holds no key for {rec.label}.", hint=f"It must hold the key {wants}.")
    elif (
        isinstance(given, os.PathLike)
        or re.match(r"~|\.{0,2}[/\\]|[A-Za-z]:[/\\]", text)
        or re.search(r"\.\w{3}$", text)
    ):
        raise SetupError("There is no file at that path.")
    elif not _auth.is_key(text):
        raise SetupError("That is not a key: it is empty, or has blanks or letters that keys do not have.")
    register_secret(f"{rec.name} key", text)
    return text


def _save_provider(rec: ProviderRecord, given: str | None, url: str | None, scope: str) -> str:
    """Check the key, then save it and the address. Returns what to tell the person."""
    current, variable = _current_key(rec) if given is None else (given, "")
    if current or not (rec.local or _auth.key_pair(rec)):  # a local server is asked for its models later
        note = _check(rec, current, "" if given else variable or "the stored key")
    else:
        note = "" if rec.local else "The AWS key pair was not checked."
    line = f"{rec.label} is {'saved' if note else 'ready'}."
    if given:
        record = {"type": "api_key", "key": given, "resource": shown(rec.base_url)}
        _auth.store(rec.name, record, scope=scope)
        line += f" The key is in {_auth.storage(rec.name)}."
        used, variable = _current_key(rec)
        if variable and used != given:
            note = f"{variable} is set in the environment and is used instead of the stored key. {note}".rstrip()
    if url:  # after the key: one that cannot be stored leaves the provider as it was
        place = "session" if scope == "session" else "user"
        _config.config(scope=place, providers={rec.name: {"base_url": url}})
    return "\n".join(filter(None, [line, note, _auth.PLAIN_TEXT * _auth.unencrypted(rec.base_url)]))


def _check(rec: ProviderRecord, key: str | None, source: str) -> str:
    """Have the provider list its models, which is free. Returns '' or why the key or the server is unchecked."""
    from ._providers import _http

    if rec.api == "custom":  # only its own code knows how it is asked
        return ""
    url, headers = _providers.listing_request(rec, key)
    if rec.name.startswith("openrouter"):
        url = f"{rec.base_url}/key"  # its model list is public
    try:
        _http.send("GET", url, headers=headers, timeout=15)
    except ProviderError as error:
        # Google and xAI answer 400 to a wrong key
        if error.status in (401, 403) or (error.status == 400 and "api key" in error.message.lower()):
            if not key:
                raise SetupError(f"{rec.label} needs a key.", hint='Give it with key="<file>".') from None
            what = f"{source}." if source else "the key, so it was not saved."
            raise SetupError(f"{rec.label} refused {what}", hint=error.message) from None
        return f"The {'key' if key else 'server'} could not be checked: {error.message}"
    return ""


def checked(rec: ProviderRecord) -> tuple[bool, str]:
    """Whether a provider that is set up takes its key, or its CLI is signed in, and what says so."""
    if "command" in rec.extra:
        return _signed_in(rec)
    source = _providers.status(rec)[1]
    key = _providers.key_for(rec.name)
    return True, (_check(rec, key, source) if key else "") or source


# ---------------------------------------------------------------- Claude Code and Codex


def _signed_in(rec: ProviderRecord) -> tuple[bool, str]:
    """Whether the CLI can be used, and what to say. Its own output, which names the account, is never shown."""
    name, command = rec.extra["command"], _providers.cli_command(rec)
    help_page, word, status, login = _CLI[name]
    known: bool | None = None
    _, text = _run([*command, *help_page])
    if re.search(rf"^\s+{word}\b", text, re.MULTILINE):  # an old CLI would take the words for a prompt
        code, text = _run([*command, *status])
        if name == "claude":
            found = re.search(r'"loggedIn"\s*:\s*(true|false)', text)
            if found and (code, found[1]) in ((0, "true"), (1, "false")):
                known = found[1] == "true"
        elif code == 0 and re.search(r"^Logged in using ", text, re.MULTILINE):
            known = True
        elif code == 1 and re.search(r"^Not logged in", text, re.MULTILINE):
            known = False
    if known is False:
        return False, f"{rec.label} is not signed in. Run this in a terminal, then set it up again: {login}"
    if known is None:
        return True, f"{rec.label} is installed. Its sign-in could not be checked; if a call fails, run: {login}"
    return True, f"{rec.label} is ready. You are signed in."


def _run(command: list[str]) -> tuple[int | None, str]:
    """The exit code and output of a short command; None when it did not finish."""
    try:
        done = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=_CLI_WAIT,
            env=child_env(keep=["CLAUDE_CODE_OAUTH_TOKEN"]),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    return done.returncode, done.stdout.decode("utf-8", "replace")


# ---------------------------------------------------------------- the default model


def _default_model(rec: ProviderRecord, model: str, emulate: bool, place: str, ask: Ask) -> tuple[str | None, str]:
    """Save the default chat or System 1 model. Returns the model and what to tell the person.

    A default the person chose earlier is replaced only when they name a model now.
    """
    named = bool(model) or emulate
    line = f'Choose a model: pyptr.setup("{rec.name}/<model>")'
    if rec.local:
        model, line = _installed(rec, model, ask)
        named = True
    elif not model and not (model := rec.default_model or ""):
        question = "Deployment name"
        if not rec.extra.get("deployment_model"):
            offered = [info.id for info in _providers.models(rec.name, kind="chat")]
            question = "Model name" + (f", such as {', '.join(offered[:3])}" if offered else "")
            line += f'. pyptr.models("{rec.name}"{"" if offered else ", refresh=True"}) lists them.'
        if ask.can_prompt:
            model = typed(ask.text(f"{question} (blank skips):"))
            named = True
    if not model:
        return None, line
    _, info, level = _providers.resolve(f"{rec.name}/{model}")
    ref = info.ref + (f":{level}" if level else "")
    setting, title = "model", "Default chat model"
    if info.kind == "decision" or emulate:
        setting, title = "system1", "System 1 model"
        named = named or info.kind == "decision"
        ref = ref if info.kind == "decision" else f"emulate:{ref}"
    current = _config.get(setting)
    if current and current != ref and not named:
        return None, f'{title}: {current}, as before. To change it: pyptr.setup("{ref}")'
    _config.config(scope=place, **{setting: ref})
    layer, used = _config.layers(setting)[0]
    hidden = f". Here {used} is used: the {layer} settings say so." if used != ref else ""
    return ref, f"{title}: {ref}{hidden}"


def _installed(rec: ProviderRecord, model: str, ask: Ask) -> tuple[str, str]:
    """An installed model of a local server: the named one, or the person's choice; else '' and what to do."""
    try:
        offered = [info for info in _providers.models(rec.name) if info.local]
    except ProviderError as error:
        if error.status is not None:
            raise SetupError(f"{rec.label} did not list its models.", hint=error.message) from None
        if _providers._listening(rec.base_url or ""):
            raise SetupError(error.message, hint=error.hint) from None
        raise SetupError(f"{rec.label} does not answer at {shown(rec.base_url)}. Start it first.") from None
    ids = [info.id for info in offered]
    get = f"Run: ollama pull {model or '<model>'}" if rec.name == "ollama" else "Load a model there first."
    if model:
        if model.removesuffix(":latest") not in [id.removesuffix(":latest") for id in ids]:
            raise SetupError(f"{rec.label} has no model {model}.", hint=get)
        return model, ""
    if not ids:
        raise SetupError(f"{rec.label} has no models.", hint=get)
    if ask.can_prompt:
        labels = [info.id + (" (System 1)" if info.kind == "decision" else "") for info in offered]
        if (at := ask.choose("Default model", labels)) is not None:
            return ids[at], ""
    return "", f'Installed: {", ".join(ids)}. Choose one: pyptr.setup("{rec.name}/<model>")'


# ---------------------------------------------------------------- login() and logout()


@dataclass(repr=False)
class LoginResult:
    """What `login()` did: `status` is stored, skipped or cancelled. True when a credential was stored."""

    status: str
    message: str

    def __bool__(self) -> bool:
        return self.status == "stored"

    def __repr__(self) -> str:
        return self.message


def login(
    provider: str, *, method: str = "auto", scope: str = "user", slot: str | None = None, ask: Ask | None = None
) -> LoginResult:
    """Store a credential for a provider or an MCP server.

    `setup()` does this for providers too, and checks the key. Before anything is typed, the question names where
    the credential is sent and where it is kept.

    Args:
        provider: A provider, or `"mcp:<server>"`.
        method: `"oauth"` signs in through the browser, `"key"` takes a key or token, `"auto"` uses the browser
            where that is possible.
        scope: `"user"` (`auth.json`, readable only by you), `"session"` (this process only) or `"keyring"` (the
            system's credential store).
        slot: For an MCP server started as a command: the variable of its `env` that holds the secret.
        ask: How to ask the person. The default is the terminal.

    Returns:
        A result that is true when a credential was stored.

    Raises:
        SetupError: The provider is unknown, or the sign-in was refused.
        McpError: The MCP server is unknown or cannot be used.
        NobodyToAsk: No person can answer here.
        PermissionDenied: Code that the model wrote called it.

    Examples:
        >>> pyptr.login("mcp:github")
        Stored the credential for mcp:github in auth.json on this computer.
    """
    _auth.refuse_agent("pyptr.login()")
    if method not in ("auto", "oauth", "key"):
        raise ConfigError(f'The method is auto, oauth or key, not "{method}".')
    _auth.check_scope(scope)
    ask = ask or Terminal()
    if not ask.can_prompt:
        raise NobodyToAsk("pyptr.login() needs a person to sign in.", hint="Run it in an interactive Python session.")
    key = provider if provider.startswith("mcp:") else _names(provider)[0]
    try:
        if key.startswith("mcp:"):
            key = _login_mcp(key, method, scope, slot, ask)
        else:
            _login_provider(key, method, scope, slot, ask)
    except Dismissed as end:
        return LoginResult(str(end), f"{str(end).capitalize()}: no credential was stored for {key}.")
    return LoginResult("stored", f"Stored the credential for {key} in {_auth.storage(key)}.")


def _login_provider(name: str, method: str, scope: str, slot: str | None, ask: Ask) -> None:
    rec = _providers.record(name)
    browser = "browser" in ASKS.get(name, ())
    if slot is not None:
        raise ConfigError('slot= is for MCP servers: pyptr.login("mcp:<server>", slot="<variable>").')
    if command := rec.extra.get("command"):
        raise SetupError(f"{rec.label} has its own sign-in.", hint=f"Run: {_CLI[command][3]}")
    if not rec.base_url:
        raise SetupError(f"No address for {rec.label}.", hint=f'Run pyptr.setup("{name}").')
    if method == "oauth" and not browser:
        raise SetupError(f"{rec.label} has no browser sign-in.", hint='Use method="key".')
    if browser and method != "key":
        _review(rec.base_url, name, scope, ask)
        value = _auth.openrouter_key(rec.base_url, ask)
    else:
        value = _ask_credential(f"API key for {name}", shown(rec.base_url), name, scope, ask)
    _auth.store(name, {"type": "api_key", "key": value, "resource": shown(rec.base_url)}, scope=scope)


def _login_mcp(key: str, method: str, scope: str, slot: str | None, ask: Ask) -> str:
    """Sign in to an MCP server. Returns the name the credential is stored under."""
    from ._mcp.client import forget
    from ._mcp.config import current, expand

    name = key.removeprefix("mcp:")
    spec = current(name)
    if slot is not None:
        if spec.url or slot not in spec.env:
            raise SetupError(f'The MCP server "{name}" is not a command with the variable {slot} in its env.')
        key = f"{key}:env:{slot}"
        what = f"Credential for MCP server {name} environment slot {slot}"
        value = _ask_credential(what, f"the command {spec.command}", key, scope, ask)
        _auth.store(key, {"type": "env", "key": value, "slot": slot, "binding": spec.key}, scope=scope)
        forget(name)  # it is started again with the new value
        return key
    if not spec.url:
        slots = ", ".join(spec.env) or "none declared"
        raise SetupError(f'The MCP server "{name}" is a command.', hint=f"Name the variable with slot=: {slots}.")
    url, oauth = expand(spec.url), spec.oauth
    scopes = str(oauth.get("scope") or "").split()
    server = _auth.discover(url, scopes=scopes) if method != "key" else None
    if server:
        _review(url, key, scope, ask)
        client, port = oauth.get("clientId"), oauth.get("callbackPort")
        _auth.sign_in(key, server, ask, client_id=client, callback_port=port, scope=scope)
    elif method == "oauth":
        raise SetupError(f'The MCP server "{name}" has no browser sign-in.', hint='Use method="key".')
    else:
        value = _ask_credential(f"Bearer token for MCP server {name}", shown(url), key, scope, ask)
        _auth.store(key, {"type": "api_key", "key": value, "resource": url}, scope=scope)
    return key


def _ask_credential(what: str, destination: str, key: str, scope: str, ask: Ask) -> str:
    """A credential typed hidden, after the question named where it goes and where it is kept."""
    plain = f"{_auth.PLAIN_TEXT}\n" * _auth.unencrypted(destination)
    answer = typed(
        ask.secret(
            f"{what}\nDestination: {destination}\n{plain}Storage: {_auth.storage(key, scope)}.\n"
            "Entering the credential authorizes this destination and storage. Leave blank or type /skip to skip; "
            "type /cancel, dismiss or interrupt to cancel."
        )
    )
    if not answer:
        raise Dismissed("skipped")
    if ":env:" not in key and not _auth.is_key(answer):
        raise SetupError("That is not a key: it has blanks or letters that keys do not have.")
    return answer


def _review(url: str, key: str, scope: str, ask: Ask) -> None:
    """Show where the sign-in goes before the browser opens."""
    title = (
        f"Sign in\nDestination: {shown(url)}\nStorage: {_auth.storage(key, scope)}.\n"
        "Continuing authorizes this destination and storage."
    )
    at = ask.choose(title, ["Continue to sign in", "Skip", "Cancel"])
    if at != 0:
        raise Dismissed("skipped" if at == 1 else "cancelled")


def logout(provider: str) -> bool:
    """Remove the stored credential of a provider, and the consent to send data to it.

    `"mcp:<server>"` stands for an MCP server.

    A key in an environment variable stays: pyptr did not put it there.

    Returns:
        True when something was removed.

    Raises:
        ConfigError: `auth.json` cannot be read.
        PermissionDenied: Code that the model wrote called it.

    Examples:
        >>> pyptr.logout("openrouter")
        True
    """
    _auth.refuse_agent("pyptr.logout()")
    if not provider.startswith("mcp:"):
        name = _names(provider)[0]
        if agreed := _config.consent(name):
            _config.set_consent(name, False)
        return _auth.remove(name) or agreed
    from ._mcp.client import forget

    removed = _auth.remove(provider)
    forget(provider.removeprefix("mcp:"))
    return removed


# ---------------------------------------------------------------- load_env()


@dataclass(repr=False)
class EnvReport:
    """What `load_env()` did, line by line. It holds names and fingerprints, never values."""

    path: Path
    variables: list[EnvVariable] = field(default_factory=list)
    bad_lines: list[int] = field(default_factory=list)

    def __repr__(self) -> str:
        loaded = sum(variable.action in ("set", "registered") for variable in self.variables)
        text = f"Loaded {loaded} variable{'' if loaded == 1 else 's'} from {self.path}"
        return text + (": " + ", ".join(map(str, self.variables)) if self.variables else "") + "."


def load_env(
    path: str | os.PathLike[str] = ".env",
    *,
    aliases: Mapping[str, str | Sequence[str]] | None = None,
    set_env: bool = True,
    override: bool = False,
    quiet: bool = False,
) -> EnvReport:
    """Load the variables of a `.env` file. No value is ever shown.

    `setup()` is the simpler way to store a key. A file inside the project is read only when you trust the project.

    Args:
        path: The file.
        aliases: Other names a variable may have in the file: `{"OPENAI_API_KEY": "my-openai-key"}`.
        set_env: Put the variables into `os.environ`. With False only pyptr can use the keys, in this process.
        override: Replace variables that are already set.
        quiet: Do not warn about lines that cannot be used.

    Returns:
        A report with the names, a fingerprint of each value and what was done.

    Raises:
        ConfigError: There is no such file, it is no text file, or its project is not trusted.
        PermissionDenied: Code that the model wrote called it.

    Examples:
        >>> pyptr.load_env("~/keys/lab.env")
        Loaded 1 variable from /home/ada/keys/lab.env: OPENAI_API_KEY #3f9a1c.
    """
    _auth.refuse_agent("pyptr.load_env()", stored=False)
    file = Path(os.path.realpath(os.path.expanduser(path)))
    root = _config.project_root()
    if not os.path.isfile(file):  # also False in a closed folder
        raise ConfigError(f"There is no file {file}.")
    if root and file.is_relative_to(root) and not _config.trusted(root):
        raise ConfigError(f"{file} belongs to a project you have not trusted.", hint="Run pyptr.trust() first.")
    variables, bad = _auth.apply_env(file, aliases, set_env=set_env, override=override)
    if bad and not quiet:
        warn(f"{file}: these lines cannot be used: {', '.join(map(str, bad))}.")
    return EnvReport(file, variables, bad)
