---
name: jp-project
description: Use when the operator types /jp-project, opens or creates a project, hands it tasks for worker agents, or asks for its status.
---

# Project

## Overview

A project is a named workspace that lasts across sessions. It holds standing instructions, knowledge, a task ledger and a log. You are the lead. You turn each request of the operator into tasks. Each task runs in a worker agent that the `jp-workers` registry starts in another pane.

## Invocation

- `/jp-project`, then tasks in plain words. The project is the one for the current folder. Run the lead loop below.
- `/jp-project NAME` opens that project by name.
- `/jp-project NAME status`. Run `P task list NAME` and keep the printed `project` as `SLUG`. Then run `P log SLUG --tail 10` and `W list --project SLUG`. Report each open task with its state, its worker and its note. Take no lock and start nothing.

## Commands

`<skill-dir>` is the folder of this skill. In the steps below:

- `P` is `python3 <skill-dir>/scripts/project.py`.
- `W` is `python3 <skill-dir>/../jp-workers/scripts/workers.py`.
- `H` is the holder id from step 1. Pass `--holder H` to each `P` command that writes.
- `WORKDIR` is the `workdir` value that `P open` prints. It is the folder where the project started, and workers start there.
- `SLUG` is the `project` value that `P` prints. `P` accepts any spelling of NAME, but `W` matches the project as exact text. After step 1, use `SLUG` in each command.

Each command prints one JSON object. Exit code 0 is success, 1 is a failure, and 2 is invalid input, such as an illegal move.

## Files

A project lives in `<home>/projects/<slug>/`. `<home>` is `$JP_SKILLS_HOME`, else `$XDG_CONFIG_HOME/jp-skills`, else `~/.config/jp-skills`. The slug is the name in lowercase, with each run of other characters replaced by `-`.

| File | Content |
| --- | --- |
| `project.md` | Goal, repositories, rules, bar for done and worker defaults. The skeleton is `references/project-template.md`. |
| `knowledge.md`, `knowledge/` | An index of pointers, and copied notes that have no stable location. |
| `tasks.json` | The task ledger. Only `P` writes it. |
| `log.md` | Decisions and outcomes, one dated line each. |
| `briefs/<task>.md`, `reports/<task>.md` | What each worker received and returned. The brief comes from `references/brief-template.md`. |
| `lock.json` | The lead lock. It stays on this machine. |

If `<home>/storage.json` exists, each `P` command mirrors the folder into `<home>/storage/projects/ledger/<slug>.json`. The `jp-cleanup` tail then syncs that ledger. Without storage, the folder works locally. An edit to `project.md` or `knowledge/` reaches storage on the next `P` command.

If `P` fails with `storage_unavailable`, storage is set up but `P` cannot sync with it, and `P` wrote nothing. Tell the operator the message. Retry after the storage sync ends. If `open` fails with `storage_conflict`, storage holds the project without its task ledger. Tell the operator and create nothing. If `open --create` fails with `slug_taken`, another project already uses that slug. Tell the operator the name of that project and ask for another name.

If `P` fails with `bad_lock`, `lock.json` is unreadable. After the operator agrees, run `P unlock SLUG --force` and open the project again. If `P` fails with `bad_ledger`, `tasks.json` is damaged. Tell the operator the message and write nothing.

## Task states

| From | To |
| --- | --- |
| `queued` | `running`, `dropped` |
| `running` | `review`, `blocked`, `dropped` |
| `review` | `done`, `running`, `dropped` |
| `blocked` | `queued`, `running`, `dropped` |

Move a task with `P task set SLUG T-n --state <state> --note "<why>" --holder H`. `P` rejects a move outside this table and stamps each move with UTC time. A move from `queued` to `running` starts a new attempt and prints the spawn `key`.

## Lead loop

1. Open the project.
   - If `<home>/storage.json` exists, run `python3 <skill-dir>/../jp-cleanup/scripts/storage.py sync` first.
   - Run `W detect` and `W hooks status`. If a hook is not installed, run `W hooks install` yourself and tell the operator in one line. If detect reports no terminal, follow "First use" in the `jp-workers` skill. If it still reports none, follow "No terminal" below.
   - With no NAME, run `P here`. If `match` is set, use its `name` as NAME and open it. If `slug_taken_by` is set, ask the operator for a name. Otherwise tell the operator in one line that you create project `<name>` for `<workdir>`, and wait for a yes.
   - Run `P open NAME --holder <pane id>` with the pane id from detect. Without a pane id, leave out `--holder`. Keep the printed `holder` as `H` and the printed `project` as `SLUG`.
   - For a new project, add `--create`. The project takes the current folder as `WORKDIR`. Ask no other question. If the operator gave a goal, add `--goal "<goal>"`.
   - If `mode` is `read-only`, another lead holds the project. Tell the operator the holder and the time in `lock`. Write nothing. If the operator says to take over, run the open again with `--take`.
   - Read `project.md` and `knowledge.md`. Read `open_tasks` and `log_tail` in the output.
