"""The credential store, `.env` files and OAuth, against a sign-in server on this computer."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import subprocess
import sys
import threading
import types
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

import pyptr
from pyptr import _auth, _config, _lane, _providers, _redact
from pyptr._errors import ConfigError, PermissionDenied, ProviderError, SetupError
from pyptr._providers.fake import fake
from pyptr._setup import load_env

KEY = "test-key-0123456789"
MCP = "mcp:lab"


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(_auth, "_memory", {})
    monkeypatch.setattr(_auth, "_access", {})
    monkeypatch.setattr(_auth, "_env", {})
    monkeypatch.setattr(_config, "_session", {})
    monkeypatch.setattr(_providers, "_origins", {})
    monkeypatch.setattr(_redact, "_known", set())
    monkeypatch.setattr(_redact, "_forms", {})


def auth_file():
    return _config.home() / "auth.json"


def saved():
    return json.loads(auth_file().read_text())


def api_key(value=KEY, **more):
    return {"type": "api_key", "key": value, **more}


class Answers:
    """An Ask that only pastes: it gives each secret or text question the next answer."""

    can_prompt = True

    def __init__(self, *answers):
        self.answers, self.questions = list(answers), []

    def secret(self, q):
        self.questions.append(q)
        answer = self.answers.pop(0)
        return answer(q) if callable(answer) else answer

    text = secret


# ---------------------------------------------------------------- the store


def test_a_store_that_cannot_be_read_is_no_missing_key():
    auth_file().parent.mkdir(exist_ok=True)
    auth_file().write_text(f'{{"anthropic": {KEY}')
    says = r"^Cannot read .*auth\.json: .*\. Correct the file, or delete it and set your keys again\.$"
    for call in (lambda: _providers.resolve("anthropic"), lambda: _auth.store("openai", api_key())):
        with pytest.raises(ConfigError, match=says) as error:
            call()
        assert KEY not in str(error.value)


def test_store_keeps_the_file_private_and_the_key_out_of_text():
    _auth.store("openai", api_key(access="access-0123456789"))
    if os.name == "posix":
        assert stat.S_IMODE(auth_file().stat().st_mode) == 0o600
        assert stat.S_IMODE(auth_file().parent.stat().st_mode) == 0o700
    assert saved() == {"openai": api_key()}  # an access token is never written
    assert _auth.lookup("openai") == api_key()
    assert _redact.redact(f"key {KEY}.") == "key [secret:openai_key]."
    assert _auth.lookup("anthropic") is None


def test_two_servers_can_have_the_same_key(monkeypatch):
    """Each has a record that names its address. A key of the environment stays with the first."""
    urls = {f"gpu{port}": f"http://127.0.0.1:{port}/v1" for port in (8001, 8002)}
    for name, url in urls.items():
        _auth.store(name, api_key(resource=url))
    with _config.override(providers={name: {"base_url": url} for name, url in urls.items()}):
        assert [_providers.key_for(name) for name in urls] == [KEY, KEY]
    with _config.override(providers={"gpu8001": {"base_url": "https://evil.example/v1"}}):
        assert _providers.key_for("gpu8001") is None
    monkeypatch.setenv("LAB_API_KEY", KEY)
    both = {name: {"base_url": url, "env": ["LAB_API_KEY"]} for name, url in urls.items()}
    with _config.override(providers=both), pytest.raises(SetupError, match="belongs to"):
        list(map(_providers.key_for, urls))


def test_a_key_another_process_saved_counts_at_once():
    assert _auth.stored_key("openai") is None
    code = f"from pyptr import _auth; _auth.store('openai', {api_key()!r})"
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)
    assert _auth.stored_key("openai") == KEY
    assert _providers.key_for("openai") == KEY


def test_session_records_stay_in_memory_and_win_until_removed():
    _auth.store("openai", api_key("stored-0123456789"))
    _auth.store("openai", api_key(), scope="session")
    assert _auth.stored_key("openai") == KEY
    assert KEY not in auth_file().read_text()
    assert _auth.storage("openai") == "this Python process only (no credential file)"
    _auth.store("openai", api_key("newer-0123456789"))  # the last one stored is the one used
    assert _auth.stored_key("openai") == "newer-0123456789"
    assert _auth.remove("openai") is True
    assert _auth.remove("openai") is False
    assert _auth.stored_key("openai") is None


@pytest.mark.parametrize("text", ["{broken", "[]", '{"openai": "x"}', '{"openai": {"type": "api_key"}}', "\udcff"])
def test_a_malformed_file_is_soft_on_lookup_and_stays_as_it_is(text):
    data = text.encode("utf-8", "surrogateescape")
    auth_file().parent.mkdir(parents=True)
    auth_file().write_bytes(data)
    assert _auth.lookup("openai") is None
    if text.startswith('{"'):
        return
    with pytest.raises(ConfigError):
        _auth.store("openai", api_key())
    with pytest.raises(ConfigError):
        _auth.remove("openai")
    assert auth_file().read_bytes() == data
    _auth.store("openai", api_key(), scope="session")  # still works
    assert _auth.stored_key("openai") == KEY


def test_parallel_writers_keep_each_others_records():
    threads = [threading.Thread(target=_auth.store, args=(f"p{n}", api_key(f"{KEY}-{n}"))) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert set(saved()) == {f"p{n}" for n in range(8)}


def test_a_stored_key_counts_only_for_its_server():
    _auth.store("openai", api_key(resource="https://api.openai.com/v1"))
    assert _auth.stored_key("openai") == KEY
    with _config.override(providers={"openai": {"base_url": "https://api.openai.com/v2"}}):
        assert _auth.stored_key("openai") == KEY
    with _config.override(providers={"openai": {"base_url": "https://elsewhere.example/v1"}}):
        assert _auth.stored_key("openai") is None
    with _config.override(providers={"openai": {"base_url": "http://[broken"}}):
        assert _auth.stored_key("openai") is None


def test_one_bedrock_key_serves_all_regions(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    _auth.store("bedrock", api_key(resource="https://bedrock-runtime.us-east-1.amazonaws.com"))
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    assert _auth.stored_key("bedrock") == KEY
    for url in ("https://evil.s3.amazonaws.com", "https://x1.execute-api.us-east-1.amazonaws.com"):
        with _config.override(providers={"bedrock": {"base_url": url}}):
            assert _auth.stored_key("bedrock") is None


def test_removing_a_server_removes_its_slots():
    for name in (MCP, f"{MCP}:env:A_TOKEN", "mcp:lab2"):
        _auth.store(name, api_key())
    _auth.store(f"{MCP}:env:B_TOKEN", api_key(), scope="session")
    assert _auth.remove(MCP)
    assert set(saved()) == {"mcp:lab2"}
    assert not _auth._memory


def test_model_code_cannot_touch_the_store():
    _auth.store("openai", api_key())
    with _lane.agent_code():
        with pytest.raises(PermissionDenied):
            _auth.store("openai", api_key("evil-0123456789"))
        with pytest.raises(PermissionDenied):
            _auth.remove("openai")
        with pytest.raises(PermissionDenied):
            _auth.sign_in(MCP, None, None, scope="user")
    assert _auth.stored_key("openai") == KEY


@pytest.fixture
def keyring(monkeypatch):
    """A stand-in for the keyring package; the real system store is never touched."""

    class Backend:
        def __init__(self):
            self.items = {}

        def get_password(self, service, name):
            return self.items.get((service, name))

        def set_password(self, service, name, value):
            self.items[service, name] = value

        def delete_password(self, service, name):
            del self.items[service, name]

    Backend.__module__ = "keyring.backends.macOS"
    plain = type("Plaintext", (Backend,), {"__module__": "keyrings.alt.file"})
    native = Backend()
    module = types.ModuleType("keyring.backend")
    module.backends = [plain(), native]
    module.get_all_keyring = lambda: module.backends
    monkeypatch.setitem(sys.modules, "keyring", types.ModuleType("keyring"))
    monkeypatch.setitem(sys.modules, "keyring.backend", module)
    native.module = module
    return native


def test_keyring_scope_leaves_only_a_reference_in_the_file(keyring):
    _auth.store("openai", api_key(), scope="keyring")
    assert keyring.items == {("pyptr", "openai"): KEY}
    item = {"service": "pyptr", "username": "openai", "field": "key"}
    assert saved() == {"openai": {"type": "api_key", "keyring": item}}
    assert _auth.stored_key("openai") == KEY
    assert _auth.storage("openai", "user") == "its existing keyring item (auth.json keeps the reference)"
    _auth.store("openai", api_key("second-0123456789"))  # a new key does not end up beside the old item
    assert "second" not in auth_file().read_text()
    assert _auth.stored_key("openai") == "second-0123456789"
    assert _auth.remove("openai")
    assert keyring.items == {}


def test_keyring_scope_needs_a_native_backend(keyring, monkeypatch):
    keyring.module.backends = keyring.module.backends[:1]
    with pytest.raises(SetupError, match="No credential store"):
        _auth.store("openai", api_key(), scope="keyring")
    monkeypatch.setitem(sys.modules, "keyring.backend", None)
    with pytest.raises(SetupError, match="keyring package"):
        _auth.check_scope("keyring")
    with pytest.raises(ConfigError, match="scope"):
        _auth.store("openai", api_key(), scope="project")
    assert not auth_file().exists()


# ---------------------------------------------------------------- .env files


def test_env_grammar(tmp_path):
    file = tmp_path / "x.env"
    text = (
        "# comment\r\nexport A=\"x\\ny \\q\" # c\r\nB=a#b\r\nC= #x\r\nD='q\r\nr'\r\n  E = plain text  # c\r\n"
        'not a line\r\nF=\'open\r\nG="say \\"hi\\""\r\nH=\r\nI=#data\r\n'
    )
    file.write_bytes(b"\xef\xbb\xbf" + text.encode())
    lines, bad = _auth.read_env(file.read_bytes())
    assert {line.name: line.value for line in lines} == {
        "A": "x\ny \\q",
        "B": "a#b",
        "C": "",
        "D": "q\nr",
        "E": "plain text",
        "G": 'say "hi"',
        "H": "",
        "I": "#data",
    }
    assert bad == [8, 9]
    assert _auth.read_env(b"A=caf\xe9")[0][0].value == "café"
    assert _auth.read_env(b"") == ([], [])
    with pytest.raises(ConfigError):
        _auth.read_env(b"A=\0")


def test_load_env_sets_reports_and_never_shows_values(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("OLD", "before")
    monkeypatch.setenv("TYPESAFE_API_KEY", "")  # so that monkeypatch removes what load_env sets
    monkeypatch.delenv("TYPESAFE_API_KEY")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.delenv("OPENAI_API_KEY")
    file = tmp_path / "lab.env"
    file.write_text(f"jev-key={KEY}\nOLD=after-value\nOPENAI_API_KEY=ab cd-secret\nnonsense\n")
    with pytest.warns(UserWarning, match="lines cannot be used: 3, 4") as warned:
        report = load_env(file)
    assert warned[0].filename == __file__  # the line of the person's call
    assert os.environ["TYPESAFE_API_KEY"] == KEY
    assert os.environ["OLD"] == "before"
    assert "OPENAI_API_KEY" not in os.environ
    assert [(v.name, v.variable, v.action) for v in report.variables] == [
        ("jev-key", "TYPESAFE_API_KEY", "set"),
        ("OLD", "OLD", "skipped"),
        ("OPENAI_API_KEY", "OPENAI_API_KEY", "skipped"),
    ]
    mark = hashlib.sha256(KEY.encode()).hexdigest()[:6]
    assert f"Loaded 1 variable from {file}: TYPESAFE_API_KEY #{mark} (from jev-key), OLD #" in repr(report)
    shown = repr(report) + repr(report.variables) + str(warned[0].message) + "".join(capsys.readouterr())
    assert not any(value in shown for value in (KEY, "after-value", "cd-secret"))
    assert _redact.redact(KEY) == "[secret:TYPESAFE_API_KEY]"
    load_env(file, override=True, quiet=True)
    assert os.environ["OLD"] == "after-value"


def test_an_exact_name_beats_an_alias_and_then_the_later_line(tmp_path):
    file = tmp_path / "x.env"
    file.write_text(f"TYPESAFE_API_KEY={KEY}\nJEV_KEY=other-0123456789\nX=1\nX=2\nlab-key=z-0123456789\n")
    report = load_env(file, set_env=False, aliases={"GROQ_API_KEY": "lab-key"})
    assert [v.action for v in report.variables] == ["registered", "duplicate", "duplicate", "registered", "registered"]
    assert "TYPESAFE_API_KEY" not in os.environ
    assert _providers.key_for("typesafe") == KEY  # only pyptr can use it
    assert _providers.key_for("groq") == "z-0123456789"


def test_a_projects_env_file_needs_trust(isolated):
    (isolated / ".env").write_text(f"GROQ_API_KEY={KEY}\n")
    with pytest.raises(ConfigError, match="not trusted"):
        load_env()
    assert _auth.stored_key("groq") is None
    _config.trust()
    assert _auth.stored_key("groq") == KEY  # read without load_env(), and not exported
    assert "GROQ_API_KEY" not in os.environ
    (isolated / ".pyptr").mkdir(exist_ok=True)
    (isolated / ".pyptr/.env").write_text("GROQ_API_KEY=first-0123456789\n")
    assert _auth.stored_key("groq") is None  # the change ended the trust
    _config.trust()
    assert _auth.stored_key("groq") == "first-0123456789"
    with pytest.raises(ConfigError, match="no file"):
        load_env("absent.env")
    with _lane.agent_code(), pytest.raises(PermissionDenied):
        load_env()


@pytest.mark.skipif(os.name != "posix" or not os.getuid(), reason="needs file modes")
@pytest.mark.filterwarnings("ignore:.*cannot be written")
def test_a_project_folder_of_someone_else_does_not_stop_a_call(isolated):
    folder = isolated / ".pyptr"
    folder.mkdir(exist_ok=True)
    folder.chmod(0)
    try:
        assert _auth.stored_key("groq") is None
        assert pyptr.peter("Go", model=fake("ok")).status == "done"
    finally:
        folder.chmod(0o700)


def test_a_program_that_agent_code_started_loads_keys_but_stores_none(tmp_path, monkeypatch):
    monkeypatch.setenv(_config.AGENT_ENV, "1")
    file = tmp_path / "lab.env"
    file.write_text(f"LAB_TOKEN={KEY}")
    assert "Loaded 1 variable" in repr(load_env(file, set_env=False))
    with pytest.raises(PermissionDenied):
        _auth.store("openai", api_key())
    assert not auth_file().exists()


# ---------------------------------------------------------------- OAuth


@pytest.fixture
def web():
    """An MCP server's metadata and its authorization server. `web.meta` and `web.about` can be changed."""

    class Handler(BaseHTTPRequestHandler):
        def answer(self, status, body, challenge=None):
            data = json.dumps(body).encode()
            self.send_response(status)
            if challenge:
                self.send_header("www-authenticate", challenge)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            web.asked.append(self.path)
            body = web.pages.get(self.path)
            self.answer(200 if body else 404, body or {"error": "none"})

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["content-length"]))
            if self.path == "/mcp":  # the server itself, asked without a token
                return self.answer(401, {}, web.challenge)
            as_json = "json" in self.headers["content-type"]
            sent = json.loads(raw) if as_json else {k: v[0] for k, v in parse_qs(raw.decode()).items()}
            with web.lock:
                web.posts.append((self.path, sent))
                self.answer(*web.reply(self.path, sent))

        def log_message(self, *args):
            pass

    def reply(path, sent):
        if path == "/register":
            return 201, {"client_id": "client-1", "redirect_uris": sent["redirect_uris"]}
        if path == "/api/v1/auth/keys":
            return 200, {"key": "or-key-0123456789"}
        if sent.get("refresh_token", f"refresh-{web.n:010}") != f"refresh-{web.n:010}":  # rotating: each is good once
            return 400, {"error": "invalid_grant", "error_description": f"bad {sent['refresh_token']}"}
        web.n += 1
        tokens = {"access_token": f"access-{web.n:010}", "refresh_token": f"refresh-{web.n:010}"}
        return 200, {**tokens, "token_type": "Bearer", "expires_in": web.life}

    web = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    web.asked, web.posts, web.n, web.life, web.lock, web.reply = [], [], 0, 3600, threading.Lock(), reply
    web.challenge = None
    web.url = f"http://127.0.0.1:{web.server_address[1]}"
    web.resource = f"{web.url}/mcp"
    web.about = {"resource": web.resource, "authorization_servers": [web.url], "scopes_supported": ["read", "write"]}
    web.meta = {
        "issuer": web.url,
        "authorization_endpoint": f"{web.url}/authorize",
        "token_endpoint": f"{web.url}/token",
        "registration_endpoint": f"{web.url}/register",
        "code_challenge_methods_supported": ["S256"],
    }
    web.pages = {
        "/.well-known/oauth-protected-resource/mcp": web.about,
        "/.well-known/oauth-authorization-server": web.meta,
    }
    threading.Thread(target=web.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    yield web
    web.shutdown()
    web.server_close()


@pytest.fixture
def browser(monkeypatch):
    """A person who signs in at once: the browser goes straight to the redirect with `back` in the query."""
    seen = types.SimpleNamespace(pages=[], back={}, statuses=[], texts=[])

    def visit(url):
        try:
            with urllib.request.urlopen(url, timeout=30) as page:
                seen.statuses.append(page.status)
                seen.texts.append(page.read().decode())
        except urllib.error.HTTPError as error:
            seen.statuses.append(error.code)

    def open_browser(url):
        query = {name: value[0] for name, value in parse_qs(urlsplit(url).query).items()}
        seen.pages.append((url.partition("?")[0], query))
        redirect = query.get("redirect_uri") or query["callback_url"]
        good = {"code": "code-0123456789", "state": query.get("state"), **seen.back}
        address = redirect + "?" + urlencode({k: v for k, v in good.items() if v is not None})
        first = [redirect.rpartition("/")[0] + "/other"] + [f"{redirect}?code=x&state=wrong"] * ("state" in query)
        for url in (*first, address, address):
            visit(url)
        return True

    monkeypatch.setattr(_auth, "open_browser", open_browser)
    return seen


def signed_in(web, **options):
    server = _auth.discover(web.resource)
    return _auth.sign_in(MCP, server, Answers(), **{"scope": "user", **options})


def test_pkce_follows_rfc_7636():
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert _auth._pkce(verifier)[1] == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    assert 43 <= len(_auth._pkce()[0]) <= 128


def test_sign_in_registers_checks_and_keeps_only_the_refresh_token(web, browser):
    assert signed_in(web) == "access-0000000001"
    assert browser.statuses == [404, 400, 200, 409]
    [(page, query)] = browser.pages
    redirect = query["redirect_uri"]
    assert page == f"{web.url}/authorize"
    assert redirect.startswith("http://127.0.0.1:")
    assert (query["client_id"], query["resource"], query["scope"]) == ("client-1", web.resource, "read write")
    (_, registered), (_, redeemed) = web.posts
    assert registered == {
        "client_name": "pyptr",
        "redirect_uris": [redirect],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "application_type": "native",
        "scope": "read write",
    }
    digest = hashlib.sha256(redeemed["code_verifier"].encode()).digest()
    assert query["code_challenge"] == base64.urlsafe_b64encode(digest).decode().rstrip("=")
    assert (redeemed["code"], redeemed["redirect_uri"]) == ("code-0123456789", redirect)
    assert redeemed["resource"] == web.resource
    record = saved()[MCP]
    assert (record["type"], record["refresh"]) == ("oauth", "refresh-0000000001")
    assert "access-" not in auth_file().read_text()
    assert _auth.oauth_token(MCP, web.resource) == "access-0000000001"
    assert len(web.posts) == 2
    assert "access-0000000001" not in _redact.redact("access-0000000001 refresh-0000000001")


def test_tokens_are_refreshed_and_belong_to_one_address(web, browser):
    signed_in(web, client_id="mine")
    _auth._access.clear()  # as in a new process
    assert _auth.oauth_token(MCP, web.resource) == "access-0000000002"
    assert web.posts[-1][1] == {
        "grant_type": "refresh_token",
        "refresh_token": "refresh-0000000001",
        "client_id": "mine",
        "resource": web.resource,
    }
    assert saved()[MCP]["refresh"] == "refresh-0000000002"
    assert _auth.oauth_token(MCP, web.resource, challenge="Bearer") == "access-0000000003"  # the server refused it
    assert _auth.oauth_token(MCP, "https://elsewhere.example/mcp") is None
    _auth.remove(MCP)
    assert _auth.oauth_token(MCP, web.resource) is None


def test_expired_tokens_and_ended_sign_ins(web, browser):
    web.life = 0.0001
    signed_in(web)
    assert _auth.oauth_token(MCP, web.resource) == "access-0000000002"
    web.n = 77  # the server withdrew the refresh token
    assert _auth.oauth_token(MCP, web.resource) is None
    web.reply = lambda path, sent: (503, {"error": f"down {sent['refresh_token']}"})
    with pytest.raises(ProviderError) as error:
        _auth.oauth_token(MCP, web.resource)
    assert "refresh-" not in str(error.value)


def test_a_rotating_token_is_redeemed_once_by_threads_and_processes(web, browser):
    signed_in(web)
    _auth._access.clear()
    got = []
    threads = [threading.Thread(target=lambda: got.append(_auth.oauth_token(MCP, web.resource))) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert got == ["access-0000000002"] * 4
    code = f"from pyptr import _auth; print(_auth.oauth_token({MCP!r}, {web.resource!r}) is not None)"
    children = [
        subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, env=dict(os.environ))
        for _ in range(3)
    ]
    assert [child.communicate(timeout=90)[0].strip() for child in children] == ["True"] * 3
    assert web.n == 5


def test_without_a_refresh_token_the_sign_in_ends_with_the_process(web, browser):
    web.reply = lambda path, sent: (200, {"client_id": "c", "access_token": "only-0123456789"})
    assert signed_in(web) == "only-0123456789"
    assert not auth_file().exists()
    assert _auth.oauth_token(MCP, web.resource) == "only-0123456789"
    _auth._access.clear()
    assert _auth.oauth_token(MCP, web.resource) is None


def test_a_token_typed_by_hand_is_used_until_the_server_refuses_it():
    _auth.store(MCP, api_key(resource="https://x.example/mcp"))
    assert _auth.oauth_token(MCP, "https://x.example/mcp") == KEY
    assert _auth.oauth_token(MCP, "https://x.example/mcp", challenge="Bearer") is None


def test_discovery_reads_the_challenge_first(web):
    web.pages["/meta"] = web.pages.pop("/.well-known/oauth-protected-resource/mcp")
    header = f'Bearer error="x", resource_metadata="{web.url}/meta", scope="a b"'
    server = _auth.discover(web.resource, challenge=header, scopes=["z"])
    assert (server.issuer, server.scope) == (web.url, "z a b")
    assert web.asked[0] == "/meta"
    assert _auth.discover(web.resource) is None  # no metadata: the server offers no OAuth
    web.challenge = header  # login() has no challenge, so the server is asked for one
    assert _auth.discover(web.resource).scope == "a b"
    web.pages["/.well-known/oauth-protected-resource"] = web.pages.pop("/meta")
    web.challenge = 'Bearer resource_metadata="http://169.254.169.254/meta"'  # not a safe place: not asked
    assert _auth.discover(web.resource).scope == "read write"


def test_issuers_with_a_path_are_asked_in_order(web):
    issuer = f"{web.url}/tenant"
    web.about["authorization_servers"] = [issuer]
    web.pages["/tenant/.well-known/openid-configuration"] = {**web.meta, "issuer": issuer}
    assert _auth.discover(web.resource).metadata["issuer"] == issuer
    assert web.asked[1:] == [
        "/.well-known/oauth-authorization-server/tenant",
        "/.well-known/openid-configuration/tenant",
        "/tenant/.well-known/openid-configuration",
    ]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"issuer": "https://evil.example"}, "another server"),
        ({"issuer": None}, "another server"),
        ({"code_challenge_methods_supported": ["plain"]}, "PKCE"),
        ({"code_challenge_methods_supported": None}, "PKCE"),
        ({"token_endpoint": None}, "https addresses"),
        ({"authorization_endpoint": "file:///bin/sh"}, "https addresses"),
        ({"token_endpoint": "http://plain.example/token"}, "https addresses"),
    ],
)
def test_metadata_that_cannot_be_trusted_is_refused(web, change, message):
    web.meta.update(change)
    with pytest.raises(SetupError, match=message):
        _auth.discover(web.resource)


