---
name: hours-recon-client-email-send
description: Send reviewed client sync requests and outstanding-item follow-ups from the local Hours Recon outreach outbox through the user's authenticated Gmail identity. Use when the user says "send pending Hours Recon client emails," "send the queued client follow-ups," or asks to process the client-email outreach outbox.
---

# Hours Recon Client Email Send

Deliver client emails that the user reviewed and explicitly queued in the Weekly Planner. These are external communications. The local app never stores Gmail credentials and never sends email itself.

## Preconditions

- Work in the Hours Recon repository root with the dashboard running at `http://127.0.0.1:8765`.
- Treat the user's request to **send pending/queued Hours Recon client emails** as final send authorization only for items currently returned by the pending email outreach outbox.
- Never send an item in `sending`, `needs_review`, `sent`, or `cancelled`.
- Never add, remove, or substitute recipients. Never modify `subject` or `body_text`.
- The queued body already includes `— sent via Glean Pi`; do not add a second attribution.

## Workflow

1. List pending client emails:

   ```bash
   python3 scripts/hours_recon_outreach_outbox.py list --channel email --status pending
   ```

2. If there are none, tell the user and stop. Otherwise, state how many emails will be sent and list every recipient before the first send.
3. Verify the sender once with `GMAIL_GET_PROFILE`. If it is not the mailbox the user intends to use, stop before claiming anything.
4. Process emails sequentially. Immediately before each Gmail call, claim it:

   ```bash
   python3 scripts/hours_recon_outreach_outbox.py claim <outbox_id> --version <version>
   ```

5. Re-read `recipients`, `subject`, `body_text`, and the incremented `version` from the claim result. If the claim fails, do not send.
6. Send exactly once with the Gmail MCP send tool using the claimed recipients, subject, and plain-text body unchanged.
7. Only after Gmail returns a real message ID, record delivery:

   ```bash
   python3 scripts/hours_recon_outreach_outbox.py sent <outbox_id> --version <claimed_version> \
     --provider-message-id <gmail_message_id>
   ```

8. If Gmail errors or delivery is uncertain, do not retry. Mark the item for review:

   ```bash
   python3 scripts/hours_recon_outreach_outbox.py uncertain <outbox_id> --version <claimed_version> --error "<short error>"
   ```

9. If Gmail confirms delivery but recording the message ID fails, report the provider ID and audit failure. Do not resend.
10. Reconcile `needs_review` later by either recording a found delivered message ID or, only after the user explicitly confirms the mailbox was checked and no copy exists, retrying:

    ```bash
    python3 scripts/hours_recon_outreach_outbox.py retry <outbox_id> --version <version> --confirmed-not-delivered
    ```

11. Return a concise result listing recipients, subjects, and Gmail message IDs.

## Safety rules

- A dashboard queue action is not delivery.
- `external_email_enabled=true` and a configured contact were required to queue, but re-read every recipient anyway.
- A claimed row is excluded from pending runs; never work around this to retry automatically.
- Do not infer a missing address from Gmail, Salesforce, Slack, or another client account.
- If a recipient or message looks wrong, stop and have the user remove the item from the queue and correct `config/client_contacts.json`.
