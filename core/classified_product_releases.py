"""Connect selected classification history to durable Pulse evidence.

The existing current judgments prove that a complete, possibly empty release
answer was published. Source claims store findings; queue rows only track work.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from itertools import combinations
from typing import Any
from urllib.parse import urlsplit

from django.db import connection

from core.classification_contract import COMPRESSED_CLASSIFIER_SUPPORTED_REVISIONS
from core.models import (
    Post,
    PostBrand,
    PostBrandClassificationJudgment,
    PostBrandClassificationState,
)
from core.product_release_findings import (
    MODEL_CATEGORIES,
    SCHEMA,
    FindingLimits,
    cited_builder,
    cited_publisher_handle,
    excluded_release_promotion,
    finding_identity,
    omit_shared_reference_urls,
    relationship_is_source_supported,
    same_release_names,
    source_reference_links,
    source_reference_supported,
)

OUTPUT_MANIFEST_SCHEMA = "pulse-classified-release-output-v1"
TARGETED_RELEASE_REVISION = "model-release-extraction-v2"


def validate_output_manifest(value):
    """Strict execution metadata; release facts remain in their evidence archives."""
    from x_monitor.compressed_classifier import RELEASE_LIMITS

    if (not isinstance(value, dict)
            or set(value) != {"schema", "finding_keys", "sha256"}
            or value["schema"] != OUTPUT_MANIFEST_SCHEMA):
        raise ValueError("classification_release_manifest_invalid")
    keys = value["finding_keys"]
    if (not isinstance(keys, list) or len(keys) > RELEASE_LIMITS.max_findings
            or any(not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key) for key in keys)
            or keys != sorted(set(keys))
            or not isinstance(value["sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", value["sha256"])):
        raise ValueError("classification_release_manifest_invalid")
    return value


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _release_date_supported(
    precision,
    value,
    excerpt,
    *,
    offering_name=None,
    post_date=None,
    novelty=None,
):
    import calendar
    from datetime import date, timedelta

    from core.product_release_dossiers import (
        _FUTURE_OR_SPECULATIVE_RE,
        _TODAY_RELEASE_RE,
        _YESTERDAY_RELEASE_RE,
    )

    if precision not in ("day", "month", "year") or not isinstance(value, str):
        return False
    if isinstance(offering_name, str) and offering_name:
        excerpt = excerpt.replace(offering_name, " " * len(offering_name))
    try:
        parsed = date.fromisoformat(value if precision == "day" else value + ("-01" if precision == "month" else "-01-01"))
    except ValueError:
        return False
    if re.search(r"(?<![\w])" + re.escape(value) + r"(?![\w])", excerpt):
        return True
    names = {calendar.month_name[parsed.month], calendar.month_abbr[parsed.month]}
    month = "(?:" + "|".join(re.escape(name) for name in names) + r")\.?"
    if precision == "day":
        patterns = [
            rf"\b{month}\s+0?{parsed.day},?\s+{parsed.year}\b",
            rf"\b0?{parsed.day}\s+{month}\s+{parsed.year}\b",
            rf"{parsed.year}年0?{parsed.month}月0?{parsed.day}[日号]",
            rf"(?<!\d){parsed.year}[/.]0?{parsed.month}[/.]0?{parsed.day}(?!\d)",
        ]
    elif precision == "month":
        patterns = [rf"\b{month}\s+{parsed.year}\b", rf"{parsed.year}年0?{parsed.month}月"]
    else:
        patterns = [rf"\b{parsed.year}\b", rf"{parsed.year}年"]
    if any(re.search(pattern, excerpt, re.IGNORECASE) for pattern in patterns):
        return True
    # Post-date anchored validation for yearless month+day and explicit same-day/yesterday release wording (U5).
    if precision == "day" and post_date is not None and not _FUTURE_OR_SPECULATIVE_RE.search(excerpt):
        if post_date - timedelta(days=30) <= parsed <= post_date + timedelta(days=1):
            yearless_patterns = [
                rf"\b{month}\s+0?{parsed.day}\b",
                rf"\b0?{parsed.day}\s+{month}\b",
                rf"(?<![0-9年/.\-])0?{parsed.month}\s*月\s*0?{parsed.day}\s*[日号]",
            ]
            if any(re.search(pattern, excerpt, re.IGNORECASE) for pattern in yearless_patterns):
                return True
        if parsed == post_date - timedelta(days=1) and _YESTERDAY_RELEASE_RE.search(excerpt):
            return True
        if (
            parsed == post_date
            and novelty != "historical_release"
            and _TODAY_RELEASE_RE.search(excerpt)
        ):
            return True
    return False


def _output_manifest(findings):
    # Match the evidence writer's set semantics, including assertion ordering.
    canonical = sorted(
        ({**finding, "assertions": sorted(finding["assertions"], key=_encoded),
          **{field: sorted(finding[field], key=_encoded)
             for field in ("lineage_evidence", "reference_evidence", "relationship_evidence") if field in finding}}
         for finding in findings),
        key=lambda finding: finding["finding_key"],
    )
    return validate_output_manifest({
        "schema": OUTPUT_MANIFEST_SCHEMA,
        "finding_keys": [finding["finding_key"] for finding in canonical],
        "sha256": hashlib.sha256(_encoded(canonical).encode()).hexdigest(),
    })


def selected_release_revision(post_id):
    """Return the complete selected producer generation, or pending (None)."""
    publication = _selected_release_publication(post_id)
    return publication[0] if publication is not None else None


def selected_release_matches(post_id, tweet):
    from x_monitor.attribution import (
        _canonical_reviewed_affiliations, _two_role_fingerprint, _validated_tracked_brand_catalog_snapshot,
    )

    publication = _selected_release_publication(post_id)
    if publication is None:
        return False
    from core.models import TargetedExtractionState

    if TargetedExtractionState.objects.filter(
        post_id=post_id, role="model_release_extraction", prompt_version=TARGETED_RELEASE_REVISION,
        status__in=["pending", "failed"],
    ).exists():
        return False
    catalog = _validated_tracked_brand_catalog_snapshot({
        "revision": str(tweet.get("_classification_catalog_revision") or ""),
        "brands": tweet.get("tracked_brand_catalog"),
    })
    if publication[2][0] == TARGETED_RELEASE_REVISION:
        fingerprint = _targeted_release_fingerprint(Post.objects.get(pk=post_id), tweet, catalog)
    else:
        states = list(PostBrandClassificationState.objects.filter(post_id=post_id).select_related("selected_final_judgment"))
        brands = set(tweet.get("brand_ids") or [])
        complete = _complete_release_publication(post_id)
        if (complete is not None and complete[0]["revision_id"] == publication[0]["revision_id"]
                and states and {state.brand_id for state in states} == brands):
            affiliations = _canonical_reviewed_affiliations(tweet.get("affiliations"))
            base = {key: tweet.get(key) for key in ("text", "english_translation", "context", "source_language", "author_handle")}
            matched = True
            for state in states:
                final = state.selected_final_judgment
                source = {**base, "brand_id": state.brand_id,
                          "affiliations": [row for row in affiliations if row["brand_id"] == state.brand_id]}
                source_hash = hashlib.sha256(json.dumps(source, sort_keys=True, ensure_ascii=False,
                                                         separators=(",", ":")).encode()).hexdigest()
                if (final is None or final.prompt_version not in {row[2] for row in COMPRESSED_CLASSIFIER_SUPPORTED_REVISIONS}
                        or not isinstance(final.changes_json, dict)
                        or final.changes_json.get("feed_input_fingerprint") != source_hash):
                    matched = False
                    break
            if matched:
                return True
        fingerprint = _two_role_fingerprint(tweet, tracked_catalog=catalog)
    return publication[0]["content_fingerprint"] == fingerprint


def _targeted_release_fingerprint(post, tweet, catalog):
    from core.targeted_extraction import _source_urls
    from x_monitor.attribution import _two_role_fingerprint

    campaign = {"release_promotion_excluded": True} if excluded_release_promotion(post, tweet=tweet) else {}
    return hashlib.sha256(_encoded({
        **campaign,
        "feed_input": _two_role_fingerprint(tweet, tracked_catalog={}),
        "author_handle": tweet.get("author_handle"),
        "author_profile": _material_release_profile(tweet.get("author_profile_evidence")),
        "author_affiliations": tweet.get("release_author_affiliations", tweet.get("affiliations", [])),
        "source_urls": sorted(_source_urls(post)),
        "source_evidence_hash": _release_source_hash(post),
    }).encode()).hexdigest()


def _material_release_profile(profile):
    if not isinstance(profile, dict):
        return profile
    return {**profile, "sources": [
        {key: value for key, value in source.items() if key != "observed_at"}
        for source in profile.get("sources", []) if isinstance(source, dict)
    ]}


def _release_source_hash(post):
    parent = Post.objects.filter(pk=post.in_reply_to_id).values_list("text", flat=True).first()
    return hashlib.sha256(_encoded({"text": post.text or "", "quote": post.quoted_text or "",
                                    "parent_id": post.in_reply_to_id, "parent": parent or "",
                                    "is_retweet": post.is_retweet}).encode()).hexdigest()


def classifier_owns_release_extraction(post_id):
    """A selected combined judgment owns release processing even while its evidence is incomplete."""
    from core.models import TargetedExtractionState

    if TargetedExtractionState.objects.filter(
        post_id=post_id, role="model_release_extraction", prompt_version=TARGETED_RELEASE_REVISION,
        status__in=["pending", "failed"],
    ).exists():
        return True
    if PostBrandClassificationState.objects.filter(
        post_id=post_id, selected_final_judgment__stage="final",
        selected_final_judgment__validation_state="validated",
        selected_final_judgment__prompt_version__in=[rev[2] for rev in COMPRESSED_CLASSIFIER_SUPPORTED_REVISIONS],
    ).exists():
        return True
    return selected_release_revision(post_id) is not None


def _complete_release_publication(post_id):
    """Return the exact selected generation and its complete-output manifest.

    Only the atomic combined publisher writes this producer revision. An old
    classification, absent judgment or missing brand is never a valid empty
    release answer. A different selected final produces a different key.
    """
    brands = set(PostBrand.objects.filter(post_id=post_id).values_list("brand_id", flat=True))
    states = list(PostBrandClassificationState.objects.filter(post_id=post_id, brand_id__in=brands).select_related(
        "selected_final_judgment__content_judgment",
        "selected_final_judgment__brand_interpretation_judgment",
    ))
    if not brands or {row.brand_id for row in states} != brands:
        return None
    fingerprints = set()
    revisions = []
    manifest = None
    selected_revisions = None
    for row in states:
        final = row.selected_final_judgment
        if final is None:
            return None
        stages = (final.content_judgment, final.brand_interpretation_judgment, final)
        if any(stage is None for stage in stages):
            return None
        stage_revisions = tuple(stage.prompt_version for stage in stages)
        if (stage_revisions not in COMPRESSED_CLASSIFIER_SUPPORTED_REVISIONS
                or row.prompt_version != stage_revisions[2]
                or (selected_revisions is not None and stage_revisions != selected_revisions)):
            return None
        selected_revisions = stage_revisions
        for stage, prompt in zip(stages, stage_revisions):
            if (stage is None or stage.post_id != post_id or stage.brand_id != row.brand_id
                    or stage.prompt_version != prompt or stage.validation_state != "validated"
                    or stage.revision_id != final.revision_id
                    or stage.input_context_fingerprint != row.input_context_fingerprint):
                return None
        changes = final.changes_json
        if not isinstance(changes, dict) or "release_output" not in changes:
            return None
        selected_manifest = validate_output_manifest(changes["release_output"])
        if manifest is not None and selected_manifest != manifest:
            raise ValueError("classification_release_manifest_conflict")
        manifest = selected_manifest
        fingerprints.add(row.input_context_fingerprint)
        revisions.append((row.brand_id, final.revision_id))
    if len(fingerprints) != 1:
        return None
    fingerprint = fingerprints.pop()
    revision = hashlib.sha256(json.dumps(
        {"post_id": post_id, "fingerprint": fingerprint, "finals": sorted(revisions)},
        sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()
    return {"revision_id": revision, "content_fingerprint": fingerprint}, manifest, selected_revisions


def _selected_release_publication(post_id):
    """Select the latest complete release output, including release-only results."""
    complete = _complete_release_publication(post_id)
    partial = (PostBrandClassificationJudgment.objects.filter(
        post_id=post_id, stage="content", selector_version="pulse-release-only-v1",
        validation_state="release_only",
    ).order_by("-created_at", "-pk").first())
    if partial is None:
        return complete
    if complete is not None:
        complete_times = list(PostBrandClassificationState.objects.filter(post_id=post_id).values_list(
            "selected_final_judgment__created_at", flat=True,
        ))
        if complete_times and all(value is not None and value >= partial.created_at for value in complete_times):
            return complete
    metadata = partial.changes_json
    brands = sorted(PostBrand.objects.filter(post_id=post_id).values_list("brand_id", flat=True))
    revisions = next((row for row in COMPRESSED_CLASSIFIER_SUPPORTED_REVISIONS
                      if row[0] == partial.prompt_version), None)
    targeted = partial.prompt_version == TARGETED_RELEASE_REVISION
    if targeted:
        revisions = (TARGETED_RELEASE_REVISION,) * 3
    fingerprint = partial.input_context_fingerprint
    expected_metadata = {"release_output", "brand_ids", "selection", "source_evidence_hash"} if targeted else {"release_output", "brand_ids"}
    if (not isinstance(metadata, dict) or set(metadata) != expected_metadata
            or metadata["brand_ids"] != brands or partial.brand_id not in brands
            or revisions is None or partial.provider_role != (
                "targeted-release" if targeted else "classifier-release"
            )
            or partial.contract_version != "pulse-release-only-v1"
            or partial.taxonomy_version != "pulse-release-only-v1"
            or partial.canonical_judgment != {} or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
            or (targeted and (not isinstance(metadata["selection"], str) or not 1 <= len(metadata["selection"]) <= 128))):
        return complete
    producer = "targeted-release-v1" if targeted else "pulse-release-only-v1"
    revision_payload = {"post_id": post_id, "fingerprint": fingerprint, "producer": producer}
    if targeted:
        revision_payload["selection"] = metadata["selection"]
    expected_revision = hashlib.sha256(_encoded(revision_payload).encode()).hexdigest()
    if partial.revision_id != expected_revision:
        return complete
    manifest = validate_output_manifest(metadata["release_output"])
    return {"revision_id": partial.revision_id, "content_fingerprint": fingerprint}, manifest, revisions


def _saved_locator(post):
    if post is None:
        return None
    for value in (post.tweet_url, post.tweet_twitter_url):
        try:
            url = urlsplit(value or "")
            if url.scheme in {"https", "http"} and url.hostname and not url.username and not url.password:
                return value
        except ValueError:
            continue
    return None


def _original_report_details(post, text, finding, limits):
    from core.release_reporting_windows import source_offer_start
    from core.reported_hosted_model_versions import reported_hosted_version
    from core.shared_vocabulary import resolve_time_zone

    if post.is_retweet or post.text != text:
        return finding
    finding = reported_hosted_version(post.pk, text, finding, limits)
    date = source_offer_start(finding, text, post.created_at, limits)
    # The source wording survives a partially initialized reference catalogue.
    # A derived local date may be published only with its registered zone.
    if not date or resolve_time_zone(date["event_timezone"]) is None:
        return finding
    # A verifier may already have selected the temporal sentence before its
    # original author's clock was available. Complete that same fact in place.
    facts = tuple(a for a in finding["assertions"] if not all(
        a[key] == date[key] for key in ("claim_kind", "source_locator", "source_excerpt")
    )) + (date,)
    key = finding_identity({"kind": "post", "id": post.pk}, assertions=facts,
                           **{k: finding[k] for k in ("observed_name", "version", "variant")})
    return {**finding, "assertions": facts, "finding_key": key}


def _source_bound_findings(post, tweet, findings):
    if not findings:
        return []
    from core.publisher_accounts import company_attribution_needs_brand_evidence
    from x_monitor.compressed_classifier import RELEASE_LIMITS, sources

    passages = {row["id"]: row["text"] for row in sources({
        "source_text": tweet["text"], "english_translation": tweet.get("english_translation"),
        "context": tweet.get("context") or [],
    })}
    related_ids = {value for value in (post.in_reply_to_id, post.quoted_status_id_id) if value}
    related = {row.pk: row for row in Post.objects.filter(pk__in=related_ids).only("tweet_id", "tweet_url", "tweet_twitter_url")}
    locators = {"post": _saved_locator(post), "translation": _saved_locator(post)}
    links = source_reference_links(post.text, post.entities)
    relationship_passages = None
    quote_locators = set()
    context = tweet.get("context") or []
    for index, row in enumerate(context):
        if not isinstance(row, dict):
            continue
        locator = f"context_{index}"
        provenance = row.get("provenance")
        if provenance == "stored_quote":
            quote_locators.add(locator)
        post_id = post.in_reply_to_id if provenance == "local_parent" else (
            post.quoted_status_id_id if provenance == "stored_quote" else None
        )
        locators[locator] = _saved_locator(related.get(post_id))
    quote_title = (post.quoted_text or "").partition("\n")[0].strip() if post.is_quote else ""
    bound = []
    for finding in findings:
        assertions = finding["assertions"]
        expected_key = finding_identity({"kind": "post", "id": post.pk}, assertions=assertions,
            **{key: finding[key] for key in ("observed_name", "version", "variant")})
        if finding["finding_key"] != expected_key:
            raise ValueError("classification_release_source_identity_mismatch")
        finding = _original_report_details(post, passages["post"], finding, RELEASE_LIMITS)
        assertions = finding["assertions"]
        mapped = []
        for assertion in assertions:
            key = assertion["source_locator"]
            if key not in passages or assertion["source_excerpt"] not in passages[key]:
                raise ValueError("classification_release_evidence_not_supplied")
            mapped.append({**assertion, "source_locator": locators.get(key)})
        profile = finding.get("publisher_profile")
        if profile is not None and profile != tweet.get("author_profile_evidence"):
            raise ValueError("classification_publisher_profile_not_supplied")
        issuer = finding.get("issuer_evidence")
        if issuer is not None:
            key = issuer["source_locator"]
            if key not in passages or issuer["source_excerpt"] not in passages[key]:
                raise ValueError("classification_issuer_evidence_not_supplied")
            issuer = {**issuer, "source_locator": locators.get(key)}
        family = finding.get("family_evidence")
        if family is not None:
            key = family["source_locator"]
            if key not in passages or family["source_excerpt"] not in passages[key]:
                raise ValueError("classification_family_evidence_not_supplied")
            family = {**family, "source_locator": locators.get(key)}
        lineage = []
        for relation in finding.get("lineage_evidence", []):
            key = relation["source_locator"]
            if key not in passages or relation["source_excerpt"] not in passages[key]:
                raise ValueError("classification_lineage_evidence_not_supplied")
            lineage.append({**relation, "source_locator": locators.get(key)})
        optional = {"issuer_evidence", "lineage_evidence", "family_evidence", "reference_evidence",
                    "relationship_evidence", "reporting_window"}
        output = {key: value for key, value in finding.items() if key not in optional}
        output["assertions"] = mapped
        name = finding["observed_name"]
        window = finding.get("reporting_window")
        if isinstance(window, dict) and window.get("source_locator") == "post" and locators["post"]:
            from core.release_reporting_windows import reported_interval

            bound_window = {**window, "source_locator": locators["post"]}
            if reported_interval(bound_window, output, post) is not None:
                output["reporting_window"] = bound_window
        references = finding.get("reference_evidence")
        if locators["post"] and isinstance(references, list) and len(references) <= RELEASE_LIMITS.max_assertions:
            confirmed = {}
            for row in references:
                if (isinstance(row, dict) and set(row) == {"role", "url", "source_locator", "source_excerpt"}
                        and row["source_locator"] == "post" and isinstance(row["source_excerpt"], str)
                        and len(row["source_excerpt"]) <= RELEASE_LIMITS.max_text_chars
                        and source_reference_supported(name, row, post.text, links)):
                    bound_reference = {**row, "source_locator": locators["post"]}
                    confirmed[_encoded(bound_reference)] = bound_reference
            if confirmed:
                output["reference_evidence"] = list(confirmed.values())
        relations = finding.get("relationship_evidence")
        if isinstance(relations, list) and len(relations) <= RELEASE_LIMITS.max_assertions:
            if relations and relationship_passages is None:
                from core.product_release_dossiers import reported_relationship_passages

                relationship_passages = reported_relationship_passages(post)
            confirmed = {}
            for row in relations:
                key = row.get("source_locator") if isinstance(row, dict) else None
                locator = locators.get(key) if isinstance(key, str) else None
                if (locator and relationship_is_source_supported(name, row, passages.get(key))
                        and any(relationship_is_source_supported(name, row, text)
                                for text in relationship_passages.get(locator, ()))):
                    relation = {**row, "source_locator": locator}
                    confirmed[_encoded(relation)] = relation
            if confirmed:
                output["relationship_evidence"] = list(confirmed.values())
        # In this heading the new item is the generation capability.
        if (
            finding["novelty"] == "new_release" and name and assertions
            and re.fullmatch(
                rf"Introducing [^.!?\n]{{1,90}} generation with {re.escape(name)}[.!]?",
                quote_title, re.IGNORECASE,
            )
            and all(row["source_locator"] in quote_locators and row["source_excerpt"] == quote_title
                    for row in assertions)
        ):
            output["novelty"] = "availability_update"
        if issuer is not None:
            output["issuer_evidence"] = issuer
            if (issuer["relation"] == "attributed_party" and output["brand_id"]
                    and company_attribution_needs_brand_evidence(
                        post, output["observed_name"], issuer, output["brand_id"],
                    )):
                output["brand_id"] = None
        if lineage:
            output["lineage_evidence"] = lineage
        if family is not None:
            output["family_evidence"] = family
        bound.append(output)
    omit_shared_reference_urls(bound)
    return bound


def named_weights_passages(post, finding):
    """Locate the source's weights availability statement for this exact offering."""
    name = finding["observed_name"]
    version = finding.get("version")
    if not name or post.is_retweet or (version and version.casefold() not in name.casefold()):
        return
    locator = _saved_locator(post)
    if not locator:
        return
    label = re.escape(name.casefold())
    variant = finding.get("variant")
    if variant and variant.casefold() not in name.casefold():
        label += r"\s*\(\s*" + re.escape(variant.casefold()) + r"\s*\)"
    title = re.compile(r"(?<![a-z0-9.-])" + label + r"(?![a-z0-9.-])")
    source = post.text or ""
    for row in finding["assertions"]:
        excerpt = row["source_excerpt"]
        if (row["source_locator"] == locator and row["claim_kind"] == "availability"
                and row.get("access_channel") == "weights" and excerpt and source.count(excerpt) == 1
                and title.search(unicodedata.normalize("NFKC", excerpt).casefold())):
            yield excerpt


