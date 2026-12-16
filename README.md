# jp-skills

A portable collection of agent skills. Each skill lives in its own directory with a `SKILL.md`. This repo is the single source of truth — link skills into each harness via symlinks, so editing here updates everywhere.

## Categories
- **Orchestration** — drive units of work end to end, supervised or autonomous.
- **Research** — check prior art before committing to a custom plan.
- **Audits & review** — scoped read-only analysis of architecture, quality, and diffs.
- **Operations** — stateful remote work with persistent connection memory.
- **Design & hardening** — sketch the shape before code, then make repeated mistakes impossible.
- **Disciplines** — path-triggered editing rules applied to the file under hand.

## Skills

### Orchestration

| Skill | Use it when | Effect |
|-------|-------------|--------|
| [`jp-pipeline`](skills/jp-pipeline/SKILL.md) | A single unit of work — Linear ticket, bug fix, feature — driven from idea to merged PR: design deliberation, mandatory architect gate with two design-review rounds, parallel implementation, PR, at most two code-review rounds, stopping on first approval, merge on green CI. Commits early and often; stacks when the caller passes a parent base. | Changes code, merges PR |
| [`jp-dark-factory`](skills/jp-dark-factory/SKILL.md) | A fixed Linear epic driven to merged-on-main autonomously — a swarm of implement/review/fix agents plus background QA under a context firewall. Dependent tickets stack as `--base` chains; merges proceed bottom-up with child retarget. Workers can run in panes of a terminal registered in `jp-workers`, or in-process without a terminal. Startup is optional; `STARTUP_MODE=off` runs independently. At most three review rounds per change, including inherited rounds. | Changes code, can merge to `main` |
| [`jp-startup`](skills/jp-startup/SKILL.md) | A persistent queue with one manager, an on-demand PA for questions, and independent pipeline or hotfix runs. | Schedules work, tracks outcomes and preserves review budgets |
| [`jp-hotfix`](skills/jp-hotfix/SKILL.md) | A scoped bug fix through a ready PR, CI, merge and verification, with at most one light review. | Changes code and merges by default |
| [`jp-quickfix`](skills/jp-quickfix/SKILL.md) | A small fix shipped quickly with minimal coordination and CI. | Changes code and merges by default |
| [`jp-ohfuck`](skills/jp-ohfuck/SKILL.md) | Hammer a fix through right where you are — hotfix rigor (confirm, spread, one light review, verify, simplify) with no worktree, no branch switch and no PR. Asks only when blocked; commits in place, including unclear pre-existing changes. | Changes code and commits on the current branch |
| [`jp-workers`](skills/jp-workers/SKILL.md) | Start, watch, message or close worker agents in other terminal panes. One script, `scripts/workers.py`, keeps a registry of terminals and agents and names no terminal tool. Startup and `jp-dark-factory` use this registry for panes. | Opens and closes terminal panes |
| [`jp-project`](skills/jp-project/SKILL.md) | A named project that lasts across sessions, with standing instructions, knowledge, a task ledger and a log. Each task runs in a worker agent that `jp-workers` starts. | Starts worker agents and records project state |

Review budgets are per change and inherited across nested workflows: `jp-hotfix` allows at most one round, `jp-pipeline` at most two, and `jp-dark-factory` at most three; the stricter inherited or nested cap applies. Stop on the first APPROVE. A round is a completed review with a verdict, not an individual review angle or debate. `jp-pipeline`'s two pre-implementation design-review rounds sit outside this budget. Startup schedules pipeline or hotfix runs with their respective limits.

