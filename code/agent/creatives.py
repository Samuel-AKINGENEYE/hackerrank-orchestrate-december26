"""Creative evidence.

The agent cites only what the records say: ad copy, CTA label, the media file
name in the catalog, A/B change descriptions, signed placement notes, and video
segment metrics. It does not claim to have watched a video or looked at an
image; when a recommendation needs a visual detail, the reference is the
timestamp range or the catalog field, and the brief tells the client what to
shoot rather than describing pixels we have not inspected.

Video segments: engagement = CTA clicks per 100 playbacks at the segment
start. Timestamps are measured from the start of the linked original video.
Segment engagement chooses *what to test*; qualifying outcomes decide funding.
"""

import re

from .metrics import r2


SPANISH_HINTS = re.compile(r"\b(el|la|los|las|tu|para|con|pago|enlace|prueba|de la|en modo)\b|[ñ¿¡áéíóú]", re.I)


def copy_language(text):
    """Best-effort language of ad copy from its script (no model involved)."""
    text = text or ""
    if re.search(r"[\u0C00-\u0C7F]", text):
        return "Telugu"
    if re.search(r"[\u0900-\u097F]", text):
        return "Marathi/Hindi (Devanagari)"
    if len(SPANISH_HINTS.findall(text)) >= 2:
        return "Spanish"
    return "English" if re.search(r"[A-Za-z]", text) else "unknown"


def first_line_language(text):
    return copy_language((text or "").strip().splitlines()[0] if (text or "").strip() else "")


def ts(ms):
    seconds = int(ms // 1000)
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def ts_range(seg):
    return f"{ts(seg['segment_start_ms'])}–{ts(seg['segment_end_ms'])}"


def segment_table(case, delivery_id):
    rows = []
    for seg in case.video_segments(delivery_id):
        start = seg["playbacks_at_start"]
        rate = (seg["cta_clicks"] / start * 100.0) if (start and seg["cta_clicks"] is not None) else None
        retention = (seg["playbacks_at_end"] / start * 100.0) if start else None
        rows.append({**seg, "cta_per_100": rate, "retention_pct": retention})
    return rows


def best_video_opening(case, deliveries):
    """Find a later segment that out-engages the opening segment.

    Returns None when there is no segment data, or when the opening is already
    the most engaging segment.
    """
    for d in deliveries:
        table = segment_table(case, d["delivery_id"])
        if len(table) < 2:
            continue
        opening = table[0]
        scored = [s for s in table[1:] if s["cta_per_100"] is not None]
        if not scored or opening["cta_per_100"] is None:
            continue
        best = max(scored, key=lambda s: s["cta_per_100"])
        # Require a material lift (>= 1.5x and at least 5 CTA clicks) before
        # recommending a re-cut; tiny differences are noise.
        if best["cta_per_100"] < 1.5 * opening["cta_per_100"] or (best["cta_clicks"] or 0) < 5:
            continue
        return {"delivery_id": d["delivery_id"], "ad_id": d["ad_id"],
                "opening": opening, "best": best, "table": table}
    return None


def video_recommendation(finding):
    best, opening = finding["best"], finding["opening"]
    return {
        "ad_variant_id": finding["ad_id"],
        "element": "video opening",
        "reference": ts_range(best),
        "proposed_change": (
            f"Cut a version that opens with the {ts_range(best)} segment of the original video, "
            f"then continues with the current opening; keep the copy, CTA and offer unchanged."),
        "reason": (
            f"In {finding['delivery_id']}, the {ts_range(best)} segment drew "
            f"{best['cta_clicks']} CTA clicks from {best['playbacks_at_start']} playbacks at its start "
            f"({r2(best['cta_per_100'])} per 100) versus {opening['cta_clicks']} from "
            f"{opening['playbacks_at_start']} ({r2(opening['cta_per_100'])} per 100) in the "
            f"{ts_range(opening)} opening. Segment engagement picks the test; qualifying outcomes "
            f"must decide whether to fund the new cut."),
        "source_id": best["segment_report_id"],
    }


def first_sentence(copy):
    copy = (copy or "").strip()
    line = copy.splitlines()[0] if copy else ""
    for sep in [". ", "? ", "! "]:
        if sep in line:
            return line.split(sep)[0] + sep.strip()
    return line


def copy_keep_recommendation(ad, reason, source_id):
    return {
        "ad_variant_id": ad["ad_id"],
        "element": "opening line of the ad copy",
        "reference": first_sentence(ad.get("ad_copy")),
        "proposed_change": "Keep this opening line in the funded version.",
        "reason": reason,
        "source_id": source_id,
    }


def copy_test_recommendation(ad, element, change, reason):
    return {
        "ad_variant_id": ad["ad_id"],
        "element": element,
        "reference": first_sentence(ad.get("ad_copy")),
        "proposed_change": change,
        "reason": reason,
        "source_id": ad["ad_id"],
    }
