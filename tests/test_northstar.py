"""The thirteen examples of brief 15, section 5, as a user types them, with scripted models."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from textwrap import dedent
from types import SimpleNamespace

import pytest

import pyptr
from conftest import unbuilt
from pyptr import _config, _providers, _registry
from pyptr._providers.fake import fake

pd = pytest.importorskip("pandas")


def code(text):
    return {"name": "python", "args": {"code": dedent(text)}}


def asked(request):
    """The prompt that a request answers, and how many steps the model has taken since."""
    at = max(i for i, message in enumerate(request.messages) if message.meta.get("kind") == "prompt")
    return request.messages[at].content[-1].text, sum(m.role == "assistant" for m in request.messages[at:])


@pytest.fixture
def play(monkeypatch):
    """Runs an example as a script. `script` maps the start of a prompt to the code the model runs for it."""
    providers = {}
    monkeypatch.setattr(_providers, "registered", {})
    monkeypatch.setattr(_config, "_session", {})
    monkeypatch.setattr(_registry, "tables", {kind: dict(table) for kind, table in _registry.tables.items()})

    def play(example, script=None, /, answers=0.9, **names):
        if missing := unbuilt(example):
            pytest.skip(f"not built yet: {', '.join(sorted(missing))}")

        def reply(request):
            prompt, steps = asked(request)
            work = next((work for start, work in (script or {}).items() if prompt.startswith(start)), None)
            return f"Done: {prompt}" if steps or work is None else code(work)

        for name in ("anthropic", "openai", "google", "claude-code", "codex"):
            providers[name] = fake(reply, name=name)
            _providers.register(name, lambda name=name: providers[name], local=True)
        providers["typesafe"] = fake(answers, name="typesafe", kind="decision")
        _providers.register("typesafe", lambda: providers["typesafe"], local=True)
        for name in providers:
            _config.set_consent(name)
        ns = {"__name__": "__main__", "peter": pyptr.peter, "pyptr": pyptr, "pd": pd, **names}
        exec(compile(dedent(example), "<script>", "exec"), ns)
        return SimpleNamespace(**ns, models=providers)

    return play


@pytest.fixture
def mice():
    return pd.DataFrame({"weight": [20.0, 21.5, 25.0, 26.5], "diet": ["a", "a", "b", "b"], "mouse": [1, 2, 3, 4]})


def test_1_live_session(play):
    with pytest.raises(pyptr.NobodyToAsk, match="starts the chat, which needs a person"):
        play("peter()")


def test_2_programmable_call(play, mice):
    fit = "effect = mice.groupby('diet').weight.mean().diff().iloc[-1]\npeter.ret(effect)"
    r = play(
        """
        res = peter("Fit a mixed model of weight on diet with a random intercept per mouse, "
                    "and report the diet effect.", mice)
        value, usage = res.value, res.usage.totals()
        gaps = mice.pipe(peter, "Which columns have missing values, and how should I impute them?")
        """,
        {"Fit a mixed model": fit},
        mice=mice,
    )
    assert r.value == 5.0 and r.effect == 5.0 and r.usage.total > 0
    assert "| done | 1 turn |" in repr(r.res) and r.gaps.text.startswith("Done: Which columns")


def test_3_one_session_steered(play, isolated, mice):
    (isolated / "data").mkdir()
    pd.DataFrame({"g1": [1, 3], "g2": [3, 1]}).to_csv(isolated / "data/counts.csv", index=False)
    r = play(
        """
        s = (peter("Load data/counts.csv and normalise the counts")
             | "Run a PCA; how many components explain 80% of variance?")
        s("Plot PC1 against PC2 coloured by batch", model="opus")
        qc = peter("Run QC on adata and flag low-quality cells", adata)
        qc("Use 15% mitochondrial reads as the cut-off instead of 20%"); value = qc.value
        fork = qc.fork()("Try a 10% cut-off as well")
        """,
        {
            "Load": "counts = pd.read_csv('data/counts.csv')\nnorm = counts.div(counts.sum(axis=1), axis=0)",
            "Run a PCA": "peter.ret(1)",
            "Run QC": "adata['ok'] = adata.weight < 26",
            "Use 15%": "adata['ok'] = adata.weight < 25\npeter.ret(int(adata.ok.sum()))",
        },
        adata=mice,
    )
    assert r.norm.g1.tolist() == [0.25, 0.75] and r.s.value == 1
    assert r.s.turns == 3 and "opus" in r.s.model
    assert r.value == 2 and list(mice.ok) == [True, True, False, False]
    assert (r.qc.turns, r.fork.turns) == (2, 3)


def test_4_system_1_in_control_flow(play):
    def answer(state, question):
        text = json.dumps(state)
        if "tissue" in json.dumps(question):
            return "liver" if "hepatic" in text else "other"
        return 0.95 if "randomised" in text or "good" in text else 0.1

    abstracts = pd.Series(["A randomised trial", "A case report"], index=["p1", "p2"])
    r = play(
        """
        included = []
        for pid, abstract in abstracts.items():
            if peter("Is this abstract about a randomised controlled trial?", abstract, model="jev"):
                included.append(pid)
        is_rct = peter("Is this abstract about a randomised controlled trial?", abstracts, model="jev")
        prob = pyptr.prob(is_rct)
        tissue = peter("Which tissue does this sample description refer to?", samples.description,
                       model="jev", choices=["liver", "lung", "brain", "other"])
        fit = 0
        while not peter("Is the residual plot acceptable?", diagnostics(fit), model="jev"):
            fit = refine(fit)
        """,
        answers=answer,
        abstracts=abstracts,
        samples=pd.DataFrame({"description": ["hepatic biopsy", "water"]}),
        diagnostics=lambda fit: "good" if fit == 2 else "a trend",
        refine=lambda fit: fit + 1,
    )
    assert r.included == ["p1"] and abstracts[r.is_rct].tolist() == ["A randomised trial"]
    assert r.prob.to_dict() == {"p1": 0.95, "p2": 0.1}
    assert list(r.tissue) == ["liver", "other"] and r.fit == 2


def test_5_system_1_routes_system_2(play):
    r = play(
        """
        for task in tasks:
            hard = peter("Is this task subtle enough to need the strongest model?", task, model="jev")
            peter("Do this task.", task, model="opus" if hard else "haiku", mode="auto")
        """,
        answers=lambda state, question: 0.9 if "proof" in json.dumps(state) else 0.2,
        tasks=["Find a proof", "Sort the list"],
    )
    used = [request.model.id for request in r.models["anthropic"].requests]
    assert ["opus" in used[0], "haiku" in used[1]] == [True, True]


def test_6_sub_agents(play, isolated):
    (isolated / "analysis.py").write_text("p = 0.04")
    r = play(
        """
        reviews = peter("Review analysis.py for statistical errors.", agents={
            "stats": pyptr.agent(model="opus"),
            "code": pyptr.agent(model="codex"),
            "biology": pyptr.agent(model="gemini")})
        parts = reviews.stats, reviews.code, reviews.biology
        summaries = peter("Summarise this cohort", cohorts, parallel=4)
        """,
        cohorts=["one", "two", "three"],
    )
    assert all("Review analysis.py" in str(part.text) for part in r.parts) and len(r.summaries.members) == 3


def test_7_recording_and_replay(play, mice):
    r = play(
        """
        pyptr.record("analysis.ipynb")
        first = peter("Count the mice", mice)
        n_first = n
        del n
        pyptr.replay("analysis.ipynb")
        again = peter("Count the mice", mice, replay="live")
        """,
        {"Count": "n = len(mice)"},
        mice=mice,
    )
    assert r.n_first == 4 and r.n == 4


def test_8_artifacts(play, mice):
    pytest.importorskip("shiny")
    r = play(
        'app = peter("Build me an explorer for the marker table with a gene search box and a volcano plot", markers)',
        {"Build me": "import inspect\nhow = str(inspect.signature(peter.app))"},
        markers=mice,
    )
    assert r.how.startswith("(id") and pyptr.artifacts() == []


def test_9_setup(play, isolated, server):
    (isolated / "jev-key.env").write_text("jev-key=test-0123456789\n")
    pyptr.trust()
    r = play(
        """
        ready = pyptr.setup("ollama/qwen3:1.7b", url=url, ack=True)
        pyptr.config(model="sonnet", mode="manual")
        loaded = pyptr.load_env("jev-key.env")
        names = [p["name"] for p in pyptr.providers()]
        claude = pyptr.models("claude")
        a = peter("Refactor utils.py", model="claude-code"); b = peter("Refactor utils.py", model="codex")
        """,
        url=f"{server.url}/v1",
    )
    assert r.ready and "anthropic" in r.names and any(model.ref.startswith("anthropic/") for model in r.claude)
    assert pyptr.config()["mode"] == "manual"
    assert len(r.models["claude-code"].requests) == len(r.models["codex"].requests) == 1


def test_10_skills_and_plugins(play, mice):
    play(
        """
        peter("Annotate these clusters", adata, skills=["high-performance-python"])
        found = pyptr.plugins()
        """,
        adata=mice,
    )


def test_10_mcp(play, isolated):
    (isolated / ".mcp.json").write_text(json.dumps({"mcpServers": {"trials": {"command": "trials-server"}}}))
    pyptr.trust()
    r = play("servers = pyptr.mcp()")
    assert "trials" in str(r.servers)


def test_11_a_whole_workflow(play, mice):
    marks = {"a": "CD3D, CD3E", "b": "PPBP, XYZ"}
    r = play(
        """
        prep = (peter("Normalise adata, find variable genes and run PCA", adata)
                | "Regress out percent_mito while scaling" | "Keep 30 PCs; say if the elbow suggests fewer")
        labels = {}
        for cl in adata.diet.unique():
            top = marker_names(adata, cl)
            cell = peter("Which immune cell type do these marker genes indicate?", top, model="jev",
                         choices=["T cell", "B cell", "platelet", "unclear"])
            labels[cl] = cell
            if cell == "unclear":
                look = peter(f"Cluster {cl} has ambiguous markers ({top}). Investigate and propose a label.", adata) \\
                    | "Prefer canonical markers from the literature; explain your choice"
        """,
        {"Normalise": "adata['weight'] -= adata.weight.mean()", "Cluster b": "proposed = 'platelet'"},
        answers=lambda state, question: "T cell" if "CD3D" in json.dumps(state) else "unclear",
        adata=mice,
        marker_names=lambda adata, cluster: marks[cluster],
    )
    assert abs(mice.weight.mean()) < 1e-9 and r.prep.turns == 3
    assert r.labels == {"a": "T cell", "b": "unclear"} and r.proposed == "platelet" and r.look.turns == 2


def test_12_modes(play, isolated):
    (isolated / "data").mkdir()
    old = isolated / "data/old.csv"
    old.write_text("x")
    r = play(
        """
        plan = peter("Clean up the data directory", mode="plan")
        kept = old.exists()
        plan("Go ahead with that plan", mode="auto")
        """,
        {"Clean up": "import os\nos.remove('data/old.csv')", "Go ahead": "import os\nos.remove('data/old.csv')"},
        old=old,
    )
    assert r.kept and not old.exists() and r.plan.mode == "auto"
    assert "refused" in r.plan.messages[2].text.lower() or "plan" in r.plan.messages[2].text.lower()


# ---------------------------------------------------------------- one local server


@pytest.fixture
def server():
    """Stands in for Ollama: a chat model that runs Python once per prompt, and a decision model."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send({"models": [{"name": name, "digest": name} for name in ("qwen3:1.7b", "clef-flash:latest")]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            web.seen.append((self.path, body))
            if self.path == "/api/show":
                decides = "clef" in body["model"]
                can = ["decision"] if decides else ["completion", "tools"]
                self.send({"capabilities": can, "model_info": {"q.context_length": 32768}})
            elif self.path == "/v1/systemone":
                names = body["questions"]["answer"].get("criteria")
                chances = {name: float(name == "analysis") for name in names or ()}
                answer = {"type": "choice", "choice": "analysis", "probabilities": chances}
                given = answer if names else {"type": "noul", "noul": 0.9}
                self.send({"model": body["model"], "id": "a1", "answers": {"answer": given}, "usage": {}})
            else:
                self.stream(body["messages"])

        def stream(self, messages):
            delta, stop = {"content": "All done."}, "stop"
            if messages[-1]["role"] == "user":
                call = {"name": "python", "arguments": json.dumps({"code": "total = sum(xs)\ntotal"})}
                delta, stop = {"tool_calls": [{"index": 0, "id": "c1", "function": call}]}, "tool_calls"
            chunks = [{"choices": [{"index": 0, "delta": delta}]}, {"choices": [{"delta": {}, "finish_reason": stop}]}]
            text = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
            self.send(text.encode(), "text/event-stream")

        def send(self, reply, kind="application/json"):
            data = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("content-type", kind)
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    web = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    web.seen, web.url = [], f"http://127.0.0.1:{web.server_address[1]}"
    threading.Thread(target=web.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    yield web
    web.shutdown()
    web.server_close()


def test_13_one_local_ollama_server(play, server):
    pyptr.config(providers={"ollama": {"base_url": f"{server.url}/v1"}})
    r = play(
        """
        s = peter("Summarize the variables already in my session", model="ollama/qwen3:1.7b")
        route = peter("Which kind of work is requested?", request, model="ollama/clef-flash",
                      choices=["analysis", "plot", "other"])
        if peter("Does this request require numerical analysis?", request, model="ollama/clef-flash"):
            s("Perform the analysis using the existing objects")
        """,
        xs=[1, 2, 3],
        request="Add up xs",
    )
    assert r.total == 6 and r.route == "analysis" and r.s.turns == 2 and r.s.text == "All done."
    assert not any(model.requests for model in r.models.values())  # no hosted fallback
    paths = [path for path, _ in server.seen if re.match("/v1/", path)]
    assert paths == [*["/v1/chat/completions"] * 2, *["/v1/systemone"] * 2, *["/v1/chat/completions"] * 2]


# ---------------------------------------------------------------- two processes


def test_a_second_process_goes_on(isolated):
    run = "from pyptr import peter, fake, resume\nwork = lambda text: {'name': 'python', 'args': {'code': text}}\n"
    first = "x = 2\ns = peter('Double x', x, model=fake([work('y = x * 2'), 'It is in y.']))\nprint(s.id)"
    id = python(run + first)
    second = f"s = resume({id!r})\nprint(s.text)\ns('Again', model=fake([work('z = 1'), 'Done.']))\nprint(z, s.turns)"
    assert python(run + second).splitlines() == ["It is in y.", "1 2"]


def python(text):
    done = subprocess.run([sys.executable, "-c", text], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()
