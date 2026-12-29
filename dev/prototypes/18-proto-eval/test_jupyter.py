"""The evaluator inside a real ipykernel, driven as a notebook front end drives it."""

import os
import time

import pytest

pytest.importorskip("ipykernel")
from jupyter_client.manager import start_new_kernel

HERE = os.path.dirname(os.path.abspath(__file__))


@pytest.fixture(scope="module")
def kernel():
    km, kc = start_new_kernel(kernel_name="python3")
    cell(
        kc,
        f"import sys, os, asyncio, time; sys.path.insert(0, {HERE!r})\nfrom evaluate import evaluate, Evaluation\n"
        "def show(r): print('|'.join([r.status] + [''.join(o.get('text', [])) or str(sorted(o['data'])) + o['data']['text/plain'] if o['output_type'] != 'error' else ''.join(o['traceback'])[-300:] for o in r.outputs]))",
    )
    yield km, kc
    kc.stop_channels()
    km.shutdown_kernel(now=True)


def read(kc, msg_id, timeout=30):
    out = []
    while True:
        m = kc.get_iopub_msg(timeout=timeout)
        if m["parent_header"].get("msg_id") != msg_id:
            continue
        kind, c = m["msg_type"], m["content"]
        if kind == "stream":
            out.append((c["name"], c["text"]))
        if kind in ("display_data", "execute_result"):
            out.append((kind, c["data"]["text/plain"]))
        if kind == "error":
            out.append(("error", c["ename"] + ": " + c["evalue"]))
        if kind == "status" and c["execution_state"] == "idle":
            return out


def cell(kc, code):
    return read(kc, kc.execute(code))


def agent(kc, code, options=""):
    out = cell(kc, f"r = evaluate({code!r}, globals(){options}); show(r)")
    assert {name for name, _ in out} == {"stdout"}, out
    return "".join(t for _, t in out).replace("\r", "").rstrip("\n")  # the kernel may send one print in parts


def test_plain_and_namespace(kernel):
    _, kc = kernel
    cell(kc, "x = 20")
    assert agent(kc, "y = x + 1\nprint('p')\ny") == "ok|p\n|['text/plain']21"
    assert cell(kc, "y")[0] == ("execute_result", "21")


def test_magics_and_shell(kernel):
    _, kc = kernel
    assert agent(kc, "!echo hello") == "ok|hello"
    assert agent(kc, "word = 'a b'\n!echo {word}; exit 3\n_exit_code") == "ok|a b\n|['text/plain']3"
    assert agent(kc, "files = !echo one; echo two\nlist(files)") == "ok|['text/plain']['one', 'two']"
    assert agent(kc, "%pwd").startswith("ok|['text/plain']'/")
    assert "Wall time" in agent(kc, "%time _z = 1")
    assert agent(kc, "%%bash\necho from bash").startswith("ok|from bash")
    assert "UsageError" in agent(kc, "%nosuchmagic") or "not found" in agent(kc, "%nosuchmagic")


def test_quit_does_not_end_the_kernel(kernel):
    _, kc = kernel
    for code in ("quit()", "exit", "exit()", "import sys; sys.exit()"):
        assert agent(kc, code).startswith(("error", "ok|['text/plain']<IPython.core.autocall")), code
    assert cell(kc, "1") == [("execute_result", "1")]


def test_display(kernel):
    _, kc = kernel
    assert (
        agent(kc, "from IPython.display import HTML, Markdown\ndisplay(HTML('<b>x</b>'))\nMarkdown('**m**')")
        == "ok|['text/html', 'text/plain']<IPython.core.display.HTML object>|['text/markdown', 'text/plain']<IPython.core.display.Markdown object>"
    )


def test_figures(kernel):
    _, kc = kernel
    pytest.importorskip("matplotlib")
    out = agent(kc, "import matplotlib.pyplot as plt\nplt.plot([1,2])\nplt.show()\nplt.plot([3,4]);")
    assert out.count("'image/png'") == 2
    assert cell(kc, "plt.plot([1, 2]);")[0][0] == "display_data"  # the user's inline figures still work


def test_await(kernel):
    _, kc = kernel
    cell(kc, "ev = asyncio.Event(); w = asyncio.create_task(ev.wait())")
    assert (
        agent(
            kc,
            "asyncio.create_task(asyncio.sleep(0, 5))\nawait asyncio.gather(asyncio.sleep(0, 1), asyncio.sleep(0, 2))",
        )
        == "ok|['text/plain'][1, 2]"
    )
    assert "peter.aio" in agent(kc, "await ev.wait()")
    out = cell(
        kc,
        "asyncio.get_running_loop().call_later(.05, ev.set)\n"
        "show(await asyncio.to_thread(evaluate, 'await ev.wait()', globals(), loop=asyncio.get_running_loop()))",
    )
    assert out == [("stdout", "ok|['text/plain']True\n")]
    assert cell(kc, "await asyncio.sleep(.01, 'still fine')")[0][1] == "'still fine'"


def test_next_cell_waits(kernel):
    _, kc = kernel
    first = kc.execute(
        "log = []; evaluate('log.append(1)\\nawait asyncio.sleep(.5)\\nlog.append(2)', globals()); log.append(3)"
    )
    second = kc.execute("log.append(4); log")
    read(kc, first)
    assert read(kc, second) == [("execute_result", "[1, 2, 3, 4]")]


def test_timeout_and_interrupt(kernel):
    km, kc = kernel
    for code in ("time.sleep(20)", "while True: pass", "await asyncio.sleep(20)"):
        assert agent(kc, code, ", timeout=.2") == "timeout", code
        msg = kc.execute(f"show(evaluate({code!r}, globals()))")
        time.sleep(0.5)
        km.interrupt_kernel()
        assert read(kc, msg) == [("stdout", "interrupt\n")], code
    assert cell(kc, "await asyncio.sleep(.01, 1)")[0][1] == "1"


def test_background_thread_and_the_user(kernel):
    _, kc = kernel
    cell(
        kc,
        "import threading; res = []\nt = threading.Thread(target=lambda: res.append(evaluate('for i in range(20): print(i); time.sleep(.01)\\n!echo done', dict(globals())))); t.start()",
    )
    assert "".join(t for _, t in cell(kc, "for i in range(5): print('user'); time.sleep(.01)")) == "user\n" * 5
    out = cell(kc, "t.join(); show(res[0])")
    assert out[-1][1].replace("\r", "") == "ok|" + "".join(f"{i}\n" for i in range(20)) + "done\n\n", out
