---
name: pre-send-check
description: Last check before a file goes to someone else. Use before sending, attaching, uploading or printing an offer, invoice, contract, letter, design or export, and when someone says "send it to the client", "sent the wrong file", "the old version went to the client", "wrong customer name in the document", "the attachment does not open".
---

# Pre-send check

A sent file cannot be taken back. Go through these steps in order.

1. **What, to whom, for what use?** The exact path, the recipient, and whether it will be
   read on screen, printed or edited. If the file or the recipient is unclear, ask one
   question. Do not choose between two similar files yourself.

2. **Run the check** with the recipient and the facts that must be in the file:

   ```
   backstop.py presend offer-v3.pdf --recipient "Weber" --recipient "Nordlicht GmbH" \
     --expect "Nordlicht GmbH" --expect "1.290,00" --forbid "Name of another customer"
   ```

   The tool is `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/backstop.py"`; if that path was not
   filled in, use `scripts/backstop.py` in the agent-backstop checkout.
   - Take the `--expect` values from the order or the user's message, not from the file.
   - If the file was made from an older one, `--forbid` the previous customer's name.
   - `FAIL`: do not send. Fix it and run the check again.
   - `WARN  latest`: a newer file with a similar name exists. Find out which one is meant.

3. **Open the file the way the recipient will**: the PDF as pages, the page in a browser,
   the image at full size. Look at every page for cut-off text, missing images, wrong
   language, wrong logo. The tool does not see any of that.

4. **Check the message too**: recipient's address, attachments named in the text, spelling
   of the name.

5. **Get the user's confirmation** for this file and this recipient, in one short message:
   file name, recipient, total or date, warnings. An earlier "yes" for another version
   does not count.

6. **Only then send**, the same file that was checked. If it was exported again, start over
   at step 2.

Report what was sent, to whom, and what was not checked.
