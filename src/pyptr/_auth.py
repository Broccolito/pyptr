"""Credentials: the store `auth.json`, `.env` files, and sign-in with a browser (OAuth with PKCE)."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import re
import secrets
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from . import _config
from ._errors import ConfigError, ProviderError, SetupError
from ._providers import LOOPBACK, ProviderRecord, key_origin, origin_of, record
from ._redact import is_secret_name, redact, register_secret

if TYPE_CHECKING:
    from ._setup import Ask

SCOPES = ("user", "session", "keyring")
SERVICE = "pyptr"  # the name of keyring items
SIGN_IN_WAIT = 300.0  # seconds for the person to finish in the browser
_FILE_MAX = 1_000_000  # bytes of a file with keys
PLAIN_TEXT = "This address is not encrypted: what is sent to it, a key included, can be read on the way."


class Dismissed(Exception):
    """The person did not answer a question. Its text is "skipped" or "cancelled"."""


def typed(answer: str | None) -> str:
    """An answer without outer blanks; '' for a blank one or `/skip`. None and `/cancel` raise Dismissed."""
    text = (answer or "").strip()
    if answer is None or text.lower() == "/cancel":
        raise Dismissed("cancelled")
    return "" if text.lower() == "/skip" else text


def refuse_agent(what: str, *, stored: bool = True) -> None:
    """Raise PermissionDenied for code that the agent wrote, and for what is `stored` also in a program that it started."""
    _config.refuse_agent(what, "credentials are the person's", stored=stored)


# ---------------------------------------------------------------- the store

_memory: dict[str, dict[str, Any]] = {}  # records of scope "session"; they win over the stored ones
_access: dict[str, tuple[str, float, Any]] = {}  # access tokens, never in a file: token, good until, its sign-in


def _file() -> Path:
    return _config.home() / "auth.json"


def _secret_field(record: Mapping[str, Any]) -> str:
    return "refresh" if record.get("type") == "oauth" else "key"


def lookup(key: str) -> dict[str, Any] | None:
    """The record of a credential with its secret, read anew each time; None when there is none or it is unreadable.

    `key` is a provider id, `mcp:<server>` or `mcp:<server>:env:<SLOT>`.
    """
    try:
        return _opened(key, _memory.get(key) or _config.object_in(_config.read_object(_file()), key))
    except ConfigError:
        return None


def unreadable() -> str:
    """Why `auth.json` cannot be read and what to do, '' when it can."""
    try:
        _config.read_object(_file())
    except ConfigError as error:
        return f"{error} Correct the file, or delete it and set your keys again."
    return ""


def _opened(key: str, stored: Mapping[str, Any]) -> dict[str, Any] | None:
    """A stored record with its secret, which redaction knows from now on."""
    record = dict(stored)
    field = _secret_field(record)
    if isinstance(item := record.pop("keyring", None), dict):
        with contextlib.suppress(Exception):  # no backend, or the store is locked: as if there were no credential
            record[field] = _keyring().get_password(item["service"], item["username"])
    if isinstance(secret := record.get(field), str):
        register_secret(f"{key} {field}", secret)
        return record
    return None


def known(*, keyring: bool = False) -> None:
    """Let redaction know every stored credential, also those that this process has not used.

    Those in the system's keyring only when asked: the system may ask the person about each.
    """
    from ._gate import trusted

    with contextlib.suppress(ConfigError), trusted():
        raw = _config.read_object(_file())
        for key in raw:
            if keyring or not _item(raw, key):
                _opened(key, _config.object_in(raw, key))


def store(key: str, record: Mapping[str, Any], *, scope: str = "user") -> None:
    """Save a credential: in `auth.json`, for this process only, or in the system's credential store.

    A record that already lives in the system's store stays there with scope "user".
    """
    refuse_agent("the credential store")
    check_scope(scope)
    with _alone(key):
        _save(key, record, scope)


def check_scope(scope: str) -> None:
    """Raise the error that says why a scope cannot be used."""
    if scope not in SCOPES:
        raise ConfigError(f'The scope is one of {", ".join(SCOPES)}, not "{scope}".')
    if scope == "keyring":
        _keyring()


def _save(key: str, record: Mapping[str, Any], scope: str) -> None:
    kept = {name: value for name, value in record.items() if name not in ("access", "access_token", "id_token")}
    field = _secret_field(kept)
    register_secret(f"{key} {field}", kept[field])
    if scope == "session":
        _memory[key] = kept
        return
    if why := unreadable():
        raise ConfigError(why)

    def change(raw: dict[str, Any]) -> None:
        if scope == "keyring" or _item(raw, key):
            backend = _keyring()
            try:
                backend.set_password(SERVICE, key, kept.pop(field))
            except Exception as error:  # locked, or the person said no
                why = f"The system's credential store did not take it ({type(error).__name__}), so nothing was saved."
                raise SetupError(why, hint='Try again, or use scope="session".') from None
            kept["keyring"] = {"service": SERVICE, "username": key, "field": field}
        raw[key] = kept

    _config.update_object(_file(), change)
    _memory.pop(key, None)


def _item(raw: Mapping[str, Any], key: str) -> dict[str, str]:
    """The keyring reference of a stored record, {} for one that `auth.json` holds itself."""
    return _config.object_in(_config.object_in(raw, key), "keyring")


def remove(key: str) -> bool:
    """Forget a credential, its access token and, for `mcp:<server>`, those of its environment slots."""
    refuse_agent("the credential store")

    def mine(names: Iterable[str]) -> list[str]:
        return [name for name in names if name == key or name.startswith(f"{key}:env:")]

    def change(raw: dict[str, Any]) -> None:
        for name in mine(raw):
            if item := _item(raw, name):
                with contextlib.suppress(Exception):  # already gone, or no backend here
                    _keyring().delete_password(item["service"], item["username"])
            del raw[name]

    with _alone(key):
        _access.pop(key, None)
        in_memory = mine(_memory)
        for name in in_memory:
            del _memory[name]
        in_file = mine(_config.read_object(_file()))
        if in_file:
            _config.update_object(_file(), change)
    return bool(in_memory or in_file)


def _alone(key: str) -> AbstractContextManager[Any]:
    """No refresh of this credential is under way: at its end it would bring the old one back."""
    return _refreshing(key) if key.startswith("mcp:") else contextlib.nullcontext()


def storage(key: str, scope: str | None = None) -> str:
    """Where a credential goes with this scope, or, without one, where it is now."""
    if scope == "session" or (scope is None and key in _memory):
        return "this Python process only (no credential file)"
    if scope == "keyring":
        return "the native OS credential store, through keyring"
    with contextlib.suppress(ConfigError):
        if _item(_config.read_object(_file()), key):
            return "its existing keyring item (auth.json keeps the reference)"
    return "auth.json on this computer"


def _keyring() -> Any:
    """The system's own credential store. keyring's file and environment backends are never used."""
    try:
        from keyring.backend import get_all_keyring
    except ImportError:
        raise SetupError(
            "The system's credential store needs the keyring package.", hint='Run: pip install "pyptr[keyring]"'
        ) from None
    native = ("keyring.backends.macOS", "keyring.backends.Windows", "keyring.backends.SecretService")
    for backend in get_all_keyring():
        if type(backend).__module__ in native:
            return backend
    raise SetupError("No credential store of this system can be used.", hint='Use scope="user" or scope="session".')


def shown(url: str | None) -> str:
    """An address without user, password, query and fragment; '' for none or a malformed one."""
    if not origin_of(url)[1]:
        return ""
    parts = urlsplit(url or "")
    return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))


def unencrypted(url: str | None) -> bool:
    """Whether an address is http to another computer."""
    scheme, host, _ = origin_of(url)
    return scheme == "http" and bool(host) and host not in LOOPBACK


def stored_key(provider: str) -> str | None:
    """The key of a provider that is not in the environment.

    It comes from `login()` or `setup()`, else from `load_env(set_env=False)`, else from the `.env` of a trusted
    project. A stored key counts only for the server it was stored for.
    """
    return key_of(record(provider))


def key_of(rec: ProviderRecord) -> str | None:
    """`stored_key()` for a provider record, whose address may not be saved yet."""
    found = lookup(rec.name)
    if found and found.get("type") == "api_key":
        resource = found.get("resource")
        if not resource or not rec.base_url or key_origin(rec, resource) == key_origin(rec, rec.base_url):
            return found["key"]
    if not rec.env:
        return None
    return next(filter(None, map(_env.get, rec.env)), None) or _project_key(rec.env)


KEY_PAIR = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")
CHILD_KEY = "PYPTR_CHILD_KEY"  # the variable for a provider that names none


def key_pair(rec: ProviderRecord) -> dict[str, str]:
    """The variables that sign requests to Bedrock: the id, the secret and a session token if there is one.

    All come from the environment, else from `load_env(set_env=False)`. Empty when neither holds a whole pair.
    """
    pair = rec.extra.get("env_pair", KEY_PAIR)
    for source in (os.environ, _env) if rec.api == "bedrock" else ():
        given = {name: source.get(name, "").strip() for name in (*pair, "AWS_SESSION_TOKEN")}
        if all(map(given.get, pair)):
            found = {name: value for name, value in given.items() if value}
            for name, value in found.items():
                register_secret(name, value)
            return found
    return {}


def child_keys(provider: str) -> dict[str, str]:
    """The environment variables with the key of a provider, for a run in another process and another folder."""
    rec = record(provider)
    if found := {name: os.environ[name] for name in rec.env if os.environ.get(name)}:
        return found
    if provider not in _memory and lookup(provider):
        return {}  # the other process finds it in auth.json
    key = key_of(rec)
    return {next(iter(rec.env), CHILD_KEY): key} if key else key_pair(rec)


# ---------------------------------------------------------------- .env files

ALIASES = {"TYPESAFE_API_KEY": ("jev-key", "JEV_KEY", "JEV_API_KEY", "TYPESAFE_KEY")}
_ASSIGN = re.compile(r"[ \t]*(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_.-]*)[ \t]*=[ \t]*")
_QUOTED = {
    '"': re.compile(r'"((?:[^"\\]|\\.)*)"[ \t]*(?:#[^\n]*)?(?:\n|\Z)', re.DOTALL),
    "'": re.compile(r"'([^']*)'[ \t]*(?:#[^\n]*)?(?:\n|\Z)"),
}
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\", "$": "$"}
_KEY_NAME = re.compile(r"(API_?KEY|TOKEN)$", re.IGNORECASE)

_env: dict[str, str] = {}  # variables of load_env(set_env=False)


class EnvVariable(NamedTuple):
    """One line of a `.env` file: the name as written, the variable it sets, and what was done. Never the value."""

    name: str
    variable: str
    fingerprint: str
    action: str  # set | registered | skipped | duplicate

    def __str__(self) -> str:
        alias = f" (from {self.name})" if self.name != self.variable else ""
        done = f" [{self.action}]" if self.action in ("skipped", "duplicate") else ""
        return f"{self.variable} #{self.fingerprint}{alias}{done}"


class _Line(NamedTuple):
    number: int
    name: str
    variable: str
    value: str
    wins: bool  # over other lines for the same variable


def is_key(value: str) -> bool:
    """Whether a value can be an API key: printable ASCII without blanks."""
    return re.fullmatch(r"[!-~]+", value) is not None


def _assignments(data: bytes) -> tuple[list[tuple[int, str, str]], list[int]]:
    """The (line number, name, value) of a `.env` file, and the numbers of the lines that are none."""
    if b"\0" in data:
        raise ConfigError("The file is not a text file.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", "replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    found, bad = [], []
    at, number = 0, 1
    while at < len(text):
        end = (text.find("\n", at) + 1) or len(text) + 1
        line = text[at : end - 1]
        if line.strip() and not line.lstrip().startswith("#"):
            head = _ASSIGN.match(line)
            if head is None:
                bad.append(number)
            elif (quote := line[head.end() : head.end() + 1]) and quote in "\"'":
                whole = _QUOTED[quote].match(text, at + head.end())
                if whole:
                    value, end = whole[1], whole.end()
                    if quote == '"':
                        value = re.sub(r"\\(.)", lambda m: _ESCAPES.get(m[1], m[0]), value, flags=re.DOTALL)
                    found.append((number, head[1], value))
                else:
                    bad.append(number)
            else:  # a blank before `#` starts a comment, also right after the `=`
                value = line[line.index("=") + 1 :]
                found.append((number, head[1], re.split(r"[ \t]#", value, maxsplit=1)[0].strip()))
        number += text.count("\n", at, end)
        at = end
    return found, bad


def contents(path: Path) -> bytes:
    """A file with keys. ConfigError when it cannot be read or is too large to be one."""
    try:
        with open(path, "rb") as file:
            data = file.read(_FILE_MAX + 1)
    except OSError as error:
        raise ConfigError(f"Cannot read {path}: {error.strerror}.") from None
    if len(data) > _FILE_MAX:
        raise ConfigError(f"{path} is too large for a file with keys.")
    return data


def read_env(data: bytes, aliases: Mapping[str, str | Sequence[str]] | None = None) -> tuple[list[_Line], list[int]]:
    """The assignments of a `.env` file and the numbers of the lines that cannot be used."""

    def form(name: str) -> str:
        return re.sub(r"[^A-Za-z0-9]", "_", name).upper()

    known = {form(variable): variable for variable in {**ALIASES, **(aliases or {})}}
    for variable, names in [*ALIASES.items(), *(aliases or {}).items()]:
        known |= {form(name): variable for name in ([names] if isinstance(names, str) else names)}
    found, bad = _assignments(data)
    last: dict[str, tuple[bool, int]] = {}  # an exact name wins over an alias, then the later line
    named = [(number, name, known.get(form(name), name), value) for number, name, value in found]
    for number, name, variable, _ in named:
        last[variable] = max(last.get(variable, (False, 0)), (name == variable, number))
    return [_Line(*line, last[line[2]] == (line[1] == line[2], line[0])) for line in named], bad


def apply_env(
    path: Path, aliases: Mapping[str, str | Sequence[str]] | None, *, set_env: bool, override: bool
) -> tuple[list[EnvVariable], list[int]]:
    """Load a `.env` file; say what was done with each line, and which lines could not be used."""
    lines, bad = read_env(contents(path), aliases)
    report = []
    for line in lines:
        if is_secret_name(line.variable):
            register_secret(line.variable, line.value)
        broken = _KEY_NAME.search(line.variable) and line.value and not is_key(line.value)
        if broken:
            bad.append(line.number)
        if not line.wins:
            action = "duplicate"
        elif broken or (set_env and line.variable in os.environ and not override):
            action = "skipped"
        elif set_env:
            os.environ[line.variable] = line.value
            action = "set"
        else:
            _env[line.variable] = line.value
            action = "registered"
        fingerprint = hashlib.sha256(line.value.encode("utf-8", "surrogatepass")).hexdigest()[:6]
        report.append(EnvVariable(line.name, line.variable, fingerprint, action))
    return report, sorted(bad)


def _project_key(names: Sequence[str]) -> str | None:
    """A provider's key in `.pyptr/.env` or `.env` of the project, which must be trusted. Nothing is exported."""
    root = _config.project_root()
    files = [file for file in (root / ".pyptr/.env", root / ".env") if os.path.isfile(file)] if root else []
    if not files or not _config.trusted(root):
        return None
    for file in files:
        with contextlib.suppress(ConfigError):
            lines = read_env(contents(file))[0]
            values = {line.variable: line.value for line in lines if line.wins and is_key(line.value)}
            if name := next((name for name in names if name in values), None):
                register_secret(name, values[name])
                return values[name]
    return None


