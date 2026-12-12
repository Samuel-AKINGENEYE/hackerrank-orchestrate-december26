"""Completed A/B comparisons and proposed follow-up tests.

Completed comparison handling:
  * rows are grouped by (comparison_id, arm_id); an arm may hold several
    deliveries, which are pooled (spend, outcomes, secondary counts summed)
    because the arm, not the delivery, is the randomized unit;
  * a comparison is used only if its `reported_on` is on or before the cutoff;
  * the changed elements are read from `changed_element` and confirmed by
    diffing the two arms' catalog rows (copy, CTA, media) and scope language;
  * a single element gets credit only when exactly one element changed.

Proposed tests are plans, never evidence: they carry a decision rule and, when
the request gives prices, the estimated cost against the post-rollout balance.
"""

import datetime as dt
import math
import re

from .creatives import first_line_language
from .metrics import pooled_metrics, r2
from .request_parser import parse_limit_terms, _date_from_words

CHANGE_PATTERNS = [
    (r"Added an opening line to the existing ad copy|caption adds .* before the original first sentence",
     "added opening line in the copy"),
    (r"The CTA changed from (“[^”]*”|no label) to (“[^”]*”)", "CTA label"),
    (r"attachment changed from video to text only", "video attached versus text only"),
    (r"product image changed in both cup composition and featured flavor",
     "product image cup composition"),
    (r"product image changed in both cup composition and featured flavor", "featured flavor"),
    (r"Primary ad copy language from (\w+) to (\w+)", "ad copy language"),
    (r"also reports a CTA difference", "CTA label"),
    (r"different advertised PDF edition and destination", "advertised PDF edition and destination"),
    (r"captions are written in different languages", "ad copy language"),
]


def _fmt_money(v):
    if v is None:
        return "n/a"
    return f"${v:,.0f}" if abs(v - round(v)) < 1e-9 else f"${v:,.2f}"


def _held_fixed(text):
    text = re.sub(r"The [^.]* ran on [^.]*\.", "", text or "").strip()
    m = re.search(r"(?:shared|matched conditions were|kept|Design controls and observed settings:)\s*(.*?)(?: fixed)?\.", text)
    body = m.group(1) if m else text.rstrip(".")
    if text.startswith("Same "):
        body = text.replace("Same ", "", 1)
    parts = re.split(r",\s*(?:and\s+)?|\s+and\s+|\.\s*", body)
    return [p.strip().rstrip(".") for p in parts if p.strip()]


def _ad_diff(case, ad_a, ad_b):
    a, b = case.ad(ad_a) or {}, case.ad(ad_b) or {}
    diffs = []
    if (a.get("ad_copy") or "") != (b.get("ad_copy") or ""):
        diffs.append("ad copy")
    if (a.get("cta") or "") != (b.get("cta") or ""):
        diffs.append("CTA label")
    if (a.get("media_path") or "") != (b.get("media_path") or ""):
        diffs.append("media asset")
    return diffs


