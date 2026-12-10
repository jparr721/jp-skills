# $name

Created $created. The lead reads this file at the start of each session. The operator and the lead keep it current.

## Goal

$goal

## Repositories

Workers start in the first folder below. List each other repository that tasks change. Give its path, its base branch and the skill that carries code tasks in it.

- `$workdir`: base branch `main`. Use `jp-hotfix` for a small fix and `jp-pipeline` for a ticket or a feature.

## Rules

- Workers change files only inside their own worktree.
- Workers never merge to the base branch unless the brief says so.
- Add each standing rule from the operator here, one rule per line.

## Bar for done

- The work meets the goal of its brief.
- The tests of the repository pass.
- The report names the branch, the commits or the pull request.

## Worker defaults

- Agent: `claude`. The lead passes it as `--agent` to `workers.py spawn`.
- Model: the default of the agent. If you name a model here, the lead passes it as `--model`.
- Terminal: the detected terminal. If you name a registered terminal here, the lead passes it as `--terminal`.
- Environment: none. Each `NAME=VALUE` here becomes one `--env` option.
- Extra flags: none. If `workers.py spawn` has an option for a flag, the lead passes that flag.