def test_a_server_may_name_a_parent_of_its_address(web, browser):
    port = web.server_address[1]
    for named in (web.url, f"{web.url}/", f"HTTP://127.0.0.1:{port}/mcp"):
        web.about["resource"] = named
        assert _auth.discover(web.resource).audience == named
    web.about["resource"] = web.url
    signed_in(web)
    assert browser.pages[0][1]["resource"] == web.posts[-1][1]["resource"] == web.url
    assert saved()[MCP]["resource"] == web.resource  # the token is still for this address alone
    _auth._access.clear()
    assert _auth.oauth_token(MCP, web.resource)
    assert web.posts[-1][1]["resource"] == web.url
    assert _auth.oauth_token(MCP, web.url) is None
    for named in (f"{web.url}/mc", f"{web.url}/mcp/more", f"http://127.0.0.1:{port + 1}", ["x"]):
        web.about["resource"] = named
        with pytest.raises(SetupError, match="another address"):
            _auth.discover(web.resource)


@pytest.mark.parametrize(("named", "says"), [("/", ""), ("", "/")])
def test_a_final_slash_of_the_issuer_does_not_matter(web, browser, named, says):
    web.about["authorization_servers"] = [web.url + named]
    web.meta |= {"issuer": web.url + says, "authorization_response_iss_parameter_supported": True}
    browser.back = {"iss": web.url + says}
    assert signed_in(web)
    assert saved()[MCP]["issuer"] == web.url + says


