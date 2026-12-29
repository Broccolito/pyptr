---
title: "Setup and status"
description: "Connect models, change settings, manage credentials and permission rules."
---

# Setup and status

Connect models, change settings, manage credentials and permission rules. The guides
[Models](../guide/models.md) and [Configuration](../guide/configuration.md) show these functions at work;
[`pyptr setup`, `pyptr models` and `pyptr providers`](cli.md) are the first three from a shell.

They belong to you. Code that the model runs can list models, settings and rules, but a call of it that
would change a setting, a credential, a rule or trust raises `PermissionDenied`. The one exception is
`pyptr.setup()` with nothing but the provider: you are then asked first, and only you see the key.

## Connect a model

- `setup`: Set up a provider, the default chat model or the System 1 model.
- `providers`: List the model providers and whether they are ready.
- `models`: List models, with their limits and prices.

::: pyptr._setup.setup
    options:
      heading_level: 3

::: pyptr._providers.providers
    options:
      heading_level: 3
      docstring_options:
        returns_multiple_items: false

::: pyptr._providers.models
    options:
      heading_level: 3

`models()` returns `ModelInfo` objects, so a comprehension is the way to filter them. Prices are US dollars
per million tokens, and `None` means unknown. Here are the Anthropic models that take images and cost at
most 2 dollars per million input tokens:

```python
import pyptr

known = [m for m in pyptr.models("anthropic") if m.images and m.price_in is not None]
[m.ref for m in known if m.price_in <= 2]
```

## Settings, trust and rules

- `config`: Show or change settings.
- `trust`: Trust a project, so that its instructions and settings are used.
- `permissions`: Show or change the permission rules.

::: pyptr._config.config
    options:
      heading_level: 3

All settings with their defaults are in [Settings by purpose](../guide/configuration.md#settings-by-purpose).

::: pyptr._config.trust
    options:
      heading_level: 3
      docstring_options:
        returns_multiple_items: false

::: pyptr._gate.permissions
    options:
      heading_level: 3

## Credentials

- `load_env`: Load keys from a .env file.
- `login`: Store a credential for a provider or an MCP server.
- `logout`: Remove a stored credential.
- `scrub`: Find secrets in files, and remove them on request.

::: pyptr._setup.load_env
    options:
      heading_level: 3

::: pyptr._setup.login
    options:
      heading_level: 3

::: pyptr._setup.logout
    options:
      heading_level: 3

::: pyptr._redact.scrub
    options:
      heading_level: 3

`scrub()` finds the secrets that pyptr knows: those in the environment, those loaded or used in this Python
process, and texts that look like keys. Call `providers()` first to include the keys that `setup()` stored, and load
a retired key once more to search for it.
