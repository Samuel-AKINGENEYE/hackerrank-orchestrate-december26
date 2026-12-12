"""Unit and integration tests.

Run from the repository root:
    python3 -m unittest discover -s code/tests -v

Unit tests build a tiny synthetic dataset (same SQLite schemas as the kickoff
pack) in a temporary directory so each rule is exercised in isolation.
Integration tests run the agent on the real dataset.
"""

import csv
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]
REPO = CODE.parent
sys.path.insert(0, str(CODE))

from agent.allocation import allocate, build_candidates, clearance_conflicts  # noqa: E402
from agent.comparisons import analyze_comparison, comparison_entry, proposed_test  # noqa: E402
from agent.evidence import EvidenceStore  # noqa: E402
from agent.metrics import outcome_snapshot, pooled_metrics, secondary_snapshot  # noqa: E402
from agent.planner import Planner  # noqa: E402
from agent.request_parser import parse_request  # noqa: E402

SCHEMAS = {
    "ads.sqlite": ("ads", "ad_id, campaign_id, ad_copy, cta, media_path, ad_source, brand"),
    "case_scopes.sqlite": ("case_scopes", "scope_id, case_id, country, region, audience, platform, channel, device, os, language, age_band, eligible, max_spend_usd"),
    "delivery_report.sqlite": ("delivery_report", "delivery_id, scope_id, delivery_date, impressions, clicks, interactions, video_starts, spend_usd, ad_id"),
    "outcome_reports.sqlite": ("outcome_reports", "report_id, delivery_id, event, stage, count, reported_on, settles_on, measurement_definition"),
    "secondary_reports.sqlite": ("secondary_reports", "report_id, delivery_id, metric, numerator, denominator, window_days, reported_on, settles_on"),
    "ad_limits.sqlite": ("ad_limits", "limit_id, scope_id, ad_id, max_spend_usd, remaining_capacity, effective_on, reported_on, reason"),
    "ab_tests.sqlite": ("ab_tests", "comparison_id, arm_id, delivery_id, assignment_method, changed_element, held_fixed, reported_on"),
    "video_segment_metrics.sqlite": ("video_segment_metrics", "segment_report_id, delivery_id, segment_start_ms, segment_end_ms, playbacks_at_start, playbacks_at_end, cta_clicks, reported_on"),
}

EVENT, METRIC = "fulfilled_order", "return_rate"


def build_dataset(tmp, tables):
    for fname, (table, cols) in SCHEMAS.items():
        con = sqlite3.connect(Path(tmp) / fname)
        con.execute(f"CREATE TABLE {table} ({cols})")
        n = len(cols.split(","))
        for row in tables.get(table, []):
            con.execute(f"INSERT INTO {table} VALUES ({','.join('?' * n)})", row)
        con.commit()
        con.close()
    briefs = Path(tmp) / "campaign_briefs"
    briefs.mkdir()
    (briefs / "test.md").write_text("# Test brief\n\n- **Campaign ID** `campaign_01`\n", encoding="utf-8")


def request(**kw):
    base = {"case_id": "case_1", "campaign_id": "campaign_01", "question": "Where should the money go?",
            "as_of": "2026-01-10", "decision_deadline": "2026-01-12", "budget_usd": "200",
            "objective": "cost_per_outcome", "success_event": EVENT, "outcome_value_usd": "",
            "incentive_cost_usd": "", "secondary_metric": METRIC, "secondary_operator": "<=",
            "secondary_limit_pct": "10"}
    base.update(kw)
    return base


def ad(ad_id, source="campaign", cta="Shop Now", media="media/x.jpg", copy="Buy it."):
    return (ad_id, "campaign_01", copy, cta, media, source, "Brand")


def scope(sid, eligible=1, cap=100.0, case="case_1", region="North"):
    return (sid, case, "US", region, "aud", "Facebook", "facebook_feed", "mobile", "iOS", "en-US", "18+", eligible, cap)


def delivery(did, sid, ad_id, spend=50.0, date="2026-01-01"):
    return (did, sid, date, 1000, 50, 60, None, spend, ad_id)


