"""Plan one request end to end and record what the agent did (the trace)."""

import re

from .allocation import allocate, build_candidates
from .comparisons import (analyze_comparison, comparison_entry, limit_phrase, slot_options,
                          metric_phrase, proposed_test, test_timing)
from .creatives import (best_video_opening, copy_keep_recommendation,
                        copy_test_recommendation, first_sentence, ts_range,
                        video_recommendation)
from .evidence import natural_key
from .metrics import outcome_snapshot, pooled_metrics, primary_unit, r2
from .request_parser import TestPricing, parse_limit_terms, parse_request


CREATIVE_CLEARANCE = re.compile(
    r"must|requires?|needs|only cleared|readable|excluded|Keep (?:the|its|both)|"
    r"Show |Use the (?:silent|same)|artwork|render|cut\b|footage|single tile|swipe", re.I)


def num(v):
    """Compact JSON number: 55.0 -> 55, 3.3333 -> 3.33."""
    if v is None:
        return None
    v = round(float(v), 2)
    return int(v) if v == int(v) else v


def money(v):
    v = num(v)
    return "n/a" if v is None else (f"${v:,}" if isinstance(v, int) else f"${v:,.2f}")


def place(scope):
    return scope.get("region") or scope.get("country")


class Planner:
    def __init__(self, store):
        self.store = store
        self.peer_brands = sorted({a["brand"] for a in store.ads.values()
                                   if a["ad_source"] == "peer"})

    # ------------------------------------------------------------------
    def plan(self, request):
        case = self.store.for_request(request)
        rules = parse_request(request, self.peer_brands)
        trace = {"case_id": request["case_id"], "campaign_id": request["campaign_id"],
                 "as_of": request["as_of"], "objective": request["objective"],
                 "steps": []}
        step = lambda name, **kw: trace["steps"].append({"step": name, **kw})
        step("parse_request", rules={k: v for k, v in vars(rules).items()
                                     if v not in (None, [], {}, False)
                                     and k != "test_pricing"},
             test_pricing=vars(rules.test_pricing) if rules.test_pricing else None)
        step("retrieve_brief", source=case.brief["path"] if case.brief else None)
        step("retrieve_scopes", scopes=[
            {"scope_id": s["scope_id"], "eligible": s["eligible"], "cap": s["max_spend_usd"],
             "region": s["region"], "audience": s["audience"], "os": s["os"],
             "device": s["device"], "age_band": s["age_band"], "language": s["language"]}
            for s in case.scopes])

        candidates = build_candidates(case, request, rules)
        alloc = allocate(candidates, request, rules)
        step("score_candidates", candidates=[{
            "ad_id": c.ad_id, "scope_id": c.scope_id,
            "deliveries": [d["delivery_id"] for d in c.m["deliveries"]],
            "spend": num(c.m["spend"]), "outcomes": c.m["outcomes"],
            "outcome_status": c.m["outcome_status"], "primary_value": num(c.value),
            "secondary_pct": num(c.m["rate"]), "secondary_status": c.m["secondary_status"],
            "meets_limit": c.m["meets_limit"], "cap": None if c.cap == float("inf") else num(c.cap),
            "limit_id": c.limit["limit_id"] if c.limit else None,
            "blocks": c.blocks} for c in candidates])
        step("allocate", mode=alloc["mode"], allocations=[
            {"ad_id": c.ad_id, "scope_id": c.scope_id, "usd": num(c.allocation)}
            for c in candidates if c.allocation > 0], unallocated=num(alloc["unallocated"]),
            shared_cap=alloc["shared_cap"])

        funded = [c for c in alloc["ranked"] if c.allocation > 0]
        rollout_total = sum(c.allocation for c in funded)

        ctx = {"case": case, "request": request, "rules": rules, "candidates": candidates,
               "funded": funded, "alloc": alloc, "rollout_total": rollout_total,
               "refs": [], "notes": [], "step": step}
        comparisons = self._comparisons(ctx)
        creative = self._creative(ctx, comparisons)
        tests = self._proposed_tests(ctx, comparisons, creative)
        self._peer_and_reference(ctx)
        if ctx.get("peer_idea"):
            creative.append(ctx["peer_idea"])

        row = {
            "case_id": request["case_id"],
            "allocations_json": [
                {"ad_variant_id": c.ad_id, "scope": {"scope_id": c.scope_id},
                 "allocation_usd": num(c.allocation)}
                for c in funded],
            "unallocated_budget_usd": num(alloc["unallocated"]),
            "decision_metrics_json": self._decision_metrics(ctx),
            "creative_recommendations_json": creative,
            "comparisons_json": [c["entry"] for c in comparisons] + tests,
            "evidence_refs_json": self._evidence_refs(ctx, comparisons, creative),
            "rationale": self._rationale(ctx, comparisons, tests),
        }
        step("emit_plan", allocations=len(row["allocations_json"]),
             comparisons=len(row["comparisons_json"]), creative=len(creative),
             evidence_refs=len(row["evidence_refs_json"]))
        return row, trace

    # ------------------------------------------------------------------
    def _decision_metrics(self, ctx):
        request = ctx["request"]
        objective = request["objective"]
        out = []
        for c in sorted(ctx["candidates"], key=lambda c: (natural_key(c.scope_id), natural_key(c.ad_id))):
            if not c.m["deliveries"]:
                continue
            m = c.m
            primary_status = c.primary_status
            entry = {
                "ad_variant_id": c.ad_id,
                "scope": {"scope_id": c.scope_id},
                "spend_usd": num(m["spend"]),
                "qualifying_outcomes": m["outcomes"],
                "primary": {"name": objective, "value": num(c.value),
                            "unit": primary_unit(objective), "status": primary_status},
                "secondary": {
                    "name": request["secondary_metric"], "value": num(m["rate"]),
                    "unit": "percent", "numerator": m["numerator"],
                    "denominator": m["denominator"], "status": m["secondary_status"],
                    "operator": request["secondary_operator"],
                    "limit": num(float(request["secondary_limit_pct"])),
                    "meets_limit": m["meets_limit"]},
                "funded_usd": num(c.allocation),
                "decision": "fund" if c.allocation > 0 else (
                    "eligible but not needed" if c.fundable else "; ".join(c.blocks)),
            }
            if objective == "net_value" and c.unit_value is not None:
                entry["primary"]["unit_value_usd"] = num(c.unit_value)
                if c.incentive:
                    entry["primary"]["incentive_per_outcome_usd"] = num(c.incentive)
            if c.projected_outcomes is not None:
                entry["projection"] = {
                    "reservation_price_usd": num(getattr(c, "reservation_price", None)),
                    "projected_whole_outcomes": c.projected_outcomes,
                    "projected_value": num(c.projected_value),
                    "status": "projected"}
            out.append(entry)
        return out

    # ------------------------------------------------------------------
    def _comparisons(self, ctx):
        case, request = ctx["case"], ctx["request"]
        results = []
        for cid in case.comparisons():
            res = analyze_comparison(case, cid, request)
            if not res["available"]:
                ctx["notes"].append(
                    f"{cid} is reported on {res['reported_on']}, after the {case.cutoff} cutoff, "
                    f"so it is not used.")
                ctx["step"]("skip_comparison", comparison_id=cid, reason="reported after cutoff")
                continue
            res["entry"] = comparison_entry(res, request)
            ctx["step"]("analyze_comparison", comparison_id=cid, varied=res["varied"],
                        isolated=res["isolated"], arms=res["entry"]["arm_results"])
            results.append(res)
        return results

    # ------------------------------------------------------------------
    def _focus_ad(self, ctx):
        if ctx["funded"]:
            return ctx["funded"][0]
        scored = [c for c in ctx["candidates"] if c.m["deliveries"] and c.score is not None]
        if scored:
            return max(scored, key=lambda c: (c.m["meets_limit"] is True, c.score))
        return None

    def _creative(self, ctx, comparisons):
        case, rules, request = ctx["case"], ctx["rules"], ctx["request"]
        recs = []
        # 1. Video segments for funded ads (or the focus ad).
        pool = ctx["funded"] or ([self._focus_ad(ctx)] if self._focus_ad(ctx) else [])
        seen = set()
        for c in pool:
            if c.ad_id in seen:
                continue
            seen.add(c.ad_id)
            finding = best_video_opening(case, c.m["deliveries"])
            if finding:
                recs.append(video_recommendation(finding))
                ctx["video_finding"] = finding
                break
        if "video_finding" not in ctx and rules.wants_creative:
            for c in ctx["candidates"]:
                finding = best_video_opening(case, c.m["deliveries"])
                if finding:
                    recs.append(video_recommendation(finding))
                    ctx["video_finding"] = finding
                    break
        # 2. Completed comparison: keep an isolated edit only if the treatment won on settled data.
        for res in comparisons:
            v = res.get("verdict") or {}
            arm = res["arms"].get(v.get("treatment"))
            if v.get("edit_supported") and res["isolated"] and arm and arm["ads"]:
                ad = case.ad(arm["ads"][0])
                recs.append(copy_keep_recommendation(
                    ad, f"{res['comparison_id']} isolated {res['varied'][0]}; the treatment won on settled "
                        f"primary and secondary results.", res["comparison_id"]))
        # 3. Signed placement clearances that constrain the creative of a funded ad.
        for c in ctx["funded"]:
            reason = c.limit["reason"] if c.limit else ""
            if c.limit and CREATIVE_CLEARANCE.search(reason) and not re.search(
                    r"Contribution is|indivisible", reason):
                recs.append({
                    "ad_variant_id": c.ad_id,
                    "element": "creative required by the signed placement clearance",
                    "reference": reason,
                    "proposed_change": "Ship only a render that meets this clearance; anything else "
                                       "cannot use the booking.",
                    "reason": f"{c.limit['limit_id']} is the clearance in effect on {case.cutoff} "
                              f"for {c.ad_id} in {c.scope_id}.",
                    "source_id": c.limit["limit_id"]})
        # 4. Placement creative requirement: say what must stay visible.
        if rules.creative_requirement:
            matched = [c for c in ctx["funded"]] or [
                c for c in ctx["candidates"] if "creative does not match" not in " ".join(c.blocks)]
            if matched:
                ad = case.ad(matched[0].ad_id)
                media = (ad.get("media_path") or "").split("/")[-1]
                recs.append({
                    "ad_variant_id": ad["ad_id"],
                    "element": "approved creative for the placement review",
                    "reference": f"{media}; copy: “{first_sentence(ad.get('ad_copy'))}”; CTA: {ad.get('cta')}",
                    "proposed_change": (
                        f"Ship {ad['ad_id']} unchanged so the '{rules.creative_requirement}' "
                        f"creative, its opening copy line and the {ad.get('cta')} CTA stay visible."),
                    "reason": "The placement review approves only this creative; it also has "
                              "the qualifying results used for funding.",
                    "source_id": ad["ad_id"]})
        return recs

    # ------------------------------------------------------------------
    def _proposed_tests(self, ctx, comparisons, creative):
        case, rules, request = ctx["case"], ctx["rules"], ctx["request"]
        if not (rules.wants_test or rules.test_pricing or rules.draft_question
                or rules.conditional_test):
            return []
        focus = self._focus_ad(ctx)
        base_ad = focus.ad_id if focus else None
        if rules.conditional_test:
            target = rules.conditional_test["ad_id"]
            zero = False
            for c in ctx["candidates"]:
                if c.ad_id == target and c.m["outcome_status"] == "confirmed" and c.m["outcomes"] == 0:
                    zero = True
            ctx["step"]("conditional_test", ad_id=target, condition=rules.conditional_test["condition"],
                        satisfied=zero)
            if not zero:
                ctx["notes"].append(
                    f"No follow-up test for {target}: its current cohort does not have a settled count of zero.")
                return []
            ctx["notes"].insert(0, f"{target}'s current cohort settled at zero qualifying outcomes, so the account "
                                   f"note's condition is met and a follow-up creative test for {target} is proposed; "
                                   f"{target} gets no rollout money until a variant proves itself.")
            base_ad = target
        scope = focus.scope if focus else (case.eligible_scopes[0] if case.eligible_scopes else None)
        audience = f"{place(scope)} {scope['audience']}" if scope else "eligible audience"
        held = [f"{audience} (randomized split)", f"{scope['platform']} {scope['channel']}" if scope else "placement",
                "offer", "CTA label", "delivery dates", "spend per arm"]
        pricing, timing = None, None
        for c in ctx["candidates"]:
            for lim in case.limit_history(c.scope_id, c.ad_id):
                if lim["reported_on"] > case.cutoff:
                    continue
                terms = parse_limit_terms(lim["reason"])
                if "per_arm_usd" in terms and pricing is None and not rules.test_pricing:
                    pricing = TestPricing(terms["per_arm_usd"], terms.get("one_time_fee_usd", 0.0),
                                          source=lim["limit_id"])
                t = test_timing(lim["reason"], request, rules)
                if t:
                    timing = {**t, "timing_source": lim["limit_id"]}
        video = ctx.get("video_finding")
        if rules.draft_question:
            ctx["notes"].insert(0, "The draft creative test is awaiting approval and has no results, so it does not "
                                   "change today's rollout; it only plans what to learn next.")
            arms = [f"{base_ad} as served", f"{base_ad} edited to answer: {rules.draft_question}"]
            varied = [f"the single creative element in the draft question: {rules.draft_question}"]
            held = held + ["copy outside the edited element", "media outside the edited element"]
        elif video and (not base_ad or video["ad_id"] == base_ad or not focus):
            base_ad = video["ad_id"]
            arms = [f"{base_ad} current opening ({ts_range(video['opening'])})",
                    f"{base_ad} opening with the {ts_range(video['best'])} segment"]
            varied = ["video opening scene"]
            held = held + ["copy", "remaining footage"]
        else:
            non_isolated = [r for r in comparisons if not r["isolated"] and len(r["varied"]) > 1]
            if non_isolated:
                res = non_isolated[0]
                element = res["varied"][0]
                arms = [f"{base_ad} as served", f"{base_ad} changing only {element}"]
                varied = [element]
                held = held + [v for v in res["varied"][1:]]
            else:
                arms = [f"{base_ad} current opening line", f"{base_ad} with a new opening line naming the qualifying step"]
                varied = ["opening line of the ad copy"]
                held = held + ["media asset", "rest of the copy"]
        entry = proposed_test(request, base_ad, arms, varied, held, rules,
                              ctx["rollout_total"], pricing=pricing, timing=timing)
        # Mutually exclusive slot quotes (e.g. Standard vs Accelerated) in a signed note.
        available = round(float(request["budget_usd"] or 0) - ctx["rollout_total"], 2)
        for c in ctx["candidates"]:
            lim = c.limit
            options = slot_options(lim["reason"], request, rules, available) if lim else []
            if options:
                viable = [o for o in options if o["sample_available"] and o["fits_deadline"] and o["fits_budget"]]
                chosen = max(viable, key=lambda o: o["sample_per_arm"]) if viable else None
                entry["slot_options"] = options
                entry["slot_source"] = lim["limit_id"]
                pick = chosen or min(options, key=lambda o: o["estimated_cost_usd"])
                entry.update({
                    "estimated_cost_usd": pick["estimated_cost_usd"],
                    "available_for_test_usd": available,
                    "fits_budget": pick["fits_budget"],
                    "fits_deadline": bool(chosen),
                    "expected_result_date": pick["expected_result_date"],
                    "result_needed_by": pick["result_needed_by"],
                    "chosen_slot": chosen["slot"] if chosen else None,
                })
                why = "; ".join(
                    f"{o['slot']}: ${num(o['estimated_cost_usd'])}, {o['sample_per_arm']} per arm needed vs "
                    f"{o['approved_per_arm']} approved, result {o['expected_result_date']}"
                    for o in options)
                ctx["notes"].insert(0,
                    (f"Run the {chosen['slot']} slot (larger feasible sample). " if chosen else
                     "No quoted test slot can produce a valid result in time, so the test should not run now. ")
                    + f"Slot check: {why}; result needed by {pick['result_needed_by']}.")
                break
        if base_ad and not any(r.get("ad_variant_id") == base_ad and r["element"] != "video opening"
                               for r in creative) and not video:
            ad = case.ad(base_ad)
            if ad:
                creative.append(copy_test_recommendation(
                    ad, varied[0],
                    f"Test: {arms[1]}. Keep everything listed as held fixed in the proposed comparison.",
                    "Proposed to resolve the open creative question; it is a plan, not evidence."))
        ctx["step"]("propose_test", entry=entry)
        return [entry]

    # ------------------------------------------------------------------
    def _peer_and_reference(self, ctx):
        case, rules, request = ctx["case"], ctx["rules"], ctx["request"]
        if rules.reference_delivery:
            d = case.delivery(rules.reference_delivery)
            if d:
                scope = case.scope(d["scope_id"])
                reports = case.outcome_reports(d["delivery_id"])
                events = sorted({r["event"] for r in reports})
                usable = (scope and scope["case_id"] == case.case_id and scope["eligible"] == 1
                          and request["success_event"] in events)
                why = []
                if not scope or scope["case_id"] != case.case_id:
                    why.append("it is outside this case's scopes")
                elif scope["eligible"] != 1:
                    why.append(f"its scope {scope['scope_id']} is not eligible for this booking")
                if request["success_event"] not in events:
                    why.append(f"it reports {', '.join(events) or 'no outcome'} rather than "
                               f"{request['success_event']}")
                ctx["notes"].append(
                    f"Reference extract {d['delivery_id']} ({d['ad_id']}, {money(d['spend_usd'])} spend) "
                    + ("is a usable benchmark." if usable else "is not a usable benchmark: "
                       + " and ".join(why) + "."))
                ctx["refs"].append({"source_id": d["delivery_id"],
                                    "detail": "Reference extract named in the request; "
                                              + ("usable." if usable else "; ".join(why) + ".")})
                for r in reports:
                    ctx["refs"].append({"source_id": r["report_id"],
                                        "detail": f"Reference extract reports {r['event']} = {r['count']}"
                                                  + (f" ({r['measurement_definition']})" if r["measurement_definition"] else "")})
                ctx["step"]("check_reference_extract", delivery_id=d["delivery_id"], usable=usable, why=why)
        if rules.peer_brand:
            peers = [a for a in case.peer_ads() if a["brand"] == rules.peer_brand]
            for ad in peers:
                ds = self.store.deliveries_by_ad.get(ad["ad_id"], [])
                events = set()
                for d in ds:
                    for r in case.outcome_reports(d["delivery_id"], stage="outcome"):
                        events.add(r["event"])
                        ctx["refs"].append({"source_id": r["report_id"],
                                            "detail": f"Peer {rules.peer_brand} {r['event']} = {r['count']}; "
                                                      f"{r['measurement_definition'] or 'no definition'}"})
                comparable = request["success_event"] in events
                ctx["notes"].append(
                    f"Peer {rules.peer_brand} ad {ad['ad_id']} is inspiration only: it measures "
                    f"{', '.join(sorted(events)) or 'no outcome'} for a different advertiser"
                    + ("" if comparable else f", not {request['success_event']}")
                    + ", so it cannot set a fair benchmark for this client.")
                ctx["refs"].append({"source_id": ad["ad_id"],
                                    "detail": f"Peer {rules.peer_brand} creative: “{first_sentence(ad['ad_copy'])}” CTA {ad['cta']}"})
                base = ctx["funded"][0].ad_id if ctx["funded"] else None
                if not ctx.get("peer_idea") and ad.get("ad_copy"):
                    ctx["peer_idea"] = {
                        "ad_variant_id": base,
                        "element": "idea borrowed from peer creative (inspiration, not evidence)",
                        "reference": f"{ad['ad_id']} ({rules.peer_brand}): “{first_sentence(ad['ad_copy'])}”; CTA {ad['cta']}",
                        "proposed_change": (f"Test one line in {base or 'a new client ad'} that borrows the peer's angle "
                                            f"(“{first_sentence(ad['ad_copy'])}”) in the client's own offer and voice; keep "
                                            f"the client's audience, offer and CTA fixed."),
                        "reason": "Peer results use a different advertiser and outcome definition, so they inspire the "
                                  "idea but cannot set the target; the client's qualifying outcomes decide funding.",
                        "source_id": ad["ad_id"]}
                ctx["step"]("check_peer", ad_id=ad["ad_id"], events=sorted(events), comparable=comparable)

    # ------------------------------------------------------------------
    def _evidence_refs(self, ctx, comparisons, creative):
        case, request = ctx["case"], ctx["request"]
        refs = [{"source_id": request["case_id"],
                 "detail": f"{request['objective']} on {request['success_event']}; budget "
                           f"{money(float(request['budget_usd'] or 0))}; {request['secondary_metric']} "
                           f"{request['secondary_operator']} {request['secondary_limit_pct']}%; cutoff {case.cutoff}."}]
        if case.brief:
            refs.append({"source_id": request["campaign_id"],
                         "detail": f"Campaign brief {case.brief['path']}: {case.brief['title']}"})
        for s in case.scopes:
            cap = s["max_spend_usd"]
            refs.append({"source_id": s["scope_id"],
                         "detail": f"{'Eligible' if s['eligible'] else 'Ineligible'} {place(s)} "
                                   f"{s['audience']} on {s['channel']} ({s['device']}/{s['os']}, {s['age_band']})"
                                   + (f"; spend cap {money(cap)}" if s["eligible"] and cap is not None
                                      else "; no scope cap recorded" if s["eligible"] else "")})
        for c in sorted(ctx["candidates"], key=lambda c: (natural_key(c.scope_id), natural_key(c.ad_id))):
            for d, o, sec in zip(c.m["deliveries"], c.m["outcome_snapshots"], c.m["secondary_snapshots"]):
                if c.allocation > 0:
                    refs.append({"source_id": d["delivery_id"],
                                 "detail": f"{c.ad_id} ran in {place(c.scope)} on {d['delivery_date']}: "
                                           f"{money(d['spend_usd'])} spend, {d['impressions']:,} impressions, {d['clicks']:,} clicks."})
                if o["report"]:
                    r = o["report"]
                    refs.append({"source_id": r["report_id"],
                                 "detail": f"{c.ad_id} in {place(c.scope)}: {request['success_event']} = "
                                           + (f"{r['count']}" if r["count"] is not None else f"pending until {r['settles_on']}")
                                           + f" (reported {r['reported_on']})"})
                for skipped in o.get("skipped", []):
                    refs.append({"source_id": skipped["report_id"],
                                 "detail": f"Not used: {skipped['measurement_definition']}"})
                if sec["report"]:
                    r = sec["report"]
                    refs.append({"source_id": r["report_id"],
                                 "detail": f"{request['secondary_metric']} "
                                           + (f"{r['numerator']} of {r['denominator']} over {r['window_days']} days"
                                              if r["numerator"] is not None else
                                              f"pending; expected {r['settles_on']}")})
            if c.limit:
                refs.append({"source_id": c.limit["limit_id"],
                             "detail": f"Current limit for {c.ad_id} in {c.scope_id}: "
                                       f"max {money(c.limit['max_spend_usd'])}"
                                       + (f", capacity {c.limit['remaining_capacity']}" if c.limit["remaining_capacity"] is not None else "")
                                       + f" (effective {c.limit['effective_on']}). {c.limit['reason'][:160]}"})
            for lim in case.limit_history(c.scope_id, c.ad_id):
                if c.limit and lim["limit_id"] == c.limit["limit_id"]:
                    continue
                if lim["reported_on"] <= case.cutoff and lim["effective_on"] > case.cutoff:
                    refs.append({"source_id": lim["limit_id"],
                                 "detail": f"Not yet effective at the cutoff (effective {lim['effective_on']})."})
                elif lim["reported_on"] <= case.cutoff:
                    refs.append({"source_id": lim["limit_id"],
                                 "detail": f"Superseded limit (effective {lim['effective_on']})."})
        for res in comparisons:
            refs.append({"source_id": res["comparison_id"],
                         "detail": f"Completed comparison reported {res['reported_on']}; varied: "
                                   + "; ".join(res["varied"])})
        for rec in creative:
            sid = rec.get("source_id")
            if sid and sid.startswith("video-segment"):
                refs.append({"source_id": sid, "detail": f"Video segment {rec['reference']} engagement"})
                op = ctx.get("video_finding", {}).get("opening")
                if op:
                    refs.append({"source_id": op["segment_report_id"],
                                 "detail": f"Opening segment {ts_range(op)} engagement"})
            elif sid and sid.startswith("ad_"):
                refs.append({"source_id": sid, "detail": f"Creative copy: “{rec['reference']}”"})
        refs.extend(ctx["refs"])
        seen, out = set(), []
        for r in refs:
            if r["source_id"] in seen:
                continue
            seen.add(r["source_id"])
            out.append(r)
        return out

    # ------------------------------------------------------------------
    def _rationale(self, ctx, comparisons, tests):
        request, alloc, funded = ctx["request"], ctx["alloc"], ctx["funded"]
        objective = request["objective"]
        parts = []
        if funded:
            descr = []
            for c in funded:
                if c.projected_outcomes is not None:
                    perf = (f"block projects {c.projected_outcomes} whole outcomes from {c.m['outcomes']} "
                            f"on {money(c.m['spend'])} historically"
                            + (f", net {money(c.projected_value)}" if objective == "net_value" else ""))
                elif objective == "cost_per_outcome":
                    perf = f"{money(c.value)} per outcome"
                elif objective == "net_value":
                    perf = (f"projected net {money(c.projected_value)}" if c.projected_value is not None
                            else f"{money(c.value)} historical net value")
                else:
                    perf = f"{c.m['outcomes']} confirmed outcomes on {money(c.m['spend'])}"
                descr.append(f"{c.ad_id} in {place(c.scope)} {money(c.allocation)} ({perf}, "
                             f"{r2(c.m['rate'])}% {request['secondary_metric'].replace('_', ' ')})")
            parts.append("Fund " + "; ".join(descr) + ".")
        elif float(request["budget_usd"] or 0) == 0:
            parts.append("There is no rollout budget to place today, so no allocation is made.")
        else:
            parts.append("Hold the budget: no eligible option has settled qualifying outcomes, a settled pass on the secondary limit and room under its caps.")
        # Strongest blocked option that a reader might expect to win.
        blocked = [c for c in ctx["candidates"] if c.blocks and c.score]
        funded_best = max((c.score for c in funded), default=0)
        stronger = sorted((c for c in blocked if c.score > funded_best), key=lambda c: -c.score)[:2]
        for c in stronger:
            parts.append(f"{c.ad_id} in {place(c.scope)} looks stronger but is not funded: {c.blocks[0]}.")
        mentioned = {c.key() for c in stronger}
        creative_blocked = [c for c in ctx["candidates"] if c.key() not in mentioned and c.allocation == 0
                            and any("clearance" in b or "creative does not match" in b or "slot" in b
                                    for b in c.blocks)]
        for c in creative_blocked[:2]:
            reason = next(b for b in c.blocks if "clearance" in b or "creative does not match" in b or "slot" in b)
            parts.append(f"{c.ad_id} cannot take the {place(c.scope)} booking: {reason}.")
        ineligible = self._ineligible_leader(ctx)
        if ineligible:
            parts.append(ineligible)
        if alloc["unallocated"] > 0:
            if alloc["mode"] == "full_budget_alternatives" and not funded:
                parts.append(f"Leave {money(alloc['unallocated'])} unallocated because no reservation has positive projected value inside the limits.")
            else:
                parts.append(f"{money(alloc['unallocated'])} stays unallocated because caps, limits or evidence do not support more spend.")
        if alloc.get("shared_cap"):
            parts.append(f"The shared cap of {money(alloc['shared_cap']['amount'])} effective {alloc['shared_cap']['effective_on']} applies.")
        for res in comparisons:
            v = res.get("verdict") or {}
            parts.append(f"{res['comparison_id']}: {v.get('claim', '')}")
        for t in tests:
            if "slot_options" in t:
                continue  # the slot note in ctx["notes"] explains cost and timing per option
            if "fits_budget" in t:
                parts.append(f"The proposed test costs {money(t['estimated_cost_usd'])} against {money(t['available_for_test_usd'])} left after rollout, so it "
                             + ("fits." if t["fits_budget"] else "does not fit."))
            if "fits_deadline" in t:
                parts.append(f"Its result would land {t['expected_result_date']}, "
                             + ("in time." if t["fits_deadline"] else f"after the {t['result_needed_by']} deadline."))
        parts.extend(ctx["notes"][:3])
        return " ".join(parts)

    def _ineligible_leader(self, ctx):
        case, request = ctx["case"], ctx["request"]
        best = None
        for s in case.scopes:
            if s["eligible"] == 1:
                continue
            for d in case.deliveries(s["scope_id"]):
                o = outcome_snapshot(case, d["delivery_id"], request["success_event"])
                if o["status"] == "confirmed" and o["count"] and (best is None or o["count"] > best[2]):
                    best = (d, s, o["count"])
        if not best:
            return None
        top_funded = max((c.m["outcomes"] or 0 for c in ctx["funded"]), default=0)
        d, s, count = best
        if count <= top_funded:
            return None
        return (f"The {count} outcomes from {d['ad_id']} ({d['delivery_id']}) came from ineligible "
                f"{s['scope_id']} ({place(s)}, {s['device']}/{s['os']}, {s['age_band']}), so they cannot justify spend.")


def _winner_arm(res):
    best, score = None, None
    for arm_id, arm in res["arms"].items():
        m = arm["metrics"]
        if m["outcome_status"] != "confirmed" or not m["outcomes"] or m["meets_limit"] is not True:
            continue
        s = m["outcomes"] / m["spend"] if m["spend"] else 0
        if score is None or s > score:
            best, score = arm_id, s
    return best