def test_no_sign_in_for_a_server_that_is_not_encrypted(web, monkeypatch):
    monkeypatch.setattr(_auth, "LOOPBACK", ())  # as if the stand-in were another computer
    monkeypatch.setattr(_auth, "_metadata", lambda issuer: web.meta)
    with pytest.raises(SetupError, match="has no https address") as error:
        _auth.discover(web.resource)
    assert 'method="key"' in error.value.hint
    web.pages.clear()
    assert _auth.discover(web.resource) is None  # it offers none, so login() asks for a token


def test_metadata_of_another_resource_or_no_server_is_refused(web):
    web.about["resource"] = web.resource + "/"
    assert _auth.discover(web.resource)
    web.about["resource"] = "https://bank.example"
    with pytest.raises(SetupError, match="another address"):
        _auth.discover(web.resource)
    web.about["resource"] = web.resource
    for issuer in ("http://plain.example", "http://[broken", "file:///etc/passwd"):
        web.about["authorization_servers"] = issuer
        with pytest.raises(SetupError, match="no https address"):
            _auth.discover(web.resource)
    web.about["authorization_servers"] = [web.url]
    web.meta.clear()
    with pytest.raises(SetupError, match="no OAuth metadata"):
        _auth.discover(web.resource)


@pytest.mark.parametrize(
    ("back", "message"),
    [
        ({"error": "access_denied"}, r"declined it \(access_denied\)\."),
        (
            {"error": "invalid_scope", "error_description": f"no\x1b[2J{KEY} " + "x" * 300},
            r"declined it \(invalid_scope: no \[2J\[secret:lab\] x{100,200}\)\.",
        ),
        ({"iss": "https://evil.example"}, "iss"),
        ({"code": ""}, "no code"),
    ],
)
def test_a_wrong_answer_is_refused_before_the_code_is_redeemed(web, browser, back, message):
    browser.back = back
    _redact.register_secret("lab", KEY)
    with pytest.raises(SetupError, match=message):
        signed_in(web)
    assert "<p>Done. You can close this page and return to Python." in browser.texts[0]  # true of a refusal too
    assert [path for path, _ in web.posts] == ["/register"]
    assert not auth_file().exists()


