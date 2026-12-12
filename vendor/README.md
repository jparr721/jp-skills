# Vendored skills

This directory holds third-party skills as unmodified copies. Files are read as raw git blobs, so upstream `.gitattributes` and local git configuration do not change them. Each copy is one directory of an upstream git repository at a pinned commit. `registry.json` records the repository, the tracked branch, the directory, the commit and a content hash for each skill.

Never edit a file under `skills/`. If you want a change, write a jp- skill or ask upstream. `vendor.py verify` fails on any local edit, and the test suite runs it.

## Commands

```sh
python3 vendor/scripts/vendor.py add <git-url> [--path DIR] [--name NAME] [--ref BRANCH]
python3 vendor/scripts/vendor.py status [NAME...]
python3 vendor/scripts/vendor.py update [NAME...]
python3 vendor/scripts/vendor.py sync [NAME...]
python3 vendor/scripts/vendor.py verify
python3 vendor/scripts/vendor.py remove NAME
python3 skills/jp-upgrading-jp-skills/scripts/relink.py --repo .
```

- `add` clones the repository under `<jp-skills home>/cache/vendor/`. It uses the root `SKILL.md`, or the only `SKILL.md` in the tree. If there are several, pass `--path`. The skill name comes from the `SKILL.md` frontmatter.
- `status` lists the upstream commits since the pin that touch the skill directory.
- `update` moves the pin to the head of the tracked branch and replaces the whole directory. Read `git diff --cached -- vendor` before you commit, because the files are prompts and scripts from a third party. To reject an update, run `git restore --source=HEAD --staged --worktree -- vendor`.
- `sync` writes the files again at the pinned commit. Use it to undo a local edit.
- `add`, `update`, `sync` and `remove` stage their changes in git. Upstream files that a `.gitignore` matches are staged too, so a fresh clone still verifies.
- An unreachable upstream fails only its own skill. The command reports it and exits nonzero after the other skills run.
- `remove` deletes the copy and its entry. Run `relink.py` after it to drop the links.

After `add` or `remove`, run `relink.py` so every harness registry matches. Vendored skills link unprefixed. A name that collides with a jp- or jpstack skill is refused.