def analyze_comparison(case, comparison_id, request):
    rows = case.comparison_rows(comparison_id)
    reported_on = max(r["reported_on"] for r in rows)
    arms = {}
    for r in sorted(rows, key=lambda r: (r["arm_id"], r["delivery_id"])):
        arms.setdefault(r["arm_id"], []).append(r)
    result = {
        "comparison_id": comparison_id,
        "reported_on": reported_on,
        "available": reported_on <= case.cutoff,
        "arms": {},
        "rows": rows,
        "eligible_scope_ids": {s["scope_id"] for s in case.eligible_scopes},
        "ad_rows": {},
    }
    text = " ".join(r["changed_element"] for r in rows)
    varied = []
    for pattern, label in CHANGE_PATTERNS:
        if re.search(pattern, text) and label not in varied:
            varied.append(label)
    pooling_ok = any(re.search(r"disjoint subjects|distinct eligible keys|one eligible assignment per subject",
                               r["assignment_method"]) for r in rows) and not any(
        re.search(r"reconcile within each delivery only|No cross-list|repeat shoppers",
                  r["assignment_method"]) for r in rows)
    excluded = []
    for arm_id, arm_rows in arms.items():
        deliveries = [case.delivery(r["delivery_id"]) for r in arm_rows]
        deliveries = [d for d in deliveries if d]
        if len(deliveries) > 1:
            # Pool only deliveries that belong to the eligible assignment panel and
            # only when the record confirms subjects are distinct across them.
            keep = [d for d in deliveries
                    if (case.scope(d["scope_id"]) or {}).get("eligible") == 1]
            if not pooling_ok:
                keep = keep[:1] or deliveries[:1]
            for d in deliveries:
                if d not in keep:
                    excluded.append({"arm_id": arm_id, "delivery_id": d["delivery_id"],
                                     "scope_id": d["scope_id"]})
            deliveries = keep
        metrics = pooled_metrics(case, deliveries, request)
        for d in deliveries:
            result["ad_rows"][d["ad_id"]] = case.ad(d["ad_id"])
        scopes = {d["scope_id"] for d in deliveries}
        result["arms"][arm_id] = {
            "deliveries": [d["delivery_id"] for d in deliveries],
            "ads": sorted({d["ad_id"] for d in deliveries}),
            "scopes": sorted(scopes),
            "languages": sorted({(case.scope(s) or {}).get("language") or "unspecified"
                                 for s in scopes}),
            "metrics": metrics,
        }
    arm_ids = sorted(result["arms"])
    if len(arm_ids) == 2:
        a, b = (result["arms"][x] for x in arm_ids)
        if a["ads"] and b["ads"]:
            catalog_diff = _ad_diff(case, a["ads"][0], b["ads"][0])
            if not varied:
                varied = catalog_diff or ["presentation (not specified in the record)"]
            elif "media asset" in catalog_diff and not any(
                    "video" in v or "image" in v or "composition" in v for v in varied):
                varied.append("media asset")
        if a["languages"] != b["languages"]:
            varied.append("audience language setting")
        played = []
        for arm in (a, b):
            ends = [seg["segment_end_ms"] for d in arm["deliveries"] for seg in case.video_segments(d)]
            played.append(max(ends) if ends else None)
        if None not in played and abs(played[0] - played[1]) > 500:
            varied.append(f"video cut length that played ({played[0] / 1000:.1f}s vs {played[1] / 1000:.1f}s)")
            result["played_ms"] = played
    result["varied"] = varied
    result["held_fixed"] = _held_fixed(rows[0]["held_fixed"])
    result["isolated"] = len(varied) == 1
    result["pooled"] = any(len(v["deliveries"]) > 1 for v in result["arms"].values())
    result["pooling_supported"] = pooling_ok
    result["excluded_deliveries"] = excluded
    return result


def _arm_sentence(arm_id, arm, request):
    m = arm["metrics"]
    obj = request["objective"]
    parts = [f"{arm_id} ({', '.join(arm['ads'])}"
             + (f", {len(arm['deliveries'])} deliveries pooled" if len(arm["deliveries"]) > 1 else "")
             + f"): {_fmt_money(m['spend'])} spend"]
    if m["outcome_status"] == "confirmed":
        parts.append(f"{m['outcomes']} qualifying outcomes")
        if obj in ("cost_per_outcome", "max_confirmed_outcomes") and m["outcomes"]:
            parts.append(f"{_fmt_money(m['spend'] / m['outcomes'])} per outcome")
    else:
        parts.append(f"qualifying outcomes {m['outcome_status']}")
    if m["secondary_status"] == "confirmed":
        verdict = "meets" if m["meets_limit"] else "misses"
        parts.append(f"{request['secondary_metric']} {r2(m['rate'])}% "
                     f"({m['numerator']}/{m['denominator']}), {verdict} the "
                     f"{request['secondary_operator']} {request['secondary_limit_pct']}% limit")
    else:
        parts.append(f"{request['secondary_metric']} {m['secondary_status']}")
    return ", ".join(parts)


def _treatment_arm(result):
    """The arm carrying the change (records say 'treatment' / 'Arm B'); None if unlabeled."""
    for arm_id in sorted(result["arms"]):
        for r in result["rows"]:
            if r["arm_id"] == arm_id and re.search(r"This is the [^.]*treatment|Arm B received|[Tt]reatment delivery", r["changed_element"] + " " + r["assignment_method"]):
                return arm_id
    return None


def _pending(arm, request):
    """(what, settles_on) for an arm whose primary or secondary has not settled."""
    m = arm["metrics"]
    if m["outcome_status"] != "confirmed":
        dates = [o.get("settles_on") for o in m["outcome_snapshots"] if o.get("settles_on")]
        return "qualifying outcomes", max(dates) if dates else None
    if m["secondary_status"] != "confirmed":
        dates = [s.get("settles_on") for s in m["secondary_snapshots"] if s.get("settles_on")]
        return request["secondary_metric"], max(dates) if dates else None
    return None


