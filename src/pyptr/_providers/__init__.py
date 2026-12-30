"""Model routes: the provider table, model references, keys and listings.

Providers are data (`data/providers.json`), plus what settings (`providers.<name>`) and `register()` add. An
adapter is a class built as `Adapter(record)`; `ADAPTERS` names the one of each wire format.
"""

from __future__ import annotations

import difflib
import importlib
import json
import os
import re
import socket
import sys
import threading
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .. import _config
from .._errors import ConfigError, ProviderError, PyptrError, SetupError
from .._lane import fork_safe
from .._redact import register_secret
from .._text import Listing
from .._types import ModelInfo, Provider
from . import _catalog

ADAPTERS = {
    "anthropic": "pyptr._providers.anthropic:Anthropic",
    "bedrock": "pyptr._providers.bedrock:Bedrock",
    "openai-responses": "pyptr._providers.openai:OpenAIResponses",
    "openai-chat": "pyptr._providers.openai:OpenAIChat",
    "google": "pyptr._providers.google:Google",
    "claude-code": "pyptr._providers.claude_code:ClaudeCode",
    "codex": "pyptr._providers.codex:Codex",
    "system-one": "pyptr._system1:SystemOne",  # decision models
}
# own addresses of these wire formats serve the models of this provider
MAKERS = {"anthropic": "anthropic", "google": "google", "bedrock": "bedrock", "openai-responses": "openai"}
KEY_HEADERS = {"anthropic": "x-api-key", "google": "x-goog-api-key"}  # of the others: `authorization`
LOOPBACK = ("127.0.0.1", "localhost", "::1")
COMPATIBLE = {  # an endpoint of one's own: only what every OpenAI-compatible server takes
    "api": "openai-chat",
    "max_tokens_field": "max_tokens",
    "supports_store": False,
    "supports_developer_role": False,
}


@dataclass
class ProviderRecord:
    """One provider as an adapter sees it. `extra` holds the wire format's switches and `headers`."""

    name: str
    api: str
    label: str
    base_url: str | None
    env: tuple[str, ...] = ()
    local: bool = False
    default_model: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class _Registered:
    record: ProviderRecord
    factory: Callable[[], Provider]
    provider: Provider | None = None


registered: dict[str, _Registered] = {}
_lock = fork_safe(threading.RLock())  # a factory may use other providers
_origins: dict[int, str] = {}  # hash of a key to the first origin it was handed out for


def register(
    name: str,
    factory: Callable[[], Provider],
    *,
    env: str | Sequence[str] = (),
    base_url: str | None = None,
    local: bool = False,
) -> None:
    """Add a provider, or replace the one of that name. `pyptr.provider()` documents the arguments.

    Raises:
        ConfigError: The name is not usable.
    """
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
        raise ConfigError(f"{name!r} is not a provider name.", hint="Use lower-case letters, digits and '-'.")
    registered[name] = _Registered(ProviderRecord(name, "custom", name, base_url, _texts(env), local), factory)


def record(name: str) -> ProviderRecord:
    """The record of a provider, with settings and endpoint variables applied.

    Raises:
        SetupError: There is no such provider.
    """
    if name in registered:
        return registered[name].record
    settings = _config.get("providers").get(name, {})
    row = _table().get(name)
    if row is None:
        if not settings.get("base_url"):
            near = difflib.get_close_matches(name, names(), 3)
            raise SetupError(
                f"Unknown provider {name!r}." + (f" Did you mean {', '.join(near)}?" if near else ""),
                hint="pyptr.providers() lists them.",
            )
        row = {**COMPATIBLE, "local": True}
    base = _base_url(row, settings.get("base_url"))
    headers = {**row.get("headers", {}), **settings.get("headers", {})}
    row = {**row, **settings, "headers": {name: str(value) for name, value in headers.items()}}
    row.pop("base_url", None)
    return ProviderRecord(
        name=name,
        api=row.pop("api"),
        label=row.pop("label", name),
        base_url=base,
        env=_texts(row.pop("env", ())),
        local=row.pop("local", False) and origin_of(base)[1] in LOOPBACK,
        default_model=row.pop("default_model", None),
        extra=row,
    )


