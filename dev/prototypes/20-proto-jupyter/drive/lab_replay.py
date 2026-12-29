"""Open the notebook that check_notebook.py recorded in JupyterLab, press Run All Cells, compare the text."""
import os, shutil, sys, time
from lab import Lab, WORK, stop_kernels
os.chdir(WORK); shutil.copy("recorded.ipynb", "replay.ipynb"); stop_kernels()
lab = Lab.__new__(Lab); lab.open("replay.ipynb", height=1500)
lab.shot("replay_before")
outputs = lambda: [c.locator(".jp-Cell-outputArea").inner_text().strip() for c in lab.page.locator(".jp-Notebook .jp-CodeCell").all()]
before = outputs()
lab.page.get_by_role("menuitem", name="Run", exact=True).click(); lab.page.get_by_text("Restart Kernel and Run All Cells").click()
lab.page.get_by_role("button", name="Confirm Kernel Restart").click()
# the recorded error is one line, a real run shows IPython's traceback: proof that the cells ran
lab.page.locator(".jp-CodeCell").nth(2).get_by_text("Traceback").wait_for()
prompts = lambda: [p.strip() for p in lab.page.locator(".jp-CodeCell .jp-InputPrompt").all_inner_texts()]
while not all(p.strip("[]: ").isdigit() for p in prompts()): time.sleep(0.3)
lab.page.wait_for_selector('.jp-Notebook-ExecutionIndicator[data-status="idle"]', state="attached")
print(prompts()); time.sleep(1); after = outputs(); print("same outputs:", [a == b for a, b in zip(before, after)]); lab.shot("replay_after"); lab.close()
