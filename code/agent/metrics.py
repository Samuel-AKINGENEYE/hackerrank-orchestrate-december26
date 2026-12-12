"""Metric calculations.

Rules implemented here (each is exercised in tests/test_metrics.py):

* Only reports published on or before `as_of` are visible.
* Outcomes: only `event == success_event` and `stage == 'outcome'` count.
  Several snapshots of the same (delivery, event) are versions of one
  measurement, so the latest visible snapshot is used and snapshots are never
  summed. A snapshot with a NULL count and a `settles_on` date is pending.
  Snapshots whose measurement definition says they are not the qualifying
  measure (dashboard exports, planning attributions) are skipped.
* Secondary: rate = numerator / denominator * 100 from the latest visible
  snapshot. NULL numerator = pending (never zero). Denominator 0 = unavailable.
* A (ad, scope) pair may have several deliveries; they are pooled (spend and
  counts summed) only when every delivery has a usable value. Otherwise the
  pooled status is the weakest status.
"""

import math
import re

# Measurement definitions that mark a row as *not* the signed qualifying count.
NON_QUALIFYING_DEFINITION = re.compile(
    r"dashboard export|dashboard placeholder|planning attribution|"
    r"includes repeated|pending model checks|rolling \d+-day",
    re.IGNORECASE,
)

STATUS_ORDER = ["confirmed", "partial_window", "pending", "unavailable"]


def r2(value):
    return None if value is None else round(float(value) + 0.0, 2)


def weakest(statuses):
    statuses = list(statuses) or ["unavailable"]
    return max(statuses, key=STATUS_ORDER.index)


# --------------------------------------------------------------------------
# Single-delivery snapshots
# --------------------------------------------------------------------------
def outcome_snapshot(case, delivery_id, event):
    """Latest qualifying outcome snapshot for one delivery at the cutoff."""
    rows = case.outcome_reports(delivery_id, event=event, stage="outcome")
    skipped = [r for r in rows
               if NON_QUALIFYING_DEFINITION.search(r["measurement_definition"] or "")]
    rows = [r for r in rows if r not in skipped]
    future = case.future_outcome_reports(delivery_id, event)
    if not rows:
        return {
            "status": "unavailable", "count": None, "report": None,
            "history": [], "skipped": skipped, "future": future,
        }
    latest = rows[-1]
    if latest["count"] is None:
        status = "pending"
    else:
        status = "confirmed"
    return {
        "status": status,
        "count": latest["count"],
        "report": latest,
        "history": rows,
        "skipped": skipped,
        "future": future,
        "settles_on": latest["settles_on"],
    }


def secondary_snapshot(case, delivery_id, metric):
    rows = case.secondary_reports(delivery_id, metric)
    if not rows:
        return {"status": "unavailable", "numerator": None, "denominator": None,
                "rate": None, "report": None, "history": []}
    latest = rows[-1]
    num, den = latest["numerator"], latest["denominator"]
    if num is None:
        status, rate = "pending", None
    elif not den:
        status, rate = "unavailable", None
    else:
        status, rate = "confirmed", num / den * 100.0
    return {"status": status, "numerator": num, "denominator": den,
            "rate": rate, "report": latest, "history": rows,
            "settles_on": latest["settles_on"],
            "window_days": latest["window_days"]}


def meets(value, operator, limit):
    if value is None:
        return None
    value = round(value, 6)
    if operator == "<=":
        return value <= limit
    if operator == ">=":
        return value >= limit
    if operator == "<":
        return value < limit
    if operator == ">":
        return value > limit
    raise ValueError(f"Unknown operator {operator}")


# --------------------------------------------------------------------------
# Pooled (ad, scope) metrics
# --------------------------------------------------------------------------
def pooled_metrics(case, deliveries, request, unit_value=None):
    """Primary and secondary evidence for a set of deliveries of one ad."""
    event = request["success_event"]
    metric = request["secondary_metric"]
    operator = request["secondary_operator"]
    limit = float(request["secondary_limit_pct"])
    outs, secs = [], []
    for d in deliveries:
        outs.append(outcome_snapshot(case, d["delivery_id"], event))
        secs.append(secondary_snapshot(case, d["delivery_id"], metric))

    spend = sum(float(d["spend_usd"]) for d in deliveries)
    out_status = weakest(o["status"] for o in outs)
    outcomes = (sum(o["count"] for o in outs)
                if out_status == "confirmed" else None)

    sec_status = weakest(s["status"] for s in secs)
    if sec_status == "confirmed":
        num = sum(s["numerator"] for s in secs)
        den = sum(s["denominator"] for s in secs)
        rate = num / den * 100.0 if den else None
        if rate is None:
            sec_status = "unavailable"
    else:
        num = den = rate = None
    return {
        "deliveries": deliveries,
        "spend": spend,
        "outcome_status": out_status,
        "outcomes": outcomes,
        "outcome_snapshots": outs,
        "secondary_status": sec_status,
        "numerator": num,
        "denominator": den,
        "rate": rate,
        "meets_limit": meets(rate, operator, limit) if sec_status == "confirmed" else None,
        "secondary_snapshots": secs,
        "operator": operator,
        "limit": limit,
    }


def primary_value(objective, spend, outcomes, unit_value=None, incentive=0.0):
    """Objective value and the efficiency score used for ranking.

    Returns (value, rank_score, status_override). Higher rank_score is better.
    * cost_per_outcome: value = spend / outcomes; score = outcomes per dollar.
    * max_confirmed_outcomes: value = outcomes; score = outcomes per dollar.
    * net_value: value = outcomes * (unit value - incentive) - spend;
      score = net value per historical dollar.
    """
    if outcomes is None:
        return None, None, None
    if objective == "cost_per_outcome":
        if outcomes == 0:
            return None, 0.0, "unavailable"
        return spend / outcomes, outcomes / spend if spend else math.inf, None
    if objective == "max_confirmed_outcomes":
        return outcomes, (outcomes / spend if spend else math.inf), None
    if objective == "net_value":
        if unit_value is None:
            return None, None, "unavailable"
        net = outcomes * (unit_value - (incentive or 0.0)) - spend
        return net, (net / spend if spend else 0.0), None
    raise ValueError(f"Unknown objective {objective}")


def primary_unit(objective):
    return {"cost_per_outcome": "USD", "net_value": "USD",
            "max_confirmed_outcomes": "count"}[objective]
