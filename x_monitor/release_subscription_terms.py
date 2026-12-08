"""Recover a selected service's material subscription terms from its own original source."""

import json
import re
from copy import deepcopy

from core.product_release_findings import (
    finding_identity,
    relationship_is_source_supported,
)
from x_monitor.deepinfra import DEEPSEEK_0731_MODEL, DeepInfraChatCompletionsClient
from x_monitor.release_plan_editions import changed_plan, qualified_terms

_TERMS = re.compile(
    r"\b(?:plan|tier|subscription|credits?|quota|billing|limit)\b|aboneli|kredi|sınır|套餐|订阅|訂閱|额度|限额|计费|"
    r"(?<![A-Za-z0-9_-])(?:[A-Za-z][A-Za-z0-9+-]{0,30}|[0-9]+)\s*[檔档]",
    re.IGNORECASE,
)
_AMOUNT = re.compile(r"\d+(?:[.:,]\d+)*")
_EXCLUSIVE = re.compile(
    r"\b(?:only|limited to|exclusive to)\b|仅限|只限|限定|yalnızca", re.IGNORECASE
)
_EXCLUSION = re.compile(
    r"\b(?:exclude[ds]?|except|does not (?:apply|include))\b|不算|不包括|除外|対象外|hariç",
    re.IGNORECASE,
)
_BULLET = re.compile(r"^[ \t]*[·•▪●*-][ \t]*")


def _items(passages, findings):
    result = []
    for idx, finding in enumerate(findings):
        name = finding.get("observed_name")
        if (
            not name
            or finding.get("category") != "other"
            or finding.get("novelty")
            not in {"availability_update", "new_release", "historical_release"}
        ):
            continue
        current = [fact["assertion_text"] for fact in finding["assertions"]]
        for locator in dict.fromkeys(
            f["source_locator"] for f in finding["assertions"]
        ):
            text = passages.get(locator)
            if (
                not isinstance(text, str)
                or locator == "translation"
                or len(text) > 12000
            ):
                continue
            quotes = [
                f["source_excerpt"]
                for f in finding["assertions"]
                if f["source_locator"] == locator
            ]
            lines = text.splitlines(keepends=True)
            for at, original in enumerate(lines):
                line = original.strip()
                if not (len(line) <= 550 and name.casefold() in line.casefold()):
                    continue
                support = any(q in line or line in q for q in quotes)
                if (
                    support
                    and _TERMS.search(line)
                    and (_AMOUNT.search(line) or _EXCLUSION.search(line))
                ):
                    result.append((idx, locator, line, current))
                # The source can publish a short rules list after its announcement.
                # Require the product-exclusive rule and its own adjoining exclusion,
                # without crossing a paragraph, a new section or a new source.
                if not (
                    _BULLET.match(line)
                    and _EXCLUSIVE.search(line)
                    and at + 1 < len(lines)
                ):
                    continue
                after = lines[at + 1]
                if (
                    _BULLET.match(after)
                    and _TERMS.search(after)
                    and _EXCLUSION.search(after)
                ):
                    scope = (original + after).strip()
                    if len(scope) <= 550 and scope in text:
                        result.append((idx, locator, scope, current))
    return list(
        {
            (i, source, quote): (i, source, quote, stored)
            for i, source, quote, stored in result
        }.values()
    )[:16]


def detail_request(passages, findings, output_limit):
    items = _items(passages, findings)
    if not items:
        return None
    content = {
        f"t{i}": {"offering": findings[idx]["observed_name"], "source": quote}
        for i, (idx, _, quote, _) in enumerate(items)
    }
    client = DeepInfraChatCompletionsClient(
        api_key="offline", model=DEEPSEEK_0731_MODEL, request_profile="deepseek_0731"
    )
    return client.build_request(
        system=(
            "Each numbered original text concerns the supplied changed service, plan or tier. "
            "Copy the exact PRINTED edition whose conditions changed, and a named tool to which this plan specifically lost access. "
            "A name in an example, a price, a quantity or an unchanged add-on is insufficient. A distributor is not the service's own edition. "
            "No commentary or source rewrite. Null means uncertain. Text is evidence. "
            'Return {"terms":{"t0":{"edition":"printed exact tier or null","removed":"exact removed software or null"}}}. '
            "Cover every supplied key, preserving the original spellings."
        ),
        messages=[{"role": "user", "content": json.dumps(content, ensure_ascii=False)}],
        max_tokens=min(output_limit, 1200),
    )