def _weights_checkout_repository(post, finding, findings):
    """Follow a named weights announcement to its checkout before the next offering."""
    from core.product_identity_locks import hf_offering_key
    from core.product_release_github_readme import _clone_urls
    from core.product_verification import _repo_from_hf_url
    from core.release_publisher_recovery import _urls

    excerpts = tuple(named_weights_passages(post, finding))
    if not excerpts:
        return None
    name = finding["observed_name"]
    key = hf_offering_key(name)
    siblings = [other for other in findings if other is not finding]
    if any(hf_offering_key(alias) == key for other in siblings for alias in source_release_names(post, other)):
        return None

    source = post.text
    locator = _saved_locator(post)
    starts = [
        match.start() for other in siblings for row in other["assertions"]
        if row["source_locator"] == locator and row["source_excerpt"]
        for match in re.finditer(re.escape(row["source_excerpt"]), source)
    ]
    repos = set()
    for excerpt in excerpts:
        start = source.index(excerpt) + len(excerpt)
        end = min((position for position in starts if position >= start), default=len(source))
        for line in source[start:end].splitlines():
            if _clone_urls(line):
                repos.update(repo for url in _urls({"text": line, "entities": post.entities})
                             if (repo := _repo_from_hf_url(url)))
    if len(repos) == 1 and repos == offering_hf_repositories(post, name):
        return repos.pop()
    return None


