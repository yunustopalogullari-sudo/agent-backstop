# Contributing

## The most useful reports

1. **A command that slipped through**: it changed files and no snapshot was taken, or it
   did damage a snapshot cannot undo and you were not asked. Send the exact command.
2. **A false alarm**: you were asked about a harmless command, or `scan` reported text
   that is not a placeholder. Send the exact text, with a little of what surrounds it.

There is an [issue form](https://github.com/yunustopalogullari-sudo/agent-backstop/issues/new/choose)
for each. Replace names, tokens and addresses before posting, but keep the shape of the text.

## Running the tests

```
python3 -m unittest discover -s tests -v
```

Python 3.9 or newer and git are enough. The tests use temporary folders and no network.
One test needs `pdftotext` and `pdfinfo` and is skipped without them.

## Changing the code

- One file, `scripts/backstop.py`, standard library only, no network access.
- Every pattern gets a test that it matches and a near miss that it must not match. The
  tables are `CASES`, `test_ask_hits` and `test_ask_near_misses` in `tests/test_backstop.py`.
- The hook must not get in the way: an internal error ends in exit code 0.
- When it is unclear whether a command changes files, take the snapshot. When it is
  unclear whether to interrupt the user, do not.
- Nothing may be overwritten or deleted that has not been saved first.
- Add a line to `CHANGELOG.md`.
