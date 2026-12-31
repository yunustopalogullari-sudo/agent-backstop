---
name: snapshot-and-restore
description: Undo what a shell command did to the project's files. Use when someone says "undo what the agent did", "the agent deleted my files", "git reset --hard wiped my work", "restore the previous version", "my changes are gone", "rewind does not cover bash changes", or before a risky command such as a bulk rename, a mass sed or a cleanup.
---

# Snapshot and restore

With the plugin enabled, a hook records the whole working tree before every shell
command that may change files. Snapshots live in the project's own git repository
under `refs/backstop/`; the index, stash and branches are not touched. The newest
100 are kept. In a folder without git, only the files named in the command are
copied, to `.backstop/`.

The tool is `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/backstop.py"`, written `backstop.py`
below. If that path was not filled in, use `scripts/backstop.py` in the agent-backstop
checkout. Run it inside the project.

## Getting files back

1. **Stop changing files.** Do not try to repair the damage by hand first.
2. `backstop.py list` shows time, the command that followed, and how many files differ now.
   Pick the last snapshot from *before* the damage. Its reason is usually the command
   that did it.
3. `backstop.py diff ID` lists what changed since. Add `--patch` for the lines.
4. `backstop.py restore ID --dry-run` prints the plan. Show it to the user if anything
   in it is unexpected.
5. `backstop.py restore ID` for everything, or `backstop.py restore ID path/to/file` for
   less. Prefer the smallest set of paths that solves the problem: a full restore also
   takes back good changes made since.
6. Read the output. `NOT restored` means just that. Then open one of the files.

A restore first records the current state and prints the command that undoes it. Files
created after the snapshot are left in place and listed; `--delete-new` removes them.
Ask before using it.

## Before a risky command

`backstop.py snapshot --reason "before renaming the images"`. Outside git, name the
files: `backstop.py snapshot --paths notes.txt images`.

## What it does not cover

Say so plainly instead of promising a recovery:

- files that git ignores (`.env`, build output, local databases)
- nested git repositories and submodules, and untracked files over 50 MB
- anything outside the project folder, databases, servers, other remote systems
- which files were staged, and where branches pointed (`git reflog` helps there)
- changes made before the first snapshot, or by a command the hook reported as
  "no snapshot was taken"

If there is no snapshot, look at `git stash list`, `git reflog`, `git fsck --lost-found`,
the editor's local history and system backups before telling the user that work is lost.