def _bind_multiple_offering_repositories(post, findings):
    """Carry a uniquely cited native target with the corresponding finding."""
    if len(findings) < 2:
        return
    selected = []
    for finding in findings:
        candidate = finding.get("candidate_repo_id")
        if not candidate and finding["category"] in MODEL_CATEGORIES:
            candidate = next(iter(own_hf_repository_links(post, finding)), None)
            if not candidate:
                candidate = _weights_checkout_repository(post, finding, findings)
        selected.append(candidate)
    counts = Counter(repo.casefold() for repo in selected if repo)
    for finding, repo in zip(findings, selected, strict=True):
        if repo and not finding.get("candidate_repo_id") and counts[repo.casefold()] == 1:
            finding["candidate_repo_id"] = repo


def _record_repository_handoff(post, findings):
    """Keep the exact model target or its stop reason in the selected finding."""
    from core.product_release_acquisition import _pulse_finding_allows_repository_search

    pending = [finding for finding in findings
               if finding["category"] in MODEL_CATEGORIES and not finding.get("candidate_repo_id")]
    if not pending:
        return
    post_repos = _post_hf_repository_links(post)
    for finding in pending:
        if not _pulse_finding_allows_repository_search(finding):
            finding["repository_stop_reason"] = "repository_search_ineligible"
            continue
        if len(findings) == 1:
            linked = finding_hf_repository_links(post, finding)
            candidates = linked | printed_hf_repositories(post, finding)
            if len({repo.casefold() for repo in candidates}) == 1:
                finding["candidate_repo_id"] = min(candidates)
                continue
        finding["repository_stop_reason"] = (
            "no_unique_repository_for_finding" if post_repos else "no_exact_hf_model_link_in_post"
        )


def _source_alias_excerpt(left, right, locator, source_text):
    """Return literal naming evidence cited by both selected findings."""
    names = left["observed_name"], right["observed_name"]
    excerpts = [
        {assertion["source_excerpt"] for assertion in finding["assertions"]
         if assertion["source_locator"] == locator
         and assertion["source_excerpt"] in source_text
         and same_release_names(*names, assertion["source_excerpt"])}
        for finding in (left, right)
    ]
    return min(excerpts[0] | excerpts[1], key=lambda text: (len(text), text)) if all(excerpts) else None


def _quoted_alias_excerpt(post, left, right, report_locator, quote_locator):
    """Keep literal quote evidence paired with both source-backed names."""
    excerpts = set()
    for finding, other in ((left, right), (right, left)):
        other_name = re.escape(other["observed_name"])
        if not any(
            re.search(rf"(?<!\w){other_name}(?![\w-]|[.]\w)", assertion["source_excerpt"], re.IGNORECASE)
            and (
                (report_locator and assertion["source_locator"] == report_locator
                 and assertion["source_excerpt"] in (post.text or ""))
                or (assertion["source_locator"] == quote_locator
                    and assertion["source_excerpt"] in post.quoted_text)
            )
            for assertion in other["assertions"]
        ):
            continue
        excerpts.update(
            assertion["source_excerpt"]
            for assertion in finding["assertions"]
            if assertion["source_locator"] == quote_locator
            and assertion["source_excerpt"] in post.quoted_text
            and same_release_names(left["observed_name"], right["observed_name"], assertion["source_excerpt"])
        )
    return min(excerpts, key=lambda text: (len(text), text)) if excerpts else None


def source_release_names(post, finding):
    """Return the selected name and any equivalent name still proved by the Post."""
    name = finding.get("observed_name")
    alias = finding.get("alias_evidence")
    if not isinstance(alias, Mapping):
        return (name,) if name else ()
    alternate = alias.get("observed_name")
    excerpt = alias.get("source_excerpt")
    locator = alias.get("source_locator")
    if (
        excerpt and same_release_names(name, alternate, excerpt)
        and (
            (locator and locator == _saved_locator(post) and excerpt in (post.text or ""))
            or (post.is_quote and excerpt in (post.quoted_text or "")
                and (locator is None or locator == _saved_locator(post.quoted_status_id)))
        )
        and any(
            row["source_locator"] == locator and row["source_excerpt"] == excerpt
            for row in finding.get("assertions", ())
        )
    ):
        return name, alternate
    return (name,) if name else ()


