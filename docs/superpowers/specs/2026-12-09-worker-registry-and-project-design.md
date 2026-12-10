# Worker registry and project skill design

Date: 2026-12-09. Status: approved in conversation, built on branch `worker-registry`.

## Intent

The operator wants a `project` skill that works like a ChatGPT or Claude project. A project has standing instructions, knowledge and a task history. The operator hands the lead agent tasks. The lead starts worker agents in whatever terminal it runs inside.

The operator also wants the repo to stop knowing about specific terminal tools. Every terminal multiplexer runs as a CLI. A person registers a tool once, and the system keeps a registry. An agent writes the registry entry. If the CLI changes, the agent repairs the entry.

## Goals

- One registry of terminals and agents. A registry entry is data.
- One script owns the registry and exposes a fixed set of verbs.
- No terminal tool name in repo code or skill text. Tern support is removed. Herdr and Rex become registered entries.
- A lead agent learns its environment at session start with no step from the operator.
- `jp-project` gives a named, persistent project with a task ledger and pane workers.
- `jp-dark-factory` and the Startup extension start panes through the registry.

## Non-goals

- A second durable queue. Startup keeps its coordinator, leases and receipts.
- A template language with conditions. A hard tool uses a driver script.
- Remote hosts. A worker runs on the machine of the lead.

## Anti-goals

- A lead that answers a trust prompt or a permission prompt for a worker.
- A registry entry that is saved without a passing self-test.
- A worker launch that runs twice because the first result was unclear.

## Approaches

Three ways to teach an agent about a terminal were compared.

1. Prose per tool. A reference file per terminal lists the commands. This is how `herdr-panes.md` and `tern-panes.md` worked. Each lead rebuilds the polling loop, and the repo grows a file per tool.
2. Code per tool. A runtime module per terminal, as in `tern-runtime.ts` and `herdr-runtime.ts`. This is safe, but each new tool is a code change and a release.
3. A registry of data entries with one script. The operator chose this approach.

A prototype in Rex on 2026-12-09 supports approach 3. A worker started with `rex run ... -- claude --session-id <id> "<prompt>"`. The terminal reported `working` and then `done` in 8 seconds. The lead read the reply from the transcript file of that session id. The terminal did two jobs: start a command in a pane and close the pane. The agent CLI owned the rest.

The prototype also found three limits.

- A worker that starts in a folder without recorded trust stops at a trust prompt. Rex reported that prompt as `blocked`.
- `--add-dir` for a folder without recorded trust also stops at a prompt. Rex reported nothing for that prompt.
- The terminal state stayed `done` across a second turn. The state alone does not say which turn ended.

These limits shape the contract. The terminal status verb is optional. The transcript of the agent is the result channel. A start deadline catches a worker that never begins.

## The registry

`<home>` is `$JP_SKILLS_HOME`, else `$XDG_CONFIG_HOME/jp-skills`, else `~/.config/jp-skills`.

| What | Where |
| --- | --- |
| Built-in entries | `skills/jp-workers/registry/agents/*.json`. The repo ships agent entries only. |
| Registered entries | `<home>/workers/terminals/<name>.json` and `<home>/workers/agents/<name>.json`. A registered entry wins over a built-in entry with the same name. |
| Live worker records | `<home>/workers/live/<worker-id>.json`. One file per worker. |

The format is JSON because the Python standard library and Bun both read and write it.

### Terminal entry

```json
{
  "schema": 1,
  "kind": "terminal",
  "name": "example",
  "detect": {"env": ["EXAMPLE_PANE"]},
  "self": "{env.EXAMPLE_PANE}",
  "probe": ["example", "--version"],
  "verbs": {
    "spawn": {"run": [["example", "new", "--cwd", "{cwd}", "--title", "{label}", "--json", "--", "{argv...}"]], "id": {"json": "pane.id"}},
    "close": {"run": [["example", "close", "{id}"]]},
    "process": {"run": [["example", "process", "{id}", "--json"]], "pid": {"json": "child.pid"}},
    "status": {"run": [["example", "status", "{id}", "--json"]], "state": {"json": "state"}, "detail": {"json": "message"}, "states": {"busy": "working", "ready": "idle", "waiting": "blocked", "failed": "error"}},
    "send": {"run": [["example", "type", "{id}", "{text}"], ["example", "key", "{id}", "enter"]]},
    "capture": {"run": [["example", "screen", "{id}"]]}
  },
  "driver": null,
  "notes": "Free text for the next agent that repairs this entry.",
  "verified": {"at": "2026-12-09T00:00:00Z", "probe": "example 1.0.0", "verbs": ["spawn", "close", "process", "status", "send", "capture"]}
}
```

