"""Cycle orchestrator for x-monitor v2 Django migration (U6 + U1/U2).

Reuses x_monitor pipeline modules (query_plan, apify, attribution,
translator, reattribute) for the fetch / attribute / persist / translate /
classify steps.  Persists results via Django ORM instead of
x_monitor.store.Store.

The cycle flow:
  1. Load primary keywords from BrandKeyword (Django ORM)
  2. Plan calls via x_monitor.query_plan.plan_calls()
  3. For each call: fetch tweets via XClient
  4. Attribute to brands via x_monitor.attribution.attribute_to_brands
  5. Persist via Django ORM (Post, Account, PostBrand, PostBrandMention,
     PostBrandSignal)
  6. Translate via x_monitor.translator.translate_batch_pragmatics (U1)
  7. Classify via x_monitor.attribution.classify_batch_pragmatics_full (U1)
  8. Quote-tweet channel (official every cycle + non-official daily)
  9. Emit run summary in LATEST.json compatible shape

LLM guardrails (U2):
  - Minimum spacing between classifier requests via X_MONITOR_LLM_PAUSE_SECONDS
  - Hard transport cap via _max_llm_calls (None = no cap)

Key constraint (KTD2): The legacy x_monitor/run.py and macOS launchd
agents MUST remain untouched. This is a NEW entry point.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Case, Q, Value, When
from django.utils import timezone as django_timezone

from core.classification_contract import (
    CANONICAL_POST_TYPE_KEYS,
    CANONICAL_PRODUCT_LABEL_KEYS,
    CONTRACT_VERSION,
    PROMPT_VERSION,
    STAGE1_PROMPT_V23_VERSION,
    STAGE1_TAXONOMY_V3_VERSION,
    TAXONOMY_VERSION,
    parse_stage1_classifications,
)
from core.discovery import (
    PAID_DISCOVERY_CALL_IDS,
    RARE_EXTRA_CALL_ID,
    plan_discovery_calls,
    record_discovery_run,
    remaining_discovery_result_capacity,
)
from core.models import (
    Account,
    Brand,
    BrandAccount,
    BrandHashtag,
    BrandKeyword,
    BrandSearchTerm,
    CallState,
    HarvestBacklogWindow,
    Post,
    PostBrand,
    PostBrandClassificationJudgment,
    PostBrandClassificationState,
    PostBrandMention,
    PostBrandProductLabel,
    PostBrandSignal,
    PostEnrichmentState,
    PostTypeKey,
    Product,
    RareTypeDecision,
    RareTypeSearchHit,
    SearchQuery,
    SentimentKey,
)
from core.product_verification import drain_pending_verifications
from core.profile_snapshots import (
    build_account_affiliation_contexts,
    build_brand_reference_index,
    capture_post_profile_snapshot,
)
from core.rare_type_search import (
    DECISION_RETRY_DELAY,
    kept_hits_pending_post,
    link_kept_hit_to_post,
    mark_hit_ingestion_failed,
    mark_search_dispatched,
    mark_search_failed,
    persist_hit_batch,
    reconcile_classified_hits,
    reserve_search_run,
)
from monitor.backlog import finish_claim, return_claim, transfer_truncated_coverage
from monitor.enrichment_queue import (
    claim_enrichment_states as _claim_enrichment_states,
)
from monitor.enrichment_queue import (
    finish_enrichment_stage as _finish_enrichment_stage,
)
from monitor.enrichment_queue import (
    mark_stage_started,
    stage_is_due,
)
from monitor.enrichment_queue import (
    release_enrichment_claim as _release_enrichment_claim,
)
from monitor.enrichment_queue import targeted_release_due_q
from monitor.harvest_summary import summarize_latency
from monitor.list_membership import (
    observe_call_a_authors,
    resolve_call_a_author_contexts,
    run_due_reconciliation,
)
from monitor.post_enrichment import (
    CANONICAL_LANG_CODES as _CANONICAL_LANG_CODES,
)
from monitor.post_enrichment import (
    ENRICHMENT_COUNT_KEYS,
    enrichment_stage_outcome,
    persisted_output_complete_q,
    post_persisted_output_complete,
)
from monitor.post_enrichment import (
    commentary_is_distinct as _commentary_is_distinct,
)
from monitor.post_enrichment import (
    persisted_output_complete as _legacy_translation_output_complete,
)
from monitor.post_enrichment import (
    present_text as _present_text,
)
from monitor.rare_type_telemetry import build_rare_type_cycle_summary
from x_monitor.attribution import (
    _PRAGMATICS_COMPLETENESS_SELECTOR_VERSION,
    _TWO_ROLE_ALLOWED_REVISION_TRIPLETS,
    UNATTRIBUTED_BRAND_ID,
    LLMCallBudgetExhausted,
    MentionRow,
    _canonical_reviewed_affiliations,
    _two_role_fingerprint,
    _two_role_revisions,
    attribute_to_brands,
    compile_keyword_index,
)
from x_monitor.config import (
    BacklogConfig,
    Config,
    CycleConfig,
    legacy_request_envelope,
    load_config,
    search_tail_seconds,
)
from x_monitor.harvest_policy import HarvestPolicy
from x_monitor.jev_decisions import build_jev_decision_gate
from x_monitor.queries import X_LENGTH_CAP, assert_under_length_cap, query_size_bytes
from x_monitor.query_plan import PlannedCall, XQuerySpec, plan_calls
from x_monitor.tweet_entities import merge_entities
from x_monitor.twitterapi_credentials import TwitterApiCredentialPurpose

# x_monitor imports — reuse existing pipeline modules.
# These have no import-time side effects; they don't touch Store or
# read config.yaml at module level.
from x_monitor.x_client import (
    XClient,
    XClientAuthError,
    XClientRateLimitError,
    XClientServerError,
)

logger = logging.getLogger(__name__)


def _classification_tracked_brand_catalog() -> list[dict[str, Any]]:
    """Build the classifier's visible tracked-brand catalog from Django truth.

    This is deliberately a compact, deterministic projection: every term in
    it is an already-curated attribution or account mapping, never a model
    inference. The selected classifier hashes this exact projection into its
    trace identity and uses it to avoid treating a tracked subject as an
    untracked promotion.
    """
    rows: dict[str, dict[str, Any]] = {}
    for brand in Brand.objects.filter(is_sentinel=False).order_by("nickname"):
        brand_id = str(brand.nickname)
        aliases = {
            brand_id,
            str(brand.display_name or "").strip(),
            str(brand.display_name_en or "").strip(),
            str(brand.display_name_zh_cn or "").strip(),
        }
        rows[brand_id] = {
            "brand_id": brand_id,
            "display_name": brand.display_name_en or brand.display_name or brand_id,
            "aliases": sorted(
                {value for value in aliases if value},
                key=lambda value: (value.casefold(), value),
            ),
            "handles": [],
            "domains": [],
            "products": [],
            "keywords": [],
            "hashtags": [],
            "accounts": [],
        }
    for brand_id, term in BrandSearchTerm.objects.filter(
        brand_id__in=rows
    ).values_list("brand_id", "term"):
        value = str(term or "").strip()
        if value:
            rows[str(brand_id)]["aliases"].append(value)
            rows[str(brand_id)]["keywords"].append(value)
            parsed = urlparse(value if "://" in value else f"https://{value}")
            if parsed.hostname and "." in parsed.hostname:
                rows[str(brand_id)]["domains"].append(parsed.hostname.casefold())
    for brand_id, pattern, is_regex in BrandKeyword.objects.filter(
        brand_id__in=rows
    ).values_list("brand_id", "pattern", "is_regex"):
        value = str(pattern or "").strip()
        if value and not is_regex:
            rows[str(brand_id)]["keywords"].append(value)
            rows[str(brand_id)]["aliases"].append(value)
    for brand_id, hashtag in BrandHashtag.objects.filter(
        brand_id__in=rows
    ).values_list("brand_id", "hashtag"):
        value = str(hashtag or "").strip()
        if value:
            rows[str(brand_id)]["hashtags"].append(
                value if value.startswith("#") else f"#{value}"
            )
    for brand_id, handle, role in BrandAccount.objects.filter(account__data_source_id="x").filter(
        brand_id__in=rows
    ).exclude(account__handle__isnull=True).values_list(
        "brand_id", "account__handle", "role_id"
    ):
        value = str(handle or "").strip().removeprefix("@")
        if value:
            row = rows[str(brand_id)]
            row["handles"].append(value)
            row["accounts"].append({"handle": value, "role": str(role)})
    for brand_id, display_name, repo_id in Product.objects.filter(
        brand_id__in=rows
    ).values_list("brand_id", "display_name", "repo_id"):
        row = rows[str(brand_id)]
        for value in (display_name, repo_id):
            cleaned = str(value or "").strip()
            if cleaned:
                row["products"].append(cleaned)

    catalog: list[dict[str, Any]] = []
    for brand_id in sorted(rows, key=lambda value: (value.casefold(), value)):
        row = rows[brand_id]
        for field in ("aliases", "handles", "domains", "products", "keywords", "hashtags"):
            row[field] = sorted(
                {str(value).strip() for value in row[field] if str(value).strip()},
                key=lambda value: (value.casefold(), value),
            )
        row["accounts"] = sorted(
            {
                (str(value["handle"]).casefold(), str(value["role"]))
                for value in row["accounts"]
            },
            key=lambda value: (value[0], value[1]),
        )
        row["accounts"] = [
            {"handle": handle, "role": role}
            for handle, role in row["accounts"]
        ]
        catalog.append(row)
    return catalog


def _classification_revision_id(
    *,
    post_id: str,
    brand_id: str,
    run_id: str,
    input_fingerprint: str,
    selector_version: str,
) -> str:
    """Return the stable identity shared by one traced post-brand decision."""

    payload = {
        "run_id": str(run_id),
        "post_id": str(post_id),
        "brand_id": str(brand_id),
        "input_context_fingerprint": str(input_fingerprint),
        "selector_version": str(selector_version),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _trace_stage_payload(trace: dict[str, Any], stage: str) -> dict[str, Any]:
    payload = trace.get(stage)
    if not isinstance(payload, dict):
        raise ValueError(f"classification_trace_{stage}_missing")
    if isinstance(payload.get("by_brand"), dict):
        return payload
    # Permit a compact trace where the stage itself is the by-brand mapping.
    if payload and all(isinstance(value, dict) for value in payload.values()):
        return {"by_brand": payload}
    raise ValueError(f"classification_trace_{stage}_invalid")


def _trace_metadata(
    trace: dict[str, Any],
    stage_payload: dict[str, Any],
    *,
    model: str,
    fingerprint: str,
) -> dict[str, Any]:
    metadata = trace.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    stage_metadata = stage_payload.get("metadata")
    if isinstance(stage_metadata, dict):
        metadata = {**metadata, **stage_metadata}
    for key in (
        "contract_version",
        "taxonomy_version",
        "prompt_version",
        "model",
        "provider_role",
        "input_context_fingerprint",
        "selector_version",
        "validation_state",
        "provider_request_identity",
    ):
        if key in trace and key not in metadata:
            metadata[key] = trace[key]
    # These are deliberately scalar allowlisted fields.  In particular, do
    # not copy prompts, source packets, or arbitrary provider response data.
    return {
        "contract_version": str(
            stage_payload.get(
                "contract_version", metadata.get("contract_version", CONTRACT_VERSION)
            )
        )[:64],
        "taxonomy_version": str(
            stage_payload.get(
                "taxonomy_version", metadata.get("taxonomy_version", TAXONOMY_VERSION)
            )
        )[:64],
        "prompt_version": str(
            stage_payload.get(
                "prompt_version", metadata.get("prompt_version", PROMPT_VERSION)
            )
        )[:64],
        "model": str(stage_payload.get("model", metadata.get("model", model)))[:256],
        "provider_role": str(
            stage_payload.get(
                "provider_role", metadata.get("provider_role", "classifier")
            )
        )[:64],
        "input_context_fingerprint": str(
            stage_payload.get(
                "input_context_fingerprint",
                metadata.get("input_context_fingerprint", fingerprint),
            )
        )[:64],
        "selector_version": str(
            stage_payload.get("selector_version", metadata.get("selector_version", ""))
        )[:64],
        "validation_state": str(
            stage_payload.get(
                "validation_state", metadata.get("validation_state", "validated")
            )
        )[:32],
        "changes_json": (
            {"provider_request_identity": str(stage_payload["provider_request_identity"])[:128]}
            if isinstance(stage_payload.get("provider_request_identity"), str)
            and stage_payload["provider_request_identity"]
            else {}
        ),
    }


def _trace_stage_rows(stage: str, payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Extract canonical rows from a stage, including the old review envelope."""

    rows = payload["by_brand"]
    if stage != "review":
        return rows
    return {
        brand_id: (
            value["classification"]
            if isinstance(value, dict) and isinstance(value.get("classification"), dict)
            else value
        )
        for brand_id, value in rows.items()
    }


def _trace_changes(
    stage: str,
    payload: dict[str, Any],
    brand_id: str,
    *,
    selector_version: str | None = None,
) -> dict[str, Any]:
    """Keep bounded review metadata while excluding arbitrary trace envelopes."""

    details: Any = {}
    metadata_by_brand = payload.get("metadata_by_brand")
    if isinstance(metadata_by_brand, dict):
        details = metadata_by_brand.get(brand_id, {})
    row = payload.get("by_brand", {}).get(brand_id)
    if (
        isinstance(row, dict)
        and isinstance(row.get("classification"), dict)
        and stage == "review"
    ):
        details = {
            "decision": row.get("decision"),
            "change_reasons": row.get("change_reasons", []),
            "evidence": row.get("evidence", []),
            "metadata_normalized": row.get("metadata_normalized", False),
            "post_type_verdicts": row.get("post_type_verdicts"),
            "product_label_verdicts": row.get("product_label_verdicts"),
        }
    if isinstance(details, dict):
        details = {
            key: details[key]
            for key in (
                "decision",
                "change_reasons",
                "evidence",
                "metadata_normalized",
                "post_type_verdicts",
                "product_label_verdicts",
            )
            if key in details
        }
        if not isinstance(details.get("metadata_normalized"), bool):
            details.pop("metadata_normalized", None)
        if stage == "review":
            classification = _trace_stage_rows(stage, payload).get(brand_id, {})
            require_verdict_audit = (
                (selector_version or payload.get("selector_version"))
                == _PRAGMATICS_COMPLETENESS_SELECTOR_VERSION
            )
            for key, canonical_keys, classification_key in (
                (
                    "post_type_verdicts",
                    CANONICAL_POST_TYPE_KEYS,
                    "post_types",
                ),
                (
                    "product_label_verdicts",
                    CANONICAL_PRODUCT_LABEL_KEYS,
                    "product_labels",
                ),
            ):
                verdicts = details.get(key)
                expected_true = (
                    set(classification.get(classification_key, []))
                    if classification.get("outcome") == "classified"
                    else set()
                )
                if (
                    isinstance(verdicts, dict)
                    and set(verdicts) == set(canonical_keys)
                    and all(type(value) is bool for value in verdicts.values())
                    and {
                        verdict_key
                        for verdict_key, selected in verdicts.items()
                        if selected
                    }
                    == expected_true
                ):
                    details[key] = {
                        canonical_key: verdicts[canonical_key]
                        for canonical_key in canonical_keys
                    }
                elif require_verdict_audit:
                    raise ValueError(f"classification_trace_review_{key}_invalid")
                else:
                    details.pop(key, None)
        else:
            details.pop("post_type_verdicts", None)
            details.pop("product_label_verdicts", None)
    return details if isinstance(details, dict) else {}


def _trace_brand_prompt_version(payload: dict[str, Any], brand_id: str) -> str | None:
    """Return the actual per-brand prompt identity for repaired review rows."""

    metadata_by_brand = payload.get("metadata_by_brand")
    if not isinstance(metadata_by_brand, dict):
        return None
    details = metadata_by_brand.get(brand_id)
    if not isinstance(details, dict):
        return None
    prompt_version = details.get("prompt_version")
    if not isinstance(prompt_version, str) or not prompt_version.strip():
        return None
    return prompt_version[:64]


def _persist_classification_trace(
    *,
    post_id: str,
    brand_ids: set[str],
    trace: dict[str, Any],
    final_by_brand: dict[str, dict[str, Any]],
    model: str,
    run_id: str,
    fingerprint: str,
    release_manifest: dict[str, Any] | None = None,
    release_unresolved: bool = False,
    release_overflow_deferred: bool = False,
    promotion_unresolved: bool = False,
    promotion_retry_reason: str | None = None,
    feed_input_fingerprints: dict[str, str] | None = None,
    feed_replacement_reasons: dict[str, str] | None = None,
    identity_votes: dict[str, dict[str, float]] | None = None,
    source_tweet: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist primary → review → final history for every attributed brand.

    The caller owns the surrounding transaction.  Validation happens before
    any writes, and the returned final-row IDs are used to link the current
    projection.
    """

    if not isinstance(trace, dict):
        raise ValueError("classification_trace_invalid")
    if {"content", "brand_interpretation", "final"}.issubset(trace):
        return _persist_two_role_classification_trace(
            post_id=post_id,
            brand_ids=brand_ids,
            trace=trace,
            final_by_brand=final_by_brand,
            model=model,
            run_id=run_id,
            fingerprint=fingerprint,
            release_manifest=release_manifest,
            release_unresolved=release_unresolved,
            release_overflow_deferred=release_overflow_deferred,
            promotion_unresolved=promotion_unresolved,
            promotion_retry_reason=promotion_retry_reason,
            feed_input_fingerprints=feed_input_fingerprints,
            feed_replacement_reasons=feed_replacement_reasons,
            identity_votes=identity_votes,
            source_tweet=source_tweet,
        )
    stages = {
        stage: _trace_stage_payload(trace, stage)
        for stage in ("primary", "review", "final")
    }
    selector_values = [
        _trace_metadata(trace, payload, model=model, fingerprint=fingerprint)[
            "selector_version"
        ]
        for payload in stages.values()
    ]
    if not all(selector_values) or len(set(selector_values)) != 1:
        raise ValueError("classification_trace_selector_missing_or_conflicting")
    canonical_by_stage: dict[str, dict[str, dict[str, Any]]] = {}
    for stage, payload in stages.items():
        rows = _trace_stage_rows(stage, payload)
        metadata = _trace_metadata(trace, payload, model=model, fingerprint=fingerprint)
        if metadata["input_context_fingerprint"] != fingerprint:
            raise ValueError("classification_trace_input_fingerprint_mismatch")
        if set(rows) != brand_ids:
            raise ValueError(f"classification_trace_{stage}_brands_mismatch")
        parsed = parse_stage1_classifications(
            [
                {"brand_id": brand_id, **classification}
                for brand_id, classification in rows.items()
            ],
            brand_ids,
        )
        if parsed is None or parsed != rows:
            raise ValueError(f"classification_trace_{stage}_invalid")
        canonical_by_stage[stage] = parsed
    if canonical_by_stage["final"] != final_by_brand:
        raise ValueError("classification_trace_final_mismatch")

    final_ids: dict[str, Any] = {}
    for brand_id in sorted(brand_ids):
        selector_version = _trace_metadata(
            trace, stages["final"], model=model, fingerprint=fingerprint
        )["selector_version"]
        revision_id = _classification_revision_id(
            post_id=post_id,
            brand_id=brand_id,
            run_id=run_id,
            input_fingerprint=fingerprint,
            selector_version=selector_version,
        )
        parent = None
        for stage in ("primary", "review", "final"):
            payload = stages[stage]
            metadata = _trace_metadata(
                trace, payload, model=model, fingerprint=fingerprint
            )
            brand_prompt_version = _trace_brand_prompt_version(payload, brand_id)
            if brand_prompt_version is not None:
                metadata["prompt_version"] = brand_prompt_version
            metadata["changes_json"] = _trace_changes(
                stage,
                payload,
                brand_id,
                selector_version=metadata["selector_version"],
            )
            row, created = PostBrandClassificationJudgment.objects.get_or_create(
                post_id=post_id,
                brand_id=brand_id,
                revision_id=revision_id,
                stage=stage,
                defaults={
                    "canonical_judgment": canonical_by_stage[stage][brand_id],
                    **metadata,
                    "parent_judgment": parent,
                },
            )
            if not created:
                expected_values = {
                    "canonical_judgment": canonical_by_stage[stage][brand_id],
                    **metadata,
                    "parent_judgment_id": parent.pk if parent is not None else None,
                }
                if any(
                    getattr(row, field) != value
                    for field, value in expected_values.items()
                ):
                    raise ValueError("classification_trace_revision_conflict")
            parent = row
            if stage == "final":
                final_ids[brand_id] = row.pk
    return final_ids


def _persist_two_role_classification_trace(
    *,
    post_id: str,
    brand_ids: set[str],
    trace: dict[str, Any],
    final_by_brand: dict[str, dict[str, Any]],
    model: str,
    run_id: str,
    fingerprint: str,
    release_manifest: dict[str, Any] | None = None,
    release_unresolved: bool = False,
    release_overflow_deferred: bool = False,
    promotion_unresolved: bool = False,
    promotion_retry_reason: str | None = None,
    feed_input_fingerprints: dict[str, str] | None = None,
    feed_replacement_reasons: dict[str, str] | None = None,
    identity_votes: dict[str, dict[str, float]] | None = None,
    source_tweet: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist a matching content + brand-interpretation pair and final atomically."""
    stages = {stage: _trace_stage_payload(trace, stage) for stage in (
        "content", "brand_interpretation", "final"
    )}
    expected_roles = {"content": "content", "brand_interpretation": "brand_interpretation"}
    metadata = {
        stage: _trace_metadata(trace, payload, model=model, fingerprint=fingerprint)
        for stage, payload in stages.items()
    }
    selector_values = {item["selector_version"] for item in metadata.values()}
    if not selector_values or "" in selector_values or len(selector_values) != 1:
        raise ValueError("classification_trace_selector_missing_or_conflicting")
    observed_revisions = tuple(
        stages[stage].get("role_revision")
        for stage in ("content", "brand_interpretation", "final")
    )
    if observed_revisions not in _TWO_ROLE_ALLOWED_REVISION_TRIPLETS:
        raise ValueError("classification_trace_role_revision_mismatch")
    from core.classification_contract import COMPRESSED_CLASSIFIER_REVISIONS

    if observed_revisions == COMPRESSED_CLASSIFIER_REVISIONS and not release_unresolved:
        from core.classified_product_releases import validate_output_manifest

        # Only the publisher's source-bound answer supplies this metadata.
        # Never accept a provider/caller's arbitrary trace changes_json.
        metadata["final"]["changes_json"]["release_output"] = validate_output_manifest(release_manifest)
    if observed_revisions == COMPRESSED_CLASSIFIER_REVISIONS and (release_unresolved or promotion_unresolved):
        metadata["final"]["changes_json"]["feed_axes_complete"] = True
    if release_overflow_deferred:
        metadata["final"]["changes_json"]["release_overflow_deferred"] = True
    if promotion_retry_reason:
        metadata["final"]["changes_json"]["promotion_retry_reason"] = promotion_retry_reason
    expected_revisions = dict(zip(
        ("content", "brand_interpretation", "final"), observed_revisions,
        strict=True,
    ))
    expected_merge_revision = expected_revisions["final"]
    content_rows = _trace_stage_rows("content", stages["content"])
    expected_taxonomy_version = (
        TAXONOMY_VERSION
        if content_rows
        and all("audience_topics" in row for row in content_rows.values())
        else STAGE1_TAXONOMY_V3_VERSION
    )
    for stage, payload in stages.items():
        if metadata[stage]["input_context_fingerprint"] != fingerprint:
            raise ValueError(
                "classification_trace_input_fingerprint_mismatch:"
                f"{stage}:{metadata[stage]['input_context_fingerprint'][:12]}:"
                f"{fingerprint[:12]}"
            )
        expected_role = expected_roles.get(stage, "classifier")
        if payload.get("provider_role") != expected_role or metadata[stage]["provider_role"] != expected_role:
            raise ValueError("classification_trace_role_mismatch")
        if not isinstance(payload.get("role_revision"), str) or not payload["role_revision"]:
            raise ValueError("classification_trace_role_revision_missing")
        if (
            payload["role_revision"] != expected_revisions[stage]
            or metadata[stage]["prompt_version"] != expected_revisions[stage]
            or payload["role_revision"] != metadata[stage]["prompt_version"]
            or metadata[stage]["contract_version"] != CONTRACT_VERSION
            or metadata[stage]["taxonomy_version"] != expected_taxonomy_version
            or metadata[stage]["model"] != model
            or metadata[stage]["selector_version"] != expected_merge_revision
            or metadata[stage]["validation_state"] != "validated"
        ):
            raise ValueError("classification_trace_role_revision_mismatch")
        rows = _trace_stage_rows(stage, payload)
        if set(rows) != brand_ids:
            raise ValueError(f"classification_trace_{stage}_brands_mismatch")
    brand_rows = _trace_stage_rows("brand_interpretation", stages["brand_interpretation"])
    final_rows = _trace_stage_rows("final", stages["final"])
    for brand_id in brand_ids:
        content = content_rows[brand_id]
        brand = brand_rows[brand_id]
        is_v4 = "audience_topics" in content
        expected_content_fields = (
            {"outcome", "post_types", "audience_topics"}
            if is_v4
            else {"outcome", "post_types"}
        )
        expected_brand_fields = (
            {
                "product_labels",
                "sentiment",
                "geopolitical_modes",
                "china_national_stance",
                "us_national_stance",
            }
            if is_v4
            else {
                "product_labels",
                "sentiment",
                "china_nationalism",
                "us_nationalism",
            }
        )
        if set(content) != expected_content_fields:
            raise ValueError("classification_trace_content_invalid")
        if set(brand) != expected_brand_fields:
            raise ValueError("classification_trace_brand_interpretation_invalid")
        brand_for_merge = brand
        if is_v4 and content.get("outcome") == "context_missing":
            # The selected classifier keeps each provider role verbatim in
            # the trace, then makes every brand-owned axis unavailable when
            # the content role says the supplied context cannot be judged.
            # Reproduce that deterministic merge here before comparing the
            # raw role stages with the canonical final stage.
            brand_for_merge = {
                "product_labels": ["none"],
                "sentiment": "unknown",
                "geopolitical_modes": ["unavailable"],
                "china_national_stance": "unknown",
                "us_national_stance": "unknown",
            }
        from x_monitor.attribution import _TWO_ROLE_SELECTED_MERGE_REVISION

        if (is_v4 and content.get("outcome") == "classified" and source_tweet
                and observed_revisions[2] == _TWO_ROLE_SELECTED_MERGE_REVISION):
            from x_monitor.attribution import _filter_passing_hardware_release

            content, brand_for_merge = _filter_passing_hardware_release(
                content, brand_for_merge, source_tweet,
                {"brands": source_tweet.get("tracked_brand_catalog") or []}, brand_id,
            )
        merged = {**content, **brand_for_merge}
        parsed = parse_stage1_classifications([{"brand_id": brand_id, **merged}], [brand_id])
        if parsed is None or parsed[brand_id] != final_rows[brand_id]:
            raise ValueError("classification_trace_final_mismatch")
    parsed_final = _parse_published_classifications(final_rows, brand_ids)
    if parsed_final is None or parsed_final != final_by_brand:
        raise ValueError("classification_trace_final_mismatch")

    final_ids: dict[str, Any] = {}
    selector_version = metadata["final"]["selector_version"]
    for brand_id in sorted(brand_ids):
        revision_id = _classification_revision_id(
            post_id=post_id, brand_id=brand_id, run_id=run_id,
            input_fingerprint=fingerprint, selector_version=selector_version,
        )
        rows = {}
        for stage, judgment in (("content", content_rows[brand_id]), ("brand_interpretation", brand_rows[brand_id])):
            row, created = PostBrandClassificationJudgment.objects.get_or_create(
                post_id=post_id, brand_id=brand_id, revision_id=revision_id, stage=stage,
                defaults={"canonical_judgment": judgment, **metadata[stage], "parent_judgment": None},
            )
            expected_values = {
                "post_id": post_id, "brand_id": brand_id, "revision_id": revision_id,
                "stage": stage, "canonical_judgment": judgment, **metadata[stage],
                "parent_judgment_id": None, "content_judgment_id": None,
                "brand_interpretation_judgment_id": None,
            }
            if not created and any(getattr(row, field) != value for field, value in expected_values.items()):
                raise ValueError("classification_trace_revision_conflict")
            rows[stage] = row
        final_metadata = {**metadata["final"], "changes_json": dict(metadata["final"]["changes_json"])}
        if feed_input_fingerprints and brand_id in feed_input_fingerprints:
            final_metadata["changes_json"]["feed_input_fingerprint"] = feed_input_fingerprints[brand_id]
        if feed_replacement_reasons and brand_id in feed_replacement_reasons:
            final_metadata["changes_json"]["feed_replacement_reason"] = feed_replacement_reasons[brand_id]
        if identity_votes and brand_id in identity_votes:
            final_metadata["changes_json"]["identity_votes"] = identity_votes[brand_id]
        final, created = PostBrandClassificationJudgment.objects.get_or_create(
            post_id=post_id, brand_id=brand_id, revision_id=revision_id, stage="final",
            defaults={
                "canonical_judgment": final_rows[brand_id], **final_metadata,
                "parent_judgment": None,
                "content_judgment": rows["content"],
                "brand_interpretation_judgment": rows["brand_interpretation"],
            },
        )
        expected_final = {
            "post_id": post_id, "brand_id": brand_id, "revision_id": revision_id,
            "stage": "final", "canonical_judgment": final_rows[brand_id], **final_metadata,
            "parent_judgment_id": None, "content_judgment_id": rows["content"].pk,
            "brand_interpretation_judgment_id": rows["brand_interpretation"].pk,
        }
        if not created and isinstance(final.changes_json, dict) and "feed_input_fingerprint" not in final.changes_json:
            expected_changes = dict(expected_final["changes_json"])
            expected_changes.pop("feed_input_fingerprint", None)
            expected_final["changes_json"] = expected_changes
        if not created and isinstance(final.changes_json, dict) and "identity_votes" not in final.changes_json:
            expected_changes = dict(expected_final["changes_json"])
            expected_changes.pop("identity_votes", None)
            expected_final["changes_json"] = expected_changes
        if not created and any(getattr(final, field) != value for field, value in expected_final.items()):
            raise ValueError("classification_trace_revision_conflict")
        # Foreign-key constraints cannot express "same post/brand/revision".
        # Reject any malformed pre-existing linkage before a state can select it.
        for sibling, expected_stage in ((final.content_judgment, "content"), (final.brand_interpretation_judgment, "brand_interpretation")):
            if (
                sibling is None or sibling.stage != expected_stage
                or sibling.post_id != post_id or sibling.brand_id != brand_id
                or sibling.revision_id != revision_id
            ):
                raise ValueError("classification_trace_cross_identity_fk")
        final_ids[brand_id] = final.pk
    return final_ids


class _BoundedClassifierClient:
    """Apply a shared request cap and start-rate limit at transport time."""

    def __init__(
        self,
        client: Any,
        *,
        maximum_calls: int | None,
        pause_seconds: float,
        monotonic: Any = time.monotonic,
        sleep: Any = time.sleep,
        before_call: Any = None,
        after_call: Any = None,
        before_dispatch: Any = None,
        reserve_pair_budget: Any = None,
        release_pair_budget: Any = None,
        cached_text: Any = None,
    ) -> None:
        self._delegate = client
        self._base_url = getattr(client, "_base_url", None)
        self._maximum_calls = maximum_calls
        self._pause_seconds = max(0.0, float(pause_seconds))
        self._monotonic = monotonic
        self._sleep = sleep
        self._before_call = before_call
        self._after_call = after_call
        self._before_dispatch = before_dispatch
        self._reserve_pair_budget = reserve_pair_budget
        self._release_pair_budget = release_pair_budget
        self._cached_text = cached_text
        self._lock = threading.Lock()
        self._calls = 0
        self._reserved_calls = 0
        self._reservations: dict[str, int] = {}
        self._reservation_sequence = 0
        self._start_locks = defaultdict(threading.Lock)
        self._last_started: dict[str, float] = {}

    @property
    def calls(self) -> int:
        with self._lock:
            return 0 if self.deferred_requests else self._calls

    @property
    def request_identity(self) -> str | None:
        """Preserve the delegate's redacted provider-route identity."""
        value = getattr(self._delegate, "request_identity", None)
        return value if isinstance(value, str) and value else None

    @property
    def request_profile(self) -> str | None:
        """Keep the selected request format through the shared budget guard."""
        value = getattr(self._delegate, "request_profile", None)
        return value if isinstance(value, str) and value else None

    @property
    def release_channels(self):
        return self._delegate.release_channels

    @property
    def deferred_requests(self) -> bool:
        return getattr(self._delegate, "deferred_requests", False) is True

    @property
    def requires_request_context(self) -> bool:
        return self._before_dispatch is not None

    @property
    def requires_pair_bounds(self) -> bool:
        return self._reserve_pair_budget is not None

    @property
    def remaining_calls(self) -> int | None:
        """Capacity visible before a two-role batch reserves both siblings."""
        if self._maximum_calls is None:
            return None
        with self._lock:
            return max(0, self._maximum_calls - self._calls - self._reserved_calls)

    def reserve_pair(self, *, attempts_per_role: int, request_bounds=None) -> tuple[str | None, str | None] | None:
        """Reserve both role retry envelopes before either role can start.

        A transport retry repeats the same request up to ``attempts_per_role``
        times.  Reserving the complete two-role envelope prevents a fast
        sibling from consuming the other sibling's retry allowance.
        """
        if attempts_per_role <= 0:
            raise ValueError("attempts_per_role must be positive")
        if self._maximum_calls is None and self._reserve_pair_budget is None:
            return (None, None)
        with self._lock:
            required = attempts_per_role * 2
            if self._maximum_calls is not None and self._calls + self._reserved_calls + required > self._maximum_calls:
                return None
            if self._reserve_pair_budget is not None:
                self._reserve_pair_budget(request_bounds, attempts_per_role)
            self._reservation_sequence += 1
            content = f"pair-{self._reservation_sequence}:content"
            brand = f"pair-{self._reservation_sequence}:brand"
            self._reservations[content] = attempts_per_role
            self._reservations[brand] = attempts_per_role
            self._reserved_calls += required
            return content, brand

    def release_reservations(self, *tokens: str | None) -> None:
        """Return unused reserved attempts after both sibling tasks settle."""
        with self._lock:
            unused = sum(self._reservations.pop(token, 0) for token in tokens if token is not None)
            self._reserved_calls -= unused
            if unused and self._release_pair_budget is not None:
                self._release_pair_budget(unused)

    def _start_physical_call(self, kwargs: dict[str, Any]) -> None:
        """Space starts to each upstream, then debit the shared cap at dispatch."""
        identify = getattr(self._delegate, "pacing_key", None)
        route = identify(kwargs.get("model")) if callable(identify) else "default"
        with self._lock:
            start_lock = self._start_locks[route]
        with start_lock:
            if not self.deferred_requests and self._pause_seconds and route in self._last_started:
                wait_seconds = self._last_started[route] + self._pause_seconds - self._monotonic()
                if wait_seconds > 0:
                    self._sleep(wait_seconds)
            self._debit_dispatch(kwargs)
            self._last_started[route] = self._monotonic()

    def _debit_dispatch(self, kwargs: dict[str, Any]) -> None:
        reservation = kwargs.pop("_classifier_reservation", None)
        with self._lock:
            if reservation is not None:
                remaining = self._reservations.get(str(reservation), 0)
                if remaining <= 0:
                    raise LLMCallBudgetExhausted("classifier reservation exhausted")
                if self._reserve_pair_budget is not None:
                    kwargs["_enrichment_budget_prepaid"] = True
            elif self._maximum_calls is not None and self._calls + self._reserved_calls >= self._maximum_calls:
                raise LLMCallBudgetExhausted("classifier transport cap exhausted")
            if self._before_call is not None and not self.deferred_requests:
                self._before_call()
            if self._before_dispatch is not None and not self.deferred_requests:
                self._before_dispatch(kwargs)
                kwargs.pop("_batch_context", None)
            if reservation is not None:
                self._reservations[str(reservation)] -= 1
                self._reserved_calls -= 1
            self._calls += 1

    def messages_create(self, **kwargs: Any) -> dict[str, Any]:
        self._start_physical_call(kwargs)
        return self._invoke(self._delegate.messages_create, kwargs)

    def messages_create_text(self, **kwargs: Any) -> Any:
        """Forward raw-text requests through the same physical-call budget."""
        if self._cached_text is not None:
            cached = self._cached_text(kwargs)
            if cached is not None:
                return cached
        self._start_physical_call(kwargs)
        return self._invoke(self._delegate.messages_create_text, kwargs)

    def _invoke(self, method: Any, kwargs: dict[str, Any]) -> Any:
        try:
            response = method(**kwargs)
        except Exception as exc:
            if self._after_call is not None and not self.deferred_requests:
                self._after_call(exc)
            raise
        if self._after_call is not None and not self.deferred_requests:
            self._after_call(response)
        return response


class _RepairRetryLimitedClient:
    """Allow one provider retry per Stage 1 role during an exact-ID repair."""

    def __init__(self, delegate: Any) -> None:
        self._delegate = delegate
        self._attempts: dict[str, int] = defaultdict(int)
        self._lock = threading.Lock()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)

    def messages_create(self, **kwargs: Any) -> Any:
        from x_monitor.deepinfra import DeepInfraPermanentError

        system = str(kwargs.get("system") or "")
        role = "content" if "CONTENT ROLE:" in system else "brand_interpretation"
        with self._lock:
            self._attempts[role] += 1
            if self._attempts[role] > 2:
                raise DeepInfraPermanentError("repair_transport_attempt_cap")
        return self._delegate.messages_create(**kwargs)


