# Security

## Reporting a vulnerability

Please do not open a public issue. Use **Report a vulnerability** on the repository's
[Security tab](https://github.com/yunustopalogullari-sudo/agent-backstop/security), which
opens a private report. Include the version, the command or file that triggers the
problem, and what happens.

Fixes go into the latest version only.

## What to know when using it

- **`.backstop.json` can run a command.** The stop hook executes its `verify` value in a
  shell with your permissions. Read that file before you work in a repository you did not
  write, as you would read its build scripts.
- **It is a safety net, not a sandbox.** The hook reads shell commands with simple rules. A
  command that is built at run time or hidden in a script is not recognised.
- **Snapshots contain your files.** They are ordinary git objects in the same repository.
  A normal `git push` does not send them, `git push --mirror` does. A secret that was in an
  unignored file stays in the snapshots until they are removed (see the README).
- The tool makes no network connections. A `verify` command may.
