"""Evidence retrieval.

Loads every supplied SQLite table once (read-only, through tools.database),
indexes the rows by the join keys the challenge defines, and hands out a
per-request view (`CaseEvidence`) that only exposes what was visible at the
request's `as_of` cutoff.

Join keys used (from the problem statement):
  request.case_id      -> case_scopes.case_id
  case_scopes.scope_id -> delivery_report.scope_id
  delivery.ad_id       -> ads.ad_id           (ads.campaign_id must match)
  delivery.delivery_id -> outcome / secondary / ab_tests / video rows
  (scope_id, ad_id)    -> ad_limits
"""

import re
from collections import defaultdict
from pathlib import Path

from tools.database import Database

TABLES = {
    "ads": ("ads", "ads"),
    "scopes": ("scopes", "case_scopes"),
    "delivery": ("delivery", "delivery_report"),
    "outcomes": ("outcomes", "outcome_reports"),
    "secondary": ("secondary", "secondary_reports"),
    "limits": ("limits", "ad_limits"),
    "ab_tests": ("ab_tests", "ab_tests"),
    "video": ("video", "video_segment_metrics"),
}


def default_dataset_dir():
    return Path(__file__).resolve().parents[2] / "dataset"


def _group(rows, key):
    out = defaultdict(list)
    for row in rows:
        out[row[key]].append(row)
    return out


def load_briefs(dataset_dir):
    """Map campaign_id -> {path, title, text} from campaign_briefs/*.md."""
    briefs = {}
    for path in sorted((Path(dataset_dir) / "campaign_briefs").glob("*.md")):
        text = path.read_text(encoding="utf-8")
        match = re.search(r"Campaign ID\*\*\s*`(campaign_\d+)`", text)
        if not match:
            continue
        title = text.splitlines()[0].lstrip("# ").strip()
        briefs[match.group(1)] = {
            "path": f"campaign_briefs/{path.name}",
            "title": title,
            "text": text,
        }
    return briefs


class EvidenceStore:
    """All supplied records, indexed once and shared by every request."""

    def __init__(self, dataset_dir=None):
        self.dataset_dir = Path(dataset_dir) if dataset_dir else default_dataset_dir()
        with Database(self.dataset_dir) as db:
            self.data = {
                key: db.fetch_all(database, table)
                for key, (database, table) in TABLES.items()
            }
        self.ads = {row["ad_id"]: row for row in self.data["ads"]}
        self.scopes = {row["scope_id"]: row for row in self.data["scopes"]}
        self.deliveries = {row["delivery_id"]: row for row in self.data["delivery"]}
        self.scopes_by_case = _group(
            [r for r in self.data["scopes"] if r["case_id"]], "case_id")
        self.deliveries_by_scope = _group(self.data["delivery"], "scope_id")
        self.deliveries_by_ad = _group(self.data["delivery"], "ad_id")
        self.outcomes_by_delivery = _group(self.data["outcomes"], "delivery_id")
        self.secondary_by_delivery = _group(self.data["secondary"], "delivery_id")
        self.ab_by_delivery = _group(self.data["ab_tests"], "delivery_id")
        self.ab_by_comparison = _group(self.data["ab_tests"], "comparison_id")
        self.video_by_delivery = _group(self.data["video"], "delivery_id")
        self.limits_by_scope_ad = defaultdict(list)
        for row in self.data["limits"]:
            self.limits_by_scope_ad[(row["scope_id"], row["ad_id"])].append(row)
        self.briefs = load_briefs(self.dataset_dir)
        self.record_ids = self._all_record_ids()

    def _all_record_ids(self):
        ids = set(self.ads) | set(self.scopes) | set(self.deliveries)
        ids |= {r["report_id"] for r in self.data["outcomes"]}
        ids |= {r["report_id"] for r in self.data["secondary"]}
        ids |= {r["limit_id"] for r in self.data["limits"]}
        ids |= {r["comparison_id"] for r in self.data["ab_tests"]}
        ids |= {r["segment_report_id"] for r in self.data["video"]}
        ids |= set(self.briefs)
        return ids

    def for_request(self, request):
        return CaseEvidence(self, request)