# ---------------------------------------------------------------------------
# Brand alias map (mirrors x_monitor/run.py:_BRAND_ALIASES)
# ---------------------------------------------------------------------------

_BRAND_ALIASES: dict[str, str] = {
    "kimi": "moonshot_kimi",
    "k2": "moonshot_kimi",
    "月之暗面": "moonshot_kimi",
    "暗面": "moonshot_kimi",
    "mimo": "mimo",
    "xiaomi": "mimo",
    "ling": "inclusionai",
    "ring": "inclusionai",
    "ming": "inclusionai",
    "chatglm": "glm",
    "智谱": "glm",
    "通义千问": "qwen",
    "通义": "qwen",
    "深度求索": "deepseek",
    "海螺": "minimax",
    "hailuo": "minimax",
}


# ============================================================================
# Helpers
# ============================================================================


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _requeue_recent_incomplete_translations(
    *,
    cfg: Any,
    literal_v2_enabled: bool = False,
    now: datetime | None = None,
    post_ids: set[str] | None = None,
) -> int:
    """Reopen recent false successes without resurrecting historical debt."""
    if post_ids is not None and not post_ids:
        return 0
    now = now or django_timezone.now()
    age_cutoff = now - timedelta(hours=cfg.max_age_hours)
    candidates = PostEnrichmentState.objects.filter(
        translation_status=PostEnrichmentState.Status.SUCCEEDED,
        translation_requested=True,
        created_at__gt=age_cutoff,
        source_collection_job__isnull=True,
    )
    if post_ids is not None:
        candidates = candidates.filter(post_id__in=post_ids)
    if literal_v2_enabled:
        candidates = candidates.exclude(
            post__translation_artifacts__is_current=True,
            post__translation_artifacts__state="succeeded",
        )
    else:
        candidates = candidates.exclude(persisted_output_complete_q(prefix="post__"))
    return candidates.update(
        translation_status=PostEnrichmentState.Status.PENDING,
        translation_next_attempt_at=now,
        translation_error_code="translation_output_incomplete",
    )


def _literal_translation_error_code(row: dict[str, Any]) -> str:
    reasons = row.get("failure_reasons")
    if isinstance(reasons, dict):
        for target in ("detection", "en", "zh-Hans", "ja", "post"):
            value = reasons.get(target)
            if isinstance(value, str) and value:
                return value[:128]
    return "translation_incomplete"


@dataclass(frozen=True)
class _ClassificationPublishOutcome:
    """Compatibility result for the current post-level promotion writer."""

    outcome: str
    degraded: bool = False
    dead_letter: dict[str, Any] | None = None


def _v4_stage_provenance(
    *,
    result: dict[str, Any],
    stage: str,
    model: str,
    fingerprint: str,
) -> dict[str, str]:
    """Return the role-specific, validated trace identity for a v4 projection."""
    trace = result.get("classification_trace")
    if isinstance(trace, dict) and isinstance(trace.get(stage), dict):
        metadata = _trace_metadata(trace, trace[stage], model=model, fingerprint=fingerprint)
        return {
            "prompt_version": metadata["prompt_version"],
            "provider_role": metadata["provider_role"],
        }
    return {"prompt_version": PROMPT_VERSION, "provider_role": "classifier"}


def _parse_published_classifications(
    by_brand: dict[str, dict[str, Any]], expected: set[str],
) -> dict[str, dict[str, Any]] | None:
    """Validate transport rows and the v4 parser's derived current shape.

    The selected classifier intentionally puts parser-derived availability
    states in ``by_brand`` for its final trace.  They are not model-supplied
    transport keys, so remove exactly those two fields before parsing and
    require the canonical result to reproduce the original final rows.
    """
    raw_rows: list[dict[str, Any]] = []
    saw_v4_derived_state = False
    for brand_id, classification in by_brand.items():
        row = {"brand_id": brand_id, **classification}
        if "audience_topics" in classification:
            derived = {
                key: row.pop(key)
                for key in ("audience_topics_state", "geopolitical_modes_state")
                if key in row
            }
            if derived:
                if set(derived) != {
                    "audience_topics_state", "geopolitical_modes_state"
                }:
                    return None
                saw_v4_derived_state = True
                if not row["audience_topics"]:
                    row["audience_topics"] = [
                        derived["audience_topics_state"]
                    ]
                if not row["geopolitical_modes"]:
                    row["geopolitical_modes"] = [
                        derived["geopolitical_modes_state"]
                    ]
            # ``none`` is a model transport sentinel; the normalized final
            # projection persists it as an empty list.
            if not row["product_labels"]:
                row["product_labels"] = ["none"]
        raw_rows.append(row)
    canonical = parse_stage1_classifications(raw_rows, expected)
    if canonical is None:
        return None
    is_v4 = all("audience_topics" in row for row in canonical.values())
    if is_v4 and saw_v4_derived_state:
        return canonical if canonical == by_brand else None
    if not is_v4 and canonical != by_brand:
        return None
    return canonical


def _overflow_ready_fingerprint(rows, brand_ids):
    """Only reuse complete feed and promotion decisions for the same packet."""
    if not rows or set(brand_ids) != {row.brand_id for row in rows}:
        return None
    if not all(row.selected_final_judgment is not None
               and row.selected_final_judgment.validation_state == "validated"
               and isinstance(row.selected_final_judgment.changes_json, dict)
               and row.selected_final_judgment.changes_json.get("release_overflow_deferred") is True
               for row in rows):
        return None
    fingerprints = {row.input_context_fingerprint for row in rows}
    return fingerprints.pop() if len(fingerprints) == 1 else None


def _has_published_model_findings(post_ids, *, since):
    """Use committed findings to wake recovery once per compressed batch."""
    from core.models import EventDossierClaim
    from core.product_release_findings import MODEL_CATEGORIES

    return EventDossierClaim.objects.filter(
        event_dossier_source__post_id__in=post_ids,
        scope_key__startswith="pulse-category-v1:",
        assertion_text__in=MODEL_CATEGORIES,
        recorded_at__gte=since,
    ).exists()