def _texts(given: str | Sequence[str]) -> tuple[str, ...]:
    return (given,) if isinstance(given, str) else tuple(given)


def _base_url(row: dict[str, Any], chosen: str | None) -> str | None:
    """The address: the chosen one, else the table's with `{}` filled from the environment. None when incomplete."""
    base = row.get("base_url") or ""
    if "{}" not in base or (chosen and not base.startswith("{}")):
        return (chosen or base).rstrip("/") or None
    value = chosen or next(filter(None, map(os.environ.get, row["url_env"])), row.get("url_default", ""))
    if base.startswith("{}"):  # an endpoint, given with or without the API path
        path = base[2:]
        return value.rstrip("/").removesuffix(path) + path if value else None
    return base.replace("{}", value) if re.fullmatch(r"[a-z0-9-]+", value) else None


def key_for(provider: str) -> str | None:
    """The API key of a provider: its environment variables in order, then the one `pyptr.setup()` stored.

    A key belongs to the origin (scheme, host and port) it was first handed out for in this process.

    Raises:
        SetupError: The provider's address changed after its key was used.
    """
    from .._auth import lookup

    rec = record(provider)
    key, source = _credential(rec)
    if key is None:
        return None
    register_secret(source, key)
    if not origin_of(rec.base_url)[1]:  # no address yet, so nothing to bind it to
        return key
    origin = key_origin(rec, rec.base_url)
    kept = lookup(provider) if source not in rec.env else None
    if kept and kept.get("key") == key and key_origin(rec, kept.get("resource")) == origin:
        return key  # its own record names this address, so that two servers can have the same key
    known = _origins.setdefault(hash(key), origin)
    if known != origin:
        raise SetupError(
            f"The key for {rec.label} belongs to {known} and is not sent to {origin}.",
            hint=f'Run pyptr.setup("{provider}") in a new Python process to use the new address.',
        )
    return key


def key_origin(rec: ProviderRecord, url: str | None) -> str:
    """What a key used at an address belongs to: the origin, or the provider when one key serves all its regions."""
    scheme, host, port = origin_of(url)
    origin = f"{scheme}://{host}:{port}"
    return rec.label if re.fullmatch(rec.extra.get("key_domain", ""), origin) else origin


def _credential(rec: ProviderRecord) -> tuple[str | None, str]:
    """The key and the name of its source; without a key, why there is none ('' when none is set)."""
    why = ""
    for name in rec.env:
        value = os.environ.get(name, "").strip()
        if value.startswith("sk-ant-oat"):
            why = f'{name} holds a Claude subscription token, which the API refuses. Use an API key, or model="claude-code".'
        elif value:
            return value, name
    from .._auth import stored_key, unreadable

    if key := stored_key(rec.name):
        return key, f"{rec.name} key"
    return None, why or unreadable()


def status(rec: ProviderRecord) -> tuple[bool, str]:
    """Whether a provider can be used, and what makes it so or what to do."""
    setup = f'pyptr.setup("{rec.extra.get("setup", rec.name)}")'
    if rec.extra.get("enabled") is False:
        return False, f"{rec.label} is turned off in the settings (providers.{rec.name}.enabled)."
    if rec.api not in (usable := _formats(rec)) and rec.name not in registered:
        return (
            False,
            f"providers.{rec.name}.api is {rec.api!r}. Use {'one of ' * (len(usable) > 1)}{', '.join(usable)}.",
        )
    if "command" in rec.extra:
        try:
            cli_command(rec)
        except SetupError as error:
            return False, f"{error.message} Run {setup}."
        return True, "installed; sign-in not checked"
    if rec.api != "custom" and rec.base_url is None:
        return False, f"No address for {rec.label}. Set {rec.extra['url_env'][0]} or run {setup}."
    if rec.base_url and not origin_of(rec.base_url)[1]:
        return False, f"The address of {rec.label} is not usable. Write it in full, as in https://host/v1."
    from .._auth import key_pair, shown
    from .._gate import trusted

    with trusted():  # code of the model may name a model: it is told whether there is a key, never the key
        key, why = _credential(rec)
        pair = {} if key else key_pair(rec)
    if key:
        return True, why
    if pair:
        return True, " and ".join(list(pair)[:2])
    if rec.env and not rec.extra.get("key_optional"):
        return False, why or f"No key for {rec.label}. Run {setup}."
    return True, shown(rec.base_url) or "no key needed"


