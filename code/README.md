# Campaign allocation agent: HackerRank Orchestrate, December 2026

A deterministic agent that reads each marketing request, retrieves the evidence that was visible at the
request's `as_of` cutoff, and writes one campaign plan per request: which ads to fund, in which eligible
scopes, how much, what stays unallocated and why, what completed A/B comparisons support, and which
creative edit or follow-up test would resolve the open question. An independent evaluator checks every plan.

No model or network calls are made. The same inputs always produce a byte-identical `output.csv`.

## Setup and commands

Requirements: Python 3.10 or newer, standard library only (`requirements.txt` is intentionally empty).
The kickoff `dataset/` folder must sit next to `code/`, as in the challenge repository.

From the repository root:

```bash
python3 code/main.py                          # 500 scored requests -> ./output.csv (+ code/traces/agent_traces.jsonl)
python3 code/main.py --sample                 # 37 sample requests -> code/evaluation/sample_output_generated.csv
python3 code/evaluation/main.py               # evaluate ./output.csv -> code/evaluation/evaluation.md
python3 -m unittest discover -s code/tests -v # 25 unit, integration and evaluator-mutation tests
```

Run `--sample` before the evaluator if you want the report's regression section against the 37 worked plans.

From an extracted `code.zip`: unpack it into a folder named `code/` that sits beside the kickoff `dataset/`
folder, then run the same commands from that parent folder. Alternatively, pass
`--dataset /path/to/dataset --output /path/to/output.csv` to `main.py`.

There are no model prompts: the agent is rule-based, so `prompts/` is not shipped.

## Layout

```text
code/
├── main.py                  entry point: runs every request, writes output.csv and traces
├── agent/
│   ├── evidence.py          loads all SQLite tables once; per-request view filtered by case and cutoff
│   ├── request_parser.py    turns template phrases in the question into explicit rules
│   ├── metrics.py           snapshot selection, secondary rates, objective metrics
│   ├── allocation.py        candidates, blocking reasons, greedy or single-reservation allocation
│   ├── comparisons.py       completed A/B analysis and proposed-test design (cost and timing)
│   ├── creatives.py         video-segment engagement, copy language, creative recommendations
│   └── planner.py           orchestrates one request; builds JSON columns, evidence refs, rationale, trace
├── tools/database.py        read-only SQLite access (unchanged from the starter)
├── evaluation/
│   ├── main.py              independent evaluator (does not import the agent)
│   ├── evaluation.md        one verdict per scored case
│   ├── evaluation_results.json
│   └── usage_report.md      model calls, tokens and cost for the submitted run
├── traces/agent_traces.jsonl  one structured trace per scored case (the agent's steps)
└── tests/test_agent.py
```

## How a request is planned

1. **Retrieve.** `case_id` gives the case scopes; each scope gives its deliveries; each delivery's `ad_id`
   must be a `campaign` ad of the request's `campaign_id` (peer ads are never funded). Reports, comparisons,
   video segments and limits are visible only if published on or before `as_of`. The campaign brief is
   matched by the `Campaign ID` line in `campaign_briefs/*.md`.
2. **Parse the request.** Template phrases become rules: minimum confirmed outcomes, shared caps with
   effective dates, "full-budget alternatives" / "book at most one complete block", signed contribution
   terms, the creative a placement review requires, a reference extract, a peer brand, test prices, a
   result deadline, a draft creative question, and conditional account notes.
3. **Measure each (ad, eligible scope).**
   * Outcomes: only `event == success_event` at `stage == 'outcome'`. Snapshots of one measurement are
     versions, so the latest visible one is used and they are never summed. A NULL count with
     `settles_on` is *pending* (never zero). Rows whose definition says they are a dashboard export,
     placeholder or planning attribution are skipped. A measured 0 stays 0.
   * Secondary: `numerator / denominator × 100` from the latest visible snapshot. NULL numerator is
     pending; denominator 0 is unavailable; `meets_limit` is `null` unless settled. Operators `<=` and
     `>=` come from the request.
   * Several deliveries of one ad in one scope are pooled by summing spend and counts.
   * Objectives: `cost_per_outcome` = spend / outcomes; `max_confirmed_outcomes` = outcomes (ranked by
     outcomes per dollar); `net_value` = outcomes × (contribution − incentive) − spend (ranked by net per
     dollar). Contribution comes from the most specific signed source: request terms, then the signed
     limit note, then `outcome_value_usd`. When terms "already reflect returns and offer credits", the
     incentive is not deducted again.
