---
name: verify-before-done
description: No "done" without evidence produced after the last change. Use before reporting a task as finished, fixed or working, and when someone says "it said done but it does not work", "the tests were not run", "it claims it fixed it", "did you actually check", or wants the agent held back from stopping while tests fail.
---

# Verify before done

**Rule: do not say done, fixed, working or tested unless you have evidence that was
produced after the last change.** Any later edit, however small, makes older evidence void.

## What counts as evidence

| Work | Evidence | Not evidence |
|---|---|---|
| Code | The project's test, build or run command, its exit code, and the lines of output that matter | "This should work", tests that passed before the last edit, a type check for a behaviour change |
| Bug fix | The original failure reproduced first, then the same steps without it | A plausible cause and an edited line |
| Web page | The page opened in a browser at the real address and looked at, on a small screen too; the changed control used once | Status code 200, the HTML source |
| Document | The final file opened as the reader will open it, every page looked at | The script that made it ran without an error |
| Deployment | The live system answering with the new version | The upload finished |

## How to report

1. What was changed.
2. The command that was run or the page that was opened, and what it showed.
3. **What was not verified, and why.** "I could not test the payment step, there are no
   test credentials here" is a good sentence. Leaving it out is not.

If the check fails, say that it fails. Do not weaken the check, skip the test or narrow
the claim until it sounds true.

## Automatic check when the agent stops

The plugin's stop hook does nothing until the project opts in. Put a `.backstop.json` in
the project root:

```json
{ "verify": "npm test", "timeout": 120, "max_blocks": 2 }
```

When files changed since the last passing run, the hook runs the command. If it fails,
the agent gets the last 40 lines and keeps working. After `max_blocks` blocks in a row it
may stop, and the user sees that verification is still failing.

- Choose a command that is quick and fails for real problems. Ask the user which one if
  the project does not make it obvious.
- Run it once yourself before adding the file.
- Never edit `verify` to get past a failure. That is the user's decision.
- The hook proves that this command passed, nothing more. The table above still applies.
