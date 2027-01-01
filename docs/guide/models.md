---
title: "Models: Claude, OpenAI, Gemini and Ollama"
description: "Connect Claude, OpenAI, Gemini, OpenAI-compatible or local Ollama models, or a Claude Code or Codex login."
---

# Models: Claude, OpenAI, Gemini and Ollama

pyptr is a coding agent of its own, inside Python: it runs the loop, the tools and the permission
checks in your process, and asks a language model what to do next. This page connects that model.
Models that answer one typed question about data have [a page of their own](system-one.md).

The examples below run without a key or a network. `pyptr.fake()` is a scripted model: it gives the
replies you write, through the same path as a real one.

```python
import pandas as pd
import pyptr
from pyptr import peter

plates = pd.DataFrame({"dose": [0, 1, 2, 4], "signal": [1.0, 1.9, 4.1, 7.8]})

code = "slope = plates.signal.cov(plates.dose) / plates.dose.var()"
model = pyptr.fake([
    {"name": "python", "args": {"code": code}},
    "The slope is in `slope`.",
])

task = "Regress signal on dose, keep the slope as slope."
session = peter(task, plates, model=model)
round(float(slope), 2)
```

```text
1.76
```

With a real model only `model=` changes. The code runs on `plates` itself, and `slope` stays in your
Python session.

## Choose and connect a model

### API providers

`pyptr.setup()` connects a provider. It asks whether prompts and session context may go there, asks
for the key without showing it, has the provider check the key free of charge, and saves both for
later Python sessions. The first provider or model you set up becomes the default:

```python no-run
pyptr.setup("openai")
```

```text
Prompts and session context will go to OpenAI. Allow this from now on? [y/N] y
OpenAI API key (or the path of a file that holds it):
OpenAI is ready. The key is in auth.json on this computer.
Default chat model: openai/gpt-6.2-sol
```

Name a model to choose it as the default, `pyptr.setup("anthropic/claude-opus-5-6")`, and call
`pyptr.setup()` alone for a list to pick from. On a server or in a job script nobody can answer, so
give the key as a file and your consent as `ack`:

```bash
pyptr setup openai --key ~/keys/openai.txt --ack
```

| Provider | `model=` | Variable for the key | Default model |
|---|---|---|---|
| Anthropic | `anthropic/<model>` | `ANTHROPIC_API_KEY` | `claude-sonnet-5-6` |
| OpenAI | `openai/<model>` | `OPENAI_API_KEY` | `gpt-6.2-sol` |
| Google | `google/<model>` | `GEMINI_API_KEY`, `GOOGLE_API_KEY` | `gemini-4-hydrogen` |
| DeepSeek | `deepseek/<model>` | `DEEPSEEK_API_KEY` | |
| Mistral | `mistral/<model>` | `MISTRAL_API_KEY` | |
| xAI | `xai/<model>` | `XAI_API_KEY` | |
| Groq | `groq/<model>` | `GROQ_API_KEY` | |
| Cerebras | `cerebras/<model>` | `CEREBRAS_API_KEY` | |
| Together | `together/<model>` | `TOGETHER_API_KEY` | |
| Fireworks | `fireworks/<model>` | `FIREWORKS_API_KEY` | |
| OpenRouter | `openrouter/<maker>/<model>` | `OPENROUTER_API_KEY` | |