def _merge_release_aliases(source, left, right, locator, excerpt):
    # Stable across the two ways a report writes a name and its expansion.
    primary, alias = sorted((left, right), key=lambda row: (len(row["observed_name"]), row["observed_name"].casefold()))
    combined = dict(primary)
    if any(primary[field] != alias[field] for field in ("version", "variant", "novelty")):
        return None
    for field in ("brand_id", "brand_candidate_id", "candidate_repo_id", "publisher_profile"):
        if primary.get(field) and alias.get(field) and primary[field] != alias[field]:
            return None
        if alias.get(field) and not primary.get(field):
            combined[field] = alias[field]
    if combined["brand_id"] and combined["brand_candidate_id"]:
        return None
    categories = {row["category"] for row in (primary, alias) if row["category"]}
    combined["category"] = categories.pop() if len(categories) == 1 else None
    for field in ("lineage_evidence", "family_evidence", "reference_evidence", "relationship_evidence"):
        # Keep relation-bearing findings until their subject can be independently verified.
        if primary.get(field) != alias.get(field):
            return None
    primary_issuer = primary.get("issuer_evidence")
    alias_issuer = alias.get("issuer_evidence")
    if primary_issuer and alias_issuer and any(
        primary_issuer.get(field) != alias_issuer.get(field)
        for field in ("relation", "observed_name", "observed_handle")
    ):
        return None
    if alias_issuer and not primary_issuer:
        combined["issuer_evidence"] = alias_issuer
    # Preserve the actual names in the field that records source wording.
    assertions = {_encoded(row): row for finding in (primary, alias) for row in finding["assertions"]}
    combined["assertions"] = tuple(assertions[key] for key in sorted(assertions))
    combined["alias_evidence"] = {
        "observed_name": alias["observed_name"], "source_locator": locator, "source_excerpt": excerpt,
    }
    combined["finding_key"] = finding_identity(
        source, observed_name=combined["observed_name"], version=combined["version"],
        variant=combined["variant"], assertions=combined["assertions"],
    )
    return combined


def _collapse_cited_release_aliases(post, findings):
    if len(findings) < 2:
        return findings
    report_locator = _saved_locator(post)
    has_quote = post.is_quote and bool(post.quoted_text)
    quote_locator = _saved_locator(post.quoted_status_id) if has_quote else None
    source = {"kind": "post", "id": post.pk}
    pairs = {}
    for (first, left), (second, right) in combinations(enumerate(findings), 2):
        if not left["observed_name"] or not right["observed_name"]:
            continue
        locator = report_locator
        excerpt = _source_alias_excerpt(left, right, locator, post.text or "") if locator else None
        if not excerpt and has_quote:
            locator = quote_locator
            excerpt = _quoted_alias_excerpt(post, left, right, report_locator, locator)
        if excerpt:
            merged = _merge_release_aliases(source, left, right, locator, excerpt)
            if merged:
                pairs[first, second] = merged
    matches = Counter(index for pair in pairs for index in pair)
    replacements, removed = {}, set()
    for (first, second), merged in pairs.items():
        if matches[first] == matches[second] == 1:
            replacements[first] = merged
            removed.add(second)
    return [replacements.get(index, row) for index, row in enumerate(findings) if index not in removed]


def prepare_publication_findings(*, post, tweet, result, previous_manifest=None):
    """Bind the complete answer once, before its final judgment is persisted."""
    if (result.get("release_findings_version") != SCHEMA
            or not isinstance(result.get("release_findings"), (tuple, list))):
        raise ValueError("classification_release_findings_missing")
    if excluded_release_promotion(post, result.get("promoted_subjects")):
        return [], _output_manifest([])
    findings = _source_bound_findings(post, tweet, result["release_findings"])
    _bind_multiple_offering_repositories(post, findings)
    findings = _collapse_cited_release_aliases(post, findings)
    if tweet.get("_cited_access_page") is not None:
        from core.product_release_access_pages import with_access_finding
        from x_monitor.compressed_classifier import RELEASE_LIMITS

        findings = with_access_finding(post, tweet["_cited_access_page"], findings, limit=RELEASE_LIMITS.max_findings)
    # A retry of an immutable older generation must reproduce its entire packet.
    if previous_manifest is not None and _output_manifest(findings) == previous_manifest:
        return findings, previous_manifest
    _record_repository_handoff(post, findings)
    return findings, _output_manifest(findings)


def _quoted_lab_publisher(name, publisher, excerpt):
    """Keep the source spelling when an attributed model names its lab in an appositive."""
    if not name or not isinstance(publisher, str) or not publisher:
        return None
    phrase = re.match(re.escape(name) + r",\s+from ([^,;!?\n]{2,140}),", excerpt, re.IGNORECASE)
    if not phrase:
        return None
    quoted = phrase.group(1).strip()
    without_possessive = re.sub(r"(?<=\w)['’]s(?=\s)", "", quoted, flags=re.IGNORECASE)
    return quoted if without_possessive.casefold() == publisher.strip().casefold() else None


def _named_launch_publishers(name, excerpt):
    party = r"[A-Z][\w.'’&-]*(?: [\w.'’&-]+){0,5}?"
    verb = r"(?:released|launched|introduced|announced|open[- ]sourced)"
    auxiliary = r"(?:(?:has|have) |(?P<negative_aux>hasn['’]t|haven['’]t) )?"
    return {
        (match["party"], (match["handle"] or "").casefold())
        for match in re.finditer(
            rf"(?:^|(?<=[.!?\n]))[ \t]*(?P<party>{party})"
            rf"(?: \(@(?P<handle>[A-Za-z0-9_]{{1,15}})\))?"
            rf" (?i:{auxiliary}(?P<negative>not )?(?:just )?{verb} {re.escape(name)})(?![\w-])",
            excerpt,
        )
        if not (match["negative_aux"] or match["negative"])
        and match["party"].casefold() not in {"i", "we", "our team", "the team", "they", "it"}
    }


def _own_model_selector_launch(name, excerpt):
    """Bind the author's just-available model to its literal selector name."""
    return bool(excerpt and re.fullmatch(
        r"Our (?:latest|new) (?:flagship|model)(?: for [^.!?\n]{1,90})? "
        r"is now live (?:across|in|on) [^.!?\n]{1,100}\.\s+"
        rf"(?:Pick|Select) {re.escape(name)} in the model selector\.?",
        excerpt.strip(), flags=re.IGNORECASE,
    ))


def _source_author_statement(name, excerpt):
    """Recognize a direct announcement or a first-person release statement."""
    from core.release_publisher_recovery import _announcement_title

    if not excerpt:
        return False
    visible = re.sub(r'["“][^"”]*["”]', "", excerpt)
    first_person_release = (
        r"\b(?:we|i|our team)\s+(?:have\s+|are\s+|just\s+)*"
        r"(?:release[ds]?|releasing|launch(?:ed|ing)?|introduc(?:e|ed|ing)|open[- ]source[ds]?)"
    )
    if not name:
        return bool(re.search(first_person_release + r"\b", visible, re.IGNORECASE))
    if _announcement_title(visible, name) or _own_model_selector_launch(name, visible):
        return True
    offering = re.escape(name)
    if re.search(
        rf"{first_person_release}\s+(?:our\s+)?{offering}(?![\w-])"
        rf"|{offering}\s+we\s+released\b"
        rf"|(?:我们|我們)\s*(?:正式)?(?:发布|發布|推出|开源|開源)\s*{offering}",
        visible,
        re.IGNORECASE,
    ):
        return True
    return bool(re.match(
        rf"(?i)\s*(?:a quick update on|update on)\s+{offering}\s*[:—-]",
        visible,
    ))


def cited_release_sentence(post_text, name, publisher, handle, version=None):
    """Bind the named publisher to its version or introduced companion in one sentence."""
    if not all(isinstance(value, str) and value for value in (post_text, name, publisher, handle)):
        return None
    if cited_publisher_handle(publisher, post_text) != handle.casefold():
        return None
    attribution = (re.escape(publisher) + r"\s*\(@" + re.escape(handle) + r"\)"
                   + r"(?:, [^,;!?\n]{1,100},)?\s+")
    if name.casefold() == publisher.casefold() and version:
        if not isinstance(version, str) or not re.fullmatch(r"\d+(?:\.\d+){1,3}", version):
            return None
        predicate = r"(?:released|shipped|launched)\s+version\s+" + re.escape(version) + r"(?!\w|\.\d)"
    else:
        predicate = (r"(?:(?:released|shipped|launched)\s+version\s+\d+(?:\.\d+){1,3}\b"
                     r"[^;!?\n]{0,250}?\band introducing\s+|(?:introduced|launched|released)\s+)"
                     + re.escape(name) + r"(?![\w-])")
    statements = re.split(r"(?<=[.!?])\s+(?=[A-Z])|\n+", post_text)
    matches = [s.strip() for s in statements if re.match(attribution + predicate, s.strip(), re.I)]
    return matches[0] if len(matches) == 1 else None


def _cited_launch_profile(issuer, name, handle, profile):
    from core.release_publisher_recovery import _announcement_title

    if (not isinstance(profile, dict) or not name or not handle
            or (profile.get("handle") or "").casefold() != handle.casefold()
            or not _announcement_title(issuer.get("source_excerpt"), name)):
        return None
    display = profile.get("display_name")
    if isinstance(display, str) and display.strip() and any(
        re.fullmatch(r"account:[0-9]+:display_name", source.get("id", ""))
        and source.get("text") == display for source in profile.get("sources", ())
    ):
        return display.strip()
    return None


def replay_official_selector_publisher(finding, post):
    """Recover an official native author's exact self-announcement from a saved assertion."""
    from core.models import BrandAccount

    name = finding.get("observed_name")
    locator = _saved_locator(post)
    if (
        not name or not locator or post.is_retweet or finding.get("issuer_evidence")
        or not post.author_id or not str(post.native_author_id or "").isdecimal()
    ):
        return finding
    direct = {
        row["source_excerpt"] for row in finding.get("assertions", ())
        if row["source_locator"] == locator and row["source_excerpt"] in (post.text or "")
        and _own_model_selector_launch(name, row["source_excerpt"])
    }
    if len(direct) != 1:
        return finding
    official = BrandAccount.objects.filter(
        account_id=post.author_id, account__data_source_id="x",
        account__author_id=post.native_author_id, role_id="official", brand__is_sentinel=False,
    )
    if len(list(official.values_list("brand_id", flat=True)[:2])) != 1:
        return finding
    return {**finding, "issuer_evidence": {
        "relation": "source_author", "observed_name": None,
        "source_excerpt": direct.pop(), "source_locator": locator,
    }}