def test_the_issuer_must_be_named_when_promised(web, browser):
    web.meta["authorization_response_iss_parameter_supported"] = True
    with pytest.raises(SetupError, match="iss"):
        signed_in(web)
    browser.back = {"iss": web.url}
    assert signed_in(web)


def test_without_a_browser_the_address_is_pasted(web, monkeypatch):
    monkeypatch.setattr(_auth, "open_browser", lambda url: False)

    def paste(change):
        def answer(question):
            page = next(line for line in question.splitlines() if line.startswith("http"))
            query = {name: value[0] for name, value in parse_qs(urlsplit(page).query).items()}
            return change(query["redirect_uri"], f"code=c-0123456789&state={query['state']}")

        return Answers(answer)

    server = _auth.discover(web.resource)
    assert _auth.sign_in(MCP, server, paste(lambda uri, q: f"  {uri}?{q} "), scope="session")
    assert not auth_file().exists()
    for change in (
        lambda uri, q: uri.replace("127.0.0.1", "localhost") + "?" + q,
        lambda uri, q: uri.replace("/callback", "/other") + "?" + q,
        lambda uri, q: q,
        lambda uri, q: f"{uri}?{q}x",
        lambda uri, q: "http://[bad",
    ):
        with pytest.raises(SetupError, match="refused"):
            _auth.sign_in(MCP, server, paste(change), scope="user")
    for word, status in (("/Skip", "skipped"), ("", "skipped"), ("/CANCEL", "cancelled"), (None, "cancelled")):
        with pytest.raises(_auth.Dismissed) as end:
            _auth.sign_in(MCP, server, paste(lambda uri, q, word=word: word), scope="user")
        assert str(end.value) == status


