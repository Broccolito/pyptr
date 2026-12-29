"""One %%peter run in JupyterLab: streaming, approval box, folds, final file."""
import json, sys, time
from lab import Lab, WORK
dark = "dark" in sys.argv
tag = "dark" if dark else "light"
open(WORK + "scratch.csv", "w").write("x")
lab = Lab(f"run_{tag}.ipynb", ["%load_ext proto", "%%peter\nHow does response depend on dose?", "1 + 1"], dark)
if dark:
    lab.page.evaluate("() => document.body.dataset.jpThemeLight")
    lab.page.get_by_role("menuitem", name="Settings").click(); lab.page.get_by_text("Theme", exact=True).hover(); lab.page.get_by_text("JupyterLab Dark", exact=True).click(); time.sleep(2)
lab.start(0); print(lab.wait(0))
lab.start(1)
for i in range(3):
    time.sleep(0.8); lab.shot(f"{tag}_stream{i}")
box = lab.page.locator(".jp-Stdin-input")
box.wait_for(); lab.shot(f"{tag}_ask")
# open a fold while the run goes on
lab.cell(1).locator("summary").first.click()
box.fill("y"); box.press("Enter")
print(lab.wait(1))
print("fold still open after more output:", lab.cell(1).locator("details").first.evaluate("d => d.open"))
time.sleep(1); lab.shot(f"{tag}_done")
print("html of first block", lab.cell(1).locator(".jp-OutputArea-output").nth(1).inner_html()[:700])
nb = lab.save(); c = nb["cells"][1]
print("outputs", len(c["outputs"]), "bytes", len(json.dumps(c)), [(o["output_type"], sorted(o.get("data", {})) or o.get("name"), len(json.dumps(o))) for o in c["outputs"]])
print("stdin output:", [o for o in c["outputs"] if o["output_type"] == "stream"])
print("console errors", lab.console[:5])
lab.close()