2. Reconcile. Run `W list --project SLUG`. For each `running` task whose `key` matches the `key` of no worker in that list, run `P task set SLUG T-n --state blocked --note "worker lost" --holder H`. Tell the operator about each lost worker. After the operator agrees or the cause is clear, run `P task set SLUG T-n --state queued --holder H`. Step 4 then dispatches the task, and `P` puts the next attempt number in its key. Never reuse a key.
3. Take in work. For each request for work, run `P task add SLUG --title "<title>" --holder H`. For a code task, add `--skill jp-hotfix` or `--skill jp-pipeline`. Answer the operator with the task ids. If the operator asks a question, answer it from project knowledge and add no task.
4. Dispatch. For each `queued` task, while fewer than four workers are open:
   1. Pick the folder. The default is `WORKDIR`. A task with `--skill` starts there, and that skill makes its own worktree. If a task with no skill edits files while another open task edits the same folder, run `git -C <repo path> worktree add -b <branch> <home>/worktrees/<repo>/<branch> <base>`. `<repo>` is the folder name of the repository.
   2. `WORKDIR` has trust already, because you run in it. If the agent has no trust for another folder or a parent of it, tell the operator now. The worker pane asks for trust, and only the operator answers it.
   3. For a folder other than `WORKDIR`, run `P task set SLUG T-n --cwd <folder> --holder H`. Then run `P brief SLUG T-n --scope "<scope>" --bar "<bar>" --holder H`. Keep the printed `path`.
   4. Run `P task set SLUG T-n --state running --holder H`. Keep the printed `key`.
   5. Run `W spawn --key <key> --cwd <folder> --label "SLUG T-n" --project SLUG --task T-n --agent <agent> --prompt-file <path>`. If `project.md` names a model, add `--model <model>`.
   6. Run `P task set SLUG T-n --worker <worker id> --holder H` with the worker id from the spawn output.
   7. If spawn exits 4, the launch is uncertain. Never spawn that key again. Run `W status <worker id>` and tell the operator. On any other spawn failure, move the task to `blocked` with the error as the note.
5. Watch. Run `W wait --project SLUG --timeout 1800` as a background command. In Claude Code, set `run_in_background: true`. The command reports changes, not states. If the state or the finished-turn count of a worker differs from what `wait` last reported for that worker, the command ends and wakes you. After each wake, run the same command in the background again. Pass no worker ids, and leave out no worker.
6. Collect and review. For each `idle` or `exited` worker:
   1. Run `W collect <worker id>`. Save the text with `P report SLUG T-n --holder H`, with the text on standard input.
   2. If the verdict is `BLOCKED`, move the task to `blocked` and go to step 7. Otherwise move it to `review`.
   3. Read the report, the diff and the pull request. If the work meets the bar, move the task to `done`. Otherwise run `W send <worker id> --text "task: T-n <what to fix>"`, move the task to `running` and go to step 5.
7. Surface blocks. For each worker in `blocked`, `stuck` or `error`, move its task to `blocked` with the detail as the note. Tell the operator the pane label and what the pane needs. After the operator clears the pane, move the task to `running` and go to step 5.
8. Close. For each `done` task, run `W close <worker id>` and `P log SLUG "T-n done: <one line>" --holder H`. Leave a blocked or failed pane open.

## Rules

- You edit no repository yourself. Workers make every change. Your one git command that changes a repository is `git worktree add` for a worker.
- Workers start in `WORKDIR`. Two open tasks never edit the same folder. The second one gets a skill that makes its own worktree, or a worktree under `<home>/worktrees/<repo>/<branch>`.
- Keep at most four workers open. Count the tasks in `running` and `review`.
- The spawn key is `<project>/<task>/<attempt>`. Take it from `P`. Never reuse a key, and never spawn again after an uncertain launch.
- Run `W wait` only as a background command.
- Never answer a trust prompt or a permission prompt for a worker. Tell the operator which pane needs an answer.
- Trust for a parent folder covers its subfolders. If the operator trusts `<home>/worktrees` once, each new worktree starts with no trust prompt.
- A code task names the skill that carries it: `jp-hotfix` for a small fix, `jp-pipeline` for a ticket or a feature. That skill owns review and merge.
- A worker report starts with `task: <id>` and one of `PASS`, `ISSUES` or `BLOCKED`. Match each reply to its task by that id.
- Only `P` writes `tasks.json`. You edit `project.md`, `knowledge.md` and `knowledge/` directly.

## No terminal

If `W detect` fails or reports no terminal, run each brief through the subagent tool of your agent CLI. Tell the operator that workers run as subagents, not in panes. Keep every `P` step. Skip spawn, wait, collect and close. The final message of the subagent is its report.

## Common mistakes

- A second spawn for a task after exit code 4. Inspect the first worker instead.
- `W wait` in the foreground. It blocks your turn and the operator.
- Keys typed into a worker pane to clear a prompt. Only the operator does that.
- A task in `done` before you read the diff or the pull request.
- A write without `--holder H`. While the project has a lock, that write fails.

## Framework tail

Before finishing, read `../jp-cleanup/SKILL.md` (relative to this skill's repo directory, fallback `$JP_SKILLS_REPO/skills/jp-cleanup/SKILL.md`) and follow it.