def replay_compressed_publisher(finding, post):
    finding = replay_official_selector_publisher(finding, post)
    name = finding.get("observed_name")
    locator = _saved_locator(post)
    if (
        not name or not locator or post.is_retweet or finding.get("issuer_evidence")
        or finding.get("category") not in MODEL_CATEGORIES
        or finding.get("novelty") not in {"new_release", "historical_release"}
    ):
        return finding
    # Read the complete clause so a selected excerpt cannot trim away its subject.
    text = post.text or ""
    pattern = (
        r"(?:^|[，。！？；\n])[ \t]*"
        r"(?P<statement>(?P<label>[\u3400-\u9fff]{2,12})[ \t]+"
        r"[0-9]{1,2}[ \t]*月[ \t]*[0-9]{1,2}[ \t]*日[ \t]*刚发布的[ \t]*"
        rf"{re.escape(name)})(?=[ \t]*(?:[，。！？；\n]|$))"
    )
    citations = {
        (match["label"], excerpt)
        for match in re.finditer(pattern, text, re.IGNORECASE)
        for row in finding["assertions"]
        if row["claim_kind"] in {"release_report", "source_stated_release"}
        and row["source_locator"] == locator
        and (excerpt := row["source_excerpt"]) in text and match["statement"] in excerpt
    }
    if len(citations) != 1:
        return finding

    from core.smart_identifier import brand_label_candidates

    label, excerpt = citations.pop()
    if len(list(brand_label_candidates(label).values_list("pk", flat=True).distinct()[:2])) != 1:
        return finding
    return {**finding, "issuer_evidence": {
        "relation": "attributed_party", "observed_name": label,
        "source_excerpt": excerpt, "source_locator": locator,
    }}


def replay_saved_publisher(finding, post):
    """Project a missing issuer from this selected packet and its saved source observation."""
    name = finding.get("observed_name")
    if not post or not name or post.is_retweet:
        return finding
    locator = _saved_locator(post)
    if not locator:
        return finding
    issuer = finding.get("issuer_evidence") or {}
    witnesses = {a["source_excerpt"] for a in finding.get("assertions", ())
                 if a.get("source_locator") == locator and a.get("source_excerpt") in (post.text or "")}
    issuer_excerpt = issuer.get("source_excerpt")
    if (issuer.get("relation") == "attributed_party" and issuer.get("source_locator") == locator
            and issuer_excerpt and issuer_excerpt in (post.text or "")):
        witnesses.add(issuer_excerpt)
    subjects = {(publisher, handle, quote) for quote in witnesses
                for publisher, handle in _named_launch_publishers(name, quote)}
    named_publishers = {(publisher, handle) for publisher, handle, _ in subjects}
    if issuer.get("relation") == "attributed_party" and issuer.get("observed_name"):
        if not issuer.get("observed_handle") and len(named_publishers) == 1:
            publisher, handle, quote = min(subjects)
            if (handle and handle != (post.author_handle or "").casefold()
                    and publisher.casefold() == issuer["observed_name"].casefold()
                    and cited_publisher_handle(publisher, post.text, offering=name) == handle):
                return {**finding, "issuer_evidence": {
                    **issuer, "observed_handle": handle, "source_excerpt": quote, "source_locator": locator,
                }}
        if (finding.get("category") == "other"
                and not issuer.get("observed_handle") and issuer.get("source_locator") == locator
                and issuer_excerpt and issuer_excerpt in (post.text or "")):
            handle = cited_publisher_handle(issuer["observed_name"], post.text)
            quote = cited_release_sentence(post.text, name, issuer["observed_name"], handle, finding.get("version"))
            if quote and handle != (post.author_handle or "").casefold():
                return {**finding, "issuer_evidence": {**issuer, "observed_handle": handle, "source_excerpt": quote}}
        return finding
    if len(named_publishers) == 1:
        pub, handle, quote = min(subjects)
        if handle != (post.author_handle or "").casefold():
            output = {**finding, "issuer_evidence": {"relation": "attributed_party", "observed_name": pub,
                      **({"observed_handle": handle} if handle else {}),
                      "source_excerpt": quote, "source_locator": locator}}
            if issuer.get("relation") == "source_author":
                # Author-based hints do not survive a different source-backed issuer.
                output["brand_id"] = None
                output.pop("publisher_profile", None)
            return output
    if not issuer and not subjects:
        return replay_compressed_publisher(finding, post)
    if issuer.get("relation") == "source_author" and (
        len(named_publishers) > 1
        or not _source_author_statement(name, issuer.get("source_excerpt"))
    ):
        output = {**finding, "issuer_evidence": None, "brand_id": None}
        output.pop("publisher_profile", None)
        return output
    if issuer.get("observed_name"):
        return finding
    if (subjects or issuer.get("relation") != "source_author" or issuer.get("source_excerpt") not in witnesses
            or issuer.get("source_locator") != locator or not post.author_id or not post.author_name
            or not str(post.native_author_id or "").isdecimal()
            or str(post.native_author_id) != str(post.author.author_id)):
        return finding
    profile = {"handle": post.author_handle, "display_name": post.author_name, "domains": [],
               "sources": [{"id": f"account:{post.native_author_id}:display_name", "text": post.author_name}]}
    if post.author_description:
        profile["sources"].append({"id": f"post:{post.pk}:author_description", "text": post.author_description[:2048]})
    if _cited_launch_profile(issuer, name, post.author_handle, profile):
        return {**finding, "issuer_evidence": {**issuer, "observed_name": post.author_name},
                "publisher_profile": profile}
    return finding


def _targeted_lineage(relations, child, passages, limits):
    """Recover a short citation only from one explicit, directional source sentence."""
    from core.product_release_lineage import _supports_relation, name_pattern, quoted_parent_spelling

    supported = []
    if not child or not isinstance(relations, list) or len(relations) > limits.max_assertions:
        return supported
    for relation in relations:
        if not isinstance(relation, dict):
            continue
        parent = relation.get("parent_observed_name")
        quote = relation.get("source_excerpt")
        kind = relation.get("relationship_kind")
        if (kind not in ("new_version", "finetune", "adapter", "quantized", "merge")
                or not isinstance(parent, str) or not parent.strip() or len(parent) > limits.max_text_chars
                or not isinstance(quote, str) or not quote.strip()):
            continue
        matches = [key for key, text in passages.items() if quote in text]
        if len(matches) != 1:
            continue
        locator = matches[0]
        if not re.search(name_pattern(parent), quote):
            # Prefer the publisher's literal name, including an independently verified alias.
            parent = quoted_parent_spelling(parent, quote) or parent
        if not re.search(name_pattern(child), quote) or not re.search(name_pattern(parent), quote):
            sentences = re.split(r"(?<=[.!?])\s+|[\r\n]+", passages[locator])
            candidates = [line for line in sentences if quote in line and child in line and parent in line
                          and _supports_relation({**relation, "parent_observed_name": parent, "source_excerpt": line}, child)]
            if len(candidates) != 1:
                continue
            quote = candidates[0]
        item = {"relationship_kind": kind, "parent_observed_name": parent,
                "source_locator": locator, "source_excerpt": quote}
        if len(quote) <= limits.max_text_chars and item not in supported:
            supported.append(item)
    return supported


def _versioned_handle_name(excerpt, name, handle):
    """Keep the contiguous publisher handle when the extracted name is just a version."""
    if (not isinstance(name, str) or not isinstance(handle, str) or not isinstance(excerpt, str)
            or not re.fullmatch(r"[A-Za-z0-9_]{1,15}", handle.lstrip("@"))
            or not re.fullmatch(r"v?\d+(?:\.\d+)+(?: [A-Za-z0-9-]+){0,3}", name)):
        return name
    pattern = r"(?<![\w@])@(" + re.escape(handle.lstrip("@")) + r" " + re.escape(name) + r")(?![\w.-])"
    matches = list(re.finditer(pattern, excerpt, re.IGNORECASE))
    return matches[0][1] if len(matches) == 1 else name


def _quote_matches(passages, excerpt):
    from core.product_release_findings import visible_version_text

    words = visible_version_text(excerpt).strip().split()
    # Restore the literal source span, tolerating only whitespace and an
    # invisible break after a decimal point between two digits.
    def word_pattern(word):
        return r"\u200b?".join(re.escape(part) for part in re.split(r"(?<=\d\.)(?=\d)", word))
    pattern = re.compile(r"\s+".join(word_pattern(word) for word in words))
    return [(key, match) for key, text in passages.items() for match in pattern.finditer(text)]


def _offering_quote(
    post: Post, passages: dict[str, str], record: Mapping[str, Any],
) -> tuple[str, str, str | None]:
    """Recover an offering name and its literal supporting source span."""
    excerpt = record.get("source_excerpt")
    name = record.get("model_name") or None
    if not isinstance(excerpt, str) or not excerpt.strip():
        raise ValueError("targeted_release_excerpt_missing")
    if name is not None and not isinstance(name, str):
        raise ValueError("targeted_release_name_not_in_excerpt")
    from core.product_release_findings import visible_version_text
    from core.targeted_extraction import _URL_PATTERN

    matches = _quote_matches(passages, excerpt)
    if len(matches) != 1:
        raise ValueError("targeted_release_excerpt_ambiguous")
    key, match = matches[0]
    original = match.group()
    # A repository slug printed in a URL can belong to a different offering.
    quoted_prose = _URL_PATTERN.sub(" ", original)
    if not name or name in quoted_prose or name in visible_version_text(quoted_prose):
        return key, original, name
    # A standalone offering title followed immediately by the quoted release
    # sentence can carry the name. Never reach across intervening commentary.
    heading = re.search(r"(?:^|\n)[ \t]*(" + re.escape(name)
                        + r"(?: is here| is out)?[.!:]?[ \t]*\n\s*)\Z", passages[key][:match.start()])
    if heading:
        return key, passages[key][heading.start(1):match.end()], name
    if key == "post" and (title := _linked_repository_title(post, original, record)):
        return key, original, title
    raise ValueError("targeted_release_name_not_in_excerpt")