def _formats(rec: ProviderRecord) -> list[str]:
    """The wire formats that a provider can have: for a program on this computer its own."""
    return [rec.name] if "command" in rec.extra else list(ADAPTERS)


def cli_command(rec: ProviderRecord) -> list[str]:
    """The command of a provider that is a program on this computer.

    Raises:
        SetupError: It is not installed.
    """
    route: Any = _provider(rec, "")
    return route.cli.find()


def resolve(
    ref: str | Provider | None = None, *, kind: str = "chat", ready: bool = True
) -> tuple[Provider, ModelInfo, str | None]:
    """The provider, the model and the thinking level a model reference names.

    Args:
        ref: `provider/id`, an alias (`sonnet`), a model id, a provider alone (its default model), each with an
            optional thinking level after a colon (`opus:high`), or a Provider object (its first model). An id the
            catalog does not list is sent as written. None is the configured default.
        kind: Which default None means: `chat` or `decision`. A named model is returned whatever its kind, so
            check `model.kind`; a leading `emulate:` is dropped.
        ready: False also takes a provider that lacks a key or does not answer. That is enough to look for answers
            it gave before; a model nobody can describe now is then taken to be of `kind`.

    Raises:
        SetupError: Nothing usable is named or set up. The message says what to run.
    """
    if ref is None:
        ref = _default(kind, ready)
    if not isinstance(ref, str):
        if not hasattr(ref, "stream"):
            raise ConfigError(f"A model is a name or a provider, not {type(ref).__name__}.", hint='Example: "sonnet".')
        return ref, _first(ref, kind), None
    ref = ref.strip().removeprefix("emulate:")
    level: str | None = None
    found = _find(ref)
    if found is None:
        head, colon, tail = ref.rpartition(":")
        if colon and tail.lower() in _catalog.LEVELS:
            ref, level = head, tail.lower()
            found = _find(ref)
    if found is None:
        name, slash, id = ref.partition("/")
        if not slash or not id or _name(name) not in names():
            from .. import _plugins

            before = set(registered)
            _plugins.load()  # one of them may bring the provider, also before the first session
            if set(registered) - before:
                return resolve(ref + (f":{level}" if level else ""), kind=kind, ready=ready)
            raise SetupError(f"Unknown model {ref!r}.{_suggest(ref)}", hint="pyptr.models() lists them.")
        found = record(_name(name)), id
    rec, model = found
    usable, why = status(rec)
    if ready and not usable:
        raise SetupError(why)
    provider = _provider(rec, model)
    if model == "":
        if rec.api != "custom" and not rec.local:
            raise SetupError(f"Name a model of {rec.label}: {rec.name}/<model>.", hint="pyptr.models() lists them.")
        model = _first(provider, kind)
    elif isinstance(model, str):
        try:
            model = _unlisted(rec, provider, model)
        except SetupError:
            if ready:
                raise
            model = _new(rec, id=model, kind=kind)
    if model.kind == "decision":
        provider = _provider(rec, model)
    if rec.extra.get("local_only") and (not rec.local or not model.local or re.search(r"[:-]cloud$", model.id)):
        raise SetupError(
            f"{model.ref} does not run on this computer, and {rec.label} is limited to models that do.",
            hint=f'To allow it: pyptr.config(providers={{"{rec.name}": {{"local_only": False}}}}, scope="user")',
        )
    return provider, model, _catalog.level(model, level)


