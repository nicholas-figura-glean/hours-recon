"""Forward-looking burn-down projection against entitlement deadlines.

The reconciliation engine answers "where do the hours stand today". It says
nothing about whether the remaining hours can actually be delivered before they
expire, which is the question that decides how a week is spent. This module
answers that, and only that.

Three deliberate boundaries:

* **It never changes reported hours.** Every figure here is derived from the
  allocated report and written under separate keys, so `sold`, `billed`,
  `remaining`, `at_risk`, and `expired_unused` stay byte-identical. A projection
  is an opinion about the future; the reconciliation is a statement about the
  past, and the two must not be confusable.
* **The deadline is the existing expiration date**, Salesforce close date plus
  one year, inclusive, exactly as ``reconcile`` computes it. No new source field
  and no second definition of "renewal".
* **It is pure and idempotent**, like ``attach_consumption``, so a report loaded
  from cache gains these fields on read instead of rendering an empty panel.

Why the simulation runs in ``float`` when the rest of the codebase is strict
``Decimal``: Decimal exists here to make *allocation* exactly reconcilable
against the source systems. A projection has no source of truth to reconcile
against, and the scenario search below evaluates the burn thousands of times.
Floats are deterministic for identical input, the outputs are rounded to the
same two decimals as every other hours figure, and nothing in this module is
ever fed back into allocation.

Burn accrues on a calendar-day basis (``weekly / 7``). That is a projection
convention, not a delivery schedule: it makes a rate comparable across partial
weeks without pretending to know which weekdays anyone works.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Any, Dict, List, Mapping, MutableMapping, Optional, Sequence, Tuple

from .dates import parse_date

#: Trailing windows offered as the "current pace" basis, in days.
#: A short window reacts to a delivery push, a long window survives a quiet
#: fortnight. Neither is correct on its own, so the reader chooses.
OBSERVED_WINDOWS: Dict[str, int] = {"4w": 28, "8w": 56, "13w": 91}
DEFAULT_WINDOW = "8w"

#: A trailing window is only a usable rate if the account was actually live for
#: enough of it. Below this, the account reports "no signal" rather than a rate
#: extrapolated from a single busy afternoon.
MIN_OBSERVED_DAYS = 14

#: Sustained weekly hours on one account beyond which "just burn faster" stops
#: being a plan. Used to label a required rate as implausible, never to hide it.
IMPLAUSIBLE_WEEKLY_HOURS = 20.0

#: Burn-down chart resolution. A year of weekly points is 53; the cap only
#: guards against a pathological expiration date far in the future.
MAX_SCHEDULE_POINTS = 80

#: Tolerance for "landed at zero", in hours. Below six minutes, a leftover is
#: rounding noise, not a delivery gap.
ZERO_TOLERANCE = 0.01


def _float(value: Any) -> float:
    try:
        return float(value if value not in (None, "") else 0)
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return 0.0


def _round(value: float) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01")))


def _round_up(value: float) -> float:
    """Round a *requirement* away from zero.

    A required rate rounded to the nearest cent can land just under the true
    minimum, and the simulation then reports a tenth of an hour expiring unused
    on the very scenario named "land every hour". A requirement always rounds up,
    so the number shown is genuinely sufficient.
    """
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_CEILING))


def _entry_hours(entry: Mapping[str, Any]) -> float:
    """Hours on a time entry, matching ``reconcile._hours`` semantics."""
    if entry.get("hours") is not None:
        return _float(entry.get("hours"))
    return _float(entry.get("minutes")) / 60.0


# --------------------------------------------------------------------------- #
# Current pace
# --------------------------------------------------------------------------- #


def observed_weekly_rates(
    entries: Sequence[Mapping[str, Any]], as_of: date
) -> Dict[str, Optional[float]]:
    """Delivered hours per week over each trailing window.

    Only positive hours count. A negative correction is a bookkeeping event, not
    a slower week, and letting it reduce the observed pace would understate what
    the team is capable of delivering.

    The divisor is the window clipped to the account's first entry, so an
    account that started billing three weeks ago is not reported as delivering
    at a quarter of its real pace. The clipped span is then extended by six days
    to remove the opposite bias: an account billing every Monday for three weeks
    has four entries inside a 22-day span, and dividing by 3.1 weeks would
    overstate its pace by a third. Crediting the first entry's own week in full
    makes a steady weekly cadence report exactly its weekly figure, whether the
    account is three weeks old or three years old.
    """
    dated: List[Tuple[date, float]] = []
    for entry in entries or []:
        raw = entry.get("date")
        if not raw:
            continue
        try:
            entry_date = parse_date(raw)
        except (TypeError, ValueError):
            continue
        if entry_date > as_of:
            continue
        hours = _entry_hours(entry)
        if hours > 0:
            dated.append((entry_date, hours))

    rates: Dict[str, Optional[float]] = {}
    first_entry = min((item[0] for item in dated), default=None)
    for name, days in OBSERVED_WINDOWS.items():
        if first_entry is None:
            rates[name] = None
            continue
        window_start = as_of - timedelta(days=days - 1)
        effective_start = max(window_start, first_entry)
        # Measured coverage decides whether there is a signal at all; the padded
        # span is only the divisor.
        elapsed_days = (as_of - effective_start).days + 1
        if elapsed_days < MIN_OBSERVED_DAYS:
            rates[name] = None
            continue
        divisor_days = min(elapsed_days + 6, days)
        total = sum(hours for entry_date, hours in dated if entry_date >= window_start)
        rates[name] = _round(total / (divisor_days / 7.0))
    return rates


# --------------------------------------------------------------------------- #
# Burnable capacity
# --------------------------------------------------------------------------- #


def burnable_packages(account: Mapping[str, Any], as_of: date) -> List[Dict[str, Any]]:
    """Packages that still have hours and a window reaching past today.

    An already-expired package is excluded: its leftover is a loss the report
    records as ``expired_unused_hours`` and no future plan can recover it. A
    package that has not closed yet *is* included, but its burn window opens at
    its close date, because the allocator will not draw from entitlement the
    customer does not have.
    """
    burnable: List[Dict[str, Any]] = []
    for package in account.get("packages") or []:
        remaining = _float(package.get("remaining_hours"))
        if remaining <= ZERO_TOLERANCE:
            continue
        try:
            expiration = parse_date(package["expiration_date"])
            close = parse_date(package["close_date"])
        except (KeyError, TypeError, ValueError):
            continue
        if expiration < as_of:
            continue
        start = max(close, as_of)
        if start > expiration:
            continue
        burnable.append({
            "id": str(package.get("id") or ""),
            "label": _package_label(package),
            "account_id": str(account.get("id") or ""),
            "account_name": str(account.get("name") or ""),
            "remaining_hours": remaining,
            "start": start,
            "end": expiration,
            "close_date": close.isoformat(),
            "expiration_date": expiration.isoformat(),
            "starts_later": start > as_of,
        })
    burnable.sort(key=lambda item: (item["end"], item["start"], item["id"]))
    return burnable


def _package_label(package: Mapping[str, Any]) -> str:
    """Package name for a projection row.

    ``consumption.package_label`` is the canonical implementation and is reused
    when importable; this module keeps a local fallback only so the projection
    never fails on an unusual package shape.
    """
    try:
        from .consumption import package_label

        return package_label(package)
    except Exception:  # pragma: no cover - defensive
        return str(package.get("id") or "Unnamed package")


# --------------------------------------------------------------------------- #
# Simulation
# --------------------------------------------------------------------------- #


def simulate(
    packages: Sequence[Mapping[str, Any]],
    as_of: date,
    weekly_hours: float,
    horizon_end: date,
) -> Dict[str, Any]:
    """Burn ``weekly_hours`` FIFO by expiration and report what survives.

    FIFO by expiration mirrors ``_allocate_account`` exactly: hours delivered
    today draw from the entitlement that dies soonest. Projecting under any
    other order would produce a plan the allocator then contradicts.

    Hours left on a package whose window closes inside the horizon are
    ``expiring_unused``: a real, dated loss. Hours left on a package whose
    window closes after the horizon are ``unburned``: not yet lost, just not
    reached by this deadline. Collapsing the two would either invent losses or
    hide them.

    ``by_package`` attributes every hour to the entitlement it came from, so a
    pooled portfolio run can answer "who actually gets served at this capacity"
    rather than only reporting a total. Delivered, expired, and unburned hours
    sum back to the package's starting balance by construction.
    """
    daily = max(_float(weekly_hours), 0.0) / 7.0
    balances = {item["id"]: _float(item["remaining_hours"]) for item in packages}
    starting = dict(balances)
    delivered_by_package = {item["id"]: 0.0 for item in packages}
    expired_by_package = {item["id"]: 0.0 for item in packages}
    ordered = sorted(packages, key=lambda item: (item["end"], item["start"], item["id"]))
    delivered = 0.0
    expiring_unused = 0.0
    losses: List[Dict[str, Any]] = []
    schedule: List[Dict[str, Any]] = []

    total_start = sum(balances.values())
    # One point per week, thinned out only if the horizon is long enough to blow
    # past the cap. The chart is a shape, not a ledger, so a coarser stride on a
    # multi-year horizon costs nothing.
    days_total = max((horizon_end - as_of).days + 1, 1)
    weeks_total = -(-days_total // 7)
    week_stride = max(1, -(-weeks_total // MAX_SCHEDULE_POINTS))
    sample_every = 7 * week_stride
    schedule.append({"date": as_of.isoformat(), "remaining_hours": _round(total_start), "delivered_hours": 0.0})

    day = as_of
    index = 0
    while day <= horizon_end:
        budget = daily
        for package in ordered:
            if budget <= 0:
                break
            if not (package["start"] <= day <= package["end"]):
                continue
            balance = balances[package["id"]]
            if balance <= 0:
                continue
            applied = min(budget, balance)
            balances[package["id"]] = balance - applied
            budget -= applied
            delivered += applied
            delivered_by_package[package["id"]] += applied
        for package in ordered:
            if package["end"] == day and balances[package["id"]] > ZERO_TOLERANCE:
                lost = balances[package["id"]]
                balances[package["id"]] = 0.0
                expiring_unused += lost
                expired_by_package[package["id"]] += lost
                losses.append({
                    "package_id": package["id"],
                    "package_label": package["label"],
                    "expiration_date": package["end"].isoformat(),
                    "hours": _round(lost),
                })
        index += 1
        if (day == horizon_end or index % sample_every == 0) and schedule[-1]["date"] != day.isoformat():
            schedule.append({
                "date": day.isoformat(),
                "remaining_hours": _round(sum(balances.values())),
                "delivered_hours": _round(delivered),
            })
        day += timedelta(days=1)

    unburned = sum(balances.values())
    by_package = [{
        "package_id": item["id"],
        "package_label": item["label"],
        "account_id": str(item.get("account_id") or ""),
        "account_name": str(item.get("account_name") or ""),
        "expiration_date": item["end"].isoformat(),
        "starting_hours": _round(starting[item["id"]]),
        "delivered_hours": _round(delivered_by_package[item["id"]]),
        "expiring_unused_hours": _round(expired_by_package[item["id"]]),
        "unburned_hours": _round(balances[item["id"]]),
    } for item in ordered]
    return {
        "weekly_hours": _round(weekly_hours),
        "horizon_end": horizon_end.isoformat(),
        "delivered_hours": _round(delivered),
        "expiring_unused_hours": _round(expiring_unused),
        "unburned_hours": _round(unburned),
        "lands_at_zero": expiring_unused <= ZERO_TOLERANCE and unburned <= ZERO_TOLERANCE,
        "losses": losses,
        "first_loss": losses[0] if losses else None,
        "schedule": schedule,
        "by_package": by_package,
    }


def required_weekly_hours(
    packages: Sequence[Mapping[str, Any]], as_of: date
) -> Tuple[Optional[float], Optional[Dict[str, Any]]]:
    """Smallest flat weekly rate that clears every package before it expires.

    The lower bound is the critical ratio: for each deadline, everything
    expiring on or before it must be delivered by then, so the rate is at least
    ``cumulative_remaining / weeks_to_that_deadline``. The deadline that
    maximises that ratio is the binding constraint, and it is usually *not* the
    nearest one, which is why this is worth computing rather than eyeballing.

    A package that opens later than today breaks the closed form, because a flat
    rate from today cannot draw on entitlement that has not started. When the
    bound turns out to be infeasible, it is corrected by bisection against the
    same simulator the scenarios use, so the answer stays consistent with what
    the panel shows.
    """
    if not packages:
        return None, None
    ordered = sorted(packages, key=lambda item: (item["end"], item["start"], item["id"]))
    horizon_end = ordered[-1]["end"]
    cumulative = 0.0
    bound = 0.0
    binding: Optional[Dict[str, Any]] = None
    for package in ordered:
        cumulative += _float(package["remaining_hours"])
        weeks = ((package["end"] - as_of).days + 1) / 7.0
        if weeks <= 0:
            continue
        ratio = cumulative / weeks
        if ratio > bound:
            bound = ratio
            binding = {
                "package_id": package["id"],
                "package_label": package["label"],
                "expiration_date": package["end"].isoformat(),
                "hours_due_by_then": _round(cumulative),
                "weeks": _round(weeks),
            }
    if bound <= 0:
        return None, None

    if simulate(ordered, as_of, bound, horizon_end)["lands_at_zero"]:
        return _round_up(bound), binding

    low, high = bound, max(bound * 2, bound + 1.0)
    for _ in range(24):
        if simulate(ordered, as_of, high, horizon_end)["lands_at_zero"]:
            break
        low, high = high, high * 2
    else:  # pragma: no cover - a finite horizon always has a feasible rate
        return _round_up(high), binding
    for _ in range(32):
        if high - low <= ZERO_TOLERANCE:
            break
        mid = (low + high) / 2
        if simulate(ordered, as_of, mid, horizon_end)["lands_at_zero"]:
            high = mid
        else:
            low = mid
    return _round_up(high), binding


# --------------------------------------------------------------------------- #
# Account projection
# --------------------------------------------------------------------------- #


def project_account(
    account: Mapping[str, Any],
    as_of: date,
    *,
    window: str = DEFAULT_WINDOW,
    target_date: Optional[date] = None,
    capacity_weekly_hours: Optional[float] = None,
) -> Dict[str, Any]:
    """Build the full projection for one account.

    ``target_date`` and ``capacity_weekly_hours`` are the two questions a person
    actually asks: "can I finish by this date" and "what happens if I can only
    give it this many hours a week". Both are optional; without them the account
    still reports its current pace, its required pace, and the gap.
    """
    basis = window if window in OBSERVED_WINDOWS else DEFAULT_WINDOW
    packages = burnable_packages(account, as_of)
    rates = observed_weekly_rates(account.get("entries") or [], as_of)
    observed = rates.get(basis)
    burnable_hours = sum(item["remaining_hours"] for item in packages)

    projection: Dict[str, Any] = {
        "as_of": as_of.isoformat(),
        "observed_window": basis,
        "observed_weekly_hours": observed,
        "observed_weekly_hours_by_window": rates,
        "burnable_hours": _round(burnable_hours),
        "expired_unused_hours": _round(_float(account.get("expired_unused_hours"))),
        "package_count": len(packages),
        "packages": [],
        "scenarios": [],
        "required_weekly_hours": None,
        "binding_deadline": None,
        "first_deadline": None,
        "final_deadline": None,
        "weeks_to_first_deadline": None,
        "weeks_to_final_deadline": None,
        "lift_ratio": None,
        "verdict": "nothing_to_burn",
        "headline": "No hours left to plan.",
    }
    if not packages:
        return projection

    first_deadline = packages[0]["end"]
    final_deadline = max(item["end"] for item in packages)
    horizon_end = max(final_deadline, target_date) if target_date else final_deadline
    projection["first_deadline"] = first_deadline.isoformat()
    projection["final_deadline"] = final_deadline.isoformat()
    projection["weeks_to_first_deadline"] = _round(((first_deadline - as_of).days + 1) / 7.0)
    projection["weeks_to_final_deadline"] = _round(((final_deadline - as_of).days + 1) / 7.0)

    required, binding = required_weekly_hours(packages, as_of)
    projection["required_weekly_hours"] = required
    projection["binding_deadline"] = binding

    projection["packages"] = [{
        "package_id": item["id"],
        "package_label": item["label"],
        "remaining_hours": _round(item["remaining_hours"]),
        "close_date": item["close_date"],
        "expiration_date": item["expiration_date"],
        "starts_later": item["starts_later"],
        "weeks_available": _round(((item["end"] - item["start"]).days + 1) / 7.0),
        "required_weekly_hours": _round_up(
            item["remaining_hours"] / max(((item["end"] - item["start"]).days + 1) / 7.0, 1 / 7.0)
        ),
    } for item in packages]

    scenarios: List[Dict[str, Any]] = []
    if observed is not None:
        status_quo = simulate(packages, as_of, observed, horizon_end)
        status_quo.update({
            "id": "status_quo",
            "name": "Keep the current pace",
            "detail": f"{observed:g}h/week, your trailing {basis} average.",
        })
        scenarios.append(status_quo)
    if required is not None:
        land = simulate(packages, as_of, required, horizon_end)
        land.update({
            "id": "land_at_zero",
            "name": "Land every hour",
            "detail": f"{required:g}h/week clears every package before it expires.",
        })
        scenarios.append(land)
    if capacity_weekly_hours is not None:
        capped = simulate(packages, as_of, max(_float(capacity_weekly_hours), 0.0), horizon_end)
        capped.update({
            "id": "capacity",
            "name": "Cap the weekly hours",
            "detail": f"{_round(_float(capacity_weekly_hours)):g}h/week is all the capacity available.",
        })
        scenarios.append(capped)
    if target_date is not None:
        capped_packages = [
            {**item, "end": min(item["end"], target_date)}
            for item in packages
            if item["start"] <= target_date
        ]
        by_date, _ = required_weekly_hours(capped_packages, as_of) if capped_packages else (None, None)
        if by_date is not None:
            run = simulate(packages, as_of, by_date, min(horizon_end, target_date))
            reachable = sum(item["remaining_hours"] for item in capped_packages)
            run.update({
                "id": "hit_target_date",
                "name": f"Finish by {target_date.isoformat()}",
                "detail": (
                    f"{by_date:g}h/week lands {_round(reachable):g}h by {target_date.isoformat()}."
                    if reachable >= burnable_hours - ZERO_TOLERANCE
                    else f"{by_date:g}h/week is the most that date can absorb; "
                         f"{_round(burnable_hours - reachable):g}h only becomes available later."
                ),
                "target_date": target_date.isoformat(),
            })
            scenarios.append(run)
    projection["scenarios"] = scenarios

    projection.update(_verdict(projection, observed, required, scenarios))
    return projection


def _verdict(
    projection: Mapping[str, Any],
    observed: Optional[float],
    required: Optional[float],
    scenarios: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    """One word for the state of the account, plus the sentence behind it.

    ``no_signal`` is a distinct outcome from ``behind`` on purpose. An account
    with no recent delivery has no pace to extrapolate, and reporting it as
    "behind by 100%" would be a fabricated number dressed as a measurement.
    """
    burnable = _float(projection.get("burnable_hours"))
    if required is None:
        return {"verdict": "nothing_to_burn", "headline": "No hours left to plan.", "lift_ratio": None}
    if observed is None:
        return {
            "verdict": "no_signal",
            "headline": (
                f"No recent delivery to project from. Clearing {burnable:g}h needs "
                f"{required:g}h/week from today."
            ),
            "lift_ratio": None,
        }
    status_quo = next((item for item in scenarios if item.get("id") == "status_quo"), None)
    projected_loss = _float(status_quo.get("expiring_unused_hours")) if status_quo else 0.0
    lift_ratio = _round(required / observed) if observed > 0 else None
    if projected_loss <= ZERO_TOLERANCE:
        return {
            "verdict": "on_pace",
            "headline": f"On pace at {observed:g}h/week; nothing expires unused.",
            "lift_ratio": lift_ratio,
        }
    verdict = "unreachable" if required > IMPLAUSIBLE_WEEKLY_HOURS else "behind"
    tail = (
        f"Landing it all needs {required:g}h/week, which is more than one client can absorb."
        if verdict == "unreachable"
        else f"Landing it all needs {required:g}h/week."
    )
    return {
        "verdict": verdict,
        "headline": f"At {observed:g}h/week you lose {projected_loss:g}h. {tail}",
        "lift_ratio": lift_ratio,
    }


# --------------------------------------------------------------------------- #
# Portfolio plan
# --------------------------------------------------------------------------- #


def portfolio_packages(
    accounts: Sequence[Mapping[str, Any]], as_of: date
) -> List[Dict[str, Any]]:
    """Every burnable package across the portfolio on one shared calendar.

    Package IDs are namespaced by account because two accounts can carry the
    same opportunity-derived ID, and the simulator keys its balances on that ID.
    A collision would silently merge two clients' entitlement.
    """
    pooled: List[Dict[str, Any]] = []
    for account in accounts:
        account_id = str(account.get("id") or "")
        for package in burnable_packages(account, as_of):
            pooled.append({**package, "id": f"{account_id}:{package['id']}", "package_id": package["id"]})
    pooled.sort(key=lambda item: (item["end"], item["start"], item["id"]))
    return pooled


def deadline_cliffs(
    packages: Sequence[Mapping[str, Any]], as_of: date
) -> List[Dict[str, Any]]:
    """Hours grouped by the date they die, with the pace each cliff demands.

    This is the portfolio's real shape: not eight independent accounts, but a
    handful of dates with a cumulative debt behind each one. The rate column is
    the critical ratio for that cliff, so the binding constraint is visible
    rather than inferred.
    """
    grouped: Dict[str, Dict[str, Any]] = {}
    for package in sorted(packages, key=lambda item: (item["end"], item["id"])):
        key = package["end"].isoformat()
        row = grouped.setdefault(key, {
            "expiration_date": key,
            "hours": 0.0,
            "accounts": [],
            "weeks_away": _round(((package["end"] - as_of).days + 1) / 7.0),
        })
        row["hours"] += _float(package["remaining_hours"])
        name = str(package.get("account_name") or "")
        if name and name not in row["accounts"]:
            row["accounts"].append(name)

    cliffs: List[Dict[str, Any]] = []
    cumulative = 0.0
    for key in sorted(grouped):
        row = grouped[key]
        cumulative += row["hours"]
        weeks = max(_float(row["weeks_away"]), 1 / 7.0)
        cliffs.append({
            "expiration_date": row["expiration_date"],
            "hours": _round(row["hours"]),
            "cumulative_hours": _round(cumulative),
            "weeks_away": row["weeks_away"],
            "required_weekly_hours_to_here": _round_up(cumulative / weeks),
            "accounts": row["accounts"],
        })
    return cliffs


def _triage(scenario: Mapping[str, Any], pooled: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Roll a simulated run up to one row per account.

    The point of a shared-capacity plan is that it produces winners and losers.
    Naming them is the deliverable; a portfolio total alone cannot be acted on.
    """
    by_account: Dict[str, Dict[str, Any]] = {}
    labels = {item["id"]: item for item in pooled}
    for row in scenario.get("by_package") or []:
        package = labels.get(row["package_id"], {})
        account_id = str(row.get("account_id") or package.get("account_id") or "")
        entry = by_account.setdefault(account_id, {
            "account_id": account_id,
            "account_name": str(row.get("account_name") or package.get("account_name") or ""),
            "burnable_hours": 0.0,
            "delivered_hours": 0.0,
            "expiring_unused_hours": 0.0,
            "unburned_hours": 0.0,
            "first_deadline": row["expiration_date"],
        })
        entry["burnable_hours"] += _float(row["starting_hours"])
        entry["delivered_hours"] += _float(row["delivered_hours"])
        entry["expiring_unused_hours"] += _float(row["expiring_unused_hours"])
        entry["unburned_hours"] += _float(row["unburned_hours"])
        entry["first_deadline"] = min(entry["first_deadline"], row["expiration_date"])

    rows: List[Dict[str, Any]] = []
    for entry in by_account.values():
        lost = entry["expiring_unused_hours"]
        delivered = entry["delivered_hours"]
        state = "fully_served" if lost <= ZERO_TOLERANCE else (
            "partly_served" if delivered > ZERO_TOLERANCE else "starved"
        )
        rows.append({
            **{key: _round(value) if isinstance(value, float) else value for key, value in entry.items()},
            "state": state,
        })
    # Worst outcome first: this list is a triage queue, not a directory.
    rows.sort(key=lambda item: (-_float(item["expiring_unused_hours"]), item["first_deadline"], item["account_name"]))
    return rows