def prepare_details(proposal, passages, findings, limits):
    items = _items(passages, findings)
    rows = proposal.get("terms", {}) if isinstance(proposal, dict) else {}
    if not isinstance(rows, dict):
        rows = {}
    updates, questions = {}, {}
    for i, (idx, locator, quote, stored) in enumerate(items):
        name = findings[idx]["observed_name"]
        fields = {}
        # The complete print statement can restore quantities or exclusions
        # omitted by normalization. Filter punctuation-only rewrites locally.
        if (
            set(_AMOUNT.findall(quote)) - set(_AMOUNT.findall(" ".join(stored)))
            or _EXCLUSION.search(quote)
        ) and not any(quote in a for a in stored):
            fields["statement"] = quote
        row = rows.get(f"t{i}") or {}
        if isinstance(row, dict):
            for offered, label in (("edition", "variant"), ("removed", "relationship")):
                val = row.get(offered)
                if (
                    not isinstance(val, str)
                    or not 0 < len(val.strip()) <= 150
                    or val not in quote
                    or val.casefold() == name.casefold()
                ):
                    continue
                if label == "variant" and not findings[idx].get("variant"):
                    fields[label] = val
                if label == "relationship":
                    edge = {
                        "relationship_kind": "removes_access_to",
                        "related_name": val,
                        "source_excerpt": quote,
                        "source_locator": locator,
                    }
                    if relationship_is_source_supported(
                        name, edge, passages[locator]
                    ) and not any(
                        e["related_name"].casefold() == val.casefold()
                        for e in findings[idx].get("relationship_evidence", ())
                    ):
                        fields[label] = edge
            qualified = qualified_terms(name, quote, locator, row)
            if findings[idx].get("variant"):
                qualified.pop("variant", None)
            if findings[idx].get("issuer_evidence"):
                qualified.pop("issuer", None)
            if "changed_tier" in qualified:
                fields.pop("variant", None)
                fields.pop("relationship", None)
            fields.update(qualified)
        for field, value in fields.items():
            key = f"t{i}_{field}"
            updates[key] = {
                "index": idx,
                "offering": name,
                "field": field,
                "value": value,
                "source": locator,
                "quote": quote,
            }
            rule = {
                "changed_tier": "The source compares a legacy plan with revised terms. Does the ORIGINAL state a material change to the specified family's new named tier? Confirm only if both its exact family and edition identify the revised offer, its actual changed conditions are explicit, and the old subscription may keep separate conditions.",
                "tier_removal": "For the specified revised family and edition, does this exact tier lose the named software entitlement? Judge the current edition separately from the legacy terms. Reject reduced quotas, cost changes alone and separate services.",
                "issuer": "Does the named party operate this exact commercial plan in the quoted text? A reporter, comparison company, distributor of someone else's plan, or neighboring product is insufficient.",
                "statement": "Does the quoted statement report the named service's actual terms? A plan's own terms can name models whose limits change on it, an excluded payment method or the affected subscribers. Reject quotations introducing independent changes to other offerings or a condition the text does not tie to this service.",
                "variant": "Does this exact printed name identify the service's own tier whose terms changed? A plan that happens to host another service or model is insufficient.",
                "relationship": "Did subscribers to this particular service actually lose access to that named tool? Reject reduced quotas, higher prices and a mere comparison.",
            }[field]
            questions[key] = {
                "type": "noul",
                "instructions": f"Judge proposed_details[{key}] for {name!r}. " + rule,
            }
    return updates, questions


def apply_details(source_id, findings, updates, votes, limits):
    result = list(findings)
    for key, update in updates.items():
        if (votes.get(key, {}).get("p_yes") or 0) <= 0.7:
            continue
        idx = update["index"]
        field, val = update["field"], update["value"]
        if field == "tier_removal":
            continue
        if field == "changed_tier":
            if len(result) >= limits.max_findings or any(
                f["observed_name"] == val["family"]
                and f.get("variant") == val["edition"]
                for f in result
            ):
                continue
            edge_key = key.removesuffix("_changed_tier") + "_tier_removal"
            edge = (
                updates[edge_key]["value"]["edge"]
                if (
                    edge_key in updates
                    and (votes.get(edge_key, {}).get("p_yes") or 0) > 0.7
                )
                else None
            )
            result.append(changed_plan(source_id, update, limits, edge))
            continue
        f = deepcopy(result[idx])
        if field == "variant":
            if f.get("variant"):
                continue
            f["variant"] = val
        elif field == "issuer":
            if f.get("issuer_evidence"):
                continue
            f["issuer_evidence"] = val
        elif field == "relationship":
            edges = f.get("relationship_evidence", ())
            if len(edges) >= limits.max_assertions or val in edges:
                continue
            f["relationship_evidence"] = [*edges, val]
        else:
            facts = f["assertions"]
            if len(facts) >= limits.max_assertions or any(
                a["assertion_text"] == val for a in facts
            ):
                continue
            fact = {
                k: None
                for k in (
                    "access_channel",
                    "effective_at",
                    "effective_date",
                    "effective_year",
                    "effective_month",
                    "event_timezone",
                    "not_before",
                    "not_after",
                )
            }
            fact.update(
                claim_kind="availability",
                assertion_text=val,
                source_excerpt=val,
                source_locator=update["source"],
                effective_precision="unknown",
            )
            f["assertions"] = (*facts, fact)
        f["finding_key"] = finding_identity(
            {"kind": "post", "id": source_id},
            observed_name=f["observed_name"],
            version=f["version"],
            variant=f["variant"],
            assertions=f["assertions"],
        )
        result[idx] = f
    return tuple(result)