4. **Block what cannot be funded**, each with a reason that appears in the trace and the rationale:
   ineligible scope (never a candidate), $0 scope cap, current ad limit of $0 or zero capacity, no delivery
   by the cutoff, pending or missing outcomes, measured zero outcomes, unsettled or failing secondary,
   below the requested minimum outcomes, non-positive net value, a creative that does not match the
   placement requirement, and signed clearances that can be checked from the catalog: required CTA label,
   required copy language, caption-only vs video vs single image, and the length of footage that
   actually played against a maximum slot length (from video segment bounds).
5. **Allocate.**
   * The current ad limit is the latest one that is both published and effective at the cutoff; later
     "next release" limits and superseded provisional ones are ignored (but cited).
   * Default: rank fundable options by efficiency and give each
     `min(budget left, scope room left, ad-limit room, shared-cap room)`. Several ads can share one scope's
     cap when the best ad's own limit binds. Money that no supported option can absorb stays unallocated.
     `unallocated_budget_usd` is computed from rollout allocations only.
   * Single reservation ("full-budget alternatives", "book at most one complete block"): each option is a
     whole block at its signed price; projected outcomes = floor(price × historical outcomes / historical
     spend); the best positive option is booked, or nothing.
6. **Comparisons.** Completed A/B rows are grouped by `(comparison_id, arm_id)`. Arms with several
   deliveries are pooled only when the assignment audit confirms distinct subjects and every delivery is in
   the eligible panel; out-of-panel refills are excluded and named. What changed is read from
   `changed_element` and confirmed by diffing the arms' catalog rows, the audience language setting and the
   played video length. One element gets credit only when it is the only change, both arms are settled, and
   the treatment wins within the secondary limit. A pending arm is reported with its settle date against the
   decision deadline.
7. **Proposed tests** (when the request asks for one, gives test prices, or poses a draft question) name the
   arms, what varies, what is held fixed, and a decision rule on the primary metric and the secondary limit.
   With prices they carry `estimated_cost_usd` (both arms plus one-time fees), `available_for_test_usd`
   (budget minus rollout) and `fits_budget`; with a dated slot note they carry the result date
   (start + delivery days + review days) and `fits_deadline`. Mutually exclusive slot quotes (for example
   Standard vs Accelerated) are each checked for sample availability, cost and timing.
8. **Creative.** Video segments rank CTA clicks per 100 playbacks; a later segment with at least 1.5× the
   opening's rate (and 5+ clicks) becomes an opening-cut test with its timestamp range from the original
   video. Segment engagement picks the test; qualifying outcomes decide funding. Signed clearances for a
   funded ad are passed to the client as "what must be displayed". Peer creatives are inspiration only:
   their outcome definitions and advertisers differ, so they never set a benchmark.
9. **Evidence refs and rationale** cite the request, brief, scopes, outcome and secondary reports, limits
   (current, superseded and not-yet-effective), comparisons, segments and creatives used.

## Evaluator

`code/evaluation/main.py` re-implements retrieval and metrics from the raw SQLite files (it does not import
`agent/`) and checks every row: output contract (F1); cited ids exist and were published by the cutoff
(E1–E2); metric coverage (E3); spend, outcomes, primary and secondary recomputation (M1–M3); budget
reconciliation (D1); eligibility (D2); scope caps and current ad limits (D3); settled outcomes and secondary
pass for every funded option (D4); objective alignment (D5); request rules (D6); single-reservation choice
re-projected independently (D7); completed-comparison recomputation (C1); element credit only for isolated
changes (C2); proposed-test design and cost arithmetic (C3); creative references (C4); and whether a
requested test, comparison or creative answer is present (C5). It also compares a sample run with the 37
worked plans. A mutation test injects five defects and confirms each is reported as FAIL.

Latest results: 500/500 PASS; worked samples 37/37 allocations and 270/270 decision-metric rows identical.

## Reproducibility

Deterministic: no randomness, no model calls, no network, sorted iteration everywhere. `output.csv` is UTF-8
with LF line endings and compact single-line JSON cells. Model API cost is zero (see
`evaluation/usage_report.md`).

## Judgment calls and known limitations

* **NULL scope cap.** Treated as "no scope-level ceiling recorded": the request budget and any current ad
  limit still bind. 18 eligible scopes have neither a scope cap nor an ad limit.
* **Visual creative details are not verified.** The agent does not inspect image pixels or video frames.
  Clearances that depend on what is visible (a readable title card, a hand holding the case, a trim shown in
  the artwork) are quoted to the client but not enforced. Text-checkable parts (CTA, copy language, media
  type, played length) are enforced.
* **Templated wording.** Rationales and test briefs are assembled from templates, so they are accurate but
  plainer than a human-written brief. New copy lines are proposed as edits to cite, not finished copy.
* **Rule coverage.** Request phrases are matched with explicit regular expressions written from the
  question templates in the kickoff data. A new template phrasing would fall back to the default greedy plan.
* **Remaining capacity** limits are converted to dollars at the option's historical cost per outcome.