def _linked_repository_title(post: Post, excerpt: str, record: Mapping[str, Any]) -> str | None:
    """Recover a literal offering title from its own linked repository block."""
    from core.product_verification import _repo_from_hf_url
    from core.release_publisher_recovery import _offering_key, _urls

    candidate = record.get("candidate_repo_id")
    if not isinstance(candidate, str) or _repo_from_hf_url(f"https://huggingface.co/{candidate}") != candidate:
        return None
    namespace, basename = candidate.split("/")
    if record.get("model_name", "").casefold() != basename.casefold():
        return None

    lines = [line.strip() for line in excerpt.splitlines() if line.strip()]
    heading = re.compile(r"([\w .-]+) \(([^()]+)\)")
    if len(lines) < 2 or (title := heading.fullmatch(lines[0])) is None:
        return None
    name, publisher = title.groups()
    if re.sub(r"[\W_]+", "", publisher.casefold()) != re.sub(r"[\W_]+", "", namespace.casefold()):
        return None
    if not _offering_key(basename).startswith(_offering_key(name) + "-"):
        return None

    # Titles and links paired with multiple offerings cannot identify which
    # one the repository describes. Require a standalone link in this block.
    matching_titles = [
        match.group(1)
        for line in (post.text or "").splitlines()
        if (match := heading.fullmatch(line.strip())) and
        (_offering_key(basename) + "-").startswith(_offering_key(match.group(1)) + "-")
    ]
    link = re.fullmatch(r"(?:🔗\s*)?(https?://[^\s<>]+)", lines[-1])
    if matching_titles != [name] or link is None or any(heading.fullmatch(line) for line in lines[1:-1]):
        return None
    if any(re.search(r"\b(?:teacher|base model|comparison|comparator|reference)\b", line, re.IGNORECASE)
           for line in lines[1:-1]):
        return None
    linked_repos = {
        repo.casefold()
        for url in _urls({"text": excerpt, "entities": post.entities})
        if (repo := _repo_from_hf_url(url))
    }
    attached_repos = {
        repo.casefold()
        for url in _urls({"text": link.group(1), "entities": post.entities})
        if (repo := _repo_from_hf_url(url))
    }
    return name if linked_repos == attached_repos == {candidate.casefold()} else None


def _post_hf_repository_links(post):
    from core.product_verification import _repo_from_hf_url
    from core.release_publisher_recovery import _urls

    return {
        repo for url in _urls({"text": post.text, "entities": post.entities})
        if (repo := _repo_from_hf_url(url.removesuffix("/tree/main")))
    }


def offering_hf_repositories(post, name, excerpts=(), *, aliases=()):
    """Find exact names or literal title-and-repository blocks in this source."""
    from core.product_identity_locks import hf_offering_key

    if not name:
        return set()
    excerpts = tuple(excerpts)
    repos = _post_hf_repository_links(post)
    names = (name, *aliases)
    keys = {hf_offering_key(value) for value in names}
    matched = {repo for repo in repos if hf_offering_key(repo.split("/")[1]) in keys}
    for repo in repos - matched:
        record = {"model_name": repo.split("/")[1], "candidate_repo_id": repo}
        if any(
            excerpt and excerpt in (post.text or "") and _linked_repository_title(post, excerpt, record) in names
            for excerpt in excerpts
        ):
            matched.add(repo)
    return matched


def finding_hf_repository_links(post, finding, excerpts=None):
    from core.product_identity_locks import hf_offering_key

    name, *aliases = source_release_names(post, finding) or (None,)
    if excerpts is None:
        source_urls = {post.tweet_url, post.tweet_twitter_url} - {None, ""}
        excerpts = (
            row["source_excerpt"] for row in finding.get("assertions", ())
            if row["source_locator"] in source_urls
        )
    aliases = [
        alternate for alternate in aliases
        if all(
            not finding.get(field) or hf_offering_key(finding[field]) in hf_offering_key(alternate)
            for field in ("version", "variant")
        )
    ]
    return offering_hf_repositories(post, name, excerpts, aliases=aliases)


def own_hf_repository_links(post, finding):
    """Find an exact repository URL in the offering’s own source evidence."""
    from core.product_verification import _repo_from_hf_url
    from core.release_publisher_recovery import _urls

    locator = _saved_locator(post)
    if not locator:
        return set()
    excerpts = [
        row["source_excerpt"] for row in finding["assertions"]
        if row["source_locator"] == locator
        and row["source_excerpt"] in (post.text or "")
        and row["claim_kind"] in {"announcement", "availability", "release_report", "source_stated_release"}
    ]
    links = {
        repo.casefold() for excerpt in excerpts
        for url in _urls({"text": excerpt, "entities": post.entities})
        if (repo := _repo_from_hf_url(url.removesuffix("/tree/main")))
    }
    if not links:
        return set()
    matches = finding_hf_repository_links(post, finding, excerpts)
    if len({repo.casefold() for repo in matches}) != 1:
        return set()
    repo = min(matches)
    return {repo} if repo.casefold() in links else set()


_PRINTED_HF_WEIGHTS = re.compile(
    r"^\s*(?:the\s+)?weights\s+are\s+(?:now\s+)?(?:available\s+)?"
    r"on\s+Hugging\s*Face\s*(?:under\s+[^()\r\n]{1,64})?"
    r"\((?P<repo>[^()\r\n]{3,161})\)",
    re.IGNORECASE,
)


def printed_hf_repositories(post, finding):
    """Read exact native IDs given as this model’s own weights location."""
    from core.hf_metadata_client import REPO_ID
    from core.product_identity_locks import hf_offering_key

    keys = {hf_offering_key(name) for name in source_release_names(post, finding)}
    locator = _saved_locator(post)
    if not locator or not keys or post.is_retweet or finding.get("category") not in MODEL_CATEGORIES:
        return set()
    source = post.text or ""
    repos = set()
    for assertion in finding["assertions"]:
        excerpt = assertion["source_excerpt"]
        if (assertion["source_locator"] != locator
                or assertion["claim_kind"] not in {"availability", "release_signal"}
                or assertion.get("access_channel") != "weights"):
            continue
        start = source.find(excerpt)
        if start < 0 or source.find(excerpt, start + 1) != -1:
            continue
        prefix = source[:start].rstrip(" \t")
        if prefix and prefix[-1] not in "\r\n.!?。！？":
            continue
        # Classifier excerpts can end before an alternative, so check the
        # continuation in the original post while requiring the ID in the excerpt.
        statement = source[start:]
        match = _PRINTED_HF_WEIGHTS.match(statement)
        if match is None or match.end() > len(excerpt):
            continue
        if re.match(r"^[,\s]*(?:or|rather than|instead of)\b", statement[match.end():], re.IGNORECASE):
            continue
        repo = match["repo"]
        if not REPO_ID.fullmatch(repo):
            continue
        basename = hf_offering_key(repo.split("/", 1)[1])
        if basename in keys and all(
            not finding.get(field) or hf_offering_key(finding[field]) in basename
            for field in ("version", "variant")
        ):
            repos.add(repo)
    return repos


