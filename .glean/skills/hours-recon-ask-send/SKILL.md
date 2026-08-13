---
name: hours-recon-ask-send
description: Send reviewed brokering asks from the local Hours Recon ask outbox through the user's authenticated Slack identity. Use when the user says "send pending Hours Recon asks," "send the queued hours asks," or asks to process the Hours Recon brokering outbox.
---

# Hours Recon Ask Send

Deliver requests for delivery capacity that the user already reviewed and explicitly queued in the local Hours Recon dashboard ("can you take 7.3h on this client in the week of Sep 7"). The local app never stores Slack credentials and never sends anything itself.

This is a separate queue from `hours-recon-slack-send`. That one carries data-quality remediation handoffs; this one carries asks for hours. Never process one queue with the other's command.

## Preconditions

- Work in the Hours Recon repository root.
- The local dashboard must be running, normally at `http://127.0.0.1:8765`.
- Treat the user's request to **send pending/queued Hours Recon asks** as the final send instruction only for items currently returned by the pending outbox.
- Never send an item with status `sending`, `needs_review`, `sent`, or `cancelled`.
- Never modify the queued `message_text`. It is the exact body reviewed in the dashboard, it is derived only from reconciled hours, and it already contains the required Glean Pi attribution.

## Workflow

1. List pending asks:

   ```bash
   python3 scripts/hours_recon_ask_outbox.py list --status pending
   ```

2. If there are no pending asks, tell the user and stop.
3. Process items **sequentially**, never in parallel. Several asks may name the same person; sending them one at a time keeps a failure attributable.
4. Resolve `recipient_query` exactly:
   - A Slack user ID can be used directly.
   - For a name, email, or `@handle`, call `glean_Slack_MCP_slack_search_users`. Require one unambiguous exact user and use its `user_id` as `channel_id`.
   - For `#channel`, call `glean_Slack_MCP_slack_search_channels`. Require one exact channel.
   - If resolution is ambiguous or absent, leave the ask pending, report the problem, and continue to the next item. Never guess: an ask sent to the wrong colleague is worse than an ask not sent.
5. Immediately before the external send, atomically claim the item using the `id` and `version` from the list response:

   ```bash
   python3 scripts/hours_recon_ask_outbox.py claim <outbox_id> --version <version>
   ```

   Re-read `message_text`, `recipient_query`, and the incremented `version` from the claim response. If claiming fails, do not send.
6. Call `glean_Slack_MCP_slack_send_message` exactly once with:
   - `channel_id`: the resolved user or channel ID.
   - `message`: the claimed `message_text`, unchanged.
   - `_user_goal`: the user's exact request from this turn.
7. Only after Slack MCP returns a real message permalink, record delivery with the claimed item's incremented version:

   ```bash
   python3 scripts/hours_recon_ask_outbox.py sent <outbox_id> --version <claimed_version> --recipient-id <resolved_id> --permalink <slack_permalink>
   ```

8. If the send call errors or its result is uncertain, do **not** retry. Mark it for review so a later run cannot duplicate it:

   ```bash
   python3 scripts/hours_recon_ask_outbox.py uncertain <outbox_id> --version <claimed_version> --error "<short error>"
   ```

9. If Slack confirms delivery but recording the permalink fails, report the permalink and the audit failure. Do not resend.
10. To reconcile a `needs_review` ask in a later turn:
    - If the user finds the delivered message, use its real permalink with `sent`; completion accepts `needs_review` items.
    - Retry only after the user explicitly confirms they checked Slack and no copy was delivered:

      ```bash
      python3 scripts/hours_recon_ask_outbox.py retry <outbox_id> --version <version> --confirmed-not-delivered
      ```

11. Report each recipient, the hours and week asked for, the client, and the Slack link.

## Safety rules

- Queueing in the dashboard is not delivery; never describe it as sent.
- A claimed item is excluded from future pending runs, so a crash or an ambiguous tool result cannot cause a duplicate ask.
- Never reset `needs_review` to pending unless the user explicitly confirms Slack was checked and nothing was delivered.
- Do not read private Slack messages to resolve a recipient. Directory and channel search only.
- Do not negotiate on the user's behalf. Send the ask, report the reply channel, and stop; agreeing to a different week is the user's decision.
- An accepted ask does not change any reported hours. Only a subsequent Hours Recon refresh, once the time is actually logged in Rocketlane, moves a number.
- The `sent` API accepts only HTTPS `*.slack.com` permalinks and records the message digest rather than altering the reviewed body.
