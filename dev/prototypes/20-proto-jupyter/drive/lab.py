"""Drive a real JupyterLab in headless Chrome. The server is started by `lab.sh`."""

import json
import os
import time

import httpx
import nbformat
from playwright.sync_api import sync_playwright

PORT, TOKEN = int(os.environ.get("LAB_PORT", 18899)), "proto"
SHOTS, WORK = os.environ["S"] + "/shots/", os.environ["S"] + "/work/"


def api(method, path):
    return httpx.request(method, f"http://127.0.0.1:{PORT}/api/{path}", headers={"Authorization": f"token {TOKEN}"}, timeout=120)


def stop_kernels():
    for session in api("GET", "sessions").json():
        api("DELETE", f"sessions/{session['id']}")


class Lab:
    def __init__(self, name, cells, dark=False, height=1100, width=1100):
        book = nbformat.v4.new_notebook(cells=[nbformat.v4.new_code_cell(c) for c in cells] if isinstance(cells[0], str) else cells)
        book.metadata.kernelspec = {"display_name": "Python 3", "language": "python", "name": "python3"}
        nbformat.write(book, WORK + name)
        stop_kernels()
        self.open(name, dark, height, width)

    def open(self, name, dark=False, height=1100, width=1100):
        self.name = name
        self.play = sync_playwright().start()
        self.browser = self.play.chromium.launch(channel="chrome", headless=True)
        self.page = self.browser.new_page(viewport={"width": width, "height": height}, color_scheme="dark" if dark else "light")
        self.page.set_default_timeout(240_000)
        self.console = []
        self.page.on("console", lambda m: self.console.append(m.text) if m.type == "error" else None)
        self.page.goto(f"http://127.0.0.1:{PORT}/lab/tree/{name}?token={TOKEN}&reset")
        self.page.wait_for_selector(".jp-Notebook .jp-Cell")
        self.page.wait_for_selector('.jp-Notebook-ExecutionIndicator[data-status="idle"]', state="attached")
        time.sleep(4)  # a click before the kernel is connected is lost

    def cell(self, n):
        return self.page.locator(".jp-Notebook .jp-Cell").nth(n)

    def start(self, n):
        self.cell(n).locator(".jp-InputArea-editor").click()
        self.page.keyboard.press("Control+Enter")

    def prompt(self, n):
        return self.cell(n).locator(".jp-InputPrompt").first.inner_text()

    def wait(self, n, seconds=240):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            p = self.prompt(n)
            if p.strip("[]: ").isdigit():
                return p
            time.sleep(0.1)
        raise TimeoutError(self.prompt(n))

    def shot(self, name):
        self.page.screenshot(path=SHOTS + name + ".png")

    def save(self):
        self.page.keyboard.press("Escape")
        self.page.keyboard.press("Control+s")
        self.page.keyboard.press("Meta+s")
        time.sleep(3)
        return json.load(open(WORK + self.name))

    def close(self):
        self.browser.close()
        stop_kernels()
        self.play.stop()
