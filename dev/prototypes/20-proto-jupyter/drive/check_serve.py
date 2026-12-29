"""Served calls in a real kernel: idle, busy, awaiting, timeout, stop button, steering."""
import statistics, threading, time, urllib.error
from client import rpc, tool
from kernel import Kernel
k = Kernel()
r, seen = k.run("from proto import server\ns = server.demo(get_ipython().user_ns)\n(s.url, s.token)")
url, token = eval([m for m in seen if m["msg_type"] == "execute_result"][0]["content"]["data"]["text/plain"])
print(rpc(url, token, "initialize")["result"]["serverInfo"], [t["name"] for t in rpc(url, token, "tools/list")["result"]["tools"]])
for label, args in (("bad token", {"token": "x"}), ("web page", {"token": token, "origin": "https://evil.example"})):
    try: rpc(url, method="tools/list", **args); print(label, "ACCEPTED")
    except urllib.error.HTTPError as e: print(label, e.code)
print("idle:", tool(url, token, "python", code="x = 41"), tool(url, token, "python", code="x + 1"))
print("idle, median of 50:", statistics.median(tool(url, token, "python", code="x")[1] for _ in range(50)), "ms")
print("the user's next cell sees it:", k.run("x")[1][2]["content"]["data"])

def later(delay, *args, out=[], **kw):
    def go(): time.sleep(delay); out.append((args[0], *tool(url, token, *args, **kw)))
    t = threading.Thread(target=go); t.start(); return t, out
t, out = later(0.5, "python", code="busy_ran = True"); s, _ = later(0.6, "status"); u, _ = later(0.7, "steer", text="use the median")
k.run("import time\nfor i in range(80): time.sleep(0.1)"); [w.join() for w in (t, s, u)]; print("busy 8 s cell:", out)
print("abandoned call ran later:", k.run("'busy_ran' in globals()")[1][2]["content"]["data"], k.run("s.inbox")[1][2]["content"]["data"])
out.clear(); t, _ = later(0.5, "python", code="x"); k.run("time.sleep(2)"); t.join(); print("cell that ends in time:", out)
out.clear(); t, _ = later(0.5, "python", code="x"); k.run("import asyncio\nawait asyncio.sleep(3)"); t.join(); print("cell that awaits:", out)
print("own limit:", tool(url, token, "python", code="__import__('time').sleep(30)", timeout=1))
out.clear(); t, _ = later(0, "python", code="__import__('time').sleep(30)"); time.sleep(1); k.manager.interrupt_kernel(); t.join(); print("stop button while serving:", out)
out.clear(); t, _ = later(0, "python", code="time.sleep(2)"); time.sleep(0.5); t0 = time.monotonic(); k.run("1"); print(f"a cell during a served call waited {time.monotonic() - t0:.1f}s"); t.join()
print("asyncio.run in served code:", tool(url, token, "python", code="asyncio.run(asyncio.sleep(0))"))
tool(url, token, "python", code="print('from the client')"); time.sleep(0.5); k.run("1"); print("prints went to:", [(m["msg_type"], m["content"].get("text"), m["parent_header"].get("msg_id", "")[-6:]) for m in k.log if m["msg_type"] == "stream"])
k.close()