def _reallocation_savings(
    accounts: Sequence[Mapping[str, Any]],
    account_projections: Mapping[str, Mapping[str, Any]],
    as_of: date,
) -> Dict[str, Any]:
    """Hours saved by re-ordering existing effort, with no extra capacity.

    Per-account projection extrapolates each account's own pace in isolation.
    Pooling the same total pace and spending it earliest-deadline-first is
    strictly better, and the difference is free: no additional hours, only a
    different order.

    The comparison is restricted to accounts that actually have an observed
    pace. Including a no-signal account would hand its zero rate to the pool and
    then credit the pool with hours nobody has evidence of delivering.
    """
    pooled: List[Dict[str, Any]] = []
    total_rate = 0.0
    independent_loss = 0.0
    counted = 0
    for account in accounts:
        projection = account_projections.get(str(account.get("id") or ""))
        if not projection:
            continue
        observed = projection.get("observed_weekly_hours")
        status_quo = next(
            (item for item in projection.get("scenarios") or [] if item.get("id") == "status_quo"),
            None,
        )
        if observed is None or status_quo is None:
            continue
        counted += 1
        total_rate += _float(observed)
        independent_loss += _float(status_quo.get("expiring_unused_hours"))
        account_id = str(account.get("id") or "")
        for package in burnable_packages(account, as_of):
            pooled.append({**package, "id": f"{account_id}:{package['id']}", "package_id": package["id"]})
    if not pooled or total_rate <= 0:
        return {
            "available": False,
            "accounts_compared": counted,
            "weekly_hours": _round(total_rate),
            "independent_loss_hours": _round(independent_loss),
            "pooled_loss_hours": None,
            "savings_hours": None,
        }
    horizon_end = max(item["end"] for item in pooled)
    pooled_loss = _float(simulate(pooled, as_of, total_rate, horizon_end)["expiring_unused_hours"])
    return {
        "available": True,
        "accounts_compared": counted,
        "weekly_hours": _round(total_rate),
        "independent_loss_hours": _round(independent_loss),
        "pooled_loss_hours": _round(pooled_loss),
        "savings_hours": _round(max(independent_loss - pooled_loss, 0.0)),
    }


