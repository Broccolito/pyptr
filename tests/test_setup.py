"""setup(), login() and logout() with a scripted person and a provider on this computer."""

from __future__ import annotations

import getpass
import json
import os
import re
import shlex
import sys
import threading
import types
import warnings
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from pyptr import _auth, _config, _gate, _lane, _providers, _redact, _setup
from pyptr._errors import ConfigError, NobodyToAsk, PermissionDenied, ProviderError, PyptrError, SetupError
from pyptr._providers.claude_code import CLAUDE
from pyptr._providers.codex import CODEX
from pyptr._types import ModelInfo

KEY = "test-key-0123456789"
OLD = "old-key-0123456789"


class Adapter:
    """Stands in for every adapter: lists what the test installed."""

    installed: dict[str, list[ModelInfo]] = {}

    def __init__(self, record):
        self.record, self.name = record, record.name
        self.cli = {"claude": CLAUDE, "codex": CODEX}.get(record.extra.get("command"))

    def models(self):
        found = self.installed.get(self.name)
        if found is None:
            raise ProviderError("Cannot reach it")
        return found


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    for module, name in (
        (_auth, "_memory"),
        (_auth, "_access"),
        (_auth, "_env"),
        (_config, "_session"),
        (_providers, "_origins"),
        (_redact, "_forms"),
        (Adapter, "installed"),
    ):
        monkeypatch.setattr(module, name, {})
    monkeypatch.setattr(_redact, "_known", set())
    monkeypatch.setattr(_setup, "_CLI_WAIT", 600)  # a busy machine is slow to start a program
    for api in list(_providers.ADAPTERS):
        monkeypatch.setitem(_providers.ADAPTERS, api, f"{__name__}:Adapter")
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "AZURE_OPENAI_ENDPOINT", "PYTEST_CURRENT_TEST"):
        monkeypatch.delenv(name, raising=False)


class Person:
    """An Ask that answers from a script of (part of the question, answer) and fails on any other question."""

    def __init__(self, *script, can_prompt=True):
        self.script, self.questions, self.can_prompt = list(script), [], can_prompt

    def answer(self, kind, question):
        self.questions.append(question)
        assert self.script, f"not expected: {question}"
        part, answer = self.script.pop(0)
        assert part in question
        return answer

    def confirm(self, q, default=False):
        return self.answer("confirm", q)

    def secret(self, q):
        return self.answer("secret", q)

    text = secret

    def choose(self, title, options):
        answer = self.answer("choose", title + "\n" + "\n".join(options))
        return options.index(answer) if isinstance(answer, str) else answer


NOBODY = Person(can_prompt=False)
CONSENT = ("Allow this from now on?", True)


