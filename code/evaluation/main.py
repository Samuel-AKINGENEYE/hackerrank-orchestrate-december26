"""Evaluator for the campaign-allocation agent.

Usage (from the repository root):
    python3 code/evaluation/main.py                 # evaluates ./output.csv
    python3 code/evaluation/main.py --output F --requests R --traces T --report MD

It deliberately does NOT import the agent package. Every check recomputes its
expectation straight from the SQLite files, so a bug in the agent's metric or
retrieval code shows up as a failure here instead of being repeated.

Checks per case (ids appear in evaluation.md):
  Output contract
    F1 row present once, JSON cells are arrays of objects, required keys present
  Evidence
    E1 every cited source_id is a real record (or the case / campaign id)
    E2 no cited report, comparison or segment was published after as_of
    E3 decision metrics cover only scopes of this case, and every eligible
       (ad, scope) with deliveries is reported
  Metrics (independent recomputation)
    M1 spend and qualifying outcomes (success event, stage=outcome, latest
       visible snapshot, never summed across snapshots)
    M2 primary value and status for the objective
    M3 secondary value from numerator/denominator, status, meets_limit
  Decision
    D1 allocations + unallocated = budget
    D2 funded scope is eligible and belongs to the case; ad is a campaign ad
    D3 scope cap and current ad-limit respected (zero caps get nothing)
    D4 funded option has settled outcomes > 0 and a settled pass on the secondary
    D5 objective alignment: no unfunded qualifying option is strictly more
       efficient than a funded one while it still had room (greedy mode)
    D6 request rules: minimum outcomes, shared caps
    D7 single-reservation requests: re-project every signed block
       (floor(price * outcomes / spend)) and confirm the best qualifying one is booked
  Comparisons and creative
    C1 analyzed comparisons exist, were reported by as_of, list the recorded arms,
       and per-arm numbers match an independent recomputation
    C2 element credit only when one element changed
    C3 proposed tests have arms, varied, held_fixed, a decision rule naming the
       secondary limit, and consistent cost / budget arithmetic
    C4 video references match a recorded segment's bounds
    C5 the request asked for a test or creative work and the plan provides it
Verdict: FAIL if any failure, WARN if only warnings, PASS otherwise.
"""

import argparse
import csv
import json
import math
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
REPO = CODE_DIR.parent
DATASET = REPO / "dataset"

HEADER = ["case_id", "allocations_json", "unallocated_budget_usd",
          "decision_metrics_json", "creative_recommendations_json",
          "comparisons_json", "evidence_refs_json", "rationale"]

EPS = 0.011


