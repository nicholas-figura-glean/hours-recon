---
name: hours-recon-plan-hours
description: Turn the local Hours Recon planning brief into concrete, context-grounded session proposals using Glean workplace context. Use when the user asks how to use, spend, burn down, or plan their remaining professional-services hours, or asks for a cross-account time plan.
---

# Hours Recon Hour Planning

The dashboard knows how many hours must land each week and which clients starve
if they do not. It does not know what work those hours should buy. That answer
lives in Gong calls, Slack threads, account plans, and open customer asks, which
only the authenticated Glean Pi session can read.

Your job is to join the two and propose a plan the user reviews locally. You are
not booking anything, messaging anyone, or writing to any source system.

## Workflow

### 1. Get the brief

```bash
python3 scripts/hours_recon_planning.py brief --window 8w
```

Ask the user for their realistic weekly capacity when they have not said, then
re-read the brief with it. It changes the request fundamentally:

```bash
python3 scripts/hours_recon_planning.py brief --weekly-hours 6
```

- Without capacity, the plan answers **"how do I land everything"**.
- With capacity, the plan answers **"what do I sacrifice"**, and
  `accounts[].at_planned_capacity` already names who starves.

The brief is deterministic and contains only reconciled facts. Treat
`portfolio.required_weekly_hours` as the shared-calendar requirement and
`portfolio.binding_deadline` as the constraint that actually decides the plan.
Never recompute these yourself.

Each account also carries `adoption_os`: the Adoption OS phases this account has
under-received, with the named activities for each. That is your menu. It tells
you *what kind* of session the hours are supposed to buy before you go looking
for evidence of what the client wants.

### 2. Gather real context per account

Work the accounts in `first_deadline` order; the brief is already sorted that
way. Prioritise accounts whose `at_planned_capacity.state` is `starved` or
`partly_served`, and accounts whose `verdict` is `behind` or `unreachable`.

For each, search Glean for evidence of what the client actually wants. Vary the
angle rather than repeating one query:

- Recent calls and meeting notes naming the account (`app: gong`, transcripts).
- Slack channels for the account: open asks, blockers, unanswered requests.
- Account plans, success plans, QBR decks, and mutual action plans.
- Open Jira/Linear items or escalations tied to the account.
- The `recent_activity.categories` in the brief: what the team already delivers.

Use `glean_search` for this. Where a project owner email appears in the brief,
that person is the likeliest source of an unmet ask.

**Ground every proposal in something you actually found.** If an account has no
retrievable context, say so and propose the smallest safe next step (a scoping
or discovery session), rather than inventing a programme of work.

### 2b. Cross the menu with the evidence

The brief says which phase is short; your search says what the client cares
about. A good session sits in both. Prefer a named activity from
`adoption_os.suggested_phases` over a generic "working session", and say which
phase it serves:

- The account has never had an Agent Governance Workshop *and* asked about who
  can publish agents — propose the workshop, cite the ask.
- `Expand & Create Stickiness` is short *and* a department lead has been
  requesting team-specific help — propose the business-unit workshop for that
  department by name.
- The phase is short but you found nothing — propose the smallest first step in
  that phase and say the evidence is thin.

Do not propose an activity from a phase the brief does not list as short. Those
phases are already at or beyond their recommended hours, and the local API will
happily store the session while the account gets more of what it already has.

### 3. Propose sessions

Build a JSON payload. Every session must satisfy the constraints the brief
states, because the local API re-validates them and rejects the whole batch:

- `package_id` must be copied exactly from the brief.
- Proposed hours per package must not exceed its `remaining_hours`.
- `scheduled_for` must fall between the package `opens_on` and `expires_on`.
- `summary` is required. `rationale` should name the evidence.
- Name the Adoption OS activity in the `summary` where one applies, and the
  phase it serves in the `rationale`.
- `citations` should carry the URLs you relied on.

```json
{
  "brief_digest": "<digest from the brief>",
  "sessions": [
    {
      "account_id": "001PZ00000MqN8jYAF",
      "package_id": "006PZ00000Lf2maYAB:00kPZ00000AvVJ5YAN",
      "hours": 2,
      "scheduled_for": "2026-09-08",
      "summary": "Agent Governance Workshop",
      "rationale": "Serves Preparation, Strategy & Planning, which is 3h short. Asked who can publish agents on the Aug 4 call and again in Slack on Aug 7; 8.5h expire Oct 28.",
      "citations": ["https://..."]
    }
  ]
}
```

Submit it:

```bash
python3 scripts/hours_recon_planning.py propose --file plan.json --weekly-hours 6
```

Pass the same `--window` and `--weekly-hours` you used for the brief. The digest
must match a brief rebuilt from the current report; if the hours have been
refreshed since, the API rejects the plan and you must re-read the brief and
re-plan rather than forcing it through.

Submitting replaces only undecided proposals. Sessions the user already accepted
or dismissed are decisions and are never revoked by a new run.

### 4. Hand back to the user

Tell the user the plan is waiting in the dashboard's **Suggested plan** panel,
summarise the weekly shape (total hours per week and which clients it saves),
and name anything you could not save at their stated capacity. Do not claim any
session is scheduled.

## Boundaries

- Never write to Salesforce or Rocketlane, and never send Slack or email here.
  Those paths exist separately and require their own reviewed outboxes.
- Never invent hours, packages, deadlines, or client asks. Every number comes
  from the brief; every intent comes from retrieved context.
- Never present a suggestion as a commitment. The local store holds proposals
  until the user accepts them.
- If the brief shows a `data_quality_flags` entry for an account, mention it:
  planning against disputed hours deserves a caveat.
- The Adoption OS shape is a recommendation, not an entitlement. Every source
  slide says hours can be realigned to client priorities, so never tell a user
  they are contractually owed a phase, and never present the gap as a breach.