def verdict(result, request):
    """Decide what the completed comparison supports, without over-claiming."""
    treatment = _treatment_arm(result)
    control = next((a for a in sorted(result["arms"]) if a != treatment), None)
    pending = {a: _pending(arm, request) for a, arm in result["arms"].items()}
    pending = {a: p for a, p in pending.items() if p}
    winner = _winner(result, request) if not pending else None
    deadline = request["decision_deadline"]
    out = {"treatment": treatment, "control": control, "pending": pending, "winner": winner,
           "settled": not pending}
    if pending:
        bits = []
        for a, (what, date) in sorted(pending.items()):
            when = (f"until {date}, " + ("before" if date and date <= deadline else "after")
                    + f" the {deadline} decision deadline") if date else "with no settlement date"
            bits.append(f"{a} {what} is pending {when}")
        out["claim"] = ("The comparison is not settled: " + "; ".join(bits)
                        + ". No arm or element gets credit yet, and the edit cannot be applied on this evidence.")
        out["edit_supported"] = False
    elif winner is None:
        out["claim"] = "Neither arm has a settled pass on the secondary limit, so neither is supported."
        out["edit_supported"] = False
    elif result["isolated"] and treatment is None:
        ads = ", ".join(result["arms"][winner]["ads"])
        out["claim"] = (f"{winner} ({ads}) is stronger within the secondary limit; only {result['varied'][0]} "
                        f"differs between the arms, so the gap is attributable to {winner}'s version of it.")
        out["edit_supported"] = False
    elif result["isolated"] and winner == treatment:
        out["claim"] = (f"{winner} (treatment) wins on the primary metric within the secondary limit, and only "
                        f"{result['varied'][0]} changed, so that edit gets the credit.")
        out["edit_supported"] = True
    elif result["isolated"]:
        out["claim"] = (f"{winner} (control) is stronger within the secondary limit; the isolated edit "
                        f"({result['varied'][0]}) did not improve the result, so keep the control.")
        out["edit_supported"] = False
    else:
        out["claim"] = (f"{winner} is the stronger full ad within the secondary limit, but several elements changed ("
                        + "; ".join(result["varied"]) + "), so no single element gets credit.")
        out["edit_supported"] = winner == treatment
    return out


def comparison_entry(result, request):
    arm_ids = sorted(result["arms"])
    sentences = [_arm_sentence(a, result["arms"][a], request) for a in arm_ids]
    v = verdict(result, request)
    result["verdict"] = v
    note = ""
    if any("language" in x for x in result["varied"]):
        langs = []
        for a in arm_ids:
            arm = result["arms"][a]
            ad = result["ad_rows"].get(arm["ads"][0]) if arm["ads"] else None
            langs.append(f"{a} copy opens in {first_line_language((ad or {}).get('ad_copy'))} for an audience "
                         f"set to {', '.join(arm['languages'])}")
        note += " Language check: " + "; ".join(langs) + "."
    if result["pooled"]:
        note += " Multi-delivery arms are pooled because the assignment audit confirms distinct subjects across deliveries."
    for ex in result.get("excluded_deliveries", []):
        note += (f" {ex['delivery_id']} ({ex['arm_id']}, {ex['scope_id']}) is not pooled: "
                 + ("it ran outside the eligible assignment panel"
                    if ex["scope_id"] not in result.get("eligible_scope_ids", ())
                    else "the record does not confirm distinct subjects") + ".")
    return {
        "status": "analyzed",
        "comparison_id": result["comparison_id"],
        "arms": arm_ids,
        "varied": result["varied"],
        "held_fixed": result["held_fixed"],
        "treatment_arm": v["treatment"],
        "arm_results": [_arm_json(a, result["arms"][a], request) for a in arm_ids],
        "pending_arms": sorted(v["pending"]),
        "finding": " ".join(s + "." for s in sentences) + " " + v["claim"] + note,
    }


def _arm_json(arm_id, arm, request):
    m = arm["metrics"]
    cpo = (m["spend"] / m["outcomes"]) if m["outcomes"] else None
    return {
        "arm_id": arm_id,
        "ad_variant_ids": arm["ads"],
        "delivery_ids": arm["deliveries"],
        "spend_usd": r2(m["spend"]),
        "qualifying_outcomes": m["outcomes"],
        "outcome_status": m["outcome_status"],
        "cost_per_outcome_usd": r2(cpo),
        "secondary_value_pct": r2(m["rate"]),
        "secondary_numerator": m["numerator"],
        "secondary_denominator": m["denominator"],
        "secondary_status": m["secondary_status"],
        "meets_limit": m["meets_limit"],
    }


def _winner(result, request):
    best, best_score = None, None
    for arm_id, arm in result["arms"].items():
        m = arm["metrics"]
        if m["outcome_status"] != "confirmed" or not m["outcomes"] or m["meets_limit"] is not True:
            continue
        score = m["outcomes"] / m["spend"] if m["spend"] else math.inf
        if best_score is None or score > best_score:
            best, best_score = arm_id, score
    return best


# --------------------------------------------------------------------------
# Proposed tests
# --------------------------------------------------------------------------
def metric_phrase(request):
    event = request["success_event"].replace("_", " ")
    if request["objective"] == "cost_per_outcome":
        return f"lowers cost per {event}"
    if request["objective"] == "net_value":
        return f"raises net contribution per dollar from {event}"
    return f"raises confirmed {event} per dollar"