def rows(db, table):
    con = sqlite3.connect(f"file:{DATASET / db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    out = [dict(r) for r in con.execute(f'SELECT * FROM "{table}"')]
    con.close()
    return out


class Data:
    def __init__(self):
        self.ads = {r["ad_id"]: r for r in rows("ads.sqlite", "ads")}
        self.scopes = {r["scope_id"]: r for r in rows("case_scopes.sqlite", "case_scopes")}
        self.deliv = {r["delivery_id"]: r for r in rows("delivery_report.sqlite", "delivery_report")}
        self.outc = rows("outcome_reports.sqlite", "outcome_reports")
        self.sec = rows("secondary_reports.sqlite", "secondary_reports")
        self.lim = rows("ad_limits.sqlite", "ad_limits")
        self.ab = rows("ab_tests.sqlite", "ab_tests")
        self.vid = rows("video_segment_metrics.sqlite", "video_segment_metrics")
        self.by_case = defaultdict(list)
        for s in self.scopes.values():
            if s["case_id"]:
                self.by_case[s["case_id"]].append(s)
        self.del_by_scope = defaultdict(list)
        for d in self.deliv.values():
            self.del_by_scope[d["scope_id"]].append(d)
        self.out_by_del = defaultdict(list)
        for r in self.outc:
            self.out_by_del[r["delivery_id"]].append(r)
        self.sec_by_del = defaultdict(list)
        for r in self.sec:
            self.sec_by_del[r["delivery_id"]].append(r)
        self.lim_by = defaultdict(list)
        for r in self.lim:
            self.lim_by[(r["scope_id"], r["ad_id"])].append(r)
        self.ab_by_cmp = defaultdict(list)
        for r in self.ab:
            self.ab_by_cmp[r["comparison_id"]].append(r)
        self.vid_by_id = {r["segment_report_id"]: r for r in self.vid}
        self.published = {}
        for r in self.outc + self.sec:
            self.published[r["report_id"]] = r["reported_on"]
        for r in self.ab:
            self.published[r["comparison_id"]] = max(self.published.get(r["comparison_id"], ""), r["reported_on"])
        for r in self.vid:
            self.published[r["segment_report_id"]] = r["reported_on"]
        self.ids = (set(self.ads) | set(self.scopes) | set(self.deliv)
                    | {r["report_id"] for r in self.outc} | {r["report_id"] for r in self.sec}
                    | {r["limit_id"] for r in self.lim} | {r["comparison_id"] for r in self.ab}
                    | set(self.vid_by_id))

    # -- independent metric helpers ------------------------------------------------
    BAD_DEF = re.compile(r"dashboard export|dashboard placeholder|planning attribution|"
                         r"includes repeated|pending model checks|rolling \d+-day", re.I)

    def outcome(self, delivery_id, event, cutoff):
        vis = sorted((r for r in self.out_by_del[delivery_id]
                      if r["event"] == event and r["stage"] == "outcome"
                      and r["reported_on"] <= cutoff
                      and not self.BAD_DEF.search(r["measurement_definition"] or "")),
                     key=lambda r: r["reported_on"])
        if not vis:
            return "unavailable", None
        last = vis[-1]
        return ("pending", None) if last["count"] is None else ("confirmed", last["count"])

    def secondary(self, delivery_id, metric, cutoff):
        vis = sorted((r for r in self.sec_by_del[delivery_id]
                      if r["metric"] == metric and r["reported_on"] <= cutoff),
                     key=lambda r: r["reported_on"])
        if not vis:
            return "unavailable", None, None
        last = vis[-1]
        if last["numerator"] is None:
            return "pending", None, last["denominator"]
        if not last["denominator"]:
            return "unavailable", None, 0
        return "confirmed", last["numerator"], last["denominator"]

    def pair(self, case_req, scope_id, ad_id):
        cutoff = case_req["as_of"]
        ds = [d for d in self.del_by_scope[scope_id]
              if d["ad_id"] == ad_id and d["delivery_date"] <= cutoff]
        return self.pool(ds, case_req)

    def pool(self, ds, case_req):
        cutoff = case_req["as_of"]
        spend = sum(d["spend_usd"] for d in ds)
        outs = [self.outcome(d["delivery_id"], case_req["success_event"], cutoff) for d in ds]
        secs = [self.secondary(d["delivery_id"], case_req["secondary_metric"], cutoff) for d in ds]
        order = ["confirmed", "partial_window", "pending", "unavailable"]
        ostat = max((o[0] for o in outs), key=order.index) if outs else "unavailable"
        sstat = max((s[0] for s in secs), key=order.index) if secs else "unavailable"
        outcomes = sum(o[1] for o in outs) if ostat == "confirmed" else None
        rate = None
        if sstat == "confirmed":
            den = sum(s[2] for s in secs)
            rate = sum(s[1] for s in secs) / den * 100 if den else None
        lim = float(case_req["secondary_limit_pct"])
        op = case_req["secondary_operator"]
        meets = None if rate is None else (round(rate, 6) <= lim if op == "<=" else round(rate, 6) >= lim)
        return {"spend": spend, "ostat": ostat, "outcomes": outcomes, "sstat": sstat,
                "rate": rate, "meets": meets, "n": len(ds)}

    def current_limit(self, scope_id, ad_id, cutoff):
        usable = [r for r in self.lim_by[(scope_id, ad_id)]
                  if r["effective_on"] <= cutoff and r["reported_on"] <= cutoff]
        return sorted(usable, key=lambda r: (r["effective_on"], r["reported_on"], r["limit_id"]))[-1] if usable else None


class CaseResult:
    def __init__(self, case_id):
        self.case_id = case_id
        self.fail, self.warn, self.passed = [], [], []

    def check(self, cid, ok, msg, severity="fail"):
        if ok:
            self.passed.append(cid)
        elif severity == "fail":
            self.fail.append(f"{cid}: {msg}")
        else:
            self.warn.append(f"{cid}: {msg}")

    @property
    def verdict(self):
        return "FAIL" if self.fail else ("WARN" if self.warn else "PASS")


def cta_conflict(ad, lim):
    """True when the signed clearance names a CTA ("uses X" / "requires X") the ad lacks."""
    if not lim:
        return False
    m = re.search(r"(?:uses|requires) (Learn More|Book Now|Install Now|Request a demo|Sign Up|Shop Now|Download)",
                  lim["reason"], re.I)
    return bool(m) and (ad.get("cta") or "").lower() != m.group(1).lower()


def close(a, b, eps=EPS):
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) <= eps


