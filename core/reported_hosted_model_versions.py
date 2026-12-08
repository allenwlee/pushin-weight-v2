"""Retain source-reported hosted identifiers and explicit migrations between model versions."""

import re

from core.product_release_findings import (
    MODEL_CATEGORIES,
    finding_identity,
    release_source_sentences,
)
from core.release_usage_catalogs import _native_id

_PRINTED_ID = re.compile(
    r"\b(OpenRouter)\s*[（(]\s*([A-Za-z0-9._/-]{3,200}(?::[a-z0-9_-]{1,32})?)\s*[)）]",
    re.IGNORECASE,
)
_VERSIONED = re.compile(r"(.+?)[_.-]v?(\d+(?:\.\d+){1,3})$", re.IGNORECASE)
_OTHER_HOST = re.compile(
    r"^\s*(?:and\s+|和\s*|及\s*|と\s*)([A-Z][A-Za-z0-9.-]*(?:\s+[A-Z][A-Za-z0-9.-]*){0,4})"
    r"(?=\s*(?:都(?:能用|可用)|均可用|で利用でき|both (?:offer|serve)|are (?:both )?available))"
)
_SWITCH = re.compile(
    r"\b(?:switch|migrate|replace|use the new)\b|换\s*(?:新)?\s*ID|更换|移行",
    re.IGNORECASE,
)
_WITHDRAWN = re.compile(
    r"\b(?:no (?:more |remaining )?providers?|no longer (?:served|available)|withdrawn|discontinued)\b|没[有]?供应商|不再(?:提供|可用)|提供終了",
    re.IGNORECASE,
)


def _key(label):
    return "".join(c for c in label.casefold() if c.isalnum())


def reported_hosted_version(post_id, text, finding, limits):
    """The report can name a hosted slug. It cannot verify a native provider mapping or counter."""
    name = finding.get("observed_name")
    if (
        not name
        or finding.get("category") not in MODEL_CATEGORIES
        or finding.get("novelty")
        not in {"new_release", "availability_update", "historical_release"}
        or not any(
            a["source_locator"] == "post" and name in a["source_excerpt"]
            for a in finding["assertions"]
        )
    ):
        return finding
    lines = [
        (line.strip(), m)
        for line in text.splitlines()
        if name in line and len(line.strip()) <= limits.max_text_chars
        for m in _PRINTED_ID.finditer(line.strip())
    ]
    if len(lines) != 1:
        return finding
    line, printed = lines[0]
    provider, identifier = printed.groups()
    base, _, sku = identifier.partition(":")
    native = _native_id(base)
    if not native or not (release := _VERSIONED.fullmatch(native[2])):
        return finding
    owner, stem = native[1], release[1]
    version = release[2]
    if finding.get("version") not in (None, version) or _key(name) not in {
        _key(stem + version),
        _key(owner + stem + version),
    }:
        return finding
    # The association with a release must come from one of this offering's
    # selected primary statements, independently of the coordinate parser.
    if not any(
        a["source_locator"] == "post"
        and a["source_excerpt"] in line
        and identifier in a["source_excerpt"]
        for a in finding["assertions"]
    ):
        return finding
    sentences = release_source_sentences(line)
    starts = [i for i, s in enumerate(sentences) if name in s]
    listings = [i for i, s in enumerate(sentences) if printed[0] in s]
    if len(starts) != 1 or len(listings) != 1 or not 0 <= listings[0] - starts[0] <= 1:
        return finding
    first, listed = starts[0], listings[0]
    listing = sentences[listed]
    start = line.index(sentences[first])
    end = line.index(listing, start) + len(listing)
    quote = line[start:end]
    facts = list(finding["assertions"])
    relations = list(finding.get("relationship_evidence", ()))
    lineage = list(finding.get("lineage_evidence", ()))

    def assertion(kind, statement, excerpt):
        if len(facts) >= limits.max_assertions or any(
            a["assertion_text"] == statement for a in facts
        ):
            return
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
            claim_kind=kind,
            assertion_text=statement,
            source_excerpt=excerpt,
            source_locator="post",
            effective_precision="unknown",
        )
        facts.append(fact)

    assertion("release_context", f"{provider} model ID {identifier}", quote)
    following = listing[listing.index(printed[0]) + len(printed[0]) :]
    partner = _OTHER_HOST.match(following)
    if partner:
        for held in (provider, partner[1]):
            if len(relations) < limits.max_assertions and not any(
                e["related_name"].casefold() == held.casefold() for e in relations
            ):
                relations.append(
                    {
                        "relationship_kind": "available_on",
                        "related_name": held,
                        "source_excerpt": quote,
                        "source_locator": "post",
                    }
                )
    if listed + 1 < len(sentences):
        previous = sentences[listed + 1]
        pattern = rf"(?<![A-Za-z0-9_/-])((?:{re.escape(owner)}/)?{re.escape(stem)}[-_.]v?(\d+(?:\.\d+){{1,3}}){re.escape(':' + sku) if sku else ''})(?![A-Za-z0-9.:-])"
        old = list(re.finditer(pattern, previous, re.IGNORECASE))
        if (
            len(old) == 1
            and _SWITCH.search(previous)
            and _WITHDRAWN.search(previous)
            and tuple(map(int, old[0][2].split(".")))
            < tuple(map(int, version.split(".")))
        ):
            combined = line[start : line.index(previous, end) + len(previous)]
            assertion("availability", combined, combined)
            if len(lineage) < limits.max_assertions and not any(
                e["relationship_kind"] == "new_version" for e in lineage
            ):
                lineage.append(
                    {
                        "relationship_kind": "new_version",
                        "parent_observed_name": old[0][1],
                        "source_locator": "post",
                        "source_excerpt": combined,
                    }
                )
    result = {**finding, "assertions": tuple(facts), "lineage_evidence": lineage}
    if relations:
        result["relationship_evidence"] = relations
    result["finding_key"] = finding_identity(
        {"kind": "post", "id": str(post_id)},
        observed_name=name,
        version=finding.get("version"),
        variant=finding.get("variant"),
        assertions=facts,
    )
    return result