Rules:

- `detect.env` lists environment variables. If every variable is set and not empty, the terminal matches. Detection reads the environment only. It runs no command.
- `self` gives the pane id of the caller. No verb ever targets that id.
- `probe` prints the version of the CLI. The registry stores the output in `verified.probe` and uses it to find drift.
- `run` is a list of argument lists. The script runs them in order, with no shell. The extraction rules read the standard output of the last command.
- An extraction rule is `{"json": "dotted.path"}` or `{"regex": "one capture group"}`. A number in a dotted path is a list index.
- The placeholders are `{cwd}`, `{label}`, `{id}`, `{text}`, `{self}` and `{env.NAME}`. The element `{argv...}` expands to the full command of the worker. An unknown placeholder fails validation.
- `spawn`, `close` and `process` are required. `split`, `status`, `send` and `capture` are optional.
- `split` starts the worker next to an existing pane. It takes the same fields as `spawn` plus the placeholder `{near}`. Without a `split` verb, a request with a near pane uses `spawn`.
- `process` carries `"absent": {"match": "regex"}`. If the command fails and its output matches, the pane is absent. Any other failure is an error. The script never reports absent from a failed lookup. The self-test uses this rule to prove that a closed pane is gone, so an entry without the rule cannot register.
- `states` maps the words of the tool to `working`, `idle`, `blocked` or `error`. A word with no mapping gives `unknown`. A missing value gives `unknown`.
- The script passes environment variables to the worker by prefixing the command with `/usr/bin/env NAME=VALUE`. An entry needs no environment flag.

### Driver escape

A template cannot express every tool. An entry can set `"driver": {"path": "/abs/driver", "verbs": ["spawn", "close"]}`. The script then runs `<path> <verb>`, writes the request as JSON to standard input and reads the reply as JSON from standard output. The replies are `{"id": "..."}` for spawn, `{}` for close and send, `{"pid": 123}` for process, `{"state": "...", "detail": "..."}` for status, and `{"text": "..."}` for capture. For a pane that is proven absent, the process reply is `{"state": "absent"}`. A verb in `driver.verbs` overrides the same verb in `verbs`.

### Agent entry

```json
{
  "schema": 1,
  "kind": "agent",
  "name": "claude",
  "detect": {"env": ["CLAUDECODE"]},
  "probe": ["claude", "--version"],
  "start": ["claude", "--session-id", "{session}", "{flags...}", "{prompt}"],
  "session": "uuid4",
  "flags": {"model": ["--model", "{value}"]},
  "transcript": {"path": "{claude_home}/projects/{cwd_slug}/{session}.jsonl", "format": "claude-jsonl"},
  "notes": "Trust is recorded per exact folder. Start workers in a folder the operator already trusts."
}
```

- `session` is `uuid4` or `none`. With `uuid4` the script creates the id and knows the transcript path before the worker starts.
- `{claude_home}` is `$CLAUDE_CONFIG_DIR`, else `~/.claude`. `{cwd_slug}` is the working folder with each character other than a letter or a digit replaced by `-`.
- `transcript.format` names a parser in the script. `claude-jsonl` returns the text of the last finished assistant message. The agent writes the thinking block and the text block of one message as separate records, seconds apart. If the last record of the message holds text, the turn ended. If a user or system record follows the message, the turn also ended.
- An agent with no parser sets `transcript` to `null` or names a driver. The script then reads results with the `capture` verb of the terminal.

### Registration and drift

Registration is a task for an agent. The agent reads the help of the CLI, writes an entry file and runs `workers.py register <file>`. The script compares the entry with the schema and runs the self-test. If the self-test passes, the script saves the entry with a `verified` stamp. If the self-test fails, the script saves nothing.

The self-test for a terminal starts a short shell command in a new pane and reads the returned id. It runs each optional verb that the entry declares. It then closes the pane and makes sure that the pane is gone. The self-test for an agent starts the agent with a prompt that asks for a fixed word and reads that word from the transcript.

`workers.py check` runs the probe and the self-test again. If the probe output differs from `verified.probe`, the result reports drift. The agent then repairs the entry and registers it again.

## The script

`skills/jp-workers/scripts/workers.py` uses the Python standard library only. Every subcommand prints one JSON object on standard output, except `guide` and `session-start`, which print text.