def evaluate_case(data, req, row, trace):
    res = CaseResult(req["case_id"])
    cutoff = req["as_of"]
    budget = float(req["budget_usd"] or 0)
    q = req["question"]
    # ---- F1 contract ---------------------------------------------------------
    parsed = {}
    for col in HEADER[1:]:
        if col.endswith("_json"):
            try:
                val = json.loads(row[col])
                ok = isinstance(val, list) and all(isinstance(x, dict) for x in val)
            except (json.JSONDecodeError, TypeError):
                val, ok = [], False
            parsed[col] = val
            res.check("F1", ok, f"{col} is not a JSON array of objects")
    try:
        unalloc = float(row["unallocated_budget_usd"])
    except (TypeError, ValueError):
        unalloc = math.nan
        res.check("F1", False, "unallocated_budget_usd is not numeric")
    res.check("F1", bool(row["rationale"].strip()), "empty rationale")
    allocs = parsed["allocations_json"]
    for a in allocs:
        res.check("F1", {"ad_variant_id", "scope", "allocation_usd"} <= set(a)
                  and "scope_id" in (a.get("scope") or {}), "allocation missing keys")
    for m in parsed["decision_metrics_json"]:
        ok = all(k in m for k in ("ad_variant_id", "scope", "primary", "secondary")) and \
            all(k in m["primary"] for k in ("name", "value", "unit", "status")) and \
            all(k in m["secondary"] for k in ("name", "value", "unit", "status", "operator", "limit", "meets_limit"))
        res.check("F1", ok, "decision metric missing required keys")

    case_scopes = {s["scope_id"]: s for s in data.by_case[req["case_id"]]}
    # ---- E1/E2 evidence refs ------------------------------------------------------
    for ref in parsed["evidence_refs_json"]:
        sid = ref.get("source_id")
        known = sid in data.ids or sid in (req["case_id"], req["campaign_id"])
        res.check("E1", known, f"unknown source_id {sid}")
        pub = data.published.get(sid)
        if pub:
            res.check("E2", pub <= cutoff, f"{sid} published {pub} after cutoff {cutoff}")
        res.check("E1", bool(ref.get("detail")), f"{sid} has no detail")
    # ---- E3 coverage ------------------------------------------------------------------
    reported = {(m["ad_variant_id"], m["scope"]["scope_id"]) for m in parsed["decision_metrics_json"]}
    for (ad, sid) in reported:
        res.check("E3", sid in case_scopes, f"decision metric for {sid} outside the case")
    expected_pairs = set()
    for sid, s in case_scopes.items():
        if s["eligible"] != 1:
            continue
        for d in data.del_by_scope[sid]:
            ad = data.ads.get(d["ad_id"])
            if ad and ad["campaign_id"] == req["campaign_id"] and ad["ad_source"] == "campaign" \
                    and d["delivery_date"] <= cutoff:
                expected_pairs.add((d["ad_id"], sid))
    missing = expected_pairs - reported
    res.check("E3", not missing, f"eligible options not reported: {sorted(missing)}", "warn")

    # ---- M1-M3 metrics --------------------------------------------------------------
    objective = req["objective"]
    for m in parsed["decision_metrics_json"]:
        ad, sid = m["ad_variant_id"], m["scope"]["scope_id"]
        if sid not in case_scopes:
            continue
        exp = data.pair(req, sid, ad)
        if "spend_usd" in m:
            res.check("M1", close(m["spend_usd"], exp["spend"]), f"{ad}/{sid} spend {m['spend_usd']} vs {exp['spend']}")
        if "qualifying_outcomes" in m:
            res.check("M1", m["qualifying_outcomes"] == exp["outcomes"],
                      f"{ad}/{sid} outcomes {m['qualifying_outcomes']} vs {exp['outcomes']}")
        p = m["primary"]
        res.check("M2", p["name"] == objective, f"{ad}/{sid} primary name {p['name']}")
        if objective == "cost_per_outcome" and exp["outcomes"]:
            res.check("M2", close(p["value"], exp["spend"] / exp["outcomes"]),
                      f"{ad}/{sid} cost per outcome {p['value']} vs {exp['spend'] / exp['outcomes']:.2f}")
        if objective == "max_confirmed_outcomes" and exp["outcomes"] is not None:
            res.check("M2", p["value"] == exp["outcomes"], f"{ad}/{sid} outcome count {p['value']}")
        if objective == "net_value" and exp["outcomes"] is not None and p.get("unit_value_usd") is not None:
            net = exp["outcomes"] * (p["unit_value_usd"] - p.get("incentive_per_outcome_usd", 0)) - exp["spend"]
            res.check("M2", close(p["value"], net), f"{ad}/{sid} net value {p['value']} vs {net:.2f}")
        want_status = exp["ostat"]
        if want_status == "confirmed" and exp["outcomes"] == 0 and objective == "cost_per_outcome":
            want_status = "unavailable"
        res.check("M2", p["status"] == want_status, f"{ad}/{sid} primary status {p['status']} vs {want_status}")
        if exp["ostat"] != "confirmed":
            res.check("M2", p["value"] is None, f"{ad}/{sid} reports a value for a {exp['ostat']} outcome")
        s = m["secondary"]
        res.check("M3", s["status"] == exp["sstat"], f"{ad}/{sid} secondary status {s['status']} vs {exp['sstat']}")
        res.check("M3", close(s["value"], exp["rate"]), f"{ad}/{sid} secondary {s['value']} vs {exp['rate']}")
        res.check("M3", s["meets_limit"] == exp["meets"], f"{ad}/{sid} meets_limit {s['meets_limit']} vs {exp['meets']}")
        res.check("M3", s["operator"] == req["secondary_operator"] and close(s["limit"], float(req["secondary_limit_pct"])),
                  f"{ad}/{sid} secondary operator/limit not taken from the request")

    # ---- D1 budget ---------------------------------------------------------------------
    total = sum(float(a["allocation_usd"]) for a in allocs)
    res.check("D1", close(total + unalloc, budget), f"allocations {total} + unallocated {unalloc} != budget {budget}")
    res.check("D1", total <= budget + EPS, "allocations exceed budget")
    res.check("D1", all(float(a["allocation_usd"]) > 0 for a in allocs), "non-positive allocation")

    # ---- D2-D4 per allocation -----------------------------------------------------------
    by_scope = defaultdict(float)
    funded = {}
    min_out = re.search(r"Require at least (\d+) confirmed outcomes", q)
    for a in allocs:
        ad, sid, usd = a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])
        by_scope[sid] += usd
        funded[(ad, sid)] = usd
        s = case_scopes.get(sid)
        res.check("D2", s is not None, f"{sid} is not a scope of this case")
        if s is None:
            continue
        res.check("D2", s["eligible"] == 1, f"{sid} is not eligible")
        adr = data.ads.get(ad)
        res.check("D2", bool(adr and adr["campaign_id"] == req["campaign_id"] and adr["ad_source"] == "campaign"),
                  f"{ad} is not a campaign ad of {req['campaign_id']}")
        lim = data.current_limit(sid, ad, cutoff)
        if lim and lim["max_spend_usd"] is not None:
            res.check("D3", usd <= lim["max_spend_usd"] + EPS, f"{ad}/{sid} ${usd} exceeds {lim['limit_id']} ${lim['max_spend_usd']}")
        if lim and lim["remaining_capacity"] == 0:
            res.check("D3", False, f"{ad}/{sid} funded with zero remaining capacity")
        exp = data.pair(req, sid, ad)
        res.check("D4", exp["ostat"] == "confirmed" and (exp["outcomes"] or 0) > 0,
                  f"{ad}/{sid} funded without settled positive outcomes ({exp['ostat']})")
        res.check("D4", exp["meets"] is True, f"{ad}/{sid} funded without a settled secondary pass ({exp['sstat']}, meets={exp['meets']})")
        if min_out and exp["outcomes"] is not None:
            res.check("D6", exp["outcomes"] >= int(min_out.group(1)),
                      f"{ad}/{sid} has {exp['outcomes']} outcomes, below the required {min_out.group(1)}")
    for sid, usd in by_scope.items():
        cap = (case_scopes.get(sid) or {}).get("max_spend_usd")
        if cap is not None:
            res.check("D3", usd <= cap + EPS, f"{sid} allocations ${usd} exceed scope cap ${cap}")
    # Shared caps stated in the request.
    caps = re.findall(r"shared cap published and effective on (\d{4}-\d{2}-\d{2}) (?:was|is) \$(\d+(?:\.\d+)?)", q)
    shared_ads = re.search(r"shared cap covers ((?:ad_\d+(?:,\s*|\s+and\s+)?)+) together", q)
    if caps and shared_ads:
        usable = sorted((e, float(v)) for e, v in caps if e <= cutoff)
        if usable:
            ads = set(re.findall(r"ad_\d+", shared_ads.group(1)))
            used = sum(v for (ad, _), v in funded.items() if ad in ads)
            res.check("D6", used <= usable[-1][1] + EPS, f"shared cap ${usable[-1][1]} exceeded (${used})")

    # ---- D5 objective alignment -------------------------------------------------------------
    full_budget = bool(re.search(r"full-budget alternatives|Book at most one complete block", q))
    if full_budget:
        # D7: independently project each signed block and confirm the plan books the best one.
        best = None
        for (ad, sid) in expected_pairs:
            exp = data.pair(req, sid, ad)
            lim = data.current_limit(sid, ad, cutoff)
            price = lim["max_spend_usd"] if lim and lim["max_spend_usd"] is not None else budget
            if not exp["spend"] or exp["outcomes"] is None or exp["meets"] is not True or price > budget + EPS:
                continue
            cap = case_scopes[sid]["max_spend_usd"]
            if cap is not None and price > cap + EPS:
                continue
            proj = math.floor(price * exp["outcomes"] / exp["spend"] + 1e-9)
            value = proj
            if objective == "net_value":
                m = next((m for m in parsed["decision_metrics_json"] if m["ad_variant_id"] == ad
                          and m["scope"]["scope_id"] == sid), None)
                unit = (m or {}).get("primary", {}).get("unit_value_usd")
                if unit is None:
                    continue
                value = proj * (unit - (m["primary"].get("incentive_per_outcome_usd") or 0)) - price
                if value <= 0:
                    continue
            if best is None or value > best[0] or (value == best[0] and price < best[2]):
                best = (value, (ad, sid), price)
        res.check("D7", len(allocs) <= 1, "single-reservation request funded more than one block")
        if best:
            res.check("D7", list(funded) == [best[1]] and close(funded[best[1]], best[2]),
                      f"expected the {best[1]} block at ${best[2]} (projected {best[0]}), got {list(funded.items())}")
        else:
            res.check("D7", not allocs, "no block qualifies but the plan books one")
    if not full_budget and unalloc > EPS:
        for (ad, sid) in expected_pairs:
            if (ad, sid) in funded:
                continue
            exp = data.pair(req, sid, ad)
            s = case_scopes[sid]
            lim = data.current_limit(sid, ad, cutoff)
            room = min(x for x in [
                (s["max_spend_usd"] if s["max_spend_usd"] is not None else math.inf) - by_scope[sid],
                (lim["max_spend_usd"] if lim and lim["max_spend_usd"] is not None else math.inf)] )
            if lim and lim["remaining_capacity"] == 0:
                room = 0
            qualifies = (exp["ostat"] == "confirmed" and (exp["outcomes"] or 0) > 0 and exp["meets"] is True
                         and (not min_out or exp["outcomes"] >= int(min_out.group(1)))
                         and not cta_conflict(data.ads[ad], lim))
            if qualifies and room > 1:
                res.check("D5", False,
                          f"${unalloc:.2f} left unallocated while qualifying {ad}/{sid} still had ${room if room != math.inf else 'uncapped'} room "
                          f"(may be justified by a request-specific rule)", "warn")
    if allocs and objective in ("cost_per_outcome", "max_confirmed_outcomes") and not full_budget:
        eff = {}
        for (ad, sid) in expected_pairs:
            exp = data.pair(req, sid, ad)
            if exp["ostat"] == "confirmed" and exp["outcomes"] and exp["meets"] is True:
                eff[(ad, sid)] = exp["outcomes"] / exp["spend"] if exp["spend"] else math.inf
        worst_funded = min((eff.get(k, math.inf) for k in funded), default=math.inf)
        for k, e in eff.items():
            if k in funded:
                continue
            s = case_scopes[k[1]]
            lim = data.current_limit(k[1], k[0], cutoff)
            capped = (s["max_spend_usd"] == 0) or (lim and (lim["max_spend_usd"] == 0 or lim["remaining_capacity"] == 0))
            if e > worst_funded * 1.0001 and not capped and by_scope[k[1]] < (s["max_spend_usd"] or math.inf) - 1:
                res.check("D5", False, f"unfunded {k[0]}/{k[1]} is more efficient than a funded option", "warn")
    if objective == "net_value" and allocs:
        for m in parsed["decision_metrics_json"]:
            if (m["ad_variant_id"], m["scope"]["scope_id"]) in funded:
                val = (m.get("projection") or {}).get("projected_value", m["primary"]["value"])
                res.check("D5", val is not None and val > 0, f"{m['ad_variant_id']} funded with non-positive net value")

    # ---- C1-C4 comparisons and creative -----------------------------------------------------
    comps = parsed["comparisons_json"]
    for c in comps:
        for k in ("status", "arms", "varied", "held_fixed"):
            res.check("C3" if c.get("status") == "proposed" else "C1", k in c, f"comparison missing {k}")
        if c.get("status") == "analyzed":
            cid = c.get("comparison_id")
            rowsab = data.ab_by_cmp.get(cid)
            res.check("C1", bool(rowsab), f"unknown comparison {cid}")
            if not rowsab:
                continue
            rep = max(r["reported_on"] for r in rowsab)
            res.check("C1", rep <= cutoff, f"{cid} reported {rep} after cutoff")
            arms = sorted({r["arm_id"] for r in rowsab})
            res.check("C1", sorted(c.get("arms", [])) == arms, f"{cid} arms {c.get('arms')} vs recorded {arms}")
            for ar in c.get("arm_results", []):
                ds = [data.deliv[d] for d in ar.get("delivery_ids", []) if d in data.deliv]
                recorded = {r["delivery_id"] for r in rowsab if r["arm_id"] == ar["arm_id"]}
                res.check("C1", set(ar.get("delivery_ids", [])) <= recorded,
                          f"{cid} {ar['arm_id']} cites deliveries not assigned to the arm")
                exp = data.pool(ds, req)
                res.check("C1", close(ar.get("spend_usd"), exp["spend"]) and ar.get("qualifying_outcomes") == exp["outcomes"],
                          f"{cid} {ar['arm_id']} spend/outcomes do not recompute")
                res.check("C1", close(ar.get("secondary_value_pct"), exp["rate"]),
                          f"{cid} {ar['arm_id']} secondary does not recompute")
            changed = " ".join(r["changed_element"] for r in rowsab)
            n_changes = sum(bool(re.search(p, changed)) for p in [
                r"Added an opening line|adds .* before the original first sentence",
                r"CTA changed from|CTA difference", r"attachment changed", r"cup composition and featured flavor",
                r"language from|different languages", r"PDF edition"])
            n_changes += 1 if "cup composition and featured flavor" in changed else 0
            credits_one = "can be credited to that element" in c.get("finding", "")
            if credits_one:
                res.check("C2", n_changes <= 1, f"{cid} credits one element but the record lists {n_changes} changes")
        if c.get("status") == "proposed":
            res.check("C3", c.get("comparison_id") is None, "proposed test carries a comparison id")
            res.check("C3", len(c.get("arms", [])) >= 2 and c.get("varied") and c.get("held_fixed"),
                      "proposed test lacks arms/varied/held_fixed")
            rule = c.get("decision_rule", "")
            res.check("C3", str(req["secondary_limit_pct"]).rstrip("0").rstrip(".") in rule,
                      "decision rule does not state the secondary limit")
            if "estimated_cost_usd" in c:
                rollout = sum(float(a["allocation_usd"]) for a in allocs)
                res.check("C3", close(c.get("available_for_test_usd"), budget - rollout),
                          "available_for_test_usd is not budget minus rollout")
                res.check("C3", c.get("fits_budget") == (c["estimated_cost_usd"] <= c.get("available_for_test_usd", -1) + EPS),
                          "fits_budget inconsistent with cost and availability")
            prices = re.search(r"at least \$(\d+) of media per arm(?: plus a one-time \$(\d+) setup fee)?", q)
            if prices:
                want = 2 * float(prices.group(1)) + float(prices.group(2) or 0)
                res.check("C3", close(c.get("estimated_cost_usd"), want), f"test cost should be ${want}")
    for rec in parsed["creative_recommendations_json"]:
        res.check("C4", bool(rec.get("element")) and bool(rec.get("proposed_change")), "creative rec lacks element/change")
        sid = rec.get("source_id")
        if sid and sid in data.vid_by_id:
            seg = data.vid_by_id[sid]
            bounds = f"{seg['segment_start_ms'] // 60000:02d}:{seg['segment_start_ms'] // 1000 % 60:02d}"
            res.check("C4", rec.get("reference", "").startswith(bounds), f"{sid} timestamp does not match segment start")
            res.check("C4", seg["reported_on"] <= cutoff, f"{sid} published after cutoff")
    lower = q.lower()
    asks_test = bool(re.search(r"propose|follow-up (a/b )?test|recommend a comparison|controlled (follow-up|next test)|"
                               r"suggest a controlled|testable|draft creative question|experiment", lower))
    conditional = re.search(r"Recommend a follow-up creative test for (ad_\d+) only if", q)
    if asks_test and not conditional:
        res.check("C5", any(c.get("status") == "proposed" for c in comps), "request asks for a test but none is proposed", "warn")
    if re.search(r"a/b report|both completed arms|completed (a/b |boston )?comparison|finished test|past readout|readout supports|arm readout", lower):
        res.check("C5", any(c.get("status") == "analyzed" for c in comps), "request references a completed comparison but none is analyzed", "warn")
    if re.search(r"timestamp|opening (shot|scene|line|edit)|image detail|line of copy|what must be displayed|keep visible|caption and button", lower):
        res.check("C5", bool(parsed["creative_recommendations_json"]), "request asks for creative evidence but none is given", "warn")
    # Trace present.
    res.check("T1", trace is not None and len(trace.get("steps", [])) >= 4, "no agent trace for this case", "warn")
    return res