def source_listing(post, finding):
    """Recover the exact provider coordinate retained on the selected original report."""
    from core.classified_product_releases import _saved_locator

    if not post or post.is_retweet or finding.get("category") not in MODEL_CATEGORIES:
        return None
    name = finding.get("observed_name")
    if not name:
        return None
    locator = _saved_locator(post)
    printed = set()
    for fact in finding.get("assertions", ()):
        if (
            fact.get("claim_kind") != "release_context"
            or fact.get("source_locator") != locator
        ):
            continue
        passage = fact.get("source_excerpt") or ""
        if name not in passage or passage not in (post.text or ""):
            continue
        for match in _PRINTED_ID.finditer(passage):
            if fact["assertion_text"] == f"{match[1]} model ID {match[2]}":
                printed.add(match[2])
    return next(iter(printed)) if len(printed) == 1 else None


def complete_catalog_rows(document, as_of):
    """Reject incomplete public catalog snapshots before resolving any offering."""
    from datetime import datetime

    if (
        not isinstance(as_of, datetime)
        or as_of.utcoffset() is None
        or not isinstance(document, dict)
        or not isinstance(document.get("data"), list)
    ):
        return None
    rows = document["data"]
    links = document.get("links", {})
    total = document.get("total_count")
    if (
        not isinstance(links, dict)
        or links.get("next")
        or len(rows) > 1000
        or (total is not None and (type(total) is not int or total != len(rows)))
        or (total is None and len(rows) >= 1000)
    ):
        return None
    return rows


