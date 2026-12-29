"""The stop button in JupyterLab: pause and steer, stop twice, stop during a question."""
import json, time
from lab import Lab, WORK
open(WORK + "scratch.csv", "w").write("x")
long = "tokens_per_second=15, script=['one two three four five six seven eight nine ten ' * 6, 'Second part.\\n']"
lab = Lab("stop.ipynb", ["%load_ext proto", f"%%peter {long}\nfirst", "'the next cell ran'", f"%%peter {long}\nsecond", "'and this one'",
          "%%peter script=[('ask', 'import os\\nos.remove(\"scratch.csv\")', 'Delete scratch.csv?')]\nthird", "'after the third'",
          "%%peter script=[('code', 'import time\\nfor i in range(100): time.sleep(0.1)\\ni'), 'done.']\nfourth"])
stop = lambda: lab.page.locator('[data-command="notebook:interrupt-kernel"], [data-jp-item-name="interrupt"] button, [data-jp-item-name="interrupt"]').first.click()
box = lab.page.locator(".jp-Stdin-input").last
text = lambda n: lab.cell(n).locator(".jp-Cell-outputArea").inner_text()
lab.start(0); lab.wait(0)
lab.start(1); lab.start(2); lab.cell(1).locator(".jp-OutputArea-output").first.wait_for(); time.sleep(0.7)
stop(); box.wait_for(); lab.shot("stop_pause"); frozen = text(1); time.sleep(1); print("paused, no new text:", frozen == text(1))
box.fill("use the median"); box.press("Enter"); print(lab.wait(1), lab.wait(2)); print("1:", text(1)[-160:]); lab.shot("stop_steered")
print("queued cell after a steered run:", text(2))
lab.start(3); lab.start(4); lab.cell(3).locator(".jp-OutputArea-output").first.wait_for(); time.sleep(0.7)
stop(); box.wait_for(); stop(); print(lab.wait(3)); time.sleep(1); print("boxes left:", lab.page.locator(".jp-Stdin-input").count(), "| 3:", text(3)[-60:])
print("queued cell after stop twice:", repr(lab.prompt(4)), text(4)); lab.shot("stop_twice")
lab.start(5); box.wait_for(); stop(); lab.wait(5); time.sleep(1); print("boxes left:", lab.page.locator(".jp-Stdin-input").count(), "| 5:", text(5)); lab.start(6); lab.wait(6); print("6:", text(6)); lab.shot("stop_ask")
lab.start(7); lab.cell(7).locator(".jp-OutputArea-output").first.wait_for(); time.sleep(1.5)
stop(); box.wait_for(); box.fill("tell me the last i"); box.press("Enter"); print(lab.wait(7)); print("7:", text(7)); lab.shot("stop_code")
print(lab.console[:5]); lab.close()
