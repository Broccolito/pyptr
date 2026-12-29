Ask the user one to four questions and wait for the answers, when a decision changes the result and cannot be inferred. The user may always type their own answer. Not for permission to run code: the harness asks for that itself. The answers are visible to you, so never ask for a key or password: peter.setup("<provider>") in python lets the user enter one unseen.

```json
{
  "type": "object",
  "required": ["questions"],
  "properties": {
    "questions": {
      "type": "array",
      "minItems": 1,
      "maxItems": 4,
      "items": {
        "type": "object",
        "required": ["question"],
        "properties": {
          "question": {"type": "string"},
          "options": {"type": "array", "minItems": 2, "maxItems": 9, "items": {"type": "string"}, "description": "Answers to choose from. Leave out for a free answer."},
          "multi": {"type": "boolean", "description": "Several options may be chosen (default false)."}
        }
      }
    }
  }
}
```
