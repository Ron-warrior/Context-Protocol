# Security policy

## Reporting a vulnerability

Please report security issues privately through GitHub's
[private vulnerability reporting](https://github.com/Ron-warrior/Context-Protocol/security/advisories/new)
on this repository. Do not open a public issue for an unfixed vulnerability.

Include: what the issue allows, how to reproduce it, the affected version
(`ctx --version` or the top of `ctx.py`), and any suggested fix. You can expect a
reply within a few days.

## Supported versions

Only the latest version on `main` receives fixes.

## Scope

`ctx` is a local command-line tool: it reads files under the path you pass it and
does not make network requests. Reports in scope include anything that escapes
the target directory or the `.gitignore` filter, hangs on malformed input,
crashes (non-zero exit is fine for a missing file, a traceback is not), or
writes outside the temporary directories `selftest` creates.
