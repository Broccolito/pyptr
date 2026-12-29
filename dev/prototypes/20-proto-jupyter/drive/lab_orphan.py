"""A dead input box must not answer a later approval. And where uncaptured prints of a served call end up."""
import time
from client import tool
from lab import Lab, WORK
open(WORK + "scratch.csv", "w").write("x")
lab = Lab("orphan.ipynb", ["%load_ext proto", "input('old question')", "%%peter script=[('ask', 'import os\\nos.remove(\"scratch.csv\")', 'Delete scratch.csv?')]\nx",
                           "from proto import server; s = server.demo(globals()); print(s.url, s.token)", "'last cell'"])
boxes = lab.page.locator(".jp-Stdin-input"); lab.start(0); lab.wait(0)
lab.start(1); boxes.first.wait_for(); lab.page.locator('[data-jp-item-name="interrupt"]').first.click(); lab.wait(1); print("dead boxes:", boxes.count())
lab.start(2); lab.cell(2).locator(".jp-Stdin-input").wait_for()
old = lab.cell(1).locator(".jp-Stdin-input"); old.fill("y"); old.press("Enter"); time.sleep(2); print("after y in the dead box the question is", "still open" if lab.cell(2).locator(".jp-Stdin-input").count() else "ANSWERED"); lab.shot("orphan")
new = lab.cell(2).locator(".jp-Stdin-input"); new.fill("n"); new.press("Enter"); lab.wait(2); time.sleep(1); print(lab.cell(2).locator(".jp-Cell-outputArea").inner_text())
lab.start(3); lab.wait(3); url, token = lab.cell(3).locator(".jp-Cell-outputArea").inner_text().split(); lab.start(4); lab.wait(4)
print(tool(url, token, "python", code="print('printed by the client')")); time.sleep(1.5); print("last cell shows:", repr(lab.cell(4).locator(".jp-Cell-outputArea").inner_text())); lab.close()