| Subcommand | Result |
| --- | --- |
| `detect` | The matching terminal, the pane id of the caller, the matching agent, the worker role from `JP_WORKER_ID`, and the registered names. |
| `session-start [--agent NAME]` | Text for a session-start hook. With no matching terminal and no worker role, the text is empty. |
| `guide` | The operating guide for a lead. |
| `entries`, `show NAME` | Registered and built-in entries. |
| `register FILE`, `unregister KIND NAME` | Save or remove a registered entry. |
| `selftest FILE_OR_NAME`, `check [NAME]` | Run the self-test. `check` also reports drift. |
| `spawn --key K --cwd DIR ...` | Start a worker. See below. |
| `status WORKER` | One merged state for the worker. |
| `wait [WORKER...] [--project P] [--timeout S]` | Block until a watched worker is `idle`, `blocked`, `error`, `exited` or `stuck`. A result that equals the last report for that worker does not count. |
| `collect WORKER` | The final text of the last finished turn. |
| `send WORKER --text T` | Type a follow-up into the pane of an `idle` worker. Every other state is refused, because a working pane can sit at a prompt. |
| `process WORKER`, `capture WORKER` | The child pid, or the screen text. |
| `pane-process --id PANE`, `pane-status --id PANE` | The same verbs for a pane id that the caller already holds, such as its own pane. The result of `pane-process` is `{"state": "present", "pid": 123}` or `{"state": "absent"}`. |
| `prune` | Remove the live records of workers whose pane is proven absent. |
| `close WORKER` | Close the pane. The script accepts only a worker it started. |
| `list [--project P]` | Live worker records. |
| `hooks status`, `hooks install`, `hooks remove` | Manage the session-start hook in each agent that supports one. |

Exit codes: 0 success, 1 failure, 2 invalid input, 3 no terminal detected, 4 uncertain launch, 5 verb not supported. A failure prints `{"error": {"code": "...", "message": "...", "uncertain": false}}`. If a pane was possibly created, the field `uncertain` is true. A caller treats a reply that it cannot parse as uncertain.

### Spawn

`spawn` takes either an agent or a raw command.

- `--agent NAME --prompt-file F [--model M]` builds the command from the agent entry.
- `-- ARGV...` runs the given command. The Startup extension uses this form.

Other options are `--key`, `--cwd`, `--label`, `--near PANE`, `--terminal NAME`, `--env NAME=VALUE`, `--project` and `--task`. The default terminal is the detected terminal.

The key makes a launch safe to reason about. The script derives the worker id from the key. It creates the live record with an exclusive create before it runs any command. If a record for the key exists, the script returns that record with the error `key_used` and starts nothing. A successful reply is `{"worker": "<worker id>", "id": "<pane id>", "terminal": "<name>", "record": {...}}`. If the spawn command fails or returns no id, the record keeps the state `uncertain` and the exit code is 4. A caller inspects an uncertain worker. A caller never spawns the same key again.

The script sets `JP_WORKER_ID` and `JP_WORKER_KEY` in the worker. With `--project` and `--task`, it also sets `JP_PROJECT` and `JP_PROJECT_TASK`.

### Status and wait

`status` merges three sources in this order: the process verb, the status verb and the transcript.

- No child process gives `exited`.
- The status verb gives `blocked` or `error` with the detail text.
- The transcript gives the count of finished turns. If the last turn ended, the state is `idle`.
- If no source answers, the state is `unknown`. In every other case the state is `working`.

The start deadline is 45 seconds. If a worker shows no `working` state and no transcript before the deadline, `wait` reports `stuck`. If the terminal has a capture verb, the result carries the screen text. This rule catches a prompt that the terminal does not report.

## Awareness

Three layers make an agent aware of its environment.

1. A session-start hook runs `workers.py session-start`. Inside a registered terminal it prints four lines: the terminal name, the pane id of the caller, a pointer to the `jp-workers` skill, and the agent name to pass to `spawn`. Outside a registered terminal it prints nothing. In a worker pane it prints the worker role, the task and the rule that a worker reports in its final message. `workers.py hooks install` writes the hook for Claude Code and Codex. The hook has no matcher, so it runs again after a compaction.
2. `jp-project` and `jp-dark-factory` run `workers.py detect` as their first step. This layer covers an agent with no hook and a subagent.
3. The description of `jp-workers` names the action: start, watch, message or close a worker agent in another pane, or register or repair a terminal or agent entry. The model can see an action. The model cannot see an environment variable.

A newly registered terminal needs no hook of its own. The same hook reads the whole registry. The agent installs the hook itself on first use, after a registration and during an upgrade.

## jp-project

A project lives at `<home>/projects/<slug>/`. If private storage is set up, each command mirrors the folder into `<home>/storage/projects/ledger/<slug>.json`, and the cleanup step pushes that clone. The lock file stays on the machine.

