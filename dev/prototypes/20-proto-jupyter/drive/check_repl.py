"""Served calls in a terminal: check_repl.py <command...>. The prompt, a half-typed line, a busy session, Ctrl-C."""
import os, re, statistics, sys, threading, time
import pexpect
from client import tool
note = os.environ["S"] + "/work/url.txt"
os.path.exists(note) and os.remove(note)
p = pexpect.spawn(sys.argv[1], sys.argv[2:], encoding="utf-8", dimensions=(30, 120), timeout=120, env={**os.environ, "TERM": "xterm-256color"})
buffer = []
def reader():  # a full pty buffer blocks the child
    while p.isalive():
        try: buffer.append(p.read_nonblocking(100000, 0.2))
        except pexpect.TIMEOUT: pass
        except pexpect.EOF: return
threading.Thread(target=reader, daemon=True).start()
def send(text): p.send(text); time.sleep(0.1); p.send("\r")
def shown(seconds=0.6):
    time.sleep(seconds); out = "".join(buffer); buffer.clear()
    return re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b[=>]|\r|\x1b\]\d+;[^\x07]*\x07", "", out)
time.sleep(8)
send("from proto import server; s = server.demo(globals()); _ = open(%r, 'w').write(s.url + ' ' + s.token)" % note)
end = time.time() + 60
while not (os.path.exists(note) and os.path.getsize(note)) and time.time() < end: time.sleep(0.1)
if not os.path.exists(note): sys.exit("did not start: " + shown())
url, token = open(note).read().split(); shown()
print("  idle:", tool(url, token, "python", code="x = 41"), tool(url, token, "python", code="x + 1"))
print("  idle, median of 20:", statistics.median(tool(url, token, "python", code="x")[1] for _ in range(20)), "ms")
p.send("y = x + "); shown(0.5); print("  half-typed line:", tool(url, token, "python", code="x += 1")[0]); send("100"); shown(); send("print('Y', y)"); print("  the line survived:", re.findall(r"Y (\d+)", shown()))
send("import time; time.sleep(7)"); time.sleep(0.5); print("  busy:", tool(url, token, "python", code="x = 0"), tool(url, token, "status")); shown(3); send("print('X', x)"); print("  not run later:", re.findall(r"X (\d+)", shown()))
print("  own limit:", tool(url, token, "python", code="__import__('time').sleep(20)", timeout=1)); shown()
print("  print from the client:", tool(url, token, "python", code="print('hello from the client')")); print("  screen:", repr(shown()[-160:]))
print("  async:", tool(url, token, "python", code="__import__('asyncio').run(__import__('asyncio').sleep(0, 'slept'))")); shown()
p.sendintr(); shown(); send("print('still', 'here')"); print("  after Ctrl-C:", "still here" in shown())
p.close(force=True)
