# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.0] - 2026-12-31

### Added

- `snapshot`, `list`, `diff` and `restore`: records the working tree of a git repository
  under `refs/backstop/` without touching the index, stash or branches. Outside git it
  copies the named files to `.backstop/`.
- Claude Code hook before Bash commands: takes a snapshot when a command may change files,
  and asks first for a short list of commands that a snapshot cannot undo.
- Claude Code hook on stop: runs the project's own `verify` command when files changed
  since the last passing run. Off until `.backstop.json` names a command.
- `scan`: finds placeholders and sample data in text, HTML, Office files, and PDF when
  `pdftotext` is installed.
- `presend`: checks that a file opens, is the latest version, contains what it must and
  is addressed to the right person.
- Four skills: `snapshot-and-restore`, `verify-before-done`, `no-placeholders`,
  `pre-send-check`.

[0.1.0]: https://github.com/yunustopalogullari-sudo/agent-backstop/releases/tag/v0.1.0
