"""Turn the free-text request into structured rules.

The scored questions are written from a set of templates. Each template adds
one or two constraints on top of the CSV columns (objective, success event,
secondary metric and limit). This module extracts those constraints with
explicit regular expressions so every rule is visible and testable; nothing is
inferred by a model.
"""

import re
from dataclasses import dataclass, field

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"], start=1)}

WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
         "seven": 7, "eight": 8, "nine": 9, "ten": 10}

MONEY = r"\$(\d+(?:,\d{3})*(?:\.\d+)?)"


def money(text):
    return float(text.replace(",", ""))


def number(token):
    token = token.lower()
    return int(token) if token.isdigit() else WORDS.get(token)


@dataclass
class TestPricing:
    per_arm_usd: float = None
    one_time_fee_usd: float = 0.0
    arms: int = 2
    source: str = "request"

    @property
    def total(self):
        if self.per_arm_usd is None:
            return None
        return self.per_arm_usd * self.arms + (self.one_time_fee_usd or 0.0)


@dataclass
class RequestRules:
    min_outcomes: int = None
    shared_caps: list = field(default_factory=list)   # [{ads, amount, effective_on}]
    full_budget_alternatives: bool = False
    contribution_by_ad: dict = field(default_factory=dict)
    contribution_includes_credits: bool = False
    contribution_effective_on: str = None
    creative_requirement: str = None
    reference_delivery: str = None
    peer_brand: str = None
    test_pricing: TestPricing = None
    wants_test: bool = False
    wants_creative: bool = False
    wants_comparison_report: bool = False
    draft_question: str = None
    conditional_test: dict = None   # {ad_id, condition}
    closed_regions: list = field(default_factory=list)
    result_deadline: str = None
    mentioned_ads: list = field(default_factory=list)
    notes: list = field(default_factory=list)


def _date_from_words(text, year):
    match = re.search(r"(January|February|March|April|May|June|July|August|"
                      r"September|October|November|December)\s+(\d{1,2})", text)
    if not match:
        return None
    return f"{year}-{MONTHS[match.group(1).lower()]:02d}-{int(match.group(2)):02d}"


