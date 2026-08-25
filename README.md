# Hours Recon

A local, read-only AIOM dashboard that reconciles hours sold in Salesforce with billable time recorded in Rocketlane.

## What it does

- Resolves the requesting AIOM and finds Salesforce accounts assigned through the Account AIOM field.
- Includes only `Closed Won` opportunities.
- Infers sold hours from Opportunity Products, approved/primary Quote Lines when Opportunity Products are absent, and legacy opportunity names.
- Supports multiple packages per account and multiplies package hours by line-item quantity.
- Allocates Rocketlane hours FIFO against the earliest-expiring active package, then applies pre-entitlement activity to the earliest later package that has closed by the report date.
- Expires each package one year after its Salesforce close date; the expiration date is inclusive.
- Separates usable remaining hours, 90-day at-risk hours, expired-unused hours, and true overage beyond eligible sold capacity.
- Flags weekly account inactivity and missing requesting-AIOM time separately. AIOM time is attributed by the requester's Rocketlane identity (stable user id, then any known email), so a Salesforce login email that differs from the Rocketlane email is still matched; only positive billable hours count as activity.
- Includes archived Rocketlane projects so historical billable entries are not omitted.
- Excludes future-dated entries and not-yet-active entitlement from the as-of balance, and reports billable entries with no usable date separately rather than mislabeling them as future.
- Preserves unmatched accounts, unknown packages, and excess negative corrections instead of silently dropping them.
- Scores entitlement source, hours mapping, service period, project linkage, and time quality independently from Tier 1 through Tier 4.
- Keeps current reported totals unchanged in observe-only mode while separating governed and provisional exposure.
- Leads with one figure: hours at risk in the next 90 days, plus a short ranked list of the accounts actively losing hours.
- Projects each client's remaining hours to package expiration, compares trailing delivery pace with the flat weekly pace needed to land every hour, and models custom weekly-capacity and finish-by-date scenarios without changing reconciled totals.
- Plans the whole portfolio against one shared weekly capacity, so the required pace reflects capacity freed as each deadline passes rather than assuming one calendar per client, and names which clients get served and which starve at a given rate.
- Splits the dashboard into three addressable views: Summary for portfolio health, Data Quality for Salesforce/Rocketlane cleanup, and Weekly Planner for the dated operating loop.
- Shows the current portfolio burn rate, required rate, volume-only completion date, hours that expire before that date, and a compact governed/provisional data-quality scorecard on Summary.
- Differentiates every attention row by what it actually needs — required rate, observed pace, whether the AIOM has ever worked it, and the next Adoption OS phase — instead of repeating one generic instruction.
- Turns the brokering half of the job into reviewable actions: capacity asks plus one weekly digest per AE/AISM, queued locally and sent by Glean Pi through the user's own Slack identity.
- Generates deterministic client sync requests from reconciled facts and follow-ups from explicitly configured outstanding items; external email queueing is off by default and delivery requires a separate Gmail skill invocation.
- Says what the reload button actually does. In MCP mode it reprocesses the snapshot on disk and never claims to have called a source system.
- Distinguishes hours that slipped from deadlines that moved inside the 90-day window, so the calendar advancing does not read as a regression.
- Reports how current the data is as a single explicit signal, so a stale pull reads as "refresh me", not as dozens of evidence failures.
- Shows week-over-week movement on every headline figure once a second distinct refresh exists.
- Converts Tier 3/4 evidence into private, deterministic remediation workstreams, grouping shared root causes across accounts while retaining an independently validated account/dimension instance.
- Ranks that work by hours at stake and time remaining rather than by evidence tier, so priority stays meaningful.
- Ranks transparent T2 and T1 remediation paths by effort, durability, breadth, impact, dependencies, and automatic validation; T2 is the minimum governed outcome and T1 is an optional stronger target.
- Opens a selected-path execution workspace with source record links, approval-gated MCP change packets, connector capability boundaries, and owner-specific Slack handoffs without writing or sending from the local app.
- Builds a deterministic planning brief so Glean Pi can propose context-grounded sessions for the remaining hours, validated against real packages and reviewed locally before anything counts as a plan.
- Maps remaining hours onto the named Adoption OS activities for the package size, so "43 hours left" becomes the specific workshops and programmes the account has not received.
- Attributes delivered hours to the people who logged them, reframing the pooled weekly requirement as a personal share plus brokering, and flagging at-risk accounts with no AIOM time at all.
- Turns the binding deadline into a dated weekly agenda naming the client, the hours, the Adoption OS phase those hours serve, and who has delivered there before.
- Records an explicit, reasoned decision to stop chasing an account, which removes it from the plan without removing its hours from a single reported total.
- Guards the burn-down against its own incentive by showing what share of delivered hours went to meetings rather than programme work, judged against the template's own overhead budget.

## Requirements

- Python 3.9+
- Glean Pi with authenticated Salesforce and Rocketlane MCP integrations for the recommended MCP workflow

There are no third-party Python or JavaScript dependencies. Direct Salesforce/Rocketlane API credentials are optional and only needed for the legacy `live` connector mode.

## Run the demo

```bash
python3 app.py --demo
```