# ---------------------------------------------------------------- OAuth: finding the server to sign in to


class SignIn(NamedTuple):
    """Where and how to sign in for one resource."""

    resource: str
    audience: str  # the resource as the server names it, which may be a parent of its address
    issuer: str
    metadata: dict[str, Any]
    scope: str


def _get(url: str) -> dict[str, Any] | None:
    """A JSON object from an address; None for another answer. ProviderError when there is no answer."""
    from ._providers import _http

    try:
        value = _http.send("GET", url, headers={"accept": "application/json"}).json()
    except ProviderError as error:
        if error.status is None:
            raise
        return None
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) and value else None


def _challenge(header: str | None) -> dict[str, str]:
    """The parameters of a WWW-Authenticate header."""
    pairs = re.findall(r'([A-Za-z0-9_.-]+)[ \t]*=[ \t]*(?:"((?:[^"\\]|\\.)*)"|([^ \t,"]+))', header or "")
    return {name.lower(): re.sub(r"\\(.)", r"\1", quoted) or plain for name, quoted, plain in pairs}


def _refusal(resource: str) -> str | None:
    """The WWW-Authenticate header of a server's answer to a request without a token."""
    from ._providers import _http

    headers = {"accept": "application/json, text/event-stream"}
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    ask = _http.client().stream("POST", resource, headers=headers, json=ping, timeout=15)
    with contextlib.suppress(Exception), ask as reply:  # after a failure the next requests say what is wrong
        return reply.headers.get("www-authenticate")
    return None