def _find(ref: str) -> tuple[ProviderRecord, ModelInfo | str] | None:
    """A known model for a reference; for a provider alone its default model's id, or ''."""
    ref = _catalog.aliases().get(ref.lower(), ref)
    name, slash, id = ref.partition("/")
    name = _name(name)
    if name in names():
        rec = record(name)
        if not slash:
            return rec, _known(rec, rec.default_model or "") or rec.default_model or ""
        target = _catalog.aliases().get(id.lower(), "")
        if target.startswith(f"{name}/"):
            id = target.partition("/")[2]
        model = _known(rec, id)
        if model is None and rec.name not in _table():
            model = _catalog.lent(rec.name, MAKERS.get(rec.api, ""), id)
        return (rec, model) if model else None
    hits = [(rec, model) for rec in map(record, names()) if (model := _known(rec, ref))]
    # the table lists makers before resellers: the first with a key, else the first
    return next((hit for hit in hits if status(hit[0])[0]), hits[0] if hits else None)


def _known(rec: ProviderRecord, id: str) -> ModelInfo | None:
    """A model by id, without asking a server."""
    declared = (m for m in _declared(rec) if _catalog.norm(m.id) == _catalog.norm(id))
    return next(declared, None) or _catalog.find(rec.name, id)


def _declared(rec: ProviderRecord) -> list[ModelInfo]:
    """Models from the settings, the provider table or a registered provider."""
    if rec.api == "custom":
        try:
            return _provider(rec, "").models()
        except Exception:  # must not stop a search among all providers; providers() and its own use show it
            return []
    found = []
    lender = rec.name if rec.name in _table() else MAKERS.get(rec.api, "")
    try:
        for m in rec.extra.get("models", ()):
            known = _catalog.lent(rec.name, lender, m["id"]) or _new(rec, id=m["id"])
            found.append(_catalog.declared(known, m))
    except (TypeError, KeyError, AttributeError, ValueError) as error:
        raise ConfigError(
            f"providers.{rec.name}.models is not a list of models{f': {error}' if type(error) is ValueError else ''}.",
            hint='Example: [{"id": "my-model", "context_window": 32000}]. The other fields are those of ModelInfo, '
            f"and {', '.join(sorted(_catalog.FACTS))}.",
        ) from None
    return found


def _new(rec: ProviderRecord, **known: Any) -> ModelInfo:
    free = {"local": True, "price_in": 0.0, "price_out": 0.0} if rec.local else {}
    return ModelInfo(**{"provider": rec.name, **free, **rec.extra.get("model", {}), **known})


def _unlisted(rec: ProviderRecord, provider: Provider, id: str) -> ModelInfo:
    """A model the catalog does not list: what a local server says about it, else the id as written."""
    if rec.local:
        try:
            offered = provider.models()
        except ProviderError as error:
            if error.status is None:
                if not _listening(rec.base_url or ""):
                    from .._auth import shown

                    raise SetupError(f"{rec.label} does not answer at {shown(rec.base_url)}. Start it first.") from None
                raise SetupError(error.message, hint=error.hint) from None
            offered = []
        for model in offered:
            if model.id.removesuffix(":latest") == id.removesuffix(":latest"):
                return model
    return _new(rec, id=id)


def _first(provider: Provider, kind: str) -> ModelInfo:
    offered = sorted(provider.models(), key=lambda m: m.kind != kind)
    if not offered:
        raise SetupError(f"{provider.name} offers no model. Name one: {provider.name}/<model>.")
    return offered[0]


def _default(kind: str, ready: bool = True) -> str:
    """The configured default model, else the first provider that is set up."""
    if chosen := _config.get("system1" if kind == "decision" else "model"):
        return chosen
    order = ("typesafe",) if kind == "decision" else ("anthropic", "openai", "google", "claude-code", "codex")
    for name in order:
        if status(record(name))[0]:
            return name
    if kind == "decision":
        ollama = record("ollama")
        with suppress(PyptrError):
            offered = _provider(ollama, "").models() if _listening(ollama.base_url or "") else []
            if found := [m for m in offered if m.kind == kind and m.local]:
                return found[0].ref
        if not ready:
            return "typesafe"
        raise SetupError('No System 1 model is set up. Run pyptr.setup("jev") or pyptr.setup("ollama/clef-flash").')
    raise SetupError("No model is set up. Run pyptr.setup().")


