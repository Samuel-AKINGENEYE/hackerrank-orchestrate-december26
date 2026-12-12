"""Candidate construction and budget allocation.

A *candidate* is one campaign ad in one eligible scope of the case. For each
candidate we compute pooled historical metrics and list every reason it cannot
be funded. Only candidates with no blocking reason are funded.

Allocation (default, "fill the strongest rooms first"):
  1. Rank fundable candidates by the objective's efficiency score
     (outcomes per dollar for cost_per_outcome / max_confirmed_outcomes,
     net value per dollar for net_value).
  2. Walk the ranking and give each candidate
        min(budget left, scope room left, ad-limit room, shared-cap room).
  3. Whatever cannot be placed stays unallocated.

Allocation ("full-budget alternatives", used when the request says so):
  each candidate is a whole reservation at its price; project whole outcomes
  as floor(price * historical outcomes / historical spend); pick at most one,
  and only if its projected value is positive.
"""

import math
import re

from .metrics import pooled_metrics, primary_value, r2
from .request_parser import parse_limit_terms

STOPWORDS = {
    "and", "or", "the", "a", "an", "with", "of", "to", "for", "creative",
    "copy", "wording", "visual", "message", "still", "video", "image", "use",
}


def _stem(word):
    for suffix in ("ing", "ed", "es", "s", "e"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


def _tokens(text):
    text = (text or "").lower().replace("’", "'")
    return {_stem(w) for w in re.findall(r"[a-z0-9]+", text) if w not in STOPWORDS}


def _requirement_tokens(requirement):
    """Split a requirement into wanted and unwanted tokens ("with no checklist")."""
    wanted, unwanted = set(), set()
    negate = False
    for chunk in (requirement or "").lower().split():
        words = re.findall(r"[a-z0-9]+", chunk)
        if chunk.strip(",.") in ("no", "without", "not"):   # standalone negation only;
            negate = True                                    # "views-without-conversions" is a name
            continue
        for w in words:
            if w not in STOPWORDS:
                (unwanted if negate else wanted).add(_stem(w))
        negate = False
    return wanted, unwanted


def creative_match_scores(case, ad_ids, requirement):
    """Score how well each ad's media name and copy match a creative requirement.

    Media-name matches count double (the file name names the visual); a token the
    requirement negates ("no checklist") counts against the ad.
    """
    wanted, unwanted = _requirement_tokens(requirement)
    scores = {}
    for ad_id in ad_ids:
        ad = case.ad(ad_id) or {}
        media = _tokens(re.sub(r"-\d{6,}", "", (ad.get("media_path") or "").split("/")[-1]
                               .rsplit(".", 1)[0].replace("-", " ")))
        copy = _tokens(ad.get("ad_copy"))
        scores[ad_id] = (2 * len(wanted & media) + len(wanted & copy)
                         - 3 * len(unwanted & (media | copy)))
    return scores


class Candidate:
    def __init__(self, ad_id, scope, metrics):
        self.ad_id = ad_id
        self.scope = scope
        self.scope_id = scope["scope_id"]
        self.m = metrics
        self.value = None
        self.score = None
        self.primary_status = metrics["outcome_status"]
        self.unit_value = None
        self.limit = None
        self.limit_terms = {}
        self.cap = math.inf
        self.blocks = []
        self.allocation = 0.0
        self.projected_outcomes = None
        self.projected_value = None

    @property
    def fundable(self):
        return not self.blocks

    def key(self):
        return (self.ad_id, self.scope_id)


def unit_value_for(ad_id, request, rules, limit_terms):
    """Contribution per qualifying outcome, from the most specific signed source."""
    incentive = float(request["incentive_cost_usd"]) if request["incentive_cost_usd"] else 0.0
    if ad_id in rules.contribution_by_ad and (
            not rules.contribution_effective_on
            or rules.contribution_effective_on <= request["as_of"]):
        value = rules.contribution_by_ad[ad_id]
        if rules.contribution_includes_credits:
            incentive = 0.0
        return value, incentive, "request contribution terms"
    if "contribution" in limit_terms:
        return limit_terms["contribution"], incentive, "signed ad-limit finance terms"
    if request["outcome_value_usd"]:
        return float(request["outcome_value_usd"]), incentive, "request outcome value"
    return None, incentive, None


def build_candidates(case, request, rules):
    objective = request["objective"]
    candidates = []
    for scope in case.eligible_scopes:
        for ad_id in case.ads_in_scope(scope["scope_id"]):
            deliveries = [d for d in case.deliveries(scope["scope_id"]) if d["ad_id"] == ad_id]
            metrics = pooled_metrics(case, deliveries, request)
            c = Candidate(ad_id, scope, metrics)
            c.limit = case.current_limit(scope["scope_id"], ad_id)
            c.limit_terms = parse_limit_terms(c.limit["reason"]) if c.limit else {}
            unit, incentive, source = unit_value_for(ad_id, request, rules, c.limit_terms)
            c.unit_value, c.incentive, c.unit_source = unit, incentive, source
            if deliveries:
                value, score, override = primary_value(
                    objective, metrics["spend"], metrics["outcomes"], unit, incentive)
                c.value, c.score = value, score
                if override:
                    c.primary_status = override
            _apply_caps(c)
            _apply_blocks(c, case, request, rules)
            candidates.append(c)
    _apply_creative_requirement(candidates, case, rules)
    return candidates


def _apply_caps(c):
    scope_cap = c.scope["max_spend_usd"]
    caps = [math.inf if scope_cap is None else float(scope_cap)]
    if c.limit is not None:
        if c.limit["max_spend_usd"] is not None:
            caps.append(float(c.limit["max_spend_usd"]))
        cap_units = c.limit["remaining_capacity"]
        if cap_units is not None:
            # Fulfilment capacity in outcomes -> dollars at historical cost per outcome.
            m = c.m
            if cap_units == 0:
                caps.append(0.0)
            elif m["outcomes"]:
                caps.append(math.floor(cap_units * m["spend"] / m["outcomes"]))
    c.cap = min(caps)


CAPTION_ONLY = re.compile(r"caption-only|send no attached image or video|temporary text placement", re.I)
NEEDS_VIDEO = re.compile(r"Motion inventory resumes|video clearance|in the video itself|"
                         r"live talent placement|silent graphic cut|live postal booth", re.I)
NEEDS_IMAGE = re.compile(r"accepts exactly one image|stand-alone tile|single tile is allowed", re.I)


def clearance_conflicts(ad, reason, known_ctas):
    """Creative conflicts with a signed clearance that can be checked from the catalog.

    Only text-verifiable conditions are enforced: the CTA label named in the
    clearance and the media type (caption-only, video, single image). Visual
    details inside an image or video are reported to the client but not
    verified here (no frame-level inspection).
    """
    conflicts = []
    if not reason:
        return conflicts
    cta = (ad.get("cta") or "").strip().lower()
    named = []  # labels quoted as the clearance writes them, in a stable order
    for label in sorted(known_ctas, key=str.lower):
        hit = re.search(r"(?:uses |requires |Keep the [\w-]+ |with |Require |Use the same [\w-]+ offer and )("
                        + re.escape(label) + ")", reason, re.I)
        if hit and hit.group(1) not in named:
            named.append(hit.group(1))
    if named and cta not in {n.lower() for n in named}:
        conflicts.append(f"clearance requires the {named[0]} CTA but the ad uses "
                         f"{ad.get('cta') or 'no CTA label'}")
    lang = re.search(r"(?:signed off only the|requires the [\w ]*?in) (English|Telugu|Marathi|Spanish|Hindi) body copy",
                     reason)
    if lang:
        from .creatives import first_line_language
        have = first_line_language(ad.get("ad_copy"))
        if lang.group(1).lower() not in have.lower():
            conflicts.append(f"clearance requires {lang.group(1)} body copy but the ad opens in {have}")
    media = (ad.get("media_path") or "").lower()
    if CAPTION_ONLY.search(reason) and not re.search(r"Motion inventory resumes|replaces the caption-only", reason) and media:
        conflicts.append("clearance takes caption-only units but the ad carries an attachment")
    elif NEEDS_VIDEO.search(reason) and not re.search(r"Motion inventory is paused|switches to a graphic-only|outside this booking|returns at the later", reason) \
            and media and not media.endswith(".mp4"):
        conflicts.append("clearance needs a video unit but the ad is a still")
    elif NEEDS_IMAGE.search(reason) and media.endswith(".mp4"):
        conflicts.append("clearance accepts a single image but the ad is a video")
    return conflicts


def played_window_ms(case, deliveries):
    """Length of footage that actually played, from the recorded segment bounds."""
    ends = [seg["segment_end_ms"] for d in deliveries for seg in case.video_segments(d["delivery_id"])]
    return max(ends) if ends else None


def _apply_blocks(c, case, request, rules):
    m = c.m
    if c.limit is not None:
        known = sorted({(a.get("cta") or "").strip() for a in case.store.ads.values()
                        if a.get("cta")} | {"Request a demo", "Learn More", "Book Now", "Install Now"},
                       key=len, reverse=True)
        for conflict in clearance_conflicts(case.ad(c.ad_id) or {}, c.limit["reason"], known):
            c.blocks.append(f"{c.limit['limit_id']}: {conflict}")
        max_s = c.limit_terms.get("max_video_seconds")
        if max_s:
            played = played_window_ms(case, m["deliveries"])
            c.played_ms = played
            if played is not None and played > max_s * 1000:
                c.blocks.append(f"{c.limit['limit_id']}: footage that played ran {played / 1000:.1f}s, "
                                f"longer than the {max_s}-second slot")
    scope_cap = c.scope["max_spend_usd"]
    if scope_cap is not None and float(scope_cap) == 0:
        c.blocks.append("scope spend cap is $0")
    if c.limit is not None and c.cap == 0:
        c.blocks.append(f"ad limit {c.limit['limit_id']} allows $0")
    if not m["deliveries"]:
        c.blocks.append("no delivery of this ad in this scope by the cutoff")
        return
    if c.primary_status == "pending":
        c.blocks.append("qualifying outcome count is pending at the cutoff")
    elif c.primary_status == "unavailable":
        if m["outcomes"] == 0:
            c.blocks.append("measured zero qualifying outcomes")
        else:
            c.blocks.append("no usable qualifying outcome report at the cutoff")
    elif m["outcomes"] == 0:
        c.blocks.append("measured zero qualifying outcomes")
    if m["secondary_status"] != "confirmed":
        c.blocks.append(f"secondary metric is {m['secondary_status']} at the cutoff")
    elif m["meets_limit"] is False:
        c.blocks.append(
            f"secondary {r2(m['rate'])}% fails {request['secondary_operator']} "
            f"{request['secondary_limit_pct']}%")
    if rules.min_outcomes and m["outcomes"] is not None and m["outcomes"] < rules.min_outcomes:
        c.blocks.append(f"only {m['outcomes']} confirmed outcomes; request requires "
                        f"{rules.min_outcomes}")
    if request["objective"] == "net_value":
        if c.unit_value is None:
            c.blocks.append("no contribution value per outcome is available")
        elif c.value is not None and c.value <= 0 and not rules.full_budget_alternatives:
            c.blocks.append("historical net value is not positive")
    for region in rules.closed_regions:
        if region.lower() in (c.scope["region"] or "").lower():
            c.blocks.append(f"{region} is closed for this buy")


def _apply_creative_requirement(candidates, case, rules):
    if not rules.creative_requirement:
        return
    ad_ids = sorted({c.ad_id for c in candidates})
    scores = creative_match_scores(case, ad_ids, rules.creative_requirement)
    best = max(scores.values()) if scores else 0
    for c in candidates:
        c.creative_score = scores.get(c.ad_id, 0)
        if best == 0 or scores.get(c.ad_id, 0) < best:
            c.blocks.append(
                f"creative does not match the placement requirement "
                f"'{rules.creative_requirement}'")


def _shared_cap(rules, request):
    """The latest shared cap that is effective at the cutoff, if any."""
    usable = [s for s in rules.shared_caps if s["effective_on"] <= request["as_of"]]
    return sorted(usable, key=lambda s: s["effective_on"])[-1] if usable else None


def allocate(candidates, request, rules):
    budget = float(request["budget_usd"] or 0)
    if rules.full_budget_alternatives:
        return _allocate_full_budget(candidates, request, budget)
    shared = _shared_cap(rules, request)
    shared_left = shared["amount"] if shared else None
    scope_left = {}
    for c in candidates:
        cap = c.scope["max_spend_usd"]
        scope_left[c.scope_id] = math.inf if cap is None else float(cap)
    left = budget
    ranked = sorted((c for c in candidates if c.fundable),
                    key=lambda c: (-(c.score or 0), -(c.m["outcomes"] or 0), c.ad_id, c.scope_id))
    for c in ranked:
        room = min(left, scope_left[c.scope_id], c.cap)
        if shared and c.ad_id in shared["ads"]:
            room = min(room, shared_left)
        if c.limit_terms.get("indivisible"):
            price = float(c.limit["max_spend_usd"])
            room = price if room >= price else 0.0
        room = math.floor(room * 100 + 1e-9) / 100.0
        if room <= 0:
            continue
        c.allocation = room
        left -= room
        scope_left[c.scope_id] -= room
        if shared and c.ad_id in shared["ads"]:
            shared_left -= room
    return {"budget": budget, "unallocated": round(left, 2), "ranked": ranked,
            "shared_cap": shared, "mode": "greedy"}


def _allocate_full_budget(candidates, request, budget):
    best = None
    for c in candidates:
        if not c.m["deliveries"] or not c.m["spend"] or c.m["outcomes"] is None:
            continue
        price = budget
        if c.limit and c.limit["max_spend_usd"] is not None:
            price = min(price, float(c.limit["max_spend_usd"])) if c.limit_terms.get(
                "indivisible") is None else float(c.limit["max_spend_usd"])
        c.reservation_price = price
        c.projected_outcomes = math.floor(price * c.m["outcomes"] / c.m["spend"] + 1e-9)
        if request["objective"] == "net_value" and c.unit_value is not None:
            c.projected_value = round(
                c.projected_outcomes * (c.unit_value - (c.incentive or 0.0)) - price, 2)
            if c.projected_value <= 0 and "projected net value is not positive" not in c.blocks:
                c.blocks.append("projected net value is not positive")
        else:
            c.projected_value = c.projected_outcomes
        if price > c.cap or price > budget:
            c.blocks.append("reservation price exceeds the available cap or budget")
        if c.fundable and (best is None or c.projected_value > best.projected_value or (
                c.projected_value == best.projected_value and price < best.reservation_price)):
            best = c
    if best:
        best.allocation = best.reservation_price
    ranked = sorted((c for c in candidates if c.fundable),
                    key=lambda c: -(c.projected_value or 0))
    spent = best.allocation if best else 0.0
    return {"budget": budget, "unallocated": round(budget - spent, 2), "ranked": ranked,
            "shared_cap": None, "mode": "full_budget_alternatives"}
