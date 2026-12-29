Run Python code in the user's live Python process. Objects persist between calls and belong to the user. Returns printed output, the last expression's value, warnings, errors with a traceback, the names that changed, and figures as images. Top-level await works. Execution stops at the first error. Long output keeps its first 40% and last 60% and names a peter.out(id) handle for the rest. To find pyptr's own functions, or to set up MCP servers, skills or settings, call peter.search("words") and peter.help("name") in the code.

```json
{
  "type": "object",
  "required": ["code"],
  "properties": {
    "code": {"type": "string", "description": "Python code to run. May contain several statements. Say why in a one-line comment where a step is a choice: the comment is kept with the code."},
    "record": {"type": "boolean", "description": "Record this code in the session's notebook (default true). Use false for throwaway inspection."},
    "timeout": {"type": "number", "description": "Seconds after which the code is stopped."}
  }
}
```
