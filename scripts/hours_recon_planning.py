#!/usr/bin/env python3
"""Read the Hours Recon planning brief and propose a plan back for review.

The dashboard cannot reach Glean, and this script does not try to. It moves
deterministic facts out and reviewed proposals in, over loopback only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

DEFAULT_BASE_URL = "http://127.0.0.1:8765"


def _base_url() -> str:
    value = os.getenv("HOURS_RECON_URL", DEFAULT_BASE_URL).rstrip("/")
    parsed = urlsplit(value)
    if parsed.scheme != "http" or (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}:
        raise RuntimeError("HOURS_RECON_URL must be a loopback HTTP URL.")
    return value


def _request(path: str, *, token: Optional[str] = None, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    base = _base_url()
    headers = {"Accept": "application/json", "Origin": base}
    data = None
    method = "GET"
    if token:
        headers["X-Hours-Recon-Action-Token"] = token
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"
    request = Request(base + path, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=15) as response:
            raw = response.read(4_000_000)
            return json.loads(raw.decode("utf-8")) if raw else {}
    except HTTPError as exc:
        raw = exc.read(10_000).decode("utf-8", errors="replace")
        try:
            detail = json.loads(raw).get("error") or raw
        except json.JSONDecodeError:
            detail = raw
        raise RuntimeError(f"Hours Recon API returned {exc.code}: {detail}") from exc
    except URLError as exc:
        raise RuntimeError(f"Hours Recon is unavailable at {base}: {exc.reason}") from exc


def _token() -> str:
    data = _request("/api/data")
    token = str((data.get("remediation_queue") or {}).get("action_token") or "")
    if not token:
        raise RuntimeError("Hours Recon did not return a remediation action token.")
    return token


def main() -> int:
    parser = argparse.ArgumentParser(description="Hours Recon planning brief and plan suggestions.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    brief_parser = subparsers.add_parser("brief", help="Print the deterministic planning brief.")
    brief_parser.add_argument("--window", default="8w", choices=["4w", "8w", "13w"])
    brief_parser.add_argument("--weekly-hours", type=float, default=None,
                              help="Your honest weekly capacity. Changes the plan from 'land everything' to 'what do I sacrifice'.")

    propose_parser = subparsers.add_parser("propose", help="Submit proposed sessions for local review.")
    propose_parser.add_argument("--file", required=True,
                                help="JSON file: {\"brief_digest\": ..., \"sessions\": [...]}. Use - for stdin.")
    propose_parser.add_argument("--window", default="8w", choices=["4w", "8w", "13w"])
    propose_parser.add_argument("--weekly-hours", type=float, default=None)

    subparsers.add_parser("list", help="List stored plan suggestions.")

    args = parser.parse_args()

    if args.command == "brief":
        query = {"window": args.window}
        if args.weekly_hours is not None:
            query["weekly_hours"] = args.weekly_hours
        result = _request("/api/planning/brief?" + urlencode(query))
    elif args.command == "list":
        result = {"suggestions": _request("/api/data").get("plan_suggestions") or []}
    else:
        raw = sys.stdin.read() if args.file == "-" else open(args.file, "r", encoding="utf-8").read()
        payload = json.loads(raw)
        body = {
            "brief_digest": payload.get("brief_digest"),
            "sessions": payload.get("sessions") or [],
            "source": payload.get("source") or "glean_pi",
            "window": args.window,
        }
        if args.weekly_hours is not None:
            body["weekly_hours"] = args.weekly_hours
        result = _request("/api/planning/suggestions", token=_token(), body=body)
    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