def case_reason(req, row, trace):
    """One-sentence justification assembled from the plan and the agent trace."""
    if not row:
        return "no output row."
    allocs = json.loads(row["allocations_json"])
    total = sum(float(a["allocation_usd"]) for a in allocs)
    bits = [f"${total:g} allocated + ${float(row['unallocated_budget_usd']):g} unallocated = ${float(req['budget_usd'] or 0):g} budget"]
    cands = next((s["candidates"] for s in (trace or {}).get("steps", []) if s["step"] == "score_candidates"), [])
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in allocs}
    sec = [f"{c['ad_id']}@{c['scope_id']} {c['secondary_pct']}%" for c in cands
           if (c["ad_id"], c["scope_id"]) in funded]
    if sec:
        bits.append(f"funded options pass {req['secondary_metric']} {req['secondary_operator']} "
                    f"{req['secondary_limit_pct']}% ({', '.join(sec)})")
    kinds = Counter()
    for c in cands:
        for b in c["blocks"][:1]:
            kinds[re.sub(r"\$?\d[\d.,]*%?|ad-limit_\d+|ad_\d+", "#", b).split(":")[-1].strip()[:60]] += 1
    if kinds:
        bits.append("not funded: " + "; ".join(f"{k} (x{v})" for k, v in kinds.most_common(3)))
    return "; ".join(bits) + "."


