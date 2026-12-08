"""Source-grounded elapsed time for a release reported as part of a dated list."""

import re
from datetime import UTC, datetime, timedelta

from core.product_release_findings import headed_release_list

# Only offer quantities present in the source. The verifier must identify the
# unit, direction and applicability. Unrelated counts never set an interval.
_NUMBER = re.compile(r"(?<![\d.,:/–-])\d{1,3}(?![\d.,:/–-])")
_FIELDS = {"quantity", "unit", "source_locator", "source_excerpt", "item_excerpt", "source_published_at"}


def reporting_scope(text, finding, source_locator):
    """Locate the lead and the single item containing this finding's own evidence."""
    if not (isinstance(text, str) and source_locator and finding.get("observed_name")):
        return None
    heading, items = headed_release_list(text)
    if not 0 < len(heading) <= 500:
        return None
    quantities = tuple(dict.fromkeys(int(match[0]) for match in _NUMBER.finditer(heading) if int(match[0]) > 0))
    if not 1 <= len(quantities) <= 3:
        return None
    excerpts = []
    sections = set()
    for assertion in finding.get("assertions", ()):
        if assertion.get("source_locator") != source_locator:
            continue
        if assertion.get("effective_precision") not in ("unknown", None):
            return None
        quote = assertion.get("source_excerpt")
        if not isinstance(quote, str) or not quote.strip():
            continue
        for i, part in enumerate(items):
            if quote in part and finding["observed_name"] in part:
                sections.add(i)
                excerpts.append(quote)
    if len(sections) != 1 or not excerpts:
        return None
    item = max(excerpts, key=len)
    return heading, item, quantities


def window_choices(quantities):
    return {f"{unit}_{n}": (unit, n) for n in quantities for unit in ("hours", "days")}


def reporting_question(scope, name):
    heading, quote, quantities = scope
    return {
        "type": "choice",
        "instructions": (
            f"Does the author's introductory passage {heading!r} explicitly date the change to {name!r} "
            f"reported in the list item {quote!r}? Select the elapsed period immediately BEFORE publication "
            "only if it governs this change. Select unknown for a future or calendar period, a billing or "
            "usage interval, a collection of articles, or a count of items. An item's own dates take precedence."
        ),
        "criteria": {
            "unknown": "No explicit preceding interval applies to this particular change.",
            **{key: f"The change happened during the preceding {n} {unit}."
               for key, (unit, n) in window_choices(quantities).items()},
        },
    }


def reporting_window(finding, text, locator, selected, published_at):
    if not isinstance(selected, str) or not isinstance(published_at, str):
        return None
    try:
        stamp = datetime.fromisoformat(published_at)
    except ValueError:
        return None
    if stamp.utcoffset() is None:
        return None
    scope = reporting_scope(text, finding, locator)
    if scope is None:
        return None
    heading, piece, numbers = scope
    period = window_choices(numbers).get(selected)
    if not period:
        return None
    unit, quantity = period
    return {"source_excerpt": heading, "item_excerpt": piece, "source_locator": locator,
            "source_published_at": stamp.astimezone(UTC).isoformat(),
            "quantity": quantity, "unit": unit}


def reported_interval(evidence, finding, post):
    """Recheck the native text, its owner and its original timestamp at the write boundary."""
    if not isinstance(evidence, dict) or set(evidence) != _FIELDS or post is None:
        return None
    unit, n, locator = evidence["unit"], evidence["quantity"], evidence["source_locator"]
    if (unit not in ("hours", "days") or type(n) is not int or not isinstance(locator, str)
            or not locator or locator not in (post.tweet_url, post.tweet_twitter_url)):
        return None
    published = post.created_at
    if not isinstance(published, datetime) or published.utcoffset() is None:
        return None
    if reporting_window(finding, post.text, locator, f"{unit}_{n}", published.isoformat()) != evidence:
        return None
    end = published.astimezone(UTC)
    return end - timedelta(**{unit: n}), end


