import os, time
from kernel import Kernel, summary
os.chdir(os.environ["S"] + "/work")
k = Kernel()
print(k.run("%load_ext proto")[0]["content"]["status"])
open("scratch.csv", "w").write("x")
t = time.monotonic()
r, seen = k.run("%%peter\nHow does response depend on dose?", answers=["y"])
print(r["content"]["status"], r["content"].get("evalue"), round(time.monotonic() - t, 2), summary(seen), "deleted", not os.path.exists("scratch.csv"))
r, seen = k.run("%peter again please", stdin=False); print("no stdin:", r["content"]["status"], r["content"].get("evalue"), summary(seen))
for m in seen:
    if "Not deleted" in str(m["content"]): print(m["content"]["data"]["text/markdown"][:120]); break
# stop without stdin
sent = []
def stop(seen, t):
    if t > 1 and not sent: sent.append(1); k.manager.interrupt_kernel()
r, seen = k.run("%peter again please", stdin=False, during=stop); print("stop, no stdin:", r["content"]["status"], [m["content"]["data"]["text/markdown"] for m in seen if "stopped" in str(m["content"])])
# stop with stdin: pause, steer, go on
sent.clear()
r, seen = k.run("%peter again please", answers=["use the median", "n"], during=stop); print("stop, steer:", r["content"]["status"], [m["content"]["prompt"] for m in seen if m["msg_type"] == "input_request"])
print([m["content"]["data"]["text/markdown"][:80] for m in seen if "Taken into account" in str(m["content"])][:1])
print("last expr:", [ (m["msg_type"], str(m["content"])[:200]) for m in k.run("from proto import magics\nmagics.current")[1] if m["msg_type"] in ("display_data","execute_result")])
print(k.run("magics.current.record.path")[1][2]["content"]["data"])
k.close()