def _provider(rec: ProviderRecord, model: ModelInfo | str) -> Provider:
    """The adapter that serves a model.

    Raises:
        SetupError: The settings name an unknown wire format.
    """
    decides = isinstance(model, ModelInfo) and model.kind == "decision"
    if entry := registered.get(rec.name):
        with _lock:
            if entry.provider is None:
                entry.provider = entry.factory()
        return entry.provider
    if rec.api not in _formats(rec):
        raise SetupError(status(rec)[1])
    module, _, name = ADAPTERS["system-one" if decides else rec.api].partition(":")
    return getattr(importlib.import_module(module), name)(rec)


def providers(*, check: bool = False) -> list[dict[str, Any]]:
    """Every provider and whether it can be used. Without `check`, no request leaves this computer.

    Args:
        check: Also ask each provider that has a key whether it takes the key, and Claude Code and Codex whether you
            are signed in. Such a check is free.

    Returns:
        One dict per provider: `name`, `label`, `ready`, `why` (the key's source, or what to do) and `models` (how
        many the catalog lists).

    Examples:
        >>> [p["name"] for p in pyptr.providers() if p["ready"]]
        >>> pyptr.providers(check=True)
    """
    from .._auth import shown

    rows = Listing()
    for name in names():
        row = {"name": name, "label": name, "ready": False, "why": "", "models": 0}
        try:
            rec = record(name)
            row["label"], row["models"] = rec.label, len(offline(rec))
            if rec.api == "custom":
                _provider(rec, "")
            row["ready"], row["why"] = status(rec)
            if row["ready"] and rec.local and rec.base_url and not _listening(rec.base_url):
                row["ready"], row["why"] = False, f"Nothing answers at {shown(rec.base_url)}. Start {rec.label}."
            elif row["ready"] and check:
                from .._setup import checked

                row["ready"], row["why"] = checked(rec)
        except Exception as error:  # one broken provider must not hide the others
            row["ready"], row["why"] = False, str(error)
        rows.append(row)
    return rows


class _Models(list[ModelInfo]):
    """Models. Prints as a table of the first 40."""

    def __repr__(self) -> str:
        rows = Listing(
            {"model": m.ref, "kind": m.kind, "window": m.context_window, "in": m.price_in, "out": m.price_out}
            for m in self[:40]
        )
        if len(self) > 40:
            rows.footer = f'and {len(self) - 40} more: name a provider, as in pyptr.models("openai")'
        return repr(rows)


def models(provider: str | None = None, *, kind: str | None = None, refresh: bool = False) -> list[ModelInfo]:
    """The models pyptr knows.

    Args:
        provider: A provider's name, or text to look for in model names. A program on this computer (`ollama`,
            `claude-code`, `codex`) is asked what it has; the others are listed from the catalog.
        kind: `chat` or `decision`; both when omitted.
        refresh: Ask the provider which models your key can use. Without a provider's name: first fetch the
            catalog anew from https://models.dev, with its limits, prices and short names. It is kept for later.

    Raises:
        ProviderError: The provider, the local program or models.dev does not answer.
        SetupError: `refresh` with a provider that is not set up.

    Examples:
        >>> pyptr.models("anthropic")
        >>> pyptr.models("gemini", kind="chat")
        >>> pyptr.models(refresh=True)
    """
    if provider and _name(provider) in names():
        rec = record(_name(provider))
        if (rec.local and rec.api != "system-one") or "command" in rec.extra:  # such a server has no list to ask for
            for module in ("openai", "_cli") if refresh else ():
                if loaded := sys.modules.get(f"{__name__}.{module}"):
                    loaded._listings.clear()
            found = _provider(rec, "").models()
        else:
            found = _offered(rec) if refresh and rec.api != "custom" else offline(rec)
    else:
        if refresh:
            _catalog.refresh()
        text = (provider or "").lower()
        found = [m for name in names() for m in offline(record(name)) if text in f"{m.ref} {m.name}".lower()]
    return _Models(m for m in found if kind in (None, m.kind))


