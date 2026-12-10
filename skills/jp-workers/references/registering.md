# Register a terminal or an agent

## Overview

A registry entry is a JSON file that tells `workers.py` how to drive one terminal CLI or one agent CLI. An agent writes the entry. The script tests the entry and saves it only after a passing self-test. This file uses a made-up terminal tool called `example`.

Run every command as `python3 <skill-dir>/scripts/workers.py <subcommand>`.

## Procedure for "register <tool>"

1. Read the help of the tool. Run `<tool> --help` and the help of each subcommand. If the help is short, read the manual page or the online documentation.
2. Find the environment variable that the tool sets in each pane. Run `env` in this session, because this session runs in a pane of the tool. This variable goes into `detect.env` and `self`.
3. Find a command for each verb in the verb table below. Prefer commands with JSON output. Write down the output shape of each command.
4. Write the entry to a scratch file, such as `<home>/tmp/jp-workers/<tool>.json`. Use the schema below.
5. Run `selftest <file>`. Read each step with `"ok": false`. Fix the entry and run the self-test again.
6. Run `register <file>`. The script runs the self-test again and saves the entry with a `verified` stamp.
7. Run `detect`. The `terminal` field shows the new name. Then run `hooks install`, so that each later session learns its terminal at start.
8. Write what you learned into `notes`, for the next agent that repairs the entry. Then run `register <file>` again.

The self-test of a terminal starts a short shell command in a new pane. It runs each declared verb, closes the pane and makes sure that the pane is gone. If the entry has `split`, the self-test also starts a second pane next to the first one and closes it. Only a `process` reply that proves absence shows that a pane is gone. Without that proof, the self-test fails and the script saves nothing. The self-test of an agent needs a registered terminal. It starts the agent with a prompt that asks for one fixed word, and reads that word from the transcript. Pass `--cwd <folder>` with a folder that the operator trusts.

## Repair after drift

Run `check` to test every registered entry. Run `check <name>` to test one entry, built-in entries included. The result has these fields for each entry.

- `drift` tells whether the probe output differs from `verified.probe`. A true value means that the CLI changed since registration.
- `selftest` lists each step with its result.

If `check` reports drift or a failed step, repair the entry.

1. Run `show <name>` and copy the `entry` object to a scratch file.
2. Read the help of the new CLI version. Compare it with each failed verb.
3. Fix the entry, and add the change to `notes`.
4. Run `selftest <file>`, then `register <file>`.

If the self-test passes and only the probe output changed, run `register` with the same entry. This step renews the `verified` stamp. Run `unregister <kind> <name>` to remove a registered entry.