These workflows use the same coordinator transition engine for scoped assignments, dependency readiness and inherited review budgets. Startup persists its queue and review authority while each run performs its requested work and landing. Standalone OMP and Claude Code hosts keep their authority for the lifetime of their root process. See the [runtime instructions](extensions/startup/README.md#shared-bounded-workflows).

Startup procedures:

| Skill | Use it when |
|-------|-------------|
| [`jp-startup-loop`](skills/jp-startup-loop/SKILL.md) | Handle a manager or PA wake, result, or recovery cue. |
| [`jp-startup-role-manager`](skills/jp-startup-role-manager/SKILL.md) | Capture requests, schedule independent runs and track outcomes. |
| [`jp-startup-role-pa`](skills/jp-startup-role-pa/SKILL.md) | Help the manager relay questions when needed. |
| [`jp-startup-intake`](skills/jp-startup-intake/SKILL.md) | New or successive requests arrive in a Startup, including multiple tasks, shorthand, missing details, and clarifications. Every work intent receives a durable queue record and receipt before readiness checks. |
| [`jp-startup-sprint`](skills/jp-startup-sprint/SKILL.md) | Review a requested legacy sprint boundary. |
| [`jp-startup-retro`](skills/jp-startup-retro/SKILL.md) | Run a requested retro using saved outcome evidence. |
| [`jp-startup-stop-doing`](skills/jp-startup-stop-doing/SKILL.md) | A text rule or screenshot complaint must become a standing instruction now. |
| [`jp-startup-status`](skills/jp-startup-status/SKILL.md) | The queue, bulletin, sprint count, or parked blockers need rendering (or explicit wipe). |

### Research

| Skill | Use it when | Effect |
|-------|-------------|--------|
| [`jp-ask`](skills/jp-ask/SKILL.md) | Talk about the codebase: explain behavior, trace flows, compare approaches, and answer follow-up questions. Hand-invoked with `/jp-ask` (OMP: `/skill:jp-ask`); stays in discussion mode until explicitly ended. | Read-only discussion, no edits or execution |
| [`jp-topic-research`](skills/jp-topic-research/SKILL.md) | Deciding whether prior art, libraries, or battle-tested software already solve a task before committing to a custom plan. | Read-only |
| [`jp-filing-agent-tasks`](skills/jp-filing-agent-tasks/SKILL.md) | Research and refine agent tasks with source-grounded contracts, readiness gates and tracker readback. Discovers available Linear connections and can optionally copy saved tickets to the configured private GitHub storage repository. | Creates/updates tasks, never implements |

### Audits & review

| Skill | Use it when | Effect |
|-------|-------------|--------|
| [`jp-architecture-audit`](skills/jp-architecture-audit/SKILL.md) | A scoped multi-agent audit of one subsystem — coupling, boundaries, data flow, testability, complexity. Outputs prioritized, TDD-ready tasks. | Read-only |
| [`jp-pr-review-toolkit`](skills/jp-pr-review-toolkit/SKILL.md) | A pull-request or git-diff review ending in a ship verdict — five adversarial angles (spec, breaker, failure, proof, shape) plus Level/Splinter club fight to APPROVE / FIX-THEN-SHIP / BLOCK with proven must-fix. Canonical review for `jp-pipeline`, `jp-dark-factory` and `jp-hotfix`; inherited per-change caps apply. | Read-only unless you ask for fixes |
| [`jp-code-simplifier`](skills/jp-code-simplifier/SKILL.md) | A finished, reviewed change should be as simple as it can be — one behavior-preserving pass over the diff against the repo's own conventions, each candidate proven equivalent, reverted on red. Final code pass for `jp-pipeline` and `jp-hotfix`. | Edits files in the diff, behavior-preserving |
| [`jp-code-quality-audit`](skills/jp-code-quality-audit/SKILL.md) | A repeatable intake-driven quality audit — scout detects stack/GUI-ness, you pick UI bugs / code bugs / cleanup / full, six lenses run in parallel, plus an interface lens (`jp-ui-best-practices`) when there is a UI. | Read-only |
| [`jp-smoke-test`](skills/jp-smoke-test/SKILL.md) | Verifying a live deployment — every page loads, console/network clean, read-only flows work against a base URL. | Read-only against live app, non-mutating |

### Operations

| Skill | Use it when | Effect |
|-------|-------------|--------|
| [`jp-server-maintenance`](skills/jp-server-maintenance/SKILL.md) | Maintenance on a named remote server — updates, reboots, disk/service/log checks. Resolves the server to a stable on-disk record under the canonical home, asks once for connection instructions when missing. Stores connection facts and operations in a timestamped ledger in a private GitHub repository (default `jp-skills-storage`); reconciles, commits and pushes through the shared post-run hook. | Mutates remote host |
| [`jp-build-queue`](skills/jp-build-queue/SKILL.md) | Several agents build on one machine and overload it. `host-build COMMAND` makes builds take turns, one for each project or one for the whole machine, and you can switch at any time. Optional hooks stop agents that build outside the queue. | Installs a command, and hooks if you choose enforcement |
| [`jp-html-ui`](skills/jp-html-ui/SKILL.md) | The user wants a page, dashboard, mockup or button panel in the browser instead of chat text. The agent writes raw HTML, a local Python server shows the newest screen behind a URL key, and clicks and form posts go to `events.jsonl` for the agent to read on the next turn. Replaces upstream pstack `make-bot-ui`. | Runs a local server, localhost by default |

### Design & hardening

| Skill | Use it when | Effect |
|-------|-------------|--------|
| [`architect`](jpstack/skills/architect/SKILL.md) (jpstack) | Designing before implementing — trace every touched system, sketch two shapes, pick by single ownership and least caller knowledge; `arena` for contested designs. Replaced `jp-architect` in v10. | Writes design + code |
| [`jp-correct`](skills/jp-correct/SKILL.md) | An operator keeps correcting agents for the same repo mistakes — find each class, fix at the highest level (architecture > types > lint > test, docs last), prove each check. | Changes repo to prevent mistakes |

### Disciplines

| Skill | Use it when | Effect |
|-------|-------------|--------|
| [`jp-typescript-best-practices`](skills/jp-typescript-best-practices/SKILL.md) | Reading or editing any `.ts`/`.tsx` file — discriminated unions, branded types, constructive modeling, `unknown`-over-`any`, schema-derived types, exhaustiveness. | Editing guidance, read-only effect |
| [`jp-ui-best-practices`](skills/jp-ui-best-practices/SKILL.md) | Any UI work on any stack, or a review of one: motivated visuals, plain copy, truthful status, complete states, access. The project's own design language wins on taste. | Editing guidance; read-only when reviewing |

### jpstack

[`jpstack/`](jpstack/README.md) is a harness-neutral fork of poteto's [pstack](https://github.com/cursor/plugins/tree/main/pstack) (MIT), vendored as plain files: `/poteto-mode` with 23 playbooks, the `principle-*` skills, `architect`, `arena`, `swarm`, `interrogate`, `why`, `how`, `unslop`, `no-comments`, `technical-writing`, `tdd`, verification-skill generators and more. Skills link unprefixed (`/poteto-mode`, `/why`). `/setup-jpstack` stores model choices in `<home>/jpstack/models.md`. Each upgrade three-way merges upstream pstack changes into the vendored copy and strips Cursor-specific text; nothing links to the upstream clone. `jp-pipeline` plans with superpowers or its party and always executes through poteto-mode's **Plan execution** playbook. See the [synergy map](jpstack/README.md#how-it-fits-with-jp-skills-and-superpowers).

### Vendored skills

Third-party skills live in [`vendor/`](vendor/README.md) as unmodified copies of an upstream directory at a pinned commit. `vendor/registry.json` lists each source, commit and content hash. Upstream changes arrive only through `vendor.py update`, which replaces the whole directory. `vendor.py verify` runs in the tests and fails on any local edit. The skills link unprefixed into every harness registry.

| Skill | Upstream | Use it when |
|-------|----------|-------------|
| [`no-slop-ui`](vendor/skills/no-slop-ui/SKILL.md) | [LeoStehlik/no-slop-ui](https://github.com/LeoStehlik/no-slop-ui) | Building or reviewing dashboards, forms and tables, with a banned-pattern list against generic AI-styled UI. |
| [`simple-english`](vendor/skills/simple-english/SKILL.md) | [AminBlg/SimpleEnglish](https://github.com/AminBlg/SimpleEnglish) | Writing documentation, procedures, error messages and replies in plain English in the spirit of ASD-STE100. |

To add one, run `python3 vendor/scripts/vendor.py add <git-url>`, then `relink.py`.

### Meta

| Skill | Use it when | Effect |
|-------|-------------|--------|
| [`jp-upgrading-jp-skills`](skills/jp-upgrading-jp-skills/SKILL.md) | Updating jp-skills to the latest version, checking the installed version. Pulls the cached clone, migrates state, relinks harnesses. | Updates clone + symlinks |

## Versioning

`VERSION` at the repo root is the version source of truth (11.1.0). `CHANGELOG.md` records every release; v1.0.0 logs the breaking changes. Consumers pin trust to released versions, not `main`.

## Stable home

Canonical home `$JP_SKILLS_HOME`, else `$XDG_CONFIG_HOME/jp-skills`, else `~/.config/jp-skills` (Windows `%APPDATA%\jp-skills`): `config.json`, `storage.json`, `storage/` (private git clone), legacy `servers/`, `tmp/<skill>/`, `worktrees/<repo>/<branch>/`. Server state now lives in `storage/server-maintenance/ledger/<slug>.json`; each fact/event has a UTC timestamp. The storage repo is separate from this public skills checkout and has room for future skill namespaces. `tmp/` is scratch — the Framework tail (`skills/jp-cleanup/SKILL.md`, appended to every skill except `jp-cleanup` itself) clears your own scratch and persists record corrections at session end. `jp-pipeline` (and `jp-dark-factory` via `jp-pipeline`) creates isolated git worktrees under `worktrees/` grouped by repo, so `git worktree list` stays traceable in one place.

## Upgrading

Run the [`jp-upgrading-jp-skills`](skills/jp-upgrading-jp-skills/SKILL.md) skill: resolves the cached clone (`$JP_SKILLS_REPO` → `config.json` → ask once), `git pull --ff-only`, migrates pre-v1 server records, reconciles vendored jpstack against upstream pstack, relinks the five standard harness registries (plus jpstack agents into `~/.claude/agents`), and stamps `installed_version`. Hermes is checked only on explicit request. Every upgrade also checks private-storage migration: assume `gh` is installed and authenticated, ask once for the repo name (default `jp-skills-storage`), have the agent create/clone it privately, import and verify legacy records, then commit/reconcile/push. Migration is tracked separately from the installed skill version; legacy files remain recovery copies. See [private storage](skills/jp-server-maintenance/references/private-storage.md).

## Private ledger storage

Assume authenticated `gh`; the agent performs repository creation/cloning rather than asking the user to do it. The user chooses the private repo once, default `jp-skills-storage`. The shared cleanup tail executes `skills/jp-cleanup/scripts/post-run.py` after each run: commit changed ledgers, fetch, merge each fact/event by its timestamp, push and read back the remote SHA. Distinct operations survive concurrent hosts. Failures retain local work and report unsynchronized state; there is no force-push or blanket ours/theirs conflict resolution. This is a portable skill-tail hook, not an automatically installed harness-global hook; hard-killed runs recover on the next sync.

```sh
python3 skills/jp-cleanup/scripts/storage.py setup --repo <chosen-name-or-owner/repo>
python3 skills/jp-cleanup/scripts/storage.py migrate
python3 skills/jp-cleanup/scripts/post-run.py
python3 -m unittest discover -s tests -v
```

All new ledger data is timestamped; legacy import times are distinguished from unknown original operation times. Review old records for secrets before migration. Python 3.10+, git and authenticated `gh` are assumed for this storage backend. No extra runtime/profile installation is needed.

## Dependencies

Most skills are self-contained. External/runtime requirements:

| Skill | Requires |
|-------|----------|
| `jp-pipeline` | `jp-pr-review-toolkit` and `jp-code-simplifier` (this repo, linked), the `superpowers` plugin for `brainstorming` and `writing-plans` (`claude plugin install superpowers@claude-plugins-official`), `gh`, and an available Linear integration when the input is a ticket. |
| `jp-dark-factory` | Linear MCP, `gh`, and a worktree or VM pool. |
| `jp-server-maintenance` / configured storage cleanup | Python 3.10+, git and authenticated `gh`; a user-selected private storage repository. |
| `jp-dark-factory` (optional panes) | A terminal registered in `jp-workers`; otherwise uses in-process fan-out. |
| `jp-build-queue` | macOS or Linux, git, and Python 3.9 or newer as `python3`. |
| `jp-workers` | Python 3.11 or newer as `python3`. |
| `jp-project` | `jp-workers` and a terminal registered in it. |
| Startup | Bun, Python 3.11 or newer as `python3`, and a terminal registered in `jp-workers`. See the [Startup instructions](extensions/startup/README.md). |

## Install

Link a skill directory into the registry for each harness you use. Symlinks keep this repo as the single source of truth, so editing a skill here updates every linked harness.

| Harness | Registry |
|---------|----------|
| Claude | `~/.claude/skills/` |
| OpenCode | `~/.agents/skills/` |
| Codex | `~/.codex/skills/` |
| Pi | `~/.pi/agent/skills/` |
| Oh My Pi (`omp`) | `~/.omp/agent/skills/` |
| Hermes | `${HERMES_HOME:-~/.hermes}/skills/` (selected profile only) |

## Link A Skill

```bash
skill='jp-<skill-name>'
[ -f "skills/$skill/SKILL.md" ] || exit 1
for registry in "$HOME/.claude/skills" "$HOME/.agents/skills" \
  "$HOME/.codex/skills" "$HOME/.pi/agent/skills" "$HOME/.omp/agent/skills"; do
  mkdir -p "$registry" || continue
  dest="$registry/$skill"
  if [ -e "$dest" ] || [ -L "$dest" ]; then
    printf 'Preserved existing entry; verify target: %s\n' "$dest"
  else
    ln -s "$PWD/skills/$skill" "$dest"
  fi
done
```

## Link Everything

```bash
for d in skills/*/; do
  skill="${d%/}"
  skill="${skill#skills/}"
  [ -f "skills/$skill/SKILL.md" ] || continue
  for registry in "$HOME/.claude/skills" "$HOME/.agents/skills" \
    "$HOME/.codex/skills" "$HOME/.pi/agent/skills" "$HOME/.omp/agent/skills"; do
    mkdir -p "$registry" || continue
    dest="$registry/$skill"
    if [ -e "$dest" ] || [ -L "$dest" ]; then
      printf 'Preserved existing entry; verify target: %s\n' "$dest"
    else
      ln -s "$PWD/skills/$skill" "$dest"
    fi
  done
done
```

Restart `omp` after adding or removing skills so discovery runs again. Hermes is optional and is not touched by these commands; when explicitly requested, link to its selected profile's registry and use `/reload-skills` or start a new session. Preserve real directories rather than overwriting them.

## Verify A Link

```bash
ls -la ~/.claude/skills/<skill-name>
ls -la ~/.agents/skills/<skill-name>
ls -la ~/.codex/skills/<skill-name>
ls -la ~/.pi/agent/skills/<skill-name>
ls -la ~/.omp/agent/skills/<skill-name>
ls -la "${HERMES_HOME:-$HOME/.hermes}/skills/<skill-name>"
```

## Unlink A Skill

```bash
rm ~/.claude/skills/<skill-name>
rm ~/.agents/skills/<skill-name>
rm ~/.codex/skills/<skill-name>
rm ~/.pi/agent/skills/<skill-name>
rm ~/.omp/agent/skills/<skill-name>
rm "${HERMES_HOME:-$HOME/.hermes}/skills/<skill-name>"
```

Removing a symlink does not remove the source skill directory.

## Repo Layout

```text
jp-skills/
  VERSION                 # Version source of truth
  CHANGELOG.md            # Release record; v1.0.0 logs the breaking changes
  skills/jp-cleanup/SKILL.md # Terminal shared skill, no tail
  shared/cleanup.md       # Archival pointer only
  skills/<skill-name>/
    SKILL.md              # Main reference (required), ends with Framework tail
    <supporting files>    # Only for heavy reference or reusable tools
  docs/
    superpowers/          # Upstream reference material
  vendor/
    registry.json         # Source, pinned commit and content hash per vendored skill
    scripts/vendor.py     # add, status, update, sync, verify, remove
    skills/<name>/        # Unmodified upstream copy; never edit by hand
    licenses/             # Upstream root license when the skill directory has none
```

## Adding A Skill

New skills use a `jp-` name and directory and follow the same shape: one directory, one `SKILL.md` with `name` + `description` frontmatter ending in the Framework tail (`../jp-cleanup/SKILL.md`), supporting files only when the main reference would exceed ~500 words. Add one row to the category table above; breaking changes go in `CHANGELOG.md` with a `VERSION` bump.

## Harness Notes

Skill instructions are written as generic actions. Each harness maps actions such as dispatching agents, asking the user, reading files, searching files, editing files, and running commands to its native tools.

Pane orchestration is optional for ordinary skills. `jp-dark-factory` supports a terminal registered in `jp-workers` or in-process fan-out; only the principal controls panes created by its run. Startup has separate runtime admission requirements described below.

Startup uses one manager and coordinator, an on-demand PA for questions, and independent pipeline or hotfix runs. It requires Bun, Python 3.11 or newer, the companion, a supported manager harness, a terminal registered in `jp-workers`, and an OMP worker. Linking skills alone does not install the runtime. See [install, boot, migration and tool contracts](extensions/startup/README.md). Existing nonterminal work requires reconciliation with its original owner; the separate-root importer preserves and quarantines it. Earlier [live acceptance evidence](docs/startup-v7/acceptance.md) describes the historical crew runtime, not the new manager-led path.

Oh My Pi surfaces linked skills as namespaced slash commands: type `/skill:` (e.g. `/skill:jp-pipeline`), not `/<skill-name>`. Restart `omp` after linking so startup discovery picks them up.
