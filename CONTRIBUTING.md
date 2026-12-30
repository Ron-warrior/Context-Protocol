# Contributing

Thanks for taking a look. Issues and pull requests are welcome.

## Ground rules

- **Standard library only.** `ctx.py` has no dependencies and must keep running
  on Python 3.9+ without installing anything.
- **Every number carries its command.** Quote the command and its output, or say
  you have not measured it. Do not add a claim to `SCOREBOARD.md` or `TRACE.md`
  without the run behind it.
- **One change per pull request.** Keep the diff to the feature or fix and the
  docs that describe it.

## Before opening a pull request

```sh
python3 ctx.py selftest
```

`selftest` must exit 0. If you changed ranking, budgeting or output, add or
adjust a case under `eval/`, run
`python3 ctx.py bench eval/fixtures/ladder --queries eval/tasks.json --complete-floor 0.9`,
and note the before/after numbers in the description.

## Style

- Match the existing code in `ctx.py`: small functions, no third-party imports,
  short comments that explain why rather than what.
- Markdown docs wrap near 80 columns and use plain ASCII punctuation.
