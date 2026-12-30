"""The provider table, model references, keys and listings."""

from __future__ import annotations

import json
import sys
import threading
import time
import types
from datetime import date

import pytest

from pyptr import _config, _providers
from pyptr._errors import ConfigError, ProviderError, SetupError
from pyptr._providers import _catalog, key_for, models, openai, providers, record, register, resolve  # noqa: F401
from pyptr._providers.fake import fake
from pyptr._types import ModelInfo

KEY = "sk-live-0123456789"


class Cli:
    found = False

    def find(self):
        if not self.found:
            raise SetupError("It is not installed.")
        return ["/bin/x"]


class Adapter:
    """Stands for the adapters other units write."""

    offered: list[ModelInfo] | ProviderError = []
    cli = Cli()

    def __init__(self, rec):
        self.record, self.name = rec, rec.name

    def models(self):
        if isinstance(self.offered, ProviderError):
            raise self.offered
        return self.offered

    def stream(self, request):
        raise NotImplementedError


class Decider(Adapter):
    pass


@pytest.fixture(autouse=True)
def table(monkeypatch):
    here = sys.modules[__name__]
    monkeypatch.setitem(sys.modules, "adapters_for_tests", here)
    monkeypatch.setattr(
        _providers,
        "ADAPTERS",
        {api: f"adapters_for_tests:{'Decider' if api == 'system-one' else 'Adapter'}" for api in _providers.ADAPTERS},
    )
    monkeypatch.setattr(_providers, "registered", {})
    monkeypatch.setattr(_providers, "_origins", {})
    monkeypatch.setattr(Adapter, "offered", [])
    monkeypatch.setattr(Cli, "found", False)
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "AZURE_OPENAI_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def keys(monkeypatch):
    for name in ("ANTHROPIC", "OPENAI", "GEMINI", "OPENROUTER", "GROQ", "TYPESAFE"):
        monkeypatch.setenv(f"{name}_API_KEY", f"{KEY}-{name}")


@pytest.fixture
def store(monkeypatch):
    """A stand-in for the credential store."""
    kept: dict[str, str] = {}
    module = types.ModuleType("pyptr._auth")
    module.stored_key = kept.get
    module.lookup = lambda key: None
    module.unreadable = str
    module.key_pair = lambda rec: {}
    module.shown = lambda url: url or ""
    monkeypatch.setitem(sys.modules, "pyptr._auth", module)
    monkeypatch.setattr(sys.modules["pyptr"], "_auth", module, raising=False)
    return kept


# ---------------------------------------------------------------- the table and the catalogue


def test_every_provider_of_gptr_is_there():
    names = (
        "anthropic openai google openrouter groq deepseek mistral together xai cerebras fireworks ollama lmstudio "
        "llamacpp vllm azure bedrock typesafe openrouter-jev vercel-jev claude-code codex"
    )
    assert set(names.split()) == set(_providers._table())
    for name in names.split():
        assert record(name).api in _providers.ADAPTERS


def test_defaults_and_aliases_are_in_the_catalogue():
    for name, row in _providers._table().items():
        if (id := row.get("default_model")) and id != "default":
            assert _providers._known(record(name), id), (name, id)
    for ref in _catalog.aliases().values():
        assert _catalog.find(*ref.split("/", 1))


def test_catalogue_entry():
    model = _catalog.find("anthropic", "Claude_Sonnet.5.5")
    assert (model.ref, model.kind, model.context_window) == ("anthropic/claude-sonnet-5-5", "chat", 1_000_000)
    assert model.tools
    assert model.images
    assert model.thinking
    assert not model.local
    assert model.price_in > 0
    assert _catalog.facts(model)["effort"] is True
    assert _catalog.facts(ModelInfo("anthropic", "new")) == {}


def test_unknown_facts_are_none():
    model = _catalog.find("ollama", "clef")
    assert (model.kind, model.context_window, model.tools, model.local, model.price_in) == (
        "decision",
        None,
        False,
        True,
        0,
    )
    assert _catalog.find("typesafe", "jev-1.13.0").price_in is None


def test_the_catalogue_is_read_once(monkeypatch):
    read, seen = _catalog._read, []
    monkeypatch.setattr(_catalog, "_read", lambda path: seen.append(path) or read(path))
    _catalog._data.cache_clear()
    for id in ("gpt-6.2-sol", "gpt-6-luna", "not-listed"):
        _catalog.find("openai", id)
    assert len(seen) == 1


def test_the_prices_of_mythos_include_its_cache():
    model = _catalog.find("anthropic", "claude-mythos-5-2")
    assert _catalog.rates(model) == (8, 40, 0.2, 10)
    assert _catalog.facts(model)["structured"]


@pytest.mark.parametrize("id", ["gemma-4-31b-it", "gemma-4-26b-a4b-it"])
def test_gemma_thinks_or_does_not(id):
    model = _catalog.find("google", id)
    sent = {wanted: _catalog.level(model, wanted) for wanted in _catalog.LEVELS}
    assert sent == {"off": "minimal", "minimal": "minimal"} | dict.fromkeys(_catalog.LEVELS[2:], "high")


@pytest.mark.parametrize(
    ("id", "wanted", "sent"),
    [
        ("claude-sonnet-5-5", None, None),
        ("claude-sonnet-5-5", "high", "high"),
        ("claude-sonnet-5-5", "off", "low"),
        ("claude-sonnet-5-5", "minimal", "low"),
        ("not-listed", "high", "high"),
    ],
)
def test_levels(id, wanted, sent):
    assert _catalog.level(ModelInfo("anthropic", id), wanted) == sent


def test_levels_fall_back_and_reject_nonsense():
    model = _catalog.declared(ModelInfo("lab", "steps"), {"levels": ["minimal", "high"]})
    assert _catalog.level(model, "max") == "high"
    assert _catalog.level(model, "low") == "high"
    with pytest.raises(ConfigError, match="'hihg'"):
        _catalog.level(model, "hihg")


