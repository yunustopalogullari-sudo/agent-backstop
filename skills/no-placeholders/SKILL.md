---
name: no-placeholders
description: Keep placeholders, sample data and invented facts out of anything that is handed over. Use when writing or finishing a website, legal notice, offer, invoice, letter, CV or product text, and when someone says "placeholder text left in", "lorem ipsum went live", "made-up data", "invented numbers", "where did this phone number come from".
---

# No placeholders, no invented facts

**Rule: every name, number, price, address, measurement and date in a deliverable comes
from a source you can point to** — a file, the user's message, a page you fetched. If there
is no source, it is an assumption: mark it and report it.

## While writing

- Collect the facts first. List the ones that are missing and ask for them in one message.
- **Never guess a legal or contact field**: company name, owner, address, phone, e-mail,
  tax or register number, bank details, licence. A plausible value is worse than a gap,
  because nobody notices it.
- Do not invent reviews, customer names, statistics, opening hours, delivery times or
  certifications to make a layout look complete. Leave the section out.
- If a gap has to stay for now, write `TODO: owner name`, so that the scan finds it.
  Do not fill it with realistic sample data, which no scan can find.

## Before handing over

Run the scan on what is being delivered: the built page or the exported file, not only its
source. The tool is `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/backstop.py"`; if that path was
not filled in, use `scripts/backstop.py` in the agent-backstop checkout.

```
backstop.py scan public/ offer.docx
```

It finds bracketed fields, template variables, lorem ipsum, sample people and companies,
example domains, dummy phone numbers and IBANs, TODO marks and empty fill lines, in text,
HTML, Word, Excel, PowerPoint, and in PDF when `pdftotext` is installed. Exit code 2
means something was found.

For each finding:

1. Replace it from a source, or ask the user for the value.
2. If it is meant to be there, add `backstop: ignore` on the line or the path to
   `.backstopignore`. Do not ignore a finding because the value is unknown.
3. Scan again.

"not scanned" in the output means the file still has to be read by eye.

## What the scan cannot see

It matches patterns. A wrong price, an invented name or a real-looking phone number passes.
So go through the names, numbers and dates once and name the source of each. Report the
ones without a source as assumptions.