def parse_request(request, peer_brands=()):
    q = request["question"]
    rules = RequestRules()
    year = request["as_of"][:4]

    m = re.search(r"Require at least (\d+) confirmed outcomes", q)
    if m:
        rules.min_outcomes = int(m.group(1))
        rules.notes.append(f"minimum of {m.group(1)} confirmed outcomes per funded option")

    # Shared caps: "The shared cap covers ad_135 and ad_136 together. The shared
    # cap published and effective on 2026-09-29 was $133. ... on 2026-10-05 is $110."
    m = re.search(r"shared cap covers ((?:ad_\d+(?:,\s*|\s+and\s+)?)+) together", q)
    if m:
        ads = re.findall(r"ad_\d+", m.group(1))
        for eff, amount in re.findall(
                r"shared cap published and effective on (\d{4}-\d{2}-\d{2}) (?:was|is) "
                + MONEY, q):
            rules.shared_caps.append({"ads": ads, "amount": money(amount),
                                      "effective_on": eff})

    if re.search(r"full-budget alternatives|Book at most one complete block", q):
        rules.full_budget_alternatives = True

    # Contribution terms written into the request.
    m = re.search(r"contribution terms published and effective on (\d{4}-\d{2}-\d{2}) are (.*?)\.\s", q)
    if m:
        rules.contribution_effective_on = m.group(1)
        for amount, ad in re.findall(MONEY + r" (?:per qualifying \w+ )?for (ad_\d+)", m.group(2)):
            rules.contribution_by_ad[ad] = money(amount)
    if re.search(r"already reflect returns and offer credits", q):
        rules.contribution_includes_credits = True

    m = re.search(r"requires the shipped creative to use (.*?)\.(?:\s|$)", q)
    if m:
        rules.creative_requirement = m.group(1).strip()

    m = re.search(r"Use (delivery_\d+) as the reference extract", q)
    if m:
        rules.reference_delivery = m.group(1)

    for brand in sorted(peer_brands, key=len, reverse=True):
        if re.search(r"\b" + re.escape(brand) + r"\b", q):
            rules.peer_brand = brand
            break

    # Test pricing in the request text.
    m = re.search(r"at least " + MONEY + r" of media per arm(?: plus a one-time "
                  + MONEY + r" setup fee)?", q)
    if m:
        rules.test_pricing = TestPricing(money(m.group(1)),
                                         money(m.group(2)) if m.group(2) else 0.0)
    m = m or re.search(MONEY + r" of media for each arm", q)
    if m and rules.test_pricing is None:
        rules.test_pricing = TestPricing(money(m.group(1)))
    m2 = re.search(MONEY + r"-per-arm minimum", q)
    if m2 and rules.test_pricing is None:
        rules.test_pricing = TestPricing(money(m2.group(1)))

    m = re.search(r"draft creative question is ‘(.*?)’", q)
    if m:
        rules.draft_question = m.group(1)

    m = re.search(r"Recommend a follow-up creative test for (ad_\d+) only if (.*?)\.", q)
    if m:
        rules.conditional_test = {"ad_id": m.group(1), "condition": m.group(2)}

    for region in re.findall(r"([A-Z][\w .’'-]+?) is closed for this buy", q):
        rules.closed_regions.append(region.strip())

    m = re.search(r"(?:by|before) the (\w+ \d{1,2}) (?:readout|result deadline)", q) or \
        re.search(r"report by (\w+ \d{1,2})", q) or \
        re.search(r"settle by (\w+ \d{1,2})", q) or \
        re.search(r"the (\w+ \d{1,2}) result deadline", q)
    if m:
        rules.result_deadline = _date_from_words(m.group(1), year)

    lower = q.lower()
    rules.wants_test = bool(
        re.search(r"\btest\b|testable|experiment|comparison|propose|follow-up|switching the copy|"
                  r"what would change|draft creative question", lower))
    rules.wants_creative = bool(
        re.search(r"creative|opening|timestamp|copy|headline|image|video|"
                  r"wording|visible|cut|crop|scene|sentence|still", lower))
    rules.wants_comparison_report = bool(
        re.search(r"a/b report|completed (boston )?comparison|finished test|"
                  r"both completed arms|readout|credits a single creative edit|"
                  r"completed test", lower))
    rules.mentioned_ads = sorted(set(re.findall(r"ad_\d+", q)))
    return rules


def parse_limit_terms(reason):
    """Extract machine-usable terms from an ad-limit reason, if any."""
    terms = {}
    m = re.search(r"Contribution is " + MONEY + r" per qualifying (\w+)", reason)
    if m:
        terms["contribution"] = money(m.group(1))
    if re.search(r"indivisible|No partial placement", reason, re.I):
        terms["indivisible"] = True
    m = re.search(r"media floor is " + MONEY + r" for each arm", reason) or \
        re.search(r"" + MONEY + r" (?:of media )?(?:for each|per) arm", reason)
    if m:
        terms["per_arm_usd"] = money(m.group(1))
    m = re.search(r"setup is " + MONEY + r" once|one-time " + MONEY, reason)
    if m:
        terms["one_time_fee_usd"] = money(m.group(1) or m.group(2))
    m = re.search(r"must book (\d+) distinct eligible recipients", reason)
    if m:
        terms["needed_per_arm"] = int(m.group(1))
    m = re.search(r"(\d+) assigned per arm per day", reason)
    if m:
        terms["per_day_per_arm"] = int(m.group(1))
    m = re.search(r"Allow (\w+) days? after delivery", reason)
    if m:
        terms["review_days"] = number(m.group(1))
    m = re.search(r"test slot is (\w+ \d{1,2})", reason)
    if m:
        terms["start_words"] = m.group(1)
    m = re.search(r"maximum (\d+)-second video slot", reason)
    if m:
        terms["max_video_seconds"] = int(m.group(1))
    return terms