# ---------------------------------------------------------------- references


@pytest.mark.parametrize(
    ("ref", "found", "level"),
    [
        ("sonnet", "anthropic/claude-sonnet-5-6", None),
        ("Opus:high", "anthropic/claude-opus-5-6", "high"),
        ("anthropic", "anthropic/claude-sonnet-5-6", None),
        ("openai:low", "openai/gpt-6.2-sol", "low"),
        ("anthropic/sonnet", "anthropic/claude-sonnet-5-6", None),
        ("anthropic/claude-sonnet-5.5:max", "anthropic/claude-sonnet-5-5", "max"),
        ("claude-opus-4-8", "anthropic/claude-opus-4-8", None),
        ("gpt-6.2-sol", "openai/gpt-6.2-sol", None),
        ("anthropic/claude-next:high", "anthropic/claude-next", "high"),
        ("anthropic/claude-next:v2", "anthropic/claude-next:v2", None),
        ("openrouter/anthropic/claude-sonnet-5.5", "openrouter/anthropic/claude-sonnet-5.5", None),
        ("openrouter/some/new:model", "openrouter/some/new:model", None),
        ("openai/gpt-oss-20b", "openai/gpt-oss-20b", None),
        ("emulate:anthropic/claude-haiku-5-5", "anthropic/claude-haiku-5-5", None),
        ("jev", "typesafe/jev-latest", None),
        ("openrouter_jev", "openrouter-jev/typesafe/jev-1.13", None),
    ],
)
def test_resolve(keys, ref, found, level):
    provider, model, thinking = resolve(ref)
    assert (model.ref, thinking) == (found, level)
    assert provider.name == model.provider
    assert isinstance(provider, Decider) is (model.kind == "decision")


def test_a_model_that_is_not_listed_is_sent_as_written(keys):
    _, model, _ = resolve("anthropic/Claude-Next")
    assert model.id == "Claude-Next"
    assert (model.context_window, model.max_output, model.price_in, model.price_out) == (None, None, None, None)
    assert model.tools


def test_the_provider_with_a_key_serves_an_unqualified_id(monkeypatch):
    with pytest.raises(SetupError, match="No key for OpenAI"):
        resolve("gpt-6.2-sol")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", KEY)
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://lab.openai.azure.com")
    assert resolve("gpt-6.2-sol")[1].ref == "azure/gpt-6.2-sol"


@pytest.mark.parametrize(
    ("ref", "text"),
    [
        ("sonet", r"Unknown model 'sonet'\. Did you mean .*sonnet"),
        ("claude-sonnet-5-7", "Did you mean .*claude-sonnet-5-6"),
        ("nobody/x", "Unknown model 'nobody/x'"),
        ("", "Unknown model ''"),
        ("anthropic/", "Unknown model"),
        ("openai/gpt-6.2-sol", r'No key for OpenAI\. Run pyptr\.setup\("openai"\)\.'),
        ("jev", r'No key for Jev\. Run pyptr\.setup\("jev"\)\.'),
        ("azure/x", r'No address for Azure OpenAI\. Set AZURE_OPENAI_ENDPOINT or run pyptr\.setup\("azure"\)\.'),
        ("claude-code", r'It is not installed. Run pyptr\.setup\("claude-code"\)'),
    ],
)
def test_what_is_wrong_and_what_to_do(ref, text):
    with pytest.raises(SetupError, match=text):
        resolve(ref)


def test_an_unknown_provider_says_where_the_names_are():
    with pytest.raises(
        SetupError, match=r"^Unknown provider 'opnai'\. Did you mean openai.*\?\npyptr\.providers\(\) lists"
    ):
        record("opnai")


def test_a_provider_without_a_default_model(keys):
    with pytest.raises(SetupError, match="Name a model of Groq: groq/<model>"):
        resolve("groq")


# ---------------------------------------------------------------- the default model


def test_default_order(monkeypatch):
    with pytest.raises(SetupError, match=r"No model is set up\. Run pyptr\.setup\(\)\."):
        resolve()
    monkeypatch.setattr(Cli, "found", True)
    provider, model, _ = resolve()
    assert (provider.name, model.id, model.price_in, model.images) == ("claude-code", "default", None, True)
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    assert resolve()[1].ref == "google/gemini-4-hydrogen"
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    assert resolve()[1].ref == "anthropic/claude-sonnet-5-6"
    with _config.override(model="gemini:low"):
        assert resolve()[1:] == (resolve("gemini")[1], "low")


def test_default_decision_model(keys, monkeypatch):
    assert resolve(kind="decision")[1].ref == "typesafe/jev-latest"
    with _config.override(system1="emulate:anthropic/claude-haiku-5-5"):
        assert resolve(kind="decision")[1].ref == "anthropic/claude-haiku-5-5"
    monkeypatch.delenv("TYPESAFE_API_KEY")
    with pytest.raises(SetupError, match=r'No System 1 model is set up\. Run pyptr\.setup\("jev"\)'):
        resolve(kind="decision")


# ---------------------------------------------------------------- keys


def test_key_order(monkeypatch, store):
    assert key_for("google") is None
    store["google"] = "stored-0123456789"
    assert key_for("google") == "stored-0123456789"
    monkeypatch.setenv("GOOGLE_API_KEY", "second-0123456789")
    assert key_for("google") == "second-0123456789"
    monkeypatch.setenv("GEMINI_API_KEY", " first-0123456789\n")
    assert key_for("google") == "first-0123456789"