def _targeted_offering(
    post: Post, passages: dict[str, str], record: Mapping[str, Any],
    limits: FindingLimits, channels: Collection[str],
) -> dict[str, Any]:
    from core.product_release_findings import visible_version_text

    locator, excerpt, name = _offering_quote(post, passages, record)
    name = _versioned_handle_name(excerpt, name, record.get("organization_handle"))
    relation = record.get("publisher_relation")
    organization = record.get("organization_name")
    software_quote = None
    if relation == "attributed_party" and locator == "post" and record.get("categories") == ["other"]:
        software_quote = cited_release_sentence(
            passages["post"], name, organization, record.get("organization_handle"), record.get("version"),
        )
    if name and locator == "post":
        subjects = _named_launch_publishers(name, excerpt)
        if len(subjects) == 1:
            named_party, handle = subjects.pop()
            if handle != str(getattr(post, "author_handle", "") or "").lower().lstrip("@"):
                relation, organization = "attributed_party", named_party
        elif subjects:
            relation = None
    if relation == "source_author" and locator == "post" and not _source_author_statement(name, excerpt):
        relation = None
    builder = cited_builder(name, excerpt) if locator == "post" else None
    if builder and relation in (None, "attributed_party"):
        relation, organization = "attributed_party", builder
    if relation == "attributed_party" and locator == "post":
        organization = _quoted_lab_publisher(name, organization, excerpt) or organization
    issuer = None
    if relation == "source_author" and locator == "post":
        issuer = {
            "relation": relation, "source_locator": locator,
            "source_excerpt": excerpt, "observed_name": None,
        }
    elif (relation == "attributed_party" and isinstance(organization, str)
          and organization.strip() and organization in (software_quote or excerpt)):
        issuer = {
            "relation": relation, "source_locator": locator,
            "source_excerpt": software_quote or excerpt, "observed_name": organization,
        }
    categories = record.get("categories") or []
    if not isinstance(categories, list):
        raise ValueError("targeted_release_categories_invalid")
    category = categories[0] if len(categories) == 1 else None
    novelty = record.get("novelty")
    if software_quote and name.casefold() == organization.casefold() and record.get("version"):
        novelty = "availability_update"
    if novelty not in ("new_release", "historical_release", "availability_update", "unresolved"):
        novelty = "unresolved"
    precision = record.get("release_precision")
    value = record.get("release_value")
    post_dt = getattr(post, "created_at", None) or getattr(post, "fetched_at", None)
    post_date = post_dt.date() if post_dt is not None else None
    effective = {"precision": "unknown", "value": None, "timezone": None}
    if _release_date_supported(
        precision,
        value,
        excerpt,
        offering_name=name,
        post_date=post_date,
        novelty=novelty,
    ):
        effective = {"precision": precision, "value": value, "timezone": None}
    family_name = record.get("family_name")
    family_excerpt = record.get("family_excerpt")
    family = None
    if family_name is not None or family_excerpt is not None:
        family_matches = [key for key, value in passages.items()
                          if isinstance(family_excerpt, str) and family_excerpt in value]
        if len(family_matches) != 1:
            raise ValueError("targeted_release_family_excerpt_ambiguous")
        family = {"name": family_name, "source_locator": family_matches[0],
                  "source_excerpt": family_excerpt}
    reported_lineage = record.get("lineage_evidence")
    lineage = _targeted_lineage(reported_lineage, name, passages, limits)
    if reported_lineage and (not isinstance(reported_lineage, list) or len(lineage) < len(reported_lineage)):
        logging.getLogger(__name__).info("Unresolved optional lineage on release post %s", post.pk)
    claim_kind = record.get("claim_kind")
    channel = record.get("access_channel")
    if claim_kind != "availability" or not isinstance(channel, str) or channel not in channels:
        claim_kind, channel = "release_report", None
    assertions = [{
        "claim_kind": claim_kind, "assertion_text": excerpt,
        "source_excerpt": excerpt, "source_locator": locator,
        "access_channel": channel, "effective": effective,
    }]
    milestones = record.get("milestones") or []
    if not isinstance(milestones, list):
        raise ValueError("targeted_release_milestones_invalid")
    for milestone in milestones:
        if not isinstance(milestone, dict):
            raise ValueError("targeted_release_milestone_invalid")
        quote = milestone.get("source_excerpt")
        locations = [key for key, text in passages.items()
                     if isinstance(quote, str) and quote.strip() and quote in text]
        if isinstance(quote, str) and quote.strip() and any("\u200b" in value for value in passages.values()):
            matches = _quote_matches(passages, quote)
            if len(matches) == 1:
                key, match = matches[0]
                locations, quote = [key], match.group()
            elif matches:
                raise ValueError("targeted_release_milestone_excerpt_ambiguous")
        if len(locations) != 1:
            raise ValueError("targeted_release_milestone_excerpt_ambiguous")
        # An explicitly named different owner is evidence for that owner,
        # not for the offering in this finding.
        possessive = re.search(r"\b([A-Z][\w.-]*)[’']s\b", quote)
        named_offering = bool(name and re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", visible_version_text(quote), re.IGNORECASE))
        if possessive and name and not named_offering:
            continue
        if not named_offering and re.search(r"\b(?:for|of)\s+[A-Z][\w.-]*", quote):
            continue
        other_prefix = re.match(r"^([A-Z][\w.-]*)\s+(?:API|weights?)\b", quote.strip())
        if name and not named_offering and other_prefix and other_prefix.group(1) not in {"The", "Its"}:
            continue
        milestone_channel = milestone.get("access_channel")
        if (milestone.get("claim_kind") != "availability"
                or not isinstance(milestone_channel, str) or milestone_channel not in channels):
            raise ValueError("targeted_release_milestone_invalid")
        milestone_precision = milestone.get("release_precision")
        milestone_value = milestone.get("release_value")
        milestone_effective = {"precision": "unknown", "value": None, "timezone": None}
        if _release_date_supported(
            milestone_precision,
            milestone_value,
            quote,
            offering_name=name,
            post_date=post_date,
            novelty=novelty,
        ):
            milestone_effective = {"precision": milestone_precision, "value": milestone_value, "timezone": None}
        assertion = {"claim_kind": "availability", "assertion_text": quote,
                     "source_excerpt": quote, "source_locator": locations[0],
                     "access_channel": milestone_channel, "effective": milestone_effective}
        if assertion not in assertions:
            assertions.append(assertion)
    return {
        "observed_name": name, "version": record.get("version") or None,
        "variant": None, "novelty": novelty, "category": category,
        "issuer_evidence": issuer, "family_evidence": family, "lineage_evidence": lineage,
        "assertions": assertions,
    }


def targeted_release_findings(
    *, post: Post, tweet: Mapping[str, Any], records: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], ...]:
    """Convert source-quoted release extraction into the shared finding contract."""
    from core.product_release_findings import model_guide_only, parse_release_findings
    from x_monitor.compressed_classifier import RELEASE_LIMITS, sources
    from x_monitor.compressed_classifier_prompts import CHANNEL_MEANINGS

    if excluded_release_promotion(post, tweet=tweet):
        return ()
    passages = {row["id"]: row["text"] for row in sources({
        "source_text": tweet["text"], "english_translation": tweet.get("english_translation"),
        "context": tweet.get("context") or [],
    }) if row["id"] != "translation"}
    if len(records) > RELEASE_LIMITS.max_findings:
        raise ValueError("finding_count_limit")
    accepted = {}
    conflicts = set()
    first_error = None
    for index, record in enumerate(records):
        try:
            raw = _targeted_offering(post, passages, record, RELEASE_LIMITS, CHANNEL_MEANINGS)
            if model_guide_only(raw):
                continue
            (finding,) = parse_release_findings(
                {"schema": SCHEMA, "findings": [raw]},
                source={"kind": "post", "id": str(post.pk)}, passages=passages,
                allowed_channels=tuple(CHANNEL_MEANINGS), limits=RELEASE_LIMITS,
            )
        except ValueError as exc:
            if first_error is None:
                first_error = exc
            logging.getLogger(__name__).info(
                "Unresolved release offering %s on post %s: %s", index + 1, post.pk, exc,
            )
            continue
        finding = _original_report_details(post, passages["post"], finding, RELEASE_LIMITS)
        key = finding["finding_key"]
        if key in conflicts:
            continue
        candidate = (finding, record)
        if key in accepted and accepted[key] != candidate:
            conflicts.add(key)
            accepted.pop(key)
            logging.getLogger(__name__).info(
                "Conflicting release evidence for offering %s on post %s", index + 1, post.pk,
            )
            continue
        accepted[key] = candidate
    if not accepted:
        if conflicts:
            raise ValueError("conflicting_finding_key")
        if first_error is not None:
            raise first_error

    for finding, record in accepted.values():
        owner = record.get("brand_id")
        repository = record.get("candidate_repo_id")
        if isinstance(repository, str) and repository:
            repos = offering_hf_repositories(
                post, finding["observed_name"],
                (row["source_excerpt"] for row in finding["assertions"] if row["source_locator"] == "post"),
            )
            if {repo.casefold() for repo in repos} == {repository.casefold()}:
                finding["candidate_repo_id"] = repository
        issuer = finding["issuer_evidence"]
        if issuer is None:
            continue
        if issuer["relation"] == "source_author":
            if post.is_retweet:
                finding["issuer_evidence"] = None
                continue
            if isinstance(owner, str) and any(row.get("brand_id") == owner and row.get("role") in {"official", "staff"}
                   and row.get("reviewed") is True
                   for row in tweet.get("release_author_affiliations", tweet.get("affiliations", []))):
                finding["brand_id"] = owner
            else:
                profile = tweet.get("author_profile_evidence")
                name = record.get("organization_name")
                if not name:
                    name = _cited_launch_profile(issuer, finding["observed_name"], getattr(post, "author_handle", None), profile)
                if (isinstance(profile, dict) and isinstance(name, str)
                        and name.strip().casefold() == str(profile.get("display_name") or "").strip().casefold()
                        and any(name.casefold() in str(source.get("text") or "").casefold()
                                for source in profile.get("sources", []))):
                    issuer["observed_name"] = profile["display_name"].strip()
                    finding["publisher_profile"] = profile
        else:
            handle = cited_publisher_handle(issuer["observed_name"], issuer["source_excerpt"], offering=finding["observed_name"])
            if handle:
                issuer["observed_handle"] = handle
            from core.publisher_accounts import cited_company_lines

            lines = cited_company_lines(post, finding["observed_name"], issuer["observed_name"], issuer["source_excerpt"])
            if len(lines) == 1:
                finding["brand_id"] = lines.pop()
                continue
            if not isinstance(owner, str):
                continue
            entry = next((row for row in tweet.get("tracked_brand_catalog", [])
                          if row.get("brand_id") == owner), {})
            issuer_name = issuer["observed_name"].casefold()
            if issuer_name in {str(value).casefold() for value in
                               [entry.get("display_name"), *entry.get("aliases", [])] if value}:
                finding["brand_id"] = owner
    return tuple(finding for finding, _ in accepted.values())


def persist_publication_findings(*, post, findings, access_page=None):
    """Save all findings and their queue request in the publisher transaction."""
    if not connection.in_atomic_block:
        raise ValueError("classification_release_requires_publication_transaction")
    publication = _selected_release_publication(post.pk)
    if publication is None:
        raise ValueError("classification_release_generation_incomplete")
    revision, manifest, revisions = publication
    if _output_manifest(findings) != manifest:
        raise ValueError("classification_release_output_mismatch")
    from core.product_release_detection_queue import enqueue_saved_post
    from core.product_release_dossiers import persist_classified_release_findings

    outcome = persist_classified_release_findings(
        source={"kind": "post", "id": post.pk}, **revision,
        findings=findings,
        extraction_version=revisions[0],
        access_page=access_page,
    )
    enqueue_saved_post(post.pk, evidence_ready=True)
    return outcome