Open [http://127.0.0.1:8787](http://127.0.0.1:8787).

Demo mode uses fictional data and is always labeled clearly in the dashboard.

## Refresh through MCP (recommended)

1. Authenticate the Salesforce and Rocketlane integrations in Glean Pi.
2. In this repository, ask Pi: **“Run Hours Recon MCP refresh.”** The project skill at `.glean/skills/hours-recon-refresh/SKILL.md` retrieves the source records with batched queries, normalizes and validates them in Python, atomically replaces `var/mcp_snapshot.json`, and imports the report.
3. Configure and run the local server:

   ```dotenv
   HOURS_RECON_MODE=mcp
   HOURS_RECON_MCP_SNAPSHOT_PATH=var/mcp_snapshot.json
   # Must match the authenticated requester Pi records in the snapshot.
   HOURS_RECON_MCP_REQUESTER_EMAIL=your.name@glean.com
   ```

   ```bash
   python3 app.py
   ```

4. Open [http://127.0.0.1:8787](http://127.0.0.1:8787). The dashboard labels the source as **MCP data**.

Glean Pi owns the authenticated MCP session; the standalone Python server cannot inherit it. Therefore, a new external fetch is initiated from Pi. **Reload snapshot** in the dashboard reprocesses the latest snapshot but does not call MCP itself.

### Refresh from source

**Refresh from source** performs a full refresh rather than only copying a command. Because this process holds no source credentials, it shells out to a command you configure:

```dotenv
HOURS_RECON_SOURCE_REFRESH_COMMAND=python3 scripts/hours_recon_request_refresh.py
HOURS_RECON_SOURCE_REFRESH_TIMEOUT_SECONDS=1800
HOURS_RECON_SOURCE_REFRESH_WAIT_SECONDS=1500
HOURS_RECON_SOURCE_REFRESH_LOG_PATH=var/source_refresh.log
```

The configured default closes the credential gap without putting SaaS tokens in this process. There is no Pi CLI to invoke, so the button and the authenticated session are bridged through a request file:

1. Pressing the button runs `scripts/hours_recon_request_refresh.py`, which records a pending request in `var/source_refresh_request.json` and then watches the snapshot's `retrieval_id`.
2. The **Hours Recon source refresh** Pi automation runs every five minutes, notices a pending request, and executes the ordinary `hours-recon-refresh` skill with the authenticated Salesforce and Rocketlane sessions. With no pending request it exits immediately and does nothing.
3. When a genuinely new snapshot is published, the script exits 0, the server re-imports, and the request is marked `completed`.

A request older than 30 minutes is expired rather than serviced, because the operator is no longer waiting on it and an unrequested pull should never run.

The command runs with the repository as its working directory and `HOURS_RECON_SOURCE_REFRESH=1` exported, so any replacement wrapper can select a non-interactive path. `POST /api/source-refresh` starts one job and requires the action token; `GET /api/source-refresh` is polled for status. A second press attaches to the running job instead of launching a competing pull.

The button is deliberately hard to lie with:

- **Unconfigured means unavailable.** With no command set, the button reverts to handing the phrase to Glean Pi rather than reporting a refresh that never ran.
- **Exit code 0 is not proof of a pull.** Success additionally requires the snapshot on disk to change, so a no-op command is reported as a failure instead of restating stale hours as freshly verified.
- **Corrections are re-applied, never skipped.** The job finishes through the ordinary import path, so saved outstanding-hours corrections land in the published totals, and the status message states how many hours they removed.
- **A failure keeps the last good report.** Import errors, timeouts, and missing commands are surfaced verbatim while the previous corrected report stays on screen.

### Corrections survive every republish

An outstanding-hours correction is durable operator knowledge, so it is re-applied on every path that rebuilds the report: reloading the snapshot, restarting the process, and a full source refresh. Corrections are stored as reductions against the source balance, so newly billed or newly sold hours still move the working total; the correction itself is never silently dropped.

If the correction store cannot be read, the refresh **fails closed** with `HoursAdjustmentsUnavailable` instead of publishing uncorrected source totals. Swallowing that error made a transient database lock look identical to the operator having cleared the correction.

The app verifies that the snapshot's Salesforce requester email matches `HOURS_RECON_MCP_REQUESTER_EMAIL`; a prior user's snapshot or cached report is rejected rather than displayed. The snapshot publisher additionally refuses to replace the active file unless the new pull has complete coverage, today’s `through_date`, and a connector-verified scope matching `HOURS_RECON_REMEDIATION_SCOPE_ID`. Publication is atomic, so a failed or incomplete refresh leaves the active file unchanged. The snapshot and report cache under `var/` are ignored by Git and written with owner-only permissions. The report cache expires after 30 days by default. The remediation database is retained separately at `var/remediation.sqlite3` so workflow history survives report-cache expiry. A failed import leaves the last successful dataset visible and reports a redacted error reference.

### Test requester snapshots

Keep test data for a complex requester in a separate private path such as `var/fixtures/jason_mcp_snapshot.json`; never use it as the active `HOURS_RECON_MCP_SNAPSHOT_PATH`. To exercise that dataset, launch a separate local process with a requester-specific environment file.

Redirect **every** writable path, not just the snapshot. A second process that only overrides the snapshot still writes its report to the shared cache and its planner state to the shared database, silently replacing the real portfolio with the fixture's accounts:

```dotenv
# .env.jason-test (private and ignored by Git)
HOURS_RECON_MODE=mcp
HOURS_RECON_MCP_REQUESTER_EMAIL=jason.fleming@glean.com
HOURS_RECON_MCP_SNAPSHOT_PATH=var/fixtures/jason_mcp_snapshot.json
# Required: keep the fixture out of the real portfolio's report, trend
# baseline (derived from cache_path), and workflow history.
HOURS_RECON_CACHE_PATH=var/fixtures/jason_reconciliation.json
HOURS_RECON_REMEDIATION_DB_PATH=var/fixtures/jason_remediation.sqlite3
HOURS_RECON_PORT=8766
```

The normal `.env` can continue to point at `var/mcp_snapshot.json` for Nick. This preserves the requester guard while letting either full, verified snapshot be refreshed independently.

If the active report is ever overwritten by a fixture, it can be rebuilt from the intact snapshot without a network call: load `HOURS_RECON_MCP_SNAPSHOT_PATH` through `load_mcp_snapshot`, apply `attach_attention`, and `write_cache` it back to `cache_path`.

## Optional direct API mode

Set `HOURS_RECON_MODE=live`, `HOURS_RECON_REQUESTER_EMAIL`, Salesforce OAuth values, and `ROCKETLANE_API_KEY` as documented in `.env.example`. In this mode, **Refresh data** calls the direct connectors from the local server.

The server intentionally binds only to `127.0.0.1` or `localhost`. It rejects non-loopback Host headers and cross-origin refresh requests because this local application does not provide remote-user authentication.

## How the MCP refresh stays fast

Refresh cost is dominated by the number of sequential agent turns and the number of tokens the agent writes, not by the local Python (a full snapshot load, reconcile, and cache write runs in well under a second). The refresh skill is therefore built around four rules:

- **Batched source queries.** One SOQL query with an `OpportunityLineItems` subquery covers every account, replacing a per-account query loop. Quote-line fallbacks are a single `WHERE QuoteId IN (...)` query. `IN` lists are chunked at roughly 50 IDs.
- **Parallel Rocketlane calls.** Rocketlane has no join language, so project searches, project fetches, and time-entry pulls stay separate calls, but they are independent and are issued in single parallel blocks.
- **Python normalization.** The agent copies raw payloads to `var/raw_pull.json` and calls `hours_recon.mcp_normalize.normalize_raw_pull`. Field mapping, line-item source precedence, deduplication, the per-account retrieval audit, and coverage derivation happen in code. Large blocks use a columnar `{"columns": [...], "rows": [[...]]}` form with dotted column paths, which carries each key once instead of once per row.
- **A minimal snapshot schema.** The snapshot keeps only fields with a real consumer in the reconciliation engine, the remediation workflow, the validator, or the dashboard. Queries select exactly those fields, so unused data is never fetched, never written, and never served. `test_snapshot_schema_is_locked_to_consumed_fields` pins the field set; to add a field, add its consumer first, then widen that test.
- **Python validation.** `hours_recon.mcp_validate.validate_refresh` runs 22 deterministic checks over the snapshot and report instead of asking the agent to re-derive sums.

The account-isolation guarantee is preserved, not dropped. `build_account_retrieval_audit` groups the batched result by `AccountId` and records every in-scope account, including accounts with zero Closed Won opportunities, so one account's records still cannot mask another's gaps. Coverage booleans are derived from the pagination envelopes and audits copied verbatim from the wire, never from an agent's assertion that a pull looked complete, and `publish_mcp_snapshot` still refuses anything short of complete coverage, a current through-date, and a verified scope.

### Pinned MCP bindings

`config/mcp_bindings.json` caches discovery results that change rarely: MCP server IDs, tool names, the Account AIOM field, and the quote field API names. This avoids re-running skill discovery and a full Account describe on every refresh; the describe is several hundred fields and slows every later turn once it is in context.

Bindings are a cache, never a source of truth. A missing or corrupt file degrades to full rediscovery, `hours_recon.config.binding_freshness` expires them after `ttl_days`, and scope is still corroborated against live connector identity on every refresh. Force a rediscovery by deleting the file or asking Pi to rediscover.

## Salesforce field discovery

The AIOM field is normally read from `config/mcp_bindings.json`. When bindings are stale, missing, or rejected, discovery reads the complete Account schema and resolves the field by API name, label, and whether it references `User`. If discovery is ambiguous, set the exact API field name:

```dotenv
SF_AIOM_FIELD=Your_AIOM_Field__c
```

Reference fields match the resolved Salesforce User ID. String and multipicklist fields default to the requester's Salesforce name; override the stored value if needed:

```dotenv
SF_AIOM_MATCH_VALUE=Exact stored Salesforce value
```

## Package inference

`config/adoption_os_catalog.json` holds the Adoption OS hour shape, the phase activity lists, and the category-to-phase mapping. The hour allocations and activity names are transcribed from the scoping deck and carry `provenance` with the source URL and `verified_on`; the category mapping is explicitly marked `local judgement`, because no published mapping exists. Edit this file rather than the engine when a category is added or the recommended shape changes.

Package mappings are in [`config/packages.json`](./config/packages.json). Opportunity-level overrides intentionally short-circuit the entire Opportunity. Otherwise, exact `product_codes` mappings take precedence over line-item overrides and text/price inference and are Tier 1 hours evidence; fallback paths remain available but receive lower governance confidence.

Supported Outcome tiers:

- Starter: 20 hours
- Standard: 50 hours
- Select: 100 hours
- Advanced: 200 hours
- Strategic: 300 hours

Supported Growth tiers are 20, 50, 100, and 300 hours. Explicit wording such as `Growth Package (10 hours)` or `Custom 300 PS hours` is honored even when it is outside the standard tier list.

For MCP refreshes, Opportunity Products are the primary product source. If an Opportunity has none, its approved Quote Lines (or primary Quote Lines when no approved Quote is set) are normalized as line items; the two sources are never combined for one Opportunity.

Inference order:

1. Explicit opportunity or line-item override
2. Explicit hours in the product name
3. Outcome tier name
4. Growth numeric tier
5. Outcome list price fallback
6. Opportunity-name fallback when no product line resolves

Custom packages with no explicit hours remain unresolved until configured. They are never guessed.

### Custom hours overrides

Edit the `overrides` object in `config/packages.json`:

```json
{
  "overrides": {
    "opportunities": {
      "006XXXXXXXXXXXX": 125
    },
    "line_items": {
      "00kXXXXXXXXXXXX": 75
    },
    "product_names": {
      "Exact Salesforce Product Name": 40
    }
  }
}
```

Opportunity and line-item IDs are the safest override keys.

## Salesforce-to-Rocketlane aliases

Exact normalized names match automatically. Normalization handles case, punctuation, parenthetical text, and common legal suffixes. Fuzzy matches are shown as suggestions only.

Add complex relationships to [`config/account_aliases.json`](./config/account_aliases.json):

```json
{
  "aliases": {
    "Orthogonal Networks (DBA Jellyfish)": ["Jellyfish"]
  }
}
```

The key is the exact Salesforce Account name. Values are accepted Rocketlane customer names.

For a governed Tier 2 cross-system mapping, configure stable Rocketlane customer IDs instead of names:

```json
{
  "rocketlane_customer_ids": {
    "001XXXXXXXXXXXX": ["123456"]
  }
}
```

A Rocketlane project carrying the exact Salesforce Account ID is Tier 1. A configured customer-ID crosswalk is Tier 2. Normalized names and aliases remain Tier 3 and launch remediation in observe-only mode.

## Hours threshold notifications

A weekly digest reports package entitlements that newly crossed 50%, 75%, 90%, or
100% consumption. Default off:

```dotenv
HOURS_RECON_NOTIFY_MODE=off          # off | observe_only | active
HOURS_RECON_NOTIFY_DRY_RUN=          # 1 renders bodies without queueing
HOURS_RECON_NOTIFY_POLICY_PATH=config/notification_policy.json
```

### What is measured

The unit is a **package**, not an account. An account holding one expired-unused
package and one exhausted package sits at 50% of total sold hours while the
entitlement the customer is actually drawing down is gone, so an account-level
ratio would under-report exactly the accounts that need attention.
`hours_recon/consumption.py` derives the percentages; it never participates in
computing hours, so allocation and every existing metric are unchanged.

### Notify-once semantics

Each rung fires once per entitlement. `threshold_state` holds a monotonic
high-water mark, so usage that falls and rises again does not re-notify, and a
correction is logged as a regression rather than emailed. A changed entitlement
(renewal or resize) is a new entitlement and re-arms the ladder. A package ID
that rotates for an *unchanged* entitlement does not: `package["id"]` embeds the
line-item ID, and line-item precedence can rotate it, so an unambiguous rotation
carries the high-water mark forward instead of re-reporting reported hours.

Detection never runs on incomplete or stale source data, and missing usage is
never read as zero usage.

### Detection and delivery are decoupled

Because a weekly digest is delivered days after detection, `threshold_crossings`
is a durable ledger: the crossing row is written *before* the high-water mark
advances, in the same transaction. A failed digest therefore cannot lose a
notification, and cancelling a digest returns its crossings to the ledger.

```bash
python3 scripts/hours_recon_email_outbox.py pending-crossings   # what would be reported
python3 scripts/hours_recon_email_outbox.py assemble            # one digest per recipient
python3 scripts/hours_recon_email_outbox.py list --status pending
```

Recipients are the Salesforce account owner plus the AIOM, each receiving a
digest scoped to what they own, filtered by an allowlist enforced at assembly and
again at claim time. The sender is the dashboard user's own mailbox.

The dashboard queues; it never sends. Ask Glean Pi to **send pending Hours Recon
digests** so the `hours-recon-email-send` skill delivers through the user's
authenticated Gmail identity and records the returned message ID.

### Enabling it safely

The first evaluation of a portfolio already past several rungs would report every
historical crossing at once. Seed the ladder first:

```bash
HOURS_RECON_NOTIFY_MODE=observe_only   # record state, queue nothing
python3 scripts/hours_recon_email_outbox.py seed-baseline --confirmed
HOURS_RECON_NOTIFY_MODE=active         # only new movement is reported
```

## Governance and remediation planner

The default integration mode is observe-only:

```dotenv
HOURS_RECON_GOVERNANCE_MODE=observe_only
HOURS_RECON_REMEDIATION_MODE=observe_only
HOURS_RECON_REMEDIATION_DB_PATH=var/remediation.sqlite3
```

Five evidence dimensions are scored independently:

1. Salesforce entitlement source
2. Sold-hours mapping
3. Entitlement service period
4. Salesforce-to-Rocketlane project linkage
5. Rocketlane project and time-entry quality

The weakest dimension controls the account tier. Tier 1 and Tier 2 are governed; Tier 3 and Tier 4 are provisional. Observe-only mode does not replace portfolio totals. It adds governed/provisional shadow metrics and feeds each Tier 3/4 dimension into remediation planner v2.

### Retrieval coverage is a data-currency signal, not a backlog

An incomplete or out-of-date pull still caps every affected dimension, because unverified data must never be reported as governed. It does **not** create remediation work. One retrieval problem previously appeared once per account per dimension, which turned a single stale snapshot into dozens of high-priority items whose real remedy was one refresh.

Instead, `meta.freshness` describes the condition once in plain language, with the action that resolves it, and the planner surfaces only the genuine evidence weakness underneath the cap. `hours_recon/freshness.py` owns that description; `governance.coverage_capped_account_count` reports how many accounts are waiting on a current pull.

### Workstreams, instances, and paths

The planner separates three concepts:

- A **workstream** is an assignable root cause. Shared ProductCode issues can group multiple accounts; account-specific service-period, project-linkage, and time-quality work remains isolated when there is no safe shared key.
- An **instance** is one account/dimension observation under a workstream. It retains its own evidence, current tier, priority, due date, regression count, and validation result.
- A **path** is a versioned set of ordered steps, owners, contributors, dependencies, effort, durability, execution scope, target tier, and automatic validation checks.

Priority (`P0`, `P1`, `P2`) is derived in `hours_recon/remediation.py` from the account's exposure, not from its evidence tier: overage, already-expired hours, or hours expiring within 30 days are `P0`; hours expiring within 90 days or delivery with no recognized entitlement are `P1`; everything else is `P2`. A Tier 4 gap that makes the hours themselves unmeasurable escalates one band, because the account's apparent calm is then not evidence.

Hours mapping, service period, and project linkage have detailed T2/T1 path catalogs. Entitlement source and time quality use the same framework with conservative paths that can be expanded independently. The recommendation policy is deterministic and versioned in `hours_recon/remediation_policy.py`; it does not ask a language model to choose a path. It normally selects the lowest-effort durable T2 path. A T1 path can rank first when it requires no additional effort, fixes a shared root cause across several accounts, or provides materially stronger evidence for high-impact exposure with only one added effort band. The dashboard always shows the rationale and every alternative.

T2 is the minimum governed result. If a user selects a T1 path but a complete refresh reaches T2, the governance remediation closes as `governed` and the remaining T1 target is shown as an optional, non-blocking improvement. Reaching T1 satisfies both targets.

### Observation and validation lifecycle

Repeated imports of the same source `retrieval_id` are idempotent. A new retrieval can govern or reopen an instance only when all coverage flags are literal `true`, `through_date` equals the report date, `scope_id` has literal `scope_verified: true` after connector identity validation, and that value exactly matches `HOURS_RECON_REMEDIATION_SCOPE_ID`. Without both sides of that verification, the planner may observe new gaps but cannot govern a prior instance, reopen a regression, or fail pending validation. If an incomplete pull observes a weaker tier after an instance was governed, the dashboard retains the last validated tier and labels the weaker value as an unverified observation until a complete pull confirms or clears it.

The local workstream lifecycle supports `open`, `acknowledged`, `in_progress`, `pending_validation`, `snoozed`, `waived`, and `governed`. Waivers require a reason, approver, and expiration date and do not change the underlying evidence tier. Marking work ready for validation never promotes evidence by itself; only a fresh complete pull can do that.

Workstream and instance fingerprints include both the verified connector scope and the requester-bound portfolio identity. The active report's Account IDs remain a final read/write boundary. This preserves local single-user behavior while preventing a shared tenant scope from mixing one requester's work into another's dashboard.

### Selected-path execution workspace

Selecting a path now opens **MCP execution workspace**. The workspace derives its targets from the requester-scoped report and includes:

- direct Salesforce Account/Opportunity and Rocketlane project/time-entry links;
- the exact connector tools that can support the path (`update_salesforce_opportunity`, `update_project`, or `update_time_entry`);
- unresolved business inputs and connector limitations;
- mandatory read-before-write, schema/field validation, exact before/after review, explicit confirmation, and post-write readback instructions;
- a copy-ready MCP request that can be opened in the configured Glean workspace; and
- a concise, editable Slack handoff for the responsible AE, AISM, project owner, time-entry author, Deal Desk partner, or other source owner.

The capability map is conservative. For example, the Rocketlane T1 identity path can propose `externalReferenceId = <Salesforce Account ID>` through `update_project`; the T2 customer crosswalk remains a reviewed local config change. Rocketlane time-entry activity/project metadata can be MCP-assisted, while approval-state changes remain delegated because the connector does not expose approval status as an update field. Unsupported Product/Opportunity Product writes are delegated rather than guessed.

The browser records execution preparation and successful MCP-request copy separately as `prepared_not_executed` and `copied_not_executed`. Slack preparation, optional clipboard copy, MCP queueing, claiming, uncertain delivery, and confirmed delivery remain distinct states. Queueing never claims that a message was sent. A Slack MCP item is marked `sent` only after Glean Pi receives and records a real `*.slack.com` message permalink.

Salesforce and Rocketlane source actions still run through Glean MCP: Glean performs read/schema preflight and asks for confirmation immediately before every connector write. A source write response never governs an instance; only a subsequent complete verified source refresh can validate the selected target.

#### Reviewed source writes through Glean Pi

Write-capable proposed actions are edited field by field in the execution workspace: each proposed field is a labeled input, and a `<placeholder>` becomes the input's prompt rather than literal text to overwrite. The server accepts only the server-generated tool, operation index, target record IDs, and exact field-name set; reviewers may replace placeholder values but cannot add target fields or records. Unresolved placeholders, unsupported tools, stale workstream versions, and untrusted source links are rejected.

Proposed fields are restricted to fields that actually exist on the target object. The T1 project-linkage packet writes only `externalReferenceId`; it does not propose a Salesforce opportunity field, because no such Rocketlane project field exists and the opportunity is already carried by the `OppID` custom field. The Account ID alone earns T1 and is unambiguous regardless of how many opportunities the account has.

1. Fill in every proposed field. The editor refuses to queue while a required value is blank.
2. Choose **Queue reviewed source actions**. This stores one `pending` item per operation but performs no source write.
3. Tell Glean Pi: **“execute pending Hours Recon source actions.”**
4. The `hours-recon-source-execute` skill fresh-reads the record and schema, resolves custom-field IDs, shows exact before/after values, and asks for final confirmation immediately before the write.
5. After confirmation, Pi atomically claims the item, writes once, re-reads the changed record, and records trusted Salesforce/Rocketlane links plus the observed result.

Actions run sequentially. An uncertain connector result becomes `needs_review` and cannot be silently retried. It is completed only when a fresh read proves the values were applied, or returned to pending only when a fresh read proves they were not applied and the user confirms again. A subsequent complete Hours Recon refresh remains mandatory for governance validation. The helper CLI is `scripts/hours_recon_source_outbox.py`; normal users should invoke the skill through natural language.

#### Slack delivery through Glean Pi

No Slack app, bot token, user OAuth token, password, or browser cookie is required. The Slack card accepts a display name, email, `@handle`, `#channel`, or Slack ID and stores the exact reviewed message in the owner-only remediation database. Messages use a short greeting, up to three findings, four actions, the most relevant source links, and the due date without decorative Slack formatting.

1. Review the recipient and message in the dashboard.
2. Choose **Queue for Slack MCP**. This stores a `pending` outbox item but does not send it.
3. Tell Glean Pi: **“send pending Hours Recon messages.”**
4. The `hours-recon-slack-send` skill resolves each recipient exactly, atomically claims the item, sends it once through the user's connected Slack MCP identity, and records the returned permalink.

Items are processed sequentially. A claim changes the status to `sending` before the external tool call so a crash cannot cause an automatic duplicate retry. An uncertain tool result becomes `needs_review` and blocks replacement messages until reconciled. A review item can be completed with a found permalink, or reset to pending only after the user explicitly confirms Slack was checked and no copy was delivered. Ambiguous recipients remain pending and are never guessed. **Copy instead** remains available as a fallback.

The reviewed message body remains in SQLite only while delivery is pending, sending, or needs review so Pi can send/reconcile it; sent and cancelled rows clear the body. The database and parent directory are mode `0600`/`0700`. Event history stores only the message digest, outbox ID, recipient, status, and final permalink. The helper CLI is `scripts/hours_recon_slack_outbox.py`; normal users should invoke the skill through natural language rather than operating the CLI directly.

### Asking someone for hours

The burn-down states a weekly requirement as if one calendar had to satisfy it, while attribution shows most delivered hours come from other people. On this portfolio the requester delivered about a fifth of the hours, so 8.27 h/week is roughly two hours of AIOM time plus brokering the rest. Reporting that split without offering any way to act on it left the larger half of the job outside the tool.

`hours_recon/brokering.py` composes the ask from reconciled facts only: the hours, the deadline they expire against, the required weekly rate, the Adoption OS phase those hours serve, and the recipient's own logged history on that account. No model output enters the local process on this path.

1. Choose **Ask for these hours** on a week in **This week**, **Ask <name>** on an attention row, or **Ask for hours** in an account's Plan tab.
2. Review and edit the recipient, hours, week, and message. **Queue for Glean Pi** stores one `pending` row and sends nothing.
3. Tell Glean Pi: **“send pending Hours Recon asks.”**
4. The `hours-recon-ask-send` skill resolves the recipient exactly, atomically claims the item, sends it once through the user's connected Slack identity, and records the returned permalink.

The queue is a separate table from the remediation Slack outbox, because that one is bound by foreign key to a data-quality workstream and a request for capacity is not a defect. The lifecycle is deliberately identical: claim before send, `sent` only against a real `*.slack.com` permalink, an uncertain result becomes `needs_review` and blocks a silent duplicate, and the reviewed body is cleared once the row is sent or cancelled. One live ask per person per client per week; re-queueing an edited ask supersedes the pending one rather than adding a second. The requester is never offered as the person to ask.

An accepted ask changes no reported hours. Only a later refresh, once the time exists in Rocketlane, moves a number. The helper CLI is `scripts/hours_recon_ask_outbox.py`; normal users should invoke the skill through natural language.

### Weekly partner and client outreach

The Weekly Planner builds two additional deterministic draft sets in `hours_recon/outreach.py`:

- **AE/AISM Slack:** Salesforce Account Owner is the AE and each Rocketlane Project Owner is the AISM. Accounts that are at risk, behind/no-signal, or carry open source work are grouped into one digest per person rather than one interruption per account.
- **Client email:** accounts needing outreach receive a sync-request draft with remaining/at-risk hours and an agenda from the Adoption OS catalog. Outstanding-item follow-ups are generated only from items explicitly maintained in `config/client_contacts.json`; internal remediation titles are never presented as client commitments.

Client recipients are also read from `config/client_contacts.json`, keyed by Salesforce account ID (account name is a fallback). The shipped file contains no contacts and sets `external_email_enabled` to `false`. A missing contact leaves a reviewable draft with a blank recipient; either condition blocks queueing. Set the flag to `true` only after adding and reviewing contacts:

```json
{
  "schema_version": 1,
  "external_email_enabled": true,
  "accounts": {
    "001...": {
      "contacts": [{"name": "Casey", "email": "casey@client.example", "role": "Sponsor"}],
      "outstanding_items": [
        {"item": "Confirm the champion list", "due_on": "2026-08-20"},
        "Share workshop availability"
      ]
    }
  }
}
```

Queueing stores a server-built draft ID, never browser-authored message text, and does not send. Tell Pi **“send pending Hours Recon messages”** for AE/AISM Slack or **“send pending Hours Recon client emails”** for Gmail. Both channels claim immediately before the external call, require provider evidence before recording `sent`, stop at `needs_review` on uncertainty, and clear the reviewed body after send/cancel. The helper is `scripts/hours_recon_outreach_outbox.py`.

### Remembered state

Layout order is persisted server-side within each dashboard tab, so a tile cannot cross from Summary into Weekly Planner. The active dashboard tab, planner scope, observed window, weekly capacity, finish-by date, agenda capacity, per-client cap, week count, and account filters persist in `localStorage` under `hours-recon.preferences.v1`. A saved finish-by date in the past is discarded rather than restored.

The dashboard tab, open account, its detail tab, and the planner's selected client are held in the URL fragment (`#tab=planner&account=001...&detail=plan`), so a view can be bookmarked and recovered after reload. Legacy detail links using `tab=plan` still resolve. A fragment naming an account outside the current report degrades to the portfolio view.

Keyboard: `/` focuses search, `j`/`k` walk the attention list with focus landing on each row's own button, `p` jumps to this week, `r` reloads, `?` prints the list, and `Esc` closes. None of them fire while typing or with a modifier held.

### Local database reset

Planner v2 intentionally performs a clean reset of a schema-v1 remediation database on first startup. V1 case/gap workflow state is not migrated because it cannot accurately represent shared workstreams or selected T1/T2 paths. Report data and source snapshots are unaffected. New v2 workflow history then persists in the configured database.

Local data and workflow endpoints:

- `GET /api/data`
- `GET /api/status`
- `GET /api/remediation/workstreams`
- `GET /api/remediation/workstreams/{workstream_id}`
- `POST /api/remediation/workstreams/{workstream_id}/actions`
- `POST /api/remediation/workstreams/{workstream_id}/source/queue`
- `GET /api/remediation/source/outbox?status=pending`
- `POST /api/remediation/source/outbox/{outbox_id}/{claim|completed|uncertain|retry}`
- `POST /api/remediation/workstreams/{workstream_id}/slack/queue`
- `GET /api/remediation/slack/outbox?status=pending`
- `POST /api/remediation/slack/outbox/{outbox_id}/{claim|sent|uncertain|retry}`
- `GET /api/brokering/draft?account_id=...`
- `POST /api/brokering/queue`
- `POST /api/outreach/queue`
- `GET /api/outreach/outbox?channel={slack|email}&status=pending`
- `POST /api/outreach/outbox/{outbox_id}/{claim|sent|uncertain|retry|cancel}`
- `GET /api/brokering/outbox?status=pending`
- `POST /api/brokering/outbox/{outbox_id}/{claim|sent|uncertain|retry|cancel}`
- `POST /api/refresh`
- `GET /api/source-refresh`
- `POST /api/source-refresh`

Supported workstream actions include `acknowledge`, `start`, `resume`, `ready_for_validation`, `select_path`, `prepare_execution`, `record_mcp_request_copy`, `prepare_slack`, `record_slack_copy`, `snooze`, and `waive`.

The remediation database and its parent directory use owner-only permissions. Dashboard mutations and outbox transitions require an ephemeral per-process action token, same-origin requests, and loopback binding; responses deny framing to reduce local CSRF/clickjacking risk. The application remains a local single-user tool rather than a multi-user authorization system. The local process never stores SaaS credentials and never directly sends Salesforce, Rocketlane, or Slack writes. Those external actions occur only through the user's authenticated Glean MCP session after explicit instruction and, for source writes, final pre-write confirmation.

## Burn-down projections

The **Burn-down planner** uses the package expiration date already calculated by reconciliation (`close_date + 1 year`, inclusive) as the delivery deadline. It does not introduce or infer a separate Salesforce renewal date.

For each account, it shows:

- **Current pace:** positive billable Rocketlane hours per week over a selectable trailing 4-, 8-, or 13-week window. Negative corrections do not reduce delivery pace, and fewer than 14 days of history is reported as no signal rather than extrapolated.
- **Needed each week:** the smallest flat weekly rate that consumes every remaining package before its expiration. The binding deadline can be a later, larger package rather than the next package to expire.
- **Keep the current pace:** a FIFO simulation that quantifies hours projected to expire unused at the observed rate.
- **Land every hour:** the required flat rate, rounded up so simulating the displayed number actually reaches zero.
- **Weekly capacity:** an operator-supplied rate to test what can realistically be delivered.
- **Finish by:** the rate needed to deliver all entitlement available by a selected date; packages that have not opened by that date are identified rather than falsely counted as losses.

Projected delivery accrues uniformly by calendar day (`weekly_hours / 7`) and draws from the earliest-expiring active entitlement first, matching reconciliation's FIFO policy. Projection fields live under `account.projection`, top-level `projection`, and `metrics.projection_*`; they never alter sold, billed, remaining, at-risk, expired-unused, or overage totals. `GET /api/projection/scenario` recomputes one account's interactive scenarios from the report already in memory and does not refresh or write source data.

### Portfolio plan

The planner opens on **Portfolio**, which pools every burnable package across every account onto one shared calendar and runs the same earliest-deadline-first simulator. This matters because summing per-account required rates assumes one delivery calendar per client and overstates the real requirement: once an early deadline passes, that capacity is available for later work. On the current portfolio the pooled requirement is **8.27 h/week** against a summed **12.08 h/week**. Both are shown, because a reader who adds up the account column deserves to find their own number.

The portfolio view adds:

- **Deadline cliffs:** remaining hours grouped by the date they expire, with the cumulative debt and the critical-ratio pace each cliff demands. The binding deadline is labelled rather than inferred.
- **Who gets served:** the simulated run rolled up per account at the planned capacity, marking each client `fully_served`, `partly_served`, or `starved`, ranked worst-loss first. Selecting a client drills into the existing single-client view.
- **Re-ordering savings:** the loss avoided by spending the *same* observed pace earliest-deadline-first instead of per-account. This comparison covers only accounts that have an observed pace, because a no-signal account has no measured rate to contribute and no measured loss to compare against.

Per-package attribution (`by_package`) records delivered, expiring-unused, and unburned hours for every package, and those three always sum back to its starting balance. Package IDs are namespaced by account, since two accounts can carry the same opportunity-derived ID. When several accounts share one expiration date the cliff row is marked as shared: at an identical deadline the split between them is a scheduling choice, not a fact from the data. `GET /api/projection/portfolio` recomputes the pooled plan with a supplied capacity, window, or finish-by date.

## Context-grounded hour planning

The planner can say how many hours must land each week. It cannot say what work those hours should buy, because that lives in calls, Slack threads, account plans, and open customer asks. The local process holds no SaaS credentials and cannot call Glean's connected tools, so planning is split across the same boundary the remediation workflow already uses.

1. **The brief is deterministic.** `hours_recon/planning.py` assembles reconciled facts only: hours left, deadlines, required and observed pace, the exact package IDs a plan may draw on, recent delivery categories, project owners, and known data-quality flags. No model output enters the local process on this path.

   ```bash
   python3 scripts/hours_recon_planning.py brief --weekly-hours 6
   ```

   Supplying a weekly capacity changes the question from "how do I land everything" to "what do I sacrifice", and the brief then carries each account's `at_planned_capacity` outcome. Because that changes the facts, it also changes the brief digest.

2. **Glean Pi plans against it.** Ask Pi: **"plan my remaining hours."** The project skill at `.glean/skills/hours-recon-plan-hours/SKILL.md` reads the brief, gathers real context for the most urgent accounts through the authenticated session, and proposes sessions back over loopback.

3. **The local app validates and stores proposals.** `POST /api/planning/suggestions` requires the per-process action token and rejects the whole batch unless every session cites a package that exists in the brief, keeps proposed hours within that package's remaining balance, and schedules inside its service window. The submitted `brief_digest` must match a brief rebuilt from the current report, so a plan written against stale hours is refused rather than displayed beside numbers it never saw.

4. **Nothing is a plan until it is accepted.** The **Suggested plan** panel shows each proposal with its rationale and citations. Accept or dismiss is recorded locally; a later planning run replaces only undecided proposals, never revokes a decision, and skips re-asking a session that was already decided. A suggestion whose brief predates the current report is flagged stale.

Suggestions never change reported hours and are never sent anywhere. Messaging an owner or writing to a source system remains a separate, explicitly reviewed action through the Slack and source-action outboxes.

## What these hours can buy

A burn-down says how many hours are left. It cannot say what they were supposed to buy, so an account whose adoption programme never started looks identical to one that is simply back-loaded.

`hours_recon/catalog.py` closes that gap by comparing delivered time against the published Adoption OS hour shape for the package size, then naming the activities in the phases that are behind. Hour allocations and activity names live in `config/adoption_os_catalog.json`, transcribed from Glean's own scoping deck; the module invents no numbers.

How it reads the data:

- **Template selection keys off sold hours, not the tier label.** Published sizes (20 / 50 / 100 / 200) are used verbatim. Anything else, including a 300-hour Strategic package or a multi-package account, is scaled from the nearest published size and flagged `scaled`. One live package carries the tier string `2E+1 hours` from a mangled spreadsheet export, which is exactly why the label is not trusted.
- **Delivered time is attributed by the `billable` and `excluded` flags, not by category text.** Several categories are named "(Non-Billable)" while carrying `billable: true`.
- **A category with no phase mapping is reported, never bucketed.** Unmapped hours surface as `unmapped_categories` so the mapping can be corrected instead of quietly absorbing the error.
- **SA-delivered work is reported outside the template.** It consumes package hours but is not AIOM motion, so every template allocates it zero and spend there is shown separately. Crediting it to an AIOM phase would hide that the enablement budget went elsewhere.
- **Remaining hours fill the earliest under-served phase first.** Adoption OS is sequential; a business-unit workshop before a success plan exists is theatre. Hours left after the recommended shape is satisfied are reported as `surplus_hours` rather than padded onto the last phase.

The shape is a recommendation, not an entitlement: every source slide is labelled "Example" and states that hours can be realigned to client priorities. The dashboard copy says so, and the module reports gaps rather than obligations.

`GET /api/catalog` returns the pooled view plus every account; `GET /api/catalog?account_id=...` returns one account. The analysis is also attached to each account as `account.catalog`, pooled under `catalog`, and summarised in `metrics.catalog_*`. Planning briefs carry the under-served phases as `accounts[].adoption_os`, so proposed sessions name a real workshop instead of a generic "working session".

One known limitation: no Rocketlane category in current use describes COE workshops, incentives, onsites, or celebrations, so **Scale & Sustain Long-Term** can only ever show a gap. A test pins that fact so the mapping is updated deliberately rather than by accident.

## Who delivers these hours

The burn-down states a weekly requirement as if one calendar had to satisfy it. On this portfolio the requester delivered about a fifth of the hours and eleven other people delivered the rest, so 8.27 h/week is really closer to two hours of the AIOM's own time plus brokering the remainder. Those are the same number and completely different jobs, and the difference decides whether the requirement gets acted on or dismissed as impossible.

`hours_recon/delivery.py` attributes every counted hour to the person who logged it, pooled and per account:

- **`implied_self_weekly_hours`** applies the observed delivery split to the pooled requirement. It is labelled an extrapolation of a historical mix in both the payload and the UI, because it is not a forecast, an allocation, or anyone's commitment.
- **`no_self_delivery`** flags an account with logged hours but none from the AIOM. That is a different problem from being behind pace: the account was never worked rather than worked too slowly. On the current portfolio it catches the two accounts holding 58.5 of the 107.5 hours expiring by November.
- **`active`** marks anyone who logged time within `ACTIVE_WINDOW_DAYS` (56, matching the default observed-pace window), so a stale contributor is not mistaken for available capacity.
- Names are derived from the email local part, because Rocketlane returns `user_name: null` on every entry here.
- Email casing is normalised, so one person cannot appear twice.

### Attribution basis

Both this module and the activity catalog attribute **every entry the reconciler counted**, and neither filters on `excluded` or `billable`. Two traps make that the only defensible rule:

- `excluded` is a governance annotation from the remediation store. An approved exclusion does not reduce `billed_hours`, and it is attached later in the report pipeline than these modules run. Filtering on it made attribution disagree with the headline total *and* depend on attach order.
- `billable` does not express intent: several categories are named "(Non-Billable)" while carrying `billable: true`.

So attribution shares the reported hours' basis, and the doubtful portion is surfaced instead as `excluded_hours` and `flagged_hours`. A test asserts per-account and pooled attribution equal `billed_hours`; that invariant is what caught the filter bug.

`GET /api/delivery` returns the pooled mix plus every account; `?account_id=...` returns one. Also attached as `account.delivery`, pooled under `delivery`, and summarised in `metrics.delivery_*`.

## Weekly agenda

A rate answers "am I behind". It does not answer "what do I do on Monday". `hours_recon/agenda.py` turns the pooled requirement into dated weeks, each naming the client, the hours, the Adoption OS phase those hours serve, and who has delivered on that account before. It joins the projection, the activity catalog, and the delivery mix into the one view that is actually actionable.

The agenda burns **day by day**, using the same daily budget, the same earliest-deadline-first order, and the same expiry rule as `projection.simulate`, then buckets the result into Monday-to-Sunday weeks. An earlier version allocated a week at a time and was systematically optimistic: it granted a full week of capacity from the Monday before `as_of` and let a package expiring midweek absorb the whole week, under-reporting loss by up to 6h against the projection panel for the same capacity. Two panels disagreeing about the same number is worse than either being coarse, so the burn math is shared and only the presentation is weekly. A test asserts the agenda's total delivery and total loss equal `simulate` at six different capacities.

Totals cover every week, not only the visible ones. Reporting loss inside the shown window alone let the headline claim nothing expired while a cliff sat one week past the cut-off.

### The realism cap

Uncapped earliest-deadline-first will schedule an entire week onto one client, which no customer can absorb: on the current portfolio, 6 of the first 8 weeks put all 8.27h on a single account. `max_per_account` caps what one client takes in a week and spreads the plan realistically.

It is **off by default**, deliberately. The default agenda must reproduce the projection panel exactly, and any cap diverges from it: displaced hours can only increase loss, never reduce it, which a test pins. On this portfolio, capping at 2h per client per week raises projected loss from 67.9h to 80.5h at 4h/week — the real cost of a plan a client can actually accept. The UI labels the divergence whenever a cap is set, and counts single-client weeks when one is not.

`GET /api/agenda` accepts `weekly_hours`, `max_per_account`, and `weeks`. The agenda is computed on request and never attached to the report, so it cannot affect any reported total.

## Conceding an account

Some hours are not recoverable. An account needing a 12x lift in pace with eleven weeks left is not a scheduling problem, and a dashboard that keeps listing it every week trains its reader to ignore the list. A concession records the decision to stop chasing those hours, with a mandatory reason.

**A concession is a decision about attention, never about accounting.** The conceded hours stay in `at_risk_hours`, in `remaining_hours`, in the attention list, and in every reconciled total. Only planning views skip them. This boundary is the whole design: if conceding could reduce a reported loss, the dashboard would become a tool for making bad news disappear, and a test asserts the reconciled hours are untouched.

Consequences of a concession:

- The weekly agenda stops scheduling the account, and its required rate drops to what is still being chased. On the current portfolio, conceding Golden Gate takes the requirement from 8.27 to 5.24 h/week — which is the honest value of the decision.
- The agenda's loss figure falls, so `conceded_hours` is always reported beside it and named in the headline ("24.9h expire unused overall. 43h conceded and excluded from this plan."). Excluding an account improves the loss number, and a headline that banked that improvement silently would be lying by omission.
- Every hour stays accounted for as delivered, lost, or conceded. A test asserts that sum equals the starting balance with and without concessions, because loss falling is not loss vanishing: capacity freed by a concession is redirected to the accounts still being chased.

A reason is required; without one a concession is indistinguishable from forgetting about the account, which is the behaviour it replaces. Releasing a concession ("Chase again") puts the account straight back into the plan and retains the original row, so the decision history survives.

Stored in the `concessions` table (schema v8) with a partial unique index allowing one active concession per account per scope. `POST /api/concessions/<account_id>/concede` (with a `reason`) and `.../release` both require the per-process action token.

### The mix guardrail

This dashboard measures hours landed. The cheapest way to hit that number is to book more calls, which is precisely the failure mode the AIOM role exists to prevent, so the catalog reports the split between programme work, meetings and ad hoc support, and work outside the template — sitting directly above the phase bars, next to the shape it distorts.

The comparison is against the template's **own** overhead budget rather than any opinion: the scoping deck allocates roughly a tenth of a package to "Meetings & Ad Hoc Support". On the current portfolio, 42.2% of delivered hours went there against a budgeted 8.7% — 4.8x over — while Expand & Create Stickiness received 0.5 of 104 recommended hours. One account has spent 100% of its delivered time in meetings.

Available as `catalog.mix` and `account.catalog.mix`, with `metrics.catalog_overhead_share_pct` and `metrics.catalog_recommended_overhead_share_pct`. `overhead_ratio` is `None` rather than a divide-by-zero when there is nothing to compare.

## Calculation rules

For each billable time entry, packages are eligible when:

```text
close_date <= entry_date <= close_date + 1 year
```

Eligible capacity is consumed by earliest expiration, then close date, then stable package ID. Packages active on the time-entry date are used first. Historical entries that predate an entitlement consume the earliest later package that has closed by the report date and are surfaced as `pre_entitlement_activity` timing warnings. Packages still in the future remain unavailable. Time beyond all eligible sold capacity, or after expiration without a later entitlement, is overage. Negative Rocketlane corrections reduce overage first and then reverse the latest consumed package capacity; corrections larger than prior usage are surfaced for review. The configured `HOURS_RECON_TIMEZONE` controls the report date and Monday-based weekly boundaries.

Risk bands for unused hours:

- Expired: expiration is before the report date
- Critical: 0–30 days
- High: 31–60 days
- Medium: 61–90 days
- Healthy: more than 90 days

## Tests

```bash
python3 -m unittest discover -v
```

The suite covers package inference, canonical ProductCode mappings, explicit service periods, evidence-tier weakest-link behavior, governed/provisional conservation, aliases and match provenance, remediation path validation and ranking, systemic grouping with account instances, deterministic fingerprints, T2 closure with optional T1 targets, retrieval idempotency, regression reopening, clean v1 reset, requester/scope isolation, Slack MCP queue idempotency, claim-before-send transitions, uncertain-delivery duplicate prevention, safe permalink evidence, preparation/copy/send tracking, private persistence, collision safety, fuzzy suggestions, FIFO allocation, pre-entitlement timing, future-entitlement isolation, inclusive expiration, overage, billable filtering, weekly activity, risk boundaries, burn-down observed and required rates, FIFO scenario simulation, future package windows, projection idempotency and total isolation, deterministic ordering, JSON output, and total rollups.

`tests/test_mcp_pipeline.py` additionally covers the batched refresh path: SOQL subquery and columnar payload equivalence, OpportunityLineItem precedence over quote lines, approved-over-primary quote selection with no combining, quote service-window inheritance, time-entry deduplication, explicit auditing of zero-opportunity accounts, stale-report-date and out-of-scope rejection, coverage derivation from pagination evidence, refusal to publish incomplete coverage, binding TTL and degradation, the locked minimal snapshot schema, and validator detection of injected count, source, scope, hours, and governance drift.

## Repository layout

```text
app.py                       Local HTTP server
hours_recon/salesforce.py    Salesforce REST connector
hours_recon/rocketlane.py    Rocketlane REST connector
hours_recon/inference.py     Package inference and exact SKU mappings
hours_recon/evidence.py      Tier scoring and governed/provisional partitions
hours_recon/matching.py     Conservative matching with provenance
hours_recon/mcp_normalize.py Raw MCP payloads to schema-v1 snapshot, audits, and coverage
hours_recon/mcp_validate.py  Deterministic snapshot and report validation checks
hours_recon/reconcile.py     FIFO, risk, weekly checks, totals
hours_recon/projection.py    Observed pace, required pace, FIFO burn-down scenarios, and the pooled portfolio plan
hours_recon/planning.py      Deterministic planning briefs and suggestion validation
hours_recon/catalog.py       Adoption OS activity catalog: what the remaining hours can buy
hours_recon/delivery.py      Delivery attribution: who logged the hours, and the personal share
hours_recon/agenda.py        Dated weekly plan joining hours, activity, and deliverer
hours_recon/attention.py     Differentiated attention rows: pace, deliverer mix, phase, and the decision
hours_recon/brokering.py     Deterministic asks for delivery capacity
hours_recon/outreach.py       Deterministic AE/AISM digests and client email drafts
hours_recon/quality.py        Compact data-quality scorecard for Summary
hours_recon/remediation_policy.py  Versioned path catalog and recommendation policy
hours_recon/remediation.py   Workstream grouping, identities, impact, and Slack formatting
hours_recon/remediation_execution.py  MCP packets, source links, capability boundaries, and owner handoffs
hours_recon/remediation_store.py  Private SQLite planner, source-action, and Slack outbox persistence
hours_recon/service.py       Refresh, cache, governance, and planner orchestration
hours_recon/source_refresh.py  Dashboard-triggered full source refresh via a local command
scripts/hours_recon_source_outbox.py  Loopback source-action helper used by the Pi skill
scripts/hours_recon_request_refresh.py  Queues a source refresh for the Pi automation and waits for publication
scripts/hours_recon_planning.py  Loopback planning-brief and suggestion helper used by the Pi skill
scripts/hours_recon_slack_outbox.py  Loopback remediation Slack helper used by the Pi skill
scripts/hours_recon_outreach_outbox.py  Loopback staff/client outreach helper
.glean/skills/hours-recon-source-execute/  Authenticated Salesforce/Rocketlane write playbook
.glean/skills/hours-recon-plan-hours/  Context-grounded hour planning playbook
.glean/skills/hours-recon-slack-send/  Authenticated remediation + AE/AISM Slack send playbook
.glean/skills/hours-recon-client-email-send/  Authenticated client Gmail send playbook
.glean/skills/hours-recon-ask-send/  Authenticated brokering-ask send playbook
scripts/hours_recon_ask_outbox.py  Loopback brokering-ask helper used by the Pi skill
static/index.html            Interactive dashboard
config/                      Package and account mappings
config/mcp_bindings.json     Pinned MCP servers, tools, and field names (cache, not truth)
tests/                       Unit and integration-shape tests
```