def outcome(rid, did, count, reported="2026-01-03", settles=None, event=EVENT, stage="outcome", definition=None):
    return (rid, did, event, stage, count, reported, settles, definition)


def sec(rid, did, num, den, reported="2026-01-04", settles=None):
    return (rid, did, METRIC, num, den, 3, reported, settles)


class Fixture(unittest.TestCase):
    tables = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        build_dataset(self.tmp.name, self.tables)
        self.store = EvidenceStore(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def case(self, **kw):
        req = request(**kw)
        return self.store.for_request(req), req


class TestSnapshots(Fixture):
    tables = {
        "ads": [ad("ad_1")],
        "case_scopes": [scope("s1")],
        "delivery_report": [delivery("d1", "s1", "ad_1"), delivery("d2", "s1", "ad_1"),
                            delivery("d3", "s1", "ad_1"), delivery("d4", "s1", "ad_1")],
        "outcome_reports": [
            outcome("o1", "d1", 20, "2026-01-03"),
            outcome("o2", "d1", 12, "2026-01-08", definition="Signed review replacing the cumulative snapshot."),
            outcome("o3", "d1", 99, "2026-01-20"),                      # after cutoff
            outcome("o4", "d2", None, "2026-01-05", settles="2026-01-15"),  # pending
            outcome("o5", "d3", 0, "2026-01-05"),                       # measured zero
            outcome("o6", "d1", 500, "2026-01-02", event="clicks_proxy", stage="funnel"),
            outcome("o7", "d4", 40, "2026-01-09", definition="Operational dashboard export. Includes repeated household submissions."),
        ],
        "secondary_reports": [
            sec("r1", "d1", 1, 20), sec("r2", "d2", None, 20, settles="2026-01-15"),
            sec("r3", "d3", 3, 0), sec("r4", "d4", 3, 20, "2026-01-11"),
        ],
    }

    def test_cutoff_and_latest_snapshot(self):
        case, _ = self.case()
        snap = outcome_snapshot(case, "d1", EVENT)
        self.assertEqual(snap["count"], 12)            # latest visible, not 20+12, not 99
        self.assertEqual(snap["report"]["report_id"], "o2")
        self.assertEqual([r["report_id"] for r in snap["future"]], ["o3"])

    def test_pending_outcome_is_null_not_zero(self):
        case, _ = self.case()
        snap = outcome_snapshot(case, "d2", EVENT)
        self.assertEqual(snap["status"], "pending")
        self.assertIsNone(snap["count"])

    def test_measured_zero_is_confirmed_zero(self):
        case, _ = self.case()
        snap = outcome_snapshot(case, "d3", EVENT)
        self.assertEqual((snap["status"], snap["count"]), ("confirmed", 0))

    def test_only_success_event_at_outcome_stage(self):
        case, _ = self.case(success_event="clicks_proxy")
        self.assertEqual(outcome_snapshot(case, "d1", "clicks_proxy")["status"], "unavailable")

    def test_dashboard_export_is_not_a_qualifying_count(self):
        case, _ = self.case()
        snap = outcome_snapshot(case, "d4", EVENT)
        self.assertEqual(snap["status"], "unavailable")
        self.assertEqual([r["report_id"] for r in snap["skipped"]], ["o7"])

    def test_secondary_states(self):
        case, _ = self.case()
        self.assertAlmostEqual(secondary_snapshot(case, "d1", METRIC)["rate"], 5.0)
        self.assertEqual(secondary_snapshot(case, "d2", METRIC)["status"], "pending")
        self.assertEqual(secondary_snapshot(case, "d3", METRIC)["status"], "unavailable")  # denominator 0
        self.assertEqual(secondary_snapshot(case, "d4", METRIC)["status"], "unavailable")  # published after cutoff


class TestAllocation(Fixture):
    tables = {
        "ads": [ad("ad_1"), ad("ad_2"), ad("ad_3"), ad("ad_9", source="peer")],
        "case_scopes": [scope("s1", cap=100), scope("s2", cap=0), scope("s3", eligible=0, cap=None),
                        scope("s4", cap=80)],
        "delivery_report": [
            delivery("d1", "s1", "ad_1", 50), delivery("d2", "s1", "ad_2", 50),
            delivery("d3", "s2", "ad_1", 50), delivery("d4", "s3", "ad_3", 50),
            delivery("d5", "s4", "ad_3", 60), delivery("d6", "s1", "ad_3", 50),
        ],
        "outcome_reports": [outcome("o1", "d1", 10), outcome("o2", "d2", 20), outcome("o3", "d3", 50),
                            outcome("o4", "d4", 90), outcome("o5", "d5", 12), outcome("o6", "d6", 25)],
        "secondary_reports": [sec("r1", "d1", 1, 20), sec("r2", "d2", 1, 20), sec("r3", "d3", 0, 20),
                              sec("r4", "d4", 0, 20), sec("r5", "d5", 1, 20), sec("r6", "d6", 5, 20)],
        "ad_limits": [
            ("l1", "s1", "ad_2", 30.0, None, "2026-01-05", "2026-01-05", "Stock supports $30."),
            ("l0", "s1", "ad_2", 90.0, None, "2026-01-02", "2026-01-02", "Earlier provisional."),
            ("l2", "s1", "ad_1", 0.0, None, "2026-01-20", "2026-01-09", "Next release (not yet effective)."),
        ],
    }

    def plan(self, **kw):
        case, req = self.case(**kw)
        rules = parse_request(req)
        cands = build_candidates(case, req, rules)
        return cands, allocate(cands, req, rules)

    def test_ineligible_and_zero_cap_scopes_get_nothing(self):
        cands, result = self.plan()
        funded = {(c.ad_id, c.scope_id): c.allocation for c in cands if c.allocation}
        self.assertNotIn(("ad_3", "s3"), funded)               # ineligible audience
        self.assertNotIn(("ad_1", "s2"), funded)               # $0 scope cap
        self.assertFalse(any(c.scope_id == "s3" for c in cands))

    def test_secondary_failure_is_not_funded(self):
        cands, _ = self.plan()
        c = next(c for c in cands if (c.ad_id, c.scope_id) == ("ad_3", "s1"))   # 25% returns
        self.assertEqual(c.allocation, 0)
        self.assertTrue(any("fails" in b for b in c.blocks))

    def test_ad_limit_latest_effective_and_scope_room(self):
        cands, result = self.plan()
        funded = {(c.ad_id, c.scope_id): c.allocation for c in cands if c.allocation}
        self.assertEqual(funded[("ad_2", "s1")], 30)            # signed $30 supersedes $90
        self.assertEqual(funded[("ad_1", "s1")], 70)            # fills the rest of the $100 scope cap
        self.assertEqual(funded[("ad_3", "s4")], 80)

    def test_budget_reconciles(self):
        cands, result = self.plan()
        total = sum(c.allocation for c in cands)
        self.assertAlmostEqual(total + result["unallocated"], 200)
        cands, result = self.plan(budget_usd="50")
        self.assertAlmostEqual(sum(c.allocation for c in cands), 50)
        self.assertAlmostEqual(result["unallocated"], 0)
        # Cheapest per outcome first: ad_2 ($2.50) then ad_1 ($5) then ad_3 in s4 ($5).
        self.assertEqual([(c.ad_id, c.allocation) for c in cands if c.allocation][:1], [("ad_2", 30)])

    def test_min_outcomes_rule(self):
        cands, _ = self.plan(question="Require at least 15 confirmed outcomes before funding an unproven option.")
        funded = {c.ad_id for c in cands if c.allocation}
        self.assertEqual(funded, {"ad_2"})

    def test_net_value(self):
        cands, result = self.plan(objective="net_value", outcome_value_usd="6")
        c = next(c for c in cands if (c.ad_id, c.scope_id) == ("ad_1", "s1"))
        self.assertAlmostEqual(c.value, 10 * 6 - 50)            # outcomes * value - spend
        c3 = next(c for c in cands if (c.ad_id, c.scope_id) == ("ad_3", "s4"))
        self.assertAlmostEqual(c3.value, 12 * 6 - 60)
        # Contribution terms already including credits: incentive is not deducted twice.
        cands, _ = self.plan(objective="net_value", incentive_cost_usd="1",
                             question="The signed contribution terms published and effective on 2026-01-05 are "
                                      "$8 per qualifying unit for ad_1 and $9 for ad_2. These amounts already "
                                      "reflect returns and offer credits. ")
        c = next(c for c in cands if (c.ad_id, c.scope_id) == ("ad_1", "s1"))
        self.assertAlmostEqual(c.value, 10 * 8 - 50)

    def test_max_confirmed_outcomes(self):
        cands, result = self.plan(objective="max_confirmed_outcomes", budget_usd="60")
        c = next(c for c in cands if (c.ad_id, c.scope_id) == ("ad_2", "s1"))
        self.assertEqual(c.value, 20)
        self.assertEqual(c.allocation, 30)   # best outcomes per dollar first, capped by its ad limit

    def test_single_block_reservation(self):
        q = "Book at most one complete block at its signed amount. No partial blocks."
        cands, result = self.plan(objective="max_confirmed_outcomes", question=q, budget_usd="100")
        funded = [c for c in cands if c.allocation]
        self.assertEqual(len(funded), 1)
        self.assertEqual(result["mode"], "full_budget_alternatives")

    def test_peer_ads_never_candidates(self):
        cands, _ = self.plan()
        self.assertFalse(any(c.ad_id == "ad_9" for c in cands))

    def test_zero_capacity_blocks(self):
        self.assertEqual(clearance_conflicts({"cta": "Book Now", "media_path": "x.jpg"},
                                             "The consideration page uses Learn More.", ["Learn More", "Book Now"]),
                         ["clearance requires the Learn More CTA but the ad uses Book Now"])


class TestComparisons(Fixture):
    tables = {
        "ads": [ad("ad_1", copy="Old line."), ad("ad_2", copy="New line.\nOld line.")],
        "case_scopes": [scope("s1", cap=100), scope("s2", eligible=0, cap=None)],
        "delivery_report": [delivery("d1", "s1", "ad_1", 40), delivery("d2", "s1", "ad_2", 20),
                            delivery("d3", "s1", "ad_2", 20), delivery("d4", "s2", "ad_2", 20)],
        "outcome_reports": [outcome("o1", "d1", 8), outcome("o2", "d2", 6), outcome("o3", "d3", 6),
                            outcome("o4", "d4", 30)],
        "secondary_reports": [sec("r1", "d1", 1, 20), sec("r2", "d2", 1, 20), sec("r3", "d3", 1, 30),
                              sec("r4", "d4", 0, 20)],
        "ab_tests": [
            ("ab_1", "arm_01", "d1", "Arm A drew its control group at random.", "This is the control. Added an opening line to the existing ad copy.", "Both arms shared audience eligibility, platform and placement, offer, and total arm spend.", "2026-01-06"),
            ("ab_1", "arm_02", "d2", "Arm B received a randomized share. The roster reconciliation found one eligible assignment per subject; disjoint subjects.", "This is the treatment. Added an opening line to the existing ad copy.", "Both arms shared audience eligibility, platform and placement, offer, and total arm spend.", "2026-01-06"),
            ("ab_1", "arm_02", "d3", "Second treatment delivery; disjoint subjects.", "This is the treatment. Added an opening line to the existing ad copy.", "Both arms shared audience eligibility, platform and placement, offer, and total arm spend.", "2026-01-06"),
            ("ab_1", "arm_02", "d4", "Refill delivery outside the panel; disjoint subjects.", "This is the treatment. Added an opening line to the existing ad copy.", "Both arms shared audience eligibility, platform and placement, offer, and total arm spend.", "2026-01-06"),
            ("ab_2", "arm_01", "d1", "x", "The product image changed in both cup composition and featured flavor.", "Both arms shared audience.", "2026-01-30"),
            ("ab_2", "arm_02", "d2", "x", "The product image changed in both cup composition and featured flavor.", "Both arms shared audience.", "2026-01-30"),
        ],
    }

    def test_multi_delivery_arm_pooling(self):
        case, req = self.case()
        res = analyze_comparison(case, "ab_1", req)
        arm2 = res["arms"]["arm_02"]
        self.assertEqual(arm2["deliveries"], ["d2", "d3"])        # d4 is outside the eligible panel
        self.assertEqual(arm2["metrics"]["outcomes"], 12)
        self.assertAlmostEqual(arm2["metrics"]["spend"], 40)
        self.assertAlmostEqual(arm2["metrics"]["rate"], 2 / 50 * 100)  # pooled counts, not averaged rates
        self.assertEqual(res["excluded_deliveries"][0]["delivery_id"], "d4")

    def test_isolated_edit_gets_credit_when_treatment_wins(self):
        case, req = self.case()
        res = analyze_comparison(case, "ab_1", req)
        entry = comparison_entry(res, req)
        self.assertTrue(res["isolated"])
        self.assertEqual(entry["treatment_arm"], "arm_02")
        self.assertIn("gets the credit", entry["finding"])
        self.assertEqual(sorted(entry["arms"]), ["arm_01", "arm_02"])

    def test_multiple_changes_do_not_get_element_credit(self):
        case, req = self.case(as_of="2026-02-01")
        res = analyze_comparison(case, "ab_2", req)
        self.assertFalse(res["isolated"])
        self.assertIn("no single element gets credit", comparison_entry(res, req)["finding"])

    def test_comparison_after_cutoff_is_unavailable(self):
        case, req = self.case()
        self.assertFalse(analyze_comparison(case, "ab_2", req)["available"])

    def test_proposed_test_costs(self):
        req = request(question="A useful comparison requires at least $25 of media per arm plus a one-time $10 setup fee.")
        rules = parse_request(req)
        t = proposed_test(req, "ad_1", ["a", "b"], ["opening"], ["audience"], rules, rollout_total=150)
        self.assertEqual(t["estimated_cost_usd"], 60)
        self.assertEqual(t["available_for_test_usd"], 50)
        self.assertFalse(t["fits_budget"])
        self.assertIsNone(t["comparison_id"])
        self.assertIn("10%", t["decision_rule"])


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


class TestRealDataset(unittest.TestCase):
    """Integration tests on the kickoff dataset."""

    @classmethod
    def setUpClass(cls):
        cls.out = Path(tempfile.mkdtemp())
        subprocess.run([sys.executable, str(CODE / "main.py"), "--output", str(cls.out / "out.csv"),
                        "--traces", str(cls.out / "t.jsonl")], check=True, capture_output=True)
        subprocess.run([sys.executable, str(CODE / "main.py"), "--sample", "--output",
                        str(cls.out / "sample.csv"), "--traces", str(cls.out / "ts.jsonl")],
                       check=True, capture_output=True)

    def test_all_500_cases_once_with_valid_json(self):
        raw = (self.out / "out.csv").read_bytes()
        self.assertNotIn(b"\r\n", raw)
        rows = list(csv.DictReader(raw.decode("utf-8").splitlines(keepends=True)))
        ids = [r["case_id"] for r in rows]
        requests = read_csv(REPO / "dataset" / "marketing_requests.csv")
        budgets = {r["case_id"]: r["budget_usd"] for r in requests}
        expected = [r["case_id"] for r in requests]
        self.assertEqual(len(rows), 500)
        self.assertEqual(sorted(ids), sorted(expected))
        self.assertEqual(len(set(ids)), 500)
        self.assertEqual(list(rows[0].keys()), ["case_id", "allocations_json", "unallocated_budget_usd",
                                                "decision_metrics_json", "creative_recommendations_json",
                                                "comparisons_json", "evidence_refs_json", "rationale"])
        for r in rows:
            for col in r:
                if col.endswith("_json"):
                    val = json.loads(r[col])
                    self.assertIsInstance(val, list)
                    self.assertTrue(all(isinstance(x, dict) for x in val))
            total = sum(a["allocation_usd"] for a in json.loads(r["allocations_json"]))
            budget = budgets[r["case_id"]]
            self.assertAlmostEqual(total + float(r["unallocated_budget_usd"]), float(budget), places=2)

    def test_sample_allocations_match_worked_plans(self):
        exp = {r["case_id"]: r for r in read_csv(REPO / "dataset" / "sample_output.csv")}
        got = {r["case_id"]: r for r in read_csv(self.out / "sample.csv")}
        key = lambda r: sorted((a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"]))
                               for a in json.loads(r["allocations_json"]))
        mismatched = [c for c in exp if key(exp[c]) != key(got[c])]
        self.assertEqual(mismatched, [])

    def test_deterministic(self):
        # Two runs with different string-hash seeds must agree byte for byte, so no
        # set or dict ordering can leak into the output.
        runs = []
        for seed in ("1", "2"):
            path = self.out / f"again_{seed}.csv"
            subprocess.run([sys.executable, str(CODE / "main.py"), "--output", str(path), "--traces",
                            str(self.out / f"t_{seed}.jsonl")], check=True, capture_output=True,
                           env={**os.environ, "PYTHONHASHSEED": seed})
            runs.append(path.read_bytes())
        self.assertEqual(runs[0], runs[1])
        self.assertEqual(runs[0], (self.out / "out.csv").read_bytes())



class TestEvaluatorCatchesFaults(unittest.TestCase):
    """Mutation test: the evaluator must fail plans with injected defects."""

    def test_injected_faults_fail(self):
        tmp = Path(tempfile.mkdtemp())
        out, traces = tmp / "out.csv", tmp / "t.jsonl"
        subprocess.run([sys.executable, str(CODE / "main.py"), "--output", str(out), "--traces", str(traces)],
                       check=True, capture_output=True)
        rows = read_csv(out)
        by_id = {r["case_id"]: r for r in rows}
        # 1. Exceed a scope cap (case_49: scope_666 cap $150) without touching the budget line.
        r = by_id["case_49"]
        allocs = json.loads(r["allocations_json"])
        allocs[0]["allocation_usd"] = 160
        r["allocations_json"] = json.dumps(allocs)
        r["unallocated_budget_usd"] = "-10"
        # 2. Fund an ineligible scope (case_43 has ineligible scopes? use case_46's scope_1081).
        r = by_id["case_46"]
        r["allocations_json"] = json.dumps([{"ad_variant_id": "ad_58", "scope": {"scope_id": "scope_1081"},
                                             "allocation_usd": 135}])
        # 3. Wrong metric value.
        r = by_id["case_38"]
        dm = json.loads(r["decision_metrics_json"])
        dm[0]["primary"]["value"] = 0.5
        r["decision_metrics_json"] = json.dumps(dm)
        # 4. Budget does not reconcile.
        by_id["case_37"]["unallocated_budget_usd"] = "999"
        # 5. Cite a report published after the cutoff (case_59: outcome-report_1669 is dated after as_of).
        r = by_id["case_59"]
        refs = json.loads(r["evidence_refs_json"]) + [{"source_id": "outcome-report_1669", "detail": "x"}]
        r["evidence_refs_json"] = json.dumps(refs)
        with open(out, "w", newline="", encoding="utf-8") as handle:
            w = csv.DictWriter(handle, fieldnames=list(rows[0].keys()), lineterminator="\n")
            w.writeheader()
            w.writerows(rows)
        subprocess.run([sys.executable, str(CODE / "evaluation" / "main.py"), "--output", str(out),
                        "--traces", str(traces), "--report", str(tmp / "e.md"), "--json", str(tmp / "e.json")],
                       check=True, capture_output=True)
        res = json.loads((tmp / "e.json").read_text())["cases"]
        self.assertTrue(any(f.startswith("D3") for f in res["case_49"]["fail"]), res["case_49"])
        self.assertTrue(any(f.startswith("D2") for f in res["case_46"]["fail"]), res["case_46"])
        self.assertTrue(any(f.startswith("M2") for f in res["case_38"]["fail"]), res["case_38"])
        self.assertTrue(any(f.startswith("D1") for f in res["case_37"]["fail"]), res["case_37"])
        self.assertTrue(any(f.startswith("E2") for f in res["case_59"]["fail"]), res["case_59"])
        self.assertEqual(sum(v["verdict"] == "FAIL" for v in res.values()), 5)


if __name__ == "__main__":
    unittest.main()
