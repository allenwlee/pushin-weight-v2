"""Identify the service, edition and publisher in a published change to commercial terms."""

import re

from core.product_release_findings import (
    SCHEMA,
    parse_release_findings,
    relationship_is_source_supported,
)

_LABEL = r"[A-Z][A-Za-z0-9+-]{1,65}"
_TIER = re.compile(
    rf"(?<![A-Za-z0-9_-])(?P<name>{_LABEL})"
    r"(?:\s*(?:档|檔|プラン)|\s+(?:tier|edition)\b|['’](?:ta|te|da|de)\s+(?:aylık|yıllık)\b)"
)
_OLD = re.compile(
    r"旧版|舊版|従来|以前の|\b(?:legacy|older|retired|former)\b", re.IGNORECASE
)
_REVISED = re.compile(
    r"改版后|改版後|改定後|\b(?:after the (?:redesign|revision)|revised|redesigned)\b",
    re.IGNORECASE,
)
_GENERIC_PLAN = re.compile(
    r"[A-Za-z]{2,25} (?:Plan|Subscription)|(?:Plan|Subscription)"
)
_PREFIX_OWNER = re.compile(
    rf"^\s*(?:[1-9][0-9]?[.)、]?\s+|[·•*-]\s*)?(?P<owner>{_LABEL})(?=\s+)"
    r"(?P<qualifier>[^:：.。]{0,65})$"
)


def qualified_terms(name, quote, locator, proposal):
    fields = {}
    editions = {m["name"] for m in _TIER.finditer(quote)}
    if len(editions) == 1:
        edition = editions.pop()
        if _OLD.search(name) and _REVISED.search(quote):
            family = re.match(rf"({_LABEL})\b", name)
            # `changed_plan` republishes the family as its own finding, and the finding
            # contract requires the name to appear literally in the cited passage.
            if family and not _OLD.fullmatch(family[1]) and family[1] != edition and family[1] in quote:
                scope = {"family": family[1], "edition": edition}
                fields["changed_tier"] = scope
                lost = proposal.get("removed")
                if isinstance(lost, str) and lost and len(lost) <= 150:
                    edge = {
                        "relationship_kind": "removes_access_to",
                        "related_name": lost,
                        "source_excerpt": quote,
                        "source_locator": locator,
                    }
                    if relationship_is_source_supported(edition, edge, quote):
                        fields["tier_removal"] = {**scope, "edge": edge}
        elif edition.casefold() != name.casefold():
            fields["variant"] = edition
    if _GENERIC_PLAN.fullmatch(name) and quote.count(name) == 1:
        prefix = _PREFIX_OWNER.fullmatch(quote.partition(name)[0])
        if (
            prefix
            and prefix["owner"].casefold() not in {"new", "the", "old", "our", "my"}
            and not re.search(r"[A-Za-z]{2,}", prefix["qualifier"])
        ):
            fields["issuer"] = {
                "relation": "attributed_party",
                "observed_name": prefix["owner"],
                "source_locator": locator,
                "source_excerpt": quote,
            }
    return fields


def changed_plan(source_id, update, limits, edge=None):
    """Publish the revised edition as its own source-scoped offering."""
    scope = update["value"]
    quote, locator = update["quote"], update["source"]
    candidate = {
        "observed_name": scope["family"],
        "variant": scope["edition"],
        "version": None,
        "category": "other",
        "novelty": "availability_update",
        "assertions": [
            {
                "claim_kind": "availability",
                "assertion_text": quote,
                "source_excerpt": quote,
                "source_locator": locator,
                "access_channel": None,
                "effective": {"precision": "unknown", "value": None, "timezone": None},
            }
        ],
    }
    if edge:
        candidate["relationship_evidence"] = [edge]
    (finding,) = parse_release_findings(
        {"schema": SCHEMA, "findings": [candidate]},
        source={"kind": "post", "id": source_id},
        passages={locator: quote},
        allowed_channels=(),
        limits=limits,
    )
    return finding