def sample_regression(data):
    """Compare a generated sample run to the published worked plans."""
    gen = CODE_DIR / "evaluation" / "sample_output_generated.csv"
    if not gen.exists():
        return None
    exp = {r["case_id"]: r for r in csv.DictReader(open(DATASET / "sample_output.csv", encoding="utf-8"))}
    got = {r["case_id"]: r for r in csv.DictReader(open(gen, encoding="utf-8"))}
    alloc_ok = metric_rows = metric_ok = 0
    diffs = []
    for cid, e in exp.items():
        g = got.get(cid)
        if not g:
            diffs.append(f"{cid}: missing from generated sample run")
            continue
        key = lambda r: sorted((a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"]))
                               for a in json.loads(r["allocations_json"]))
        if key(e) == key(g) and close(e["unallocated_budget_usd"], g["unallocated_budget_usd"]):
            alloc_ok += 1
        else:
            diffs.append(f"{cid}: allocation differs; expected {key(e)} got {key(g)}")
        gm = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in json.loads(g["decision_metrics_json"])}
        for m in json.loads(e["decision_metrics_json"]):
            metric_rows += 1
            o = gm.get((m["ad_variant_id"], m["scope"]["scope_id"]))
            same = o is not None and all(
                (close(m[p].get(f), o[p].get(f)) if isinstance(m[p].get(f), (int, float)) and not isinstance(m[p].get(f), bool)
                 else m[p].get(f) == o[p].get(f))
                for p in ("primary", "secondary") for f in ("value", "status", "meets_limit") if f in m[p])
            metric_ok += same
            if not same:
                diffs.append(f"{cid}: metric row {m['ad_variant_id']}/{m['scope']['scope_id']} differs")
    return {"cases": len(exp), "alloc_ok": alloc_ok, "metric_rows": metric_rows,
            "metric_ok": metric_ok, "diffs": diffs}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", default=str(REPO / "output.csv"))
    ap.add_argument("--requests", default=str(DATASET / "marketing_requests.csv"))
    ap.add_argument("--traces", default=str(CODE_DIR / "traces" / "agent_traces.jsonl"))
    ap.add_argument("--report", default=str(CODE_DIR / "evaluation" / "evaluation.md"))
    ap.add_argument("--json", default=str(CODE_DIR / "evaluation" / "evaluation_results.json"))
    args = ap.parse_args(argv)

    data = Data()
    reqs = list(csv.DictReader(open(args.requests, encoding="utf-8")))
    raw = open(args.output, "rb").read()
    text = raw.decode("utf-8")
    out_rows = list(csv.DictReader(text.splitlines(keepends=True)))
    header = next(csv.reader([text.split("\n", 1)[0]]))
    traces = {}
    if Path(args.traces).exists():
        for line in open(args.traces, encoding="utf-8"):
            t = json.loads(line)
            traces[t["case_id"]] = t

    file_checks = {
        "header matches the contract": header == HEADER,
        "LF line endings only": b"\r\n" not in raw,
        "UTF-8 decodes": True,
        "one row per scored request": len(out_rows) == len(reqs),
        "no duplicate case_id": len({r["case_id"] for r in out_rows}) == len(out_rows),
        "every scored case_id present": {r["case_id"] for r in reqs} == {r["case_id"] for r in out_rows},
        "JSON cells are compact single-line": all("\n" not in r[c] for r in out_rows for c in HEADER if c.endswith("_json")),
    }
    by_id = {r["case_id"]: r for r in out_rows}
    results = []
    for req in reqs:
        row = by_id.get(req["case_id"])
        if row is None:
            r = CaseResult(req["case_id"])
            r.fail.append("F1: no output row")
            results.append((req, r, None))
            continue
        results.append((req, evaluate_case(data, req, row, traces.get(req["case_id"])), traces.get(req["case_id"])))

    verdicts = Counter(r.verdict for _, r, _ in results)
    fail_codes = Counter(f.split(":")[0] for _, r, _ in results for f in r.fail)
    warn_codes = Counter(w.split(":")[0] for _, r, _ in results for w in r.warn)
    reg = sample_regression(data)

    lines = ["# Evaluation report", "",
             f"Evaluated `{Path(args.output).name}` against `{Path(args.requests).name}` "
             f"({len(reqs)} scored requests). Generated by `python3 code/evaluation/main.py`; "
             "the evaluator recomputes every expectation from the SQLite files and does not import the agent.", "",
             "## File-level checks", ""]
    for k, v in file_checks.items():
        lines.append(f"- {'PASS' if v else 'FAIL'}: {k}")
    lines += ["", "## Summary", "",
              f"- PASS: {verdicts.get('PASS', 0)}", f"- WARN: {verdicts.get('WARN', 0)}",
              f"- FAIL: {verdicts.get('FAIL', 0)}", ""]
    if fail_codes:
        lines.append("Failures by check: " + ", ".join(f"{k} x{v}" for k, v in sorted(fail_codes.items())))
    if warn_codes:
        lines.append("Warnings by check: " + ", ".join(f"{k} x{v}" for k, v in sorted(warn_codes.items())))
    lines += ["", "Check ids: F1 output contract; E1 cited ids exist; E2 cutoff respected; E3 metric coverage; "
              "M1 spend/outcomes; M2 primary metric; M3 secondary metric; D1 budget reconciliation; "
              "D2 eligibility; D3 scope and ad caps; D4 settled outcome and secondary pass for funded options; "
              "D5 objective alignment; D6 request rules (minimum outcomes, shared caps); D7 single-reservation requests book the block with the best projected result; C1 completed comparisons "
              "recompute; C2 element credit only for isolated changes; C3 proposed-test design and cost arithmetic; "
              "C4 creative references; C5 request asked for test/creative/comparison and plan provides it; "
              "T1 agent trace present.", ""]
    lines += ["## What a verdict means", "",
              "- PASS means every deterministic check above held for the case: the cited records exist and were "
              "visible at `as_of`, the metrics recompute independently from the SQLite files, the plan reconciles "
              "to the budget, respects eligibility, scope caps, current ad limits and the secondary limit, follows "
              "the objective's ranking, and any comparison or test is internally consistent.",
              "- PASS does not prove the plan is the best possible answer. The evaluator cannot judge visual "
              "creative details (no frame-level inspection), the quality of free-text wording, or request-specific "
              "judgment calls it does not encode (for example, a NULL scope cap is treated as 'no scope-level "
              "ceiling', with the budget and ad limits still binding).",
              "- The evaluator was validated with a mutation test (`code/tests/test_agent.py::TestEvaluatorCatchesFaults`): "
              "an over-cap allocation, an ineligible scope, a wrong metric, a broken budget line and a post-cutoff "
              "citation are each injected and each is reported as FAIL.", ""]
    if reg:
        lines += ["## Regression against the 37 worked sample plans", "",
                  f"- Allocations and unallocated budget identical: {reg['alloc_ok']}/{reg['cases']}",
                  f"- Decision-metric rows identical (value, status, meets_limit): {reg['metric_ok']}/{reg['metric_rows']}", ""]
        lines += [f"  - {d}" for d in reg["diffs"][:40]]
        lines.append("")
    lines += ["## Verdict per scored case", "",
              "Each line: verdict, plan summary, the agent steps recorded in its trace, and any failed or warned checks.", ""]
    for req, r, trace in results:
        row = by_id.get(req["case_id"])
        allocs = json.loads(row["allocations_json"]) if row else []
        plan = ", ".join(f"{a['ad_variant_id']}@{a['scope']['scope_id']} ${a['allocation_usd']}" for a in allocs) or "no allocation"
        steps = " > ".join(dict.fromkeys(s["step"] for s in (trace or {}).get("steps", []))) or "no trace"
        reason = case_reason(req, row, trace)
        issues = "; ".join(r.fail + r.warn)
        lines.append(f"- **{req['case_id']}** — {r.verdict}. Plan: {plan}; unallocated ${row['unallocated_budget_usd'] if row else 'n/a'}. "
                     f"{len(r.passed)} checks passed. Reason: {reason} Steps: {steps}."
                     + (f" Issues: {issues}" if issues else ""))
    Path(args.report).write_text("\n".join(lines) + "\n", encoding="utf-8")
    Path(args.json).write_text(json.dumps({
        "file_checks": file_checks, "verdicts": verdicts, "fail_codes": fail_codes, "warn_codes": warn_codes,
        "sample_regression": reg,
        "cases": {req["case_id"]: {"verdict": r.verdict, "fail": r.fail, "warn": r.warn, "passed": len(r.passed)}
                  for req, r, _ in results}}, indent=1), encoding="utf-8")
    print(json.dumps({"file_checks_ok": all(file_checks.values()), "verdicts": verdicts,
                      "fail_codes": fail_codes, "warn_codes": warn_codes,
                      "sample_alloc_match": f"{reg['alloc_ok']}/{reg['cases']}" if reg else None,
                      "sample_metric_match": f"{reg['metric_ok']}/{reg['metric_rows']}" if reg else None}))
    return 0 if all(file_checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