## Terminal entry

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
    "split": {"run": [["example", "split", "{near}", "--cwd", "{cwd}", "--json", "--", "{argv...}"]], "id": {"json": "pane.id"}},
    "close": {"run": [["example", "close", "{id}"]]},
    "process": {"run": [["example", "process", "{id}", "--json"]], "pid": {"json": "child.pid"}, "absent": {"match": "no such pane"}},
    "status": {"run": [["example", "status", "{id}", "--json"]], "state": {"json": "state"}, "detail": {"json": "message"}, "states": {"busy": "working", "ready": "idle", "waiting": "blocked", "failed": "error"}},
    "send": {"run": [["example", "type", "{id}", "{text}"], ["example", "key", "{id}", "enter"]]},
    "capture": {"run": [["example", "screen", "{id}"]]}
  },
  "driver": null,
  "notes": "Free text for the next agent that repairs this entry."
}
```

| Field | Required | Meaning |
| --- | --- | --- |
| `schema` | yes | Always 1. |
| `kind` | yes | `terminal`. |
| `name` | yes | Lower case letters, digits, `-` and `_`. The file name is `<name>.json`. |
| `detect.env` | yes | Environment variables. Each one must be set and not empty for a match. |
| `self` | yes | The pane id of the caller. Use only `{env.NAME}` placeholders here. No verb ever targets this id. |
| `probe` | yes | A command that prints the CLI version. |
| `verbs` | yes | The verb templates. Each of `spawn`, `close` and `process` must come from `verbs` or from the driver. |
| `driver` | no | A driver script for hard verbs, or `null`. |
| `notes` | no | Free text. |
| `verified` | no | The script writes this stamp. Do not write it yourself. |

### Verbs

Each verb has `run`, a list of argument lists. The script runs them in order, with no shell. If one command exits with a code other than 0, the verb fails. The extraction rules read the standard output of the last command.

| Verb | Required | Placeholders | Extraction fields | Purpose |
| --- | --- | --- | --- | --- |
| `spawn` | yes | `{cwd}`, `{label}`, `{self}`, `{argv...}` | `id`, required | Start the worker command in a new pane and print the pane id. |
| `split` | no | `{cwd}`, `{label}`, `{self}`, `{near}`, `{argv...}` | `id`, required | Start the worker command in a new pane next to the pane `{near}`, and print the pane id. |
| `close` | yes | `{id}`, `{self}` | none | Close the pane and end its processes. |
| `process` | yes | `{id}`, `{self}` | `pid`, required | Print the pid of the main process in the pane. A template needs an `absent` rule. |
| `status` | no | `{id}`, `{self}` | `state` required, `detail` optional | Print the state of the pane. |
| `send` | no | `{id}`, `{text}`, `{self}` | none | Type text into the pane and press Enter. |
| `capture` | no | `{id}`, `{self}` | none | Print the screen text of the pane. The whole output is the text. |

Each verb also accepts `{env.NAME}` placeholders. If `spawn --near <pane>` runs and the entry has no `split` verb, the script uses `spawn`.

### Placeholders

| Placeholder | Value |
| --- | --- |
| `{cwd}` | The working folder of the worker, with links resolved. |
| `{label}` | The pane title. The default is the worker key. |
| `{id}` | The pane id that `spawn` returned. |
| `{text}` | The text for `send`. |
| `{self}` | The pane id of the caller, from `self`. |
| `{near}` | The pane id from `spawn --near`. Only `split` takes it. |
| `{env.NAME}` | The value of the environment variable `NAME`. If it is not set, the verb fails. |
| `{argv...}` | The full worker command. It must be a whole list element, once in `spawn`. |

An unknown placeholder fails validation. A placeholder in the wrong verb also fails validation.

### Worker environment

The script sets the worker variables with a prefix. The worker command that `{argv...}` receives is `/usr/bin/env JP_WORKER_ID=<id> JP_WORKER_KEY=<key> ... <command>`. An entry needs no environment flag.

### Extraction rules

An extraction rule has one of two forms.

- `{"json": "dotted.path"}` reads the output as JSON and follows the path. A number in the path is a list index, so `panes.0.id` reads the first list item.
- `{"regex": "pane (\\S+)"}` searches the output with a Python regular expression. The pattern needs exactly one capture group.

If the rule finds no value, the field is empty. An empty `id` after `spawn` makes the launch uncertain.

### Absent rule

A `process` template must carry `"absent": {"match": "<regex>"}`. Without it, validation fails before any pane starts. If the process command fails and its output matches the regex, the pane is absent. The script searches the standard output and the standard error. Any other failure is an error and proves nothing.

To find the regex, close a test pane and run the process command on its id. Copy a stable part of the error text, such as `no such pane`. The self-test, `pane-process` and `prune` need this rule. A driver `process` verb needs no rule, because its reply `{"state": "absent"}` proves absence.

### Status states

The `states` object maps the words of the tool to the words of the script. The allowed targets are `working`, `idle`, `blocked` and `error`. A word with no mapping gives `unknown`. A missing value gives `unknown`.

Map each prompt state of the tool to `blocked`. A trust prompt or a permission prompt is a prompt state. Only the `blocked` and `error` targets change the merged state of an agent worker with a transcript. For a worker with no transcript, `idle` also counts.

### Driver protocol

A template cannot express every tool. For a hard verb, write a driver script and name it in the entry.

```json
"driver": {"path": "/abs/path/example-driver", "verbs": ["spawn", "close"]}
```

The script runs `<path> <verb>`. It writes one JSON request to standard input and reads one JSON reply from standard output. A verb in `driver.verbs` overrides the same verb in `verbs`. A driver verb that exits with a code other than 0 fails.

| Verb | Request fields | Reply |
| --- | --- | --- |
| `spawn` | `verb`, `cwd`, `label`, `argv`, and a known `self` | `{"id": "..."}` |
| `split` | the `spawn` fields and `near` | `{"id": "..."}` |
| `close` | `verb`, `id` | `{}` |
| `process` | `verb`, `id` | `{"pid": 123}`. For a pane that is proven absent, `{"state": "absent"}`. |
| `status` | `verb`, `id` | `{"state": "...", "detail": "..."}` |
| `send` | `verb`, `id`, `text` | `{}` |
| `capture` | `verb`, `id` | `{"text": "..."}` |

A driver status reply uses the words of the script: `working`, `idle`, `blocked` or `error`. Any other word gives `unknown`.

## Agent entry

The repo ships the `claude` agent entry in `registry/agents/claude.json`. A registered entry with the same name wins over the built-in entry.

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

| Field | Required | Meaning |
| --- | --- | --- |
| `detect.env` | yes | Environment variables that this agent sets in its own session. |
| `probe` | yes | A command that prints the agent version. |
| `start` | yes | The command that starts an interactive session with a first prompt. It needs `{prompt}`. |
| `session` | yes | `uuid4` or `none`. With `uuid4`, the script makes the session id, and `start` needs `{session}`. |
| `flags` | no | Templates for `spawn` options. The key `model` serves `--model`. Use `{value}` for the option value. |
| `transcript` | no | The transcript file and its parser, or `null`. |
| `notes` | no | Free text. |

The placeholders of `start` are `{prompt}`, `{cwd}`, `{session}`, `{env.NAME}` and the element `{flags...}`. The placeholders of `transcript.path` are `{claude_home}`, `{cwd}`, `{cwd_slug}`, `{session}` and `{env.NAME}`.

- `{claude_home}` is `$CLAUDE_CONFIG_DIR`, else `~/.claude`.
- `{cwd_slug}` is the working folder with each character other than a letter or a digit replaced by `-`.
- `{flags...}` expands to the flag arguments, or to nothing.

The format `claude-jsonl` is the only parser. It returns the text of the last finished assistant message. The agent writes the thinking block and the text block of one message as separate records, seconds apart. Both records can carry the final stop reason. A message with a stop reason other than `tool_use` ends the turn only in two cases. Its last record holds text, or a user or system record follows it. If `transcript` is `null`, the script reads results with the `capture` verb of the terminal.