| File | Content |
| --- | --- |
| `project.md` | Standing instructions: the goal, the repositories, the rules, the bar for done, worker defaults. |
| `knowledge.md` and `knowledge/` | An index of pointers to files and links, and copied notes for content that has no stable location. |
| `tasks.json` | The task ledger. |
| `log.md` | Decisions and outcomes, one dated line each. |
| `briefs/<task>.md`, `reports/<task>.md` | What each worker received and returned. |

`skills/jp-project/scripts/project.py` owns the ledger. A task moves through `queued`, `running`, `review`, `done`, with `blocked` and `dropped` as side states. The script rejects an illegal move and stamps each move with UTC time.

By default a project belongs to the current folder. With no name, the lead runs `project.py here`. If a project already uses the folder, the lead opens it. If none does, the lead names the new project in one line and waits for a yes. Workers start in that folder. If another open task edits the same folder and no skill makes a worktree, the task gets its own worktree.

The lead follows this loop.

1. Open the project. Read `project.md`, the knowledge index, the open tasks and the last log lines. Run `workers.py detect`.
2. Reconcile. Compare `workers.py list --project` with the ledger. A running task with no live worker becomes `blocked` with the note `worker lost`.
3. Take in work. Each request for work becomes one or more tasks, and the lead answers with the task ids. The lead answers a question from project knowledge directly.
4. Dispatch. For each ready task, the lead writes a brief, picks a folder, and runs `workers.py spawn` with the key `<project>/<task>/<attempt>`. A task that edits a repository gets its own worktree. The default limit is four workers.
5. Watch. The lead runs `workers.py wait` as a background command. The command ends on a worker state change, and that wakes the lead.
6. Collect and review. The lead runs `workers.py collect`, saves the report, reads the diff or the pull request, and moves the task to `done` or sends a follow-up.
7. Surface blocks. For a `blocked` or `stuck` worker, the lead tells the operator which pane needs attention. The lead does not answer a trust prompt or a permission prompt.
8. Close. The lead closes the pane of a finished task and writes a log line. A blocked or failed pane stays open.

With no registered terminal, the lead uses the subagent tool of its agent CLI and says so.

A brief names the goal, the pointers into project knowledge, the scope, the bar, and the report format. The report starts with `task: <id>` and one of `PASS`, `ISSUES` or `BLOCKED`. A worker can run more than one turn. The task id lets the lead match each reply to its task. A code task names the skill that carries it, such as `jp-hotfix` or `jp-pipeline`. `jp-project` does not repeat review or merge rules.

## Existing skills

- `jp-dark-factory` keeps `BACKEND`, with the values `auto`, `in-process` or the name of a registered terminal. The two per-tool reference files become one neutral file of pane rules.
- The Startup extension replaces `tern-runtime.ts` and `herdr-runtime.ts` with `src/terminal-runtime.ts`, which calls `workers.py`. Receipts and bindings carry a terminal name, a pane id and a pid. The coordinator keeps its receipts, its leases and the rule that an uncertain launch is never repeated.
- Each binding proves that a process belongs to its pane, and that the process is the launched command.
- The key that Startup passes to the registry is `<scopeId>/<launchKey>`, so two Startup roots never collide. A refused key is a certain failure, not an uncertain launch.
- A failed registry lookup proves nothing. It never revokes a connection. Only a proven result does.
- The scripts need Python 3.11 or newer. On an older Python each script prints one error, and the session hook prints nothing.
- Each employee reports its own lifecycle state to the coordinator. The terminal does not supply it.
- An idle crew pane is not used again. Each delegation reserves a new pane.
- A Startup root that an older runtime saved is refused with a clear message. The operator boots a new root. No migration code names an old tool.
- `jpstack/docs/harness.md` gains one row that maps a worker chat in a pane to `jp-workers`.

## Verification

- Unit tests for `workers.py` use a fake terminal CLI in a temporary home. They cover detection, validation, the self-test gate, key reuse, the uncertain state, state merging, the start deadline, collect, close ownership and the hook text.
- Unit tests for `project.py` cover the ledger moves.
- The extension keeps `bun test` and `tsc --noEmit` at the baseline or better. Three tests fail on `main` before this change.
- A live check registers Rex into a temporary home, runs the self-test, starts one worker and reads its reply.
- `grep -rniw tern` finds matches only in `CHANGELOG.md` and dated design files.

## Left to the builder

- The exact text of the hook lines and the guide.
- The internal layout of `workers.py`.
- The shape of the Startup runtime, within the receipt rules above.