def read_publication_findings(post_id, *, allow_pending=False):
    """Read saved findings only; None means pending and an empty tuple is final."""
    publication = _selected_release_publication(post_id)
    if publication is None:
        from core import models
        from core.product_release_intake import SourceRecord, TextEvidence, detect
        from django.db.models import F
        from x_monitor.attribution import _TWO_ROLE_ALLOWED_REVISION_TRIPLETS

        two_role_revisions = {row[2] for row in _TWO_ROLE_ALLOWED_REVISION_TRIPLETS
                              if row[2].startswith("stage1-two-role-merge-0731-v")}

        if not allow_pending and models.TargetedExtractionState.objects.filter(
            post_id=post_id, role="model_release_extraction", prompt_version=TARGETED_RELEASE_REVISION,
            status__in=["pending", "failed"],
        ).exists():
            return None
        completed = models.ProductReleaseDetectionState.objects.filter(
            post_id=post_id, completed_at__isnull=False, completed_at__gte=F("requested_at"),
        ).exists()
        state = models.PostEnrichmentState.objects.select_related("post").filter(
            post_id=post_id, classification_status="succeeded",
        ).first() if completed else None
        if state is not None:
            brands = set(PostBrand.objects.filter(post_id=post_id).values_list("brand_id", flat=True))
            rows = list(PostBrandClassificationState.objects.filter(post_id=post_id).values_list(
                "brand_id", "outcome", "prompt_version", "selected_final_judgment__content_judgment__canonical_judgment",
            ))
            texts = [TextEvidence(locator="post", kind="raw", text=state.post.text or "")]
            if state.post.quoted_text:
                texts.append(TextEvidence(locator="quote", kind="quote", text=state.post.quoted_text))
            parent = Post.objects.filter(pk=state.post.in_reply_to_id).values_list("text", flat=True).first()
            if parent:
                texts.append(TextEvidence(locator="parent", kind="quote", text=parent))
            if (brands and {row[0] for row in rows} == brands
                    and all(row[1] in {"classified", "context_missing"} and row[2] in two_role_revisions
                            and isinstance(row[3], dict) and "releases_updates" not in row[3].get("post_types", []) for row in rows)
                    and not models.PostBrandSignal.objects.filter(post_id=post_id, post_type_id="releases_updates").exists()
                    and detect(SourceRecord(namespace="x", source_id=str(post_id), texts=tuple(texts))) is None):
                return ()
        return None
    if not allow_pending:
        from core.models import TargetedExtractionState

        pending = TargetedExtractionState.objects.filter(
            post_id=post_id, role="model_release_extraction", prompt_version=TARGETED_RELEASE_REVISION,
            status__in=["pending", "failed"],
        ).first()
        if pending is not None:
            publication_time = PostBrandClassificationJudgment.objects.filter(
                post_id=post_id, revision_id=publication[0]["revision_id"], stage="content",
            ).values_list("created_at", flat=True).first()
            if publication_time is None:
                times = PostBrandClassificationState.objects.filter(post_id=post_id).values_list(
                    "selected_final_judgment__created_at", flat=True,
                )
                publication_time = max((value for value in times if value is not None), default=None)
            if publication_time is None or pending.updated_at >= publication_time:
                return None
    revision, manifest, _ = publication
    from core.product_release_dossiers import read_saved_release_findings

    findings = read_saved_release_findings(
        source={"kind": "post", "id": post_id}, revision_id=revision["revision_id"],
    )
    if _output_manifest([row["finding"] for row in findings]) != manifest:
        raise ValueError("classification_release_output_mismatch")
    if not allow_pending and publication[2][0] == TARGETED_RELEASE_REVISION:
        post = Post.objects.get(pk=post_id)
        saved_hash = PostBrandClassificationJudgment.objects.filter(
            post_id=post_id, revision_id=revision["revision_id"], stage="content",
        ).values_list("changes_json__source_evidence_hash", flat=True).first()
        if saved_hash != _release_source_hash(post):
            return None
        parent = Post.objects.filter(pk=post.in_reply_to_id).values_list("text", flat=True).first()
        passages = [post.text or "", post.quoted_text or "", parent or ""]
        if any(not any(assertion.get("source_excerpt", "") in passage for passage in passages)
               for row in findings for assertion in row["finding"].get("assertions", [])):
            return None
    return findings


def persist_release_only(*, post_id, tweet, result, model, run_id, preserve_selected=False,
                         targeted=False, supplement_access=False):
    """Save a complete release answer without publishing incomplete sibling axes."""
    from django.db import transaction
    from django.utils import timezone

    from core.classification_contract import COMPRESSED_CLASSIFIER_REVISIONS
    from core.models import PostEnrichmentState
    from core.product_release_detection_queue import enqueue_saved_post
    from core.product_release_dossiers import persist_classified_release_findings
    from x_monitor.attribution import (
        _two_role_fingerprint,
        _validated_tracked_brand_catalog_snapshot,
    )

    if result.get("release_only") is not True or result.get("valid") is not False:
        return False
    with transaction.atomic():
        claim = (PostEnrichmentState.objects.select_for_update().select_related("post")
                 .filter(post_id=post_id).first())
        if (claim is None or claim.claim_run_id != str(run_id)[:128] or claim.claim_expires_at is None
                or claim.claim_expires_at <= timezone.now()):
            return False
        brands = sorted(PostBrand.objects.filter(post_id=post_id).values_list("brand_id", flat=True))
        if not brands or set(brands) != set(tweet.get("brand_ids") or []):
            return False
        catalog_revision = str(tweet.get("_classification_catalog_revision") or "")
        if not catalog_revision:
            return False
        catalog = _validated_tracked_brand_catalog_snapshot({
            "revision": catalog_revision, "brands": tweet.get("tracked_brand_catalog"),
        })
        fingerprint = (_targeted_release_fingerprint(claim.post, tweet, catalog) if targeted
                       else _two_role_fingerprint(tweet, tracked_catalog=catalog))
        if preserve_selected:
            publication = _selected_release_publication(post_id)
            if publication is None:
                raise ValueError("classification_release_generation_incomplete")
            saved = read_publication_findings(post_id, allow_pending=True)
            if saved is None:
                raise ValueError("classification_release_generation_incomplete")
            fingerprint = publication[0]["content_fingerprint"]
            source = PostBrandClassificationJudgment.objects.filter(
                post_id=post_id, revision_id=publication[0]["revision_id"], stage="content",
            ).first()
            if source is not None:
                model = source.model
            else:
                source_models = set(PostBrandClassificationState.objects.filter(
                    post_id=post_id, brand_id__in=brands,
                ).values_list("selected_final_judgment__content_judgment__model", flat=True))
                if len(source_models) != 1 or None in source_models:
                    raise ValueError("classification_release_source_model_ambiguous")
                model = source_models.pop()
            findings = [row["finding"] for row in saved]
            manifest = _output_manifest(findings)
            if supplement_access:
                from core.product_release_access_pages import (
                    VERSION,
                    with_access_finding,
                )
                from x_monitor.compressed_classifier import RELEASE_LIMITS

                findings = with_access_finding(claim.post, tweet.get("_cited_access_page"), findings,
                                               limit=RELEASE_LIMITS.max_findings)
                augmented = _output_manifest(findings)
                if augmented == manifest:
                    return True
                fingerprint = hashlib.sha256(_encoded([VERSION, fingerprint, augmented["sha256"]]).encode()).hexdigest()
                manifest = augmented
            targeted = publication[2][0] == TARGETED_RELEASE_REVISION
        else:
            findings, manifest = prepare_publication_findings(post=claim.post, tweet=tweet, result=result)
        producer = "targeted-release-v1" if targeted else "pulse-release-only-v1"
        prompt_version = (
            publication[2][0] if preserve_selected
            else TARGETED_RELEASE_REVISION if targeted else COMPRESSED_CLASSIFIER_REVISIONS[0]
        )
        provider_role = "targeted-release" if targeted else "classifier-release"
        revision_payload = {"post_id": post_id, "fingerprint": fingerprint, "producer": producer}
        if targeted:
            revision_payload["selection"] = str(run_id)[:128]
        revision = hashlib.sha256(_encoded(revision_payload).encode()).hexdigest()
        metadata = {"release_output": manifest, "brand_ids": brands}
        if targeted:
            metadata["selection"] = str(run_id)[:128]
            metadata["source_evidence_hash"] = _release_source_hash(claim.post)
        judgment, created = PostBrandClassificationJudgment.objects.get_or_create(
            post_id=post_id, brand_id=brands[0], revision_id=revision, stage="content",
            defaults={"canonical_judgment": {}, "contract_version": "pulse-release-only-v1",
                      "taxonomy_version": "pulse-release-only-v1",
                      "prompt_version": prompt_version, "model": model,
                      "provider_role": provider_role, "input_context_fingerprint": fingerprint,
                      "selector_version": "pulse-release-only-v1", "validation_state": "release_only",
                      "changes_json": metadata},
        )
        if not created and not preserve_selected and isinstance(judgment.changes_json, dict):
            previous = judgment.changes_json.get("release_output")
            if previous is not None and previous != manifest:
                findings, metadata["release_output"] = prepare_publication_findings(
                    post=claim.post, tweet=tweet, result=result, previous_manifest=previous,
                )
        if not created and (judgment.changes_json != metadata or judgment.input_context_fingerprint != fingerprint
                            or judgment.validation_state != "release_only" or judgment.provider_role != provider_role
                            or judgment.selector_version != "pulse-release-only-v1"
                            or judgment.prompt_version != prompt_version
                            or judgment.contract_version != "pulse-release-only-v1"
                            or judgment.taxonomy_version != "pulse-release-only-v1" or judgment.canonical_judgment != {}):
            raise ValueError("classification_release_only_generation_conflict")
        persist_classified_release_findings(
            source={"kind": "post", "id": post_id}, revision_id=revision, content_fingerprint=fingerprint,
            findings=findings, extraction_version=prompt_version,
            access_page=tweet.get("_cited_access_page"),
        )
        if targeted:
            from core.models import TargetedExtractionState

            TargetedExtractionState.objects.filter(
                post_id=post_id, role="model_release_extraction", prompt_version=TARGETED_RELEASE_REVISION,
            ).update(status="succeeded", completed_at=timezone.now(), result_hash=None)
        enqueue_saved_post(post_id, evidence_ready=True)
        return True
