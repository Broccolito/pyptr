"""Steer from JupyterLab's subshell console while the cell runs. The console must be open before the run starts."""
import time
from lab import Lab
lab = Lab("subshell.ipynb", ["%load_ext proto", "%%peter tokens_per_second=12, script=['one two three four five six seven eight nine ten ' * 20, 'Second part.\\n']\nlong"], width=1500)
lab.start(0); lab.wait(0)
lab.cell(1).locator(".jp-InputArea").click(button="right"); lab.page.get_by_text("New Subshell Console for Notebook").click()
edit = lab.page.locator(".jp-CodeConsole-input .cm-content"); edit.wait_for(); time.sleep(5)
lab.start(1); lab.cell(1).locator(".jp-OutputArea-output").first.wait_for()
edit.click(); lab.page.keyboard.type("%peter use the median"); lab.page.keyboard.press("Shift+Enter"); t = time.monotonic()
try:
    lab.page.locator(".jp-CodeConsole-content").get_by_text("steer>").first.wait_for(timeout=60000)
    print(f"accepted in {time.monotonic() - t:.1f}s while the cell shows", lab.prompt(1))
finally:
    lab.shot("subshell")
lab.wait(1); time.sleep(1); print(repr(lab.cell(1).locator(".jp-Cell-outputArea").inner_text()[-110:])); lab.shot("subshell_done"); lab.close()