def _offered(rec: ProviderRecord) -> list[ModelInfo]:
    """The models a provider offers with the person's key, as it lists them, with what the catalog knows of each."""
    from . import _http, openai

    usable, why = status(rec)
    if not usable:
        raise SetupError(why)
    if rec.api == "bedrock" or rec.extra.get("deployment_model"):
        raise ConfigError(
            f"{rec.label} has no list of what you can use.", hint=f'pyptr.models("{rec.name}") has names.'
        )
    url, headers = listing_request(rec, key_for(rec.name))
    reply: Any = None
    with suppress(ValueError):
        reply = _http.send("GET", url, headers=headers, timeout=30).json()
    rows = (reply.get("data") or reply.get("models")) if isinstance(reply, dict) else reply
    found = []
    for row in rows if isinstance(rows, list) else ():
        id = str(row.get("id") or row.get("name") or "").removeprefix("models/") if isinstance(row, dict) else ""
        if not id or "generateContent" not in row.get("supportedGenerationMethods", ["generateContent"]):
            continue
        name = row.get("display_name") or row.get("displayName") or row.get("name") or id
        sizes = [row.get(key) for key in (*openai.CONTEXT_FIELDS, "max_input_tokens", "inputTokenLimit")]
        found.append(_known(rec, id) or _new(rec, id=id, name=str(name), context_window=openai.size_of(*sizes)))
    if not found:
        raise ProviderError(f"{rec.label} did not answer with a list of models.")
    return found


def listing_request(rec: ProviderRecord, key: str | None) -> tuple[str, dict[str, str]]:
    """The address and headers that ask a provider for its models, which is free."""
    base, path, own = rec.base_url or "", "/models", key_header(rec, key)
    if rec.api == "anthropic":
        base, path = base.removesuffix("/v1"), "/v1/models?limit=1000"
        own["anthropic-version"] = "2023-06-01"
    elif rec.api == "google":
        path = "/models?pageSize=1000"
    elif rec.api == "bedrock":
        base, path = base.replace("//bedrock-runtime.", "//bedrock."), "/foundation-models"
    return base + path, {**rec.extra.get("headers", {}), **own}


def key_header(rec: ProviderRecord, key: str | None) -> dict[str, str]:
    """The header that carries a key."""
    name = (rec.extra.get("auth_header") or KEY_HEADERS.get(rec.api, "authorization")).lower()
    return {name: f"Bearer {key}" if name == "authorization" else key} if key else {}


def offline(rec: ProviderRecord) -> list[ModelInfo]:
    """The declared and catalog models of a provider, each id once."""
    known = {m.id: m for m in _catalog.listing(rec.name)}
    known |= {m.id: m for m in _declared(rec)}
    return list(known.values())


@cache
def _table() -> dict[str, dict[str, Any]]:
    return json.loads((Path(__file__).parents[1] / "data/providers.json").read_text("utf-8"))


def names() -> list[str]:
    added = [name for name, entry in _config.get("providers").items() if entry.get("base_url")]
    return list(dict.fromkeys([*_table(), *added, *registered]))


def _name(text: str) -> str:
    return text.lower().replace("_", "-")


def _suggest(ref: str) -> str:
    known = [*_catalog.aliases()]
    for name in ("anthropic", "openai", "google"):
        for model in _catalog.listing(name):
            known += model.ref, model.id
    near = difflib.get_close_matches(ref.lower(), known, 3)
    return f" Did you mean {', '.join(near)}?" if near else ""


def origin_of(url: str | None) -> tuple[str, str, int]:
    """Scheme, host and port. The host is '' when the address is missing or malformed."""
    try:
        parts = urlsplit(url or "")
        return parts.scheme, parts.hostname or "", parts.port or {"https": 443, "http": 80}[parts.scheme]
    except (ValueError, KeyError):
        return "", "", 0


def _listening(url: str) -> bool:
    try:
        socket.create_connection(origin_of(url)[1:], timeout=0.3).close()
    except OSError:
        return False
    return True
