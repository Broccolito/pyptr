---
title: "Results and inspection"
description: "Decision values, descriptions, risk, and the errors pyptr raises."
---

# Results and inspection

Decision values, descriptions, risk, and the errors pyptr raises.

- `Decision`: One typed answer: a yes or no, a choice or a score, with its probability.
- `Decisions`: One answer per input, in order.
- `NoAnswer`: A decision the model did not give.
- `prob`: The probabilities of typed answers.
- `describe`: The description of an object that a model receives.
- `risk`: Classify the risk of Python code without running it.
- `prompt`: Show what a call would send, without sending it.
- `redact`: Replace known secrets in a text.
- `PyptrError`: Base of every error pyptr raises.
- `ConfigError`: A setting, argument or file is wrong.
- `SetupError`: No usable model: a key, a login or consent is missing.
- `ProviderError`: The model call failed.
- `PermissionDenied`: An action needed approval and did not get it.
- `NobodyToAsk`: An approval or answer was needed and nobody can give it in this run.
- `BudgetExceeded`: The run reached its budget.
- `MaxTurns`: The run reached its maximum number of model requests.
- `ReplayError`: A recording is missing, stale or does not match the call.
- `NoAnswerError`: A missing decision was used as an answer.
- `McpError`: An MCP server failed or refused.
- `Denied`: Raised inside agent code when an operation is refused.
- `Cancelled`: Raised inside agent code when the run is stopped or a call times out.
