---
name: jp-workers
description: Use when the user asks to start, watch, message or close worker agents in other terminal panes, or to run tasks in parallel panes. Also use for "register <tool>" and to repair a terminal or agent entry.
---

# Workers

## Overview

One script, `scripts/workers.py`, owns a registry of terminals and agents. It starts a worker agent in a new pane, reports its state, reads its reply and closes the pane. The skill names no terminal tool. Each terminal is a registry entry that an agent writes and tests.

Run every command as `python3 <skill-dir>/scripts/workers.py <subcommand>`. Each subcommand prints one JSON object. A failure prints `{"error": {"code": ..., "message": ..., "uncertain": false}}`. If a pane can exist for the request, `uncertain` is true.

| Exit code | Meaning |
| --- | --- |
| 0 | Success |
| 1 | Failure |
| 2 | Invalid input, an unknown worker or a used key |
| 3 | No registered terminal matches this session |
| 4 | Uncertain launch |
| 5 | The terminal entry has no such verb |

## When to Use

- The operator wants tasks to run in parallel, with one worker agent in each pane.
- A session-start line says that this session runs in a registered terminal.
- The operator says "register <tool>", or `check` reports drift. Follow `references/registering.md`.
- When NOT to use: one short task that you can do yourself in this session.

## Lead procedure

1. Run `detect`. If `terminal` is `null`, follow "First use" below. If it is still `null`, use the fallback.
2. Write each brief to a file. The brief names the goal, the scope, the bar and the report format. The report starts with `task: <id>` and one of `PASS`, `ISSUES` or `BLOCKED`.
3. Start one worker for each task. Use a key that is new for each launch, such as `<project>/<task>/<attempt>`.

   ```bash
   python3 <skill-dir>/scripts/workers.py spawn --key atlas/t3/1 --cwd <folder> \
     --agent claude --prompt-file <brief> [--model <model>] [--project atlas --task t3]
   ```

   A raw command goes after `--` in place of `--agent` and `--prompt-file`. The reply is `{"worker": <worker id>, "id": <pane id>, "terminal": <name>, "record": {...}}`. Keep the worker id. To start the worker next to a pane, add `--near <pane id>`.
4. Run `wait` as a background command. In Claude Code, set `run_in_background: true`. With no worker ids, it watches every live worker. Add `--project P` to watch one project. If a worker reaches a state that `wait` has not reported yet, the command ends.
5. Act on the state of each worker in `ready`.

   | State | Action |
   | --- | --- |
   | `idle` | Run `collect <id>` and read the report. Then run `send <id> --text <follow-up>`, or run `close <id>`. |
   | `blocked`, `stuck` | Tell the operator which pane needs attention. Keep the pane open. |
   | `error`, `exited` | Run `collect` or `capture`, and tell the operator. Keep the pane open. |
   | `timed_out` is true | Run `wait` again. |
   | `no_live_workers` is true | No worker runs. Stop waiting. |

6. Run `wait` again. It reports each worker once for each new state or finished turn. A `send` makes the next finished turn report again.
7. Close the pane of each finished task with `close <id>`.

## Safety rules

- Never answer a trust prompt or a permission prompt for a worker. Only the operator answers them. The `send` subcommand types only into an `idle` worker. It refuses every other state, because a `working` worker can sit at a prompt.
- Never spawn a used key again. If `spawn` exits with code 4, the worker can be running or not. Run `status` and `capture`, and tell the operator.
- Close only the workers that you started. The script closes only workers in its own records.
- Never target your own pane. The script refuses any verb on the pane of the caller.
- Keep a blocked or failed worker open, and tell the operator which pane it is.
- Start a worker only in a folder that the operator trusts. Otherwise the agent stops at a trust prompt.

## Fallback without a terminal

If `detect` reports no terminal, use the subagent tool of your agent CLI for the same briefs. Tell the operator that the workers run as subagents and not in panes.

## Quick reference

| Subcommand | Result |
| --- | --- |
| `detect` | Terminal, own pane id, agent, worker role and the registered names |
| `guide` | A short operating guide for a lead |
| `spawn --key K --cwd DIR [--near PANE] ...` | Starts a worker. The live record exists before any command runs. |
| `status WORKER` | One merged state: `working`, `idle`, `blocked`, `error`, `exited`, `stuck`, `unknown`, `uncertain` or `closed` |
| `wait [WORKER...] [--project P] [--timeout S]` | Blocks until a worker reaches a state that `wait` has not reported yet |
| `collect WORKER` | The text of the last finished turn |
| `send WORKER --text T` | Types a follow-up into the pane |
| `process WORKER`, `capture WORKER` | The child pid, or the screen text |
| `pane-process --id PANE`, `pane-status --id PANE` | The same lookups for a pane id that you hold, your own pane included. The reply of `pane-process` is `{"state": "present", "pid": 123}` or `{"state": "absent"}`. |
| `close WORKER` | Closes the pane |
| `list [--project P]` | The live worker records |
| `prune` | Removes the records of workers whose pane is proven absent |
| `entries`, `show NAME` | The registered and built-in entries |
| `register FILE`, `unregister KIND NAME` | Saves or removes an entry |
| `selftest FILE_OR_NAME`, `check [NAME]` | Runs the self-test. `check` also reports drift. |
| `hooks status`, `hooks install`, `hooks remove` | Manages the session-start hook for Claude Code and Codex |

A worker is a worker id or its key. The `wait` and `status` subcommands accept `--start-deadline S`. The default is 45 seconds. If a live record is unreadable, `list`, `wait` and `prune` put it in `skipped` and go on with the others. If the terminal entry of a worker is unreadable, `wait` also puts that worker in `skipped`.

## Register or repair an entry

Read `references/registering.md`. It holds the procedure, the full entry schema, the placeholders, the extraction rules and the driver protocol. The registry lives in `<home>/workers/`. The `<home>` folder is `$JP_SKILLS_HOME`, else `$XDG_CONFIG_HOME/jp-skills`, else `~/.config/jp-skills`.

## First use

Do this setup yourself. Do not ask the operator to run a command. Tell the operator in one line what you changed.

1. Run `hooks status`. If a hook is not installed or not current, run `hooks install`. It adds one session-start hook to Claude Code and to Codex. Inside a registered terminal, the hook prints the terminal name, your own pane id and a pointer to this skill. Outside one, it prints nothing.
2. Run `detect`. If `terminal` is `null` and this session runs inside a terminal multiplexer, register that tool with `references/registering.md`.
3. If a verb fails after the tool changed, run `check <name>` and repair the entry with the same reference.

## Common mistakes

- Waiting in the foreground. The lead then cannot talk to the operator.
- Spawning again after exit code 4. The first worker can be alive, and the task then runs twice.
- Reading a reply from the screen of an agent that has a transcript. Use `collect`.
- Sending a follow-up before the last reply arrives. Wait for `idle` first.
- Closing a blocked pane. The operator needs it to answer the prompt.

## Framework tail

Before finishing, read `../jp-cleanup/SKILL.md` and follow it. The path is relative to the repo directory of this skill. The fallback path is `$JP_SKILLS_REPO/skills/jp-cleanup/SKILL.md`.
