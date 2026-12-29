"""`peter()` in a cell: a chat through the input box. Then a stop after the cell printed something of its own."""
import time
from lab import Lab
lab = Lab("chat.ipynb", ["%load_ext proto\nfrom proto.magics import chat, current, Session", "chat(script=['It has **4** rows.\\n', ('code', 'sum(range(5))'), 'The sum is 10.\\n'])",
                         "print('mine, keep it')\nSession().run('x', script=['slow words ' * 60], tokens_per_second=10)"])
box = lab.page.locator(".jp-Stdin-input").last; area = lambda n: lab.cell(n).locator(".jp-Cell-outputArea").inner_text()
lab.start(0); lab.wait(0); lab.start(1)
for text in ("how many rows?", "and the sum?"):
    box.wait_for(); time.sleep(1); box.fill(text); box.press("Enter"); time.sleep(2)
box.wait_for(); lab.shot("chat"); box.press("Enter"); lab.wait(1); print(area(1))
lab.start(2); lab.cell(2).locator(".jp-RenderedMarkdown").first.wait_for(); time.sleep(1); stop = lab.page.locator('[data-jp-item-name="interrupt"]').first
stop.click(); box.wait_for(); stop.click(); lab.wait(2); time.sleep(1); print(area(2)); lab.shot("chat_stop"); lab.close()