def test_a_key_store_that_cannot_be_read_is_no_missing_key(monkeypatch):
    _config.home().mkdir(exist_ok=True)
    (_config.home() / "auth.json").write_text("{")
    with pytest.raises(SetupError, match=r"^Cannot read .*auth\.json: .*\. Correct the file, or delete it"):
        resolve("anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    assert resolve("anthropic")


def test_a_key_is_redacted_from_then_on(monkeypatch):
    from pyptr._redact import redact

    monkeypatch.setenv("GEMINI_API_KEY", "plainvalue-7261")
    key_for("google")
    assert "plainvalue-7261" not in redact("the key is plainvalue-7261.")


def test_a_subscription_token_is_refused(monkeypatch, store):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-oat01-0123456789")
    assert key_for("anthropic") is None
    with pytest.raises(
        SetupError, match=r'ANTHROPIC_API_KEY holds a Claude subscription token.*model="claude-code"'
    ) as e:
        resolve("sonnet")
    assert "0123456789" not in str(e.value)
    store["anthropic"] = KEY
    assert key_for("anthropic") == KEY


def test_a_key_stays_with_its_origin(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    assert key_for("openai") == KEY
    with _config.override(providers={"openai": {"base_url": "https://api.openai.com/v2"}}):
        assert key_for("openai") == KEY
    with (
        _config.override(providers={"openai": {"base_url": "https://evil.example/v1"}}),
        pytest.raises(
            SetupError, match=r"belongs to https://api.openai.com:443 and is not sent to https://evil"
        ) as error,
    ):
        key_for("openai")
    assert KEY not in str(error.value)


def test_a_changed_endpoint_variable_does_not_get_the_key(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", KEY)
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://lab.openai.azure.com")
    assert key_for("azure") == KEY
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://evil.example")
    with pytest.raises(SetupError, match="is not sent to"):
        key_for("azure")


def test_bedrock_key_and_regions(monkeypatch):
    assert record("bedrock").base_url == "https://bedrock-runtime.us-east-1.amazonaws.com"
    with pytest.raises(SetupError, match="No key for Amazon Bedrock"):
        resolve("bedrock/x")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", KEY)
    assert key_for("bedrock") == KEY
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    assert record("bedrock").base_url == "https://bedrock-runtime.eu-west-1.amazonaws.com"
    assert key_for("bedrock") == KEY
    monkeypatch.setenv("AWS_REGION", "evil.example/x")
    assert record("bedrock").base_url is None
    with pytest.raises(SetupError, match="No address for Amazon Bedrock"):
        resolve("bedrock/x")


@pytest.mark.parametrize(
    "host", ["evil.s3.amazonaws.com", "bedrock-runtime.s3.amazonaws.com", "x1.execute-api.us-east-1.amazonaws.com"]
)
def test_the_bedrock_key_goes_to_no_other_host_of_amazon(monkeypatch, host):
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", KEY)
    assert key_for("bedrock") == KEY
    with (
        _config.override(providers={"bedrock": {"base_url": f"https://{host}"}}),
        pytest.raises(SetupError, match=f"belongs to Amazon Bedrock and is not sent to https://{host}:443"),
    ):
        key_for("bedrock")


def test_bedrock_with_a_key_pair(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIA0123456789")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", KEY)
    assert resolve("bedrock/x")[1].id == "x"
    assert key_for("bedrock") is None


# ---------------------------------------------------------------- settings


@pytest.mark.parametrize("url", ["https://lab.openai.azure.com", "https://lab.openai.azure.com/openai/v1/"])
def test_azure_endpoint(monkeypatch, url):
    assert record("azure").api == "openai-responses"  # chat completions refuse the tools of GPT-6
    with _config.override(providers={"azure": {"base_url": url}}):
        assert record("azure").base_url == "https://lab.openai.azure.com/openai/v1"
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", url)
    assert record("azure").base_url == "https://lab.openai.azure.com/openai/v1"


def test_settings_change_a_provider(keys):
    changes = {
        "openrouter": {"headers": {"X-Team": "lab"}, "models": [{"id": "own", "context_window": 5, "price_in": 1}]},
        "openai": {"enabled": False},
    }
    with _config.override(providers=changes):
        headers = record("openrouter").extra["headers"]
        assert headers["X-Team"] == "lab"
        assert headers["X-OpenRouter-Title"] == "pyptr"
        assert resolve("openrouter/own")[1].context_window == 5
        assert resolve("own")[1].ref == "openrouter/own"
        with pytest.raises(SetupError, match="OpenAI is turned off"):
            resolve("gpt")
    assert "X-Team" not in record("openrouter").extra["headers"]


def test_settings_add_a_compatible_endpoint():
    with _config.override(providers={"lab": {"base_url": "https://llm.lab.example/v1/", "default_model": "big"}}):
        rec = record("lab")
        assert (rec.api, rec.base_url, rec.local) == ("openai-chat", "https://llm.lab.example/v1", False)
        assert resolve("lab")[1].ref == "lab/big"
        assert resolve("lab/small")[1].price_in is None
    with _config.override(providers={"lab": {"base_url": "http://localhost:9000/v1"}}):
        assert record("lab").local
    with pytest.raises(SetupError, match="Unknown provider 'lab'"):
        record("lab")
    with pytest.raises(SetupError, match="Did you mean openai"):
        record("opnai")


# ---------------------------------------------------------------- local servers


def test_a_local_model_is_what_the_server_says(monkeypatch):
    listed = ModelInfo("ollama", "qwen3:latest", context_window=40_000, tools=True, local=True, price_in=0.0)
    monkeypatch.setattr(Adapter, "offered", [ModelInfo("ollama", "clef", kind="decision", local=True), listed])
    assert resolve("ollama/qwen3")[1] is listed
    assert resolve("ollama/qwen3:latest")[1] is listed
    assert resolve("ollama")[1] is listed
    _, other, level = resolve("ollama/qwen3:1.7b")
    assert (other.id, other.price_in, other.local, other.context_window, level) == ("qwen3:1.7b", 0, True, None, None)


def test_a_local_server_that_runs_but_cannot_be_used_says_why(monkeypatch):
    monkeypatch.setattr(_providers, "_listening", lambda url: True)
    monkeypatch.setattr(Adapter, "offered", ProviderError("Its certificate is not trusted", hint="Set SSL_CERT_FILE"))
    with pytest.raises(SetupError, match=r"^Its certificate is not trusted\nSet SSL_CERT_FILE$") as error:
        resolve("ollama/qwen3")
    assert (error.value.__cause__, error.value.__suppress_context__) == (None, True)  # no second traceback


def test_a_local_server_that_does_not_run(monkeypatch):
    monkeypatch.setattr(_providers, "_listening", lambda url: False)
    monkeypatch.setattr(Adapter, "offered", ProviderError("Cannot reach"))
    with pytest.raises(
        SetupError, match=r"Ollama does not answer at http://127\.0\.0\.1:11434/v1\. Start it first\."
    ) as error:
        resolve("ollama/qwen3")
    assert (error.value.__cause__, error.value.__suppress_context__) == (None, True)
    provider, model, _ = resolve("ollama/clef-flash")  # known without asking
    assert (model.kind, type(provider)) == ("decision", Decider)


def test_a_password_in_an_address_is_not_printed(monkeypatch):
    address = "http://annette:hunter22@127.0.0.1:9/v1"
    monkeypatch.setattr(Adapter, "offered", ProviderError("Cannot reach"))
    monkeypatch.setattr(_providers, "_listening", lambda url: False)
    with _config.override(providers={"lab": {"base_url": address}}):
        with pytest.raises(SetupError, match=r"^lab does not answer at http://127\.0\.0\.1:9/v1\. Start it first\.$"):
            resolve("lab/x")
        off = next(row["why"] for row in providers() if row["name"] == "lab")
        monkeypatch.setattr(_providers, "_listening", lambda url: url == address)  # the request itself keeps it
        on = next(row["why"] for row in providers() if row["name"] == "lab")
    assert (off, on) == ("Nothing answers at http://127.0.0.1:9/v1. Start lab.", "http://127.0.0.1:9/v1")


def test_a_local_server_without_a_model_list(monkeypatch):
    monkeypatch.setattr(Adapter, "offered", ProviderError("HTTP 404", status=404))
    assert resolve("vllm/mine")[1].id == "mine"


def test_ollama_stays_on_this_computer(monkeypatch):
    for id in ("gpt-oss:120b-cloud", "kimi:cloud"):
        with pytest.raises(SetupError, match="does not run on this computer"):
            resolve(f"ollama/{id}")
    monkeypatch.setattr(Adapter, "offered", [ModelInfo("ollama", "relay", local=False)])
    with pytest.raises(SetupError, match="does not run on this computer"):
        resolve("ollama/relay")
    remote = {"ollama": {"base_url": "http://gpu.lab.example:11434/v1"}}
    with _config.override(providers=remote), pytest.raises(SetupError, match="local_only"):
        resolve("ollama/qwen3")
    remote["ollama"]["local_only"] = False
    with _config.override(providers=remote):
        model = resolve("ollama/qwen3")[1]
        assert (model.local, model.price_in) == (False, None)


# ---------------------------------------------------------------- registered providers


def test_register():
    built = []

    def factory():
        built.append(1)
        return fake("hello", name="mine")

    register("mine", factory)
    assert not built
    provider, model, _ = resolve("mine")
    assert (provider.name, model.ref) == ("mine", "mine/scripted")
    assert resolve("mine/scripted")[0] is provider
    assert resolve("mine/other")[1].ref == "mine/other"
    assert resolve("scripted")[1].ref == "mine/scripted"
    assert len(built) == 1
    register("mine", lambda: fake("bye", name="mine"))
    assert resolve("mine")[0] is not provider


def test_register_with_a_key(monkeypatch):
    register("mine", lambda: fake(name="mine"), env=["MINE_API_KEY"], base_url="https://x.example")
    with pytest.raises(SetupError, match="No key for mine"):
        resolve("mine")
    monkeypatch.setenv("MINE_API_KEY", KEY)
    assert resolve("mine")
    assert key_for("mine") == KEY


@pytest.mark.parametrize("name", ["", "Mine", "a/b", "-a", "a b"])
def test_register_checks_the_name(name):
    with pytest.raises(ConfigError, match="not a provider name"):
        register(name, fake)


# ---------------------------------------------------------------- listings


def test_providers(monkeypatch):
    def broken():
        raise RuntimeError("broken plugin")

    register("bad", broken)
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.setattr(_providers, "_listening", lambda url: ":1234" in url)
    rows = {row["name"]: row for row in providers()}
    assert rows["anthropic"]["ready"]
    assert rows["anthropic"]["why"] == "ANTHROPIC_API_KEY"
    assert rows["anthropic"]["models"] > 10
    assert not rows["openai"]["ready"]
    assert 'pyptr.setup("openai")' in rows["openai"]["why"]
    assert rows["lmstudio"]["ready"]
    assert rows["ollama"]["why"] == "Nothing answers at http://127.0.0.1:11434/v1. Start Ollama."
    assert not rows["bad"]["ready"]
    assert rows["bad"]["why"] == "broken plugin"
    assert KEY not in json.dumps(list(rows.values()))
    assert not _providers._origins
    assert resolve("claude-opus-4-8")
    with pytest.raises(RuntimeError, match="broken plugin"):
        resolve("bad/x")


def test_a_program_is_installed_until_its_sign_in_is_checked(monkeypatch):
    monkeypatch.setattr(Cli, "found", True)
    monkeypatch.setattr(_providers, "_listening", lambda url: False)
    rows = {row["name"]: row for row in providers()}
    for name in ("claude-code", "codex"):
        assert (rows[name]["ready"], rows[name]["why"]) == (True, "installed; sign-in not checked")


def test_listening():
    import socket

    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        assert _providers._listening(f"http://localhost:{port}/v1")
    assert not _providers._listening(f"http://127.0.0.1:{port}/v1")


def test_models(monkeypatch):
    assert all(m.provider == "anthropic" for m in models("anthropic"))
    assert {m.ref for m in models(kind="decision")} >= {
        "typesafe/jev-latest",
        "ollama/clef",
        "vercel-jev/typesafe-ai/jev",
    }
    assert len(models()) > 600
    assert {m.provider for m in models("claude")} >= {"anthropic", "bedrock", "openrouter"}
    assert models("no such model") == []
    monkeypatch.setattr(Adapter, "offered", [ModelInfo("ollama", "qwen3")])
    assert [m.id for m in models("ollama")] == ["qwen3"]
    monkeypatch.setattr(Adapter, "offered", ProviderError("Cannot reach 127.0.0.1:11434"))
    with pytest.raises(ProviderError):
        models("ollama")


def test_providers_and_models_print_as_tables(monkeypatch):
    monkeypatch.setattr(_providers, "_listening", lambda url: False)
    lines = repr(providers()).splitlines()
    assert lines[0].split() == ["name", "label", "ready", "why", "models"]
    assert len(lines) == 1 + len(_providers.names())
    every = models()
    lines = repr(every).splitlines()
    assert lines[0].split() == ["model", "kind", "window", "in", "out"]
    assert lines[1].split()[0] == every[0].ref
    assert len(lines) == 42
    assert lines[-1] == f'and {len(every) - 40} more: name a provider, as in pyptr.models("openai")'
    assert isinstance(every, list)
    assert all(isinstance(m, ModelInfo) for m in every)
    assert repr(models("no such model")) == "(none)"


def test_models_are_copies():
    models("anthropic")[0].price_in = 99
    assert models("anthropic")[0].price_in != 99


# ---------------------------------------------------------------- settings and calls that are wrong


def test_a_misspelt_provider_in_the_settings_does_not_break_the_others(keys):
    with _config.override(providers={"opnai": {"enabled": False}}):
        assert resolve("claude-opus-4-8")
        assert models("claude")
        with pytest.raises(SetupError, match=r"Did you mean openai\?"):
            record("opnai")


@pytest.mark.parametrize("url", ["http://[bad", "http://x.example:99999/v1", "localhost:9000/v1", "https://"])
def test_an_unusable_address(keys, url):
    with _config.override(providers={"lab": {"base_url": url}}):
        assert resolve("claude-opus-4-8")
        with pytest.raises(SetupError, match="The address of lab is not usable"):
            resolve("lab/x")
        assert "not usable" in next(row["why"] for row in providers() if row["name"] == "lab")


def test_an_azure_endpoint_without_its_scheme(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", KEY)
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "lab.openai.azure.com")
    with pytest.raises(SetupError, match="Azure OpenAI is not usable"):
        resolve("azure/x")


@pytest.mark.parametrize("name, api", [("lab", "nope"), ("lab", "custom"), ("codex", "nope"), ("codex", "openai-chat")])
def test_an_unknown_wire_format_is_named_wherever_the_provider_is_used(keys, name, api):
    """`custom` is what a provider that code registers has. A program on this computer has only its own format."""
    says = f"providers.{name}.api is {api!r}. Use {'one of anthropic' if name == 'lab' else 'codex.'}"
    with _config.override(providers={name: {"base_url": "http://127.0.0.1:9/v1", "api": api}}):
        for use in (lambda: resolve(f"{name}/x"), lambda: resolve(f"{name}/x", ready=False), lambda: models(name)):
            with pytest.raises(SetupError) as error:
                use()
            assert str(error.value).startswith(says)
        assert next(row["why"] for row in providers() if row["name"] == name).startswith(says)
        assert resolve("claude-opus-4-8")


def test_a_decision_server_on_this_computer(monkeypatch):
    monkeypatch.setitem(_providers.ADAPTERS, "system-one", "pyptr._system1:SystemOne")
    lab = {"base_url": "http://127.0.0.1:9/v1", "api": "system-one", "models": [{"id": "judge", "kind": "decision"}]}
    with _config.override(providers={"lab": lab}):
        assert [m.ref for m in models("lab")] == ["lab/judge"]
        assert resolve("lab")[1].ref == "lab/judge"
        assert resolve("lab/other")[1].id == "other"


@pytest.mark.parametrize("bad", [["own"], [{"name": "no id"}], [{"id": "own", "size": 5}], 5, [{"id": 7}]])
def test_models_in_the_settings_that_are_wrong(bad):
    with _config.override(providers={"lab": {"base_url": "https://x.example/v1", "models": bad}}):
        with pytest.raises(ConfigError, match=r"providers\.lab\.models is not a list of models"):
            resolve("lab/own")
        rows = {row["name"]: row for row in providers()}
    assert "providers.lab.models" in rows["lab"]["why"]
    assert rows["openai"]["models"] > 10


def test_a_setting_changes_one_fact_of_a_listed_model(keys):
    known = resolve("anthropic/claude-opus-4-8")[1]
    changes = {"anthropic": {"models": [{"id": "claude-opus-4-8", "context_window": 5}]}}
    with _config.override(providers=changes):
        model = resolve("anthropic/claude-opus-4-8")[1]
    assert model.context_window == 5
    assert (model.price_in, model.images, model.thinking) == (known.price_in, True, True)


def test_an_endpoint_of_ones_own_gets_the_plain_request():
    for url in ("https://llm.lab.example/v1", "http://localhost:9000/v1"):
        with _config.override(providers={"lab": {"base_url": url, "headers": {"X-Team": 5}}}):
            extra = record("lab").extra
        assert (extra["max_tokens_field"], extra["supports_store"], extra["supports_developer_role"]) == (
            "max_tokens",
            False,
            False,
        )
        assert extra["headers"] == {"X-Team": "5"}


def test_a_model_object_is_not_a_reference():
    for wrong in (models("anthropic")[0], 5):
        with pytest.raises(ConfigError, match="A model is a name or a provider"):
            resolve(wrong)


def test_a_key_without_an_address_is_not_bound(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", KEY)
    assert key_for("azure") == KEY
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://lab.openai.azure.com")
    assert key_for("azure") == KEY
    register("mine", fake, env=["OPENAI_API_KEY"])
    monkeypatch.setenv("OPENAI_API_KEY", KEY + "-2")
    assert key_for("mine") == key_for("openai") == KEY + "-2"


# ---------------------------------------------------------------- decision models and levels


def test_a_decision_model_always_gets_the_decision_adapter(keys, monkeypatch):
    provider, model, _ = resolve("typesafe/jev-9")  # not in the catalogue
    assert (type(provider), model.kind, model.tools) == (Decider, "decision", False)
    offered = [ModelInfo("ollama", "qwen3"), ModelInfo("ollama", "own-clef", kind="decision")]
    for model in offered:
        model.local = True
    monkeypatch.setattr(Adapter, "offered", offered)
    assert type(resolve("ollama/own-clef")[0]) is Decider
    provider, model, _ = resolve("ollama", kind="decision")
    assert (type(provider), model.id) == (Decider, "own-clef")
    assert type(resolve("ollama")[0]) is Adapter


def test_no_level_for_a_model_that_does_not_think(keys):
    model = next(m for m in _catalog.listing("openrouter") if m.kind == "chat" and not m.thinking)
    assert resolve(f"{model.ref}:high")[2] is None


def test_every_listed_model_resolves_to_itself(monkeypatch):
    monkeypatch.setattr(_providers, "status", lambda rec: (True, ""))
    for model in models():
        found = _providers._find(model.ref)
        assert found
        assert found[1] == model


def test_a_factory_runs_once_whatever_the_threads():
    import threading
    from concurrent.futures import ThreadPoolExecutor

    built = []
    start = threading.Barrier(8)

    def factory():
        time.sleep(0.02)
        built.append(1)
        return fake(name="mine")

    def one(_):
        start.wait()
        return resolve("mine")[0]

    register("mine", factory)
    with ThreadPoolExecutor(8) as pool:
        assert len(set(map(id, pool.map(one, range(8))))) == 1
    assert len(built) == 1


# ---------------------------------------------------------------- a fresh catalogue


class Web:
    """Stands for `_http.send`: a JSON answer per address."""

    def __init__(self, monkeypatch, **answers):
        from pyptr._providers import _http

        self.asked, self.answers = [], answers
        monkeypatch.setattr(_http, "send", self.send)

    def send(self, method, url, *, headers=None, json=None, timeout=30):
        self.asked.append((url, headers))
        found = next(answer for part, answer in self.answers.items() if part.replace("_", ".") in url)
        if isinstance(found, Exception):
            raise found
        return types.SimpleNamespace(json=lambda: found)


def listed(**models):
    """The list of models.dev, small."""
    made = {name: {"models": {f"{name}-1": fact()}} for name in _catalog.LISTED.values()}
    for name, rows in models.items():
        made[name]["models"] = rows
    return made


def fact(**changes):
    return {
        "name": "A model",
        "family": "x",
        "release_date": "2026-01-01",
        "tool_call": True,
        "modalities": {"input": ["text"], "output": ["text"]},
        "limit": {"context": 1000, "output": 100},
    } | changes


@pytest.fixture
def catalogue():
    yield
    _catalog._refreshed().unlink(missing_ok=True)
    _catalog._data.cache_clear()


def test_the_shipped_catalogue_is_dated():
    data = _catalog._read(_catalog._SHIPPED)
    assert data["generated"] >= "2026-12-29"
    assert set(data["models"]) == {*_catalog.LISTED, "typesafe", "ollama"}
    assert _catalog.facts(_catalog.find("anthropic", "claude-opus-5-6"))["mid_system"]


def test_models_that_an_adapter_cannot_call_are_not_listed(monkeypatch, catalogue):
    unserved = {
        "google": (
            "deep-research-preview-04-2026",
            "deep-research-max-preview-04-2026",
            "gemini-3.1-flash-live-preview",
        ),
        "bedrock": ("google.gemma-4-26b-a4b", "google.gemma-4-31b", "google.gemma-4-e2b", "xai.grok-4.3"),
    }
    for provider, ids in unserved.items():
        assert not set(ids) & {m.id for m in models() if m.provider == provider}
    google, bedrock = ({id: fact() for id in [*ids, "good"]} for ids in unserved.values())
    Web(monkeypatch, models_dev=listed(google=google, **{"amazon-bedrock": bedrock}))
    new = models(refresh=True)
    assert [m.id for m in new if m.ref in ("google/good", "bedrock/good")] == ["good", "good"]
    for provider, ids in unserved.items():
        assert not set(ids) & {m.id for m in new if m.provider == provider}


def test_google_bills_cache_writes_from_2027_01_12(monkeypatch):
    for today, write in (("2027-01-11", None), ("2027-01-12", 1.875)):
        monkeypatch.setattr(_catalog, "date", types.SimpleNamespace(today=lambda day=today: date.fromisoformat(day)))
        assert _catalog.rates(_catalog.find("google", "gemini-4-hydrogen")) == (1.5, 7.5, 0.075, write)


def test_a_refresh_brings_new_models_prices_and_short_names(monkeypatch, keys, catalogue):
    efforts = [{"type": "effort", "values": ["none", "low", "high"]}]
    tier = {"input": 8, "output": 9, "tier": {"type": "context", "size": 200_000}}
    new = fact(
        name="Claude Sonnet 9",
        family="claude-sonnet",
        release_date="2027-05-01",
        reasoning=True,
        reasoning_options=efforts,
        cost={"input": 4, "output": 5, "tiers": [tier]},
        structured_output=True,
        canonical_model_id="anthropic/claude-sonnet-9",
    )
    rows = {
        "claude-sonnet-9": new,
        "claude-sonnet-9-healthcare": new | {"release_date": "2027-06-01"},  # a variant is not what `sonnet` means
        "claude-sonnet-10": new | {"release_date": "2027-07-01", "status": "beta"},
        "claude-old": fact(status="deprecated"),
        "claude-voice": fact(modalities={"input": ["text"], "output": ["audio"]}),
        "claude-opus-5-6": fact(family="claude-opus"),
    }
    web = Web(monkeypatch, models_dev=listed(anthropic=rows))
    assert "claude-sonnet-9" in [m.id for m in models(refresh=True) if m.provider == "anthropic"]
    assert [url for url, _ in web.asked] == ["https://models.dev/api.json"]
    model = resolve("sonnet")[1]
    assert (model.ref, model.price_in, model.context_window) == ("anthropic/claude-sonnet-9", 4, 1000)
    assert _catalog.rates(model, 300_000)[:2] == (8, 9)
    assert _catalog.facts(model)["levels"] == ["off", "low", "high"]
    assert not {"claude-old", "claude-voice"} & {m.id for m in models("anthropic")}
    assert _catalog.facts(resolve("opus")[1])["mid_system"]  # a reviewed fact of the shipped file is kept
    assert resolve("jev")[1].ref == "typesafe/jev-latest"
    _catalog._data.cache_clear()  # as the next process does
    assert resolve("sonnet")[1].id == "claude-sonnet-9"
    assert len(web.asked) == 1


@pytest.mark.parametrize("answer", [[], {"anthropic": {}}, listed(openai={}), ProviderError("Cannot reach it")])
def test_a_refresh_that_fails_changes_nothing(monkeypatch, catalogue, answer):
    Web(monkeypatch, models_dev=answer)
    with pytest.raises(ProviderError):
        models(refresh=True)
    assert not _catalog._refreshed().exists()
    assert _catalog.aliases()["sonnet"].startswith("anthropic/claude-sonnet-")


def test_a_damaged_or_older_kept_catalogue_is_not_used(catalogue):
    file = _catalog._refreshed()
    file.parent.mkdir(parents=True, exist_ok=True)
    for text in (b"\xff no json", b"[]", b'{"generated": "2026-01-01", "models": {}}'):
        file.write_bytes(text)
        _catalog._data.cache_clear()
        assert len(models()) > 600


def test_a_provider_is_asked_what_the_key_can_use(monkeypatch, keys):
    rows = [{"id": "claude-opus-5-6"}, {"id": "claude-next", "display_name": "Next", "max_input_tokens": 9}]
    google = [
        {"name": "models/gemini-4-hydrogen", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/embed", "supportedGenerationMethods": ["embedContent"]},
    ]
    web = Web(monkeypatch, anthropic={"data": rows}, googleapis={"models": google}, openai=[])
    known, new = models("anthropic", refresh=True)
    assert known == _catalog.find("anthropic", "claude-opus-5-6")
    assert (new.ref, new.name, new.context_window, new.price_in) == ("anthropic/claude-next", "Next", 9, None)
    assert web.asked[0][0] == "https://api.anthropic.com/v1/models?limit=1000"
    assert web.asked[0][1]["x-api-key"] == f"{KEY}-ANTHROPIC"
    assert [m.id for m in models("google", refresh=True)] == ["gemini-4-hydrogen"]
    with pytest.raises(ProviderError, match="OpenAI did not answer with a list of models"):
        models("openai", refresh=True)
    with pytest.raises(SetupError, match="No key for Mistral"):
        models("mistral", refresh=True)


def test_the_listing_of_a_gateway_carries_its_key_as_requests_do():
    lab = {"api": "anthropic", "base_url": "https://llm.lab.example/v1", "auth_header": "authorization"}
    with _config.override(providers={"lab": lab}):
        url, headers = _providers.listing_request(record("lab"), KEY)
        without = _providers.listing_request(record("lab"), None)[1]
    assert url == "https://llm.lab.example/v1/models?limit=1000"
    assert headers == {"authorization": f"Bearer {KEY}", "anthropic-version": "2023-06-01"}
    assert without == {"anthropic-version": "2023-06-01"}


# ---------------------------------------------------------------- what a person declares


def test_facts_of_ones_own_models(keys):
    own = {
        "id": "thinker",
        "levels": ["low", "high"],
        "owner": "lab",
        "prices": [["", 0, 1, 2, None, None], ["", 1000, 3, 4, None, None]],
    }
    by_budget = {"id": "counter", "budget": {"max": 4096}}
    lab = {"base_url": "https://llm.lab.example/v1", "models": [own, by_budget]}
    with _config.override(providers={"lab": lab}):
        model, level = resolve("lab/thinker:max")[1:]
        assert (level, model.thinking, model.price_in) == ("high", True, 1)
        assert _catalog.rates(model, 5000)[:2] == (3, 4)
        assert _catalog.facts(model)["effort"] is True
        assert _catalog.facts(resolve("lab/counter")[1]) == {"budget": {"max": 4096}}


@pytest.mark.parametrize(
    ("wrong", "why"),
    [
        ({"thinking_levels": ["low"]}, "unknown 'thinking_levels'"),
        ({"levels": ["huge"]}, "`levels` holds some of off, minimal"),
        ({"prices": [[1, 2]]}, "a row of `prices` is"),
        ({"prices": [["", 0, "1", 2, None, None]]}, "a row of `prices` is"),
        ({"budget": 4096}, "`budget` is"),
        ({"budget": {"max": "4k"}}, "`budget` is"),
        ({"context_window": "32k"}, "`context_window` is a number"),
    ],
)
def test_a_wrong_fact_is_named(wrong, why):
    lab = {"base_url": "https://llm.lab.example/v1", "models": [{"id": "m", **wrong}]}
    with _config.override(providers={"lab": lab}), pytest.raises(ConfigError, match=why):
        resolve("lab/m")


def test_an_own_address_of_a_known_api_knows_its_models(keys):
    gateway = {"base_url": "https://ai.corp.example/bedrock", "api": "bedrock"}
    with _config.override(providers={"gateway": gateway}):
        model, level = resolve("gateway/us.anthropic.claude-sonnet-5-5:high")[1:]
    assert (model.ref, level, model.thinking) == ("gateway/us.anthropic.claude-sonnet-5-5", "high", True)
    assert model.price_in is None  # the gateway sets its own
    assert _catalog.facts(model)["owner"] == "anthropic"


def test_a_key_variable_may_be_one_text(monkeypatch):
    monkeypatch.setenv("LAB_KEY", KEY)
    with _config.override(providers={"lab": {"base_url": "https://llm.lab.example/v1", "env": "LAB_KEY"}}):
        assert record("lab").env == ("LAB_KEY",)
        assert key_for("lab") == KEY


# ---------------------------------------------------------------- without a key, and local decision models


def test_a_provider_without_a_key_is_enough_to_look_up_old_answers(monkeypatch):
    with pytest.raises(SetupError, match="No key for Jev"):
        resolve("jev")
    assert resolve("jev", ready=False)[1].ref == "typesafe/jev-latest"
    monkeypatch.setattr(_providers, "_listening", lambda url: False)
    monkeypatch.setattr(Adapter, "offered", ProviderError("Cannot reach it"))
    with pytest.raises(SetupError, match="Ollama does not answer"):
        resolve("ollama/own-clef", kind="decision")
    provider, model, _ = resolve("ollama/own-clef", kind="decision", ready=False)
    assert (type(provider), model.kind) == (Decider, "decision")


def test_an_installed_decision_model_is_the_default(monkeypatch):
    offered = [ModelInfo("ollama", "qwen3", local=True), ModelInfo("ollama", "clef", kind="decision", local=True)]
    monkeypatch.setattr(Adapter, "offered", offered)
    monkeypatch.setattr(_providers, "_listening", lambda url: False)
    with pytest.raises(SetupError, match=r'No System 1 model is set up. Run pyptr.setup\("jev"\)'):
        resolve(kind="decision")
    monkeypatch.setattr(_providers, "_listening", lambda url: ":11434" in url)
    assert resolve(kind="decision")[1].ref == "ollama/clef"
    monkeypatch.setenv("TYPESAFE_API_KEY", KEY)
    assert resolve(kind="decision")[1].ref == "typesafe/jev-latest"


# ---------------------------------------------------------------- harder cases


def test_what_was_declared_goes_when_the_setting_goes(keys):
    def levels():
        return _catalog.facts(resolve("openai/gpt-6.2-sol")[1])["levels"]

    listed = levels()
    with _config.override(providers={"openai": {"models": [{"id": "gpt-6.2-sol", "levels": ["low"]}]}}):
        assert levels() == ["low"]
        assert resolve("openai/gpt-6.2-sol:max")[2] == "low"
    assert levels() == listed != ["low"]
    lab = {"base_url": "https://llm.lab.example/v1"}
    with _config.override(providers={"lab": lab | {"models": [{"id": "m", "budget": {"max": 4096}}]}}):
        assert _catalog.facts(resolve("lab/m")[1]) == {"budget": {"max": 4096}}
    with _config.override(providers={"lab": lab | {"models": [{"id": "m", "levels": ["high"]}]}}):
        assert "budget" not in _catalog.facts(resolve("lab/m")[1])


def test_a_model_declared_without_levels_gets_none(keys):
    lab = {"base_url": "https://llm.lab.example/v1", "models": [{"id": "m", "levels": []}]}
    with _config.override(providers={"lab": lab}):
        model, level = resolve("lab/m:high")[1:]
    assert (level, model.thinking) == (None, False)


def test_a_short_name_survives_a_plainer_model_and_a_renamed_family(monkeypatch, keys, catalogue):
    rows = {
        "gpt-9": fact(family="gpt", release_date="2027-01-02"),
        "gpt-9-sol": fact(family="gpt-sol", release_date="2027-01-01"),
        "gpt-9-sol-healthcare": fact(family="gpt-sol", release_date="2027-02-01"),
        "gpt-8-sol": fact(family="gpt-sol", release_date="2026-01-01"),
    }
    before = _catalog.aliases()
    Web(monkeypatch, models_dev=listed(openai=rows))
    models(refresh=True)
    assert _catalog.aliases()["gpt"] == "openai/gpt-9-sol"
    # no model of the family claude-sonnet is listed any more: the name keeps its meaning
    assert _catalog.aliases()["sonnet"] == before["sonnet"]


def test_the_refreshed_list_of_another_version_is_not_used(monkeypatch, catalogue):
    Web(monkeypatch, models_dev=listed())
    models(refresh=True)
    assert _catalog.find("openai", "openai-1")
    file = _catalog._refreshed()
    kept = json.loads(file.read_text())
    file.write_text(json.dumps(kept | {"reviewed": {}}))  # its reviewed facts are not those of this pyptr
    _catalog._data.cache_clear()
    assert not _catalog.find("openai", "openai-1") and _catalog.find("openai", "gpt-6.2-sol")


def test_refreshes_and_lookups_at_the_same_time(monkeypatch, catalogue):
    small, large = listed(), listed(openai={f"m-{n}": fact() for n in range(50)})
    answers = iter([small, large] * 6)
    lock, wrong, done = threading.Lock(), [], threading.Event()

    def send(*args, **more):
        with lock:
            found = next(answers)
        return types.SimpleNamespace(json=lambda: found)

    def caught(work):
        try:
            work()
        except Exception as error:
            wrong.append(repr(error))

    def look():
        while not done.is_set():
            models("openai")
            _catalog.find("openai", "m-7")

    monkeypatch.setattr("pyptr._providers._http.send", send)
    readers = [threading.Thread(target=caught, args=(look,)) for _ in range(4)]
    writers = [threading.Thread(target=caught, args=(lambda: [models(refresh=True) for _ in range(4)],)) for _ in "abc"]
    for thread in (*readers, *writers):
        thread.start()
    for thread in writers:
        thread.join()
    done.set()
    for thread in readers:
        thread.join()
    assert wrong == []
