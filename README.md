# Context Protocol

[![selftest](https://github.com/Ron-warrior/Context-Protocol/actions/workflows/selftest.yml/badge.svg)](https://github.com/Ron-warrior/Context-Protocol/actions/workflows/selftest.yml) [![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

**What this is.** A token-spending protocol for coding agents and the engineers
who run them: a retrieval ladder, a standard-library Python CLI, and a Claude skill.
**Why it matters.** A small context that misses the answer is cheap, not efficient:
this protocol ranks files for the question, reads the block that answers it, and
measures whether the answer arrived. Evidence in [FINDINGS.md](FINDINGS.md), the
trace in [TRACE.md](TRACE.md), the numbers in [SCOREBOARD.md](SCOREBOARD.md).
Objective, in order: intelligence, then token efficiency subject to it, then speed.

Version: 3.5.1 — intelligence first, then tokens, then speed

## Quick start

**As a Claude skill (no install).** Copy [`SKILL.md`](SKILL.md) to
`.claude/skills/context-protocol/SKILL.md` (or `~/.claude/skills/context-protocol/`),
or paste this repository's URL into a chat. Mode 1 is the ladder; SKILL.md has four modes.

**As a Python tool.** Python 3.9+, standard library only, no dependencies.

```bash
pipx install git+https://github.com/Ron-warrior/Context-Protocol
ctx ask "how are errors handled"       # path defaults to .
ctx query . "auth refresh" --explain   # why each file ranked
ctx path User Store                    # files mentioning both
ctx map .                              # file map with line counts
ctx plan                               # the ladder as a checklist, no install
ctx selftest                           # 144 fixture checks; exit 0 means it works
```

More: `ctx bench . --queries 100` (recall, complete, tokens, ms), `--mix mixed` (half
identifier lookups, half comment/docstring questions searched as prose), `--sweep 1000,2000,4000`,
`--ablate`, `--queries eval/tasks.json --complete-floor 0.9`, `ctx next . --queries 100`
(misses to `file:line`). `ctx query`/`ctx ask` read `.ctxrc` (`budget=`, `expand=off`); `.gitignore` is honoured.

**Worked example.** Fixture corpus `eval/fixtures/ladder`, output trimmed:

```console
$ ctx ask "how many attempts does the retry helper make" eval/fixtures/ladder --budget 140
### service/retry.py:3-10 (body)
7: MAX_ATTEMPTS = 5
8: BACKOFF_BASE_S = 0.4
-- 2 chunks, ~120 tokens, 6 files, 2 ms
```

## The ladder

One rung at a time; never start below the rung you can justify.

0. **Frame.** One line: what would count as the answer.
1. **Map.** Cheap whole-corpus searches. Files, not contents.
2. **Rank.** Definition hit > usage hit; near > far; small > large. Never enter `node_modules`, `dist`, `build`, `Pods`, `vendor`, `.git`, lockfiles.
3. **Outline.** Declarations only, before reading a body.
4. **Scope.** One enclosing block at a time. A 40-line block holding the answer beats a 900-line file that also holds it; narrow the block if it will not fit.
5. **Write.** One function or section per write. Past ~120 lines you will not re-read it, and that is where the defects are.
6. **Verify.** (a) Read back — the last operation on the region you edited must be a read, usually the diff, not the whole file. (b) Sweep every caller of every symbol you changed. (c) Run it — reading a line does not execute it.
7. **Persist.** Write what you learned into the repo, not just the chat.

Nothing to rank yet? Rungs 0, 5, 6 and 7 apply; 1–4 need something to rank. Write the frame, the acceptance check and a `.ctxrc` first — `ctx plan` needs no files.

**Stop rules.** ~1,000 tokens of retrieval per question is the measured knee on two corpora; past it,
change the question or strategy, not the file count. Two misses mean change rung. Ambiguity is an answer: name the candidates and why you picked one.

## Hard rules

- **Never read blind, and never whole-file when a window will do** — no whole-file read before a map step says why that file; widen only after a narrow read missed.
- **Never trust a symbol you have not seen defined, and never change a signature without grepping all its callers** — find the definition, do not assume.
- **Rank declarative files.** HTML, CSS, XML and Gradle hold entry points and build rules. Their outlines and references are navigable too.
- **State what you did not verify, and show the command for every number.** Quote the command and its output, or say you have not measured it; recount from the printed list, never from memory.
- **No generated output** — edit the source that produces it.

## The loop

Within a chat, a rule that fails is rewritten here and governs the next action (the
failure is the evidence). Each version builds the next: `ctx next` turns misses into
named files and lines. Across chats, this file is preloaded, so a promoted rule reaches
work it was not derived from. A version bumps only when a trace justifies it (PROTOCOL.md).

## Tests

```bash
python3 ctx.py selftest                                  # 144 fixture checks, no install
python3 ctx.py bench eval/fixtures/ladder --queries eval/tasks.json --complete-floor 0.9
python3 eval/score.py --submission mine.json --baseline  # score what a model actually read
```

CI (`.github/workflows/selftest.yml`) runs the selftest, bench floors and every documented command on each push.

## Where things live

| File | What it is | Load it when |
| --- | --- | --- |
| `SKILL.md` | Agent entry point: four modes; Mode 1 needs no install | Starting in a chat |
| `ctx.py` | The CLI: map, query, ask, path, bench, next, plan, selftest | Running it |
| `FINDINGS.md`, `TRACE.md`, `SCOREBOARD.md` | Why rules exist, what each version measured, the numbers | Changing a rule |
| `PROTOCOL.md`, `CHANGELOG.md` | Long form (playbooks, budgets, memory schema); the three eras | Unfamiliar task |
| `eval/` | Task sets, scorer, graphify comparison, fixtures | Measuring questions |
