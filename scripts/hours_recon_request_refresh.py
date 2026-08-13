#!/usr/bin/env python3
"""Request a full source refresh and wait for Glean Pi to publish it.

This is the command behind the dashboard's **Refresh from source** button.

The local server cannot pull from Salesforce or Rocketlane itself: the
authenticated MCP session belongs to Glean Pi, and there is no CLI on this
machine to borrow it with. Rather than leave the button inert, this script turns
a button press into a request that the authenticated side can act on:

1. It records a pending request in ``var/source_refresh_request.json``.
2. The ``Hours Recon source refresh`` Pi automation notices the request and runs
   the ordinary ``hours-recon-refresh`` skill, which performs the real pull,
   validates it, and atomically publishes ``var/mcp_snapshot.json``.
3. This script watches the snapshot's retrieval identity and exits 0 as soon as a
   genuinely new pull lands, which is the dashboard's own success condition.

The honesty rules are deliberate:

* Waiting is not succeeding. If no new snapshot appears before the deadline the
  script exits non-zero with an actionable message, so the dashboard reports a
  failure and keeps showing the previous corrected report.
* The snapshot identity must actually change. A rewritten but identical snapshot
  is not a refresh, and this script will not treat it as one.
* It never edits reconciled hours. Publishing is the skill's job and applying
  saved corrections is the importer's job.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Dict, Optional
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hours_recon.config import settings  # noqa: E402

POLL_SECONDS = 5
#: Kept under the server's own job timeout so the wait ends with this script's
#: actionable message rather than a generic "command did not finish".
DEFAULT_WAIT_SECONDS = 1500
REQUEST_FILENAME = "source_refresh_request.json"


def snapshot_identity(path: Path) -> Optional[Dict[str, str]]:
    """Identify a published snapshot, preferring the workflow's retrieval ID."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    identity = {"retrieval_id": "", "through_date": "", "digest": sha256(raw).hexdigest()}
    try:
        meta = (json.loads(raw) or {}).get("meta") or {}
        identity["retrieval_id"] = str(meta.get("retrieval_id") or "")
        identity["through_date"] = str(meta.get("through_date") or "")
    except ValueError:
        pass
    return identity


def write_request(path: Path, *, requested_by: str, baseline: Optional[Dict[str, str]]) -> Dict[str, Any]:
    """Record a pending refresh request for the automation to pick up.

    Written atomically so the automation never reads a half-written request, and
    carrying the baseline identity so a late-arriving automation can tell whether
    the pull it is about to run is still wanted.
    """
    request = {
        "id": f"srr_{uuid4().hex[:12]}",
        "status": "pending",
        "requested_at": datetime.now(timezone.utc).isoformat(),
        "requested_by": requested_by,
        "source": "dashboard",
        "baseline": baseline or {},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(request, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return request


def complete_request(path: Path, *, identity: Dict[str, str]) -> None:
    """Mark the request satisfied so a later automation run does not re-pull."""
    try:
        request = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    request["status"] = "completed"
    request["completed_at"] = datetime.now(timezone.utc).isoformat()
    request["published"] = identity
    try:
        path.write_text(json.dumps(request, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def changed(baseline: Optional[Dict[str, str]], current: Optional[Dict[str, str]]) -> bool:
    """True only when a genuinely different snapshot has been published."""
    if not current:
        return False
    if not baseline:
        return True
    if baseline.get("retrieval_id") and current.get("retrieval_id"):
        return current["retrieval_id"] != baseline["retrieval_id"]
    return current.get("digest") != baseline.get("digest")


def main() -> int:
    resolved = settings()
    snapshot_path = Path(resolved["mcp_snapshot_path"])
    request_path = snapshot_path.parent / REQUEST_FILENAME
    try:
        wait_seconds = int(os.getenv("HOURS_RECON_SOURCE_REFRESH_WAIT_SECONDS", str(DEFAULT_WAIT_SECONDS)))
    except ValueError:
        wait_seconds = DEFAULT_WAIT_SECONDS

    baseline = snapshot_identity(snapshot_path)
    requester = str(resolved.get("mcp_requester_email") or "dashboard")
    request = write_request(request_path, requested_by=requester, baseline=baseline)
    print(f"Requested a full source refresh ({request['id']}).", flush=True)
    print(
        "Waiting for Glean Pi to publish a new snapshot. "
        f"Baseline retrieval_id={(baseline or {}).get('retrieval_id') or 'none'}",
        flush=True,
    )

    deadline = time.monotonic() + max(POLL_SECONDS, wait_seconds)
    while time.monotonic() < deadline:
        time.sleep(POLL_SECONDS)
        current = snapshot_identity(snapshot_path)
        if changed(baseline, current):
            complete_request(request_path, identity=current or {})
            print(
                "A new snapshot was published: "
                f"retrieval_id={current.get('retrieval_id') or 'unknown'} "
                f"through_date={current.get('through_date') or 'unknown'}",
                flush=True,
            )
            return 0

    print(
        "No new snapshot was published before the deadline, so nothing was refreshed.\n"
        "Check that Glean Pi is running and the 'Hours Recon source refresh' automation is active, "
        "or ask Pi directly: \"Run Hours Recon MCP refresh\".",
        file=sys.stderr,
        flush=True,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