def discover(resource: str, *, challenge: str | None = None, scopes: Sequence[str] = ()) -> SignIn | None:
    """How to sign in for a resource (RFC 9728, RFC 8414); None when it does not offer OAuth."""
    asked = _challenge(challenge) or _challenge(_refusal(resource))
    parts = urlsplit(resource)
    base, path = f"{parts.scheme}://{parts.netloc}", parts.path.rstrip("/")
    well_known = f"{base}/.well-known/oauth-protected-resource"
    named_there = asked.get("resource_metadata", "")
    places = dict.fromkeys([*[named_there] * _safe(named_there), well_known + path, well_known])
    about = next((m for m in map(_get, places) if m and m.get("authorization_servers")), None)
    if about is None:
        return None
    if unencrypted(resource):
        raise SetupError(
            f"The server {shown(resource)} has no https address, so pyptr does not sign in.",
            hint='Store a token for it instead, with method="key".',
        )
    named = str(about.get("resource") or resource)
    if origin_of(named) != origin_of(resource) or not _folder(resource).startswith(_folder(named)):
        raise SetupError(
            f"{shown(base)} describes the sign-in of another address ({named}), so pyptr does not sign in."
        )
    servers = about["authorization_servers"]
    issuer = str(servers[0] if isinstance(servers, list) else servers)
    offered = about.get("scopes_supported")
    wanted = [*scopes, *asked.get("scope", "").split()] or (offered if isinstance(offered, list) else [])
    meta = _metadata(issuer)
    return SignIn(resource, named, meta["issuer"], meta, " ".join(dict.fromkeys(map(str, wanted))))