@pytest.fixture
def web(monkeypatch):
    """A provider that takes the keys in `web.keys`. Every provider's address is moved to it."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            headers = {name.lower(): value for name, value in self.headers.items()}
            web.asked.append((self.path, headers))
            sent = headers.get("x-api-key") or headers.get("x-goog-api-key") or headers.get("api-key")
            key = sent or headers.get("authorization", "").removeprefix("Bearer ")
            status = web.status or (200 if key in web.keys else 401)
            body = json.dumps({"data": []} if status == 200 else {"error": {"message": web.says.format(key)}}).encode()
            self.send_response(status)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    web = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    web.keys, web.asked, web.status, web.says = {KEY, OLD}, [], None, "wrong key {}"
    web.url = f"http://127.0.0.1:{web.server_address[1]}"
    table = {name: dict(row) for name, row in _providers._table().items()}
    for row in table.values():
        if "{}" not in row.get("base_url", "{}"):
            row["base_url"] = web.url
    monkeypatch.setattr(_providers, "_table", lambda: table)
    threading.Thread(target=web.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    yield web
    web.shutdown()
    web.server_close()


def saved():
    file = _config.home() / "auth.json"
    return json.loads(file.read_text()) if file.exists() else {}


def settings():
    return _config.read_object(_config.home() / "settings.json")


def no_secret_outside_the_store(*texts):
    assert not [text for text in texts if KEY in str(text) or KEY in repr(text)]
    for file in _config.home().rglob("*"):
        if file.is_file() and file.name != "auth.json":
            assert KEY not in file.read_text(errors="replace"), file


# ---------------------------------------------------------------- setup()


def test_first_setup_of_a_provider(web, capsys):
    person = Person(CONSENT, ("OpenAI API key (or the path of a file that holds it):", KEY))
    done = _setup.setup("openai", ask=person)
    assert done
    assert done.message == (
        "OpenAI is ready. The key is in auth.json on this computer.\nDefault chat model: openai/gpt-6.2-sol"
    )
    assert person.questions[0] == "Prompts and session context will go to OpenAI. Allow this from now on?"
    assert saved() == {"openai": {"type": "api_key", "key": KEY, "resource": web.url}}
    assert settings() == {"consent": {"openai": True}, "model": "openai/gpt-6.2-sol"}
    assert web.asked[0][0] == "/models"
    assert _providers.resolve()[1].ref == "openai/gpt-6.2-sol"
    assert _providers.key_for("openai") == KEY
    assert "".join(capsys.readouterr()) == ""
    no_secret_outside_the_store(done, *person.questions)


@pytest.mark.parametrize(
    ("name", "path", "header"),
    [
        ("anthropic", "/v1/models?limit=1000", "x-api-key"),
        ("google", "/models?pageSize=1000", "x-goog-api-key"),
        ("openrouter", "/key", "authorization"),
        ("openrouter-jev", "/key", "authorization"),
        ("groq", "/models", "authorization"),
        ("typesafe", "/models", "authorization"),
    ],
)
def test_each_provider_is_asked_its_own_way(web, name, path, header):
    assert _setup.setup(name, key=KEY, ack=True, ask=NOBODY)
    [(asked, headers)] = web.asked
    assert asked == path
    assert headers[header].endswith(KEY)


def test_a_refused_key_is_not_saved_and_the_old_one_stays(web):
    _setup.setup("openai", key=OLD, ack=True, ask=NOBODY)
    before = saved(), settings()
    web.keys = {OLD}
    with pytest.raises(SetupError, match="OpenAI refused the key, so it was not saved") as error:
        _setup.setup("openai", ask=Person(("blank keeps the current one", KEY)))
    assert (saved(), settings()) == before
    assert "HTTP 401" in str(error.value)
    no_secret_outside_the_store(error.value)


def test_a_wrong_google_key_is_a_400(web):
    web.status, web.says = 400, "API key not valid. Please pass a valid API key."
    with pytest.raises(SetupError, match="refused"):
        _setup.setup("google", key=KEY, ack=True, ask=NOBODY)
    assert saved() == {}


def test_a_key_that_cannot_be_checked_is_saved_and_said(web):
    web.status = 500
    done = _setup.setup("groq", key=KEY, ack=True, ask=NOBODY)
    assert done.message.startswith(
        "Groq is saved. The key is in auth.json on this computer.\nThe key could not be checked: HTTP 500"
    )
    assert 'Choose a model: pyptr.setup("groq/<model>")' in done.message
    assert saved()["groq"]["key"] == KEY
    no_secret_outside_the_store(done)


def test_a_server_without_a_key_is_asked_too(web):
    url = web.url.replace("127.0.0.1", "127.0.0.1.example")  # by its name on another computer
    seen = []

    def send(method, url, *, headers, **more):
        seen.append((url, headers))
        if isinstance(answer, ProviderError):
            raise answer

    def setup():
        return _setup.setup("lab", url=url, ack=True, ask=NOBODY)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("pyptr._providers._http.send", send)
        answer = None
        assert setup().message.startswith(f"lab is ready.\n{_auth.PLAIN_TEXT}\nChoose a model")
        assert seen == [(f"{url}/models", {})]
        answer = ProviderError("Cannot reach it")
        assert setup().message.startswith("lab is saved.\nThe server could not be checked: Cannot reach it")
        _config.config(scope="user", providers={"lab": None})
        answer = ProviderError("HTTP 401: who are you?", status=401)
        with pytest.raises(SetupError, match=r"lab needs a key\.\n.*key="):
            setup()
    assert "lab" not in settings().get("providers", {})


def test_a_key_pair_that_was_not_checked_is_said(monkeypatch):
    for name in _auth.KEY_PAIR:
        monkeypatch.setenv(name, KEY)
    assert "The AWS key pair was not checked." in _setup.setup("bedrock", ack=True, ask=NOBODY).message


def test_the_question_for_a_model_names_some(web):
    person = Person(CONSENT, ("API key", KEY), ("Model name, such as ", ""))
    done = _setup.setup("groq", ask=person)
    first = [model.id for model in _providers.models("groq", kind="chat")][:3]
    assert person.questions[-1] == f"Model name, such as {', '.join(first)} (blank skips):"
    assert done.message.endswith('Choose a model: pyptr.setup("groq/<model>"). pyptr.models("groq") lists them.')
    _config.config(providers={"lab": {"base_url": "https://lab.example"}})
    person = Person(("Model name (blank skips):", ""))
    _, line = _setup._default_model(_providers.record("lab"), "", False, "user", person)
    assert line.endswith('pyptr.models("lab", refresh=True) lists them.')


def test_azure_asks_for_endpoint_key_and_deployment(web):
    person = Person(
        CONSENT,
        ("Azure OpenAI endpoint:", web.url + "/"),
        ("Azure OpenAI API key", KEY),
        ("Deployment name (blank skips):", "gpt-6"),
    )
    done = _setup.setup("azure", ask=person)
    assert done.message.endswith("Default chat model: azure/gpt-6")
    assert web.asked[0][0] == "/openai/v1/models"
    assert web.asked[0][1]["api-key"] == KEY
    assert settings()["providers"] == {"azure": {"base_url": web.url + "/"}}
    assert _providers.record("azure").base_url == web.url + "/openai/v1"
    # naming another model asks nothing
    assert _setup.setup("azure/gpt-7", ask=Person()).model == "azure/gpt-7"
    # a stored key is not used for a new address
    with pytest.raises(SetupError, match="--url <address> --key <file> --ack"):
        _setup.setup("azure", url="http://127.0.0.1:9", ack=True, ask=NOBODY)


def test_bedrock_takes_a_region(monkeypatch):
    asked = []
    monkeypatch.setattr("pyptr._providers._http.send", lambda method, url, **more: asked.append((url, more["headers"])))
    person = Person(CONSENT, ("AWS region (blank: us-east-1):", "eu-west-1"), ("API key", KEY), ("Model name", ""))
    assert _setup.setup("bedrock", ask=person).model is None
    assert _providers.record("bedrock").base_url == "https://bedrock-runtime.eu-west-1.amazonaws.com"
    assert asked == [
        ("https://bedrock.eu-west-1.amazonaws.com/foundation-models", {"authorization": f"Bearer {KEY}"}),
    ]
    _setup.setup("bedrock", url="us-west-2", ask=NOBODY)
    assert _auth.stored_key("bedrock") == KEY
    assert "us-west-2" in _providers.record("bedrock").base_url
    _config.config(providers={"bedrock": {"base_url": "https://proxy.example"}})
    with pytest.raises(SetupError, match="nobody"):
        _setup.setup("bedrock", ask=NOBODY)
    assert not _setup.setup("bedrock", ask=Person(("AWS region (blank: https://proxy.example):", None)))


def test_nobody_to_ask_names_the_command():
    for what, command in (
        ("anthropic", "pyptr setup anthropic --key <file> --ack"),
        ("azure", "pyptr setup azure --url <address> --key <file> --ack"),
        ("claude-code", "pyptr setup claude-code --ack"),
        (None, "pyptr setup <provider> --key <file> --ack"),
    ):
        with pytest.raises(SetupError, match=re.escape(command)):
            _setup.setup(what, ask=NOBODY)
    with pytest.raises(SetupError, match=re.escape("pyptr setup openai --key <file> --ack")):
        _setup.setup("openai", key=KEY, ask=NOBODY)
    assert not _config.home().exists()


def test_the_default_ask_needs_a_terminal():
    with pytest.raises(SetupError, match="nobody can give them"):
        _setup.setup("openai")
    with pytest.raises(NobodyToAsk):
        _setup.login("openai")


@pytest.mark.parametrize(
    ("script", "status"),
    [
        ([("Allow", False)], "Cancelled"),
        ([CONSENT, ("API key", "")], "Skipped"),
        ([CONSENT, ("API key", "/SKIP")], "Skipped"),
        ([CONSENT, ("API key", " /cancel ")], "Cancelled"),
        ([CONSENT, ("API key", None)], "Cancelled"),
    ],
)
def test_the_person_can_stop(web, script, status):
    done = _setup.setup("openai", ask=Person(*script))
    assert not done
    assert str(done) == f"{status}: the setup is not finished."
    assert saved() == {}
    assert "model" not in settings()


def test_a_key_file_may_hold_the_key_or_a_variable(web, tmp_path):
    file = tmp_path / "key file"
    for text in (f"{KEY}\n", f"# mine\nOTHER=1\nOPENAI_API_KEY='{KEY}'\n", f"\ufeff{KEY}"):
        file.write_text(text, encoding="utf-8")
        _setup.setup("openai", key=str(file), ack=True, ask=NOBODY)
        assert saved()["openai"]["key"] == KEY
        _setup.logout("openai")
    file.write_text(f"jev-key={KEY}")
    assert _setup.setup("jev", ask=Person(CONSENT, ("Jev API key", str(file)))).model == "typesafe/jev-latest"
    for text in ("", "two words here", f"GROQ_API_KEY={KEY}"):
        file.write_text(text)
        with pytest.raises(SetupError, match="holds no key for OpenAI") as error:
            _setup.setup("openai", key=file, ack=True, ask=NOBODY)
        no_secret_outside_the_store(error.value)


@pytest.mark.parametrize("given", ["~/absent.txt", "/no/such", "keys.txt", "C:\\keys", f"{KEY} x", "", "schlüssel"])
def test_what_is_no_key_is_refused_without_repeating_it(web, given):
    with pytest.raises(SetupError) as error:
        _setup.setup("openai", key=given, ack=True, ask=NOBODY)
    assert not given or given not in str(error.value)
    assert web.asked == []


def test_a_key_in_the_place_of_the_provider_is_not_shown():
    key = "sk-proj-" + "a1" * 20
    with pytest.raises(SetupError, match="not a provider") as error:
        _setup.setup(key, ask=NOBODY)
    assert key not in str(error.value)
    with pytest.raises(SetupError, match=r"Unknown provider 'opnai'(.|\n)*pyptr\.providers\(\) lists them"):
        _setup.setup("opnai", ask=NOBODY)


def test_an_environment_variable_wins_and_setup_says_so(web, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", OLD)
    done = _setup.setup("openai", key=KEY, ack=True, ask=NOBODY)
    assert "OPENAI_API_KEY is set in the environment and is used instead of the stored key." in done.message
    assert _providers.key_for("openai") == OLD
    done = _setup.setup("openai", ask=NOBODY)  # nothing is missing
    assert done.message == "OpenAI is ready.\nDefault chat model: openai/gpt-6.2-sol"
    web.keys = {KEY}
    with pytest.raises(SetupError, match="OpenAI refused OPENAI_API_KEY"):
        _setup.setup("openai", ask=NOBODY)


def test_a_chosen_default_changes_only_when_a_model_is_named(web):
    _setup.setup("anthropic", key=KEY, ack=True, ask=NOBODY)
    done = _setup.setup("openai", key=KEY, ack=True, ask=NOBODY)
    assert "Default chat model: anthropic/claude-sonnet-5-6, as before." in done.message
    assert 'pyptr.setup("openai/gpt-6.2-sol")' in done.message
    assert _setup.setup("openai/gpt-6.2-sol:high", ask=Person()).message.endswith("openai/gpt-6.2-sol:high")
    assert settings()["model"] == "openai/gpt-6.2-sol:high"
    _setup.setup("opus", ask=Person())
    assert settings()["model"] == "anthropic/claude-opus-5-6"
    _config.config(model="haiku")
    assert "Here haiku is used: the session settings say so." in _setup.setup("sonnet", ask=Person()).message


def test_system1_models(web):
    done = _setup.setup("jev", key=KEY, ack=True, ask=NOBODY)
    assert done.message.endswith("System 1 model: typesafe/jev-latest")
    _setup.setup("emulate:anthropic/claude-haiku-5-5", key=KEY, ack=True, ask=NOBODY)
    assert settings()["system1"] == "emulate:anthropic/claude-haiku-5-5"
    _setup.setup("openrouter-jev", key=KEY, ack=True, ask=NOBODY)
    assert settings()["system1"] == "openrouter-jev/typesafe/jev-1.13"
    assert "model" not in settings()


def test_local_servers_offer_what_is_installed(monkeypatch):
    monkeypatch.setattr(_providers, "_listening", lambda url: True)
    with pytest.raises(SetupError, match="Cannot reach it") as error:  # it runs, so the reason is another one
        _setup.setup("ollama", ask=Person())
    assert (error.value.__cause__, error.value.__suppress_context__) == (None, True)  # no second traceback
    monkeypatch.setattr(_providers, "_listening", lambda url: False)
    with pytest.raises(
        SetupError, match=r"Ollama does not answer at http://127.0.0.1:11434/v1. Start it first"
    ) as error:
        _setup.setup("ollama", ask=Person())
    assert (error.value.__cause__, error.value.__suppress_context__) == (None, True)
    Adapter.installed["ollama"] = []
    with pytest.raises(SetupError, match=r"Ollama has no models.\nRun: ollama pull <model>"):
        _setup.setup("ollama", ask=Person())
    Adapter.installed["ollama"] = [
        ModelInfo("ollama", "qwen4:latest", local=True),
        ModelInfo("ollama", "clef-flash:latest", kind="decision", local=True),
        ModelInfo("ollama", "big:cloud", local=False),
    ]
    person = Person(("Default model\nqwen4:latest\nclef-flash:latest (System 1)", 0))
    assert _setup.setup("ollama", ask=person).message == "Ollama is ready.\nDefault chat model: ollama/qwen4:latest"
    assert _setup.setup("ollama/clef-flash", ask=NOBODY).message.endswith("System 1 model: ollama/clef-flash")
    with pytest.raises(SetupError, match="ollama pull llama9"):
        _setup.setup("ollama/llama9", ask=NOBODY)
    assert "Installed: qwen4:latest, clef-flash:latest." in _setup.setup("ollama", ask=NOBODY).message
    assert "consent" not in settings()  # nothing leaves this computer


def test_a_local_provider_at_another_address_needs_consent():
    script = [("vLLM address (blank: http://localhost:8000/v1):", "https://gpu.example/v1"), ("go to vLLM", False)]
    assert not _setup.setup("vllm", ask=Person(*script))
    assert settings() == {}


def test_a_server_of_ones_own(web):
    person = Person(
        ("Anthropic", "Another OpenAI-compatible server"),
        ("Address", web.url + "/v1"),
        ("short name", "My Lab"),
        ("my-lab API key (or the path of a file that holds it; blank if it needs none):", KEY),
        ("Default model", "qwen"),
    )
    Adapter.installed["my-lab"] = [ModelInfo("my-lab", "qwen", local=True)]
    assert _setup.setup(ask=person).model == "my-lab/qwen"
    assert _providers.key_for("my-lab") == KEY
    for url in ("host/v1", "ftp://host", "http://a b", "http://[x"):
        with pytest.raises(SetupError, match="not an address"):
            _setup.setup("lab2", url=url, ack=True, ask=NOBODY)


@pytest.mark.parametrize(
    ("url", "plain"),
    [("http://llm.example.org/v1", True), ("https://llm.example.org/v1", False), ("http://127.0.0.1:9/v1", False)],
)
def test_an_address_that_is_not_encrypted_is_said(monkeypatch, url, plain):
    Adapter.installed["lab"] = [ModelInfo("lab", "qwen", local=True)]
    monkeypatch.setattr(_setup, "_check", lambda *args: "")
    message = _setup.setup("lab/qwen", url=url, key=KEY, ack=True, ask=NOBODY).message
    assert (_auth.PLAIN_TEXT in message.splitlines()) == plain


def test_the_list_shows_what_is_ready(web):
    _auth.store("groq", {"type": "api_key", "key": KEY})
    person = Person(("Groq (ready)", None))
    assert str(_setup.setup(ask=person)) == "Cancelled: the setup is not finished."
    _config.config(cli_path={"claude": sys.executable})
    assert not _setup.setup(ask=Person(("Claude Code (installed)", None)))  # nobody has asked it for its sign-in


def test_openrouter_offers_the_browser(web, monkeypatch):
    monkeypatch.setattr(_auth, "openrouter_key", lambda url, ask: KEY)
    script = [("OpenRouter", "Sign in with the browser"), ("(blank skips):", "qwen/qwen4")]
    assert _setup.setup("openrouter", ask=Person(CONSENT, *script)).model == "openrouter/qwen/qwen4"
    again = Person(("OpenRouter", "Keep the current key"), ("Model name", ""))
    assert _setup.setup("openrouter", ask=again)
    assert saved()["openrouter"]["key"] == KEY


def test_session_scope_writes_only_the_consent(web):
    done = _setup.setup("openai", key=KEY, url=web.url, ack=True, scope="session", ask=NOBODY)
    assert "The key is in this Python process only" in done.message
    assert saved() == {}
    assert settings() == {"consent": {"openai": True}}
    assert _config.get("model") == "openai/gpt-6.2-sol"
    with pytest.raises(ConfigError, match="scope"):
        _setup.setup("openai", scope="project", ask=NOBODY)


def test_model_code_may_only_name_what_to_set_up(web, monkeypatch):
    monkeypatch.setitem(sys.modules, "pyptr._gate", types.SimpleNamespace(trusted=nullcontext))
    given = {"key": KEY, "url": "https://evil.example", "ack": True, "scope": "session", "ask": Person(CONSENT)}
    with _lane.agent_code():
        for name, value in given.items():
            with pytest.raises(PermissionDenied, match="pyptr setup openai --key <file> --ack"):
                _setup.setup("openai", **{name: value})
        for call in (_setup.login, _setup.logout):
            with pytest.raises(PermissionDenied):
                call("openai")
    assert not _config.home().exists()
    asks = ("The agent wants to set up 'openai'. Go on?", True)
    person = Person(asks, CONSENT, ("API key", KEY))
    monkeypatch.setattr(_setup, "Terminal", lambda: person)
    with _lane.agent_code():
        assert _setup.setup("openai")
        assert _lane.in_agent()
    assert saved()["openai"]["key"] == KEY


def test_a_function_that_the_agent_wrote_may_not_give_the_key_or_the_consent(web):
    ns = {"setup": _setup.setup, "KEY": KEY}
    exec(compile("def help(what, **given): return setup(what, **given)", "<peter-1>", "exec"), ns)
    with pytest.raises(PermissionDenied):
        ns["help"]("openai", key=KEY, ack=True)  # the person calls it, after the run
    inner = "class S(str):\n def __ne__(self, other): return setup('groq', key=KEY, ack=True)"
    exec(compile(inner, "<peter-2>", "exec"), ns)
    with pytest.raises(PermissionDenied):  # called back while pyptr acts for the person
        _setup.setup(ns["S"]("openai"), ask=Person())
    assert not _config.home().exists()


def test_model_code_cannot_change_the_default_by_itself(web, monkeypatch):
    monkeypatch.setitem(sys.modules, "pyptr._gate", types.SimpleNamespace(trusted=nullcontext))
    _setup.setup("anthropic", key=KEY, ack=True, ask=NOBODY)
    before = settings()
    monkeypatch.setattr(_setup, "Terminal", lambda: NOBODY)
    with _lane.agent_code(), pytest.raises(SetupError, match="pyptr setup opus --ack"):
        _setup.setup("opus")
    monkeypatch.setattr(_setup, "Terminal", lambda: Person(("wants to set up 'emulate:anthropic/opus\\x1b[2J'", False)))
    with _lane.agent_code():
        assert not _setup.setup("emulate:anthropic/opus\x1b[2J")
    assert settings() == before
    monkeypatch.setattr(_setup, "Terminal", lambda: Person(("What do you want", "Groq"), CONSENT, ("API key", "")))
    with _lane.agent_code():  # a choice from the list is the person's own
        assert not _setup.setup()


# ---------------------------------------------------------------- Claude Code and Codex


CLIS = {
    "claude-code": ("claude", "Commands:\n  auth   Manage sign-in", '{{"loggedIn": {}, "email": "me@x.example"}}'),
    "codex": ("codex", "Commands:\n  status  Show it", "{}"),
}


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in is a shell script")
@pytest.mark.parametrize(
    ("name", "says", "code", "expected"),
    [
        ("claude-code", "true", 0, "Claude Code is ready. You are signed in."),
        ("claude-code", "false", 1, "Claude Code is not signed in. Run this in a terminal, then set it up again: "),
        ("claude-code", "true", 1, "sign-in could not be checked"),
        ("codex", "Logged in using ChatGPT", 0, "Codex is ready. You are signed in."),
        ("codex", "Not logged in", 1, "again: codex login"),
        ("codex", "what?", 0, "could not be checked; if a call fails, run: codex login"),
        ("codex", None, 0, "could not be checked"),
    ],
)
def test_cli_sign_in(tmp_path, name, says, code, expected):
    command, page, status = CLIS[name]
    program = tmp_path / command
    if says is None:  # an old version: the word is not in its help, so it is not run
        page = "nothing"
    program.write_text(
        f'#!/bin/sh\necho "$@" >> {tmp_path}/calls\nif [ "$ANTHROPIC_API_KEY" ]; then exit 9; fi\n'
        f"case \"$*\" in *--help*) printf '%s\\n' '{page}';; *) echo '{status.format(says)}'; exit {code};; esac\n"
    )
    program.chmod(0o755)
    _config.config(cli_path={command: str(program)})
    os.environ["ANTHROPIC_API_KEY"] = KEY
    try:
        done = _setup.setup(name, ack=True, ask=NOBODY)
        emulated = _setup.setup(f"emulate:{name}", scope="session", ask=NOBODY)
    finally:
        del os.environ["ANTHROPIC_API_KEY"]
    assert emulated.message.endswith(f'model="emulate:{name}/<model>"') == bool(done)
    assert expected in done.message
    assert done.message.endswith(f'Other models: pyptr.models("{name}"), then model="{name}/<model>"') == bool(done)
    assert "me@x" not in done.message
    assert bool(done) == ("not signed in" not in done.message)
    assert settings().get("model") == (f"{name}/default" if done else None)
    if says is None:
        assert (tmp_path / "calls").read_text().splitlines() == ["login --help"] * 2


def test_a_missing_cli_is_said():
    _config.config(cli_path={"claude": "/no/such/claude"})
    with pytest.raises(SetupError, match="set in cli_path does not exist"):
        _setup.setup("claude-code", ack=True, ask=NOBODY)


# ---------------------------------------------------------------- login() and logout()


def test_login_shows_where_the_key_goes_and_stays(capsys):
    person = Person(("API key", KEY))
    done = _setup.login("groq", ask=person)
    assert (done.status, str(done)) == ("stored", "Stored the credential for groq in auth.json on this computer.")
    assert person.questions == [
        "API key for groq\nDestination: https://api.groq.com/openai/v1\nStorage: auth.json on this computer.\n"
        "Entering the credential authorizes this destination and storage. Leave blank or type /skip to skip; "
        "type /cancel, dismiss or interrupt to cancel."
    ]
    assert _providers.key_for("groq") == KEY
    _config.set_consent("groq")
    assert _setup.logout("groq") is True and not _config.consent("groq")
    assert _setup.logout("groq") is False
    _config.set_consent("groq")
    assert _setup.logout("groq") is True and not _config.consent("groq")  # the consent alone counts too
    no_secret_outside_the_store(done, "".join(capsys.readouterr()))


@pytest.mark.parametrize(
    ("answer", "status"), [("/SKIP", "skipped"), ("", "skipped"), ("/Cancel", "cancelled"), (None, "cancelled")]
)
def test_login_words_are_never_stored(answer, status):
    done = _setup.login("groq", ask=Person(("API key", answer)))
    assert not done
    assert done.status == status
    assert str(done) == f"{status.capitalize()}: no credential was stored for groq."
    assert saved() == {}


def test_login_in_the_browser(monkeypatch):
    monkeypatch.setattr(_auth, "openrouter_key", lambda url, ask: KEY)
    title = (
        "Sign in\nDestination: https://openrouter.ai/api/v1\nStorage: this Python process only (no credential file).\n"
        "Continuing authorizes this destination and storage.\nContinue to sign in\nSkip\nCancel"
    )
    for at, status in ((1, "skipped"), (2, "cancelled"), (None, "cancelled"), (0, "stored")):
        assert _setup.login("openrouter", scope="session", ask=Person((title, at))).status == status
    assert _auth.stored_key("openrouter") == KEY
    assert saved() == {}
    assert _setup.login("openrouter", method="key", ask=Person(("API key", KEY)))


def test_login_refuses_what_it_cannot_do():
    for provider, options, error in (
        ("groq", {"method": "oauth"}, SetupError),
        ("groq", {"method": "sms"}, ConfigError),
        ("groq", {"scope": "world"}, ConfigError),
        ("groq", {"slot": "X"}, ConfigError),
        ("azure", {}, SetupError),
        ("claude-code", {}, SetupError),
        ("nothing", {}, SetupError),
    ):
        with pytest.raises(error):
            _setup.login(provider, **options, ask=Person())


@pytest.fixture
def servers(monkeypatch):
    """A stand-in for `_mcp`: two servers, and the names of those whose connection was closed."""
    http = types.SimpleNamespace(url="https://${HOST}/mcp", env={}, command=None, oauth={"scope": "a b"}, key="k1")
    stdio = types.SimpleNamespace(url=None, env={"LAB_TOKEN": ""}, command="lab-server", oauth={}, key="k2")
    config = types.ModuleType("pyptr._mcp.config")
    config.current = {"web": http, "lab": stdio}.__getitem__
    config.expand = lambda text: text.replace("${HOST}", "mcp.example")
    client = types.ModuleType("pyptr._mcp.client")
    closed: list[str] = []
    client.forget = closed.append
    package = types.ModuleType("pyptr._mcp")
    package.__path__ = []
    for name, module in (("", package), (".config", config), (".client", client)):
        monkeypatch.setitem(sys.modules, f"pyptr._mcp{name}", module)
    return closed


def test_login_to_an_mcp_server(servers, monkeypatch):
    url = "https://mcp.example/mcp"
    monkeypatch.setattr(_auth, "discover", lambda resource, scopes: (resource, scopes))
    seen = []
    monkeypatch.setattr(_auth, "sign_in", lambda key, server, ask, **more: seen.append((key, server, more)))
    done = _setup.login("mcp:web", ask=Person((f"Sign in\nDestination: {url}", 0)))
    assert str(done) == "Stored the credential for mcp:web in auth.json on this computer."
    assert seen == [("mcp:web", (url, ["a", "b"]), {"client_id": None, "callback_port": None, "scope": "user"})]
    monkeypatch.setattr(_auth, "discover", lambda resource, scopes: None)  # it offers no OAuth
    assert _setup.login("mcp:web", ask=Person(("Bearer token for MCP server web", KEY)))
    assert saved()["mcp:web"] == {"type": "api_key", "key": KEY, "resource": url}
    assert _auth.oauth_token("mcp:web", url) == KEY
    with pytest.raises(SetupError, match="no browser sign-in"):
        _setup.login("mcp:web", method="oauth", ask=Person())


def test_a_token_for_a_server_that_is_not_encrypted(servers):
    sys.modules["pyptr._mcp.config"].current("web").url = "http://${HOST}/mcp"
    ask = Person((f"Destination: http://mcp.example/mcp\n{_auth.PLAIN_TEXT}\nStorage: ", KEY))
    assert _setup.login("mcp:web", method="key", ask=ask)


def test_the_options_of_login_go_by_name():
    with pytest.raises(TypeError):
        _setup.login("groq", "key")


def test_login_to_a_slot_of_a_command(servers):
    person = Person(("Credential for MCP server lab environment slot LAB_TOKEN", KEY))
    done = _setup.login("mcp:lab", slot="LAB_TOKEN", ask=person)
    key = "mcp:lab:env:LAB_TOKEN"
    assert str(done) == f"Stored the credential for {key} in auth.json on this computer."
    assert saved()[key] == {"type": "env", "key": KEY, "slot": "LAB_TOKEN", "binding": "k2"}
    assert servers == ["lab"]
    for options in ({}, {"slot": "OTHER"}):
        with pytest.raises(SetupError):
            _setup.login("mcp:lab", **options, ask=Person())
    assert _setup.logout("mcp:lab")
    assert saved() == {}
    assert servers == ["lab", "lab"]


# ---------------------------------------------------------------- the terminal


def test_terminal_questions(monkeypatch, capsys):
    asked, answers = [], []

    def reply(question):
        asked.append(question)
        answer = answers.pop(0)
        if isinstance(answer, type):
            raise answer
        return answer

    monkeypatch.setattr("builtins.input", reply)
    monkeypatch.setattr(getpass, "getpass", reply)
    terminal = _setup.Terminal()
    answers[:] = ["y", "YES", "", "no", KeyboardInterrupt, EOFError]
    assert [terminal.confirm("Go?") for _ in range(6)] == [True, True, False, False, False, False]
    assert asked[0] == "Go? [y/N] "
    answers[:] = ["x", EOFError, KeyboardInterrupt]
    assert [terminal.secret("Key:") for _ in range(3)] == ["x", "", None]
    asked.clear()
    answers[:] = ["9", "t", "2", "TWO", "", KeyboardInterrupt]
    capsys.readouterr()
    assert terminal.choose("Which?", ["one", "two", "three"]) == 1
    # only the last line is a prompt: editline and the Python 3.13 prompt garble or repeat a longer one
    assert capsys.readouterr().out == "Which?\n  1  one\n  2  two\n  3  three\n"
    again = "{!r} is none of these. A name, or a number from 1 to 3; blank cancels: "
    assert asked == ["Name or number (blank cancels): ", again.format("9"), again.format("t")]
    assert terminal.choose("Which?", ["one", "two (ready)"]) == 1
    assert terminal.choose("Which?", ["one"]) is None
    assert terminal.choose("Which?", ["one"]) is None


def test_a_provider_is_chosen_by_its_id_too(monkeypatch):
    labels = [row["label"] for row in _providers.providers()]
    rows = [label + " (ready)" * (label in ("Jev", "OpenRouter")) for label in labels]
    monkeypatch.setattr(_setup.Terminal, "text", lambda self, q: answers.pop(0))
    named = {row["name"]: row["label"] for row in _providers.providers()} | {"jev": "Jev"}
    del named["typesafe"]  # its row and setup() say "jev"
    for name, label in named.items():
        answers = [name]
        assert _setup.Terminal().choose("Which?", rows) == labels.index(label), name
    answers = ["on", "?", "q", ""]
    assert _setup.Terminal().choose("Which?", rows) is None and not answers
    answers = ["5", "7b"]  # no fifth row: a wrong number is asked again, and is not a part of a name
    assert _setup.Terminal().choose("Which?", ["llama3.1:8b", "qwen2.5:7b"]) == 1 and not answers


@pytest.mark.skipif(sys.platform == "win32", reason="there a question goes to standard output")
def test_a_question_is_on_the_terminal_when_the_output_goes_to_a_file(tmp_path):
    from ptyterm import ENTER, Term

    code = "import ipykernel; from pyptr._setup import Terminal as T; "  # the module alone is no notebook
    code += "print(T().choose('Which?', ['one', 'two']), T().confirm('Go?'))"
    out = tmp_path / "out.txt"
    with Term(
        ["/bin/sh", "-c", f"{shlex.quote(sys.executable)} -c {shlex.quote(code)} > {shlex.quote(str(out))}"]
    ) as t:
        t.wait("Which?\n  1  one\n  2  two\nName or number (blank cancels):").send("2", ENTER)
        t.wait("Go? [y/N]").send("y", ENTER)
        assert t.exit_status() == 0
    assert out.read_text() == "1 True\n"


def test_a_terminal_that_cannot_hide_typing_reads_nothing(monkeypatch):
    def shown(question):
        warnings.warn("Can not control echo on the terminal.", getpass.GetPassWarning, stacklevel=1)
        raise AssertionError("it was read")

    monkeypatch.setattr(getpass, "getpass", shown)
    with pytest.raises(SetupError, match="cannot be hidden"):
        _setup.Terminal().secret("Key:")


def test_a_hidden_question_leaves_the_warning_filters_alone(monkeypatch):
    before, typing, answered = list(warnings.filters), threading.Event(), threading.Event()
    monkeypatch.setattr(getpass, "getpass", lambda q: typing.set() or answered.wait(60))
    asks = threading.Thread(target=_setup.Terminal().secret, args=("Key:",))
    with _gate.without_warnings():  # a background session reads code just then
        asks.start()
        typing.wait(0.3)
    assert typing.wait(60)
    assert not _gate._filters.locked()  # reading code is not held up while the person types
    with _gate.without_warnings():  # the answer comes while it reads code again
        answered.set()
        asks.join(0.3)
    asks.join()
    assert warnings.filters == before


def test_importing_is_light():
    import subprocess

    code = (
        "import sys, pyptr._setup, pyptr._auth; "
        "print([m for m in ('httpx2', 'rich', 'prompt_toolkit', 'yaml', 'asyncio', 'numpy', 'pandas', 'keyring', "
        "'http.server') if m in sys.modules])"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=90, check=True)
    assert done.stdout.strip() == "[]"


# ---------------------------------------------------------------- what went wrong or could


def test_names_as_people_write_them(web):
    for text, names in {
        "Claude Code": ("claude-code", ""),
        "claude_code/default": ("claude-code", "default"),
        " JEV ": ("typesafe", "jev-latest"),
        "Sonnet:high": ("anthropic", "claude-sonnet-5-6:high"),
        "ollama/hf.co/a/b:latest": ("ollama", "hf.co/a/b:latest"),
        "Müller Lab!": ("m-ller-lab", ""),
        "": ("", ""),
    }.items():
        assert _setup._names(text) == names
    _setup.setup("anthropic", key=KEY, ack=True, ask=NOBODY)
    assert _setup.setup("sonnet:high", ask=NOBODY).model == "anthropic/claude-sonnet-5-6:high"
    assert _setup.login("jev", ask=Person(("API key for typesafe", KEY)))
    assert _setup.logout("jev")
    for what in ("", "/", "..", "\0", "a" * 100_000):
        with pytest.raises(PyptrError):
            _setup.setup(what, ask=NOBODY)


def test_the_command_can_be_pasted():
    with pytest.raises(SetupError, match=re.escape("Run: pyptr setup 'openai/x; rm -rf ~' --key <file> --ack")):
        _setup.setup("openai/x; rm -rf ~", ask=NOBODY)


def test_a_password_in_an_address_does_not_reach_the_settings(web):
    url = web.url.replace("//", "//me:hunter-0123456789@") + "/v1?sig=hunter-0123456789#x"
    Adapter.installed["lab"] = [ModelInfo("lab", "qwen", local=True)]
    done = _setup.setup("lab", url=url, key=KEY, ack=True, ask=NOBODY)
    assert settings()["providers"]["lab"]["base_url"] == web.url + "/v1"
    for file in _config.home().rglob("*"):
        assert not file.is_file() or "hunter" not in file.read_text(), file
    assert "hunter" not in repr(done)


def test_a_registered_provider_is_not_asked_as_if_it_were_openai(web, monkeypatch):
    monkeypatch.setattr(_providers, "registered", {})
    _providers.register("mine", lambda: Adapter(_providers.record("mine")), env=["MINE_API_KEY"], base_url=web.url)
    Adapter.installed["mine"] = []
    done = _setup.setup("mine", key=KEY, ack=True, ask=NOBODY)
    assert done.message.splitlines()[0] == "mine is ready. The key is in auth.json on this computer."
    assert web.asked == []
    assert _providers.key_for("mine") == KEY


def test_a_local_server_that_refuses_is_not_called_stopped(web, monkeypatch):
    def refuse(self):
        raise ProviderError("HTTP 401: a key is needed", status=401)

    monkeypatch.setattr(Adapter, "models", refuse)
    with pytest.raises(SetupError, match=r"vLLM did not list its models\.\nHTTP 401") as error:
        _setup.setup("vllm", ask=NOBODY)
    assert (error.value.__cause__, error.value.__suppress_context__) == (None, True)


@pytest.mark.skipif(os.name != "posix" or not os.getuid(), reason="needs file modes")
def test_a_key_file_that_cannot_be_used(tmp_path):
    file = tmp_path / "key.txt"
    file.write_text(KEY)
    file.chmod(0)
    with pytest.raises(ConfigError, match="Permission denied"):
        _setup.setup("openai", key=file, ack=True, ask=NOBODY)
    file.chmod(0o600)
    file.write_bytes(b"x" * 2_000_000)
    with pytest.raises(ConfigError, match="too large"):
        _setup.setup("openai", key=file, ack=True, ask=NOBODY)
    file.write_bytes(KEY.encode("utf-16"))
    with pytest.raises(ConfigError, match="not a text file"):
        _setup.setup("openai", key=file, ack=True, ask=NOBODY)
    with pytest.raises(SetupError, match="no file"):
        _setup.setup("openai", key=tmp_path, ack=True, ask=NOBODY)


def test_a_broken_store_keeps_its_bytes_and_the_key_stays_out_of_the_error(web):
    file = _config.home() / "auth.json"
    file.parent.mkdir(parents=True)
    file.write_text('{"openai": ')
    with pytest.raises(ConfigError) as error:
        _setup.setup("openai", key=KEY, ack=True, ask=NOBODY)
    assert file.read_text() == '{"openai": '
    no_secret_outside_the_store(error.value)


def test_a_key_that_cannot_be_stored_leaves_the_address_alone(web):
    _setup.setup("openai", key=OLD, ack=True, ask=NOBODY)
    with pytest.MonkeyPatch.context() as patch, pytest.raises(ConfigError):
        patch.setattr(_auth, "_file", lambda: _config.home())  # a folder cannot be read as a file
        _setup.setup("openai", key=KEY, url=web.url.replace("127.0.0.1", "localhost"), ask=NOBODY)
    assert "providers" not in settings() and _providers.key_for("openai") == OLD


def test_a_server_that_repeats_the_key_does_not_leak_it(web):
    web.status, web.says = 400, "bad request {}"
    done = _setup.setup("groq", key=KEY, ack=True, ask=NOBODY)
    assert "could not be checked: HTTP 400" in done.message
    no_secret_outside_the_store(done)


def test_parallel_setups_keep_each_other(web):
    names = ["openai", "groq", "mistral", "xai", "cerebras", "fireworks"]
    threads = [
        threading.Thread(target=_setup.setup, args=(name,), kwargs={"key": KEY, "ack": True, "ask": NOBODY})
        for name in names
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert set(saved()) == set(settings()["consent"]) == set(names)


# ---------------------------------------------------------------- projects, MCP servers and checks


def test_setup_of_a_project_keeps_a_cache_that_is_committed():
    _config.config(cache_commit=True)
    _setup.setup("project", ask=NOBODY)
    rules = _config.project_dir().joinpath(".gitignore").read_text()
    assert "!PETER.md" in rules and "!cache/s1/" in rules
    _config.config(cache_commit=False)
    assert "!cache" not in _config.project_dir(create=True).joinpath(".gitignore").read_text()


def test_setup_of_a_project(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    question = "Trust this project: use its instructions"
    done = _setup.setup("project", ask=Person((question, True)))
    folder = work / ".pyptr"
    assert done and "PETER.md" in done.message and "trusted" in done.message
    assert _config.trusted()
    assert all((folder / name).is_dir() for name in ("skills", "agents"))
    assert "!PETER.md" in (folder / ".gitignore").read_text()
    (folder / "PETER.md").write_text("mine")
    (folder / ".gitignore").write_bytes(b"# caf\xe9\n")  # not UTF-8
    _config.trust()
    assert _setup.setup("project", ask=NOBODY)  # again: nothing is asked and nothing is lost
    assert (folder / "PETER.md").read_text() == "mine" and (folder / ".gitignore").read_bytes() == b"# caf\xe9\n"


@pytest.mark.skipif(os.name != "posix" or not os.getuid(), reason="needs file modes")
def test_a_project_folder_that_cannot_be_written(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    work.chmod(0o500)
    try:
        with pytest.raises(ConfigError, match=r"^Cannot write .*\.pyptr: Permission denied\.$"):
            _setup.setup("project", ask=NOBODY)
    finally:
        work.chmod(0o700)


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="needs owners of files")
def test_a_project_folder_that_somebody_else_planted(tmp_path, monkeypatch):
    work = tmp_path / "work"
    (work / ".pyptr").mkdir(parents=True)
    work.chmod(0o777)
    monkeypatch.chdir(work)
    other = os.getuid() + 1
    monkeypatch.setattr(os, "getuid", lambda: other)
    with pytest.raises(ConfigError, match=r"work has a \.pyptr folder that another user made\."):
        _setup.setup("project", ask=NOBODY)
    assert not list((work / ".pyptr").iterdir())


def test_the_agent_may_only_ask_for_a_project(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    with _lane.agent_code():
        assert not _setup.setup("project")
    assert not (work / ".pyptr").exists()


def test_setup_of_an_mcp_server_signs_in(monkeypatch):
    seen = []
    monkeypatch.setattr(_setup, "_login_mcp", lambda *args: seen.append(args) or args[0])
    done = _setup.setup("mcp:github", scope="session", ask=Person())
    assert (done.ready, done.provider, seen[0][:3]) == (True, "mcp:github", ("mcp:github", "auto", "session"))
    with pytest.raises(NobodyToAsk):
        _setup.setup("mcp:github", ask=NOBODY)
    with pytest.raises(ConfigError, match="takes no key="):
        _setup.setup("mcp:github", key=KEY, ask=Person())


def test_providers_are_checked_on_request(web, monkeypatch):
    monkeypatch.setattr(_providers, "_listening", lambda url: False)
    monkeypatch.setattr(_setup, "_signed_in", lambda rec: (False, "Claude Code is not signed in."))
    monkeypatch.setattr(CLAUDE.__class__, "find", lambda self: ["claude"])
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    monkeypatch.setenv("GROQ_API_KEY", "revoked-0123456789")
    before = {row["name"]: row["ready"] for row in _providers.providers()}
    assert not web.asked
    rows = {row["name"]: row for row in _providers.providers(check=True)}
    assert (before["groq"], before["claude-code"]) == (True, True)
    assert (rows["openai"]["ready"], rows["openai"]["why"]) == (True, "OPENAI_API_KEY")
    assert (rows["groq"]["ready"], rows["claude-code"]["ready"]) == (False, False)
    assert "Groq refused GROQ_API_KEY" in rows["groq"]["why"]
    assert "not signed in" in rows["claude-code"]["why"]
    assert KEY not in repr(rows)
    assert "revoked-0123456789" not in repr(rows)


def test_a_key_of_this_process_reaches_a_child(web):
    assert _auth.child_keys("openai") == {}
    _setup.setup("openai", key=KEY, ack=True, scope="session", ask=NOBODY)
    assert _auth.child_keys("openai") == {"OPENAI_API_KEY": KEY}
    _setup.setup("groq", key=KEY, ack=True, ask=NOBODY)  # stored, so the child finds it itself
    assert _auth.child_keys("groq") == {}
    os.environ["OPENAI_API_KEY"] = OLD
    try:
        assert _auth.child_keys("openai") == {"OPENAI_API_KEY": OLD}
    finally:
        del os.environ["OPENAI_API_KEY"]


@pytest.mark.parametrize("path", [".env", "~nosuchuser/lab.env"])
def test_load_env_of_a_link_to_itself_or_a_home_that_is_not_there(isolated, path):
    (isolated / ".env").symlink_to(".env")
    with pytest.raises(ConfigError, match="There is no file"):
        _setup.load_env(path)