def test_a_client_id_is_asked_for_when_the_server_does_not_register(web, browser):
    del web.meta["registration_endpoint"]
    ask = Answers("my-client")
    _auth.sign_in(MCP, _auth.discover(web.resource), ask, scope="user")
    assert ask.questions == [f"Client id registered with {web.url}:"]
    assert browser.pages[0][1]["client_id"] == "my-client"


def test_nobody_signs_in(web, monkeypatch):
    monkeypatch.setattr(_auth, "open_browser", lambda url: True)
    monkeypatch.setattr(_auth, "SIGN_IN_WAIT", 0.0)
    with pytest.raises(SetupError, match="No sign-in arrived"):
        signed_in(web)


def test_a_port_in_use_is_reported(web):
    with pytest.raises(SetupError, match="Cannot listen"):
        signed_in(web, callback_port=web.server_address[1])


def test_openrouter_returns_a_key(web, browser):
    assert _auth.openrouter_key(f"{web.url}/api/v1", Answers()) == "or-key-0123456789"
    [(page, query)] = browser.pages
    assert page == f"{web.url}/auth"
    assert len(urlsplit(query["callback_url"]).path) == len("/callback/") + 16
    [(path, sent)] = web.posts
    assert path == "/api/v1/auth/keys"
    assert set(sent) == {"code", "code_verifier", "code_challenge_method"}