class CaseEvidence:
    """The evidence for one request, filtered to its campaign and cutoff."""

    def __init__(self, store, request):
        self.store = store
        self.request = request
        self.case_id = request["case_id"]
        self.campaign_id = request["campaign_id"]
        self.cutoff = request["as_of"]
        self.brief = store.briefs.get(self.campaign_id)
        self.scopes = sorted(
            store.scopes_by_case.get(self.case_id, []),
            key=lambda s: s["scope_id"])
        self.eligible_scopes = [s for s in self.scopes if s["eligible"] == 1]
        self.retrieval_log = []  # (step, detail) pairs for the agent trace
        self.retrieval_log.append(
            ("case_scopes", f"{len(self.scopes)} scopes, "
             f"{len(self.eligible_scopes)} eligible"))

    # ----- ads and deliveries -------------------------------------------------
    def ad(self, ad_id):
        return self.store.ads.get(ad_id)

    def is_campaign_ad(self, ad_id):
        ad = self.ad(ad_id)
        return bool(ad and ad["campaign_id"] == self.campaign_id
                    and ad["ad_source"] == "campaign")

    def deliveries(self, scope_id):
        """Deliveries of this campaign's own ads in a scope, run by the cutoff."""
        return [
            d for d in self.store.deliveries_by_scope.get(scope_id, [])
            if self.is_campaign_ad(d["ad_id"]) and d["delivery_date"] <= self.cutoff
        ]

    def all_case_deliveries(self):
        out = []
        for scope in self.scopes:
            out.extend(self.deliveries(scope["scope_id"]))
        return out

    # ----- reports (all filtered to reported_on <= cutoff) -------------------
    def outcome_reports(self, delivery_id, event=None, stage=None):
        rows = [
            r for r in self.store.outcomes_by_delivery.get(delivery_id, [])
            if r["reported_on"] <= self.cutoff
            and (event is None or r["event"] == event)
            and (stage is None or r["stage"] == stage)
        ]
        return sorted(rows, key=lambda r: (r["reported_on"], r["report_id"]))

    def future_outcome_reports(self, delivery_id, event):
        return [
            r for r in self.store.outcomes_by_delivery.get(delivery_id, [])
            if r["reported_on"] > self.cutoff and r["event"] == event
        ]

    def secondary_reports(self, delivery_id, metric):
        rows = [
            r for r in self.store.secondary_by_delivery.get(delivery_id, [])
            if r["reported_on"] <= self.cutoff and r["metric"] == metric
        ]
        return sorted(rows, key=lambda r: (r["reported_on"], r["report_id"]))

    def video_segments(self, delivery_id):
        rows = [
            r for r in self.store.video_by_delivery.get(delivery_id, [])
            if r["reported_on"] <= self.cutoff
        ]
        return sorted(rows, key=lambda r: r["segment_start_ms"])

    # ----- limits ---------------------------------------------------------------
    def limit_history(self, scope_id, ad_id):
        return sorted(
            self.store.limits_by_scope_ad.get((scope_id, ad_id), []),
            key=lambda r: (r["effective_on"], r["reported_on"], r["limit_id"]))

    def current_limit(self, scope_id, ad_id):
        """Latest limit that was both published and in effect at the cutoff.

        A limit published before the cutoff but effective later ("next
        release") does not apply yet; a later signed limit supersedes an
        earlier provisional one.
        """
        usable = [
            r for r in self.limit_history(scope_id, ad_id)
            if r["effective_on"] <= self.cutoff and r["reported_on"] <= self.cutoff
        ]
        return usable[-1] if usable else None

    def ads_in_scope(self, scope_id):
        """Campaign ads that either delivered in the scope or carry a limit there."""
        ad_ids = {d["ad_id"] for d in self.deliveries(scope_id)}
        for (sid, ad_id) in self.store.limits_by_scope_ad:
            if sid == scope_id and self.is_campaign_ad(ad_id):
                ad_ids.add(ad_id)
        return sorted(ad_ids, key=_natural)

    # ----- comparisons ------------------------------------------------------------
    def comparisons(self):
        """Completed A/B comparisons whose deliveries ran in this case's scopes."""
        scope_ids = {s["scope_id"] for s in self.scopes}
        found = {}
        for scope_id in scope_ids:
            for d in self.store.deliveries_by_scope.get(scope_id, []):
                for row in self.store.ab_by_delivery.get(d["delivery_id"], []):
                    found[row["comparison_id"]] = True
        return sorted(found, key=_natural)

    def comparison_rows(self, comparison_id):
        return self.store.ab_by_comparison.get(comparison_id, [])

    # ----- peers --------------------------------------------------------------------
    def peer_ads(self):
        return [a for a in self.store.ads.values()
                if a["campaign_id"] == self.campaign_id and a["ad_source"] == "peer"]

    def delivery(self, delivery_id):
        return self.store.deliveries.get(delivery_id)

    def scope(self, scope_id):
        return self.store.scopes.get(scope_id)


def _natural(value):
    match = re.search(r"(\d+)$", value or "")
    return (re.sub(r"\d+$", "", value or ""), int(match.group(1)) if match else 0)


natural_key = _natural
