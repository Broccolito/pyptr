"""Kernel level: what one run sends, with and without a person, and what the stop button does."""
import os, time
from kernel import Kernel, summary
os.chdir(os.environ["S"] + "/work")
k = Kernel()
markdown = lambda seen, word: [m["content"]["data"]["text/markdown"][:90] for m in seen if word in m["content"].get("data", {}).get("text/markdown", "")]
print(k.run("%load_ext proto")[0]["content"]["status"])
for answer in (["y"], None):
    open("scratch.csv", "w").write("x"); t = time.monotonic()
    r, seen = k.run("%%peter\nHow does response depend on dose?", answers=answer or [], stdin=bool(answer))
    print("answer", answer, r["content"]["status"], r["content"].get("evalue"), f"{time.monotonic() - t:.1f}s", summary(seen), "deleted:", not os.path.exists("scratch.csv"), markdown(seen, "Not deleted")[:1])
def stop_once(done=[]):
    def act(seen, t):
        if len(done) < act.times and any(m["msg_type"] == "display_data" for m in seen): done.append(1); time.sleep(0.3); k.manager.interrupt_kernel()
    act.times = len(done) + 1
    return act
slow = "%%peter tokens_per_second=20, script=['one two three four five six seven eight nine ten ' * 4, 'Second part.']\nx"
r, seen = k.run(slow, stdin=False, during=stop_once()); print("stop, nobody there:", r["content"]["status"], r["content"].get("ename"), r["content"].get("traceback"))
r, seen = k.run(slow, answers=["use the median"], during=stop_once()); print("stop, steer:", r["content"]["status"], markdown(seen, "Taken into account"))
r, seen = k.run("%%peter tokens_per_second=2000, script=[t for i in range(60) for t in (f'text {i}', ('code', str(i)))]\nmany blocks"); print("60 texts and 60 calls:", summary(seen))
r, seen = k.run("from proto import magics; magics.current\n0"); r, seen = k.run("magics.current"); print("session in another cell:", [m["msg_type"] for m in seen])
r, seen = k.run("magics.current.run('x', script=['hello'])"); print("session as last line of its own cell:", [m["msg_type"] for m in seen])
k.close()