def _folder(url: str) -> str:
    return urlsplit(url).path.rstrip("/") + "/"


def _metadata(issuer: str) -> dict[str, Any]:
    """The checked metadata of an authorization server."""
    if not _safe(issuer):
        raise SetupError(f"The sign-in server {issuer} has no https address, so pyptr does not sign in.")
    parts = urlsplit(issuer)
    base, path = f"{parts.scheme}://{parts.netloc}/.well-known", parts.path.rstrip("/")
    places = [f"{base}/oauth-authorization-server{path}", f"{base}/openid-configuration{path}"]
    if path:
        places.append(f"{issuer.rstrip('/')}/.well-known/openid-configuration")
    meta = next(filter(None, map(_get, places)), None)
    if meta is None:
        raise SetupError(f"The sign-in server {issuer} does not describe itself (no OAuth metadata).")
    problem = ""
    ends = [meta.get("authorization_endpoint"), meta.get("token_endpoint"), meta.get("registration_endpoint") or issuer]
    methods = meta.get("code_challenge_methods_supported")
    if str(meta.get("issuer")).rstrip("/") != issuer.rstrip("/"):
        problem = "answers for another server"
    elif not isinstance(methods, list) or "S256" not in methods:
        problem = "does not support PKCE with S256"
    elif not all(isinstance(url, str) and _safe(url) for url in ends):
        problem = "does not name https addresses for signing in"
    if problem:
        raise SetupError(f"The sign-in server {issuer} {problem}, so pyptr does not sign in.")
    return meta


