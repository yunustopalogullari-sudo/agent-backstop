# agent-backstop

**Four mechanical checks for the mistakes AI coding agents make most often, so that nobody has to rely on the agent being careful.**

[![test](https://github.com/yunustopalogullari-sudo/agent-backstop/actions/workflows/test.yml/badge.svg)](https://github.com/yunustopalogullari-sudo/agent-backstop/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)

![Terminal session: a file is deleted, restored from a snapshot, and a scan finds three placeholders](docs/demo.svg)

| The problem | What the backstop does | Command |
|---|---|---|
| "The agent ran `rm` / `git reset --hard` and my work is gone." | Records the whole working tree before every shell command that may change files. Brings back one file or all of them. | `backstop.py list`, `restore` |
| "It said done, but the tests fail." | When the agent wants to stop, runs your own test command if files changed since it last passed. A failure goes back to the agent. Opt-in. | `.backstop.json` |
| "The site went live with `[E-Mail-Adresse]` in the legal notice." | Scans text, HTML, Office files and PDFs for placeholders and sample data. | `backstop.py scan` |
| "The old version went to the client, with another customer's name in it." | Before sending: does the file open, is there a newer one, is everything in it that must be, and is it addressed to the right person? | `backstop.py presend` |

The third row is a real case: the legal notice of a live business site still contained `[Inhaber]` (owner) and `[E-Mail-Adresse]`.

One Python file, standard library only, no network access.

## Quick start

You need git and Python 3.9 or newer. This plays through what the hook does, by hand:

```bash
git clone https://github.com/yunustopalogullari-sudo/agent-backstop
alias backstop="python3 $PWD/agent-backstop/scripts/backstop.py"
```

A real session, in a repository with one committed file and one new file, `prices.md`, that git does not know yet. The second command stands in for Claude Code, which sends the hook this JSON (shortened here) before it runs `rm`:

```console
$ git status --short
?? prices.md
$ echo '{"tool_name":"Bash","cwd":"'"$PWD"'","tool_input":{"command":"rm prices.md"}}' | backstop hook pre-bash
$ rm prices.md
$ backstop list
ID                  LOCAL TIME        DIFFERS  REASON
20261231T142852Z-1  2026-12-31 15:28        1  rm prices.md
$ backstop restore latest --dry-run
would restore (1):
  prices.md
dry run, nothing was changed
$ backstop restore latest
restored (1):
  prices.md
undo this restore: backstop.py restore 20261231T142853Z-1 --delete-new
$ cat prices.md
Prices from 1 January
$ git status --short
?? prices.md
```

The hook prints nothing when all is well. `prices.md` was never committed or staged, so git alone could not have brought it back.

## Install

**Claude Code**, as a plugin with hooks and skills:

```
/plugin marketplace add yunustopalogullari-sudo/agent-backstop
/plugin install agent-backstop@agent-backstop
```

Snapshots work from then on. The stop check waits for a [`.backstop.json`](#configuration).

**Any other agent, or by hand:** copy the folders in `skills/` into the agent's skills directory, keep a clone of this repository, and run `scripts/backstop.py` directly. The skills tell the agent when to use which command. Without a hook, snapshots happen only when somebody runs `backstop.py snapshot`.

**Claude Code without the plugin:** add the hooks to `~/.claude/settings.json` or to a project's `.claude/settings.json`, with the path of your clone:

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          { "type": "command", "command": "python3",
            "args": ["/path/to/agent-backstop/scripts/backstop.py", "hook", "pre-bash"], "timeout": 10 }
        ]
      }
    ],
    "Stop": [
      {
        "hooks": [
          { "type": "command", "command": "python3",
            "args": ["/path/to/agent-backstop/scripts/backstop.py", "hook", "stop"], "timeout": 600 }
        ]
      }
    ]
  }
}
```

## The commands

```bash
backstop.py snapshot --reason "before the big rename"
backstop.py list
backstop.py diff ID [PATH...] [--patch]
backstop.py restore ID [PATH...] [--dry-run] [--delete-new]
backstop.py scan public/ offer.docx
backstop.py presend offer.pdf --recipient Weber --expect "1.290,00" --forbid "Name of another customer"
```

Every command takes `--json`. Exit codes: 0 all right, 1 wrong usage, 2 a check failed. `ID` can be `latest`.

`latest` is simply the newest snapshot. Each snapshot is taken *before* the command shown in its
reason, so if other shell commands ran after the damage, `latest` may already contain it: run `list`
and pick the snapshot whose reason is the command that did the damage.

**Snapshots** are git commits under `refs/backstop/` in the same repository. They are written through a temporary index, so your index, stash, branches and files stay as they are. The newest 100 are kept, and an unchanged tree is not recorded twice. A restore first records the present state and prints the command that undoes it. Files made after the snapshot are left alone unless you pass `--delete-new`. In a folder without git, the files named in the command are copied to `.backstop/`.

**Questions.** For a few commands a snapshot is no help, and the hook asks you first:

- recursive deletes outside the project (`/`, `~`, `..`, other absolute paths, except inside the temporary folder), or of `.git` itself
- force pushes to the default branch
- `git clean -x`, which also deletes ignored files such as `.env`
- erasing or overwriting disks (`diskutil erase…`, `mkfs`, `dd of=/dev/…`)
- `DROP DATABASE`, `DROP TABLE`, `DROP SCHEMA` and `TRUNCATE` in a database client

`rm -rf node_modules` and `rm -rf ./build` inside the project run without a question. In a non-interactive run (`claude -p`) nobody can answer a question, so there Claude Code denies the command instead.

## Configuration

`.backstop.json` in the project root. All keys are optional:

```json
{
  "verify": "npm test",
  "timeout": 120,
  "max_blocks": 2,
  "snapshot_seconds": 3,
  "max_files": 50000,
  "max_file_mb": 50
}
```

| Key | Meaning |
|---|---|
| `verify` | Command the stop check runs. Without it there is no stop check. |
| `timeout` | Seconds before the command counts as failed. At most 570. |
| `max_blocks` | How many times in a row the agent is sent back. After that it may stop, and you are told that verification still fails. |
| `snapshot_seconds`, `max_files` | Above these limits the hook gives up, lets the command run and says that there is no snapshot. |
| `max_file_mb` | Larger untracked files are left out of snapshots. `restore` cannot bring them back. |

The stop check runs `verify` in a shell. In a repository you did not write, read this file first.

`.backstopignore` keeps paths out of `scan`, one pattern per line:

```
templates/
docs/examples
*.draft.md
```

A single line is skipped when it contains `backstop: ignore`, for example in an HTML comment.

To remove all snapshots of a repository:

```bash
git for-each-ref --format='delete %(refname)' refs/backstop | git update-ref --stdin
```

## Symptoms this addresses

- "undo what the agent did", "the agent deleted my files", "git reset --hard wiped my work", "restore previous version", "rewind does not cover bash changes"
- "it said done but it does not work", "tests were not run", "claims it fixed it"
- "placeholder text left in", "lorem ipsum went live", "made-up data", "invented numbers"
- "sent the wrong file", "old version went to the client", "wrong customer name in the document"

## How it differs from blocking commands

There are good tools that block destructive commands, and others that take snapshots. Blocking alone has two gaps: a list never contains every way to lose a file, and an agent that is refused `rm` can do the same with `mv`, a redirect or a script. So this package turns it around. It does not judge most commands. It records first, lets them run, and makes going back cheap. It interrupts only where going back is impossible.

Claude Code's own [`/rewind`](https://code.claude.com/docs/en/checkpointing) is the first thing to try after a bad edit. By its documentation it does not track a file that only Bash commands changed, and that is the gap the snapshots fill.

The placeholder scan and the pre-send check are about something else: work that is finished, looks right and is wrong.

## What it does not do

- **It guesses which commands change files.** Commands known to be read-only are skipped and everything else gets a snapshot. The questions work the other way round: only clear cases are caught. `rm -rf $DIR`, a delete inside a script, a remote `rsync --delete` or a command sent over `ssh` are not.
- **Snapshots cover the project tree only.** Not ignored files, not nested repositories or submodules, not databases, servers or anything outside the folder. What was staged is not recorded either.
- **Large repositories can exceed the time limit.** Then there is no snapshot, and the hook says so. A folder with tens of thousands of files that were never committed is the typical case.
- **The stop check is as good as your `verify` command.** It proves that this command passed. An agent that edits the tests or `.backstop.json` can get past it.
- **The placeholder scan is pattern matching.** It finds `[Name]`. It does not find a wrong price or a plausible invented phone number. It also reports things that are meant to be there.
- **`presend` does not look at the page.** It cannot see cut-off text or a wrong logo. Open the file.
- **The hooks follow Claude Code's documented hook contract only.** They were run in live Claude Code sessions (version 2.1.358, non-interactive `claude -p`): snapshot before a delete, the question for a delete outside the project, and a stop check that sent a failing test back until the agent fixed it. They have not been tested with other agents or in long interactive sessions. The commands themselves need nothing but Python and git. Windows is untested.

Snapshots appear in `git log --all`; use `git log --exclude='refs/backstop/*' --all` to hide them. `git push` does not send them, `git push --mirror` does.

## Contributing

The most useful reports are a command that should have been recorded or asked about and was not, and a placeholder false alarm, each with the exact text. See [CONTRIBUTING.md](CONTRIBUTING.md). For vulnerabilities see [SECURITY.md](SECURITY.md).

## Licence

[MIT](LICENSE) © 2026 Yunus Emre Topaloğulları
