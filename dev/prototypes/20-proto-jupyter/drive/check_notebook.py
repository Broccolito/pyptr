"""The recorded notebook: valid, identical to what nbformat writes, cheap to append, runs again."""
import base64, glob, json, os, sys, time
import nbformat
from nbclient import NotebookClient
sys.path.insert(0, os.environ["P"])
from proto.notebook import Notebook
os.chdir(os.environ["S"] + "/work")
for old in glob.glob("*.ipynb") + glob.glob("*.csv"): os.remove(old)

from kernel import Kernel
k = Kernel(); open("scratch.csv", "w").write("x")
k.run("%load_ext proto"); k.run("%%peter\nHow does response depend on dose?", answers=["n"])
path = eval(k.run("from proto import magics; magics.current.record.path")[1][2]["content"]["data"]["text/plain"]); k.close()
raw = open(path, encoding="utf-8").read(); open("recorded.ipynb", "w", encoding="utf-8").write(raw); nb = nbformat.reads(raw, 4); nbformat.validate(nb)
print(path, "valid;", len(raw), "bytes; identical to nbformat's own writing:", raw == nbformat.writes(nb) + "\n")
print([(c.cell_type, c.metadata.pyptr.kind, c.metadata.get("tags"), [o.output_type for o in c.get("outputs", [])]) for c in nb.cells])

t = time.monotonic(); again = NotebookClient(nbformat.reads(raw, 4), timeout=600, kernel_name="python3").execute()
print(f"nbclient ran it again in {time.monotonic() - t:.1f}s")
def text(c): return [("".join(o.get("text", "")) or o.get("evalue") or "".join(o["data"].get("text/plain", ""))) for o in c.get("outputs", [])]
print("same text outputs:", [text(a) == text(b) for a, b in zip(nb.cells, again.cells) if a.cell_type == "code"])
print([text(c) for c in again.cells if c.cell_type == "code"])

png = base64.b64encode(os.urandom(75_000)).decode()
image = [{"output_type": "display_data", "metadata": {}, "data": {"image/png": png}}]
os.path.exists("big.ipynb") and os.remove("big.ipynb")
big = Notebook("big.ipynb", {}); fast = []
for i in range(300):
    t = time.perf_counter(); big.code(f"x = {i}", image); fast.append(time.perf_counter() - t)
print(f"append: {os.path.getsize('big.ipynb') / 1e6:.0f} MB, median {sorted(fast)[150] * 1000:.2f} ms, first {fast[0]*1000:.2f}, last {fast[-1] * 1000:.2f} ms")
nbformat.validate(nbformat.read("big.ipynb", 4))
for cells in (20, 100, 300):
    book = json.load(open("big.ipynb")); book["cells"] = book["cells"][:cells]; json.dump(book, open("part.ipynb", "w"), indent=1)
    times = []
    for i in range(5):
        t = time.perf_counter(); book = json.load(open("part.ipynb")); open("part.tmp", "w").write(json.dumps(book, indent=1, sort_keys=True, ensure_ascii=False)); os.replace("part.tmp", "part.ipynb"); times.append(time.perf_counter() - t)
    print(f"read, add, rewrite all: {cells} cells, {os.path.getsize('part.ipynb') / 1e6:.1f} MB, best {min(times) * 1000:.0f} ms")
# an editor saved it meanwhile (other metadata): the next cell goes into its version
book = nbformat.read(path, 4); book.metadata["language_info"]["version"] = "3.13"; book.cells[1].source = "edited by hand"; nbformat.write(book, path)
n = Notebook.__new__(Notebook); n.path, n.count = path, 9; n.tail = big.tail; n.markdown("added later"); n.code("1+1")
book = nbformat.read(path, 4); nbformat.validate(book); print("after an outside save:", book.cells[1].source, "|", book.cells[-2].source, "|", book.cells[-1].source)