def test_no_browser_is_opened_over_ssh(monkeypatch):
    opened = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url) or True)
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("SSH_CONNECTION", "1 2 3 4")
    assert _auth.open_browser("https://x.example") is False
    monkeypatch.delenv("SSH_CONNECTION")
    assert _auth.open_browser("https://x.example") is True
    assert opened == ["https://x.example"]


# ---------------------------------------------------------------- what went wrong or could


def test_known_opens_the_system_store_only_when_asked(keyring):
    _auth.store("openai", api_key("in-the-keyring-0123"), scope="keyring")
    _auth.store("groq", api_key("in-the-file-0123456"))
    _auth.store("groq", api_key("in-memory-0123456789"), scope="session")
    asked, get = [], keyring.get_password
    keyring.get_password = lambda *item: asked.append(item) or get(*item)
    _redact._forms.clear()
    _redact._known.clear()
    _auth.known()
    assert not asked
    assert "in-the-file-0123456" in _redact._forms and "in-the-keyring-0123" not in _redact._forms
    _auth.known(keyring=True)
    assert asked and "in-the-keyring-0123" in _redact._forms


def test_a_server_that_cannot_be_reached_is_not_one_without_oauth():
    with pytest.raises(ProviderError, match=r"Cannot reach 127\.0\.0\.1:1"):
        _auth.discover("http://127.0.0.1:1/mcp")