def limit_phrase(request):
    op = {"<=": "at or below", ">=": "at or above", "<": "below", ">": "above"}[
        request["secondary_operator"]]
    return f"{request['secondary_metric'].replace('_', ' ')} stays {op} {request['secondary_limit_pct']}%"


def proposed_test(request, base_ad, arms, varied, held_fixed, rules, rollout_total,
                  pricing=None, timing=None, extra_rule=None):
    entry = {
        "status": "proposed",
        "comparison_id": None,
        "arms": arms,
        "varied": varied,
        "held_fixed": held_fixed,
        "decision_rule": (
            f"Split the eligible audience at random with equal spend per arm. Once both arms "
            f"settle, switch to the variant only if it {metric_phrase(request)} and "
            f"{limit_phrase(request)}; otherwise keep {base_ad or 'the current version'}."
            + (" " + extra_rule if extra_rule else "")),
    }
    pricing = pricing or rules.test_pricing
    if pricing and pricing.total is not None:
        available = round(float(request["budget_usd"] or 0) - rollout_total, 2)
        entry["estimated_cost_usd"] = r2(pricing.total)
        entry["cost_basis"] = (f"{pricing.arms} arms x {_fmt_money(pricing.per_arm_usd)}"
                               + (f" + {_fmt_money(pricing.one_time_fee_usd)} one-time fee"
                                  if pricing.one_time_fee_usd else ""))
        entry["available_for_test_usd"] = available
        entry["fits_budget"] = pricing.total <= available + 1e-9
        if not entry["fits_budget"]:
            entry["shortfall_usd"] = r2(pricing.total - available)
            entry["affordable_per_arm_usd"] = r2(max(available - (pricing.one_time_fee_usd or 0), 0) / pricing.arms)
    if timing:
        entry.update(timing)
    return entry


SLOT = re.compile(
    r"(?P<name>[A-Z][a-z]+) costs \$(?P<cost>\d+(?:\.\d+)?) total, needs (?P<need>\d+) (?:assigned users )?per arm, "
    r"(?:has (?P<avail1>\d+) available per arm in total, and delivers (?P<rate1>\d+) per arm per day|"
    r"can deliver (?P<rate2>\d+) per arm per day, and has (?P<avail2>\d+) approved unique users per arm in total)")


def slot_options(reason, request, rules, available_usd):
    """Evaluate mutually exclusive test-slot quotes written into a signed note.

    For each slot: feasible only if approved availability per arm covers the
    required sample; result date = start + ceil(need / daily rate) delivery
    days + review days (start date is day zero).
    """
    options = []
    start_m = re.search(r"Start (\w+ \d{1,2})", reason or "")
    review_m = re.search(r"allow (\w+) (?:more )?days? after delivery", reason or "", re.I)
    if not start_m or not review_m:
        return options
    year = request["as_of"][:4]
    start = _date_from_words(start_m.group(1), year)
    words = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
    review = int(review_m.group(1)) if review_m.group(1).isdigit() else words.get(review_m.group(1).lower(), 0)
    deadline = rules.result_deadline or request["decision_deadline"]
    for m in SLOT.finditer(reason):
        need = int(m.group("need"))
        avail = int(m.group("avail1") or m.group("avail2"))
        rate = int(m.group("rate1") or m.group("rate2"))
        cost = float(m.group("cost"))
        days = math.ceil(need / rate)
        result = (dt.date.fromisoformat(start) + dt.timedelta(days=days + review)).isoformat()
        options.append({
            "slot": m.group("name"), "estimated_cost_usd": cost,
            "sample_per_arm": need, "approved_per_arm": avail,
            "sample_available": avail >= need, "delivery_days": days, "review_days": review,
            "test_start": start, "expected_result_date": result, "result_needed_by": deadline,
            "fits_deadline": result <= deadline, "fits_budget": cost <= available_usd + 1e-9,
        })
    return options


def test_timing(limit_reason, request, rules):
    """Result date from a signed test-slot note (start + delivery days + review days)."""
    terms = parse_limit_terms(limit_reason or "")
    if not {"needed_per_arm", "per_day_per_arm", "review_days"} <= set(terms):
        return None
    year = request["as_of"][:4]
    start = _date_from_words(terms.get("start_words", ""), year) if terms.get("start_words") else None
    if not start:
        return None
    delivery_days = math.ceil(terms["needed_per_arm"] / terms["per_day_per_arm"])
    result = dt.date.fromisoformat(start) + dt.timedelta(days=delivery_days + terms["review_days"])
    deadline = rules.result_deadline or request["decision_deadline"]
    return {
        "test_start": start,
        "delivery_days": delivery_days,
        "review_days": terms["review_days"],
        "expected_result_date": result.isoformat(),
        "result_needed_by": deadline,
        "fits_deadline": result.isoformat() <= deadline,
    }
