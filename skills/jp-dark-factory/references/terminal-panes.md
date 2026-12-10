# Terminal panes for dark-factory

A registered terminal is a terminal multiplexer with an entry in the `jp-workers` registry. The entry is data. The `jp-workers` skill owns registration and repair of entries.

In this file, `workers.py` means `python3 <workers>/scripts/workers.py`. `<workers>` is the folder of the installed `jp-workers` skill, else `$JP_SKILLS_REPO/skills/jp-workers`. Each subcommand prints one JSON object.

## Detect

- Run `workers.py detect` before any pane operation. The reply gives the matching `terminal` and the pane id of the caller as `self`.
- If `terminal` is null, no registered terminal matches. Use in-process and run no pane command.
- Do not start a daemon or a session only to pass detection.

## Ownership

- Only the principal creates, inspects and closes panes. Workers never touch the layout.
- Never target the pane of the caller.

## Launch and collect

The bounded host owns allocation, dispatch identity and the private inherited manifest. Request `bounded_launch` with the inherited scope, a new launch key, the folder and the directive. The host finds the terminal itself. The child attaches with `bounded_attach`.

- Do not start or prompt a worker with `workers.py spawn` or `workers.py send` in place of the host.
- Record the terminal, the pane id and the pid from each launch receipt.
- A pane outcome alone is not completion. The receipts of the host govern. Follow the cross-root receipt rules of the shared workflow policy.
- An uncertain or lost launch stays unresolved. Inspect it. Never retry it, and never use its launch key again.
- Never put a token in a command, in terminal input or in an outcome file.

## Inspect

- `workers.py pane-process --id <pane>` prints `{"state": "present", "pid": 123}` or `{"state": "absent"}`. Only `absent` proves that the pane is gone. A failed lookup proves nothing.
- `workers.py pane-status --id <pane>` prints one of `working`, `idle`, `blocked`, `error` or `unknown`. Exit code 5 means that the terminal has no status verb.
- An idle pane is not a finished ticket. Read only the bounded outcome.

## Close

- Close only the panes that this run created and recorded. Find the worker of a pane with `workers.py list`, then run `workers.py close <worker>`. The script closes only a worker that it started.
- Keep blocked or failed panes open for inspection. Name them in the final report.
- Never close the pane of the caller or the panes of another client. Never stop a shared server, daemon or session.

## Failure

- If the terminal becomes unavailable, use in-process dispatch through the host. Do this only after the ownership of each launch is resolved.
- A ticket never has a live pane worker and an in-process worker at the same time.
- If receipts or the inherited scope do not reconcile, keep the affected operation fenced. Recover the original owner, continue independent work and report the blocker.
- If a pane command fails because the terminal CLI changed, run `workers.py check <terminal>`. Repair the entry with the `jp-workers` skill, then continue.