def test_a_null_registration_endpoint_is_none(web):
    web.meta["registration_endpoint"] = None
    assert _auth._register(_auth.discover(web.resource), "http://127.0.0.1:1/callback") is None


@pytest.mark.parametrize("port", [99999, -1, "x", [1]])
def test_a_port_that_is_none_is_reported(web, port):
    with pytest.raises(SetupError, match="Cannot listen"):
        signed_in(web, callback_port=port)


def test_a_token_of_an_earlier_sign_in_is_not_sent_to_a_new_address(web, browser):
    signed_in(web)
    record = saved()
    record[MCP].update(resource=f"{web.url}/new", client_id="client-2", refresh="refresh-0000000001")
    auth_file().write_text(json.dumps(record))  # as another process does it
    assert _auth.oauth_token(MCP, web.resource) is None
    assert _auth.oauth_token(MCP, f"{web.url}/new") == "access-0000000002"


@pytest.mark.parametrize("end", ["store", "remove"])
def test_a_refresh_under_way_does_not_bring_the_old_credential_back(web, browser, end):
    signed_in(web)
    _auth._access.clear()
    began, finish = threading.Event(), threading.Event()

    def slow(path, sent):
        began.set()
        finish.wait(60)
        return 200, {"access_token": "late-0123456789", "refresh_token": "late-refresh-0123"}

    web.reply = slow
    change = {
        "store": lambda: _auth.store(MCP, api_key(resource=web.resource)),
        "remove": lambda: _auth.remove(MCP),
    }[end]
    refresh = threading.Thread(target=_auth.oauth_token, args=(MCP, web.resource))
    refresh.start()
    assert began.wait(60)
    other = threading.Thread(target=change)
    other.start()
    other.join(0.3)  # it waits for the refresh; without the lock it would be done now
    finish.set()
    refresh.join()
    other.join()
    assert _auth.oauth_token(MCP, web.resource) == (KEY if end == "store" else None)