def project_portfolio(
    report: Mapping[str, Any],
    as_of: date,
    *,
    window: str = DEFAULT_WINDOW,
    capacity_weekly_hours: Optional[float] = None,
    target_date: Optional[date] = None,
    account_projections: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Plan the whole portfolio against one shared weekly capacity.

    The per-account view answers "can this client's hours land". It cannot
    answer the question that actually decides a week, because eight accounts do
    not each get their own calendar. Summing per-account required rates assumes
    eight parallel resources and overstates the real requirement: once an early
    deadline passes, its capacity is free for later work. Pooling every package
    and running the same earliest-deadline-first simulator gives the honest
    number, and it is materially lower.
    """
    basis = window if window in OBSERVED_WINDOWS else DEFAULT_WINDOW
    accounts = list(report.get("accounts") or [])
    projections: Dict[str, Mapping[str, Any]] = dict(account_projections or {})
    if not projections:
        for account in accounts:
            projections[str(account.get("id") or "")] = project_account(account, as_of, window=basis)

    pooled = portfolio_packages(accounts, as_of)
    burnable_hours = sum(_float(item["remaining_hours"]) for item in pooled)
    observed_total = 0.0
    with_signal = 0
    without_signal = 0
    independent_required = 0.0
    for account in accounts:
        projection = projections.get(str(account.get("id") or "")) or {}
        if not projection.get("package_count"):
            continue
        observed = projection.get("observed_weekly_hours")
        if observed is None:
            without_signal += 1
        else:
            with_signal += 1
            observed_total += _float(observed)
        independent_required += _float(projection.get("required_weekly_hours"))

    result: Dict[str, Any] = {
        "as_of": as_of.isoformat(),
        "observed_window": basis,
        "account_count": sum(1 for item in projections.values() if item.get("package_count")),
        "package_count": len(pooled),
        "burnable_hours": _round(burnable_hours),
        "observed_weekly_hours": _round(observed_total),
        "accounts_with_pace": with_signal,
        "accounts_without_pace": without_signal,
        "independent_required_weekly_hours": _round(independent_required),
        "required_weekly_hours": None,
        "binding_deadline": None,
        "first_deadline": None,
        "final_deadline": None,
        "cliffs": [],
        "scenarios": [],
        "triage": [],
        "triage_basis": None,
        "reallocation": _reallocation_savings(accounts, projections, as_of),
        "verdict": "nothing_to_burn",
        "headline": "No hours left to plan across the portfolio.",
    }
    if not pooled:
        return result

    first_deadline = pooled[0]["end"]
    final_deadline = max(item["end"] for item in pooled)
    horizon_end = max(final_deadline, target_date) if target_date else final_deadline
    result["first_deadline"] = first_deadline.isoformat()
    result["final_deadline"] = final_deadline.isoformat()
    result["cliffs"] = deadline_cliffs(pooled, as_of)

    required, binding = required_weekly_hours(pooled, as_of)
    result["required_weekly_hours"] = required
    result["binding_deadline"] = binding

    scenarios: List[Dict[str, Any]] = []
    if with_signal:
        status_quo = simulate(pooled, as_of, observed_total, horizon_end)
        status_quo.update({
            "id": "status_quo",
            "name": "Keep the current pace",
            "detail": (
                f"{_round(observed_total):g}h/week total, your trailing {basis} pace across "
                f"{plural_accounts(with_signal)} with recent delivery."
            ),
        })
        scenarios.append(status_quo)
    if required is not None:
        land = simulate(pooled, as_of, required, horizon_end)
        land.update({
            "id": "land_at_zero",
            "name": "Land every hour",
            "detail": f"{required:g}h/week total clears all {len(pooled)} packages before they expire.",
        })
        scenarios.append(land)
    if capacity_weekly_hours is not None:
        capped = simulate(pooled, as_of, max(_float(capacity_weekly_hours), 0.0), horizon_end)
        capped.update({
            "id": "capacity",
            "name": "Cap the weekly hours",
            "detail": f"{_round(_float(capacity_weekly_hours)):g}h/week is all the capacity available.",
        })
        scenarios.append(capped)
    if target_date is not None:
        reachable = [
            {**item, "end": min(item["end"], target_date)}
            for item in pooled
            if item["start"] <= target_date
        ]
        by_date, _ = required_weekly_hours(reachable, as_of) if reachable else (None, None)
        if by_date is not None:
            run = simulate(pooled, as_of, by_date, min(horizon_end, target_date))
            reachable_hours = sum(_float(item["remaining_hours"]) for item in reachable)
            run.update({
                "id": "hit_target_date",
                "name": f"Finish by {target_date.isoformat()}",
                "detail": (
                    f"{by_date:g}h/week lands {_round(reachable_hours):g}h by {target_date.isoformat()}."
                    if reachable_hours >= burnable_hours - ZERO_TOLERANCE
                    else f"{by_date:g}h/week is the most that date can absorb; "
                         f"{_round(burnable_hours - reachable_hours):g}h only becomes available later."
                ),
                "target_date": target_date.isoformat(),
            })
            scenarios.append(run)
    result["scenarios"] = scenarios

    # Triage answers "at the capacity I am actually planning for". An explicit
    # cap wins, then observed pace, then the ideal rate.
    preferred = (
        "capacity" if capacity_weekly_hours is not None
        else "status_quo" if with_signal
        else "land_at_zero"
    )
    chosen = next((item for item in scenarios if item["id"] == preferred), None) or (scenarios[0] if scenarios else None)
    if chosen is not None:
        result["triage"] = _triage(chosen, pooled)
        result["triage_basis"] = chosen["id"]

    result.update(_portfolio_verdict(result, observed_total, with_signal, required, scenarios))
    return result


def completion_outlook(portfolio: Mapping[str, Any], as_of: date) -> Dict[str, Any]:
    """Describe when today's burnable volume would clear at the observed pace.

    This is deliberately a volume-only ETA: expiration can remove hours from the
    queue before they are delivered, so the status-quo scenario is reported next
    to the date as ``hours_expiring_before_completion``. Calling the first expiry
    "completion" would make a loss look like successful delivery.
    """
    burnable = _float(portfolio.get("burnable_hours"))
    observed = _float(portfolio.get("observed_weekly_hours"))
    required = _float(portfolio.get("required_weekly_hours"))
    status_quo = next(
        (item for item in portfolio.get("scenarios") or [] if item.get("id") == "status_quo"),
        None,
    )
    loss = _float(status_quo.get("expiring_unused_hours")) if status_quo else 0.0
    result: Dict[str, Any] = {
        "basis": str(portfolio.get("observed_window") or DEFAULT_WINDOW),
        "burnable_hours": _round(burnable),
        "observed_weekly_hours": _round(observed),
        "required_weekly_hours": _round(required) if required else None,
        "pace_gap_weekly_hours": _round(max(required - observed, 0.0)) if required else None,
        "pace_ratio": _round(required / observed) if required and observed else None,
        "weeks_to_clear": None,
        "expected_completion_date": None,
        "final_deadline": portfolio.get("final_deadline"),
        "binding_deadline": portfolio.get("binding_deadline"),
        "hours_expiring_before_completion": _round(loss),
        "misses_final_deadline": None,
        "reason": None,
    }
    if burnable <= ZERO_TOLERANCE:
        result.update({
            "weeks_to_clear": 0.0,
            "expected_completion_date": as_of.isoformat(),
            "misses_final_deadline": False,
            "reason": "nothing_to_burn",
        })
        return result
    if observed <= ZERO_TOLERANCE:
        result["reason"] = "no_observed_pace"
        return result

    weeks = burnable / observed
    # ``simulate`` applies one daily quantum on the report's as-of date, so N
    # daily quanta finish N-1 calendar days later.
    delivery_days = int(
        (Decimal(str(burnable)) * Decimal("7") / Decimal(str(observed))).to_integral_value(
            rounding=ROUND_CEILING
        )
    )
    completion = as_of + timedelta(days=max(delivery_days - 1, 0))
    final_deadline = parse_date(portfolio.get("final_deadline")) if portfolio.get("final_deadline") else None
    result.update({
        "weeks_to_clear": _round(weeks),
        "expected_completion_date": completion.isoformat(),
        "misses_final_deadline": bool(final_deadline and completion > final_deadline),
        "reason": "projected",
    })
    return result


def plural_accounts(count: int) -> str:
    return f"{count} client" if count == 1 else f"{count} clients"


def _portfolio_verdict(
    result: Mapping[str, Any],
    observed_total: float,
    with_signal: int,
    required: Optional[float],
    scenarios: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    burnable = _float(result.get("burnable_hours"))
    if required is None:
        return {"verdict": "nothing_to_burn", "headline": "No hours left to plan across the portfolio."}
    if not with_signal:
        return {
            "verdict": "no_signal",
            "headline": (
                f"No recent delivery anywhere to project from. Clearing {burnable:g}h needs "
                f"{required:g}h/week from today."
            ),
        }
    status_quo = next((item for item in scenarios if item.get("id") == "status_quo"), None)
    loss = _float(status_quo.get("expiring_unused_hours")) if status_quo else 0.0
    if loss <= ZERO_TOLERANCE:
        return {
            "verdict": "on_pace",
            "headline": f"On pace at {_round(observed_total):g}h/week across the portfolio; nothing expires unused.",
        }
    binding = result.get("binding_deadline") or {}
    where = f" The binding deadline is {binding.get('expiration_date')}." if binding.get("expiration_date") else ""
    return {
        "verdict": "behind",
        "headline": (
            f"At {_round(observed_total):g}h/week you lose {loss:g}h across the portfolio. "
            f"Landing it all needs {required:g}h/week.{where}"
        ),
    }


# --------------------------------------------------------------------------- #
# Report attachment
# --------------------------------------------------------------------------- #


def attach_projection(
    report: MutableMapping[str, Any],
    *,
    window: str = DEFAULT_WINDOW,
    as_of: Optional[date] = None,
) -> MutableMapping[str, Any]:
    """Attach per-account and portfolio projections in place.

    Defaults to the report's own ``meta.as_of`` rather than today, so the
    projection is anchored to the same date as ``days_to_expiration`` and every
    other figure on the page. A projection dated later than the data it rests on
    would quietly claim delivery time that was never measured.
    """
    basis = window if window in OBSERVED_WINDOWS else DEFAULT_WINDOW
    meta = report.get("meta") or {}
    if as_of is None:
        try:
            as_of = parse_date(meta.get("as_of"))
        except (TypeError, ValueError):
            as_of = date.today()

    accounts = report.get("accounts") or []
    totals_burnable = 0.0
    totals_required = 0.0
    totals_observed = 0.0
    status_quo_loss = 0.0
    behind: List[Dict[str, Any]] = []
    counts = {"on_pace": 0, "behind": 0, "unreachable": 0, "no_signal": 0, "nothing_to_burn": 0}
    computed: Dict[str, Mapping[str, Any]] = {}

    for account in accounts:
        projection = project_account(account, as_of, window=basis)
        account["projection"] = projection
        computed[str(account.get("id") or "")] = projection
        counts[projection["verdict"]] = counts.get(projection["verdict"], 0) + 1
        totals_burnable += _float(projection.get("burnable_hours"))
        totals_required += _float(projection.get("required_weekly_hours"))
        totals_observed += _float(projection.get("observed_weekly_hours"))
        status_quo = next(
            (item for item in projection.get("scenarios") or [] if item.get("id") == "status_quo"),
            None,
        )
        loss = _float(status_quo.get("expiring_unused_hours")) if status_quo else 0.0
        status_quo_loss += loss
        if projection["verdict"] in {"behind", "unreachable", "no_signal"}:
            behind.append({
                "account_id": str(account.get("id") or ""),
                "account_name": str(account.get("name") or ""),
                "verdict": projection["verdict"],
                "burnable_hours": projection["burnable_hours"],
                "projected_loss_hours": _round(loss),
                "observed_weekly_hours": projection["observed_weekly_hours"],
                "required_weekly_hours": projection["required_weekly_hours"],
                "lift_ratio": projection["lift_ratio"],
                "first_deadline": projection["first_deadline"],
                "headline": projection["headline"],
            })

    # A no-signal account has no projected loss, so ranking on loss alone would
    # bury it. Rank by loss, then by hours with no pace behind them.
    behind.sort(
        key=lambda item: (
            -_float(item["projected_loss_hours"]),
            -_float(item["burnable_hours"]),
            item["account_name"],
        )
    )

    metrics = report.setdefault("metrics", {})
    metrics["projection_burnable_hours"] = _round(totals_burnable)
    metrics["projection_required_weekly_hours"] = _round(totals_required)
    metrics["projection_observed_weekly_hours"] = _round(totals_observed)
    metrics["projection_status_quo_loss_hours"] = _round(status_quo_loss)
    metrics["projection_accounts_behind"] = counts.get("behind", 0) + counts.get("unreachable", 0)
    metrics["projection_accounts_no_signal"] = counts.get("no_signal", 0)

    portfolio = project_portfolio(report, as_of, window=basis, account_projections=computed)
    # The pooled figure is the one a person should plan against; the summed
    # per-account rate is kept beside it because it is what the account rows add
    # up to, and a reader who adds the column deserves to find their number.
    metrics["projection_portfolio_required_weekly_hours"] = portfolio["required_weekly_hours"]
    metrics["projection_portfolio_loss_hours"] = next(
        (item["expiring_unused_hours"] for item in portfolio["scenarios"] if item["id"] == "status_quo"),
        None,
    )
    metrics["projection_reallocation_savings_hours"] = portfolio["reallocation"].get("savings_hours")
    outlook = completion_outlook(portfolio, as_of)
    metrics["projection_completion_date"] = outlook["expected_completion_date"]
    metrics["projection_completion_weeks"] = outlook["weeks_to_clear"]
    metrics["projection_hours_expiring_before_completion"] = outlook["hours_expiring_before_completion"]

    report["projection"] = {
        "as_of": as_of.isoformat(),
        "observed_window": basis,
        "windows": dict(OBSERVED_WINDOWS),
        "implausible_weekly_hours": IMPLAUSIBLE_WEEKLY_HOURS,
        "totals": {
            "burnable_hours": _round(totals_burnable),
            "required_weekly_hours": _round(totals_required),
            "observed_weekly_hours": _round(totals_observed),
            "status_quo_loss_hours": _round(status_quo_loss),
        },
        "portfolio": portfolio,
        "completion_outlook": outlook,
        "verdict_counts": counts,
        "accounts_behind": behind,
    }
    return report


def scenario_response(
    report: Mapping[str, Any],
    *,
    account_id: str,
    window: str = DEFAULT_WINDOW,
    target_date: Optional[date] = None,
    capacity_weekly_hours: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Recompute one account's scenarios with caller-supplied inputs.

    The dashboard's sliders call this instead of doing the arithmetic in
    JavaScript, so there is exactly one implementation of the burn simulation
    and the panel can never disagree with the engine.
    """
    account = next(
        (item for item in report.get("accounts") or [] if str(item.get("id") or "") == str(account_id)),
        None,
    )
    if account is None:
        return None
    try:
        as_of = parse_date((report.get("meta") or {}).get("as_of"))
    except (TypeError, ValueError):
        as_of = date.today()
    projection = project_account(
        account,
        as_of,
        window=window,
        target_date=target_date,
        capacity_weekly_hours=capacity_weekly_hours,
    )
    return {
        "account_id": str(account.get("id") or ""),
        "account_name": str(account.get("name") or ""),
        "projection": projection,
    }


def portfolio_scenario_response(
    report: Mapping[str, Any],
    *,
    window: str = DEFAULT_WINDOW,
    target_date: Optional[date] = None,
    capacity_weekly_hours: Optional[float] = None,
) -> Dict[str, Any]:
    """Recompute the pooled portfolio plan with caller-supplied inputs.

    Shares one implementation with the attached view so the capacity slider can
    never disagree with the headline it sits under.
    """
    try:
        as_of = parse_date((report.get("meta") or {}).get("as_of"))
    except (TypeError, ValueError):
        as_of = date.today()
    return {
        "portfolio": project_portfolio(
            report,
            as_of,
            window=window,
            target_date=target_date,
            capacity_weekly_hours=capacity_weekly_hours,
        )
    }