def _publish_stage1_classification(
    *,
    post_id: str,
    result: dict[str, Any],
    tweet: dict[str, Any],
    model: str,
    run_id: str,
    cfg: Any | None = None,
    force_feed_reassessment: bool = False,
    queue_release: bool = False,
    queue_release_identity: str | None = None,
    queue_release_model: str | None = None,
) -> Any:
    """Atomically publish one already-complete, per-brand Stage 1 result."""
    if isinstance(result, dict) and result.get("release_only") is True:
        from core.classified_product_releases import persist_release_only

        if result.get("release_retry_completed") is True:
            with transaction.atomic():
                claim = PostEnrichmentState.objects.select_for_update().filter(post_id=post_id).first()
                rows = list(PostBrandClassificationState.objects.select_for_update(of=("self",)).filter(
                    post_id=post_id,
                ).select_related("selected_final_judgment"))
                fingerprint = tweet.get("_overflow_feed_fingerprint")
                if (claim is None or not fingerprint
                        or _overflow_ready_fingerprint(rows, tweet.get("brand_ids") or []) != fingerprint):
                    return None
                if not persist_release_only(post_id=post_id, tweet=tweet, result=result, model=model, run_id=run_id):
                    return None
                if cfg is not None:
                    _finish_enrichment_stage(post_ids=[post_id], run_id=run_id, stage="classification",
                                             succeeded_ids={post_id}, error_code="classification_incomplete", cfg=cfg)
                return _ClassificationPublishOutcome(outcome="preserved")
        persist_release_only(post_id=post_id, tweet=tweet, result=result, model=model, run_id=run_id)
        return None
    if not isinstance(result, dict) or result.get("valid") is not True:
        return None
    by_brand = result.get("by_brand")
    if not isinstance(by_brand, dict):
        return None
    if any(
        not isinstance(classification, dict)
        for classification in by_brand.values()
    ):
        return None
    with transaction.atomic():
        claim = (
            PostEnrichmentState.objects.select_for_update()
            .select_related("post")
            .filter(post_id=post_id)
            .first()
        )
        if (claim is None or claim.claim_run_id != str(run_id)[:128]
                or claim.claim_expires_at is None or claim.claim_expires_at <= django_timezone.now()):
            return None
        expected = set(
            PostBrand.objects.filter(post_id=post_id).values_list(
                "brand_id", flat=True
            )
        )
        if not expected or set(by_brand) != expected:
            return None
        prior_states = list(
            PostBrandClassificationState.objects.filter(post_id=post_id, brand_id__in=expected)
            .select_related("selected_final_judgment")
        )
        feed_input = {
            key: tweet.get(key)
            for key in ("text", "english_translation", "context", "source_language", "author_handle")
        }
        affiliations = _canonical_reviewed_affiliations(tweet.get("affiliations"))
        feed_input_fingerprints = {}
        for brand_id in expected:
            brand_input = {
                **feed_input,
                "brand_id": brand_id,
                "affiliations": [row for row in affiliations if row["brand_id"] == brand_id],
            }
            feed_input_fingerprints[brand_id] = hashlib.sha256(
                json.dumps(brand_input, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
        feed_replacement_reasons = {}
        for row in prior_states:
            final = row.selected_final_judgment
            if final is None or not isinstance(final.changes_json, dict):
                continue
            previous = final.changes_json.get("feed_input_fingerprint")
            if force_feed_reassessment:
                feed_replacement_reasons[row.brand_id] = "explicit_reassessment"
            elif previous and previous != feed_input_fingerprints[row.brand_id]:
                feed_replacement_reasons[row.brand_id] = "feed_material_source_changed"
        preserved_brands = {
            row.brand_id for row in prior_states
            if not force_feed_reassessment
            and (
                row.outcome == "classified"
                or (row.outcome == "context_missing" and by_brand[row.brand_id].get("outcome") == "context_missing")
            )
            and row.selected_final_judgment is not None
            and isinstance(row.selected_final_judgment.changes_json, dict)
            and row.selected_final_judgment.validation_state == "validated"
            and row.selected_final_judgment.changes_json.get("feed_input_fingerprint")
                in (None, feed_input_fingerprints[row.brand_id])
        }
        is_v4 = all("audience_topics" in row for row in by_brand.values())
        catalog_revision = str(tweet.get("_classification_catalog_revision") or "")
        if is_v4 and not catalog_revision:
            return None
        tracked_catalog = None
        if catalog_revision:
            from x_monitor.attribution import _validated_tracked_brand_catalog_snapshot

            tracked_catalog = _validated_tracked_brand_catalog_snapshot(
                tweet.get("_feed_prompt_catalog", {
                    "revision": catalog_revision,
                    "brands": tweet.get("tracked_brand_catalog"),
                })
            )
        fingerprint = _two_role_fingerprint(
            tweet,
            tracked_catalog=tracked_catalog,
        )
        trace = result.get("classification_trace")
        final_trace = trace.get("final", {}) if isinstance(trace, dict) else {}
        selector = final_trace.get("selector_version", "") if isinstance(final_trace, dict) else ""
        repeated_release_manifest = None
        if selector:
            repeated_brands = {
                row.brand_id for row in prior_states
                if row.selected_final_judgment is not None
                and row.selected_final_judgment.revision_id == _classification_revision_id(
                    post_id=post_id, brand_id=row.brand_id, run_id=run_id,
                    input_fingerprint=fingerprint, selector_version=selector,
                )
            }
            preserved_brands -= repeated_brands
            for row in prior_states:
                if row.brand_id not in repeated_brands or not isinstance(row.selected_final_judgment.changes_json, dict):
                    continue
                repeated_release_manifest = row.selected_final_judgment.changes_json.get("release_output")
                reason = row.selected_final_judgment.changes_json.get("feed_replacement_reason")
                if reason:
                    feed_replacement_reasons[row.brand_id] = reason
                else:
                    feed_replacement_reasons.pop(row.brand_id, None)
        promotion_retry = bool(preserved_brands)
        canonical = _parse_published_classifications(by_brand, expected)
        if canonical is None:
            return None
        identity_votes = result.get("identity_votes")
        identity_keys = {"relevant", "identity_namesake_only", "identity_keyword_only", "identity_word_only"}
        if identity_votes is not None and (
            not isinstance(identity_votes, dict) or set(identity_votes) != expected
            or any(not isinstance(votes, dict) or set(votes) != identity_keys
                   or any(type(value) not in (int, float) or not 0 <= value <= 1 for value in votes.values())
                   for votes in identity_votes.values())
        ):
            return None
        if result.get("release_unresolved") is True and not promotion_retry:
            from core.classified_product_releases import (
                _complete_release_publication,
                persist_release_only,
            )

            if _complete_release_publication(post_id) is not None:
                if not result.get("release_overflow_deferred"):
                    return None
                if not persist_release_only(
                    post_id=post_id, tweet=tweet, result={"valid": False, "release_only": True},
                    model=model, run_id=run_id, preserve_selected=True,
                ):
                    raise ValueError("classification_release_only_not_persisted")
        for row in prior_states:
            if row.outcome == "context_missing" and canonical[row.brand_id]["outcome"] == "classified":
                feed_replacement_reasons.setdefault(row.brand_id, "unresolved_feed_improved")

        is_v4 = all("audience_topics" in row for row in canonical.values())
        if is_v4:
            # The selected U18A transport owns these two post-level fields.
            # Reject a direct/malformed publisher caller before replacing the
            # durable current projection.
            promotions = result.get("untracked_brand_promotions")
            subjects = result.get("promoted_subjects")
            if not isinstance(promotions, list) or not isinstance(subjects, list):
                return None

        post = claim.post
        final_provenance = _v4_stage_provenance(
            result=result, stage="final", model=model, fingerprint=fingerprint,
        )
        from core.classification_contract import COMPRESSED_CLASSIFIER_REVISIONS

        is_combined = final_provenance["prompt_version"] == COMPRESSED_CLASSIFIER_REVISIONS[2]
        if is_combined != (tweet.get("_classification_pipeline") == "compressed8_pulse_v1"):
            raise ValueError("classification_release_producer_mismatch")
        release_findings = release_manifest = None
        if is_combined and not result.get("release_unresolved"):
            from core.classified_product_releases import prepare_publication_findings

            release_findings, release_manifest = prepare_publication_findings(
                post=post, tweet=tweet, result=result, previous_manifest=repeated_release_manifest,
            )

        if preserved_brands != expected and (promotion_retry or not is_combined):
            from core.classified_product_releases import (
                persist_release_only,
                read_publication_findings,
            )

            prior_release = read_publication_findings(post_id, allow_pending=True)
            if prior_release is not None:
                saved_release = {"valid": False, "release_only": True}
                if not persist_release_only(
                    post_id=post_id, tweet=tweet, result=saved_release, model=model,
                    run_id=run_id, preserve_selected=True,
                ):
                    raise ValueError("classification_release_only_not_persisted")

        final_judgment_ids = {}
        if "classification_trace" in result:
            final_judgment_ids = _persist_classification_trace(
                post_id=post_id,
                brand_ids=expected,
                trace=result["classification_trace"],
                final_by_brand=canonical,
                model=model,
                run_id=run_id,
                fingerprint=fingerprint,
                release_manifest=release_manifest,
                release_unresolved=result.get("release_unresolved") is True,
                release_overflow_deferred=result.get("release_overflow_deferred") is True,
                promotion_unresolved=result.get("promotion_unresolved") is True,
                promotion_retry_reason=(
                    "fill_unresolved_promotion"
                    if promotion_retry and not result.get("promotion_unresolved") else None
                ),
                feed_input_fingerprints=feed_input_fingerprints,
                feed_replacement_reasons=feed_replacement_reasons,
                identity_votes=identity_votes,
                source_tweet=tweet,
            )

        content_provenance = _v4_stage_provenance(
            result=result, stage="content", model=model, fingerprint=fingerprint,
        )
        brand_provenance = _v4_stage_provenance(
            result=result, stage="brand_interpretation", model=model, fingerprint=fingerprint,
        )
        final_trace_metadata: dict[str, Any] = {}
        trace = result.get("classification_trace")
        if isinstance(trace, dict) and isinstance(trace.get("final"), dict):
            final_trace_metadata = _trace_metadata(
                trace, trace["final"], model=model, fingerprint=fingerprint
            )
        state_taxonomy_version = (
            TAXONOMY_VERSION
            if is_v4
            else str(
                final_trace_metadata.get("taxonomy_version")
                or STAGE1_TAXONOMY_V3_VERSION
            )
        )
        state_prompt_version = (
            final_provenance["prompt_version"]
            if is_v4
            else STAGE1_PROMPT_V23_VERSION
        )
        for brand_id, classification in canonical.items():
            if brand_id in preserved_brands:
                continue
            PostBrandSignal.objects.filter(
                post_id=post_id, brand_id=brand_id
            ).delete()
            PostBrandProductLabel.objects.filter(
                post_id=post_id, brand_id=brand_id
            ).delete()
            state_defaults = {
                "contract_version": CONTRACT_VERSION,
                "taxonomy_version": state_taxonomy_version,
                "prompt_version": state_prompt_version,
                "model": model,
                "source_language": post.lang_detected or post.lang or "",
                "input_context_fingerprint": fingerprint,
                "outcome": classification["outcome"],
                "sentiment_id": classification["sentiment"],
                "selected_final_judgment_id": final_judgment_ids.get(brand_id),
            }
            if is_v4:
                # Keep the legacy scalar columns in lockstep for existing
                # readers while making the named National Stance fields the
                # current v4 identity.
                china_stance = classification["china_national_stance"]
                us_stance = classification["us_national_stance"]
                state_defaults.update(
                    china_national_stance_id=china_stance,
                    us_national_stance_id=us_stance,
                    china_nationalism_id=china_stance,
                    us_nationalism_id=us_stance,
                )
            else:
                state_defaults.update(
                    china_nationalism_id=classification["china_nationalism"],
                    us_nationalism_id=classification["us_nationalism"],
                )
            PostBrandClassificationState.objects.update_or_create(
                post_id=post_id,
                brand_id=brand_id,
                defaults=state_defaults,
            )
            if classification["outcome"] == "classified":
                PostBrandSignal.objects.bulk_create([
                    PostBrandSignal(
                        post_id=post_id, brand_id=brand_id, post_type_id=post_type,
                        sentiment_id=classification["sentiment"],
                    )
                    for post_type in classification["post_types"]
                ])
                PostBrandProductLabel.objects.bulk_create([
                    PostBrandProductLabel(
                        post_id=post_id, brand_id=brand_id, product_label_id=label,
                    )
                    for label in classification["product_labels"]
                ])
        if is_v4:
            from monitor.classification_persistence import persist_v4_extensions

            extension_outcome = persist_v4_extensions(
                post=post,
                canonical={brand_id: row for brand_id, row in canonical.items() if brand_id not in preserved_brands},
                result=result,
                final_judgment_ids=final_judgment_ids,
                fingerprint=fingerprint,
                contract_version=CONTRACT_VERSION,
                taxonomy_version=TAXONOMY_VERSION,
                model=model,
                content_prompt_version=content_provenance["prompt_version"],
                content_provider_role=content_provenance["provider_role"],
                brand_prompt_version=brand_provenance["prompt_version"],
                brand_provider_role=brand_provenance["provider_role"],
                tracked_catalog=tweet.get("tracked_brand_catalog") or [],
            )
            flag_result = _ClassificationPublishOutcome(extension_outcome)
        else:
            from monitor.unsanctioned_flags import persist_classifier_flags

            flag_result = persist_classifier_flags(
                post_id=post_id, classifier_result=result, run_id=run_id
            )
            if flag_result.outcome not in {"persisted", "cleared"}:
                raise ValueError("classifier_flags_invalid")
        if is_combined and not result.get("release_unresolved") and not promotion_retry:
            from core.classified_product_releases import persist_publication_findings

            persist_publication_findings(post=post, findings=release_findings, access_page=tweet.get("_cited_access_page"))
            from core.models import TargetedExtractionState

            TargetedExtractionState.objects.filter(
                post_id=post_id, role="model_release_extraction", prompt_version="model-release-extraction-v2",
                status__in=["pending", "failed"],
            ).update(status="succeeded", completed_at=django_timezone.now(), result_hash=None)
        elif is_combined and not result.get("release_unresolved") and promotion_retry:
            from core.classified_product_releases import (
                _selected_release_publication,
                persist_release_only,
            )

            if _selected_release_publication(post_id) is None:
                release_only = {**result, "valid": False, "release_only": True}
                if not persist_release_only(
                    post_id=post_id, tweet=tweet, result=release_only, model=model, run_id=run_id
                ):
                    raise ValueError("classification_release_only_not_persisted")
            elif tweet.get("_cited_access_page") is not None:
                if not persist_release_only(
                    post_id=post_id, tweet=tweet, result={"valid": False, "release_only": True}, model=model,
                    run_id=run_id, preserve_selected=True, supplement_access=True,
                ):
                    raise ValueError("classification_cited_page_not_persisted")
        if queue_release:
            from core.targeted_extraction import request_targeted_release

            request_targeted_release(post_id, model=queue_release_model or model,
                                     content_identity=queue_release_identity)
        if cfg is not None and not result.get("release_unresolved") and not result.get("promotion_unresolved"):
            _finish_enrichment_stage(
                post_ids=[post_id],
                run_id=run_id,
                stage="classification",
                succeeded_ids={post_id},
                error_code="classification_incomplete",
                cfg=cfg,
            )
        return flag_result


# ============================================================================
# Incremental harvest cursor (plan 2026-07-27-002, U1)
# ============================================================================
#
# v1 (x_monitor/run.py) swept a time window per call: it read
# call_state.last_completed_at, derived a `since_time` floor from it, fetched
# everything in that window, then advanced the cursor.  v2 shipped without
# this, so every 15-minute cycle re-requested the newest <=100 posts per query
# with no time bounds -- cycles overlapped heavily and anything that scrolled
# past that slice between cycles was lost.  That was ~half of daily volume.
#
# These helpers restore the cursor.  Two deliberate differences from v1:
#   * the first window is CLAMPED (see cfg.cycle.max_lookback) so a stale cursor cannot
#     request a multi-day sweep that would silently truncate against the
#     per-call page cap;
#   * the value written is the same instant passed as `until_time`, so
#     consecutive windows chain exactly (v1 never bounded the upper end and
#     leaned on the overlap to absorb the difference).

# Boundary overlap re-requested on each cycle so a post written in the same
# second as the previous cursor cannot fall between two windows.  Mirrors v1's
# CURSOR_OVERLAP_HOURS (x_monitor/run.py:67).  Duplicates are discarded by
# tweet_id dedup, so overlap is cheap; a gap is not recoverable.





# CallState.bucket is TextField(blank=True, default=""), but every v2
# PlannedCall carries bucket=None.  Normalize on both read and write so the
# two never address different rows.  Mirrors v1's _NULL_BUCKET_SENTINEL
# (x_monitor/store.py:455-459).
_NULL_BUCKET_SENTINEL = ""
_DEFAULT_CYCLE_CONFIG = CycleConfig()




def _matches_any_term(text: str, quoted_text: str, terms: list[str]) -> bool:
    """Return True if any term appears in text or quoted_text (case-insensitive).

    Used by the U5 post-fetch ban match in CycleRunner.run(). terms
    must already be lowercased. Empty terms list → no match.
    """
    if not terms:
        return False
    haystack = ((text or "") + "\n" + (quoted_text or "")).lower()
    return any(term in haystack for term in terms if term)


def _excluded_by_call(item: dict[str, Any], call: PlannedCall) -> bool:
    """Keep legacy exclusions; packed brand filters cannot veto another brand.

    Account mentions remain an independent, unfiltered retrieval path, as they
    were in B2/B3 before packing. No change to stored labels is made here.
    """
    from x_monitor.attribution import matches_brand_exclusion

    body, quoted = item.get("text") or "", item.get("quoted_text") or ""
    if _matches_any_term(body, quoted, [t.lower() for t in call.not_include if t]):
        return True
    if not call.brand_not_include:
        return False
    handles = {h.casefold() for h in call.unfiltered_handles}
    if handles and any(m.casefold() in handles for m in re.findall(
        r"(?<![A-Za-z0-9_@])@([A-Za-z0-9_]{1,15})(?![A-Za-z0-9_])", body + "\n" + quoted
    )):
        return False
    brands = item.get("brand_ids") or []
    return bool(brands) and all(
        matches_brand_exclusion(body + "\n" + quoted, call.brand_not_include.get(b, []))
        for b in brands
    )


def _apply_relevancy_gate(
    items: list[dict[str, Any]],
    *,
    call_id: str,
    llm_call,
) -> list[dict[str, Any]]:
    """Apply the U6 binary LLM relevancy gate to items.

    Per-item brand_id (set by _attribute_items) drives the gate via
    x_monitor.relevancy.should_apply_binary_gate. Drop decisions are
    returned; KEEP/uncertain items pass through. When llm_call is
    None the gate is a no-op (the constructor's default).
    """
    if llm_call is None:
        return items
    # Lazy import — x_monitor.relevancy is a thin module without
    # Django dependencies, but we keep the import deferred so the
    # cycle module can be imported in environments where the relevancy
    # gate is intentionally disabled.
    from x_monitor.relevancy import (
        call_binary_relevancy_llm,
        should_apply_binary_gate,
    )

    out: list[dict[str, Any]] = []
    for it in items:
        brand_hints = it.get("brand_id") or ""
        if not should_apply_binary_gate(
            call_id=call_id, brand_hints=brand_hints
        ):
            out.append(it)
            continue
        text = it.get("text") or ""
        verdict = call_binary_relevancy_llm(
            post_text=text,
            call_id=call_id,
            brand_hints=brand_hints,
            llm_call=llm_call,
        )
        if verdict.decision == "DROP":
            continue  # drop
        out.append(it)
    return out


def _item_created_epoch(it: dict[str, Any]) -> int | None:
    """Best-effort unix epoch for a normalized tweet dict (for window walks)."""
    raw_ep = it.get("created_at_epoch") or it.get("createdAtEpoch")
    if raw_ep is not None:
        try:
            return int(raw_ep)
        except (TypeError, ValueError):
            pass
    created_at_str = it.get("created_at") or it.get("createdAt") or ""
    if not created_at_str:
        return None
    for fmt in (
        "%a %b %d %H:%M:%S %z %Y",
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S%z",
    ):
        try:
            parsed = datetime.strptime(created_at_str, fmt)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return int(parsed.timestamp())
        except (ValueError, TypeError):
            continue
    try:
        parsed = datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp())
    except (ValueError, TypeError):
        return None


def _cursor_key(call: PlannedCall) -> dict[str, str]:
    """Build the call_state identity tuple for one planned call.

    Note that `brand_id` here is the *planner's placeholder*, not a real
    brand: "*" for the list-based Call A, and the first brand in iteration
    order for the B/C specs (x_monitor/query_plan.py:351, 370-379).
    Disambiguation between the seven rows is owned by `call_id`.  Never
    re-derive brand_id from post-attribution -- that would collapse several
    B/C specs onto one cursor row.

    `query_id` follows v1's convention of carrying the planner's call_id
    (x_monitor/run.py:199-203).
    """
    return {
        "brand_id": call.brand_id,
        "call_id": call.call_id,
        "call_kind": call.call_kind,
        "bucket": call.bucket or _NULL_BUCKET_SENTINEL,
        "query_id": call.call_id,
    }


def _search_request_envelope(api: Any) -> float:
    """KTD6: the client's own worst case for one search request.

    The multi-route client derives it from its search timeout and pacing;
    the single-provider client and test doubles keep the legacy 188 s
    ``timeout_s * (max_retries + 1) + 8``.
    """
    envelope = getattr(api, "search_request_envelope", None)
    if callable(envelope):
        return float(envelope())
    return legacy_request_envelope(
        getattr(api, "timeout_s", 60), getattr(api, "max_retries", 2)
    )


def _query_history_suppressed(api: Any):
    """KTD9: replays ignore the expected-results heuristic (window width)."""
    from contextlib import contextmanager

    @contextmanager
    def suppressed():
        if not hasattr(api, "query_history_enabled"):
            yield
            return
        previous = api.query_history_enabled
        api.query_history_enabled = False
        try:
            yield
        finally:
            api.query_history_enabled = previous

    return suppressed()


def _read_cursor_since(
    call: PlannedCall, *, now: datetime, cfg: Config | None = None,
    clamps: list[tuple[datetime, datetime]] | None = None,
) -> datetime:
    """Resolve the `since_time` floor for one call, clamped to cfg.cycle.max_lookback.

    Returns an aware UTC datetime, always.  Four cases:
      * no cursor row (cold start)  -> now - cfg.cycle.max_lookback
      * fresh cursor                -> cursor - cfg.cycle.cursor_overlap
      * stale cursor (or DB error)  -> now - cfg.cycle.max_lookback (the clamp)
      * future cursor (NTP rollback, a v1 legacy row whose TZ was
        mis-parsed, a manual psql write) -> now - cfg.cycle.cursor_overlap

    The future case is the subtle one: a prior AFTER now would otherwise
    produce since > until, TwitterAPI.io returns [] with no error, and the
    successful-empty-sweep advance rewinds the cursor to now -- permanently
    losing the (now, prior) span. Clamping since to (now - overlap) bounds
    the damage to a one-cycle re-fetch, which dedup absorbs.
    """
    cycle_cfg = cfg.cycle if cfg is not None else _DEFAULT_CYCLE_CONFIG
    max_lookback_hours = call.max_lookback_hours or cycle_cfg.max_lookback_hours
    floor = now - timedelta(hours=max_lookback_hours)
    ceiling = now - timedelta(seconds=cycle_cfg.cursor_overlap_seconds)
    try:
        row = CallState.objects.filter(**_cursor_key(call)).first()
        if row is None or row.last_completed_at is None:
            return floor
        prior = row.last_completed_at
        # Defensive: a naive value (USE_TZ flipped, a raw SQL insert, or a
        # value carried over from v1's ISO-string storage) would make the
        # comparison below raise TypeError. The per-call loop has no
        # try/except, so that would abort the WHOLE cycle -- all seven calls --
        # rather than degrade one. Coerce to UTC instead.
        if prior.tzinfo is None:
            logger.warning(
                "_read_cursor_since: naive last_completed_at for call_id=%s; "
                "assuming UTC",
                call.call_id,
            )
            prior = prior.replace(tzinfo=timezone.utc)
        # A prior in the FUTURE would invert the window (since > until),
        # make TwitterAPI.io return [] with no error, and the empty-sweep
        # advance would rewind the cursor to now -- permanently losing the
        # (now, prior) span. Clamp the lower bound to (now - overlap) so the
        # damage is bounded to a single re-fetch that dedup absorbs.
        if prior > now:
            logger.warning(
                "_read_cursor_since: future last_completed_at for call_id=%s "
                "(%s, ahead of now by %s); clamping to now - overlap. Likely "
                "causes: NTP rollback, v1 import with TZ mis-parse, or a "
                "manual DB write.",
                call.call_id,
                prior.isoformat(),
                prior - now,
            )
            return ceiling
        wanted = prior - timedelta(seconds=cycle_cfg.cursor_overlap_seconds)
        if wanted < floor:
            if prior < floor:
                # KTD8: the lookback clamp used to drop [prior, floor) silently.
                # (Only the overlap is lost when prior == floor, and the
                # previous window already covered it.)
                logger.warning(
                    "_read_cursor_since: stale cursor for call_id=%s (%s); live "
                    "window clamped to %s; uncovered span [%s, %s)",
                    call.call_id, prior.isoformat(), floor.isoformat(),
                    prior.isoformat(), floor.isoformat(),
                )
                if clamps is not None:
                    clamps.append((prior, floor))
            return floor
        return wanted
    except Exception as exc:
        logger.warning(
            "_read_cursor_since: cursor read failed for call_id=%s: %s; "
            "falling back to clamped lookback",
            call.call_id,
            exc,
        )
        return floor


def _advance_cursor(
    call: PlannedCall, *, upper_bound: datetime, now: datetime | None = None
) -> bool:
    """Record that this call swept through `upper_bound`. Returns success.

    `upper_bound` must be the exact instant passed to the API as
    `until_time`, so the next cycle's window begins where this one ended.

    Refuses to persist a value in the future. A future stored cursor
    would invert the next window (since > until), TwitterAPI.io would
    return [] with no error, and the successful-empty-sweep advance would
    rewind the cursor to now -- permanently losing the (now, prior) span.
    Reachable on NTP rollback, a v1 legacy import with TZ mis-parse, or a
    manual psql write. The in-tree writer is the only one we control, so
    refuse here and let the read-side clamp handle anything external.

    `now` is injectable so tests with a fixed `NOW` constant do not become
    time-sensitive.

    A cursor-write failure must never abort the cycle -- the posts are
    already stored, and not advancing only costs a bounded re-fetch that
    dedup discards.  So this logs and reports False rather than raising.
    """
    if upper_bound.tzinfo is None:
        raise ValueError(
            "_advance_cursor requires an aware datetime; got a naive one "
            "(CallState.last_completed_at is TIMESTAMPTZ under USE_TZ=True)"
        )
    if upper_bound > (now or datetime.now(timezone.utc)):
        raise ValueError(
            f"_advance_cursor refuses a future upper_bound ({upper_bound}); "
            "would invert the next window and lose data. Investigate clock "
            "or call site before allowing it."
        )
    try:
        CallState.objects.update_or_create(
            **_cursor_key(call),
            defaults={"last_completed_at": upper_bound},
        )
        return True
    except Exception as exc:
        logger.warning(
            "_advance_cursor: failed to advance call_state for call_id=%s "
            "(kind=%s brand=%s): %s -- next cycle will re-sweep this window",
            call.call_id,
            call.call_kind,
            call.brand_id,
            exc,
        )
        return False


def _load_primary_keywords() -> dict[str, list[str]]:
    """Load {brand_id: [pattern, ...]} for is_primary=1 keywords from the DB.

    Mirrors Store.read_primary_brand_keywords() but via Django ORM.
    Returns empty dict on DB unavailability (safe for dry-run).
    """
    out: dict[str, list[str]] = {}
    try:
        for kw in BrandKeyword.objects.filter(is_primary=True).select_related("brand"):
            brand_id = kw.brand_id
            out.setdefault(brand_id, []).append(kw.pattern)
    except Exception as exc:
        logger.warning("_load_primary_keywords: DB read failed: %s", exc)
    return out


def _load_brand_search_terms() -> dict[str, str]:
    """Load {term: brand_id} map from brand_search_terms table.

    Mirrors Store.read_brand_search_terms() but via Django ORM.
    Returns empty dict on DB unavailability.
    """
    out: dict[str, str] = {}
    try:
        for st in BrandSearchTerm.objects.all():
            out[st.term.lower()] = st.brand_id
    except Exception as exc:
        logger.warning("_load_brand_search_terms: DB read failed: %s", exc)
    # Fold brand aliases into the map so CJK / short-form tokens resolve.
    for alias, brand_id in _BRAND_ALIASES.items():
        out.setdefault(alias.lower(), brand_id)
    return out


def _build_brand_index(
    models: list[str],
) -> Any:
    """Build the live body-attribution index from enabled DB keywords.

    ``BrandKeyword`` is the attribution source of truth. Search policy is
    loaded as the source of truth for what the cycle emits, then every active
    policy token must have a literal DB mapping before this index is returned.
    Do not synthesize nickname rows: that masks onboarding and schema drift.

    ``BrandSearchTerm`` is loaded separately by the caller only for query
    provenance; it is not a body-keyword fallback.
    """
    from collections import defaultdict

    from x_monitor.harvest_policy import load_policy
    from x_monitor.specs_from_policy import (
        active_policy_tokens,
        normalize_policy_token,
    )

    policy = load_policy(Path("config") / "harvest_policy.yaml")
    expected = active_policy_tokens(policy, brand_nicknames=models)

    try:
        rows = list(
            BrandKeyword.objects.filter(
                brand_id__in=models,
                brand__is_sentinel=False,
            ).values_list("brand_id", "pattern", "is_regex")
        )
    except DatabaseError as exc:
        logger.exception("_build_brand_index: BrandKeyword DB read failed")
        raise RuntimeError(
            "BrandKeyword DB read failed during attribution preflight"
        ) from exc

    literal_by_brand: dict[str, set[str]] = defaultdict(set)
    keyword_triples: list[tuple[str, str, bool]] = []
    for brand_id, pattern, is_regex in rows:
        compiled_pattern = (
            str(pattern) if is_regex else normalize_policy_token(pattern)
        )
        if not compiled_pattern:
            continue
        keyword_triples.append(
            (str(brand_id), compiled_pattern, bool(is_regex))
        )
        if not is_regex:
            literal_by_brand[brand_id].add(compiled_pattern)

    missing = sorted(
        (brand_id, token)
        for brand_id, tokens in expected.items()
        for token in tokens
        if token not in literal_by_brand.get(brand_id, set())
    )
    if missing:
        formatted = ", ".join(f"{brand}/{token}" for brand, token in missing)
        raise ValueError(
            "BrandKeyword coverage is incomplete for active policy tokens: "
            f"{formatted}"
        )

    return compile_keyword_index(keyword_triples, policy=policy)


def _resolve_enabled_models(cfg: Config, brand_filter: list[str] | None = None) -> list[str]:
    """Resolve the enabled model list for a cycle.

    Reads from Config.enabled_models (plan 2026-08-01-001 U2). When
    brand_filter is set (--brands CLI flag), restricts to that subset,
    intersected with the brands that exist in the DB.
    """
    base = list(cfg.enabled_models)
    if not brand_filter:
        return base
    existing = set(
        Brand.objects.filter(nickname__in=brand_filter).values_list(
            "nickname", flat=True
        )
    )
    return [b for b in brand_filter if b in existing]
def _resolve_x_monitor_list_id(cfg: Config) -> int | None:
    """Resolve the X list ID from Config.

    The Config schema's x_monitor_list_id is read from config.yaml directly.
    """
    list_id = cfg.x_monitor_list_id
    if list_id is None:
        return None
    try:
        return int(list_id)
    except (TypeError, ValueError):
        return None


def _resolve_x_query_specs(
    cfg: Config,
    *,
    policy: HarvestPolicy | None = None,
) -> list[XQuerySpec]:
    """Resolve per-cycle XQuerySpec list.

    The brand-centric harvest policy is the only live Django search source.
    Missing or invalid policy is a preflight error; checked-in
    ``cfg.x_query_specs`` remains available for explicitly injected local
    fixtures and legacy CLI consumers, but is never a production fallback.

    Returns:
        list[XQuerySpec] ready for plan_calls(). Already validated by
        the policy loader.
    """
    from x_monitor.harvest_policy import load_policy
    from x_monitor.specs_from_policy import (
        specs_from_policy,
        validate_derived_call_ids,
    )

    # Do not check exists() and silently select a second source. Let the
    # missing-file exception identify the failed live preflight explicitly.
    if policy is None:
        policy = load_policy(Path("config") / "harvest_policy.yaml")
    specs = validate_derived_call_ids(
        specs_from_policy(policy, brand_nicknames=cfg.enabled_models), policy=policy
    )
    return list(specs)


def _upsert_account(raw: dict[str, Any]) -> Account | None:
    """Create or update an Account row from a normalized tweet dict.

    Returns the Account instance or None if the tweet has no author info.

    Dual-write (U3, R14): the Account table carries a denormalized snapshot of
    author fields that overlap with the new posts.author_* columns. Update
    Account here so downstream consumers that key off Account don't lose
    recency. Use the *correct* key names — the prior version referenced
    `author_followers` / `author_following` (without the `_count` suffix) and
    the normalize layer never set those, so the corresponding Account fields
    were silently never written.
    """
    author_id = str(raw.get("author_id") or raw.get("authorId") or "")
    if not author_id:
        return None
    candidates: dict[str, Any] = {}
    present: set[str] = set()
    field_keys = {
        "handle": ("author_handle", "authorHandle"),
        "display_name": ("author_display_name", "author_name", "authorName"),
        "verified": ("author_verified", "authorVerified"),
        "followers_count": ("author_followers_count",),
        "following_count": ("author_following_count",),
        "favourites_count": ("author_favourites_count",),
        "statuses_count": ("author_statuses_count",),
        "media_count": ("author_media_count",),
        "fast_followers_count": ("author_fast_followers_count",),
        "is_blue_verified": ("author_is_blue_verified",),
        "protected": ("author_protected",),
        "verified_type": ("author_verified_type",),
        "profile_picture": ("author_profile_picture",),
        "location": ("author_location",),
        "description": ("author_description",),
        "profile_bio_text": ("author_profile_bio_text",),
        "created_at": ("author_created_at_raw",),
    }
    for field_name, source_keys in field_keys.items():
        for source_key in source_keys:
            if source_key in raw and raw[source_key] is not None:
                candidates[field_name] = raw[source_key]
                present.add(field_name)
                break

    if "created_at" in candidates and isinstance(candidates["created_at"], str):
        parsed = None
        for fmt in (
            "%a %b %d %H:%M:%S %z %Y",
            "%Y-%m-%dT%H:%M:%S.%fZ",
            "%Y-%m-%dT%H:%M:%SZ",
        ):
            try:
                parsed = datetime.strptime(candidates["created_at"], fmt)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                break
            except ValueError:
                continue
        candidates["created_at"] = parsed or candidates["created_at"]

    if "author_affiliates_highlighted_label" in raw:
        from monitor.twitterapi.user_about import SchemaDriftError, flatten_label

        try:
            label_values, label_fields = flatten_label(
                raw["author_affiliates_highlighted_label"],
                prefix="affiliate_label",
                path="post.author_affiliates_highlighted_label",
                post_shape=True,
            )
        except SchemaDriftError:
            label_fields = {
                "affiliate_label_badge_url",
                "affiliate_label_description",
                "affiliate_label_url",
                "affiliate_label_url_type",
                "affiliate_label_user_label_display_type",
                "affiliate_label_user_label_type",
            }
            label_values = {field: object() for field in label_fields}
        candidates.update(label_values)
        present.update(label_fields)

    outcome = Account.apply_observation(
        author_id=author_id,
        observed_author_id=author_id,
        source="post",
        observed_at=django_timezone.now(),
        candidates=candidates,
        present_fields=present,
    )
    if outcome.rejected_fields:
        logger.warning(
            "account post observation rejected fields=%s",
            sorted(outcome.rejected_fields),
        )
    return outcome.account


@transaction.atomic
def _upsert_post(
    raw: dict[str, Any], account: Account | None = None
) -> tuple[Post | None, bool]:
    """Create or update a Post row from a normalized tweet dict.

    Returns ``(Post, created)`` or ``(None, False)`` when the tweet has no id.

    Posts.raw denormalization (U3): writes both the typed columns (per
    `docs/plans/2026-07-27-004-…`) AND the `raw` JSONField for one release
    cycle. The dual-write is removed in U4 once the harvest has had ≥1
    cycle on the new code. The `quoted_status_id` is gated by Policy A
    (only set if the parent tweet_id already exists in posts).
    """
    tweet_id = str(raw.get("id") or raw.get("tweet_id") or "")
    if not tweet_id:
        return None, False
    defaults: dict[str, Any] = {}
    if account is not None:
        defaults["author"] = account
    handle = raw.get("author_handle") or raw.get("authorHandle") or ""
    if handle:
        defaults["author_handle"] = handle
    text = raw.get("text") or ""
    if text:
        defaults["text"] = text
    lang = raw.get("lang") or ""
    if lang:
        defaults["lang"] = lang
    created_at_str = raw.get("created_at") or raw.get("createdAt") or ""
    if created_at_str:
        parsed = None
        for fmt in (
            "%a %b %d %H:%M:%S %z %Y",   # Twitter API: "Wed Jul 22 03:40:35 +0000 2026"
            "%Y-%m-%dT%H:%M:%S.%fZ",
            "%Y-%m-%dT%H:%M:%SZ",
            "%Y-%m-%dT%H:%M:%S%z",
        ):
            try:
                parsed = datetime.strptime(created_at_str, fmt).replace(tzinfo=timezone.utc)
                break
            except (ValueError, TypeError):
                continue
        if parsed is None:
            try:
                parsed = datetime.fromisoformat(
                    created_at_str.replace("Z", "+00:00")
                )
            except (ValueError, TypeError):
                pass
        if parsed:
            defaults["created_at"] = parsed
    like_count = raw.get("like_count")
    if like_count is None:
        like_count = raw.get("likeCount")
    if like_count is not None:
        defaults["like_count"] = int(like_count)
    retweet_count = raw.get("retweet_count")
    if retweet_count is None:
        retweet_count = raw.get("retweetCount")
    if retweet_count is not None:
        defaults["retweet_count"] = int(retweet_count)
    reply_count = raw.get("reply_count")
    if reply_count is None:
        reply_count = raw.get("replyCount")
    if reply_count is not None:
        defaults["reply_count"] = int(reply_count)
    quote_count = raw.get("quote_count")
    if quote_count is None:
        quote_count = raw.get("quoteCount")
    if quote_count is not None:
        defaults["quote_count"] = int(quote_count)
    in_reply_to = raw.get("in_reply_to_user_id") or raw.get("inReplyToUserId") or ""
    if in_reply_to:
        defaults["in_reply_to_user_id"] = str(in_reply_to)
    quoted_id = raw.get("quoted_status_id") or raw.get("quotedStatusId") or ""
    if quoted_id:
        # quoted_status_id is a FK to Post (self); must be a Post instance
        # or None. Look up the parent Post first; if it doesn't exist
        # (not yet harvested), leave the FK unset (NULL via
        # on_delete=SET_NULL).
        # The 2026-07-31 cycle run hit 8 persist failures because this
        # was passing the raw tweet-id string into a FK field.
        try:
            parent_post = Post.objects.filter(tweet_id=str(quoted_id)).only("tweet_id").first()
            if parent_post is not None:
                defaults["quoted_status_id"] = parent_post
            # else: leave FK unset; will be populated when parent is harvested
        except Exception:
            pass
    conversation_id = raw.get("conversation_id") or raw.get("conversationId") or ""
    if conversation_id:
        defaults["conversation_id"] = str(conversation_id)
    entities = merge_entities({}, raw.get("entities"))
    source_qid = raw.get("source_query_id") or raw.get("sourceQueryId") or ""
    if source_qid:
        defaults["source_query_id"] = source_qid
    quoted_text = raw.get("quoted_text") or ""
    if quoted_text:
        defaults["quoted_text"] = quoted_text
    created_at_epoch = raw.get("created_at_epoch") or raw.get("createdAtEpoch")
    if created_at_epoch is not None:
        defaults["created_at_epoch"] = int(created_at_epoch)

    # --- § 1.2 New tweet top-level typed columns (U3).
    # Per § 1.7: new fields use NULL-when-absent, not 0/false coercion. The
    # `is not None` guard skips both missing keys AND None sentinels; the
    # normalize layer uses None for absent keys (not 0).
    account_count_columns = {
        "author_followers_count",
        "author_following_count",
        "author_media_count",
        "author_statuses_count",
        "author_favourites_count",
        "author_fast_followers_count",
    }
    account_boolean_columns = {"author_verified", "author_is_blue_verified"}
    for col, val in (
        ("created_at_raw", raw.get("created_at_raw")),
        ("bookmark_count", raw.get("bookmark_count")),
        ("is_reply", raw.get("is_reply")),
        ("is_retweet", raw.get("is_retweet")),
        ("is_quote", raw.get("is_quote")),
        ("in_reply_to_id", raw.get("in_reply_to_id")),
        ("in_reply_to_username", raw.get("in_reply_to_username")),
        ("tweet_type", raw.get("tweet_type")),
        ("tweet_url", raw.get("tweet_url")),
        ("tweet_twitter_url", raw.get("tweet_twitter_url")),
        ("card", raw.get("card")),
        ("place", raw.get("place")),
        ("client_source", raw.get("client_source")),
        ("view_count", raw.get("view_count")),
        ("article", raw.get("article")),
        ("is_limited_reply", raw.get("is_limited_reply")),
        ("community_info", raw.get("community_info")),
        ("display_text_range", raw.get("display_text_range")),
        ("extended_entities", raw.get("extended_entities")),
        ("quoted_author_handle", raw.get("quoted_author_handle")),
    ):
        if val is not None:
            defaults[col] = val

    # --- § 1.3 New author typed columns (U3).
    for col, val in (
        ("author_name", raw.get("author_name")),
        ("author_followers_count", raw.get("author_followers_count")),
        ("author_following_count", raw.get("author_following_count")),
        ("author_verified", raw.get("author_verified")),
        ("author_is_blue_verified", raw.get("author_is_blue_verified")),
        ("author_verified_type", raw.get("author_verified_type")),
        ("author_is_translator", raw.get("author_is_translator")),
        ("author_is_automated", raw.get("author_is_automated")),
        ("author_automated_by", raw.get("author_automated_by")),
        ("author_description", raw.get("author_description")),
        ("author_media_count", raw.get("author_media_count")),
        ("author_statuses_count", raw.get("author_statuses_count")),
        ("author_favourites_count", raw.get("author_favourites_count")),
        ("author_fast_followers_count", raw.get("author_fast_followers_count")),
        ("author_can_dm", raw.get("author_can_dm")),
        ("author_can_media_tag", raw.get("author_can_media_tag")),
        ("author_profile_picture", raw.get("author_profile_picture")),
        ("author_profile_bio", raw.get("author_profile_bio")),
        ("author_cover_picture", raw.get("author_cover_picture")),
        ("author_pinned_tweet_ids", raw.get("author_pinned_tweet_ids")),
        ("author_affiliates_highlighted_label",
         raw.get("author_affiliates_highlighted_label")),
        ("author_withheld_in_countries",
         raw.get("author_withheld_in_countries")),
        ("author_possibly_sensitive", raw.get("author_possibly_sensitive")),
        ("author_has_custom_timelines",
         raw.get("author_has_custom_timelines")),
        ("author_entities", raw.get("author_entities")),
        ("author_twitter_url", raw.get("author_twitter_url")),
        ("author_type", raw.get("author_type")),
        ("author_url", raw.get("author_url")),
        ("author_created_at_raw", raw.get("author_created_at_raw")),
        ("author_status", raw.get("author_status")),
    ):
        if col in account_count_columns and (
            type(val) is not int or val < 0 or val > 2_147_483_647
        ):
            continue
        if col in account_boolean_columns and type(val) is not bool:
            continue
        if val is not None:
            defaults[col] = val

    if "author_verified_type" in defaults:
        from core.source_vocabulary import reference_id

        defaults["author_verified_type_id"] = reference_id(
            "account_verification_types", "x", defaults.pop("author_verified_type")
        )
    # update_or_create locks an existing row. Keep that lock until entity
    # merging finishes, so concurrent partial observations cannot lose data.
    with transaction.atomic():
        post, created = Post.objects.update_or_create(
            tweet_id=tweet_id, defaults=defaults,
            create_defaults={**defaults, **({"entities": entities} if entities else {})},
        )
        if not created and entities:
            merged = merge_entities(post.entities, entities)
            if merged != post.entities:
                post.entities = merged
                post.save(update_fields=["entities"])
    if raw.get("author_location") is not None:
        from core.geolocation_evidence import write_source_evidence

        write_source_evidence(post, reported_author_location=raw["author_location"])
        post.refresh_from_db(fields=["author_geolocation"])
    return post, created


def persist_x_post(raw):
    """Shared normalized Post/account ingestion for harvest and owned source lookups."""
    return _upsert_post(raw, account=_upsert_account(raw))


def _persist_attribution(
    post: Post,
    brand_ids: list[str],
    mentions: list[MentionRow],
    classifications: dict[str, tuple[str, str]] | None = None,
    *,
    allow_unattributed: bool = False,
) -> int:
    """Persist PostBrand, PostBrandMention, and PostBrandSignal rows.

    Idempotent: uses get_or_create for junction tables, update_or_create
    for signals.

    Returns the number of brands this post was attributed to.
    """
    n = 0
    seen_sources: set[tuple[str, str, str]] = set()  # (brand_id, source) for dedup
    for mention in mentions:
        if not mention.brand_id or mention.brand_id == UNATTRIBUTED_BRAND_ID:
            continue
        bid = mention.brand_id
        # PostBrand (junction)
        PostBrand.objects.get_or_create(
            post=post,
            brand_id=bid,
            defaults={"weight": 1.0},
        )
        # PostBrandMention (one per source per brand)
        source_key = (bid, mention.source or "body_keyword")
        if source_key not in seen_sources:
            seen_sources.add(source_key)
            PostBrandMention.objects.get_or_create(
                post=post,
                brand_id=bid,
                source=mention.source or "body_keyword",
                defaults={"raw_token": mention.raw_token or ""},
            )
        if bid not in brand_ids:
            brand_ids.append(bid)
        n += 1

    # A global discovery post may be relevant before its organization has a
    # reviewed Brand row. Persist only the explicit sentinel edge; ordinary
    # brand edges remain owned by the mention loop above.
    if allow_unattributed and UNATTRIBUTED_BRAND_ID in brand_ids:
        PostBrand.objects.get_or_create(
            post=post,
            brand_id=UNATTRIBUTED_BRAND_ID,
            defaults={"weight": 1.0},
        )

    # PostBrandSignal (per brand, per post_type)
    if classifications:
        for bid, (post_type, sentiment) in classifications.items():
            # Ensure the lookup keys exist
            pt_key, _ = PostTypeKey.objects.get_or_create(key=post_type)
            sent_key, _ = SentimentKey.objects.get_or_create(key=sentiment)
            PostBrandSignal.objects.update_or_create(
                post=post,
                brand_id=bid,
                post_type=pt_key,
                defaults={"sentiment": sent_key},
            )
    return len(set(brand_ids))


# ============================================================================
# CycleRunner
# ============================================================================


def _repair_result_matches_manifest(
    result: Any, expected: dict[str, Any],
) -> bool:
    """Fail closed unless a selected result is the reviewed complete judgment."""
    if not isinstance(result, dict) or result.get("valid") is not True:
        return False
    trace = result.get("classification_trace")
    if not isinstance(trace, dict):
        return False
    content = trace.get("content")
    brand = trace.get("brand_interpretation")
    final = trace.get("final")
    if not all(isinstance(stage, dict) for stage in (content, brand, final)):
        return False
    content_revision, brand_revision, merge_revision = _two_role_revisions("deepseek_0731")
    return (
        content.get("role_revision") == content_revision
        and brand.get("role_revision") == brand_revision
        and final.get("role_revision") == merge_revision
        and final.get("input_context_fingerprint")
        == expected.get("input_context_fingerprint")
        and final.get("by_brand") == expected.get("by_brand")
        and result.get("by_brand") == expected.get("by_brand")
        and result.get("untracked_brand_promotions")
        == expected.get("untracked_brand_promotions")
        and result.get("promoted_subjects") == expected.get("promoted_subjects")
    )


def plan_calls_for_cycle(
    cfg: Config | None = None,
    *,
    validate_query_lengths: bool = True,
) -> list[PlannedCall]:
    """Plan harvest calls from settings — shared by CycleRunner and backfill.

    Reads X_MONITOR_LIST_ID, brand filter, primary keywords, and
    x_query_specs from Django settings. Returns empty list when the
    list ID is not configured.

    The optional `cfg` parameter exists so production callers can pass
    the loaded Config (avoids a second disk read for callers that
    already loaded it). When `cfg is None`, the function falls back
    to load_config(Path("config.yaml")) — preserving backward
    compatibility with test monkeypatches that shim the function
    with zero-arg lambdas.
    """
    if cfg is None:
        cfg = load_config(Path("config.yaml"))

    list_id = _resolve_x_monitor_list_id(cfg)
    if list_id is None:
        logger.warning(
            "plan_calls_for_cycle: X_MONITOR_LIST_ID not set — "
            "Call A is list-based; without it no calls are planned."
        )
        return []

    from x_monitor.harvest_policy import load_policy
    from x_monitor.specs_from_policy import (
        primary_keywords_from_policy,
        specs_from_policy,
    )

    policy = load_policy(Path("config") / "harvest_policy.yaml")
    brand_filter_raw = getattr(settings, "X_MONITOR_CYCLE_BRAND_FILTER", None)
    brand_filter: list[str] = []
    if brand_filter_raw and isinstance(brand_filter_raw, str):
        brand_filter = [b.strip() for b in brand_filter_raw.split(",") if b.strip()]
    if brand_filter:
        # A historical backfill must narrow both the query contents and the
        # attribution index. Full scheduled runs retain the exact-call-set
        # validation in _resolve_x_query_specs; a deliberate brand subset is
        # allowed to emit only the paths that apply to that subset.
        x_query_specs = specs_from_policy(
            policy,
            brand_nicknames=brand_filter,
        )
        selected_models = brand_filter
        logger.info("plan_calls_for_cycle: brand filter active — %s", brand_filter)
    else:
        x_query_specs = _resolve_x_query_specs(cfg, policy=policy)
        selected_models = list(cfg.enabled_models)
    primary_keywords = primary_keywords_from_policy(
        policy,
        brand_nicknames=selected_models,
    )

    calls = plan_calls(
        list_id,
        x_query_specs,
        primary_keywords=primary_keywords,
        validate_query_lengths=validate_query_lengths,
    )
    calls.extend(plan_discovery_calls(cfg, list_id=int(list_id)))
    return calls


class CycleRunner:
    """Orchestrates one full harvest cycle.

    Usage:
        runner = CycleRunner(dry_run=True)
        stats = runner.run()
    """

    def __init__(
        self,
        *,
        cfg: Config | None = None,
        dry_run: bool = False,
        cycle_kind: str = "manual",
        _backfill_call_ids: list[str] | None = None,
        _max_llm_calls: int | None = None,
        _backfill_context: Any | None = None,
        _relevancy_llm_call=None,
        _targeted_extraction_calls: dict[str, Any] | None = None,
        _official_company_call=None,
        _official_list_client=None,
        _post_fetch_clients: dict[str, Any] | None = None,
        _clock=None,
        _monotonic=None,
        _collection_window_end: datetime | None = None,
        _cycle_started_monotonic: float | None = None,
        _planned_calls: list[PlannedCall] | tuple[PlannedCall, ...] | None = None,
        _brand_index: Any | None = None,
        _brand_search_terms: dict[str, str] | None = None,
        _profile_brand_references: Any | None = None,
    ) -> None:
        # Single config source-of-truth (plan 2026-08-01-001). When None,
        # load from config.yaml at the repo root. Tests pass a pre-built
        # Config to avoid disk I/O.
        if cfg is None:
            cfg = load_config(Path("config.yaml"))
        self.cfg = cfg
        self.dry_run = dry_run
        self.cycle_kind = cycle_kind  # 'scheduled' or 'manual'
        # If set, only execute these call IDs (all must be in the plan).
        # Used by the backfill command for batched, resumable execution.
        self._backfill_call_ids = _backfill_call_ids
        # Hard cap on LLM batches per invocation.  None = no cap.
        # Used by the backfill command to limit API spend on large windows.
        self._max_llm_calls = _max_llm_calls
        self._backfill_context = _backfill_context
        self._scheduled_lineage = None
        if _backfill_context is not None and cycle_kind != "backfill":
            raise ValueError("historical context requires cycle_kind=backfill")
        self._backfill_fetch_receipt: dict[str, Any] = {}
        # U6 runtime wire-in: injected llm_call(system, user) -> str
        # dependency for the binary relevancy gate (R19a +
        # x_monitor/relevancy.py). Default None → gate is a no-op (KEEP).
        # Production wire-in passes an anthropic_messages_call function.
        self._relevancy_llm_call = _relevancy_llm_call
        self._targeted_extraction_calls = dict(_targeted_extraction_calls or {})
        self._official_company_call = _official_company_call
        self._official_list_client = _official_list_client
        self._post_fetch_clients = _post_fetch_clients
        self._optional_calls_remaining = cfg.targeted_extraction.max_calls_per_cycle
        # U14 keeps server-owned clocks injectable for deterministic latency
        # proof. Production defaults remain the wall/monotonic clocks.
        self._clock = _clock or (lambda: datetime.now(timezone.utc))
        self._monotonic = _monotonic or time.monotonic
        self._collection_window_end = _collection_window_end
        self._cycle_started_monotonic = _cycle_started_monotonic
        self._cached_planned_calls: tuple[PlannedCall, ...] | None = (
            tuple(_planned_calls) if _planned_calls is not None else None
        )
        self._cached_brand_index = _brand_index
        self._cached_brand_search_terms = _brand_search_terms
        self._profile_brand_references = _profile_brand_references
        self._llm_call_count: int = 0
        # KTD6 first-page fairness: ordinary calls after the current one that
        # have not been sent this cycle. Zero outside the live call loop.
        self._unsent_calls_after: int = 0
        self._last_window_clamp: tuple[datetime, datetime] | None = None
        # U6 counted events (previously only error strings).
        self._backlog_capacity_refused: int = 0
        self._clamped_spans_queued: int = 0
        self._clamped_spans_uncovered: int = 0

        # Per-cycle accumulators for the run summary
        self._posts_seen: int = 0
        self._posts_inserted: int = 0
        self._scheduled_inserted_post_ids: set[str] = set()
        self._posts_updated: int = 0
        self._posts_persist_failed: int = 0
        self._posts_attributed: int = 0
        self._api_calls: int = 0
        self._latency_observations: list[dict[str, Any]] = []
        self._discovery_kept_posts: list[dict[str, Any]] = []
        self._errors: list[str] = []
        # Plan 2026-08-01-002 U4: typed counters surfaced via --json
        # n_errors_by_type. Each key represents a class of tolerated error
        # the cycle can recover from. The dashboard uses these to flag
        # silent-failure modes (e.g., "translator_batch_failed > 0 for 3
        # cycles in a row" = lang_detected regression in production).
        self._error_counts: dict[str, int] = {
            "translator_batch_failed": 0,
            "classifier_batch_failed": 0,
            "translator_unavailable": 0,
            "classifier_unavailable": 0,
            "classifier_flags_invalid": 0,
            "targeted_extraction_failed": 0,
            "synthesis_prewarm_failed": 0,
            "enrichment_quarantined": 0,
        }

    def _search_tail_seconds(self, api: Any) -> float:
        """KTD6 reserved tail; zero for the single-provider client."""
        if not getattr(api, "routed_search", False):
            return 0.0
        return search_tail_seconds(
            self.cfg,
            metrics_request_envelope=legacy_request_envelope(
                getattr(api, "timeout_s", 60), getattr(api, "max_retries", 2)
            ),
        )

    def _first_page_reserve_seconds(self, api: Any) -> float:
        reserve = getattr(api, "first_page_reserve", None)
        if not callable(reserve) or not getattr(api, "routed_search", False):
            return 0.0
        return float(reserve()) * self._unsent_calls_after

    def _note_transfer(self, transfer: Any) -> None:
        if getattr(transfer, "outcome", None) == "capacity_refused":
            self._backlog_capacity_refused += 1

    def _record_clamped_span(self, call: PlannedCall, *, now: datetime) -> str | None:
        """KTD8: queue the span a stale cursor's lookback clamp skipped.

        The span coalesces with overlapping pending windows for the call
        through ``normalize_residual``. A span older than the backlog's
        ``max_age_hours`` is logged and counted as uncovered instead; it
        belongs to an operator-run X post backfill.
        """
        clamp = self._last_window_clamp
        self._last_window_clamp = None
        if clamp is None:
            return None
        since, until = clamp
        backlog_cfg = self.cfg.harvest.backlog
        since = since.replace(microsecond=0)
        until = until.replace(microsecond=0)
        if since >= until:
            return None
        if since < now - timedelta(hours=backlog_cfg.max_age_hours):
            logger.warning(
                "run: call_id=%s clamped span [%s, %s) is older than %sh; "
                "left for an X post backfill",
                call.call_id, since.isoformat(), until.isoformat(), backlog_cfg.max_age_hours,
            )
            self._clamped_spans_uncovered += 1
            return "uncovered_too_old"
        try:
            with transaction.atomic():
                result = HarvestBacklogWindow.objects.normalize_residual(
                    call_identity=_cursor_key(call),
                    original_since=since,
                    original_until=until,
                    remaining_since=since,
                    remaining_until=until,
                    reason_code="lookback_clamp",
                    pending_limit=backlog_cfg.pending_per_call,
                    quarantined_limit=backlog_cfg.quarantined_per_call,
                )
        except (DatabaseError, ValueError) as exc:
            logger.warning("run: clamped span for %s was not recorded: %s", call.call_id, exc)
            self._clamped_spans_uncovered += 1
            self._errors.append(f"coverage.{call.call_id}: clamp_record_failed")
            return "record_failed"
        if not result.ownership_recorded:
            self._backlog_capacity_refused += 1
            self._clamped_spans_uncovered += 1
            self._errors.append(f"coverage.{call.call_id}: clamp_capacity_refused")
            return "capacity_refused"
        self._clamped_spans_queued += 1
        return result.outcome

    @property
    def twitterapi_credential_purpose(self) -> TwitterApiCredentialPurpose:
        """Resolve the credential lane without a permissive default."""

        if self.cycle_kind == "scheduled":
            return TwitterApiCredentialPurpose.SCHEDULED
        if self.cycle_kind in {"manual", "backfill"}:
            return TwitterApiCredentialPurpose.ON_DEMAND
        raise ValueError(f"unsupported cycle kind: {self.cycle_kind!r}")

    def _wall_now(self) -> datetime:
        """Return the server-owned wall clock used by U14 evidence."""

        value = self._clock()
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def _now_iso(self) -> str:
        return self._wall_now().isoformat(timespec="seconds")

    def _profile_receipt_time(self, item: dict[str, Any]) -> datetime | None:
        """Use the actual page receipt when the client supplied its clock."""
        received = item.get("_api_received_at")
        if isinstance(received, str):
            try:
                parsed = datetime.fromisoformat(received)
                if parsed.utcoffset() is not None:
                    return parsed.astimezone(UTC)
            except ValueError:
                pass
        # Preserve capture_post_profile_snapshot's persisted fetched_at fallback
        # for compatibility clients that cannot prove a fresh receipt clock.
        return None

    def _record_latency_observations(self, items: list[dict[str, Any]]) -> None:
        for item in items:
            tweet_id = str(item.get("id") or item.get("tweet_id") or "")
            received = item.get("_api_received_at")
            committed = item.get("_db_committed_at")
            if tweet_id and received and committed:
                self._latency_observations.append(
                    {
                        "tweet_id": tweet_id,
                        "api_received_at": received,
                        "db_committed_at": committed,
                    }
                )

    @staticmethod
    def _page_receipt_timing(
        items: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], str | None, float | None]:
        seen: set[tuple[int, str]] = set()
        rows: list[dict[str, Any]] = []
        receipt_monos: list[float] = []
        for item in items:
            received = item.get("_api_received_at")
            page = item.get("_api_page_number")
            if not received or page is None:
                continue
            try:
                page_number = int(page)
            except (TypeError, ValueError):
                continue
            key = (page_number, str(received))
            if key in seen:
                continue
            seen.add(key)
            rows.append({"page_number": page_number, "received_at": str(received)})
            if item.get("_api_received_monotonic") is not None:
                try:
                    receipt_monos.append(float(item["_api_received_monotonic"]))
                except (TypeError, ValueError):
                    pass
        rows = sorted(rows, key=lambda row: (row["page_number"], row["received_at"]))
        first_received = rows[0]["received_at"] if rows else None
        first_mono = min(receipt_monos) if receipt_monos else None
        return rows, first_received, first_mono

    def _finish_summary(
        self,
        summary: dict[str, Any],
        *,
        started_monotonic: float,
        api: Any | None = None,
    ) -> dict[str, Any]:
        """Apply the final server-owned clocks and emit one canonical record."""

        if summary["status"] == "running":
            summary["status"] = "completed" if not self._errors else "degraded"
        if self._scheduled_lineage is not None:
            lineage = self._scheduled_lineage
            self._scheduled_lineage = None
            try:
                lineage.finish(success=summary["status"] == "completed")
            except Exception as exc:  # noqa: BLE001 - record failed lineage as cycle degradation
                logger.exception("scheduled collection lineage could not finish")
                self._errors.append(f"scheduled_lineage_finish:{type(exc).__name__}")
                summary["degraded"]["scheduled_lineage"] = type(exc).__name__
                summary["status"] = "degraded"
        summary["finished_at"] = self._now_iso()
        summary["wall_clock_sec"] = round(self._monotonic() - started_monotonic, 3)
        summary["errors"] = list(self._errors)
        summary.setdefault("latency", {}).update(
            summarize_latency(self._latency_observations)
        )
        if api is not None or not self.dry_run:
            try:
                from scripts.harvest_cost.emit import finalize_and_persist

                emitted = finalize_and_persist(summary, api)
                if emitted is None:
                    summary["degraded"]["report_emit_failed"] = 1
                    self._errors.append("report_emit_failed")
            except Exception as exc:
                logger.warning("cycle summary emit failed: %s", exc)
                summary["degraded"]["report_emit_failed"] = 1
                self._errors.append("report_emit_failed")
            if self._errors and summary["status"] == "completed":
                summary["status"] = "degraded"
            summary["errors"] = list(self._errors)
        return summary

    # ------------------------------------------------------------------
    # Step 1: Plan
    # ------------------------------------------------------------------

    def _plan_calls(self) -> list[PlannedCall]:
        """Build the per-cycle call list via plan_calls_for_cycle()."""
        context = self._backfill_context
        if context is not None and context.query_override:
            selected = self._backfill_call_ids or []
            if self.cycle_kind != "backfill" or len(selected) != 1:
                raise ValueError("a historical query override requires exactly one backfill call")
            if not context.match_scheduled_policy:
                # The validated historical recipe owns its query and ID. It
                # must not disappear or inherit unrelated filters when today's
                # brand packing changes. Current-policy jobs additionally check
                # their frozen policy digest before reaching this path.
                query = context.query_override
                assert_under_length_cap(query)
                return [PlannedCall(call_id=selected[0],
                    call_kind="account" if selected[0] == "A" else "brand_wide",
                    brand_id="*", bucket=None, query_string=query, query_length=len(query))]
        cached_planned_calls = getattr(self, "_cached_planned_calls", None)
        if cached_planned_calls is not None:
            calls = list(cached_planned_calls)
        else:
            try:
                calls = plan_calls_for_cycle(
                    self.cfg,
                    # Report an oversized scheduled request on its own call entry.
                    validate_query_lengths=self.cycle_kind != "scheduled",
                )
            except (TypeError, ValueError) as exc:
                logger.warning("CycleRunner._plan_calls: plan_calls failed: %s", exc)
                self._errors.append(f"plan: {exc}")
                return []

        if self._backfill_context is not None and self._backfill_context.query_override:
            selected = self._backfill_call_ids or []
            if len(selected) != 1:
                raise ValueError("a historical query override requires exactly one call")
            query = self._backfill_context.query_override
            if selected[0] not in {call.call_id for call in calls}:
                raise ValueError("frozen current-policy call is missing from its validated policy")
            calls = [
                replace(call, query_string=query, query_length=len(query))
                if call.call_id == selected[0] else call for call in calls
            ]
        logger.info(
            "CycleRunner._plan_calls: %d calls planned",
            len(calls),
        )
        return calls

    # ------------------------------------------------------------------
    # Step 2: Fetch
    # ------------------------------------------------------------------

    def _resolve_window(
        self, call: PlannedCall, *, now: datetime
    ) -> tuple[int, int, bool]:
        """Resolve the (since_time, until_time) epoch window for one call.

        Returns (since_epoch, until_epoch, cursor_owned).  `cursor_owned` is
        False when the operator supplied an explicit window (the backfill
        command sets X_MONITOR_CYCLE_SINCE_TIME / _UNTIL_TIME): those runs
        sweep a historical span, so advancing the live cursor to their upper
        bound would skip everything in between.  R6.
        """
        now = self._collection_window_end or now
        op_since = getattr(settings, "X_MONITOR_CYCLE_SINCE_TIME", None)
        op_until = getattr(settings, "X_MONITOR_CYCLE_UNTIL_TIME", None)
        # `is not None`, not a falsy check: epoch 0 is a legitimate (if exotic)
        # lower bound for a full-history backfill, and silently substituting
        # the 2h cursor floor would quietly shrink an operator's window.
        if op_since is not None and str(op_since) != "":
            return (
                int(op_since),
                int(op_until)
                if op_until is not None and str(op_until) != ""
                else int(now.timestamp()),
                False,
            )

        clamps: list[tuple[datetime, datetime]] = []
        since_dt = _read_cursor_since(call, now=now, cfg=self.cfg, clamps=clamps)
        self._last_window_clamp = clamps[0] if clamps else None
        return int(since_dt.timestamp()), int(now.timestamp()), True

    def _fetch_tweets(
        self,
        call: PlannedCall,
        api: XClient,
        *,
        window: tuple[int, int],
        tip_only: bool = False,
        deadline: Any | None = None,
    ) -> tuple[list[dict[str, Any]], str]:
        """Fetch tweets for one PlannedCall via TwitterAPI.io.

        Returns (items, outcome) where outcome is one of:
          "ok"                  -- the call ran; items may still be empty,
                                   which is a successful sweep of a quiet
                                   window and may advance the cursor (KTD5).
          "truncated"           -- the per-call ceiling hit before the window
                                   was exhausted. ``items`` still holds every
                                   tweet retrieved across walk passes; the
                                   caller MUST persist them but MUST NOT
                                   advance the cursor past the original window.
          "error"               -- the call failed (auth/rate/server/other).
          "length_cap_exceeded" -- the query would exceed the 512-byte cap
                                   once the time operators are injected.
          "daily_credit_ceiling" -- this discovery lane has no remaining
                                    provider-credit budget for another call.

        The distinction matters because an empty list alone cannot tell a
        quiet window from a failure, and only the former may advance the
        cursor (R2).  Per-call errors are caught -- one bad query doesn't kill
        the cycle.

        When truncated, we walk ``until_time`` backward (Latest order returns
        newest first) up to ``self.cfg.cycle.max_truncation_walks`` times so a noisy call
        like C1 can drain a 2h clamp instead of deadlocking on the tip.
        """
        limit_per_call = getattr(settings, "X_MONITOR_CYCLE_LIMIT_PER_CALL", None)
        max_pages = getattr(settings, "X_MONITOR_CYCLE_MAX_PAGES_PER_CALL", None)
        max_per_page_cfg = getattr(settings, "X_MONITOR_CYCLE_MAX_PER_PAGE", None)
        max_results_cap = (
            int(limit_per_call)
            if limit_per_call is not None
            else self.cfg.search.max_results
        )
        max_pages_cap = (
            int(max_pages) if max_pages is not None else self.cfg.search.max_pages
        )
        max_per_page_cap = (
            int(max_per_page_cfg)
            if max_per_page_cfg is not None
            else self.cfg.search.max_per_page
        )
        if call.max_results is not None:
            max_results_cap = min(max_results_cap, call.max_results)
        if call.max_pages is not None:
            max_pages_cap = min(max_pages_cap, call.max_pages)
        if call.max_per_page is not None:
            max_per_page_cap = min(max_per_page_cap, call.max_per_page)
        affordable_results = remaining_discovery_result_capacity(
            call, now=self._wall_now()
        )
        if affordable_results == 0:
            return [], "daily_credit_ceiling"
        if affordable_results is not None:
            max_results_cap = min(max_results_cap, affordable_results)
        if tip_only:
            max_results_cap = min(max_results_cap, max_per_page_cap)
            max_pages_cap = 1
        page_admission = {}
        if deadline is not None:
            # KTD6 applies to scheduled collection. The X post backfill keeps
            # its page budget on the legacy envelope so its paid page count
            # per budget does not change here.
            request_envelope = (
                _search_request_envelope(api) if self.cycle_kind == "scheduled"
                else legacy_request_envelope(
                    getattr(api, "timeout_s", 60), getattr(api, "max_retries", 2)
                )
            )
            if self.cycle_kind == "scheduled":
                # KTD6: the multi-route client also keeps a derived tail for
                # the steps after search, and (first-page fairness) reserves
                # one paced first page for every call not yet sent before it
                # admits a continuation page or a route wait. The single-
                # provider client keeps its baseline 188 s admission exactly.
                tail = self._search_tail_seconds(api)
                reserve = self._first_page_reserve_seconds(api)
                replies = getattr(api, "ok_replies", None)
                replies_at_start = replies() if callable(replies) else None

                def first_page_received() -> bool:
                    return replies_at_start is not None and replies() > replies_at_start

                page_admission["can_start_page"] = lambda: deadline.remaining() >= (
                    request_envelope + tail + (reserve if first_page_received() else 0.0)
                )
                page_admission["can_wait_for_rate_limit"] = (
                    lambda delay: deadline.remaining()
                    >= delay + request_envelope + tail + reserve
                )
            else:
                page_budget = int(deadline.remaining() // request_envelope)
                if page_budget < 1:
                    return [], "truncated"
                max_pages_cap = min(max_pages_cap, page_budget)
                max_results_cap = min(
                    max_results_cap, max_pages_cap * max_per_page_cap
                )
        since_time, until_time = window

        logger.info(
            "_fetch_tweets: call_id=%s window=[%s, %s] (%.1f min) "
            "cap=%d pages=%d",
            call.call_id,
            since_time,
            until_time,
            (until_time - since_time) / 60.0,
            max_results_cap,
            max_pages_cap,
        )

        # Guard each request after injecting its time range (R7 / KTD6).
        # Scheduled planning leaves length validation to this per-call check.
        # An over-cap query can look like a quiet window. Reporting a distinct
        # failure preserves the cursor for the window that was never searched.
        # Length uses the original until_time (widest injection); walking the
        # upper bound shorter only shrinks the operator payload.
        effective_query = XClient._effective_search_query(
            call.query_string, since=None, since_time=since_time, until_time=until_time,
        )
        try:
            assert_under_length_cap(effective_query)
        except ValueError as exc:
            logger.error(
                "_fetch_tweets: %s would be %d UTF-8 bytes after injecting the time "
                "operators (cap %d); skipping the call rather than letting "
                "TwitterAPI.io return a silent zero. %s",
                call.call_id,
                query_size_bytes(effective_query),
                X_LENGTH_CAP,
                exc,
            )
            self._errors.append(
                f"fetch.{call.call_id}: query length {query_size_bytes(effective_query)} UTF-8 bytes "
                f"exceeds {X_LENGTH_CAP} after time operators"
            )
            return [], "length_cap_exceeded"

        if self._backfill_context is not None:
            return self._fetch_backfill_pages(
                call, api, window=window, max_results=max_results_cap,
                max_pages=max_pages_cap, max_per_page=max_per_page_cap,
            )

        all_items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        cur_until = until_time
        still_truncated = False
        page_offset = 0

        max_walks = (
            1
            if call.discovery_lane is not None or tip_only or deadline is not None
            else self.cfg.cycle.max_truncation_walks
        )
        for walk in range(max_walks):
            try:
                items, truncated = api.run_search(
                    call.query_string,
                    max_results=max_results_cap,
                    max_pages=max_pages_cap,
                    max_per_page=max_per_page_cap,
                    since_time=since_time,
                    until_time=cur_until,
                    **page_admission,
                )
            except XClientAuthError as exc:
                logger.error(
                    "_fetch_tweets: auth failure on %s: %s", call.call_id, exc
                )
                self._errors.append(f"fetch.{call.call_id}: auth: {exc}")
                return all_items, ("error" if not all_items else "truncated")
            except (XClientRateLimitError, XClientServerError) as exc:
                logger.warning(
                    "_fetch_tweets: rate/server error on %s: %s", call.call_id, exc
                )
                self._errors.append(f"fetch.{call.call_id}: {exc}")
                return all_items, ("error" if not all_items else "truncated")
            except Exception as exc:
                logger.warning(
                    "_fetch_tweets: error on %s: %s", call.call_id, exc
                )
                self._errors.append(f"fetch.{call.call_id}: {exc}")
                return all_items, ("error" if not all_items else "truncated")

            response_wall = self._wall_now()
            response_mono = self._monotonic()
            self._api_calls += 1
            new_on_pass = 0
            max_observed_page = 0
            fallback_received_at = response_wall.isoformat()
            for it in items or []:
                # The concrete client stamps the exact page receipt. Fakes
                # and compatibility clients do not, so preserve a server-
                # owned response clock rather than falling back to X.created_at.
                if "_api_received_at" not in it:
                    it["_api_received_at"] = fallback_received_at
                it.setdefault("_api_received_monotonic", response_mono)
                try:
                    local_page = max(1, int(it.get("_api_page_number", 1)))
                except (TypeError, ValueError):
                    local_page = 1
                page_number = page_offset + local_page
                it["_api_page_number"] = page_number
                max_observed_page = max(max_observed_page, local_page)
                tid = str(it.get("id") or it.get("tweet_id") or "")
                if tid and tid in seen_ids:
                    continue
                if tid:
                    seen_ids.add(tid)
                all_items.append(it)
                new_on_pass += 1

            page_offset += max_observed_page or 1

            if not truncated:
                still_truncated = False
                if walk > 0:
                    logger.info(
                        "_fetch_tweets: call_id=%s drained window after %d "
                        "walk(s); total_items=%d",
                        call.call_id,
                        walk + 1,
                        len(all_items),
                    )
                break

            still_truncated = True
            epochs = [
                ep
                for it in (items or [])
                if (ep := _item_created_epoch(it)) is not None
            ]
            if not epochs:
                logger.warning(
                    "_fetch_tweets: call_id=%s truncated but no parseable "
                    "created_at on %d items; cannot walk further "
                    "(total_items=%d)",
                    call.call_id,
                    len(items or []),
                    len(all_items),
                )
                break
            oldest = min(epochs)
            # until_time is exclusive; set upper bound to the oldest returned
            # so the next Latest page covers older posts only.
            if oldest <= since_time or oldest >= cur_until:
                logger.warning(
                    "_fetch_tweets: call_id=%s truncated; oldest_epoch=%s "
                    "does not advance walk (since=%s cur_until=%s); "
                    "stopping (total_items=%d)",
                    call.call_id,
                    oldest,
                    since_time,
                    cur_until,
                    len(all_items),
                )
                break
            logger.warning(
                "_fetch_tweets: call_id=%s TRUNCATED pass=%d/%d n_pass=%d "
                "total=%d window=[%s,%s] -> walk until=%s (%.1f min left)",
                call.call_id,
                walk + 1,
                max_walks,
                new_on_pass,
                len(all_items),
                since_time,
                cur_until,
                oldest,
                (oldest - since_time) / 60.0,
            )
            cur_until = oldest
        else:
            # exhausted walk budget while still truncated
            still_truncated = True
            logger.warning(
                "_fetch_tweets: call_id=%s still truncated after %d walks; "
                "total_items=%d — caller must hold cursor",
                call.call_id,
                max_walks,
                len(all_items),
            )

        if still_truncated:
            return all_items, "truncated"
        return all_items, "ok"

    def _fetch_backfill_pages(
        self, call: PlannedCall, api: XClient, *, window: tuple[int, int],
        max_results: int, max_pages: int, max_per_page: int,
    ) -> tuple[list[dict[str, Any]], str]:
        """Retain received pages and resume tokens without skipping tied times."""
        context = self._backfill_context
        receipt = {
            "cursor": context.cursor, "seen_cursors": list(context.seen_cursors),
            "pages_received": 0, "drained": False, "reason": "page_cap",
            "out_of_window_results": 0, "invalid_time_results": 0,
            "received_post_ids": [], "exclusions": [],
        }
        self._backfill_fetch_receipt = receipt
        items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        try:
            pages = context.captured_pages if context.captured_pages is not None else api.run_search_pages(
                call.query_string, max_results=max_results, max_pages=max_pages,
                max_per_page=max_per_page, since_time=window[0], until_time=window[1],
                cursor=context.cursor,
            )
            for page in pages:
                self._api_calls += 1
                receipt["pages_received"] += 1
                offset = len(receipt["received_post_ids"])
                receipt["received_post_ids"].extend(page.raw_post_ids or tuple(
                    str(item.get("id") or item.get("tweet_id") or "") or None for item in page.items
                ))
                for position, item in enumerate(page.items):
                    item["_backfill_appearance_index"] = offset + position
                    created_epoch = _item_created_epoch(item)
                    if created_epoch is None:
                        receipt["invalid_time_results"] += 1
                        self._record_backfill_exclusions([item], "invalid_time")
                        continue
                    if not window[0] <= created_epoch < window[1]:
                        receipt["out_of_window_results"] += 1
                        self._record_backfill_exclusions([item], "out_of_window")
                        continue
                    tweet_id = str(item.get("id") or item.get("tweet_id") or "")
                    if tweet_id and tweet_id not in seen_ids:
                        items.append(item)
                        seen_ids.add(tweet_id)
                    else:
                        self._record_backfill_exclusions(
                            [item], "duplicate_native_id" if tweet_id else "missing_native_id",
                        )
                for position in range(len(page.items), len(page.raw_post_ids)):
                    receipt["exclusions"].append({
                        "post_id": page.raw_post_ids[position], "appearance": offset + position,
                        "reason": "clipped_page_tail",
                    })
                if receipt["out_of_window_results"] or receipt["invalid_time_results"]:
                    receipt["reason"] = "invalid_primary_window"
                    break
                # A clipped page cannot commit its continuation: replay it at
                # full page size instead of dropping the unpersisted tail.
                if page.clipped:
                    receipt["reason"] = "clipped_page"
                    break
                if page.continuation_invalid:
                    receipt["reason"] = "invalid_continuation"
                    break
                if not page.has_more:
                    receipt["drained"] = True
                    receipt["reason"] = "drained"
                    receipt["cursor"] = None
                    return items, "ok"
                next_cursor = page.next_cursor
                if not next_cursor or next_cursor == receipt["cursor"] or next_cursor in receipt["seen_cursors"]:
                    receipt["reason"] = "nonprogressing_cursor"
                    break
                receipt["cursor"] = next_cursor
                receipt["seen_cursors"].append(next_cursor)
        except Exception as exc:
            receipt["reason"] = type(exc).__name__
            http_status = getattr(exc, "response_status_code", None)
            if type(http_status) is int and 100 <= http_status <= 599:
                receipt["response_status_code"] = http_status
                if http_status == 429:
                    retry_after = getattr(exc, "retry_after_seconds", 30)
                    receipt["retry_after_seconds"] = max(1, min(300, retry_after)) if type(retry_after) is int else 30
            self._errors.append(f"fetch.{call.call_id}: {type(exc).__name__}")
            return items, "truncated" if items else "error"
        return items, "truncated"

    def _record_backfill_exclusions(self, items, reason):
        if self._backfill_context is None:
            return
        for item in items:
            self._backfill_fetch_receipt.setdefault("exclusions", []).append({
                "post_id": str(item.get("id") or item.get("tweet_id") or "") or None,
                "appearance": item.get("_backfill_appearance_index"), "reason": reason,
            })

    def _run_rare_type_search(
        self, call: PlannedCall, api: XClient, *, now: datetime
    ) -> dict[str, Any]:
        """Reserve one page per search identity against the shared allowance."""

        from x_monitor.special_events_search import RUN_LANES

        lane = RUN_LANES.get(call.call_id, "rare_types")

        query_hash = hashlib.sha256(call.query_string.encode()).hexdigest()
        slot_start = now.replace(
            minute=(now.minute // 15) * 15, second=0, microsecond=0
        )
        try:
            source_query, _ = SearchQuery.objects.get_or_create(
                query_id=f"{call.call_id}:{call.query_pack_version}:{query_hash}",
                defaults={
                    "keywords": {
                        "lane": lane,
                        "query": call.query_string,
                        "query_version": call.query_pack_version,
                    },
                    "plan_calls_run_id": "rare-type-scheduled",
                    "query_text": call.query_string,
                },
            )
            reservation = reserve_search_run(
                lane=lane,
                slot_start=slot_start,
                source_query=source_query,
                query_string=call.query_string,
                query_hash=query_hash,
                query_version=call.query_pack_version or "unknown",
                environment=os.environ.get("RENDER_SERVICE_NAME", "local")[:64],
                release_sha=os.environ.get("RENDER_GIT_COMMIT", "unknown")[:64],
                now=now,
                reserved_credits=self.cfg.discovery.rare_types.reserved_credits_per_call,
                daily_credit_limit=int(call.daily_credit_ceiling or 0),
            )
        except DatabaseError as exc:
            self._errors.append(f"rare_types.reservation_failed:{type(exc).__name__}")
            return {"status": "reservation_failed", "provider_called": False}
        if not reservation.created or reservation.run is None:
            return {"status": reservation.reason, "provider_called": False}
        run = reservation.run

        def cost_fields() -> dict[str, int | None]:
            try:
                run.refresh_from_db(
                    fields=[
                        "reserved_credits",
                        "estimated_credits",
                        "confirmed_credits",
                        "request_count",
                    ]
                )
            except DatabaseError:
                pass
            return {
                "reserved_credits": run.reserved_credits,
                "estimated_credits": run.estimated_credits,
                "confirmed_credits": run.confirmed_credits,
                "request_count": run.request_count,
            }
        effective_query = XClient._effective_search_query(
            call.query_string,
            since=None,
            since_time=int(run.attempted_start.timestamp()),
            until_time=int(run.attempted_end.timestamp()),
        )
        try:
            assert_under_length_cap(effective_query)
        except ValueError:
            mark_search_failed(
                run.pk, error_code="length_cap_exceeded", now=self._wall_now()
            )
            return {"status": "length_cap_exceeded", "provider_called": False}
        if not mark_search_dispatched(run.pk, now=self._wall_now()):
            mark_search_failed(
                run.pk, error_code="dispatch_state_invalid", now=self._wall_now()
            )
            return {"status": "dispatch_state_invalid", "provider_called": False}
        prior_retries = api.max_retries
        api.max_retries = 0
        try:
            # U5's allowlisted hit batch is the durable response evidence. If
            # the process dies after dispatch but before this transaction,
            # the DISPATCHED row retains the full reservation and the unique
            # slot prevents an automatic paid retry.
            _body, raw, normalized, continuation, normalization_errors = (
                api.run_search_page_with_raw(
                    call.query_string,
                    max_results=20,
                    max_pages=1,
                    max_per_page=20,
                    since_time=int(run.attempted_start.timestamp()),
                    until_time=int(run.attempted_end.timestamp()),
                )
            )
            raw_items = raw.get("tweets") or raw.get("data") or []
            if not isinstance(raw_items, list) or len(raw_items) > 20:
                raise ValueError("rare-type provider page violated 20-slot envelope")
            persist_hit_batch(
                run.pk,
                normalized,
                now=self._wall_now(),
                raw_count=len(raw_items),
                normalized_count=len(normalized),
                truncated=continuation,
            )
            return {
                "status": (
                    "truncated"
                    if continuation
                    else ("no_results" if not raw_items else "stored")
                ),
                "provider_called": True,
                "raw_count": len(raw_items),
                "normalized_count": len(normalized),
                "normalization_errors": normalization_errors,
                "run_id": run.pk,
                "query_version": call.query_pack_version,
                **cost_fields(),
            }
        except Exception as exc:
            try:
                mark_search_failed(
                    run.pk, error_code=type(exc).__name__[:128], now=self._wall_now()
                )
            except DatabaseError as mark_exc:
                self._errors.append(
                    f"rare_types.failure_record_failed:{type(mark_exc).__name__}"
                )
            self._errors.append(f"fetch.{call.call_id}: {exc}")
            return {
                "status": "error",
                "provider_called": True,
                "run_id": run.pk,
                **cost_fields(),
            }
        finally:
            api.max_retries = prior_retries

    def _ingest_kept_rare_type_hits(
        self,
        *,
        run_id: str,
        fetched_since: datetime | None = None,
        index: Any = None,
        search_terms: dict[str, str] | None = None,
        hit_ids: set[int] | None = None,
        hit_call_ids: dict[int, str] | None = None,
    ) -> dict[str, int]:
        """Join Jev-kept durable hits to the normal Post/enrichment queue."""

        from x_monitor.special_events_search import RUN_LANES

        call_ids_by_lane = {lane: call_id for call_id, lane in RUN_LANES.items()}
        hits = list(
            kept_hits_pending_post(
                limit=self.cfg.discovery.rare_types.jev.normal_decisions_per_cycle,
                fetched_since=fetched_since,
                hit_ids=hit_ids,
            )
        )
        result = {"selected": len(hits), "persisted": 0, "failed": 0}
        for hit in hits:
            item = dict(hit.public_payload or {})
            item["id"] = str(hit.provider_post_id)
            item["tweet_id"] = str(hit.provider_post_id)
            call_id = (
                hit_call_ids[hit.pk] if hit_call_ids is not None
                else call_ids_by_lane.get(hit.run.lane, RARE_EXTRA_CALL_ID)
            )
            item["source_query_id"] = call_id
            item["_discovery_lane"] = "special-events" if call_id != RARE_EXTRA_CALL_ID else "rare_types"
            item["_discovery_query_id"] = hit.run.source_query.query_id
            item["_rare_type_hit_id"] = hit.pk
            self._attribute_items(
                [item], index if index is not None else (None, {}), search_terms or {}
            )
            if item.get("_unattributed"):
                item["brand_id"] = UNATTRIBUTED_BRAND_ID
                item["brand_ids"] = [UNATTRIBUTED_BRAND_ID]
            _inserted, _updated, _attributed, failed = self._persist_items([item])
            self._posts_inserted += _inserted
            self._posts_updated += _updated
            self._posts_persist_failed += failed
            if failed or not item.get("_persisted_post_id"):
                mark_hit_ingestion_failed(
                    hit_id=hit.pk, error_code="post_persistence_failed"
                )
                result["failed"] += 1
                continue
            self._discovery_kept_posts.append(item)
            post = Post.objects.get(pk=item["_persisted_post_id"])
            if link_kept_hit_to_post(hit_id=hit.pk, post=post, now=self._wall_now()):
                result["persisted"] += 1
            else:
                mark_hit_ingestion_failed(
                    hit_id=hit.pk, error_code="post_link_state_invalid"
                )
                result["failed"] += 1
        return result

    def _drain_rare_type_hits(
        self,
        *,
        run_id: str,
        index: Any,
        search_terms: dict[str, str],
        fetched_since: datetime | None = None,
        fresh_since: datetime | None = None,
        deadline: Any = None,
        hit_ids: set[int] | None = None,
        allow_disabled: bool = False,
    ) -> dict[str, int]:
        """Run the local decision/ingestion queue without another X request."""

        result = {"selected": 0, "kept": 0, "junk": 0, "pending": 0}
        if not self.cfg.discovery.rare_types.enabled and not allow_disabled:
            return result
        service_name = os.environ.get("RENDER_SERVICE_NAME", "").lower()
        environment = "staging" if "staging" in service_name else "normal"
        try:
            gate = build_jev_decision_gate(
                self.cfg, environment=environment, now=self._wall_now
            )
        except Exception as exc:
            self._errors.append(f"rare_types.jev_unavailable: {exc}")
            result["pending"] = RareTypeSearchHit.objects.filter(
                gate_state__in=[
                    RareTypeSearchHit.GateState.DECISION_PENDING,
                    RareTypeSearchHit.GateState.PROVIDER_FAILED,
                ],
                post_id__isnull=True,
                **({"pk__in": hit_ids} if hit_ids is not None else {}),
            ).count()
            gate = None
        if gate is not None:
            candidates = RareTypeSearchHit.objects.filter(
                gate_state__in=[
                    RareTypeSearchHit.GateState.DECISION_PENDING,
                    RareTypeSearchHit.GateState.PROVIDER_FAILED,
                ],
                post_id__isnull=True,
                payload_expired_at__isnull=True,
            )
            now = self._wall_now()
            # Eligibility comes before the bounded slice. Sleeping retries and
            # active claims must not displace work that can actually run.
            # Shared terminal decisions still need propagation to older hits.
            candidates = candidates.filter(payload_expires_at__gt=now).filter(
                Q(decision__isnull=True)
                | Q(
                    decision__status__in=[
                        RareTypeDecision.Status.COMPLETED,
                        RareTypeDecision.Status.REVIEW_NEEDED,
                    ]
                )
                | Q(
                    decision__status=RareTypeDecision.Status.PENDING,
                    decision__next_attempt_at__isnull=True,
                )
                | Q(
                    decision__status=RareTypeDecision.Status.PENDING,
                    decision__next_attempt_at__lte=now,
                )
                | Q(
                    decision__status=RareTypeDecision.Status.CLAIMED,
                    decision__claim_expires_at__lte=now,
                    decision__claimed_at__lte=now - DECISION_RETRY_DELAY,
                )
            )
            if fetched_since is not None:
                candidates = candidates.filter(fetched_at__gte=fetched_since)
            if hit_ids is not None:
                candidates = candidates.filter(pk__in=hit_ids)
            limit = (
                self.cfg.discovery.rare_types.jev.staging_decisions_per_cycle
                if environment == "staging"
                else self.cfg.discovery.rare_types.jev.normal_decisions_per_cycle
            )
            fresh_since = fresh_since or now.replace(
                minute=(now.minute // 15) * 15, second=0, microsecond=0
            )
            fresh = candidates.filter(fetched_at__gte=fresh_since, decision__isnull=True)
            older = candidates.exclude(fetched_at__gte=fresh_since, decision__isnull=True)
            # Reserve one quarter for older/retry work, borrowing unused slots.
            fresh_limit = limit - max(1, limit // 4)
            selected = list(
                fresh.order_by("fetched_at", "id")
                .values_list("pk", flat=True)[:fresh_limit]
            )
            selected += list(
                older.order_by(
                    Case(When(decision__attempts__gt=0, then=Value(0)), default=Value(1)),
                    "fetched_at",
                    "id",
                ).values_list("pk", flat=True)[:limit - len(selected)]
            )
            if len(selected) < limit:
                selected += list(
                    fresh.exclude(pk__in=selected)
                    .order_by("fetched_at", "id")
                    .values_list("pk", flat=True)[:limit - len(selected)]
                )
            shared_deadline = getattr(deadline, "deadline_at", None)
            for hit_id in selected:
                result["selected"] += 1
                decision = gate.process_hit(
                    hit_id,
                    owner=run_id,
                    shared_deadline_monotonic=shared_deadline,
                )
                if decision.outcome in {"kept", "junk"}:
                    result[decision.outcome] += 1
                else:
                    result["pending"] += 1
        result.update(
            {
                f"ingestion_{key}": value
                for key, value in self._ingest_kept_rare_type_hits(
                    run_id=run_id,
                    fetched_since=fetched_since,
                    index=index,
                    search_terms=search_terms,
                    hit_ids=hit_ids,
                ).items()
            }
        )
        return result


    def _prepare_call_a_roles(
        self, items: list[dict[str, Any]], *, list_id: int
    ) -> list[str]:
        if self._backfill_context is not None and self._backfill_context.author_contexts is not None:
            from monitor.list_membership import AuthorRoleContext
            contexts = {
                author_id: AuthorRoleContext(
                    **{**value, "official_brands": tuple(value["official_brands"]),
                       "staff_brands": tuple(value["staff_brands"]),
                       "last_complete_reconciliation_at": (
                           datetime.fromisoformat(value["last_complete_reconciliation_at"])
                           if value["last_complete_reconciliation_at"] else None)},
                ) for author_id, value in self._backfill_context.author_contexts.items()
            }
            degraded = []
        else:
            contexts, degraded = resolve_call_a_author_contexts(list_id=list_id, items=items)
        for item in items:
            author_id = str(item.get("author_id") or "")
            context = contexts.get(author_id)
            if context is None:
                continue
            item["_author_membership_source"] = context.membership_source
            item["_author_membership_run_id"] = context.membership_run_id
            item["_author_membership_reconciled_at"] = (
                context.last_complete_reconciliation_at.isoformat()
                if context.last_complete_reconciliation_at
                else ""
            )
            if context.official_brands:
                # Official precedence: seed only official brands and bypass
                # relevance even if this author is staff for another brand.
                item["_author_seed_brands"] = list(context.official_brands)
                item["_author_staff_brands"] = []
                item["_call_a_staff_candidate"] = False
            elif context.staff_brands:
                item["_author_seed_brands"] = []
                item["_author_staff_brands"] = list(context.staff_brands)
                item["_call_a_staff_candidate"] = True
        return degraded

    @staticmethod
    def _seed_author_brands(
        item: dict[str, Any], *, brands: list[str], role: str
    ) -> None:
        if not brands:
            return
        tweet_id = str(item.get("id") or item.get("tweet_id") or "")
        created_at = str(item.get("created_at") or _now_iso())
        author_id = str(item.get("author_id") or "")
        source = str(item.get("_author_membership_source") or "unknown")
        source_run_id = str(item.get("_author_membership_run_id") or "")
        mentions: list[MentionRow] = list(item.get("mentions") or [])
        brand_ids: list[str] = list(item.get("brand_ids") or [])
        mention_keys = {(mention.brand_id, mention.source) for mention in mentions}
        for brand_id in brands:
            if (brand_id, "author_account") not in mention_keys:
                mentions.append(
                    MentionRow(
                        post_id=tweet_id,
                        brand_id=brand_id,
                        source="author_account",
                        raw_token=(
                            f"author_id={author_id};role={role};membership={source};"
                            f"run={source_run_id}"
                        ),
                        mentioned_at=created_at,
                    )
                )
            if brand_id not in brand_ids:
                brand_ids.append(brand_id)
        item["mentions"] = mentions
        item["brand_ids"] = brand_ids
        item["brand_id"] = brand_ids[0]
        item["_unattributed"] = False

    def _gate_call_a_staff_items(
        self, items: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], int, list[str]]:
        from x_monitor.relevancy import call_binary_relevancy_llm

        kept: list[dict[str, Any]] = []
        drops = 0
        degraded: list[str] = []
        for item in items:
            brands = list(item.get("_author_staff_brands") or [])
            tweet_id = str(item.get("id") or item.get("tweet_id") or "?")
            receipt = item.get("_api_received_monotonic")
            receipt_age = (
                self._monotonic() - float(receipt) if receipt is not None else 0.0
            )
            keep = True
            if receipt_age >= 105:
                degraded.append(f"receipt_age_fail_open:{tweet_id}")
            elif self._relevancy_llm_call is None:
                degraded.append(f"relevancy_unavailable:{tweet_id}")
            else:
                started = self._monotonic()
                try:
                    verdict = call_binary_relevancy_llm(
                        post_text=item.get("text") or "",
                        call_id="A",
                        brand_hints=",".join(brands),
                        llm_call=self._relevancy_llm_call,
                    )
                    elapsed = self._monotonic() - started
                    if elapsed > self.cfg.harvest.relevancy_timeout_seconds:
                        degraded.append(f"relevancy_timeout_fail_open:{tweet_id}")
                    else:
                        keep = verdict.decision != "DROP"
                        if verdict.parse_failed:
                            degraded.append(f"relevancy_parse_fail_open:{tweet_id}")
                except Exception as exc:
                    degraded.append(f"relevancy_error_fail_open:{tweet_id}:{exc}")
            if not keep:
                drops += 1
                continue
            self._seed_author_brands(item, brands=brands, role="staff")
            kept.append(item)
        return kept, drops, degraded

    def _route_and_persist(
        self, call: PlannedCall, items: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], int, int, int, int, int, list[str]]:
        """Persist non-gated posts before any staff relevance request."""

        if call.call_id != "A":
            inserted, updated, attributed, failed = self._persist_items(items)
            return items, inserted, updated, attributed, failed, 0, []

        nongated = [item for item in items if not item.get("_call_a_staff_candidate")]
        staff = [item for item in items if item.get("_call_a_staff_candidate")]
        inserted, updated, attributed, failed = self._persist_items(nongated)
        kept = list(nongated)
        drops = 0
        degraded: list[str] = []
        # One ID-keyed unit at a time keeps the already-accepted prefix durable
        # even if a later relevance call times out or returns malformed output.
        for candidate in staff:
            accepted, candidate_drops, candidate_degraded = (
                self._gate_call_a_staff_items([candidate])
            )
            drops += candidate_drops
            degraded.extend(candidate_degraded)
            if accepted:
                n_inserted, n_updated, n_attributed, n_failed = (
                    self._persist_items(accepted)
                )
                inserted += n_inserted
                updated += n_updated
                attributed += n_attributed
                failed += n_failed
                kept.extend(accepted)
        return kept, inserted, updated, attributed, failed, drops, degraded

    def _record_discovery_run_safe(
        self,
        *,
        call: PlannedCall,
        run_id: str,
        window: tuple[int, int],
        outcome: str,
        items: list[dict[str, Any]],
        accepted_post_count: int,
        exclusion_reasons: dict[str, int] | None = None,
    ) -> None:
        if call.discovery_lane is None:
            return
        try:
            page_count = (
                0
                if outcome in {"length_cap_exceeded", "daily_credit_ceiling"}
                else max(
                    [int(item.get("_api_page_number") or 1) for item in items]
                    or [1]
                )
            )
            credit_count = (
                0
                if outcome in {"length_cap_exceeded", "daily_credit_ceiling"}
                else max(
                    len(items) * int(call.credits_per_result or 15),
                    int(call.minimum_credits_per_call or 15),
                )
            )
            record_discovery_run(
                call=call,
                run_id=run_id,
                window=window,
                outcome=outcome,
                reviewed_post_count=len(items),
                accepted_post_count=accepted_post_count,
                excluded_count=max(len(items) - accepted_post_count, 0),
                exclusion_reasons=exclusion_reasons,
                provider_call_count=page_count,
                provider_credit_count=credit_count,
                observed_at=self._wall_now(),
            )
        except Exception as exc:
            logger.warning(
                "discovery run ledger failed for call_id=%s: %s",
                call.call_id,
                exc,
            )
            self._errors.append(f"discovery_ledger.{call.call_id}: {exc}")

    @staticmethod
    def _mark_discovery_items(
        call: PlannedCall, items: list[dict[str, Any]]
    ) -> bool:
        if call.discovery_lane is None:
            return False
        for item in items:
            item["_discovery_lane"] = call.discovery_lane
            item["_discovery_query_id"] = call.call_id
            item["source_query_id"] = call.call_id
            if item.get("_unattributed"):
                item["brand_id"] = UNATTRIBUTED_BRAND_ID
                item["brand_ids"] = [UNATTRIBUTED_BRAND_ID]
        return True

    def _attribute_items(
        self,
        items: list[dict[str, Any]],
        index: Any,
        brand_search_terms: dict[str, str],
    ) -> int:
        """Stamp brand_id / brand_ids / mentions on each item via
        attribute_to_brands.

        Returns the count of items that matched at least one brand.
        """
        classified = 0
        for it in items:
            body = it.get("text") or ""
            quoted = it.get("quoted_text") or ""
            post_like = {
                "tweet_id": str(it.get("id") or it.get("tweet_id") or ""),
                "id": str(it.get("id") or it.get("tweet_id") or ""),
                "text": (body + "\n" + quoted) if quoted else body,
                "created_at": it.get("created_at") or _now_iso(),
                "entities": it.get("entities", {}),
            }
            mentions: list[MentionRow] = list(
                attribute_to_brands(
                    post_like,
                    brands_accounts={},
                    brand_hashtags={},
                    compiled_keyword_index=index,
                    search_query=[],
                    brand_search_terms=brand_search_terms,
                )
            )
            it["mentions"] = mentions
            it["brand_ids"] = []
            self._seed_author_brands(
                it,
                brands=list(it.get("_author_seed_brands") or []),
                role="official",
            )
            mentions = list(it.get("mentions") or mentions)
            brand_ids: list[str] = []
            seen_brand: set[str] = set()
            for m in mentions:
                if (
                    m.brand_id
                    and m.brand_id != UNATTRIBUTED_BRAND_ID
                    and m.brand_id not in seen_brand
                ):
                    brand_ids.append(m.brand_id)
                    seen_brand.add(m.brand_id)
            if not brand_ids:
                it["_unattributed"] = True
                it["brand_ids"] = []
                it["brand_id"] = UNATTRIBUTED_BRAND_ID
                it["mentions"] = mentions
                it["classifications"] = {}
            else:
                it["brand_id"] = brand_ids[0]
                it["brand_ids"] = brand_ids
                it["mentions"] = mentions
                it["classifications"] = {}
                classified += 1
        return classified

    # ------------------------------------------------------------------
    # Step 4: Persist
    # ------------------------------------------------------------------

    def _persist_items(
        self,
        items: list[dict[str, Any]],
    ) -> tuple[int, int, int, int]:
        return self._persist_items_orm(items)

    def _persist_call_page(self, call, items):
        """Commit one provider page, including every Call A role, together."""
        context = self._backfill_context
        if context is None or context.page_writer is None:
            return self._route_and_persist(call, items)
        if call.call_id in PAID_DISCOVERY_CALL_IDS and context.rare_page_writer:
            return context.rare_page_writer(self, call, items)
        drops, degraded = 0, []
        if call.call_id == "A":
            staff = [item for item in items if item.get("_call_a_staff_candidate")]
            accepted, drops, degraded = self._gate_call_a_staff_items(staff)
            self._backfill_fetch_receipt["relevancy_degraded"] = [value.split(":", 1)[0] for value in degraded]
            accepted_ids = {id(item) for item in accepted}
            self._record_backfill_exclusions(
                [item for item in staff if id(item) not in accepted_ids], "relevance_drop",
            )
            items = [item for item in items if not item.get("_call_a_staff_candidate")] + accepted
            for item in accepted:
                item["_call_a_staff_candidate"] = False
        result = None

        def writer(values):
            nonlocal result
            result = self._route_and_persist(call, values)
            return result[1:5]

        context.page_writer(self, items, writer)
        return (*result[:5], result[5] + drops, [*result[6], *degraded])

    def _persist_items_orm(
        self,
        items: list[dict[str, Any]],
    ) -> tuple[int, int, int, int]:
        """Persist attributed items via Django ORM.

        For each item: upsert Account → upsert Post → persist attribution
        (PostBrand + PostBrandMention + PostBrandSignal).

        Returns (n_inserted, n_updated, n_attributed, n_failed).  `n_failed` matters for
        the cursor: a per-item transaction that rolled back means that tweet
        was NOT stored, so the caller must not advance past its window. Losing
        the count would make the failure permanent, because the overlap only
        re-covers the last minute and tweet_id dedup only suppresses
        duplicates of writes that already succeeded.
        """
        n_inserted = 0
        n_updated = 0
        n_attributed = 0
        n_failed = 0
        profile_brand_references = getattr(self, "_profile_brand_references", None)
        if profile_brand_references is None:
            profile_brand_references = build_brand_reference_index()
            self._profile_brand_references = profile_brand_references
        profile_account_contexts = build_account_affiliation_contexts(
            str(it.get("author_id") or it.get("authorId") or "") for it in items
        )
        class _RetryPostLockOrder(Exception):
            pass

        for it in items:
            if it.get("_unattributed") and not it.get("_discovery_lane"):
                continue
            it.pop("_db_inserted", None)
            it.pop("_persisted_post_id", None)
            for attempt in range(2):
                try:
                    with transaction.atomic():
                        post_id = str(it.get("id") or it.get("tweet_id") or "")
                        capture_release_input = settings.PRODUCT_RELEASE_BACKGROUND_ENABLED and self.cfg.llm.classifier_pipeline == "two_role"
                        previous = (Post.objects.select_related("author").filter(pk=post_id).only(
                            "tweet_id", "text", "quoted_text", "author_handle", "tweet_url", "tweet_twitter_url",
                            "entities", "extended_entities", "card", "article", "author_description", "author_profile_bio", "in_reply_to_id", "is_retweet",
                            "author__display_name", "author__bio", "author__description", "author__profile_bio_text",
                        ).first() if post_id and capture_release_input else None)
                        old_profile = ((previous.author.display_name, previous.author.bio, previous.author.description,
                                        previous.author.profile_bio_text) if previous and previous.author_id else None)
                        account = _upsert_account(it)
                        existed = (previous is not None if capture_release_input else
                                   bool(post_id and Post.objects.filter(pk=post_id).exists()))
                        if existed:
                            PostEnrichmentState.objects.get_or_create(post_id=post_id)
                            PostEnrichmentState.objects.select_for_update().get(pk=post_id)
                        post, created = _upsert_post(it, account=account)
                        if post is not None and not existed and not created:
                            # Another collector inserted this post after our existence
                            # check. Roll back its post lock and retry state-first.
                            raise _RetryPostLockOrder
                        if post is None:
                            break
                        capture_post_profile_snapshot(
                            post=post,
                            raw=it,
                            observed_at=self._profile_receipt_time(it),
                            references=profile_brand_references,
                            affiliation_context=profile_account_contexts.get(
                                str(it.get("author_id") or it.get("authorId") or "")
                            ),
                        )
                        PostEnrichmentState.objects.get_or_create(post=post)
                        if settings.PRODUCT_RELEASE_BACKGROUND_ENABLED:
                            from core.product_release_detection_queue import enqueue_saved_post

                            enqueue_saved_post(post.pk)
                            if previous is not None and self.cfg.llm.classifier_pipeline == "two_role":
                                from core.classified_product_releases import selected_release_revision
                                from core.models import TargetedExtractionState
                                from core.targeted_extraction import _source_urls, request_targeted_release

                                before = (previous.text, previous.quoted_text, previous.author_handle, previous.in_reply_to_id, previous.is_retweet,
                                          previous.author_description, previous.author_profile_bio, old_profile)
                                new_profile = ((account.display_name, account.bio, account.description, account.profile_bio_text)
                                               if account else old_profile)
                                after = (post.text, post.quoted_text, post.author_handle, post.in_reply_to_id, post.is_retweet,
                                         post.author_description, post.author_profile_bio, new_profile)
                                url_fields = ("tweet_url", "tweet_twitter_url", "entities", "extended_entities", "card", "article")
                                changed_urls = any(getattr(previous, key) != getattr(post, key) for key in url_fields)
                                if before != after or (changed_urls and _source_urls(previous) != _source_urls(post)):
                                    has_release_work = (selected_release_revision(post.pk) is not None
                                                        or TargetedExtractionState.objects.filter(
                                                            post_id=post.pk, role="model_release_extraction",
                                                            prompt_version="model-release-extraction-v2",
                                                        ).exists())
                                    if has_release_work and self.cfg.targeted_extraction.enabled and not PostEnrichmentState.objects.filter(
                                        post_id=post.pk, source_collection_job_id__isnull=False,
                                    ).exists():
                                        request_targeted_release(
                                            post.pk, model=self.cfg.targeted_extraction.roles["model_release_extraction"].model,
                                            reopen=True,
                                        )
                        brand_ids: list[str] = list(it.get("brand_ids") or [])
                        mentions: list[MentionRow] = list(it.get("mentions") or [])
                        classifications: dict = it.get("classifications") or {}
                        prior_brands = set(PostBrand.objects.filter(post=post).values_list("brand_id", flat=True)) if previous else set()
                        if previous and capture_release_input:
                            from core.classified_product_releases import selected_release_revision

                            from core.models import TargetedExtractionState

                            had_release = (selected_release_revision(post.pk) is not None
                                           or TargetedExtractionState.objects.filter(
                                               post_id=post.pk, role="model_release_extraction",
                                               prompt_version="model-release-extraction-v2",
                                           ).exists())
                        else:
                            had_release = False
                        n_attr = _persist_attribution(
                            post,
                            brand_ids,
                            mentions,
                            classifications,
                            allow_unattributed=bool(it.get("_discovery_lane")),
                        )
                        if previous and set(PostBrand.objects.filter(post=post).values_list("brand_id", flat=True)) != prior_brands:
                            from core.targeted_extraction import request_targeted_release

                            changed = PostEnrichmentState.objects.filter(
                                post_id=post.pk, source_collection_job_id__isnull=True,
                            ).update(classification_status="pending", classification_attempts=0,
                                     classification_next_attempt_at=None, classification_error_code="")
                            if changed and had_release and self.cfg.targeted_extraction.enabled:
                                request_targeted_release(
                                    post.pk, model=self.cfg.targeted_extraction.roles["model_release_extraction"].model,
                                    reopen=True,
                                )
                    if created:
                        n_inserted += 1
                        if self.cycle_kind == "scheduled":
                            self._scheduled_inserted_post_ids.add(str(post.pk))
                    else:
                        n_updated += 1
                    n_attributed += n_attr
                    # The timestamp is taken after the atomic block exits: this
                    # is the server-owned commit boundary, including duplicate
                    # updates. It is intentionally not Post.fetched_at.
                    it["_db_inserted"] = bool(created)
                    it["_persisted_post_id"] = str(post.pk)
                    it["_db_committed_at"] = self._wall_now().isoformat()
                except _RetryPostLockOrder:
                    if attempt == 0:
                        continue
                    n_failed += 1
                    self._errors.append(f"persist.{post_id}: post lock order retry exhausted")
                except Exception as exc:
                    n_failed += 1
                    tid = str(it.get("id") or it.get("tweet_id") or "?")
                    logger.warning("_persist_items: failed for tweet_id=%s: %s", tid, exc)
                    self._errors.append(f"persist.{tid}: {exc}")
                break
        return n_inserted, n_updated, n_attributed, n_failed

    # ------------------------------------------------------------------
    # Step 5: Post-fetch (translate + classify)
    # ------------------------------------------------------------------

    def _backfill_model_callbacks(self) -> dict[str, Any]:
        if self._backfill_context is None:
            return {}
        budget = self._backfill_context.budget
        timeout = self.cfg.harvest.enrichment.request_timeout_seconds
        return {
            "before_call": lambda: budget.claim_llm_request(timeout),
            "after_call": budget.record_model_response,
        }

    def _remaining_model_calls(self) -> int | None:
        if self._backfill_context is not None:
            return self._backfill_context.budget.remaining_llm_calls
        return (None if self._max_llm_calls is None
                else max(0, self._max_llm_calls - self._llm_call_count))

    @staticmethod
    def _unclaimed_post_fetch_cohort(kept_posts: list[dict[str, Any]]) -> dict[str, Any]:
        """Retain collection identities even when another process owns enrichment."""
        return {
            "inserted_post_ids": sorted({
                str(item["_persisted_post_id"])
                for item in kept_posts
                if item.get("_db_inserted") and item.get("_persisted_post_id")
            }),
            "enrichment_current_cycle_post_ids": [],
            "enrichment_carryover_post_ids": [],
            "enrichment_state_facts": [],
        }

    def _run_post_fetch(
        self, kept_posts: list[dict[str, Any]], **kwargs: Any,
    ) -> dict[str, Any]:
        """Shared boundary for collection, explicit batches and the worker."""
        compressed_wakeup_since = None
        if (self.cycle_kind == "enrichment" and self.cfg.llm.classifier_pipeline == "compressed8_pulse_v1"
                and settings.PRODUCT_RELEASE_BACKGROUND_ENABLED and not self.dry_run
                and kwargs.get("repair_manifest") is None and kwargs.get("source_collection_job_id") is None):
            compressed_wakeup_since = django_timezone.now()
        if self.cycle_kind == "backfill" or kwargs.get("source_collection_job_id") is not None:
            result = self._process_enrichment_claim_batch(kept_posts, **kwargs)
        elif self.cycle_kind == "scheduled" and self.cfg.harvest.enrichment.mode == "worker":
            result = {
                **{key: 0 for key in ENRICHMENT_COUNT_KEYS},
                **self._unclaimed_post_fetch_cohort(kept_posts),
                "enrichment_mode": "worker", "enrichment_processed_externally": True,
            }
        else:
            from monitor.enrichment_worker import process_enrichment_batch

            result = process_enrichment_batch(self, kept_posts, **kwargs)
        if (self.cycle_kind == "scheduled" and not self.dry_run
                and kwargs.get("repair_manifest") is None and kwargs.get("source_collection_job_id") is None):
            # Recovery uses already-saved provider observations, never a provider
            # request. It runs independently of the selected Pulse classifier.
            from django.db import connection

            measurements = {"queries": 0, "database_ms": 0.0, "affected_rows": 0}
            started = time.monotonic()

            def measure_admission(execute, sql, params, many, context):
                query_started = time.monotonic()
                try:
                    value = execute(sql, params, many, context)
                    if sql.lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
                        measurements["affected_rows"] += max(0, context["cursor"].rowcount)
                    return value
                finally:
                    measurements["queries"] += 1
                    measurements["database_ms"] += (time.monotonic() - query_started) * 1000

            try:
                from core.collection_matching import drain_pending_publication_scopes

                with connection.execute_wrapper(measure_admission):
                    recovery = drain_pending_publication_scopes(max_jobs=1, max_seconds=5)
            except Exception:
                logger.exception("Saved provider admission recovery failed")
                recovery = {"status": "error"}
            recovery.update(measurements, elapsed_ms=round((time.monotonic() - started) * 1000, 3), provider_calls=0)
            result["provider_admission_recovery"] = recovery
        post_ids = kwargs.get("post_ids")
        collection_only_backfill = (
            self._backfill_context is not None
            and self._backfill_context.enrichment_limit == 0
            and not self._backfill_context.enrichment_cohort_ids
            and post_ids is not None
            and not post_ids
        )
        if (
            not collection_only_backfill
            and kwargs.get("repair_manifest") is None
            and settings.PRODUCT_RELEASE_BACKGROUND_ENABLED
        ):
            from monitor.pulse_processing import process_saved_findings

            claimed_ids = set(result.get("enrichment_current_cycle_post_ids", ()))
            claimed_ids.update(result.get("enrichment_carryover_post_ids", ()))
            source_ids = set()
            if self.cfg.llm.classifier_pipeline != "compressed8_pulse_v1":
                from core.product_release_detection_queue import enqueue_posts

                source_ids = {
                    str(item["_persisted_post_id"]) for item in kept_posts
                    if item.get("_persisted_post_id")
                }
                source_ids.update(str(value) for value in (kwargs.get("post_ids") or ()))
                if not result.get("classification_batch_wait_only"):
                    source_ids.update(claimed_ids.difference(result.get("classification_batch_waiting_ids", ())))
                if source_ids:
                    try:
                        result["product_release_intake"] = enqueue_posts(source_ids)
                    except Exception:
                        logger.exception("Post-collection release intake failed")
                        result["product_release_intake"] = {
                            "selected": len(source_ids), "queued": 0, "missing": 0,
                            "failed": len(source_ids), "status": "error",
                        }
            try:
                result["product_release_recovery"] = process_saved_findings()
            except Exception:
                logger.exception("Classified Pulse recovery failed")
                result["product_release_recovery"] = {"status": "error"}
            try:
                recovery = result.get("product_release_recovery")
                if isinstance(recovery, dict) and (
                    recovery.get("status") == "busy" or recovery.get("due_remaining")
                ):
                    from core.product_release_acquisition import dispatch_detection_drain

                    result["product_release_detection_dispatch"] = dispatch_detection_drain()
            except Exception:
                logger.exception("Post-collection release detection drain dispatch failed")
                result["product_release_detection_dispatch"] = {"status": "error"}
            try:
                if self.cycle_kind == "scheduled" or source_ids or (
                    compressed_wakeup_since is not None and claimed_ids
                    and _has_published_model_findings(claimed_ids, since=compressed_wakeup_since)
                ):
                    from core.product_release_acquisition import dispatch_due_recovery

                    result["product_release_acquisition_dispatch"] = dispatch_due_recovery()
            except Exception:
                logger.exception("Post-collection release recovery dispatch failed")
                result["product_release_acquisition_dispatch"] = {"status": "error"}
        return result

    def _process_enrichment_claim_batch(
        self,
        kept_posts: list[dict[str, Any]],
        *,
        run_id: str = "post-fetch",
        deadline: Any | None = None,
        prefer_created_before: datetime | None = None,
        post_ids: set[str] | None = None,
        repair_manifest: dict[str, dict[str, Any]] | None = None,
        source_collection_job_id: Any | None = None,
        classification_input_snapshot: dict[str, Any] | None = None,
        classification_validation_catalog: dict[str, Any] | None = None,
        capture_classification_validation_catalog: Callable[[dict[str, Any]], None] | None = None,
        translation_only: bool = False,
        pulse_backfill: bool = False,
        fair_queue: bool = False,
        coalesce_feed_batches: bool = False,
        dispatch_guard: Any | None = None,
    ) -> dict[str, Any]:
        """Drain a bounded durable translation/classification claim batch.

        Classification runs first: classify_batch_pragmatics_full atomically
        publishes the versioned per-brand Stage 1 state, type edges, product
        labels, scalar judgments, and top-level unsanctioned flags.

        Requested translation then produces locale-complete EN / ZH-CN / JA
        output independently of rich synthesis; the rollback lane retains the
        prior combined translator.

        Guardrails:
          - Space classifier request starts (X_MONITOR_LLM_PAUSE_SECONDS).
          - Enforce the LLM request cap (self._max_llm_calls) immediately
            before transport. Remaining posts stay pending for a later run.

        Lazy imports are used so the module loads without LLM deps.
        """
        counters = {
            **{key: 0 for key in ENRICHMENT_COUNT_KEYS},
            "n_translated": 0,
            "n_discourse": 0,
            "n_nationalism": 0,
            "n_failed_translate": 0,
            "n_translation_requeued": 0,
            "n_translator_unavailable": 0,
            "n_classifier_unavailable": 0,
            "n_unsanctioned_persisted": 0,
            "n_unsanctioned_cleared": 0,
            "flag_dead_letters": [],
            **self._unclaimed_post_fetch_cohort(kept_posts),
        }

        enrichment_cfg = self.cfg.harvest.enrichment
        selected_post_ids = (
            {str(post_id) for post_id in post_ids}
            if post_ids is not None
            else None
        )
        if selected_post_ids is not None and not selected_post_ids:
            return counters
        claim_safe_envelope = enrichment_cfg.claim_safe_envelope_seconds
        model_allowance_empty = (
            self._backfill_context is not None
            and self._backfill_context.budget.remaining_llm_calls == 0
        )
        if model_allowance_empty or (deadline is not None and not deadline.can_start(claim_safe_envelope)):
            deferred = PostEnrichmentState.objects.filter(
                Q(translation_requested=True, translation_status=PostEnrichmentState.Status.PENDING)
                | Q(classification_status=PostEnrichmentState.Status.PENDING)
            )
            if selected_post_ids is not None:
                deferred = deferred.filter(post_id__in=selected_post_ids)
            counters["n_enrichment_deferred"] = deferred.count()
            return counters

        counters["n_translation_requeued"] = (
            _requeue_recent_incomplete_translations(
                cfg=enrichment_cfg,
                literal_v2_enabled=self.cfg.llm.literal_translation_v2_enabled,
                post_ids=selected_post_ids,
            ) if source_collection_job_id is None and not pulse_backfill else 0
        )

        claim_batch = _claim_enrichment_states(
            cfg=enrichment_cfg,
            run_id=run_id,
            prefer_created_before=prefer_created_before,
            post_ids=selected_post_ids,
            defer_translation_attempts=self.cfg.llm.literal_translation_v2_enabled,
            source_collection_job_id=source_collection_job_id,
            fair_queue=fair_queue,
            include_targeted_release=(settings.PRODUCT_RELEASE_BACKGROUND_ENABLED
                                      and self.cfg.llm.classifier_pipeline == "two_role"
                                      and self.cfg.targeted_extraction.enabled
                                      and source_collection_job_id is None and not pulse_backfill
                                      and not translation_only and repair_manifest is None
                                      and self.cycle_kind != "backfill"),
        )
        claimed_states = list(claim_batch.states)
        from monitor.post_artifacts import read_literal_english_many

        english_by_post = (read_literal_english_many([state.post for state in claimed_states])
                           if not translation_only else {})
        counters["n_enrichment_claimed"] = len(claimed_states)
        counters["n_enrichment_claimed_current_cycle"] = len(
            claim_batch.current_cycle_post_ids
        )
        counters["n_enrichment_claimed_carryover"] = len(
            claim_batch.carryover_post_ids
        )
        counters["enrichment_current_cycle_post_ids"] = list(
            claim_batch.current_cycle_post_ids
        )
        counters["enrichment_carryover_post_ids"] = list(
            claim_batch.carryover_post_ids
        )
        counters["n_enrichment_quarantined"] = claim_batch.quarantined
        if claim_batch.quarantined:
            self._error_counts["enrichment_quarantined"] += claim_batch.quarantined
            self._errors.append(
                f"post_fetch.enrichment_quarantined:{claim_batch.quarantined}"
            )
        if not claimed_states:
            return counters
        if fair_queue:
            from x_monitor.config import MonotonicDeadline

            started = self._monotonic()
            deadline = MonotonicDeadline(
                started_at=started, deadline_at=started + enrichment_cfg.claim_safe_envelope_seconds,
                tip_target_at=started,
            )

        # Normalize claimed Django rows to v1 format. ``kept_posts`` remains
        # in the signature for caller compatibility; durable state is the
        # queue authority so retries survive later cycles and processes.
        translation_tweets: list[dict[str, Any]] = []
        classification_tweets: list[dict[str, Any]] = []
        release_retry_tweets: list[dict[str, Any]] = []
        from core.models import TargetedExtractionState

        release_retry_ids = set(TargetedExtractionState.objects.filter(
            post_id__in=[state.pk for state in claimed_states if state.classification_status == "succeeded"
                         and state.source_collection_job_id is None],
            role="model_release_extraction",
            prompt_version="model-release-extraction-v2", attempts__lt=enrichment_cfg.max_attempts,
        ).filter(targeted_release_due_q(django_timezone.now())).values_list("post_id", flat=True)) if (
            settings.PRODUCT_RELEASE_BACKGROUND_ENABLED and self.cfg.targeted_extraction.enabled
            and self.cfg.llm.classifier_pipeline == "two_role" and source_collection_job_id is None
            and self.cycle_kind != "backfill" and not translation_only and not pulse_backfill
            and repair_manifest is None
        ) else set()
        local_parent_ids = {
            str(state.post.in_reply_to_id)
            for state in claimed_states
            if state.post.in_reply_to_id
        }
        local_parents = {
            str(parent.pk): parent.text
            for parent in Post.objects.filter(
                tweet_id__in=local_parent_ids
            ).only("tweet_id", "text")
        }
        author_ids = {str(state.post.author_id) for state in claimed_states if state.post.author_id}
        affiliations_by_author: dict[str, list[dict[str, str | bool]]] = defaultdict(list)
        for account_id, brand_id, role_id in BrandAccount.objects.filter(account__data_source_id="x").filter(
            account_id__in=author_ids
        ).values_list("account_id", "brand_id", "role_id"):
            affiliations_by_author[str(account_id)].append(
                {"brand_id": str(brand_id), "role": str(role_id), "reviewed": True}
            )
        for affiliations in affiliations_by_author.values():
            affiliations.sort(key=lambda value: (str(value["brand_id"]), str(value["role"])))
        profile_accounts = {}
        if self.cfg.llm.classifier_pipeline == "compressed8_pulse_v1" or settings.PRODUCT_RELEASE_BACKGROUND_ENABLED:
            profile_accounts = {
                str(account.pk): account
                for account in Account.objects.filter(
                    pk__in=author_ids, data_source_id="x"
                ).select_related("x_details__verified_type")
            }
        for state in claimed_states:
            post = state.post
            tid = str(post.pk)
            text = post.text or ""
            brand_ids = list(post.brands.values_list("brand_id", flat=True))
            if tid and text:
                context: list[dict[str, str]] = []
                if post.quoted_text:
                    context.append(
                        {
                            "provenance": "stored_quote",
                            "text": post.quoted_text,
                            **({"author_handle": post.quoted_author_handle} if post.quoted_author_handle else {}),
                        }
                    )
                parent_text = local_parents.get(str(post.in_reply_to_id or ""))
                if parent_text:
                    context.append(
                        {"provenance": "local_parent", "text": parent_text}
                    )
                tweet = {
                    "tweet_id": tid,
                    "text": text,
                    "is_retweet": post.is_retweet,
                    "author_handle": post.author_handle,
                    "brand_ids": list(brand_ids),
                    "context": context,
                    "source_language": post.lang_detected or post.lang or "",
                    "created_at": post.created_at.isoformat() if post.created_at else "",
                    # Carry-over classification may run after a prior
                    # translation cycle.  Fresh translations replace this
                    # literal value below, after the artifact is validated.
                    "english_translation": (
                        _present_text(english_by_post.get(tid))
                        or (text if (post.lang_detected or post.lang) == "en" else "")
                    ),
                    "affiliations": [
                        affiliation
                        for affiliation in affiliations_by_author.get(str(post.author_id), [])
                        if self.cfg.llm.classifier_pipeline == "compressed8_pulse_v1" or affiliation["brand_id"] in brand_ids
                    ],
                }
                if settings.PRODUCT_RELEASE_BACKGROUND_ENABLED:
                    tweet["release_author_affiliations"] = affiliations_by_author.get(str(post.author_id), [])
                if self.cfg.llm.classifier_pipeline == "compressed8_pulse_v1":
                    from core.product_release_findings import source_reference_links

                    tweet["release_reference_links"] = source_reference_links(text, post.entities)
                classification_due = (
                    not translation_only
                    and state.source_collection_job_id == source_collection_job_id
                    and stage_is_due(state, "classification", state.claimed_at)
                )
                # The classifier dispatches first below. A requested translation
                # can then use the same claim without delaying classification.
                account = profile_accounts.get(str(post.author_id))
                if account and (classification_due or tid in release_retry_ids):
                    from core.official_company_accounts import build_evidence

                    evidence = build_evidence(account, [{
                        "id": tid,
                        "text": text,
                        "author_description": post.author_description,
                        "profile_bio": post.author_profile_bio,
                        "observed_at": post.fetched_at.isoformat() if post.fetched_at else None,
                    }], include_release_display_name=True)
                    sources = [
                        {**source, "text": source["text"][:2048]}
                        for source in evidence["sources"]
                        if source["id"] != f"post:{tid}"
                    ][:12]
                    tweet["author_profile_evidence"] = {
                        "handle": evidence["handle"],
                        "display_name": (evidence["display_name"] or "")[:256],
                        "sources": sources,
                        "domains": evidence["domains"][:16],
                    }
                if not pulse_backfill and stage_is_due(state, "translation", state.claimed_at):
                    translation_tweets.append(tweet)
                if classification_due:
                    classification_tweets.append(tweet)
                elif tid in release_retry_ids:
                    release_retry_tweets.append(tweet)

        if not translation_tweets and not classification_tweets and not release_retry_tweets:
            for stage in (("translation",) if translation_only else ("translation", "classification")):
                _finish_enrichment_stage(
                    post_ids=[str(state.pk) for state in claimed_states if stage_is_due(state, stage, state.claimed_at) and (stage != "classification" or state.source_collection_job_id == source_collection_job_id)],
                    run_id=run_id, stage=stage, succeeded_ids=set(), error_code="source_text_missing",
                    cfg=enrichment_cfg, called_ids=set(), attempts_recorded=True,
                )
            for state in claimed_states:
                _release_enrichment_claim(state.pk, run_id=run_id)
            return counters

        # Build only the clients required by pending stages. The translator and
        # classifier use distinct role-specific routes in production.
        from x_monitor.reattribute import (
            build_classifier_client_from_env,
            build_translator_client_from_env,
        )

        deepinfra_credentials = (
            {"deepinfra_key_env": "DEEPINFRA_ON_DEMAND"}
            if self.cycle_kind == "backfill" else {}
        )
        translator_client = (
            (self._post_fetch_clients["translation"] if self._post_fetch_clients is not None else build_translator_client_from_env(self.cfg, **deepinfra_credentials))
            if translation_tweets
            else None
        )
        classifier_client = (
            (self._post_fetch_clients["classification"] if self._post_fetch_clients is not None else build_classifier_client_from_env(self.cfg, **deepinfra_credentials))
            if classification_tweets or release_retry_tweets
            else None
        )

        feed_tail_deadline = None
        if (
            coalesce_feed_batches and not translation_tweets and not release_retry_tweets
            and getattr(classifier_client, "request_profile", None) == "deepseek_0731"
        ):
            from monitor.enrichment_queue import classification_batch_wait_until

            def feed_tail_deadline(batch):
                wait_until = classification_batch_wait_until(batch, claimed_states, django_timezone.now())
                return wait_until.timestamp() if wait_until is not None else None

            # A wholly waiting pass can release its leases before building the catalog.
            if (wait_until := feed_tail_deadline(classification_tweets)) is not None:
                counters["classification_batch_wait_only"] = True
                counters["classification_batch_waiting_ids"] = [t["tweet_id"] for t in classification_tweets]
                counters["n_classification_batch_waiting"] = len(classification_tweets)
                counters["classification_batch_wait_until"] = wait_until
                for state in claimed_states:
                    _release_enrichment_claim(state.pk, run_id=run_id)
                return counters

        # Build brand_registry from Brand model
        from core.models import Brand as BrandModel

        # Convert Django Brand models to v1 BrandRow shape expected by classifier
        from x_monitor.attribution import (
            BrandRow as _BrandRow,
        )
        from x_monitor.attribution import (
            _tracked_brand_catalog,
        )
        brand_rows = BrandModel.objects.filter(is_sentinel=False)
        if any(
            UNATTRIBUTED_BRAND_ID in tweet.get("brand_ids", [])
            for tweet in classification_tweets + release_retry_tweets
        ):
            brand_rows = BrandModel.objects.filter(
                Q(is_sentinel=False) | Q(nickname=UNATTRIBUTED_BRAND_ID)
            )
        brand_registry = [
            _BrandRow(
                brand_id=b.nickname,
                display_name=b.display_name or b.nickname,
                accent_color=b.accent_color or "#9ca3af",
                is_sentinel=b.is_sentinel,
            )
            for b in brand_rows
        ]
        # Translator imports are shared by the optional translation stage.
        from x_monitor.literal_translation import (
            LITERAL_TRANSLATION_PROMPT_VERSION,
            LONG_POST_THRESHOLD,
            chunk_translation_prompt_version,
            translate_batch_literal_plaintext,
        )
        from x_monitor.translator import translate_batch_pragmatics

        claimed_post_ids = [str(state.pk) for state in claimed_states]
        started_ids: dict[str, set[str]] = {"translation": set(), "classification": set()}

        def before_dispatch(stage: str):
            if source_collection_job_id is not None:
                return None

            def record(request):
                from django.db import connections

                context = request.get("_batch_context") or {}
                ids = [str(value) for value in context.get("post_ids", [])]
                try:
                    def mark_started():
                        mark_stage_started(post_ids=ids, run_id=run_id, stage=stage)

                    if dispatch_guard is None:
                        mark_started()
                    else:
                        dispatch_guard(request, record_start=mark_started)
                    started_ids[stage].update(ids)
                finally:
                    if threading.current_thread() is not threading.main_thread():
                        connections["default"].close()

            return record

        # Only the selected v4 route fingerprints the complete catalog.  It is
        # assembled from the source packet before dispatch. `BrandRow` is too
        # thin for this catalog; curated terms/accounts are authoritative.
        classification_publish_ids = {str(t["tweet_id"]) for t in classification_tweets}
        classifier_profile = getattr(classifier_client, "request_profile", None)
        feed_catalog_kwargs = {}
        compact_backfill = (
            classifier_profile == "deepseek_0731" and self.cycle_kind == "backfill"
            and source_collection_job_id is not None
            and capture_classification_validation_catalog is not None
        )
        live_feed = (
            self.cycle_kind in {"scheduled", "enrichment"} and source_collection_job_id is None
        )
        if (
            classifier_profile == "deepseek_0731" and (live_feed or compact_backfill)
            and classification_input_snapshot is None and repair_manifest is None and not pulse_backfill
        ):
            catalog_mode = (
                self.cfg.llm.backfill_catalog_mode if compact_backfill else self.cfg.llm.feed_catalog_mode
            )
            if live_feed and getattr(classifier_client, "deferred_requests", False) is True:
                catalog_mode = "baseline"
            else:
                retry_ids = {
                    str(state.pk) for state in claimed_states
                    if state.classification_attempts > 0 and str(state.pk) in classification_publish_ids
                    and state.classification_error_code == "classification_content_response_invalid"
                }
                if retry_ids:
                    feed_catalog_kwargs["content_retry_ids"] = retry_ids
            if catalog_mode != "baseline":
                feed_catalog_kwargs["feed_catalog_mode"] = catalog_mode
            if classification_tweets:
                logger.info("feed_catalog_dispatch run_id=%s mode=%s", run_id, catalog_mode)
            # Membership of the 182-brand catalog at 16:15 JST on Nov 17.
            cutoff = datetime(2026, 11, 17, 7, 15, tzinfo=UTC)
            feed_catalog_kwargs["feed_baseline_ids"] = {b.pk for b in brand_rows if b.created_at < cutoff}
        if classifier_profile in {"deepseek_0731", "compressed8_pulse_v1"}:
            # Deferred replies describe the evidence submitted with their paid
            # request. Replay that exact packet, including its catalog revision,
            # rather than silently replacing it with today's mutable catalog.
            from x_monitor.attribution import _validated_tracked_brand_catalog_snapshot

            if classification_input_snapshot is not None:
                # Positional replies retain their original packet even when
                # only some members remain pending. Complete members supply
                # context/slots and are never republished below.
                pending_tweets = {str(t["tweet_id"]): t for t in classification_tweets}
                classification_tweets = [
                    pending_tweets.get(post_id, {"tweet_id": post_id, **saved})
                    for post_id, saved in classification_input_snapshot["inputs"].items()
                ]
            saved_catalog = (
                _validated_tracked_brand_catalog_snapshot(classification_input_snapshot["catalog"])
                if classification_input_snapshot is not None else None
            )
            validation_catalog = (
                _validated_tracked_brand_catalog_snapshot(classification_validation_catalog)
                if classification_validation_catalog is not None else None
            )
            catalog_source = validation_catalog or saved_catalog
            source_brands = (
                catalog_source["brands"] if catalog_source is not None
                else _classification_tracked_brand_catalog()
            )
            for tweet in classification_tweets + release_retry_tweets:
                if classification_input_snapshot is not None:
                    saved = classification_input_snapshot["inputs"][str(tweet["tweet_id"])]
                    if saved["text"] != tweet["text"] or set(saved["brand_ids"]) != set(tweet["brand_ids"]):
                        raise ValueError("classification_snapshot_source_changed")
                    tweet.update(saved)
                tweet["tracked_brand_catalog"] = source_brands
            classification_catalog = saved_catalog or validation_catalog or _tracked_brand_catalog(
                brand_registry, classification_tweets + release_retry_tweets,
            )
            if compact_backfill:
                validation_catalog = classification_catalog
                capture_classification_validation_catalog(validation_catalog)
            publication_catalog = validation_catalog or classification_catalog
            for tweet in classification_tweets + release_retry_tweets:
                tweet["tracked_brand_catalog"] = publication_catalog["brands"]
                tweet["_classification_catalog_revision"] = publication_catalog["revision"]
                if validation_catalog is not None:
                    tweet["_classification_validation_catalog"] = validation_catalog

            if (classifier_profile == "compressed8_pulse_v1" and classification_input_snapshot is None
                    and repair_manifest is None and classification_tweets):
                from core.product_release_access_pages import collect_cited_access_pages

                collect_cited_access_pages(classification_tweets, {str(state.pk): state.post for state in claimed_states},
                                           seconds=deadline.remaining() if deadline is not None else 8)
            if classifier_profile == "compressed8_pulse_v1" and repair_manifest is None:
                prior_by_post = {}
                for row in PostBrandClassificationState.objects.filter(
                    post_id__in=[str(tweet["tweet_id"]) for tweet in classification_tweets],
                ).select_related("selected_final_judgment").only(
                    "post_id", "brand_id", "input_context_fingerprint", "selected_final_judgment_id",
                    "selected_final_judgment__validation_state", "selected_final_judgment__changes_json",
                ):
                    prior_by_post.setdefault(str(row.post_id), []).append(row)
                for tweet in classification_tweets:
                    rows = prior_by_post.get(str(tweet["tweet_id"]), [])
                    fingerprint = _overflow_ready_fingerprint(rows, tweet["brand_ids"])
                    if fingerprint:
                        tweet["_overflow_feed_fingerprint"] = fingerprint

        newly_failed = 0

        # ---- Classify before requested translations ----
        from x_monitor.attribution import classify_batch_pragmatics_full

        pause_sec = getattr(settings, "X_MONITOR_LLM_PAUSE_SECONDS", 1)

        results: list[dict[str, Any]] = []
        classification_error_code = "classification_incomplete"
        classification_errors: dict[str, str] = {}

        def classification_failed(batch, exc):
            self._error_counts["classifier_batch_failed"] += 1
            code = "classification_transport_error"
            if isinstance(exc, LLMCallBudgetExhausted):
                code = "classification_budget_deferred"
            elif isinstance(exc, TimeoutError):
                code = "classification_timeout"
            elif isinstance(exc, ValueError) and str(exc).startswith("classification_"):
                code = str(exc)[:128]
            for tweet in batch:
                classification_errors[str(tweet["tweet_id"])] = code
                if classifier_profile == "compressed8_pulse_v1":
                    from monitor.pulse_processing import report_error

                    report_error(code=code, stage="classification", post_id=tweet["tweet_id"], run_id=run_id)
        published_results = {}

        def publish_result(tweet, result):
            tid = str(tweet["tweet_id"])
            if tid not in classification_publish_ids:
                return
            if classification_input_snapshot is not None and classification_validation_catalog is not None:
                # The publisher fingerprints the paid prompt, not its validation catalog.
                tweet["_feed_prompt_catalog"] = classification_catalog
            removed_subjects = 0
            try:
                if dispatch_guard is not None:
                    dispatch_guard.lease.assert_held()
                if isinstance(result, dict) and result.get("valid") is True and result.get("promoted_subjects"):
                    from monitor.classification_persistence import (
                        discard_tracked_promotion_subjects,
                    )

                    from monitor.promotion_subject_matcher import (
                        PromotionSubjectMatcher,
                    )

                    original_count = len(result["promoted_subjects"])
                    catalog = tweet.get("tracked_brand_catalog") or []
                    matcher = PromotionSubjectMatcher(catalog) if classifier_profile == "compressed8_pulse_v1" else None
                    discarded: list[dict[str, Any]] = []
                    result = discard_tracked_promotion_subjects(
                        result, catalog, matcher=matcher, discard_records=discarded,
                    )
                    removed_subjects = original_count - len(result["promoted_subjects"])
                    for record in discarded:
                        logger.info(
                            "post_fetch: promoted subject dropped post_id=%s term=%r owners=%s tier=%s",
                            tid, record.get("matched_term"), ",".join(record.get("owners") or []),
                            record.get("tier"),
                        )
                publication_model = self.cfg.llm.classifier_model
                if classifier_profile == "compressed8_pulse_v1":
                    from x_monitor.compressed_classifier import COMBINED_MODEL

                    publication_model = COMBINED_MODEL
                queue_release = False
                queue_release_identity = queue_release_model = None
                if (isinstance(result, dict) and result.get("valid") is True
                        and settings.PRODUCT_RELEASE_BACKGROUND_ENABLED
                        and self.cfg.targeted_extraction.enabled
                        and classifier_profile == "deepseek_0731" and self.cycle_kind != "backfill"
                        and source_collection_job_id is None and repair_manifest is None and not pulse_backfill):
                    from core.classified_product_releases import selected_release_matches, selected_release_revision

                    previous_release = selected_release_revision(tid)
                    queue_release = (
                        (result.get("release_candidate") is True or previous_release is not None)
                        and not selected_release_matches(tid, tweet)
                    )
                    result["_release_reassessment"] = queue_release
                    if queue_release:
                        from core.targeted_extraction import targeted_request_input

                        role_config = self.cfg.targeted_extraction.roles["model_release_extraction"]
                        queue_release_model = role_config.model
                        try:
                            _, _, _, queue_release_identity = targeted_request_input(
                                "model_release_extraction", Post.objects.get(pk=tid), role_config,
                                pulse_release=True, release_context=tweet.get("context"),
                            )
                        except (ValueError, TypeError):
                            logger.warning("Release prompt inputs unresolved for saved post %s", tid)
                flag_result = _publish_stage1_classification(
                    post_id=tid,
                    result=result if isinstance(result, dict) else {},
                    tweet=tweet,
                    model=publication_model,
                    run_id=run_id,
                    cfg=enrichment_cfg,
                    force_feed_reassessment=repair_manifest is not None,
                    queue_release=queue_release,
                    queue_release_identity=queue_release_identity,
                    queue_release_model=queue_release_model,
                )
            except (DatabaseError, ValueError, KeyError) as exc:
                logger.warning("_run_post_fetch: Stage 1 publish failed for %s: %s", tid, exc)
                classification_errors[tid] = (
                    str(exc) if isinstance(exc, ValueError) and str(exc).startswith("classification_")
                    else "classification_publication_conflict"
                )[:128]
                if classifier_profile == "compressed8_pulse_v1":
                    from monitor.pulse_processing import report_error

                    report_error(code="classification_publication_conflict", stage="publication", post_id=tid, run_id=run_id)
                flag_result = None
            published_results[tid] = (result, flag_result, removed_subjects)

        if classification_tweets and classifier_client is None:
            logger.warning("_run_post_fetch: no classifier client — skipping classify")
            self._error_counts["classifier_unavailable"] += 1
            self._errors.append("post_fetch.classifier_unavailable")
            counters["n_classifier_unavailable"] = 1
            classification_error_code = "classifier_unavailable"
        elif classification_tweets:
            classification_deadline = enrichment_cfg.start_attempt_deadline(
                monotonic=self._monotonic
            )
            remaining_llm_calls = self._remaining_model_calls()
            bounded_classifier_client = _BoundedClassifierClient(
                (
                    _RepairRetryLimitedClient(classifier_client)
                    if repair_manifest is not None else classifier_client
                ),
                maximum_calls=remaining_llm_calls,
                pause_seconds=pause_sec,
                monotonic=self._monotonic,
                before_dispatch=before_dispatch("classification"),
                reserve_pair_budget=dispatch_guard.reserve_pair if dispatch_guard is not None else None,
                release_pair_budget=dispatch_guard.release_unused_pair if dispatch_guard is not None else None,
                **self._backfill_model_callbacks(),
            )

            def classify_group(tweets, **timing):
                nonlocal classification_error_code
                calls_before = bounded_classifier_client.calls
                try:
                    return classify_batch_pragmatics_full(
                        tweets,
                        brand_registry,
                        bounded_classifier_client,
                        model=self.cfg.llm.classifier_model,
                        on_batch_error=classification_failed,
                        **feed_catalog_kwargs,
                        **timing,
                        deadline=classification_deadline,
                        max_workers=(
                            enrichment_cfg.pulse_classification_concurrency
                            if classifier_profile == "compressed8_pulse_v1"
                            else enrichment_cfg.classification_concurrency
                        ),
                        telemetry_context={"stage": "post_fetch", "run_id": run_id},
                        tracked_catalog_snapshot=(
                            classification_catalog
                            if classifier_profile in {"deepseek_0731", "compressed8_pulse_v1"}
                            else None
                        ),
                        **(
                            {"on_result": publish_result}
                            if classifier_profile == "compressed8_pulse_v1" and repair_manifest is None
                            else {}
                        ),
                    )
                except Exception as exc:
                    logger.warning(
                        "_run_post_fetch: classify failed: %s", exc, exc_info=True
                    )
                    self._error_counts["classifier_batch_failed"] += 1
                    classification_error_code = "classifier_exception"
                    return []
                finally:
                    self._llm_call_count += bounded_classifier_client.calls - calls_before

            results = classify_group(
                classification_tweets, **({"tail_wait_deadline": feed_tail_deadline} if feed_tail_deadline else {}),
            )

        if repair_manifest is not None:
            # A repair is an exact-set operation. Inspect every complete result
            # before the first current judgment can be replaced; a model drift
            # on any axis aborts publication for the whole selected batch.
            observed_ids = {str(tweet["tweet_id"]) for tweet in classification_tweets}
            expected_ids = set(repair_manifest)
            results_match = (
                observed_ids == expected_ids
                and len(results) == len(classification_tweets)
                and all(
                    _repair_result_matches_manifest(result, repair_manifest[str(tweet["tweet_id"])])
                    for tweet, result in zip(classification_tweets, results)
                )
            )
            if not results_match:
                self._errors.append("post_fetch.repair_manifest_mismatch")
                classification_error_code = "repair_manifest_mismatch"
                results = []

        # Keep the tail claim through publication of head results. Those answers
        # can uncover new downstream provider work on the only available worker.
        waiting_tail = [
            tweet for tweet, result in zip(classification_tweets, results)
            if "batch_wait_until" in result
        ] if feed_tail_deadline else []
        waiting_tail_wait_until = (
            next(
                (result["batch_wait_until"] for result in results if "batch_wait_until" in result),
                None,
            )
            if waiting_tail else None
        )
        flushed_tail_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        finished_classification_ids: set[str] = set()

        classification_succeeded: set[str] = set()
        counters["n_tracked_promotion_subjects_removed"] = 0
        if repair_manifest is not None or self.cfg.targeted_extraction.max_calls_per_cycle == 0:
            targeted_calls_remaining = 0
        elif self.cfg.official_company.enabled:
            targeted_calls_remaining = self._optional_calls_remaining
        elif fair_queue and self.cfg.targeted_extraction.max_calls_per_cycle >= 20:
            targeted_calls_remaining = max(
                self.cfg.targeted_extraction.max_calls_per_cycle,
                enrichment_cfg.targeted_extraction_max_calls_per_batch,
            )
        else:
            targeted_calls_remaining = self.cfg.targeted_extraction.max_calls_per_cycle
        counters["n_targeted_extraction_calls"] = 0
        counters["n_targeted_records_written"] = 0
        counters["n_targeted_evidence_written"] = 0
        counters["n_targeted_organization_candidates"] = 0
        counters["targeted_failed_roles"] = []
        counters["targeted_deferred_roles"] = []
        actual_classification_ids = set(classification_publish_ids)

        def _record_published_stage1(
            pairs: list[tuple[dict[str, Any], dict[str, Any]]],
        ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
            nonlocal newly_failed
            eligible_for_targeted: list[tuple[dict[str, Any], dict[str, Any]]] = []
            batch_actual_ids: list[str] = []
            for tweet, result in pairs:
                tid = str(tweet["tweet_id"])
                if tid not in classification_publish_ids:
                    continue
                if tid not in published_results:
                    publish_result(tweet, result)
                result, flag_result, removed_subjects = published_results[tid]
                if tid in actual_classification_ids and tid not in finished_classification_ids:
                    batch_actual_ids.append(tid)
                if flag_result is not None and flag_result.outcome in {"persisted", "cleared", "preserved"}:
                    counters["n_tracked_promotion_subjects_removed"] += removed_subjects
                    if tid in actual_classification_ids and not result.get("release_unresolved") and not result.get("promotion_unresolved"):
                        classification_succeeded.add(tid)
                    if flag_result.outcome != "preserved":
                        counters[
                            "n_unsanctioned_persisted"
                            if flag_result.outcome == "persisted"
                            else "n_unsanctioned_cleared"
                        ] += 1
                    if repair_manifest is not None or pulse_backfill:
                        # Exact Stage 1 repair is not a targeted-extraction run.
                        counters["n_classifications_published"] = (
                            counters.get("n_classifications_published", 0) + 1
                        )
                        continue
                    eligible_for_targeted.append((tweet, result))
                if flag_result is not None and flag_result.degraded:
                    self._error_counts["classifier_flags_invalid"] += 1
                    self._errors.append(f"post_fetch.classifier_flags_invalid:{tid}")
                    if flag_result.dead_letter is not None:
                        counters["flag_dead_letters"].append(flag_result.dead_letter)
                if flag_result is not None and tid in actual_classification_ids:
                    counters["n_classifications_published"] = (
                        counters.get("n_classifications_published", 0) + 1
                    )
            if batch_actual_ids:
                newly_failed += _finish_enrichment_stage(
                    post_ids=batch_actual_ids,
                    run_id=run_id,
                    stage="classification",
                    succeeded_ids=classification_succeeded,
                    error_code=classification_error_code,
                    error_codes=classification_errors,
                    cfg=enrichment_cfg,
                    called_ids=started_ids["classification"],
                    attempts_recorded=True,
                )
                finished_classification_ids.update(batch_actual_ids)
            return eligible_for_targeted

        def flush_waiting_tail():
            if waiting_tail:
                tail_batch = list(waiting_tail)
                waiting_tail.clear()
                replies = classify_group(tail_batch)
                pairs = [
                    (tweet, replies[i] if i < len(replies) else {})
                    for i, tweet in enumerate(tail_batch)
                ]
                flushed_tail_pairs.extend(_record_published_stage1(pairs))

        def _run_targeted_batch(
            pairs: list[tuple[dict[str, Any], dict[str, Any]]],
            *,
            before_provider_call: Callable[[], None] | None = None,
        ) -> None:
            nonlocal targeted_calls_remaining
            if not pairs or repair_manifest is not None or pulse_backfill:
                return
            from collections import defaultdict

            from core.targeted_extraction import (
                TargetedExtractionWorkItem,
                run_targeted_extractions_batch,
            )

            pair_ids = [str(tweet["tweet_id"]) for tweet, _ in pairs]
            posts_by_id = Post.objects.in_bulk(pair_ids)
            signals_by_post: dict[str, set[str]] = defaultdict(set)
            for post_id, post_type_id in PostBrandSignal.objects.filter(
                post_id__in=posts_by_id
            ).values_list("post_id", "post_type_id"):
                signals_by_post[str(post_id)].add(post_type_id)

            release_enabled = (
                settings.PRODUCT_RELEASE_BACKGROUND_ENABLED
                and self.cfg.targeted_extraction.enabled
                and classifier_profile == "deepseek_0731"
                and self.cycle_kind != "backfill"
                and source_collection_job_id is None
            )
            work_items: list[TargetedExtractionWorkItem] = []
            item_meta: list[tuple[str, dict[str, Any], set[str], Callable | None]] = []
            for tweet, result in pairs:
                tid = str(tweet["tweet_id"])
                post = posts_by_id.get(tid)
                if post is None:
                    continue
                post_types = {
                    post_type
                    for classification in (result.get("by_brand") or {}).values()
                    if isinstance(classification, dict)
                    for post_type in classification.get("post_types", [])
                }
                post_types.update(signals_by_post.get(tid, ()))
                if result.get("release_candidate") is True:
                    post_types.add("releases_updates")
                if result.get("_release_reassessment") is True:
                    post_types.add("releases_updates")
                if tid not in actual_classification_ids:
                    post_types = {"releases_updates"}
                release_persist = None
                release_reusable = None
                if release_enabled:
                    from core.classified_product_releases import (
                        persist_release_only,
                        selected_release_matches,
                        targeted_release_findings,
                    )
                    from core.product_release_findings import SCHEMA

                    release_reusable = selected_release_matches(tid, tweet)

                    def release_persist(post, records, version, _tid=tid, _tweet=tweet):
                        from core.classified_product_releases import TARGETED_RELEASE_REVISION

                        if version != TARGETED_RELEASE_REVISION:
                            raise ValueError("targeted_release_revision_mismatch")
                        findings = targeted_release_findings(post=post, tweet=_tweet, records=records)
                        saved = persist_release_only(
                            post_id=_tid, tweet=_tweet,
                            result={"valid": False, "release_only": True,
                                    "release_findings_version": SCHEMA,
                                    "release_findings": findings},
                            model=self.cfg.targeted_extraction.roles["model_release_extraction"].model,
                            run_id=run_id, targeted=True,
                        )
                        if not saved:
                            raise ValueError("targeted_release_not_persisted")
                        from core.targeted_extraction import persist_pulse_release_projections

                        persist_pulse_release_projections(post, findings, version, reconcile=True)
                        return len(findings), len(findings), 0

                work_items.append(
                    TargetedExtractionWorkItem(
                        post=post,
                        post_types=post_types,
                        release_persist=release_persist,
                        release_context=tweet.get("context") if release_persist else None,
                        release_source_text=tweet.get("text") if release_persist else None,
                        release_source_retweet=tweet.get("is_retweet") if release_persist else None,
                        release_reusable=release_reusable,
                    )
                )
                item_meta.append((tid, tweet, post_types, release_persist))

            effective_workers = (
                enrichment_cfg.targeted_extraction_concurrency
                if fair_queue
                else 1
            )
            if effective_workers > 1 and len(work_items) > 1:
                targeted_results = run_targeted_extractions_batch(
                    work_items,
                    config=self.cfg.targeted_extraction,
                    calls=getattr(self, "_targeted_extraction_calls", {}),
                    max_calls=targeted_calls_remaining,
                    max_workers=effective_workers,
                    deadline=deadline,
                    before_provider_call=before_provider_call,
                )
            else:
                from core.targeted_extraction import run_targeted_extractions

                targeted_results = []
                remaining_for_loop = targeted_calls_remaining
                for item in work_items:
                    item_result = run_targeted_extractions(
                        post=item.post,
                        post_types=item.post_types,
                        config=self.cfg.targeted_extraction,
                        calls=getattr(self, "_targeted_extraction_calls", {}),
                        **(
                            {"before_provider_call": before_provider_call}
                            if before_provider_call and waiting_tail
                            else {}
                        ),
                        max_calls=remaining_for_loop,
                        deadline=deadline,
                        release_persist=item.release_persist,
                        release_context=item.release_context,
                        release_source_text=item.release_source_text,
                        release_source_retweet=item.release_source_retweet,
                        release_reusable=item.release_reusable,
                    )
                    targeted_results.append(item_result)
                    remaining_for_loop = max(
                        0, remaining_for_loop - item_result.calls_made
                    )
            for (tid, tweet, post_types, release_persist), targeted in zip(item_meta, targeted_results):
                if release_persist and "releases_updates" in post_types:
                    from core.classified_product_releases import selected_release_matches

                    if not selected_release_matches(tid, tweet):
                        from core.targeted_extraction import request_targeted_release

                        pending = request_targeted_release(
                            tid, model=self.cfg.targeted_extraction.roles["model_release_extraction"].model,
                        )
                        if pending.status in {"pending", "failed"}:
                            pending.save(update_fields=["updated_at"])
                    elif tid in release_retry_ids:
                        TargetedExtractionState.objects.filter(
                            post_id=tid, role="model_release_extraction", status__in=["pending", "failed"],
                        ).update(status="succeeded", completed_at=django_timezone.now())
                targeted_calls_remaining -= targeted.calls_made
                if self.cfg.official_company.enabled:
                    self._optional_calls_remaining -= targeted.calls_made
                counters["n_targeted_extraction_calls"] += targeted.calls_made
                counters["n_targeted_records_written"] += targeted.records_written
                counters["n_targeted_evidence_written"] += targeted.evidence_written
                counters["n_targeted_organization_candidates"] += (
                    targeted.organization_candidates_written
                )
                counters["targeted_failed_roles"].extend(targeted.failed_roles)
                counters["targeted_deferred_roles"].extend(targeted.deferred_roles)
                if targeted.failed_roles:
                    self._error_counts["targeted_extraction_failed"] += len(
                        targeted.failed_roles
                    )
                    self._errors.extend(
                        f"post_fetch.targeted_extraction_failed:{role}"
                        for role in targeted.failed_roles
                    )

        # Phase 1: publish and mark every ready Stage 1 classification succeeded
        # BEFORE targeted extraction runs, so a slow or interrupted extraction
        # can never forfeit already-paid Stage 1 work.
        ready_pairs = [
            (tweet, result)
            for tweet, result in zip(classification_tweets, results)
            if "batch_wait_until" not in result
        ]
        published_for_targeted = _record_published_stage1(ready_pairs)

        if waiting_tail and waiting_tail_wait_until is not None and time.time() >= waiting_tail_wait_until:
            flush_waiting_tail()
            published_for_targeted.extend(flushed_tail_pairs)
            flushed_tail_pairs.clear()

        retry_pairs = []
        for tweet in release_retry_tweets if classifier_profile == "deepseek_0731" else []:
            tid = str(tweet["tweet_id"])
            classification_publish_ids.add(tid)
            result = {"valid": True, "by_brand": {}, "release_candidate": True}
            retry_pairs.append((tweet, result))
            published_results[tid] = (result, _ClassificationPublishOutcome(outcome="preserved"), 0)

        # Phase 2: run targeted extractions with fresh Stage 1 posts ahead of
        # older model-release retry carryovers, using bounded pure-HTTP
        # concurrency in worker mode.
        _run_targeted_batch(
            published_for_targeted + retry_pairs,
            before_provider_call=flush_waiting_tail if waiting_tail else None,
        )
        if flushed_tail_pairs:
            extra_pairs = list(flushed_tail_pairs)
            flushed_tail_pairs.clear()
            _run_targeted_batch(extra_pairs)

        if waiting_tail:
            if waiting_tail_wait_until is not None and time.time() >= waiting_tail_wait_until:
                flush_waiting_tail()
                if flushed_tail_pairs:
                    extra_pairs = list(flushed_tail_pairs)
                    flushed_tail_pairs.clear()
                    _run_targeted_batch(extra_pairs)
            else:
                counters["classification_batch_waiting_ids"] = [t["tweet_id"] for t in waiting_tail]
                counters["n_classification_batch_waiting"] = len(waiting_tail)
                counters["classification_batch_wait_until"] = waiting_tail_wait_until
                for pending in waiting_tail:
                    pending_id = pending["tweet_id"]
                    actual_classification_ids.discard(pending_id)
                    classification_publish_ids.discard(pending_id)
                    _release_enrichment_claim(pending_id, run_id=run_id)
                waiting_tail.clear()

        remaining_classification_ids = [
            tid for tid in actual_classification_ids if tid not in finished_classification_ids
        ]
        if remaining_classification_ids:
            newly_failed += _finish_enrichment_stage(
                post_ids=remaining_classification_ids,
                run_id=run_id,
                stage="classification",
                succeeded_ids=classification_succeeded,
                error_code=classification_error_code,
                error_codes=classification_errors,
                cfg=enrichment_cfg,
                called_ids=started_ids["classification"],
                attempts_recorded=True,
            )

        translation_succeeded: set[str] = set()
        bounded_translator_client = None
        close_cached_translation = None
        if translation_tweets and translator_client is None:
            logger.warning(
                "_run_post_fetch: no translator client (configured provider "
                "credential unavailable) — skipping translate; "
                "classifier stage will run if its client is available"
            )
            self._error_counts["translator_unavailable"] += 1
            self._errors.append("post_fetch.translator_unavailable")
            counters["n_translator_unavailable"] = 1
            translation_rows = []
        elif translation_tweets:
            remaining_llm_calls = self._remaining_model_calls()
            if (fair_queue and remaining_llm_calls is not None and classification_tweets
                    and getattr(dispatch_guard, "scope", None) != "continuous"):
                remaining_llm_calls = max(0, remaining_llm_calls - enrichment_cfg.classifier_reserved_calls)
            from monitor.enrichment_queue import HISTORICAL_SCRIPT_DEMAND
            cache_lookup = None
            if source_collection_job_id is None:
                historical = [state.post for state in claimed_states
                              if state.source_collection_job_id and state.translation_error_code == HISTORICAL_SCRIPT_DEMAND]
                if historical:
                    from monitor.backfill_enrichment import reader_translation_cache
                    cache_lookup, close_cached_translation = reader_translation_cache(historical, translator_client)
            bounded_translator_client = _BoundedClassifierClient(
                translator_client, cached_text=cache_lookup,
                maximum_calls=remaining_llm_calls,
                pause_seconds=0,
                monotonic=self._monotonic,
                before_dispatch=before_dispatch("translation"),
                **self._backfill_model_callbacks(),
            )
            try:
                if self.cfg.llm.literal_translation_v2_enabled:
                    from monitor.post_artifacts import (
                        load_literal_translation_chunks,
                        persist_literal_translation_chunk,
                    )
                    short_tweets = [
                        tweet for tweet in translation_tweets
                        if len(tweet["text"]) <= LONG_POST_THRESHOLD
                    ]
                    long_tweets = [
                        tweet for tweet in translation_tweets
                        if len(tweet["text"]) > LONG_POST_THRESHOLD
                    ]
                    telemetry = {"stage": "post_fetch", "run_id": run_id}
                    translation_rows = []
                    deferred_chunks = []
                    if short_tweets:
                        short_budget = (
                            enrichment_cfg.short_post_budget_seconds
                            if long_tweets else enrichment_cfg.attempt_budget_seconds
                        )
                        translation_rows.extend(translate_batch_literal_plaintext(
                            short_tweets, bounded_translator_client, cfg=self.cfg,
                            deadline=enrichment_cfg.start_attempt_deadline(
                                monotonic=self._monotonic, budget_seconds=short_budget
                            ),
                            max_workers=enrichment_cfg.translation_concurrency, telemetry_context=telemetry,
                        ))
                    if long_tweets:
                        long_budget = (
                            enrichment_cfg.long_post_budget_seconds
                            if short_tweets else enrichment_cfg.attempt_budget_seconds
                        )
                        # Continuous batches have their own bounded time and
                        # provider allowance. Share the configured pool across
                        # long posts instead of inheriting the cron's one-post
                        # limit, which cannot keep up with long-post arrivals.
                        long_limit = (
                            len(long_tweets) if fair_queue
                            else 10 if source_collection_job_id is not None else 1
                        )
                        current_long = long_tweets[:long_limit]
                        chunk_options = {"chunk_size": 2_000} if self._backfill_context is not None or source_collection_job_id is not None else {}
                        cached = load_literal_translation_chunks(
                            current_long, model=self.cfg.llm.translator_model,
                            prompt_version=chunk_translation_prompt_version(**chunk_options),
                            **chunk_options,
                        )
                        translation_rows.extend(translate_batch_literal_plaintext(
                            current_long, bounded_translator_client, cfg=self.cfg,
                            deadline=enrichment_cfg.start_attempt_deadline(
                                monotonic=self._monotonic, budget_seconds=long_budget
                            ),
                            max_workers=(enrichment_cfg.translation_concurrency if fair_queue else 1),
                            telemetry_context=telemetry,
                            **chunk_options,
                            cached_chunks=cached,
                            on_chunk_success=(lambda **kwargs: deferred_chunks.append(kwargs) or True)
                            if source_collection_job_id is not None else
                            (lambda **kwargs: persist_literal_translation_chunk(**kwargs, expected_claim_run_id=run_id)),
                        ))
                        if len(long_tweets) > long_limit:
                            from x_monitor.config import EnrichmentAttemptDeadline

                            no_call_deadline = EnrichmentAttemptDeadline(
                                deadline_at=self._monotonic(),
                                request_timeout_seconds=enrichment_cfg.request_timeout_seconds,
                                monotonic=self._monotonic,
                            )
                            translation_rows.extend(translate_batch_literal_plaintext(
                                long_tweets[long_limit:], bounded_translator_client, cfg=self.cfg,
                                deadline=no_call_deadline, max_workers=1,
                                telemetry_context=telemetry,
                            ))
                    for chunk in deferred_chunks:
                        persist_literal_translation_chunk(**chunk, expected_claim_run_id=run_id)
                else:
                    translation_deadline = enrichment_cfg.start_attempt_deadline(
                        monotonic=self._monotonic
                    )
                    translation_rows = translate_batch_pragmatics(
                        translation_tweets,
                        ["en", "zh_cn"],
                        bounded_translator_client,
                        on_batch_error=lambda batch, exc: self._error_counts.__setitem__(
                            "translator_batch_failed",
                            self._error_counts["translator_batch_failed"] + 1,
                        ),
                        cfg=self.cfg,
                        deadline=translation_deadline,
                        max_workers=enrichment_cfg.translation_concurrency,
                        telemetry_context={"stage": "post_fetch", "run_id": run_id},
                    )
            except Exception as exc:
                logger.warning("_run_post_fetch: translate failed: %s", exc, exc_info=True)
                self._error_counts["translator_batch_failed"] += 1
                translation_rows = []
            finally:
                self._llm_call_count += bounded_translator_client.calls
        else:
            translation_rows = []

        # Publish immutable normalized artifacts when the split lane is active;
        # otherwise preserve the existing combined compatibility writer.
        translation_input_text = {
            str(tweet.get("tweet_id") or tweet.get("id") or ""): tweet.get("text")
            for tweet in translation_tweets
        }
        if translation_rows:
            tids = [r.get("tweet_id") for r in translation_rows if r.get("tweet_id")]
            posts_by_tid: dict[str, Any] = {}
            if tids:
                posts_by_tid = {
                    str(post.tweet_id): post for post in Post.objects.filter(tweet_id__in=tids)
                }
            for r in translation_rows:
                if dispatch_guard is not None:
                    dispatch_guard.lease.assert_held()
                tid = r.get("tweet_id")
                if not tid:
                    continue
                post = posts_by_tid.get(str(tid))
                if post is None:
                    continue
                if r.get("translation_failed"):
                    if self.cfg.llm.literal_translation_v2_enabled:
                        if int(r.get("provider_calls") or 0) == 0:
                            continue
                        from monitor.post_artifacts import (
                            record_literal_translation_failure,
                            source_text_fingerprint,
                        )

                        record_literal_translation_failure(
                            post=post,
                            expected_claim_run_id=run_id,
                            prompt_version=LITERAL_TRANSLATION_PROMPT_VERSION,
                            model=self.cfg.llm.translator_model,
                            expected_source_fingerprint=source_text_fingerprint(
                                translation_input_text.get(str(tid))
                            ),
                            source_language=r.get("lang_detected"),
                            error_code=_literal_translation_error_code(r),
                            input_tokens=int(r.get("input_tokens") or 0),
                            output_tokens=int(r.get("output_tokens") or 0),
                            latency_ms=r.get("latency_ms"),
                        )
                    continue
                if self.cfg.llm.literal_translation_v2_enabled:
                    from monitor.post_artifacts import (
                        publish_literal_translation,
                        source_text_fingerprint,
                    )

                    with transaction.atomic() if close_cached_translation is not None else nullcontext():
                        artifact = publish_literal_translation(
                            post=post,
                            expected_claim_run_id=run_id,
                            row=r,
                            prompt_version=LITERAL_TRANSLATION_PROMPT_VERSION,
                            model=self.cfg.llm.translator_model,
                            expected_source_fingerprint=source_text_fingerprint(
                                translation_input_text.get(str(tid))
                            ),
                            input_tokens=int(r.get("input_tokens") or 0),
                            output_tokens=int(r.get("output_tokens") or 0),
                            latency_ms=r.get("latency_ms"),
                        )
                        if artifact is not None:
                            translation_succeeded.add(str(tid))
                            if close_cached_translation is not None:
                                close_cached_translation(str(tid), artifact.pk)
                    continue

                lang_detected = _present_text(r.get("lang_detected"))
                if lang_detected not in _CANONICAL_LANG_CODES:
                    lang_detected = None
                source_text = post.text or ""
                text_zh_cn = _present_text(r.get("text_zh_cn") or r.get("literal_zh"))
                text_en = _present_text(r.get("text_en"))
                if lang_detected == "zh-Hans" and not text_zh_cn:
                    text_zh_cn = source_text or None
                if lang_detected == "en" and not text_en:
                    text_en = source_text or None
                comparison_values = (
                    source_text,
                    text_en or post.text_en,
                    text_zh_cn or post.text_zh_cn,
                )
                commentary_en = _present_text(r.get("en_equivalent"))
                if not _commentary_is_distinct(commentary_en, *comparison_values):
                    commentary_en = None
                commentary_zh_cn = _present_text(r.get("cn_equivalent"))
                if not _commentary_is_distinct(commentary_zh_cn, *comparison_values):
                    commentary_zh_cn = None
                effective = {
                    "text_en": text_en or post.text_en,
                    "text_zh_cn": text_zh_cn or post.text_zh_cn,
                    "commentary_en": commentary_en or post.commentary_en,
                    "commentary_zh_cn": commentary_zh_cn or post.commentary_zh_cn,
                    "lang_detected": lang_detected or post.lang_detected,
                }
                updates = {
                    field: value
                    for field, value in effective.items()
                    if _present_text(value) is not None
                }
                if updates:
                    Post.objects.filter(tweet_id=tid).update(**updates)
                if _legacy_translation_output_complete(
                    source_text=source_text,
                    **effective,
                ):
                    translation_succeeded.add(str(tid))
            counters["n_translated"] = len(translation_rows)
            counters["n_failed_translate"] = sum(
                1 for r in translation_rows if r.get("translation_failed")
            )

        translation_row_by_id = {
            str(row.get("tweet_id")): row for row in translation_rows
            if row.get("tweet_id")
        }
        literal_called_ids = {
            post_id for post_id, row in translation_row_by_id.items()
            if int(row.get("provider_calls") or 0) > 0
        }
        literal_progressed_ids = {
            post_id for post_id, row in translation_row_by_id.items()
            if int(row.get("new_chunks") or 0) > 0
            and len(str(translation_input_text.get(post_id) or "")) > LONG_POST_THRESHOLD
        } if self.cfg.llm.literal_translation_v2_enabled else set()
        newly_failed += _finish_enrichment_stage(
            post_ids=[str(tweet["tweet_id"]) for tweet in translation_tweets],
            run_id=run_id,
            stage="translation",
            succeeded_ids=translation_succeeded,
            error_code=(
                "translator_unavailable"
                if translation_tweets and translator_client is None
                else "translation_incomplete"
            ),
            cfg=enrichment_cfg,
            called_ids=(started_ids["translation"] if source_collection_job_id is None else
                        literal_called_ids if self.cfg.llm.literal_translation_v2_enabled else None),
            attempts_recorded=source_collection_job_id is None,
            progressed_ids=literal_progressed_ids,
            error_codes={
                post_id: _literal_translation_error_code(row)
                for post_id, row in translation_row_by_id.items()
            } if self.cfg.llm.literal_translation_v2_enabled else None,
            diagnostics={
                post_id: {
                    target: str(reason)[:128]
                    for target, reason in (row.get("failure_reasons") or {}).items()
                    if target in {"detection", "en", "zh-Hans", "ja", "post"}
                }
                for post_id, row in translation_row_by_id.items()
            } if self.cfg.llm.literal_translation_v2_enabled else None,
        )
        counters["n_enrichment_quarantined"] += newly_failed

        resolved_states = list(
            PostEnrichmentState.objects.select_related("post").filter(
                post_id__in=claimed_post_ids
            )
        )
        if self.cfg.llm.literal_translation_v2_enabled:
            from monitor.post_artifacts import literal_translation_artifact_complete

            output_complete = literal_translation_artifact_complete
        else:
            output_complete = post_persisted_output_complete
        current_cycle_id_set = set(claim_batch.current_cycle_post_ids)
        counters["enrichment_state_facts"] = [
            {
                "post_id": str(state.post_id),
                "lane": (
                    "current_cycle"
                    if str(state.post_id) in current_cycle_id_set
                    else "carryover"
                ),
                "translation_status": state.translation_status,
                "translation_requested": state.translation_requested,
                "classification_status": state.classification_status,
                "output_complete": output_complete(state.post),
            }
            for state in resolved_states
        ]
        for state in claimed_states:
            _release_enrichment_claim(state.pk, run_id=run_id)
        for fact in counters["enrichment_state_facts"]:
            outcome = enrichment_stage_outcome(
                translation_status=fact["translation_status"],
                translation_requested=fact["translation_requested"],
                classification_status=fact["classification_status"],
            )
            lane = fact["lane"]
            counters[f"n_enrichment_{outcome}"] += 1
            counters[f"n_enrichment_{outcome}_{lane}"] += 1
        counters["n_enrichment_quarantined"] = (
            claim_batch.quarantined + counters["n_enrichment_failed"]
        )
        if newly_failed:
            self._error_counts["enrichment_quarantined"] += newly_failed
            self._errors.append(f"post_fetch.enrichment_quarantined:{newly_failed}")
        return counters

    def _replay_targeted_extractions(
        self,
        *,
        post_ids: set[str],
        deadline: Any | None = None,
    ) -> dict[str, Any]:
        """Retry targeted work for explicit, already-classified saved posts."""

        result: dict[str, Any] = {
            "selected_posts": 0,
            "calls": 0,
            "records_written": 0,
            "evidence_written": 0,
            "organization_candidates_written": 0,
            "failed_roles": [],
            "deferred_roles": [],
        }
        if not post_ids or not self.cfg.targeted_extraction.enabled:
            return result

        from core.targeted_extraction import run_targeted_extractions

        calls_remaining = self.cfg.targeted_extraction.max_calls_per_cycle
        posts = (
            Post.objects.filter(
                pk__in=post_ids,
                enrichment_state__classification_status=PostEnrichmentState.Status.SUCCEEDED,
            )
            .order_by("tweet_id")
        )
        for post in posts:
            result["selected_posts"] += 1
            post_types = set(
                PostBrandSignal.objects.filter(post=post).values_list(
                    "post_type_id", flat=True
                )
            )
            targeted = run_targeted_extractions(
                post=post,
                post_types=post_types,
                config=self.cfg.targeted_extraction,
                calls=self._targeted_extraction_calls,
                max_calls=calls_remaining,
                deadline=deadline,
            )
            calls_remaining -= targeted.calls_made
            result["calls"] += targeted.calls_made
            result["records_written"] += targeted.records_written
            result["evidence_written"] += targeted.evidence_written
            result["organization_candidates_written"] += (
                targeted.organization_candidates_written
            )
            result["failed_roles"].extend(targeted.failed_roles)
            result["deferred_roles"].extend(targeted.deferred_roles)
        return result

    def _request_synthesis_prewarm(
        self, kept_posts: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Create bounded DB-only synthesis demand for newly persisted posts.

        The harvest process owns demand creation, while the synthesis worker
        owns provider calls. Keeping this boundary here means enabling
        prewarm can never make the harvester call the synthesis provider.
        """
        synthesis_cfg = self.cfg.synthesis
        cap = int(synthesis_cfg.prewarm_per_cycle)
        evidence: dict[str, Any] = {
            "enabled": bool(synthesis_cfg.prewarm_enabled),
            "configured_cap": cap,
            "candidate_count": 0,
            "selected_count": 0,
            "requested_count": 0,
            "failed_count": 0,
        }
        if not synthesis_cfg.prewarm_enabled or cap < 1:
            return evidence

        post_ids: list[str] = []
        seen: set[str] = set()
        for item in kept_posts:
            # Prewarm only posts created by this fetch. Existing rows may be
            # refreshed by a later call and should not consume the bounded
            # per-cycle synthesis demand budget.
            if not item.get("_db_inserted"):
                continue
            post_id = str(item.get("_persisted_post_id") or "")
            if post_id and post_id not in seen:
                post_ids.append(post_id)
                seen.add(post_id)

        evidence["candidate_count"] = len(post_ids)
        selected_ids = post_ids[:cap]
        evidence["selected_count"] = len(selected_ids)
        if not selected_ids:
            return evidence

        try:
            # This function writes PostSynthesisDemand rows only. Provider
            # execution remains exclusively in the synthesis worker.
            from monitor.post_synthesis import request_post_synthesis

            demands = request_post_synthesis(
                post_ids=selected_ids,
                reason="prewarm",
                config=synthesis_cfg,
            )
            evidence["requested_count"] = len(demands)
        except Exception as exc:
            # Demand creation must not abort or roll back the harvest cycle.
            logger.warning("synthesis prewarm demand creation failed: %s", exc)
            # The cycle summary is a bounded operational record.  Keep the
            # exception detail in server logs and expose only reliable counts
            # here; request_post_synthesis is atomic, so zero means none of
            # this selected batch was persisted.
            evidence["failed_count"] = 1
            self._error_counts["synthesis_prewarm_failed"] += 1
            self._errors.append("synthesis_prewarm_failed")
        return evidence

    def _replay_backlog(
        self,
        *,
        calls: list[PlannedCall],
        api: XClient,
        index: Any,
        search_terms: dict[str, str],
        kept_all: list[dict[str, Any]],
        run_id: str,
        deadline: Any,
        include_quarantined: bool = False,
        quarantined_only: bool = False,
        cycle_started_monotonic: float | None = None,
    ) -> list[dict[str, Any]]:
        """Replay a bounded number of oldest pending residual windows."""

        by_identity = {
            tuple(sorted(_cursor_key(call).items())): call for call in calls
        }
        reports: list[dict[str, Any]] = []
        cycle_started_monotonic = (
            self._monotonic()
            if cycle_started_monotonic is None
            else cycle_started_monotonic
        )
        scheduled = self.cycle_kind == "scheduled"
        request_envelope = (
            _search_request_envelope(api) if scheduled
            else legacy_request_envelope(getattr(api, "timeout_s", 60), getattr(api, "max_retries", 2))
        )
        tail = self._search_tail_seconds(api) if scheduled else 0.0
        routed = scheduled and bool(getattr(api, "routed_search", False))
        backlog_cfg = self.cfg.harvest.backlog
        # KTD9: replays run while the KTD6 tail allows, up to the configured
        # ceiling; each window is tried at most once per run.
        tried_window_ids: set[int] = set()
        # The raised ceiling is for the scheduled cron. Operator-run replays
        # (``backfill --quarantined``, on-demand key) keep their previous
        # per-invocation count, the model default.
        replay_limit = (
            backlog_cfg.replays_per_cycle if scheduled
            else min(backlog_cfg.replays_per_cycle, BacklogConfig().replays_per_cycle)
        )

        for _ in range(replay_limit):
            if not deadline.can_start(request_envelope + tail):
                reports.append({"status": "deadline_exhausted"})
                break
            # The claim must outlive the replay envelope plus the longest
            # route wait the deadline could still admit.
            expiry_seconds = max(int(request_envelope * 2), 60)
            if routed and callable(getattr(deadline, "remaining", None)):
                expiry_seconds = max(expiry_seconds, int(deadline.remaining() + request_envelope))
            claim = HarvestBacklogWindow.objects.claim_next(
                owner=f"cycle:{run_id}",
                run_id=run_id,
                claim_expires_at=datetime.now(timezone.utc)
                + timedelta(seconds=expiry_seconds),
                include_quarantined=include_quarantined,
                only_quarantined=quarantined_only,
                exclude_ids=tried_window_ids,
            )
            if claim is None:
                break
            tried_window_ids.add(claim.pk)
            exchanges_before = getattr(api, "exchanges_started", None)

            identity = {
                field: getattr(claim, field)
                for field in ("brand_id", "call_id", "call_kind", "bucket", "query_id")
            }
            call = by_identity.get(tuple(sorted(identity.items())))
            report: dict[str, Any] = {
                "window_id": claim.pk,
                "call_id": claim.call_id,
                "attempt": claim.attempts,
                "status": "error",
                "execution_kind": "backlog_replay",
                "replay": True,
                "request_started_at": self._wall_now().isoformat(),
            }
            replay_started = self._monotonic()
            try:
                if call is None:
                    report["status"] = return_claim(
                        claim.pk,
                        reason="planned_call_missing",
                        max_attempts=backlog_cfg.max_attempts,
                        max_age_hours=backlog_cfg.max_age_hours,
                    )
                    reports.append(report)
                    continue

                discovery_window = (
                    int(claim.remaining_since.timestamp()),
                    int(claim.remaining_until.timestamp()),
                )
                lineage = self._scheduled_lineage
                scope_id = None
                if lineage is not None:
                    scope_id = lineage.begin_call(
                        call, since_epoch=discovery_window[0], until_epoch=discovery_window[1],
                        replay_window_id=f"{claim.pk}:{claim.attempts}",
                    )
                    lineage.bind_api(api, scope_id)
                try:
                    with _query_history_suppressed(api):
                        items, outcome = self._fetch_tweets(call, api, window=discovery_window, deadline=deadline)
                finally:
                    if scope_id is not None:
                        lineage.unbind_api(api)
                # KTD9: an attempt is consumed only by a physical request.
                # Length-cap and credit-ceiling refusals are our own limits on
                # this window and keep their previous attempt accounting.
                sent = (
                    outcome in {"length_cap_exceeded", "daily_credit_ceiling"}
                    or not isinstance(exchanges_before, int)
                    or getattr(api, "exchanges_started", exchanges_before) > exchanges_before
                )
                report["request_sent"] = sent
                if scope_id is not None:
                    lineage.finish_call(
                        scope_id, post_ids=[], raw_count=len(items),
                        outcome=outcome, complete=False,
                    )
                self._record_discovery_run_safe(
                    call=call,
                    run_id=run_id,
                    window=discovery_window,
                    outcome=outcome,
                    items=items,
                    accepted_post_count=0,
                )
                replay_finished = self._monotonic()
                replay_page_receipts, first_page_received_at, first_page_mono = (
                    self._page_receipt_timing(items)
                )
                if replay_page_receipts:
                    report["page_receipts"] = replay_page_receipts
                    report["first_page_received_at"] = first_page_received_at
                    first_page_mono = first_page_mono or replay_finished
                    report["cycle_start_to_first_page_ms"] = max(
                        0, round((first_page_mono - cycle_started_monotonic) * 1000)
                    )
                else:
                    report["first_page_received_at"] = self._wall_now().isoformat()
                    report["cycle_start_to_first_page_ms"] = max(
                        0, round((replay_finished - cycle_started_monotonic) * 1000)
                    )
                persist_failed = 0
                kept: list[dict[str, Any]] = []
                if items:
                    self._posts_seen += len(items)
                    list_id = _resolve_x_monitor_list_id(self.cfg)
                    if call.call_id == "A" and list_id is not None:
                        observation = observe_call_a_authors(
                            list_id=int(list_id),
                            items=items,
                            run_id=run_id,
                        )
                        role_degraded = self._prepare_call_a_roles(
                            items, list_id=int(list_id)
                        )
                        report["membership_run_id"] = run_id
                        report["role_degraded"] = [
                            *observation.degraded,
                            *role_degraded,
                        ]
                    self._attribute_items(items, index, search_terms)
                    if self._mark_discovery_items(call, items):
                        kept = list(items)
                    else:
                        kept = [
                            item
                            for item in items
                            if not item.get("_unattributed")
                            or item.get("_call_a_staff_candidate")
                        ]
                    kept = [item for item in kept if not _excluded_by_call(item, call)]
                    (
                        kept,
                        inserted,
                        updated,
                        attributed,
                        persist_failed,
                        llm_drops,
                        relevancy_degraded,
                    ) = self._route_and_persist(call, kept)
                    self._posts_inserted += inserted
                    self._posts_updated += updated
                    self._posts_persist_failed += persist_failed
                    self._posts_attributed += attributed
                    self._record_latency_observations(kept)
                    report["n_inserted"] = inserted
                    report["n_updated"] = updated
                    report["n_persist_failed"] = persist_failed
                    existing_ids = {
                        str(item.get("id") or item.get("tweet_id") or "")
                        for item in kept_all
                    }
                    for item in kept:
                        tweet_id = str(item.get("id") or item.get("tweet_id") or "")
                        if tweet_id and tweet_id not in existing_ids:
                            kept_all.append(item)
                            existing_ids.add(tweet_id)
                    report.update(
                        n_results=len(items),
                        n_kept=len(kept),
                        n_inserted=inserted,
                        llm_drops=llm_drops,
                        relevancy_degraded=relevancy_degraded,
                    )
                    report["n_attributed"] = attributed
                    self._record_discovery_run_safe(
                        call=call,
                        run_id=run_id,
                        window=discovery_window,
                        outcome=outcome,
                        items=items,
                        accepted_post_count=len(kept),
                        exclusion_reasons={
                            "persistence_failed": persist_failed,
                        },
                    )

                if outcome in {
                    "error",
                    "length_cap_exceeded",
                    "daily_credit_ceiling",
                } or persist_failed:
                    report["status"] = return_claim(
                        claim.pk,
                        reason=(
                            "persist_incomplete" if persist_failed else outcome
                        ),
                        max_attempts=backlog_cfg.max_attempts,
                        max_age_hours=backlog_cfg.max_age_hours,
                        retry_at=self._wall_now() + timedelta(minutes=15),
                        refund_attempt=not sent,
                    )
                elif outcome == "ok":
                    if scope_id is not None:
                        lineage.finish_call(
                            scope_id,
                            post_ids=[item["_persisted_post_id"] for item in kept if "_persisted_post_id" in item],
                            raw_count=len(items), outcome=outcome, complete=True,
                        )
                    report["status"] = (
                        "completed" if finish_claim(claim.pk) else "ownership_changed"
                    )
                else:
                    epochs = [
                        epoch
                        for item in items
                        if (epoch := _item_created_epoch(item)) is not None
                    ]
                    narrowed_until = (
                        datetime.fromtimestamp(min(epochs) + 1, tz=timezone.utc)
                        if epochs
                        else None
                    )
                    narrowed = (
                        narrowed_until is not None
                        and claim.remaining_since < narrowed_until < claim.remaining_until
                    )
                    # KTD9: progress (a narrower window) and a replay that sent
                    # nothing do not count toward the attempt ceiling; the
                    # same +15 min delay as a failed replay keeps the window
                    # out of this cycle's loop.
                    report["status"] = return_claim(
                        claim.pk,
                        reason="replay_truncated",
                        max_attempts=backlog_cfg.max_attempts,
                        max_age_hours=backlog_cfg.max_age_hours,
                        remaining_until=narrowed_until,
                        retry_at=self._wall_now() + timedelta(minutes=15),
                        refund_attempt=narrowed or not sent,
                    )
            except Exception as exc:
                logger.warning("backlog replay failed for window=%s: %s", claim.pk, exc)
                report["status"] = return_claim(
                    claim.pk,
                    reason="replay_exception",
                    max_attempts=backlog_cfg.max_attempts,
                    max_age_hours=backlog_cfg.max_age_hours,
                )
                self._errors.append(f"backlog.{claim.call_id}: {exc}")
            report["wall_clock_ms"] = round((self._monotonic() - replay_started) * 1000)
            reports.append(report)
            if report.get("request_sent") is False:
                # KTD9: stop at the first replay that could not reach a
                # provider; later windows would fail the same way.
                break
        return reports

    def replay_backlog_only(self, *, include_quarantined: bool = False) -> dict[str, Any]:
        """Run explicit recovery without reading or advancing live cursors."""

        run_id = f"backlog-{uuid.uuid4().hex[:12]}"
        calls = self._plan_calls()
        enabled_models = _resolve_enabled_models(self.cfg, None)
        try:
            index = _build_brand_index(enabled_models)
        except Exception as exc:
            logger.exception("backlog replay attribution preflight failed")
            self._errors.append(f"attribution_preflight: {exc}")
            return {
                "run_id": run_id,
                "status": "aborted",
                "backlog_replays": [],
                "post_fetch": {},
                "errors": list(self._errors),
            }
        api = XClient.from_env(TwitterApiCredentialPurpose.ON_DEMAND)
        cached_search_terms = getattr(self, "_cached_brand_search_terms", None)
        search_terms = (
            cached_search_terms
            if cached_search_terms is not None
            else _load_brand_search_terms()
        )
        kept_all: list[dict[str, Any]] = []
        replay_started_monotonic = self._monotonic()
        deadline = self.cfg.harvest.start_deadline()

        if self._backfill_context is not None:
            deadline = self._backfill_context.budget
        reports = self._replay_backlog(
            calls=calls,
            api=api,
            index=index,
            search_terms=search_terms,
            kept_all=kept_all,
            run_id=run_id,
            deadline=deadline,
            include_quarantined=include_quarantined,
            quarantined_only=include_quarantined,
            cycle_started_monotonic=replay_started_monotonic,
        )
        post_fetch = self._run_post_fetch(
            kept_all,
            run_id=run_id,
            deadline=deadline,
        )
        return {
            "run_id": run_id,
            "status": "completed" if not self._errors else "degraded",
            "backlog_replays": reports,
            "post_fetch": post_fetch,
            "errors": list(self._errors),
        }

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    def run_backfill_enrichment(self) -> dict[str, Any]:
        """Retry the frozen recovered cohort without purchasing search again."""
        if self._backfill_context is None or self.cycle_kind != "backfill":
            raise ValueError("historical enrichment requires a backfill context")
        context = self._backfill_context
        started = self._monotonic()
        run_id = f"backfill-enrichment-{uuid.uuid4().hex[:12]}"
        cohort = list(context.enrichment_cohort_ids)
        counters = self._run_post_fetch(
            [], run_id=run_id, deadline=context.budget, post_ids=cohort,
        )
        return {
            "run_id": run_id, "status": "degraded" if self._errors else "completed",
            "phase": "enrichment", "cycle_kind": "backfill",
            "recovered_post_ids": list(context.post_ids),
            "enrichment_cohort_post_ids": cohort,
            "post_fetch": counters, "errors": list(self._errors),
            "wall_clock_sec": round(self._monotonic() - started, 3),
            "totals": {"n_inserted": 0, "n_calls_run": 0},
            "calls": [{
                "call_id": self._backfill_call_ids[0],
                "status": "enrichment_failed" if self._errors else "enrichment_pending",
            }],
        }

    def run(self) -> dict[str, Any]:
        """Execute one harvest cycle.

        Returns a run summary dict (compatible with LATEST.json shape).
        """
        cycle_started_wall = self._collection_window_end or self._wall_now()
        self._optional_calls_remaining = self.cfg.targeted_extraction.max_calls_per_cycle
        cycle_started_at = cycle_started_wall.isoformat(timespec="seconds")
        t0 = self._cycle_started_monotonic if self._cycle_started_monotonic is not None else self._monotonic()
        run_id = (
            f"{cycle_started_at.replace(':', '').replace('+', '_').replace('-', '')}"
            f"-{uuid.uuid4().hex[:8]}"
        )
        started_at = cycle_started_at
        # Queue at the original cycle start; slow collection must not consume
        # Chatter's first-text deadline. Dispatch owns configuration/broker isolation.
        from monitor.editorial.dispatch import dispatch_chatter_cycle
        dispatch_chatter_cycle(run_id, cycle_started_wall, kind=self.cycle_kind, dry_run=self.dry_run)
        deadline = self.cfg.harvest.start_deadline()
        if self._cycle_started_monotonic is not None:
            deadline = self.cfg.harvest.start_deadline(monotonic=lambda: t0)
        if self._backfill_context is not None:
            deadline = self._backfill_context.budget

        summary: dict[str, Any] = {
            "run_id": run_id,
            "started_at": started_at,
            "finished_at": None,
            "status": "running",
            "cycle_kind": self.cycle_kind,
            "dry_run": self.dry_run,
            "degraded": {},
            "planned_calls": [],
            "calls": [],
            "backlog_replays": [],
            "latency": {"cycle_started_at": cycle_started_at},
            "totals": {
                "n_calls_planned": 0,
                "n_calls_run": 0,
                "n_results": 0,
                "n_inserted": 0,
                "n_updated": 0,
                "n_persist_failed": 0,
                "n_attributed": 0,
                "n_classifications_written": 0,
            },
            "errors": [],
        }

        # ---- Step 1: Plan calls ----
        try:
            calls = self._plan_calls()
        except Exception as exc:
            logger.exception("CycleRunner.run: plan_calls failed: %s", exc)
            summary["status"] = "aborted"
            summary["degraded"]["plan"] = str(exc)
            return self._finish_summary(summary, started_monotonic=t0)

        if not calls and self._errors:
            summary["status"] = "aborted"
            summary["degraded"]["plan"] = "Call planning failed; see errors."
            return self._finish_summary(summary, started_monotonic=t0)

        # Backfill batching: narrow to the requested call IDs.
        if self._backfill_call_ids:
            requested = set(self._backfill_call_ids)
            calls = [c for c in calls if c.call_id in requested]
            if not calls:
                summary["status"] = "completed"
                summary["degraded"]["backfill"] = (
                    "No matching calls in requested batch — may already be done."
                )
                return self._finish_summary(summary, started_monotonic=t0)

        # The bounded/backfill selector is part of planning. Report the calls
        # this run is actually allowed to execute, rather than the wider
        # candidate plan that existed before narrowing.
        summary["totals"]["n_calls_planned"] = len(calls)

        if not calls:
            summary["status"] = "degraded"
            summary["degraded"]["no_calls"] = (
                "No calls planned — check X_MONITOR_LIST_ID in settings"
            )
            return self._finish_summary(summary, started_monotonic=t0)

        # Record planned metadata separately. ``calls`` is reserved for one
        # row per executed live call; conflating these two lists previously
        # made cost reports double-count planned rows.
        for call in calls:
            summary["planned_calls"].append({
                "call_id": call.call_id,
                "call_kind": call.call_kind,
                "brand_id": call.brand_id,
                "bucket": call.bucket,
                "query_length": call.query_length,
            })

        # ---- Dry-run: stop here ----
        if self.dry_run:
            summary["status"] = "completed"
            logger.info(
                "CycleRunner.run (dry-run): %d calls planned",
                len(calls),
            )
            return self._finish_summary(summary, started_monotonic=t0)

        # ---- Live run: fetch + attribute + persist ----
        # Check skip_fetch flag
        skip_fetch = getattr(settings, "X_MONITOR_CYCLE_SKIP_FETCH", False)

        if skip_fetch:
            logger.info("CycleRunner.run: --skip-fetch active; plan only.")
            summary["status"] = "completed"
            return self._finish_summary(summary, started_monotonic=t0)

        # Build the attribution index before constructing the provider client.
        # Missing policy/DB coverage must stop the cycle before any provider
        # work can begin.
        brand_filter_str = getattr(settings, "X_MONITOR_CYCLE_BRAND_FILTER", None)
        brand_filter: list[str] | None = None
        if brand_filter_str and isinstance(brand_filter_str, str):
            brand_filter = [
                b.strip() for b in brand_filter_str.split(",") if b.strip()
            ]
        enabled_models = _resolve_enabled_models(self.cfg, brand_filter)
        cached_index = getattr(self, "_cached_brand_index", None)
        if cached_index is not None:
            index = cached_index
        else:
            try:
                index = _build_brand_index(enabled_models)
            except Exception as exc:
                logger.exception("CycleRunner.run: attribution preflight failed")
                summary["status"] = "aborted"
                summary["degraded"]["attribution_preflight"] = str(exc)
                return self._finish_summary(summary, started_monotonic=t0)

        # Build TwitterAPI client from environment only after attribution
        # policy and database coverage have passed preflight.
        try:
            api = XClient.from_env(self.twitterapi_credential_purpose)
        except RuntimeError as exc:
            logger.error("CycleRunner.run: cannot create API client: %s", exc)
            summary["status"] = "aborted"
            summary["degraded"]["api_client"] = str(exc)
            return self._finish_summary(summary, started_monotonic=t0)

        if self.cycle_kind == "scheduled":
            from core.x_cycle_lineage import ScheduledCycleLineage

            # The separately reserved rare-type lane has its own durable
            # search run and hit records; this job owns the regular A/B/C calls.
            lineage_calls = [
                call for call in calls if call.call_id not in PAID_DISCOVERY_CALL_IDS
            ]
            limits = {
                "requests": sum(
                    min(call.max_pages or self.cfg.search.max_pages,
                        self.cfg.search.max_pages)
                    * (int(getattr(api, "max_retries", 2)) + 1)
                    for call in lineage_calls
                ),
                "bytes": 32 * 1024 * 1024,
                "seconds": self.cfg.harvest.run_deadline_seconds,
                "items": sum(
                    min(call.max_results or self.cfg.search.max_results,
                        self.cfg.search.max_results)
                    for call in lineage_calls
                ),
            }
            if lineage_calls:
                try:
                    self._scheduled_lineage = ScheduledCycleLineage.start(
                        lineage_calls, limits=limits, invocation_id=run_id,
                    )
                except Exception as exc:
                    logger.exception("scheduled collection lineage could not start")
                    summary["status"] = "aborted"
                    summary["degraded"]["scheduled_lineage"] = type(exc).__name__
                    self._errors.append(f"scheduled_lineage_start:{type(exc).__name__}")
                    return self._finish_summary(summary, started_monotonic=t0)

        if self._backfill_context is not None:
            context = self._backfill_context
            api.timeout_s = context.api_timeout_seconds
            api.max_retries = 0
            api.before_request = context.budget.claim_api_request
            api.after_response = context.budget.record_api_response

        cached_search_terms = getattr(self, "_cached_brand_search_terms", None)
        search_terms = (
            cached_search_terms
            if cached_search_terms is not None
            else _load_brand_search_terms()
        )
        list_id = _resolve_x_monitor_list_id(self.cfg)

        kept_all: list[dict[str, Any]] = []
        first_page_max_ms = 0
        last_paid_discovery_call_id = next(
            (call.call_id for call in reversed(calls) if call.call_id in PAID_DISCOVERY_CALL_IDS), None
        )

        ordinary_call_ids = [
            call.call_id for call in calls if call.call_id not in PAID_DISCOVERY_CALL_IDS
        ]
        for call in calls:
            if call.call_id not in PAID_DISCOVERY_CALL_IDS:
                ordinary_call_ids.remove(call.call_id)
                self._unsent_calls_after = len(ordinary_call_ids)
            call_t0 = self._monotonic()
            request_started_at = self._wall_now().isoformat()
            call_entry: dict[str, Any] = {
                "call_id": call.call_id,
                "call_kind": call.call_kind,
                "brand_id": call.brand_id,
                "bucket": call.bucket,
                "query_length": call.query_length,
                "status": "error",
                "execution_kind": "live",
                "replay": False,
                "n_results": 0,
                "n_kept": 0,
                "n_inserted": 0,
                "n_updated": 0,
                "n_persist_failed": 0,
                "request_started_at": request_started_at,
            }
            if call.discovery_lane is not None:
                call_entry["discovery"] = {
                    "lane": call.discovery_lane,
                    "query_family": call.query_family,
                    "language": call.language,
                    "query_pack_version": call.query_pack_version,
                    "max_results": call.max_results,
                    "max_pages": call.max_pages,
                    "daily_credit_ceiling": call.daily_credit_ceiling,
                }

            if call.call_id in PAID_DISCOVERY_CALL_IDS and self._backfill_context is None:
                rare_result = self._run_rare_type_search(
                    call, api, now=self._collection_window_end or self._wall_now()
                )
                call_entry.update(rare_result)
                call_entry["n_results"] = rare_result.get("raw_count", 0)
                call_entry["fetch_n"] = rare_result.get("raw_count", 0)
                call_entry["cursor_advanced"] = False
                call_entry["wall_clock_ms"] = round(
                    (self._monotonic() - call_t0) * 1000
                )
                summary["calls"].append(call_entry)
                summary["totals"]["n_calls_run"] += int(
                    rare_result.get("provider_called", False)
                )
                summary["totals"]["n_results"] += rare_result.get("raw_count", 0)
                self._posts_seen += rare_result.get("raw_count", 0)
                if call.call_id != last_paid_discovery_call_id:
                    continue
                summary["rare_type_ingestion"] = self._drain_rare_type_hits(
                    run_id=run_id,
                    index=index,
                    search_terms=search_terms,
                    fresh_since=cycle_started_wall,
                    fetched_since=(
                        cycle_started_wall
                        if "staging" in os.environ.get("RENDER_SERVICE_NAME", "").lower()
                        else None
                    ),
                    deadline=deadline,
                )
                continue

            # Resolve this call's time window from its cursor (or the
            # operator-supplied override) BEFORE fetching, so the value we
            # later store is exactly the upper bound we queried.
            call_now = self._wall_now()
            since_epoch, until_epoch, cursor_owned = self._resolve_window(
                call, now=call_now
            )
            call_entry["window_since"] = since_epoch
            call_entry["window_until"] = until_epoch
            if cursor_owned and self.cycle_kind == "scheduled" and self._backfill_context is None:
                self._record_clamped_span(call, now=self._collection_window_end or call_now)
            else:
                self._last_window_clamp = None

            # Fetch
            route_wait_before = getattr(api, "route_wait_seconds", None)
            lineage_scope_id = None
            if self._scheduled_lineage is not None:
                lineage_scope_id = self._scheduled_lineage.begin_call(
                    call, since_epoch=since_epoch, until_epoch=until_epoch,
                )
                self._scheduled_lineage.bind_api(api, lineage_scope_id)
            try:
                items, outcome = self._fetch_tweets(
                    call,
                    api,
                    window=(since_epoch, until_epoch),
                    # Scheduled A/B/C searches drain provider cursors through the
                    # shared page iterator before enrichment. Backlog is recovery
                    # for actual interruptions, not the normal continuation path.
                    deadline=(deadline if self._backfill_context is not None
                              or self.cycle_kind == "scheduled" else None),
                )
            finally:
                if lineage_scope_id is not None:
                    self._scheduled_lineage.unbind_api(api)
            if isinstance(route_wait_before, (int, float)):
                call_entry["route_wait_ms"] = round(
                    (float(getattr(api, "route_wait_seconds", 0.0)) - route_wait_before) * 1000
                )
            if self._backfill_context is not None:
                call_entry["backfill_progress"] = dict(self._backfill_fetch_receipt)
            discovery_window = (since_epoch, until_epoch)
            self._record_discovery_run_safe(
                call=call,
                run_id=run_id,
                window=discovery_window,
                outcome=outcome,
                items=items,
                accepted_post_count=0,
            )
            fetch_finished_mono = self._monotonic()
            fetch_finished_wall = self._wall_now()
            page_receipts, first_page_received_at, first_page_mono = (
                self._page_receipt_timing(items)
            )
            if page_receipts:
                call_entry["page_receipts"] = page_receipts
                first_page_mono = first_page_mono or fetch_finished_mono
            else:
                # Empty responses have no tweet carrying the receipt clock;
                # the response return is the server-owned page receipt.
                first_page_received_at = fetch_finished_wall.isoformat()
                first_page_mono = fetch_finished_mono
                call_entry["page_receipts"] = [
                    {"page_number": 1, "received_at": first_page_received_at}
                ]
            call_entry["first_page_received_at"] = first_page_received_at
            call_entry["cycle_start_to_first_page_ms"] = max(
                0, round((first_page_mono - t0) * 1000)
            )
            first_page_max_ms = max(
                first_page_max_ms, call_entry["cycle_start_to_first_page_ms"]
            )
            if call.call_id == "A" and list_id is not None and items and self._backfill_context is None:
                observation = observe_call_a_authors(
                    list_id=int(list_id),
                    items=items,
                    run_id=run_id,
                )
                call_entry["list_membership_observation"] = {
                    "status": observation.status,
                    "observed": observation.observed,
                    "degraded": list(observation.degraded),
                }
                if observation.degraded:
                    summary["degraded"]["list_membership_observation"] = list(
                        observation.degraded
                    )
                role_degraded = self._prepare_call_a_roles(
                    items, list_id=int(list_id)
                )
                if role_degraded:
                    call_entry["author_role_degraded"] = role_degraded
                    summary["degraded"]["call_a_author_roles"] = role_degraded
            elif call.call_id == "A" and list_id is not None and items:
                self._prepare_call_a_roles(items, list_id=int(list_id))
            # Hard failures: no items to keep, hold cursor, move on.
            # "truncated" is NOT a hard failure -- items were retrieved and
            # must be persisted; only the cursor advance is withheld so the
            # remainder of the window is re-swept next cycle.
            if outcome in (
                "error",
                "length_cap_exceeded",
                "daily_credit_ceiling",
            ):
                if lineage_scope_id is not None:
                    self._scheduled_lineage.finish_call(
                        lineage_scope_id, post_ids=[], raw_count=len(items),
                        outcome=outcome, complete=False,
                    )
                logger.warning(
                    "run: call_id=%s outcome=%s -- holding cursor, no persist",
                    call.call_id,
                    outcome,
                )
                cursor_advanced = False
                if outcome == "error" and cursor_owned and self.cycle_kind == "scheduled":
                    # Give this exact failed window a durable replay record.
                    # KTD8: once the backlog accepts it, the backlog row owns
                    # the interval and the cursor advances (the same hand-off
                    # truncated calls use). A refused transfer holds the cursor,
                    # and the next cycle records the clamped span instead.
                    transfer = transfer_truncated_coverage(
                        call_identity=_cursor_key(call),
                        original_since=since_epoch,
                        original_until=until_epoch,
                        oldest_seen_at=None,
                        reason_code="search_failed",
                        pending_limit=self.cfg.harvest.backlog.pending_per_call,
                        quarantined_limit=self.cfg.harvest.backlog.quarantined_per_call,
                        advance_cursor=True,
                        retry_at=call_now + timedelta(minutes=15),
                    )
                    self._note_transfer(transfer)
                    cursor_advanced = transfer.cursor_advanced
                    call_entry["coverage_transfer"] = transfer.outcome
                    call_entry["backlog_window_id"] = transfer.backlog_window_id
                    if transfer.outcome != "transferred":
                        self._errors.append(f"coverage.{call.call_id}: {transfer.outcome}")
                call_entry["status"] = outcome
                call_entry["cursor_advanced"] = cursor_advanced
                call_entry["fetch_n"] = call_entry.get("n_results", 0)
                call_entry["wall_clock_ms"] = round((self._monotonic() - call_t0) * 1000)
                summary["calls"].append(call_entry)
                summary["totals"]["n_calls_run"] += 1
                continue

            if not items:
                if lineage_scope_id is not None:
                    self._scheduled_lineage.finish_call(
                        lineage_scope_id, post_ids=[], raw_count=0,
                        outcome=outcome, complete=outcome == "ok",
                    )
                if outcome == "ok":
                    # Empty but successful sweep: advance (KTD5), else a quiet
                    # brand would re-request the same window forever.
                    if cursor_owned:
                        call_entry["cursor_advanced"] = _advance_cursor(
                            call,
                            upper_bound=datetime.fromtimestamp(
                                until_epoch, tz=timezone.utc
                            ),
                        )
                        if not call_entry["cursor_advanced"]:
                            self._errors.append(
                                f"cursor.{call.call_id}: successful empty sweep "
                                "could not advance"
                            )
                            call_entry["status"] = "cursor_write_failed"
                        else:
                            call_entry["status"] = "no_results"
                    else:
                        call_entry["cursor_advanced"] = False
                        call_entry["status"] = "no_results"
                else:
                    if cursor_owned:
                        transfer = transfer_truncated_coverage(
                            call_identity=_cursor_key(call),
                            original_since=since_epoch,
                            original_until=until_epoch,
                            oldest_seen_at=None,
                            reason_code="truncated_without_parseable_oldest",
                            pending_limit=self.cfg.harvest.backlog.pending_per_call,
                            quarantined_limit=(
                                self.cfg.harvest.backlog.quarantined_per_call
                            ),
                        )
                        self._note_transfer(transfer)
                        call_entry["coverage_transfer"] = transfer.outcome
                        call_entry["cursor_advanced"] = transfer.cursor_advanced
                        call_entry["backlog_window_id"] = transfer.backlog_window_id
                        call_entry["status"] = (
                            "truncated_replay_queued"
                            if transfer.outcome == "transferred"
                            else transfer.outcome
                        )
                        if not transfer.cursor_advanced:
                            self._errors.append(
                                f"coverage.{call.call_id}: {transfer.outcome}"
                            )
                    else:
                        call_entry["status"] = "truncated"
                        call_entry["cursor_advanced"] = False
                call_entry["fetch_n"] = call_entry.get("n_results", 0)
                call_entry["wall_clock_ms"] = round((self._monotonic() - call_t0) * 1000)
                summary["calls"].append(call_entry)
                summary["totals"]["n_calls_run"] += 1
                continue

            call_entry["n_results"] = len(items)
            self._posts_seen += len(items)

            # Attribute
            self._attribute_items(items, index, search_terms)

            # Staff-only Call A candidates may have no body keyword yet; keep
            # them until the bounded relevance decision can seed author brands.
            if self._mark_discovery_items(call, items):
                kept = list(items)
            else:
                kept = [
                    it
                    for it in items
                    if not it.get("_unattributed")
                    or it.get("_call_a_staff_candidate")
                ]
            self._posts_attributed += len(kept)
            call_entry["n_kept"] = len(kept)
            kept_identities = {id(item) for item in kept}
            self._record_backfill_exclusions(
                [item for item in items if id(item) not in kept_identities], "unmatched_attribution",
            )

            # Preserve flat historical filters and scope packed filters to their
            # brands, so an unrelated brand is not lost in a combined query.
            excluded = [it for it in kept if _excluded_by_call(it, call)]
            ni_drop_count = len(excluded)
            if excluded:
                self._record_backfill_exclusions(excluded, "not_include")
                excluded_ids = {id(it) for it in excluded}
                kept = [it for it in kept if id(it) not in excluded_ids]
            call_entry["not_include_drops"] = ni_drop_count
            self._posts_attributed -= ni_drop_count  # adjust attributed count

            (
                kept,
                n_inserted,
                n_updated,
                _n_attributed,
                n_persist_failed,
                llm_drop_count,
                relevancy_degraded,
            ) = self._persist_call_page(call, kept)
            call_entry["llm_drops"] = llm_drop_count
            if relevancy_degraded:
                call_entry["relevancy_degraded"] = relevancy_degraded
                summary["degraded"].setdefault("relevancy", []).extend(
                    relevancy_degraded
                )
            self._posts_attributed -= llm_drop_count
            # Re-derive n_kept after both gates
            call_entry["n_kept"] = len(kept)
            # Update U7 keep_rate with post-gate counts
            nr = call_entry.get("n_results", 0)
            call_entry["keep_rate"] = round(len(kept) / nr, 4) if nr > 0 else 0.0

            self._posts_inserted += n_inserted
            self._posts_updated += n_updated
            self._posts_persist_failed += n_persist_failed
            self._record_latency_observations(kept)
            call_entry["n_inserted"] = n_inserted
            call_entry["n_updated"] = n_updated
            call_entry["n_persist_failed"] = n_persist_failed
            call_entry["n_attributed"] = _n_attributed
            if lineage_scope_id is not None:
                self._scheduled_lineage.finish_call(
                    lineage_scope_id,
                    post_ids=[
                        item["_persisted_post_id"] for item in kept
                        if item.get("_persisted_post_id")
                    ],
                    page_by_post={
                        str(item["_persisted_post_id"]): int(item.get("_api_page_number") or 1)
                        for item in kept if item.get("_persisted_post_id")
                    },
                    raw_count=len(items), outcome=outcome,
                    complete=outcome == "ok" and n_persist_failed == 0,
                )
            self._record_discovery_run_safe(
                call=call,
                run_id=run_id,
                window=discovery_window,
                outcome=outcome,
                items=items,
                accepted_post_count=len(kept),
                exclusion_reasons={
                    "not_include": ni_drop_count,
                    "persistence_failed": n_persist_failed,
                },
            )

            # Accumulate for post-fetch
            seen_ids: set[str] = {
                str(k.get("id") or k.get("tweet_id") or "")
                for k in kept_all
            }
            for k in kept:
                tid = str(k.get("id") or k.get("tweet_id") or "")
                if tid and tid not in seen_ids:
                    kept_all.append(k)
                    seen_ids.add(tid)

            if n_persist_failed:
                call_entry["status"] = "persist_incomplete"
                call_entry["cursor_advanced"] = False
                logger.warning(
                    "run: holding cursor for call_id=%s -- %d of %d items "
                    "failed to persist; the window will be re-swept",
                    call.call_id,
                    n_persist_failed,
                    len(kept),
                )
            elif outcome == "truncated":
                if cursor_owned:
                    epochs = [
                        epoch
                        for item in items
                        if (epoch := _item_created_epoch(item)) is not None
                    ]
                    oldest_seen_at = (
                        datetime.fromtimestamp(min(epochs), tz=timezone.utc)
                        if epochs
                        else None
                    )
                    transfer = transfer_truncated_coverage(
                        call_identity=_cursor_key(call),
                        original_since=since_epoch,
                        original_until=until_epoch,
                        oldest_seen_at=oldest_seen_at,
                        reason_code=(
                            "page_cap" if epochs else "invalid_oldest_created_at"
                        ),
                        pending_limit=self.cfg.harvest.backlog.pending_per_call,
                        quarantined_limit=(
                            self.cfg.harvest.backlog.quarantined_per_call
                        ),
                    )
                    self._note_transfer(transfer)
                    call_entry["coverage_transfer"] = transfer.outcome
                    call_entry["cursor_advanced"] = transfer.cursor_advanced
                    call_entry["backlog_window_id"] = transfer.backlog_window_id
                    call_entry["status"] = (
                        "truncated_replay_queued"
                        if transfer.outcome == "transferred"
                        else transfer.outcome
                    )
                    if not transfer.cursor_advanced:
                        self._errors.append(
                            f"coverage.{call.call_id}: {transfer.outcome}"
                        )
                else:
                    call_entry["status"] = "truncated"
                    call_entry["cursor_advanced"] = False
            else:
                call_entry["status"] = "completed"
                # Advance only when fetch AND attribute AND persist all
                # succeeded AND the window was fully drained.
                if cursor_owned:
                    call_entry["cursor_advanced"] = _advance_cursor(
                        call,
                        upper_bound=datetime.fromtimestamp(
                            until_epoch, tz=timezone.utc
                        ),
                    )
                    if not call_entry["cursor_advanced"]:
                        call_entry["status"] = "cursor_write_failed"
                        self._errors.append(
                            f"cursor.{call.call_id}: completed sweep could not advance"
                        )
            call_entry["wall_clock_sec"] = round(self._monotonic() - call_t0, 3)
            call_entry["wall_clock_ms"] = round(call_entry["wall_clock_sec"] * 1000)

            call_entry["fetch_n"] = call_entry.get("n_results", 0)
            nr = call_entry["fetch_n"]
            nk = call_entry.get("n_kept", 0)
            call_entry["keep_rate"] = round(nk / nr, 4) if nr > 0 else 0.0

            summary["calls"].append(call_entry)
            summary["totals"]["n_calls_run"] += 1

            # U7 cycle-level anomaly aggregates: min/mean keep_rate
            # across calls, plus max keep_rate (a spike here means a
            # single call is much looser than the rest — investigate).
            tr = summary["totals"]
            rates = [c.get("keep_rate", 0.0) for c in summary["calls"]]
            tr["keep_rate_min"] = round(min(rates), 4) if rates else 0.0
            tr["keep_rate_mean"] = round(sum(rates) / len(rates), 4) if rates else 0.0
            tr["keep_rate_max"] = round(max(rates), 4) if rates else 0.0

        self._unsent_calls_after = 0
        summary["tip_sweep_wall_clock_sec"] = round(self._monotonic() - t0, 3)
        # Deliberate route waits (KTD1) count toward first-page latency, so a
        # degraded provider can raise tip_sweep_first_page_timeout; the flag's
        # meaning is unchanged.
        tip_sweep_target_ms = int(self.cfg.harvest.tip_sweep_target_seconds * 1000)
        summary["tip_sweep_within_target"] = (
            first_page_max_ms <= tip_sweep_target_ms
        )
        summary["latency"]["tip_sweep_wall_clock_ms"] = round(
            summary["tip_sweep_wall_clock_sec"] * 1000
        )
        summary["latency"]["tip_sweep_first_page_max_ms"] = max(
            first_page_max_ms, 0
        )
        summary["latency"]["tip_sweep_target_ms"] = tip_sweep_target_ms
        summary["latency"]["tip_sweep_within_target"] = bool(
            summary["tip_sweep_within_target"]
        )
        if not summary["tip_sweep_within_target"]:
            summary["degraded"]["tip_sweep_first_page_timeout"] = 1
            self._errors.append("tip_sweep_first_page_timeout")

        # ---- Bounded post-fetch queue: immediately after all live tips ----
        if summary["status"] != "aborted":
            rare_fetched_since = (
                cycle_started_wall
                if "staging" in os.environ.get("RENDER_SERVICE_NAME", "").lower()
                else None
            )
            if "rare_type_ingestion" not in summary and self._backfill_context is None:
                summary["rare_type_ingestion"] = self._drain_rare_type_hits(
                    run_id=run_id,
                    index=index,
                    search_terms=search_terms,
                    fetched_since=rare_fetched_since,
                    fresh_since=cycle_started_wall,
                    deadline=deadline,
                )
            post_fetch_started = self._monotonic()
            # Include discovery's persisted identities in post-fetch reporting.
            # Preserve the independently configured synthesis-prewarm cohort.
            post_fetch_posts = list(kept_all)
            seen_post_ids = {
                str(item.get("_persisted_post_id")) for item in kept_all
                if item.get("_persisted_post_id")
            }
            for item in self._discovery_kept_posts:
                post_id = str(item["_persisted_post_id"])
                if post_id not in seen_post_ids:
                    post_fetch_posts.append(item)
                    seen_post_ids.add(post_id)
            recovery_ids = None
            enrichment_ids = None
            if self._backfill_context is not None:
                context = self._backfill_context
                recovery_ids = list(dict.fromkeys([
                    *context.post_ids,
                    *(str(item["_persisted_post_id"]) for item in kept_all
                      if item.get("_persisted_post_id")),
                ]))
                summary["recovered_post_ids"] = recovery_ids
                enrichment_ids = context.enrichment_cohort_ids or [
                    str(item["_persisted_post_id"]) for item in kept_all
                    if item.get("_db_inserted") and item.get("_persisted_post_id")
                ][:context.enrichment_limit]
                summary["enrichment_cohort_post_ids"] = enrichment_ids
            pf_counters = self._run_post_fetch(
                post_fetch_posts,
                run_id=run_id,
                deadline=deadline,
                prefer_created_before=(
                    None if self.cycle_kind == "backfill" else cycle_started_wall
                ),
                post_ids=enrichment_ids,
            )
            post_fetch_completed_at = self._wall_now().isoformat()
            pf_counters["completed_at"] = post_fetch_completed_at
            pf_counters["wall_clock_ms"] = round(
                (self._monotonic() - post_fetch_started) * 1000
            )
            summary["latency"]["post_fetch_completed_at"] = post_fetch_completed_at
            summary.setdefault("post_fetch", {}).update(pf_counters)
            product_cfg = self.cfg.discovery.rare_types
            if product_cfg.enabled and product_cfg.product_verification_enabled:
                is_staging = "staging" in os.environ.get(
                    "RENDER_SERVICE_NAME", ""
                ).lower()
                product_limit = (
                    product_cfg.product_verification_staging_requests
                    if is_staging
                    else product_cfg.product_verification_normal_requests
                )
                product_result = drain_pending_verifications(
                    max_requests=product_limit,
                    deadline=deadline,
                )
                summary["product_verification"] = {
                    "attempted": product_result.attempted,
                    "resolved": product_result.resolved,
                    "deferred": product_result.deferred,
                }
            if self.cfg.discovery.rare_types.enabled and self._backfill_context is None:
                summary["rare_type_ingestion"]["classified_reconciled"] = (
                    reconcile_classified_hits(
                        now=self._wall_now(),
                        limit=self.cfg.discovery.rare_types.jev.normal_decisions_per_cycle,
                        fetched_since=rare_fetched_since,
                    )
                )
            if pf_counters.get("n_translator_unavailable"):
                summary["degraded"]["translator_unavailable"] = True
            if pf_counters.get("n_classifier_unavailable"):
                summary["degraded"]["classifier_unavailable"] = True
            if pf_counters.get("n_enrichment_quarantined"):
                summary["degraded"]["enrichment_quarantined"] = int(
                    pf_counters["n_enrichment_quarantined"]
                )
            if pf_counters.get("flag_dead_letters"):
                summary["degraded"]["classifier_flag_dead_letters"] = list(
                    pf_counters["flag_dead_letters"]
                )
            if self._backfill_context is None:
                summary["synthesis_prewarm"] = self._request_synthesis_prewarm(kept_all)
            summary.setdefault("n_errors_by_type", {}).update(
                dict(self._error_counts)
            )

        if self.cycle_kind == "scheduled":
            if list_id is not None:
                reconciliation = run_due_reconciliation(
                    api=api,
                    cfg=self.cfg,
                    list_id=int(list_id),
                    deadline=deadline,
                    run_id=run_id,
                )
                summary["list_membership_reconciliation"] = {
                    "status": reconciliation.status,
                    "observed": reconciliation.observed,
                    "activated": reconciliation.activated,
                    "deactivated": reconciliation.deactivated,
                    "snapshot_id": reconciliation.snapshot_id,
                    "degraded": list(reconciliation.degraded),
                }
                if reconciliation.status in {"incomplete", "deferred"}:
                    summary["degraded"]["list_membership_reconciliation"] = list(
                        reconciliation.degraded
                    )
            summary["backlog_replays"] = self._replay_backlog(
                calls=calls,
                api=api,
                index=index,
                search_terms=search_terms,
                kept_all=kept_all,
                run_id=run_id,
                deadline=deadline,
                cycle_started_monotonic=t0,
            )

        # ---- One-shot metrics refresh (plan 2026-08-10-002) ----
        # Replaces continuous official/staff + daily QT recheck. Never
        # aborts the cycle — refresh failures are degraded stats.
        if summary["status"] != "aborted" and self.cycle_kind != "backfill":
            try:
                from monitor.metrics_refresh import run_metrics_refresh

                mr_out = run_metrics_refresh(api, self.cfg, deadline=deadline)
                summary.setdefault("metrics_refresh", {}).update(mr_out)
                if int(mr_out.get("n_refreshed") or 0):
                    logger.info(
                        "CycleRunner.run: metrics_refresh refreshed=%s due=%s",
                        mr_out.get("n_refreshed"),
                        mr_out.get("n_due"),
                    )
            except Exception as exc:
                logger.warning("metrics_refresh channel failed: %s", exc)
                summary.setdefault("metrics_refresh", {})["error"] = str(exc)

        if self.cycle_kind == "scheduled" and summary["status"] != "aborted":
            summary["official_company_discovery"] = self._run_official_company_discovery(
                run_id=run_id, deadline=deadline,
            )

        # ---- Finalize ----
        if self.cycle_kind == "scheduled" and "post_fetch" in summary:
            # Backlog replay can insert after the post-fetch snapshot.
            summary["post_fetch"]["inserted_post_ids"] = sorted(self._scheduled_inserted_post_ids)
        summary["totals"]["n_results"] = self._posts_seen
        summary["totals"]["n_backlog_capacity_refused"] = self._backlog_capacity_refused
        summary["totals"]["n_clamped_spans_queued"] = self._clamped_spans_queued
        summary["totals"]["n_clamped_spans_uncovered"] = self._clamped_spans_uncovered
        summary["totals"]["n_inserted"] = self._posts_inserted
        summary["totals"]["n_updated"] = self._posts_updated
        summary["totals"]["n_persist_failed"] = self._posts_persist_failed
        summary["totals"]["n_attributed"] = self._posts_attributed

        if any(
            call.get("call_id") in PAID_DISCOVERY_CALL_IDS for call in summary["calls"]
        ):
            try:
                summary["rare_types"] = build_rare_type_cycle_summary(summary)
            except DatabaseError as exc:
                summary["degraded"]["rare_type_telemetry"] = 1
                self._errors.append(
                    f"rare_types.telemetry_failed:{type(exc).__name__}"
                )

        summary = self._finish_summary(summary, started_monotonic=t0, api=api)

        logger.info(
            "CycleRunner.run: %d calls, %d posts seen, %d inserted, "
            "%d attributed in %.2fs",
            summary["totals"]["n_calls_run"],
            summary["totals"]["n_results"],
            summary["totals"]["n_inserted"],
            summary["totals"]["n_attributed"],
            summary["wall_clock_sec"],
        )
        return summary

    def _run_official_company_discovery(self, *, run_id, deadline):
        if (
            self.dry_run
            or self.cycle_kind != "scheduled"
            or not self.cfg.official_company.enabled
        ):
            return {"status": "disabled"}
        if deadline.remaining() < self.cfg.official_company.request_timeout_seconds + 2:
            return {"status": "deferred_deadline"}
        from core.official_company_discovery import (
            build_discovery_call,
            run_discovery_lane,
        )

        try:
            call = self._official_company_call or build_discovery_call(
                self.cfg.official_company
            )
            client = self._official_list_client
            if client is None and self.cfg.official_company.list_sync_enabled:
                from core.official_company_lists import build_owner_list_client

                client = build_owner_list_client(self.cfg.official_company)
            result = run_discovery_lane(
                cfg=self.cfg.official_company,
                run_id=run_id,
                deadline=deadline,
                call=call,
                client=client,
                allowance=self._optional_calls_remaining,
            )
            if "list_sync" in result:
                # The canonical harvest summary omits this optional lane.
                # Keep its bounded status/reason visible without provider payloads.
                from core.official_company_lists import LIST_DIAGNOSTIC_FIELDS

                list_status = result["list_sync"]
                logger.info("OFFICIAL_COMPANY_LIST_SYNC %s", json.dumps({
                    key: list_status[key]
                    for key in ("status", "claimed", "confirmed", "writes", *LIST_DIAGNOSTIC_FIELDS)
                    if key in list_status
                }, sort_keys=True))
            self._optional_calls_remaining -= result.get("attempted", 0)
            if call is None:
                result["status"] = "model_unavailable"
            return result
        except Exception as exc:  # noqa: BLE001 - optional lane never aborts essential harvest
            return {"status": "degraded", "error": type(exc).__name__}