def test_a_record_with_parts_missing_asks_for_a_sign_in():
    _auth.store(MCP, {"type": "oauth", "refresh": "refresh-0123456789", "resource": "https://x.example"})
    assert _auth.oauth_token(MCP, "https://x.example") is None


def test_the_interactive_token_and_a_person_who_stops(web, monkeypatch, browser):
    assert _auth.oauth_token(MCP, web.resource, interactive=True) == "access-0000000001"
    monkeypatch.setattr(_auth, "open_browser", lambda url: False)
    monkeypatch.setattr("pyptr._setup.Terminal", lambda: Answers("/cancel"))
    assert _auth.oauth_token(MCP, web.resource, interactive=True) is None
    web.pages.clear()
    assert _auth.oauth_token(MCP, web.resource, interactive=True) is None


@pytest.mark.parametrize("life", [None, "soon", -5, float("nan"), float("inf"), "60"])
def test_odd_expiry_times(web, browser, life):
    web.life = life
    assert signed_in(web) == "access-0000000001"
    assert _auth.oauth_token(MCP, web.resource) in ("access-0000000001", "access-0000000002")


@pytest.mark.parametrize("body", [[], "text", {}, {"access_token": None}, {"access_token": 5}])
def test_an_odd_token_answer_stores_nothing(web, browser, body):
    web.reply = lambda path, sent: (200, {"client_id": "c"} if path == "/register" else body)
    with pytest.raises(ProviderError, match="gave no access_token"):
        signed_in(web)
    assert not auth_file().exists()


def test_a_locked_system_store_is_said_without_the_key(keyring):
    def locked(*args):
        raise RuntimeError(f"locked {args}")

    keyring.set_password = locked
    with pytest.raises(SetupError, match="did not take it") as error:
        _auth.store("openai", api_key(), scope="keyring")
    assert KEY not in repr(error.value)
    assert not auth_file().exists()
    keyring.get_password = locked
    auth_file().write_text(json.dumps({"openai": {"type": "api_key", "keyring": {"service": "s", "username": "u"}}}))
    assert _auth.lookup("openai") is None
    assert _auth.remove("openai")


@pytest.mark.skipif(os.name != "posix" or not os.getuid(), reason="needs file modes")
def test_a_file_that_cannot_be_read_is_reported(tmp_path, isolated):
    file = tmp_path / "x.env"
    file.write_text(f"A_TOKEN={KEY}")
    file.chmod(0)
    with pytest.raises(ConfigError, match="Permission denied"):
        load_env(file)
    big = tmp_path / "big.env"
    big.write_bytes(b"A=1\n" * 300_000)
    with pytest.raises(ConfigError, match="too large"):
        load_env(big)


def test_hostile_env_files_are_read_in_linear_time():
    for text in ('A="' * 100_000, "A='x\n" * 100_000, "export " * 100_000, 'A="' + "\\" * 499_990, "=" * 500_000):
        lines, bad = _auth.read_env(text.encode())
        assert len(lines) + len(bad) >= 1


@pytest.mark.skipif(os.name != "posix" or not os.getuid(), reason="needs file modes")
def test_an_env_file_in_a_closed_folder_is_a_config_error(tmp_path):
    folder = tmp_path / "closed"
    folder.mkdir()
    (folder / "lab.env").write_text("A=1")
    folder.chmod(0)
    try:
        with pytest.raises(ConfigError, match="There is no file"):
            load_env(folder / "lab.env")
    finally:
        folder.chmod(0o700)


def test_env_values_keep_unicode_and_equal_signs():
    lines, bad = _auth.read_env('A=ключ=1=\nB="naïve \\$HOME"\nÜ=1\n9X=1\nC\n export D=1'.encode())
    assert [line.value for line in lines] == ["ключ=1=", "naïve $HOME", "1"]
    assert bad == [3, 4, 5]


def test_the_header_of_a_challenge():
    parse = _auth._challenge
    assert parse('Basic realm="a, \\"b\\"", Bearer scope="x y", error=invalid_token') == {
        "realm": 'a, "b"',
        "scope": "x y",
        "error": "invalid_token",
    }
    assert parse(None) == parse("Bearer") == {}
    parse('a="' + "\\" * 200_000)


def test_no_secret_of_a_sign_in_reaches_an_error_or_another_file(web, browser):
    signed_in(web)
    told = web.posts[-1][1]
    web.reply = lambda path, sent: (418, {"error": f"I got {json.dumps(sent)}"})
    _auth._access.clear()
    with pytest.raises(ProviderError) as error:
        _auth.oauth_token(MCP, web.resource)
    for secret in (told["code"], told["code_verifier"], "refresh-0000000001", "access-0000000001"):
        assert secret not in repr(error.value)
        for file in _config.home().rglob("*"):
            assert file.name == "auth.json" or not file.is_file() or secret not in file.read_text()