For a provider without a default model, name one: `pyptr.setup("groq/<model>")`; `pyptr.models("groq")`
lists them. For OpenRouter, `setup()` also offers a sign-in through the browser. The routes of typed decision
models, such as `pyptr.setup("jev")`, are under [Choose a decision model](system-one.md#choose-a-decision-model).

**How a key is found.** An environment variable from the table comes first, so what a cluster or CI
sets always counts. Then come the key you stored with `setup()` or `login()`, keys loaded with
`pyptr.load_env(set_env=False)`, and the `.env` file of a project you [trust](configuration.md#trust-a-project).
A key goes only to the server it was first used with; pyptr refuses to send it to another address. A Bedrock
key serves the Bedrock addresses of every AWS region.

`pyptr.providers()` says what is ready and what is missing, without a request to any provider:

```python
[p["why"] for p in pyptr.providers() if p["name"] == "mistral"]
```

```text
['No key for Mistral. Run pyptr.setup("mistral").']
```

`pyptr.providers(check=True)` also asks each provider that has a key whether it accepts it, which
costs nothing.

### Name a model

`model=` takes any of these, in every call and setting:

| You write | You get |
|---|---|
| `"openai/gpt-6.2-sol"` | this model of this provider |
| `"sonnet"`, `"opus"`, `"haiku"`, `"gpt"`, `"gemini"`, `"flash"` | the newest of the family in pyptr's model list |
| `"claude-opus-5-6"` | the first provider with a key that lists it, its maker before resellers |
| `"anthropic"` | the provider's default model |
| `"opus:high"` | a model and a [thinking level](#thinking-levels) |

A short name moves on when a newer model comes out. For work that others must be able to repeat, write
`provider/model` in full; the recorded session keeps the model's name with every answer.

A misspelled name is refused with a suggestion, before anything is sent:

```python
try:
    peter("Describe plates.", plates, model="sonet")
except pyptr.SetupError as error:
    print(error)
```

```text
Unknown model 'sonet'. Did you mean sonnet?
pyptr.models() lists them.
```

`provider/model` with a model that the list does not have is sent as you wrote it, so a model released
today works today. pyptr then tells you that it does not know the model's limits and prices.

Without `model=`, the setting `model` counts, which `setup()` writes. Without that, pyptr takes the
first of Anthropic, OpenAI, Google, Claude Code and Codex that is ready.

### The model list

pyptr carries a list of models with their context windows, prices, thinking levels and image support,
built from [models.dev](https://models.dev). It is read without a network, which matters on compute
nodes, and is what short names and cost estimates rest on.

```python
rows = [
    {"model": m.ref, "window": m.context_window, "in": m.price_in, "out": m.price_out}
    for m in pyptr.models("anthropic", kind="chat")
]
pd.DataFrame(rows).sort_values("in").head()
```

The table has the five models with the lowest input price, in US dollars per million tokens. The argument of `pyptr.models()` is a provider or a part of
a name, as in `pyptr.models("gemini")`. The list ages, so refresh it when you need newer models:

```python no-run
pyptr.models(refresh=True)            # fetch the whole list again from models.dev
pyptr.models("openai", refresh=True)  # ask OpenAI which models your key can use
```

From a shell these are `pyptr models gemini` and `pyptr models --refresh`. Ollama and the other local
servers, Claude Code and Codex are always asked what they have.

### Azure OpenAI and Amazon Bedrock

Use these when your institution's agreement covers a cloud account rather than the model's maker.

**Azure OpenAI.** The model is the name of your deployment. The address is that of your resource:

```python no-run
pyptr.setup("azure/my-gpt-deployment", url="https://my-resource.openai.azure.com")
```

The variables are `AZURE_OPENAI_ENDPOINT` and `AZURE_OPENAI_API_KEY`. To write model names in code and
keep deployment names out of it, set `AZURE_OPENAI_DEPLOYMENT_NAME_MAP` to
`gpt-6.2-sol=my-gpt-deployment`, with commas between pairs. Name the deployment after its model, or map
it, and pyptr knows its limits and prices.

pyptr uses the Responses API, which OpenAI's newer models need for tools. Not every model that Azure offers supports it.
For a deployment that only takes chat completions, run `pyptr.config(providers={"azure": {"api": "openai-chat"}})`.

**Amazon Bedrock.** pyptr speaks the Converse API. Give the region as `url`, and the model by its
Bedrock ID, with the prefix of an inference profile where the model needs one:

```python no-run
pyptr.setup("bedrock/us.anthropic.claude-sonnet-5-6", url="us-east-1")
```

The key is a Bedrock API key in `AWS_BEARER_TOKEN_BEDROCK`, or the pair `AWS_ACCESS_KEY_ID` and
`AWS_SECRET_ACCESS_KEY`, with `AWS_SESSION_TOKEN` when the pair is temporary. The region otherwise comes
from `AWS_REGION` or `AWS_DEFAULT_REGION`, else it is `us-east-1`. AWS profiles are not read: export the
keys of the profile first.

### Claude Code and Codex logins

If you already use Claude Code or Codex, pyptr can use the model through your own signed-in command,
without an API key:

```python no-run
pyptr.setup("claude-code")   # sign in first with: claude auth login
pyptr.setup("codex")         # sign in first with: codex login

peter("Fit a dose-response curve.", plates, model="claude-code")
peter("Fit a dose-response curve.", plates, model="codex")
```

The command supplies the model and nothing else. Its own file, shell and web tools are turned off, and
it gets pyptr's tools instead, so Python code still runs in your Python session on your objects, passes
your [permission mode](configuration.md#modes), can be undone and is recorded. Without a model name you
get the model that the command itself is set to. Name another after a slash, `claude-code/<model>`;
`pyptr.models("codex")` asks the command which ones your account has.

Five things differ from an API provider:

- **Who pays.** Claude Code runs on your plan: pyptr removes the variables that would switch it to API
  billing, and stops a turn that would be billed to a key. Codex uses the login it has, which can be an API
  key.
- **Costs and budgets.** The cost shown for Claude Code is the command's own estimate at API prices, not what
  your plan charges, and Codex reports none. A cost budget is checked only when the command has finished its whole
  answer, because the cost comes last. To stop a long one midway, give the call `max_turns=`, which counts model
  requests.
- **What is sent.** The commands add to each request what `pyptr.prompt()` cannot show: Claude Code the email
  address of your account, Codex your global `AGENTS.md` and several thousand tokens of its own instructions.
  Both also keep the conversation in their own folders.
- **What is shown.** Newer Codex models call pyptr's tools from small JavaScript programs that Codex runs in its own
  sandbox. pyptr sees and records the tool calls, not that code. Codex shortens results above about 10,000 tokens
  itself; read long files in parts.
- **Pace.** Each turn starts the command anew, and the answers of Codex arrive in whole pieces rather than
  word by word.

Both routes follow programs that change often, so treat them as experimental. If the command is not on
your `PATH`, name it: `pyptr.config(cli_path={"claude": "/opt/tools/claude"}, scope="user")`.

A `model_provider` in your Codex configuration is kept. Name its key there with `env_key` or `env_http_headers`; a key
written into the file itself is not passed on, and pyptr says so.

### Local models

A local model keeps prompts and session context on your computer, which decides the matter for patient
data under a use agreement that forbids sending it elsewhere. It needs no key and no consent. This holds for
the model alone: a web service or MCP server that the agent's code calls still gets what is sent to it.

For [Ollama](https://ollama.com), install a model first; pyptr does not download any:

```bash
ollama pull qwen3:8b
```

```python no-run
pyptr.setup("ollama/qwen3:8b")
peter("Summarize the missing values in plates.", plates)
```

pyptr reads from Ollama whether the model can call tools, see images and think, and how large its
context is. Choose one that calls tools: without them a model can only talk about your data. Ollama
also offers models that run on its servers. pyptr refuses those until you allow them with
`pyptr.config(providers={"ollama": {"local_only": False}}, scope="user")`, so that "local" stays true.

| Server | `model=` | Address |
|---|---|---|
| Ollama | `ollama/<model>` | `http://127.0.0.1:11434/v1` |
| LM Studio | `lmstudio/<model>` | `http://localhost:1234/v1` |
| llama.cpp | `llamacpp/<model>` | `http://127.0.0.1:8080/v1` |
| vLLM | `vllm/<model>` | `http://localhost:8000/v1` |

For another port, give the address once: `pyptr.setup("vllm", url="http://localhost:9000/v1")`. A vLLM
server started with a key finds it in `VLLM_API_KEY`, or `setup()` asks for it.

### A server of your own

Many universities run a gateway that speaks the OpenAI chat protocol. Choose a name for it and give
its address; the name then works like any provider:

```python no-run
pyptr.setup("lab/llama-70b", url="https://models.example.org/v1")
```

An address that starts with `http://` and is not on this computer is not encrypted: the key and your prompts can be read
on the way. `setup()` says so and goes on.

The same can be written as a setting, with facts that the server does not report. pyptr needs the context window to
know when to [compact](tokens.md) a long session, and the prices to estimate costs:

```python
pyptr.config(providers={"lab": {
    "base_url": "https://models.example.org/v1",
    "env": "LAB_API_KEY",
    "models": [
        {
            "id": "llama-70b",
            "context_window": 128_000,
            "price_in": 0.2,
            "price_out": 0.6,
        },
    ],
}})
[(m.ref, m.context_window) for m in pyptr.models("lab")]
```

```text
[('lab/llama-70b', 128000)]
```

Add `scope="user"` to keep it. A model takes the fields of [`ModelInfo`](../reference/extension.md#models), so
say `"images": True` when it accepts images. `env` names the variable that holds the key; never put a key itself
into settings. `headers` adds fixed request headers, and `api` names another protocol when the server speaks one:
`anthropic`, `openai-responses`, `google` or `bedrock`. OpenAI's models from GPT-5.6 on need the Responses API to
reason and use tools, so give an address that serves them `"api": "openai-responses"`.

### Proxies and certificates

pyptr follows the variables `HTTPS_PROXY`, `HTTP_PROXY` and `NO_PROXY`; requests to this computer use no proxy. It
trusts the certificates that your system trusts. If the one of your institution is not among them, name in `SSL_CERT_FILE`
a file with all certificates to trust, which takes the place of the system's. Set these variables before Python starts,
because pyptr reads them once. A SOCKS proxy needs `pip install "httpx2[socks]"`. pyptr follows no redirect, so give the
final address in `url=`.

### A provider in code

A service that speaks none of these protocols, or a model that you have loaded in Python, needs a small class of yours.
A **router** is a model name behind which your function picks the model for each request, for example a local one for
text about patients. [Extending pyptr](extending.md#models) shows both.

## Work with a session

A call to a chat model returns a session. Call the session to go on: the model sees the earlier turns,
and the code sees the same objects. Give `model=` to continue with another model, for example to have
a second one check the first:

```python
checker = pyptr.fake("Four points are too few to judge linearity.", name="checker")
session("Check the regression. What would you doubt?", model=checker)
session.text, session.turns, session.model
```

```text
('Four points are too few to judge linearity.', 2, 'checker/scripted')
```

A second `peter()` call starts a new session that knows nothing of the first conversation, though it
works on the same objects. `session.fork()` continues the conversation along a second line. In the
[chat](console.md), `/model opus` switches the model.

### Thinking levels

Many models can reason before they answer, for more tokens and time. Set how much with `thinking=` or
after the model's name:

```python no-run
peter("Why do the two estimates differ?", plates, model="opus", thinking="high")
peter("Why do the two estimates differ?", plates, model="opus:high")
```

The levels are `off`, `minimal`, `low`, `medium`, `high`, `xhigh` and `max`. Models have different
sets, so pyptr sends the nearest level the model has, a higher one before a lower one, and says so. The
level stays for the session. Use a high one for a derivation or a stubborn bug, and leave it out for
routine steps.

### Images

`images=` shows a figure, an image file (PNG, JPEG, GIF or WebP) or its bytes to a model that takes images.
A BMP image or one that is too large is converted, which needs Pillow. Any other kind raises `ConfigError`.
A gel photo, a scanned table or a plot from a paper goes in this way:

```python
import matplotlib.pyplot as plt

fig, ax = plt.subplots()
ax.scatter(plates.dose, plates.signal)
model = pyptr.fake("The points rise with dose.")
seen = peter("What stands out?", images=fig, model=model)
seen.text
```

```text
'The points rise with dose.'
```

Figures that the agent's own code draws are shown to the model without this. A model without image
support raises a `ConfigError` rather than answering about a picture it never got.

### Prompt caching

Providers charge much less for the start of a request that they have seen before. pyptr keeps that start unchanged and
sets the marks that providers need, so there is nothing to configure. A new model in the middle of a session starts
again without the cache. [Token efficiency](tokens.md#three-caches) has the details.

### Costs and budgets

`pyptr.usage(session)` counts requests, tokens and the estimated cost in US dollars, in total and per
model:

```python
used = pyptr.usage(session)
used["requests"], used["cost"], list(used["models"])
```

```text
(3, 0.0, ['fake/scripted', 'checker/scripted'])
```

The cost is computed from the model list. `None` means unknown, never zero: a model without a listed
price has no cost.

There is no cost limit unless you set one: `budget={"cost": 2}` in a call, or
`pyptr.config(budget={"cost": 2}, scope="user")` for all. A run that reaches it raises `BudgetExceeded`, which carries
the session. [Token efficiency](tokens.md#budgets) shows how to go on from there.

## Calls in functions and scripts

Inside a function the agent works on the function's own variables, and what its code assigns stays
there. Ask for a typed result with `returns=` and read it from `session.value`:

```python
def slope_of(data, model):
    task = "Return the slope of signal on dose."
    session = peter(task, data, model=model, returns=float)
    return session.value

code = "peter.ret(float(data.signal.cov(data.dose) / data.dose.var()))"
model = pyptr.fake([{"name": "python", "args": {"code": code}}, "Done."])
round(slope_of(plates, model), 2)
```

```text
1.76
```

A run that does not end well raises: `ProviderError` for the model's side, `BudgetExceeded`,
`MaxTurns` or `PermissionDenied`. All are `PyptrError`, and `error.session` holds the work so far. In a
long loop, catch that one class, note the item and go on. Requests that fail for a passing reason, such
as a rate limit, are tried again first, up to four times in all (`max_attempts`). A reply that breaks off part-way is
asked for again, up to twice.

Nobody can answer questions in a script. What would need your approval is refused, the model is told so
and looks for another way; `pyptr.config(noninteractive_ask="stop")` ends the run instead. For a script
that must give the same result tomorrow, [replay the recorded code](replay.md) and leave the model out.

## Limits

- Costs are estimates from public list prices. Your invoice, discounts and plan limits may differ, and
  a request that you interrupt may still be billed.
- Google does not report how many tokens it writes to its cache. From 12 January 2027, when it bills these for Gemini 4
  models, pyptr counts all new input of a prompt of 4,096 tokens or more as written, so the cost shown is an upper
  bound.
- The model list for Azure and Bedrock cannot be refreshed from your account. On Bedrock, thinking levels
  work only for Anthropic's models.
- Ollama may run a model with a smaller context than the model was trained for, and then cuts long
  prompts without an error. Set `num_ctx` in the model's Modelfile if answers ignore the start of a session.
- A turn of Claude Code or Codex that you stop while it answers counts as unknown usage in the totals of the
  session. Of one that fails, only what the command had told counts, which can be nothing even if it is billed.
- pyptr's tests use simulated servers. With real chat models, only Claude Code, Codex, and OpenAI and Bedrock
  models behind a gateway have been tried so far. Run a short call with your own account before you rely on a
  route.