def catalog_repository(document, identifier, as_of):
    """Read only the upstream model for the printed, immutable OpenRouter edition."""

    from core.release_usage_catalogs import _slug_key, openrouter_catalog_pair

    rows = complete_catalog_rows(document, as_of)
    if rows is None or not isinstance(identifier, str):
        return None
    matches = [r for r in rows if isinstance(r, dict) and r.get("id") == identifier]
    if len(matches) != 1:
        return None
    row = matches[0]
    created = row.get("created")
    if type(created) is not int or not 0 < created <= as_of.timestamp():
        return None
    base, _, tier = identifier.partition(":")
    native = _native_id(base)
    upstream = _native_id(row.get("hugging_face_id"))
    if (
        not native
        or not upstream
        or not _VERSIONED.fullmatch(native[2])
        or (tier and not re.fullmatch(r"[a-z0-9_-]{1,32}", tier))
        or not openrouter_catalog_pair(base, row.get("canonical_slug"))
        or _slug_key(upstream[2]) != _slug_key(native[2])
    ):
        return None
    return row["hugging_face_id"]


def _catalog_scope(finding):
    return "pulse-openrouter-hub:" + finding["finding_key"]


def saved_hosted_repository(anchor, finding):
    from core.collection_capture import read_document
    from scripts.benchmark_download_collector.sources import OPENROUTER_MODELS_URL

    if not (identifier := source_listing(anchor.event_dossier_source.post, finding)):
        from core.product_release_native_publishers import saved_named_repository

        return saved_named_repository(anchor, finding)
    proof = (
        anchor.event_dossier_source.claims.filter(
            scope_key=_catalog_scope(finding),
            source_locator=OPENROUTER_MODELS_URL,
            source_archive__isnull=False,
            extraction_version="pulse-hosted-model-v1",
        )
        .select_related("source_archive")
        .first()
    )
    if not proof:
        return None
    repo = catalog_repository(
        read_document(proof.source_archive),
        identifier,
        anchor.event_dossier_source.post.created_at,
    )
    return repo if repo and proof.source_excerpt == repo else None


def recover_hosted_repository(anchor, finding, budget):
    """Queue the ordinary exact-Hub acquisition after its provider cross-reference is durable."""
    import json

    import httpx
    from django.db import transaction

    from core import models
    from core.classified_product_releases import read_publication_findings
    from core.collection_capture import archive_document
    from core.event_dossiers import add_claim
    from core.product_release_acquisition import queue_after_commit
    from core.release_catalog_discovery import catalog_document
    from scripts.benchmark_download_collector.sources import OPENROUTER_MODELS_URL

    linked = anchor.event_dossier_source
    post = linked.post
    identifier = source_listing(post, finding)
    if (
        not identifier
        or not budget.remaining
        or linked.claims.filter(scope_key=_catalog_scope(finding)).exists()
    ):
        return False
    try:
        raw = catalog_document(budget, OPENROUTER_MODELS_URL, {"offset": 0, "limit": 1000})
        document = json.loads(raw)
    except (ValueError, RecursionError, httpx.HTTPError, TimeoutError):
        return False
    repo = catalog_repository(document, identifier, post.created_at)
    if not repo:
        return False
    with transaction.atomic():
        dossier = models.EventDossier.objects.select_for_update().get(
            pk=linked.event_dossier_id
        )
        current = models.Post.objects.get(pk=post.pk)
        from core.event_dossiers import binding_review

        if (
            binding_review(dossier)
            or dossier.merged_into_id
            or source_listing(current, finding) != identifier
            or linked.claims.filter(scope_key=_catalog_scope(finding)).exists()
            or not any(
                r["anchor_claim_id"] == str(anchor.pk)
                for r in read_publication_findings(post.pk) or ()
            )
        ):
            return False
        archive = archive_document(raw, encoding="decoded-body-v1")
        add_claim(
            linked.pk,
            claim_kind="release_context",
            scope_key=_catalog_scope(finding),
            assertion_text=f"OpenRouter lists {identifier} with upstream Hub model {repo}",
            source_excerpt=repo,
            source_locator=OPENROUTER_MODELS_URL,
            source_archive_id=archive.pk,
            extraction_version="pulse-hosted-model-v1",
        )
        queue_after_commit(anchor.pk, exact_only=True)
    return True