def _safe(url: str) -> bool:
    """https, or this computer. A browser is never sent to another kind of address."""
    scheme, host, _ = origin_of(url)
    return bool(host) and (scheme == "https" or (scheme == "http" and host in LOOPBACK))


# ---------------------------------------------------------------- OAuth: the browser and back


def _pkce(verifier: str | None = None) -> tuple[str, str]:
    """A PKCE verifier and its S256 challenge (RFC 7636)."""
    verifier = verifier or secrets.token_urlsafe(32)
    register_secret("sign-in code verifier", verifier)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).decode().rstrip("=")


@contextmanager
def _callback(path: str, state: str | None, port: int | None) -> Iterator[tuple[str, Callable[[], str]]]:
    """Listen on 127.0.0.1 for the browser's return. Gives the address, and a function that waits for the full one."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    taken: list[str] = []
    lock, done = threading.Lock(), threading.Event()

    def answer(target: str) -> tuple[int, str]:
        where, _, query = target.partition("?")
        if where != path:
            return 404, "Not found."
        with lock:
            if taken:
                return 409, "This sign-in was already handled."
            if state is not None and dict(parse_qsl(query)).get("state") != state:
                return 400, "This page does not belong to the current sign-in."
            taken.append(query)
            done.set()
        return 200, "Done. You can close this page and return to Python."

    class Page(BaseHTTPRequestHandler):
        timeout = 10

        def do_GET(self) -> None:
            status, text = answer(self.path)
            body = f"<!doctype html><meta charset='utf-8'><title>pyptr</title><p>{text}</p>".encode()
            self.send_response(status)
            headers = {"content-type": "text/html; charset=utf-8", "cache-control": "no-store"}
            for name, value in {**headers, "content-length": str(len(body))}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    class Server(ThreadingHTTPServer):
        def handle_error(self, request: Any, client_address: Any) -> None:  # a browser that hung up
            pass

    try:
        server = Server(("127.0.0.1", int(port or 0)), Page)
    except (OSError, OverflowError, ValueError, TypeError) as error:  # in use, or no port
        raise SetupError(f"Cannot listen on 127.0.0.1 port {port or 'any'} for the sign-in: {error}.") from None
    address = f"http://127.0.0.1:{server.server_address[1]}{path}"

    def wait() -> str:
        until = time.monotonic() + SIGN_IN_WAIT
        try:
            while not done.wait(0.2):
                if time.monotonic() > until:
                    raise SetupError(f"No sign-in arrived within {SIGN_IN_WAIT:.0f} s.", hint="Try again.")
        except KeyboardInterrupt:
            raise Dismissed("cancelled") from None
        return f"{address}?{taken[0]}"

    threading.Thread(target=server.serve_forever, args=(0.1,), name="pyptr-sign-in", daemon=True).start()
    try:
        yield address, wait
    finally:
        server.shutdown()
        server.server_close()


def open_browser(url: str) -> bool:
    """Open a page in a browser on this computer. False when there is none, as over SSH."""
    import webbrowser

    no_screen = sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    )
    return not no_screen and "SSH_CONNECTION" not in os.environ and webbrowser.open(url)


def _returned(url: str, wait: Callable[[], str], ask: Ask) -> str:
    """Send the person to a page and return the address the browser ended on, pasted when no browser is here."""
    if open_browser(url):
        return wait()
    question = (
        f"Open this address in a browser and sign in:\n{url}\n"
        "Then paste the full address of the page your browser ended on, even if it shows an error:"
    )
    answer = typed(ask.secret(question))
    if not answer:
        raise Dismissed("skipped")
    return answer


def _code(address: str, redirect: str, issuer: str, *, state: str | None = None, needs_issuer: bool = False) -> str:
    """The authorization code of the address the browser ended on, after every check it has to pass."""

    def refused(why: str) -> SetupError:
        return SetupError(f"The sign-in was refused: {why}.", hint="Nothing was stored. Try again.")

    if origin_of(address) != origin_of(redirect) or urlsplit(address).path != urlsplit(redirect).path:
        raise refused("the browser did not come back to the address pyptr gave")
    query = dict(parse_qsl(urlsplit(address).query, keep_blank_values=True))
    if "error" in query:
        reason = ": ".join(filter(None, map(query.get, ("error", "error_description"))))
        reason = "".join(c if c.isprintable() else " " for c in redact(reason))[:200]
        raise refused(f"the sign-in server declined it ({reason})")
    if query.get("state") != state:
        raise refused("the answer belongs to another sign-in (state)")
    if query.get("iss", None if needs_issuer else issuer) != issuer:
        raise refused("the answer does not come from the expected server (iss)")
    if not query.get("code"):
        raise refused("the answer holds no code")
    register_secret("sign-in code", query["code"])
    return query["code"]


def _post(url: str, fields: Mapping[str, Any], wanted: str, *, form: bool = False) -> dict[str, Any]:
    """Send fields to a sign-in server and return its answer, which must hold the text `wanted`."""
    from ._providers import _http

    headers = {"accept": "application/json"}
    body: Any = fields
    if form:
        headers["content-type"] = "application/x-www-form-urlencoded"
        body = urlencode({name: value for name, value in fields.items() if value}).encode()
    response = _http.send("POST", url, headers=headers, json=body, timeout=20 if form else 30)
    try:
        answer = response.json()
        found = answer[wanted]
    except (ValueError, RecursionError, KeyError, TypeError):
        found = None
    if not isinstance(found, str) or not found:
        raise ProviderError(f"{urlsplit(url).hostname} gave no {wanted}.")
    return answer


def openrouter_key(base_url: str, ask: Ask) -> str:
    """Sign in to OpenRouter in the browser and return the API key it makes."""
    verifier, challenge = _pkce()
    # the protocol has no state: the random path ties the answer to this sign-in
    with _callback(f"/callback/{secrets.token_hex(8)}", None, None) as (redirect, wait):
        parts = urlsplit(base_url)
        site = f"{parts.scheme}://{parts.netloc}"
        query = {"callback_url": redirect, "code_challenge": challenge, "code_challenge_method": "S256"}
        code = _code(_returned(f"{site}/auth?{urlencode(query)}", wait, ask), redirect, site)
    fields = {"code": code, "code_verifier": verifier, "code_challenge_method": "S256"}
    key = _post(f"{base_url}/auth/keys", fields, "key")["key"]
    register_secret("openrouter key", key)
    return key


# ---------------------------------------------------------------- OAuth: tokens of MCP servers


def sign_in(
    key: str, server: SignIn, ask: Ask, *, client_id: str | None = None, callback_port: int | None = None, scope: str
) -> str:
    """Run the browser flow, store the credential under `key` and return the access token.

    Without a refresh token there is nothing to keep, so the sign-in then lasts for this process only.
    """
    refuse_agent("sign-in")
    meta, state = server.metadata, secrets.token_hex(16)
    verifier, challenge = _pkce()
    with _callback("/callback", state, callback_port) as (redirect, wait):
        client = (
            client_id or _register(server, redirect) or typed(ask.text(f"Client id registered with {server.issuer}:"))
        )
        if not client:
            raise Dismissed("skipped")
        query = {
            "response_type": "code",
            "client_id": client,
            "redirect_uri": redirect,
            "scope": server.scope,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": server.audience,
        }
        page = meta["authorization_endpoint"]
        page += ("&" if "?" in page else "?") + urlencode({name: value for name, value in query.items() if value})
        code = _code(
            _returned(page, wait, ask),
            redirect,
            server.issuer,
            state=state,
            needs_issuer=meta.get("authorization_response_iss_parameter_supported") is True,
        )
    fields = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect,
        "code_verifier": verifier,
        "client_id": client,
        "resource": server.audience,
    }
    answer = _post(meta["token_endpoint"], fields, "access_token", form=True)
    refresh = answer.get("refresh_token")
    record = {
        "type": "oauth",
        "issuer": server.issuer,
        "client_id": client,
        "token_endpoint": meta["token_endpoint"],
        "resource": server.resource,
        "audience": server.audience,
        "scope": server.scope,
        "refresh": refresh or "",
    }
    with _alone(key):
        _save(key, record, scope if refresh else "session")
        return _remember(key, record, answer)


def _register(server: SignIn, redirect: str) -> str | None:
    """A client id from dynamic registration (RFC 7591); None when the server does not offer it."""
    endpoint = server.metadata.get("registration_endpoint")
    if not endpoint:
        return None
    fields = {
        "client_name": "pyptr",
        "redirect_uris": [redirect],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "application_type": "native",
    }
    return _post(endpoint, fields | ({"scope": server.scope} if server.scope else {}), "client_id")["client_id"]


def _remember(key: str, record: Mapping[str, Any], answer: Mapping[str, Any]) -> str:
    """Keep an access token in memory until shortly before it expires."""
    token = answer["access_token"]
    register_secret(f"{key} access token", token)
    try:
        life = float(answer.get("expires_in") or 3600)
    except (TypeError, ValueError):
        life = 3600.0
    _access[key] = token, time.time() + life - min(60.0, life / 2), _identity(record)
    return token


def _identity(record: Mapping[str, Any]) -> tuple[Any, ...]:
    """Tells one sign-in from the next, which another process may have made, also for another address."""
    return record.get("resource"), record.get("client_id")


def _usable(kept: tuple[str, float, Any] | None, record: Mapping[str, Any]) -> str | None:
    return kept[0] if kept and kept[1] > time.time() and kept[2] == _identity(record) else None


def oauth_token(
    key: str,
    resource: str,
    *,
    challenge: str | None = None,
    scopes: Sequence[str] = (),
    client_id: str | None = None,
    callback_port: int | None = None,
    interactive: bool = False,
) -> str | None:
    """The bearer token for an MCP HTTP server; None when the person has to sign in or did not finish it.

    It comes from memory, else from a refresh. It is never sent to another address than the one signed in to.

    Args:
        key: `mcp:<server>`.
        resource: The server's address.
        challenge: The WWW-Authenticate header of a 401 answer. The token in use was refused, so a new one is fetched.
        scopes: Scopes to ask for; only for `interactive`, as are the next two.
        client_id: The client id registered with the sign-in server, when it has no dynamic registration.
        callback_port: The port of the address the browser comes back to. The default is a free one.
        interactive: Sign in through the browser, on the terminal.
    """
    if interactive:
        from ._setup import Terminal

        server = discover(resource, challenge=challenge, scopes=scopes)
        with contextlib.suppress(Dismissed):
            if server:
                return sign_in(key, server, Terminal(), client_id=client_id, callback_port=callback_port, scope="user")
        return None
    before = _access.get(key)
    record = lookup(key)
    if record is None or record.get("resource") != resource:
        return None
    if record.get("type") != "oauth":
        return None if challenge else record["key"]
    if challenge is None and (token := _usable(before, record)):
        return token
    with _refreshing(key):
        kept = _access.get(key)
        if kept is not before and (token := _usable(kept, record)):  # another thread was faster
            return token
        return _refresh(key, resource)


def _refreshing(key: str) -> AbstractContextManager[None]:
    """One refresh or removal at a time, in all processes. It waits longer than the request inside may take."""
    name = hashlib.sha256(key.encode()).hexdigest()[:16]
    return _config.locked(_config.home() / f"oauth-{name}", timeout=30)


def _refresh(key: str, resource: str) -> str | None:
    """Redeem the refresh token, read anew: another process may have redeemed the one read before the lock."""
    record = lookup(key)
    if not record or record.get("resource") != resource or not (record.get("refresh") and record.get("token_endpoint")):
        return None
    fields = {
        "grant_type": "refresh_token",
        "refresh_token": record["refresh"],
        "client_id": record.get("client_id"),
        "resource": record.get("audience", resource),
    }
    try:
        answer = _post(record["token_endpoint"], fields, "access_token", form=True)
    except ProviderError as error:
        if error.status in (400, 401):  # expired or withdrawn
            return None
        raise
    token = _remember(key, record, answer)
    if (new := answer.get("refresh_token")) and new != record["refresh"]:
        _save(key, record | {"refresh": new}, "session" if key in _memory else "user")
    return token
