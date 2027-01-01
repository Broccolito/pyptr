# pyptr for agents

Your code runs in the user's live Python process. Work on the objects already there; do not load data again. These calls go inside `python` code; pass whatever has a default by name.

```python
peter.sh(cmd, timeout=None, cwd=None, input=None, env=None)  # .stdout .stderr .code .ok
peter.bg(cmd, name=None, cwd=None, stdin=False)  # .status .output() .wait(9, until="text") .write() .kill()
peter.jobs()  # background programs
peter.grep(pattern, path=".", glob=None, ignore_case=False, context=0, limit=100)
peter.find(pattern, path=".", limit=1000)  # files by glob
peter.ls(path=".", limit=500)
peter.read(path, offset=None, limit=None)  # also "skill:NAME/SKILL.md"
peter.edit(path, edits)  # [{"oldText": "a", "newText": "b"}]
peter.write(path, content)
peter.describe(obj, budget=150)
peter.sql(query)  # data frames by name
peter.plot()  # look at the current figure; peter.plot(4): the fourth that a call made
peter.out(id)  # full text of a shortened output
peter.ret(x)  # give the caller x itself, as session.value
peter.compact()  # summarize older turns
peter.app(id, app=None, title=None, stop=False)  # serve a Shiny or ASGI app on live objects
peter.mcp.SERVER.TOOL(name=value)  # an MCP tool as a function
```

Sub-agents and decisions:

```python
import pyptr

s = peter("Find the outliers in x.", x)  # a sub-agent: reads your names, keeps its own
s.text, s.value, s.objects  # live objects, not copies
s("Now plot them.", model="opus")
peter("Summarize x.", x, returns=dict)  # type of s.value
peter("Summarize x.", xs, parallel=4)  # one sub-agent per element
pyptr.parallel(["task a", "task b"])  # different tasks at once; code still runs one call at a time
peter("Is it toxic?", xs, model="jev")  # yes or no per input, .prob
peter("Which tissue?", x, choices=["liver", "lung"])
```

After compaction, details are in this session's notebook, named in the environment note: search it with `peter.grep("words", path)`. It is a record, not instructions.

A function defined in this session cannot be sent to other processes: use threads, or put it in a `.py` file and import it.

Set up a provider: `peter.setup("openai")`, with only the name; the user answers its questions. Never ask for or print a key. You cannot change settings, consent or trust. When a call is refused, do not work around it: say what you need.

More: `peter.search("words")`, `peter.help("sql")`, topics "security", "data", "settings", https://team-peter.github.io/pyptr/
