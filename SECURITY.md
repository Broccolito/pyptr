# Security policy

## Supported versions

Security fixes go into the latest release. Please check that a problem is still there in the latest version before
you report it.

## Report a vulnerability

Report it privately through GitHub: open the
[Security tab](https://github.com/Broccolito/pyptr/security) of this repository and choose
**Report a vulnerability**. Please do not open a public issue, and leave real keys and data out of the report.

Or write to the maintainer, Wanjun Gu, at <wanjun.gu@ucsf.edu>.

Useful details are the pyptr and Python versions, the operating system, the permission mode, a short script that
shows the problem, and what an attacker would gain. `pyptr.fake()` lets a script reproduce the actions of a model
without a key.

## What counts

pyptr runs code that a model writes, in your Python process. Its permission check prevents accidents and is not
a sandbox. [Security and privacy](https://broccolito.github.io/pyptr/guide/security/) gives the exact rules and
lists what the check cannot see.

Please report:

- a way for model code to change its own permissions, settings, consent, trust or stored keys, unless the page above
  lists the case as a limit;
- an action that every mode should refuse or ask about and that runs without a question, unless the page above
  lists the case as a limit;
- a secret that pyptr sends to a provider or writes to a session file although it knows the value;
- files of a project you have not trusted that run code or loosen a setting;
- access to the MCP server or to an app from a web page, another computer or another user.

Code that gets around the check on purpose, for a case that the page already names as a limit, is not a
vulnerability. Ideas that make the check better are welcome as ordinary issues.
