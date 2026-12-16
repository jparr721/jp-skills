---
name: jp-build-queue
description: Use when several agents or worktrees build or test on one machine, when parallel xcodebuild, swift, cargo, gradle or other compiles overload it (high load average, slow desktop, build timeouts), when a command is denied with "Builds take turns on this machine", or when the user asks to queue builds, limit builds, or switch between one build per project and one global build.
---

# Build Queue

## Overview

`host-build` runs heavy builds in turns, first come, first served. The mode sets the scope of a turn:

| Mode | Rule | Use it for |
| --- | --- | --- |
| `project` (default) | One build at a time for each project. Different projects build at the same time. | A large machine, or light projects next to heavy ones |
| `global` | One build at a time on the whole machine | A small laptop, or a machine that is overloaded now |

A project is a git repository together with its worktrees and submodules. The script finds it from the current folder. Outside git, the folder is the project.

## First use

If `<home>/build-queue/config.json` contains `"setup": true`, setup is done. Go to "Run a build". `<home>` is `$JP_SKILLS_HOME`, else `$XDG_CONFIG_HOME/jp-skills`, else `~/.config/jp-skills`.

Otherwise, ask the user both questions in one message, with the question tool of your agent if it has one:

1. "Do you want to always enforce the build queue?" Yes installs a hook for Claude Code, Codex and omp that stops a heavy build outside the queue, in subagents too. No means that only agents that use `host-build` take turns.
2. "One build per project, or one build for the whole machine?" Recommend `project`. Recommend `global` on a machine with 8 cores or fewer.

Then run the setup with the answers:

```bash
python3 <skill-dir>/scripts/host_build.py --setup --mode project --enforce on
```

Setup installs `~/.local/bin/host-build`. Tell the user which agents received the hook. If the project builds with a command that the hook does not know (see "Limits"), offer to add it with `--also`. Codex can ask the user to trust a new hook. Agent sessions that are already open can need a restart to load it.

If you are a subagent, or no user can answer, do not run the setup. Run `python3 <skill-dir>/scripts/host_build.py COMMAND ...`. It works without setup, in `project` mode.

## Run a build

1. Finish your edits first. Then do one build and test pass, not one after each edit.
2. Put `host-build` in front of the command, and run it as a background command. The wait can be longer than your tool timeout.

   ```bash
   host-build just test
   host-build bash -c 'swift build && swift test'
   ```

3. Wait for the result. The exit code is the exit code of your command. Do not end your turn while your build waits.
4. Put this rule in the brief of each subagent or worker that you start.

To start an app or a server, queue only the build: run `host-build cargo build`, then run the program without `host-build`.

Wrap the outermost command once. A `host-build` inside a script that already has its turn runs immediately.

## Change the configuration

| Command | Result |
| --- | --- |
| `host-build --status` | Mode, running builds and the queue |
| `host-build --mode global`, `host-build --mode project` | Switches the mode. Waiting builds follow the new mode within about one second. Running builds finish. |
| `host-build --enforce on`, `host-build --enforce off` | Installs or removes the hooks |
| `host-build --also "pnpm build"`, `host-build --not-also "pnpm build"` | Adds or removes a command that the hook stops |
| `host-build --project` | The project of the current folder |

Change the mode or the enforcement only when the user asks for it. If your build waits too long, report the queue to the user.

## Limits

- The hook reads the command line and the shell scripts that it starts. It knows xcodebuild, swift, cargo, go, gradle, mvn, bazel, buck2, ninja, cmake, flutter, zig, tuist and docker builds.
- The hook judges `just` and `make` only by the target name, for example `test` or `build-mac`. It does not see a recipe such as `just ios`.
- The hook does not know package scripts such as `npm run build`, and it does not see a build that a Python or Node program starts. Use `host-build` for those too.
- Builds in the Xcode app do not wait.
- The script needs macOS or Linux, and Python 3.9 or newer.

## Common mistakes

- Stopping a build that waits and starting it again. It then goes to the end of the queue.
- Starting a detached build inside `host-build` with `&` or `nohup`. The turn ends when the outer command ends.
- Using a different path to the compiler to pass the hook. The hook is the decision of the user.
- Putting `host-build` in front of a development server or a watch command. It never ends, so it blocks the project.

## Framework tail

Before finishing, read `../jp-cleanup/SKILL.md` and follow it. The path is relative to the repo directory of this skill. The fallback path is `$JP_SKILLS_REPO/skills/jp-cleanup/SKILL.md`.