_ZONE_TERMS = {
    "Asia/Shanghai": ("北京时间", "北京時間", "Beijing time"),
    "Asia/Tokyo": ("日本時間", "Japan Standard Time", "JST"),
    "UTC": ("UTC", "Coordinated Universal Time"),
}
_EXCLUSIVE_OFFER = re.compile(
    r"^(?P<name>[^:：\n]{2,90}?)\s*(?:用户专属活动|用戶專屬活動|subscriber[- ]only offer|members[- ]only promotion)\s*[:：]",
    re.IGNORECASE,
)
_STARTS_TODAY = re.compile(
    r"^(?:(?:本?活动|本?活動)(?:即日起|从今天起|從今天起)(?:开始|開始|生效)[，,。.]?\s*(?:结束时间另行公告|結束時間另行公告)?"
    r"|(?:this |the )?(?:offer|promotion) (?:starts|begins|takes effect) today(?:[,; ]+(?:end date|ending date) to be announced)?)\s*[.。]?$",
    re.IGNORECASE,
)


def _exclusive_offer(text):
    from core.product_release_findings import release_source_sentences

    if not isinstance(text, str) or len(text) > 12000:
        return None
    headings = [(m["name"].strip(), line.strip()) for line in text.splitlines()
                if (m := _EXCLUSIVE_OFFER.match(line.strip()))]
    starts = [line for line in release_source_sentences(text) if _STARTS_TODAY.fullmatch(line)]
    if len(headings) != 1 or len(starts) != 1 or text.index(headings[0][1]) >= text.index(starts[0]):
        return None
    name, lead = headings[0]
    return name, lead, starts[0]


def exclusive_offer_packet(text, selected, limits):
    """Nominate a named service when its offer explicitly starts and changes a usage allowance."""
    from core.product_release_findings import SCHEMA

    offer = _exclusive_offer(text)
    if not offer:
        return None
    name, lead, start = offer
    if (any((f.get("observed_name") or "").casefold() == name.casefold() for f in selected)
            or len(lead) > limits.max_text_chars or not re.search(r"[0-9]", lead)
            or not re.search(r"订阅额度|訂閱額度|subscription allowance|usage quota|billing rate", lead, re.IGNORECASE)):
        return None
    return {"schema": SCHEMA, "findings": [{"observed_name": name, "category": "other", "novelty": "availability_update",
            "version": None, "variant": None, "change_kind": "terms", "assertions": [
                {"claim_kind": "availability", "assertion_text": line, "source_excerpt": line, "source_locator": "post",
                 "access_channel": None, "effective": {"precision": "unknown", "value": None, "timezone": None}}
                for line in (lead, start)]}]}


def source_offer_start(finding, text, published_at, limits):
    """A service-exclusive offer that starts today is dated by the zone named in its original announcement."""
    from zoneinfo import ZoneInfo

    name = finding.get("observed_name")
    facts = finding["assertions"]
    if (not isinstance(published_at, datetime) or published_at.utcoffset() is None
            or finding.get("category") != "other" or not name
            or finding.get("novelty") not in {"availability_update", "new_release"}
            or len(facts) >= limits.max_assertions or len(text) > 12000
            or any(a.get("effective_precision") not in (None, "unknown") for a in facts)):
        return None
    offer = _exclusive_offer(text)
    if not offer or offer[0].casefold() != name.casefold():
        return None
    _, lead, start = offer
    if not any(a["source_locator"] == "post" and name in a["source_excerpt"]
               and (a["source_excerpt"] in lead or lead in a["source_excerpt"]) for a in facts):
        return None
    zones = [zone for zone, labels in _ZONE_TERMS.items() if any(
        re.search(r"(?<![A-Za-z])" + re.escape(label) + r"(?![A-Za-z])", lead, re.IGNORECASE) for label in labels)]
    if len(zones) != 1:
        return None
    zone = zones[0]
    return {"claim_kind": "availability", "source_locator": "post",
            "source_excerpt": start, "assertion_text": start, "access_channel": None,
            "effective_precision": "day", "effective_date": published_at.astimezone(ZoneInfo(zone)).date().isoformat(),
            "event_timezone": zone, "effective_at": None, "effective_year": None, "effective_month": None,
            "not_before": None, "not_after": None}
