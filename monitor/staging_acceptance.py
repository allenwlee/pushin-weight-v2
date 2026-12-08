"""Fail-closed, cost-bounded staging harvest acceptance support.

This module is deliberately additive.  It derives a constrained Config for
the existing CycleRunner and temporarily wraps the Twitter client factory for
one synchronous management-command process.  Production run paths never call
this module.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from threading import Lock
from typing import Any
from unittest.mock import patch

from core.discovery import PAID_DISCOVERY_CALL_IDS, RARE_EXTRA_CALL_ID
from monitor.post_enrichment import (
    ENRICHMENT_COUNT_KEYS,
    enrichment_fact_terminal_complete,
    enrichment_stage_outcome,
)
from scripts.staging_refresh.policy import RefreshPolicy
from x_monitor.config import Config
from x_monitor.twitterapi_credentials import (
    TWITTERAPI_IO_ON_DEMAND_API_KEY_ENV,
    TwitterApiCredentialPurpose,
)

ACCEPTANCE_ENABLE_ENVIRONMENT = "X_MONITOR_STAGING_ACCEPTANCE_ENABLED"
ACCEPTANCE_SERVICE_ENVIRONMENT = "X_MONITOR_STAGING_ACCEPTANCE_SERVICE"
RARE_ASSESSMENT_PATH_ENVIRONMENT = (
    "X_MONITOR_STAGING_ACCEPTANCE_RARE_ASSESSMENT_PATH"
)
RARE_ASSESSMENT_DIGEST_ENVIRONMENT = (
    "X_MONITOR_STAGING_ACCEPTANCE_RARE_ASSESSMENT_DIGEST"
)
DEPLOYMENT_ENVIRONMENT = "X_MONITOR_DEPLOYMENT_ENVIRONMENT"
EXPECTED_DEPLOYMENT_ENVIRONMENT = "staging"
EXPECTED_SERVICE_NAME = "pushinweight-staging-harvest"

MAX_RESULTS = 5
MAX_PAGES = 1
MAX_PER_PAGE = 5
MAX_TRUNCATION_WALKS = 1
MAX_ENRICHMENT_CLAIMS = 5
MAX_CURRENT_CYCLE_ENRICHMENT_CLAIMS = 5
MAX_CARRYOVER_ENRICHMENT_CLAIMS = 0
MAX_RARE_TYPE_JEV_DECISIONS = 5
MAX_RARE_TYPE_HF_REQUESTS = 1
MAX_RARE_TYPE_RAW_RESULTS = 20
MAX_RARE_TYPE_SEARCH_CREDITS = 300

_SAFE_POST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_FACT_KEYS = {
    "post_id",
    "lane",
    "translation_status",
    "classification_status",
    "output_complete",
}


class StagingAcceptanceError(ValueError):
    """A secret-free refusal safe to display in command output."""


@dataclass(frozen=True, slots=True)
class StagingAcceptanceProfile:
    selected_call: str
    service: str
    environment: str
    database: str
    role: str
    rare_extra: bool = False

    def as_dict(self) -> dict[str, Any]:
        caps = {
            "selected_calls": 1,
            "search_requests": 1,
            "results": MAX_RESULTS,
            "pages": MAX_PAGES,
            "page_size": MAX_PER_PAGE,
            "truncation_walks": MAX_TRUNCATION_WALKS,
            "metrics_refresh": False,
            "enrichment_claims": MAX_ENRICHMENT_CLAIMS,
            "enrichment_current_cycle_claims": (
                MAX_CURRENT_CYCLE_ENRICHMENT_CLAIMS
            ),
            "enrichment_carryover_claims": MAX_CARRYOVER_ENRICHMENT_CLAIMS,
            "http_retries": 0,
        }
        if self.rare_extra:
            caps.update(
                jev_decisions=MAX_RARE_TYPE_JEV_DECISIONS,
                hf_requests=MAX_RARE_TYPE_HF_REQUESTS,
                raw_results=MAX_RARE_TYPE_RAW_RESULTS,
                search_credits=MAX_RARE_TYPE_SEARCH_CREDITS,
            )
        return {
            "service": self.service,
            "environment": self.environment,
            "database": self.database,
            "database_role": self.role,
            "selected_call": self.selected_call,
            "caps": caps,
        }


@dataclass(frozen=True, slots=True)
class PreparedStagingAcceptance:
    profile: StagingAcceptanceProfile
    config: Config


@dataclass(frozen=True, slots=True)
class StagingAcceptanceEvaluation:
    status: str
    reason_codes: tuple[str, ...]
    selected_call: dict[str, Any]
    post_evidence: tuple[dict[str, Any], ...] = ()


def _configured_call_ids(cfg: Config) -> frozenset[str]:
    return frozenset(
        {"A"}
        | {
            spec.call_id
            for spec in cfg.x_query_specs
            if isinstance(spec.call_id, str) and spec.call_id
        }
    )


def _require_provider_credential(
    *,
    label: str,
    base_url: str | None,
    environ: Mapping[str, str],
) -> None:
    normalized = (base_url or "").lower()
    if "minimax.io" in normalized:
        present = bool(environ.get("MINIMAX_API_TOKEN"))
    elif "deepinfra.com" in normalized:
        present = bool(environ.get("DEEPINFRA_API_KEY"))
    elif "deepseek.com" in normalized:
        present = bool(
            environ.get("DEEPSEEK_API_KEY") or environ.get("DEEPSEEK_API_TOKEN")
        )
    else:
        present = bool(environ.get("ANTHROPIC_API_KEY") or environ.get("ANTHROPIC_KEY"))
    if not present:
        raise StagingAcceptanceError(f"provider_credential_missing:{label}")


def _validate_options(options: Mapping[str, Any]) -> None:
    incompatible = (
        ("dry_run", bool(options.get("dry_run"))),
        ("async", bool(options.get("enqueue"))),
        ("skip_fetch", bool(options.get("skip_fetch"))),
        ("brands", options.get("brands") is not None),
        ("limit_per_call", options.get("limit_per_call") is not None),
        (
            "max_pages_per_call",
            options.get("max_pages_per_call") is not None,
        ),
    )
    for name, supplied in incompatible:
        if supplied:
            raise StagingAcceptanceError(f"incompatible_argument:{name}")


def _inspect_database(database, policy: RefreshPolicy) -> tuple[str, str]:
    if database.vendor != "postgresql":
        raise StagingAcceptanceError("database_engine_mismatch")

    target = policy.target
    settings_dict = database.settings_dict
    host = str(settings_dict.get("HOST") or "").lower().rstrip(".")
    if host in policy.production_deny.hosts:
        raise StagingAcceptanceError("database_is_production")
    if host != target.host:
        raise StagingAcceptanceError("database_host_mismatch")

    raw_port = settings_dict.get("PORT") or 5432
    try:
        port = int(raw_port)
    except (TypeError, ValueError) as exc:
        raise StagingAcceptanceError("database_port_mismatch") from exc
    if port != target.port:
        raise StagingAcceptanceError("database_port_mismatch")

    try:
        database.ensure_connection()
        with database.cursor() as cursor:
            cursor.execute("SELECT current_database(), current_user")
            row = cursor.fetchone()
    except Exception as exc:
        raise StagingAcceptanceError("database_identity_unavailable") from exc
    if not row or len(row) != 2:
        raise StagingAcceptanceError("database_identity_unavailable")

    database_name, role = (str(row[0]), str(row[1]))
    if database_name in policy.production_deny.databases:
        raise StagingAcceptanceError("database_is_production")
    if database_name != target.database:
        raise StagingAcceptanceError("database_name_mismatch")
    if role not in target.allowed_roles:
        raise StagingAcceptanceError("database_role_mismatch")
    if target.resource_id in policy.production_deny.resource_ids:
        raise StagingAcceptanceError("database_is_production")
    return database_name, role


def _bounded_config(cfg: Config, *, rare_extra: bool = False) -> Config:
    enrichment = cfg.harvest.enrichment.model_copy(
        update={
            "claim_per_cycle": MAX_ENRICHMENT_CLAIMS,
            "current_cycle_claim_per_cycle": (
                MAX_CURRENT_CYCLE_ENRICHMENT_CLAIMS
            ),
            "carryover_claim_per_cycle": MAX_CARRYOVER_ENRICHMENT_CLAIMS,
        }
    )
    harvest = cfg.harvest.model_copy(update={"enrichment": enrichment})
    rare_types = cfg.discovery.rare_types.model_copy(
        update={
            "jev": cfg.discovery.rare_types.jev.model_copy(
                update={
                    "staging_decisions_per_cycle": MAX_RARE_TYPE_JEV_DECISIONS
                }
            ),
            "product_verification_enabled": (
                True
                if rare_extra
                else cfg.discovery.rare_types.product_verification_enabled
            ),
            "product_verification_staging_requests": MAX_RARE_TYPE_HF_REQUESTS,
            "targeted_extraction_enabled": (
                True
                if rare_extra
                else cfg.discovery.rare_types.targeted_extraction_enabled
            ),
        }
    )
    discovery = cfg.discovery.model_copy(update={"rare_types": rare_types})
    targeted_extraction = cfg.targeted_extraction
    if rare_extra:
        targeted_extraction = targeted_extraction.model_copy(update={"enabled": True})
    return cfg.model_copy(
        update={
            "search": cfg.search.model_copy(
                update={
                    "max_results": MAX_RESULTS,
                    "max_pages": MAX_PAGES,
                    "max_per_page": MAX_PER_PAGE,
                }
            ),
            "cycle": cfg.cycle.model_copy(
                update={"max_truncation_walks": MAX_TRUNCATION_WALKS}
            ),
            "metrics_refresh": cfg.metrics_refresh.model_copy(
                update={"enabled": False}
            ),
            "harvest": harvest,
            "discovery": discovery,
            "targeted_extraction": targeted_extraction,
        }
    )


def _configure_rare_extra_assessment(
    cfg: Config, environ: Mapping[str, str]
) -> Config:
    """Apply the staging-only assessment pin without enabling normal cycles."""

    lane = cfg.discovery.rare_types
    assessment_path = environ.get(RARE_ASSESSMENT_PATH_ENVIRONMENT, "").strip()
    assessment_digest = environ.get(RARE_ASSESSMENT_DIGEST_ENVIRONMENT, "").strip()
    if bool(assessment_path) != bool(assessment_digest):
        raise StagingAcceptanceError("rare_extra_assessment_config_incomplete")
    if assessment_path:
        if lane.enabled and (
            lane.assessment_path != assessment_path
            or lane.assessment_digest != assessment_digest
        ):
            raise StagingAcceptanceError("rare_extra_assessment_mismatch")
        lane = lane.model_copy(
            update={
                "enabled": True,
                "assessment_path": assessment_path,
                "assessment_digest": assessment_digest,
                "targeted_extraction_enabled": True,
            }
        )
        cfg = cfg.model_copy(
            update={
                "discovery": cfg.discovery.model_copy(
                    update={"rare_types": lane}
                )
            }
        )
    return cfg


def _validate_rare_extra_config(cfg: Config, call_id: str = RARE_EXTRA_CALL_ID) -> None:
    """Require the canonical planner to accept the pinned assessment tuple."""

    if not cfg.discovery.rare_types.enabled:
        raise StagingAcceptanceError("call_id_not_configured")
    try:
        # This is the canonical, provider-free validation used by the shared
        # planner. Keeping it here prevents staging preflight and execution
        # from accepting different query/Jev/threshold fingerprints.
        from core.discovery import plan_rare_type_call, plan_special_event_calls

        if call_id == RARE_EXTRA_CALL_ID:
            planned = plan_rare_type_call(cfg)
        else:
            planned = next((call for call in plan_special_event_calls(cfg) if call.call_id == call_id), None)
    except (OSError, TypeError, ValueError) as exc:
        raise StagingAcceptanceError("rare_extra_assessment_mismatch") from exc
    if planned is None or planned.call_id != call_id:
        raise StagingAcceptanceError("rare_extra_assessment_mismatch")


def _safe_nonnegative_count(source: Mapping[str, Any], key: str) -> int:
    value = source.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise StagingAcceptanceError(f"invalid_enrichment_count:{key}")
    return value


def _safe_post_ids(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or len(value) > MAX_ENRICHMENT_CLAIMS:
        raise StagingAcceptanceError("invalid_enrichment_post_ids")
    result = tuple(str(post_id) for post_id in value)
    if len(set(result)) != len(result) or any(
        not _SAFE_POST_ID_RE.fullmatch(post_id) for post_id in result
    ):
        raise StagingAcceptanceError("invalid_enrichment_post_ids")
    return result


def _safe_enrichment_facts(value: Any) -> tuple[dict[str, Any], ...]:
    if not isinstance(value, (list, tuple)) or len(value) > MAX_ENRICHMENT_CLAIMS:
        raise StagingAcceptanceError("invalid_enrichment_facts")
    result: list[dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, Mapping) or set(raw) not in (
            _FACT_KEYS, _FACT_KEYS | {"translation_requested"}
        ):
            raise StagingAcceptanceError("invalid_enrichment_facts")
        post_id = str(raw.get("post_id") or "")
        lane = raw.get("lane")
        translation_status = raw.get("translation_status")
        classification_status = raw.get("classification_status")
        output_complete = raw.get("output_complete")
        if (
            not _SAFE_POST_ID_RE.fullmatch(post_id)
            or lane not in {"current_cycle", "carryover"}
            or not isinstance(output_complete, bool)
        ):
            raise StagingAcceptanceError("invalid_enrichment_facts")
        try:
            enrichment_stage_outcome(
                translation_status=translation_status,
                classification_status=classification_status,
                translation_requested=raw.get("translation_requested", True),
            )
        except ValueError as exc:
            raise StagingAcceptanceError("invalid_enrichment_facts") from exc
        result.append(
            {
                "post_id": post_id,
                "lane": lane,
                "translation_status": translation_status,
                "classification_status": classification_status,
                "output_complete": output_complete,
                **({"translation_requested": raw["translation_requested"]} if "translation_requested" in raw else {}),
            }
        )
    if len({fact["post_id"] for fact in result}) != len(result):
        raise StagingAcceptanceError("invalid_enrichment_facts")
    return tuple(sorted(result, key=lambda fact: fact["post_id"]))


def evaluate_staging_acceptance(
    prepared: PreparedStagingAcceptance,
    stats: Mapping[str, Any],
) -> StagingAcceptanceEvaluation:
    """Classify one bounded run from exact inserted and same-cycle facts."""

    selected_call = next(
        (
            dict(row)
            for row in stats.get("calls", [])
            if isinstance(row, Mapping)
            and row.get("call_id") == prepared.profile.selected_call
        ),
        {},
    )
    call_status = str(selected_call.get("status") or "missing")
    is_rare_extra = prepared.profile.selected_call in PAID_DISCOVERY_CALL_IDS
    if is_rare_extra:
        n_results = selected_call.get("normalized_count")
        totals = stats.get("totals")
        totals = totals if isinstance(totals, Mapping) else {}
        n_inserted = totals.get("n_inserted")
        n_updated = totals.get("n_updated")
        selected_call["n_results"] = n_results
        selected_call["n_inserted"] = n_inserted
        selected_call["n_updated"] = n_updated
        selected_call["coverage_complete"] = call_status in {"stored", "no_results"}
    else:
        n_results = selected_call.get("n_results")
        n_inserted = selected_call.get("n_inserted")
        n_updated = selected_call.get("n_updated")
    safe_truncated_transfer = (
        not is_rare_extra
        and call_status == "truncated_replay_queued"
        and selected_call.get("coverage_transfer") == "transferred"
        and selected_call.get("cursor_advanced") is True
        and isinstance(selected_call.get("backlog_window_id"), int)
        and not isinstance(selected_call.get("backlog_window_id"), bool)
        and selected_call["backlog_window_id"] > 0
    )
    # Discovery deliberately samples one page; acceptance proves processing of
    # that bounded sample, never complete search-window coverage or replay.
    discovery_bounds_valid = not is_rare_extra or (
        call_status in {"stored", "no_results", "truncated"}
        and selected_call.get("provider_called") is True
        and selected_call.get("cursor_advanced") is False
        and type(selected_call.get("run_id")) is int
        and selected_call["run_id"] > 0
        and type(selected_call.get("raw_count")) is int
        and 0 <= selected_call["raw_count"] <= MAX_RARE_TYPE_RAW_RESULTS
        and type(n_results) is int
        and 0 <= n_results <= selected_call["raw_count"]
        and type(selected_call.get("request_count")) is int
        and selected_call["request_count"] == 1
        and type(selected_call.get("reserved_credits")) is int
        and 0 < selected_call["reserved_credits"] <= MAX_RARE_TYPE_SEARCH_CREDITS
        and type(selected_call.get("estimated_credits")) is int
        and 0 < selected_call["estimated_credits"] <= selected_call["reserved_credits"]
        and selected_call.get("normalization_errors") == 0
        and totals.get("n_calls_run") == 1
        and len(stats.get("calls", [])) == 1
        and type(n_inserted) is int
        and type(n_updated) is int
        and n_inserted + n_updated <= n_results
    )
    if (
        stats.get("status") not in {"completed", "degraded"}
        or bool(stats.get("errors"))
        or not discovery_bounds_valid
        or (
            call_status
            not in (
                {"stored", "no_results"}
                if is_rare_extra
                else {"completed", "no_results"}
            )
            and not safe_truncated_transfer
            and not (
                is_rare_extra and call_status == "truncated" and discovery_bounds_valid
            )
        )
        or not isinstance(n_results, int)
        or isinstance(n_results, bool)
        or n_results < 0
        or n_results > MAX_RESULTS
        or not isinstance(n_inserted, int)
        or isinstance(n_inserted, bool)
        or n_inserted < 0
        or n_inserted > MAX_RESULTS
        or not isinstance(n_updated, int)
        or isinstance(n_updated, bool)
        or n_updated < 0
    ):
        return StagingAcceptanceEvaluation(
            status="failed",
            reason_codes=("pipeline_or_bound_failure",),
            selected_call=selected_call,
        )

    post_fetch = stats.get("post_fetch")
    if not isinstance(post_fetch, Mapping):
        return StagingAcceptanceEvaluation(
            status="failed",
            reason_codes=("invalid_enrichment_evidence",),
            selected_call=selected_call,
        )
    try:
        counts = {
            key: _safe_nonnegative_count(post_fetch, key)
            for key in ENRICHMENT_COUNT_KEYS
        }
        inserted_ids = _safe_post_ids(post_fetch.get("inserted_post_ids"))
        current_ids = _safe_post_ids(
            post_fetch.get("enrichment_current_cycle_post_ids")
        )
        carryover_ids = _safe_post_ids(
            post_fetch.get("enrichment_carryover_post_ids")
        )
        facts = _safe_enrichment_facts(post_fetch.get("enrichment_state_facts"))
    except StagingAcceptanceError:
        return StagingAcceptanceEvaluation(
            status="failed",
            reason_codes=("invalid_enrichment_evidence",),
            selected_call=selected_call,
        )

    if counts["n_enrichment_claimed_carryover"] or carryover_ids:
        return StagingAcceptanceEvaluation(
            status="failed",
            reason_codes=("carryover_claimed",),
            selected_call=selected_call,
            post_evidence=facts,
        )
    if (
        counts["n_enrichment_claimed"] > MAX_ENRICHMENT_CLAIMS
        or counts["n_enrichment_claimed_current_cycle"]
        > MAX_CURRENT_CYCLE_ENRICHMENT_CLAIMS
    ):
        return StagingAcceptanceEvaluation(
            status="failed",
            reason_codes=("enrichment_cap_exceeded",),
            selected_call=selected_call,
            post_evidence=facts,
        )

    fact_ids = {fact["post_id"] for fact in facts}
    claimed_ids = set(current_ids) | set(carryover_ids)
    derived = {
        f"n_enrichment_{outcome}_{lane}": sum(
            1
            for fact in facts
            if fact["lane"] == lane
            and enrichment_stage_outcome(
                translation_status=fact["translation_status"],
                classification_status=fact["classification_status"],
                translation_requested=fact.get("translation_requested", True),
            )
            == outcome
        )
        for lane in ("current_cycle", "carryover")
        for outcome in ("succeeded", "pending", "failed")
    }
    derived.update(
        {
            f"n_enrichment_{outcome}": sum(
                derived[f"n_enrichment_{outcome}_{lane}"]
                for lane in ("current_cycle", "carryover")
            )
            for outcome in ("succeeded", "pending", "failed")
        }
    )
    evidence_consistent = (
        not (set(current_ids) & set(carryover_ids))
        and fact_ids == claimed_ids
        and counts["n_enrichment_claimed"] == len(claimed_ids)
        and counts["n_enrichment_claimed_current_cycle"] == len(current_ids)
        and counts["n_enrichment_claimed_carryover"] == len(carryover_ids)
        and all(counts[key] == value for key, value in derived.items())
    )
    if not evidence_consistent:
        return StagingAcceptanceEvaluation(
            status="failed",
            reason_codes=("inconsistent_enrichment_evidence",),
            selected_call=selected_call,
            post_evidence=facts,
        )
    if n_results == 0:
        return StagingAcceptanceEvaluation(
            status="inconclusive",
            reason_codes=("no_results",),
            selected_call=selected_call,
            post_evidence=facts,
        )
    if n_inserted == 0:
        return StagingAcceptanceEvaluation(
            status="inconclusive",
            reason_codes=(("update_only",) if n_updated else ("no_inserted_posts",)),
            selected_call=selected_call,
            post_evidence=facts,
        )
    if len(inserted_ids) != n_inserted:
        return StagingAcceptanceEvaluation(
            status="failed",
            reason_codes=("inserted_identity_count_mismatch",),
            selected_call=selected_call,
            post_evidence=facts,
        )

    acceptance_ids = set(inserted_ids)
    if not acceptance_ids or set(current_ids) != acceptance_ids:
        return StagingAcceptanceEvaluation(
            status="inconclusive",
            reason_codes=("current_cycle_identity_mismatch",),
            selected_call=selected_call,
            post_evidence=facts,
        )
    accepted_facts = tuple(
        fact for fact in facts if fact["post_id"] in acceptance_ids
    )
    if any(
        enrichment_stage_outcome(
            translation_status=fact["translation_status"],
            classification_status=fact["classification_status"],
            translation_requested=fact.get("translation_requested", True),
        )
        == "failed"
        for fact in accepted_facts
    ):
        return StagingAcceptanceEvaluation(
            status="failed",
            reason_codes=("enrichment_failed",),
            selected_call=selected_call,
            post_evidence=facts,
        )
    if any(
        enrichment_stage_outcome(
            translation_status=fact["translation_status"],
            classification_status=fact["classification_status"],
            translation_requested=fact.get("translation_requested", True),
        )
        == "pending"
        for fact in accepted_facts
    ):
        return StagingAcceptanceEvaluation(
            status="inconclusive",
            reason_codes=("enrichment_pending",),
            selected_call=selected_call,
            post_evidence=facts,
        )
    if not all(enrichment_fact_terminal_complete(fact) for fact in accepted_facts):
        return StagingAcceptanceEvaluation(
            status="inconclusive",
            reason_codes=("output_incomplete",),
            selected_call=selected_call,
            post_evidence=facts,
        )
    return StagingAcceptanceEvaluation(
        status="accepted",
        reason_codes=("terminal_complete",),
        selected_call=selected_call,
        post_evidence=accepted_facts,
    )


def prepare_staging_acceptance(
    call_id: str,
    *,
    options: Mapping[str, Any],
    cfg: Config,
    environ: Mapping[str, str],
    database,
    policy: RefreshPolicy,
) -> PreparedStagingAcceptance:
    """Validate every guard and return the only config the run may use."""

    _validate_options(options)
    if environ.get(ACCEPTANCE_ENABLE_ENVIRONMENT, "").lower() != "true":
        raise StagingAcceptanceError("acceptance_not_enabled")
    if environ.get(DEPLOYMENT_ENVIRONMENT) != EXPECTED_DEPLOYMENT_ENVIRONMENT:
        raise StagingAcceptanceError("deployment_environment_mismatch")
    if environ.get("RENDER_SERVICE_NAME") != EXPECTED_SERVICE_NAME:
        raise StagingAcceptanceError("service_identity_mismatch")
    if environ.get(ACCEPTANCE_SERVICE_ENVIRONMENT) != EXPECTED_SERVICE_NAME:
        raise StagingAcceptanceError("configured_service_identity_mismatch")

    if call_id in PAID_DISCOVERY_CALL_IDS:
        cfg = _configure_rare_extra_assessment(cfg, environ)
        _validate_rare_extra_config(cfg, call_id)
        if not environ.get("TYPESAFE_API_KEY"):
            raise StagingAcceptanceError("provider_credential_missing:jev")
    elif call_id not in _configured_call_ids(cfg):
        raise StagingAcceptanceError("call_id_not_configured")

    if not environ.get(TWITTERAPI_IO_ON_DEMAND_API_KEY_ENV):
        raise StagingAcceptanceError("provider_credential_missing:twitter")

    translator_base_url = cfg.llm.translator_base_url
    classifier_base_url = cfg.llm.classifier_base_url
    _require_provider_credential(
        label="translator",
        base_url=translator_base_url,
        environ=environ,
    )
    _require_provider_credential(
        label="classifier",
        base_url=classifier_base_url,
        environ=environ,
    )

    database_name, role = _inspect_database(database, policy)
    profile = StagingAcceptanceProfile(
        selected_call=call_id,
        service=EXPECTED_SERVICE_NAME,
        environment=EXPECTED_DEPLOYMENT_ENVIRONMENT,
        database=database_name,
        role=role,
        rare_extra=call_id in PAID_DISCOVERY_CALL_IDS,
    )
    return PreparedStagingAcceptance(
        profile=profile,
        config=_bounded_config(
            cfg, rare_extra=call_id in PAID_DISCOVERY_CALL_IDS
        ),
    )


class BoundedXClient:
    """Delegate that cannot exceed the acceptance request/result envelope."""

    def __init__(self, delegate):
        self._delegate = delegate
        self._delegate.max_retries = 0
        self._search_requests = 0
        self._request_lock = Lock()

    @property
    def timeout_s(self):
        return getattr(self._delegate, "timeout_s", 60)

    @property
    def max_retries(self) -> int:
        return 0

    @max_retries.setter
    def max_retries(self, value: int) -> None:
        if value != 0:
            raise StagingAcceptanceError("search_retry_cap_exceeded")
        self._delegate.max_retries = 0

    @property
    def _request_log(self):
        return getattr(self._delegate, "_request_log", None)

    def _claim_search_request(self) -> None:
        with self._request_lock:
            if self._search_requests >= 1:
                raise StagingAcceptanceError("search_request_cap_exceeded")
            self._search_requests += 1

    def run_search(self, query: str, **kwargs):
        self._claim_search_request()
        kwargs.update(
            max_results=MAX_RESULTS,
            max_pages=MAX_PAGES,
            max_per_page=MAX_PER_PAGE,
        )
        items, truncated = self._delegate.run_search(query, **kwargs)
        items = list(items or [])
        over_limit = len(items) > MAX_RESULTS
        return items[:MAX_RESULTS], bool(truncated or over_limit)

    def run_search_page_with_raw(self, query: str, **kwargs):
        """Bound the raw-page entry point used by the shared rare-type caller."""

        self._claim_search_request()
        kwargs.update(
            max_results=MAX_RESULTS,
            max_pages=MAX_PAGES,
            max_per_page=MAX_PER_PAGE,
        )
        body, raw, normalized, continuation, normalization_errors = (
            self._delegate.run_search_page_with_raw(query, **kwargs)
        )
        normalized = list(normalized or [])
        over_limit = len(normalized) > MAX_RESULTS
        return (
            body,
            raw,
            normalized[:MAX_RESULTS],
            bool(continuation or over_limit),
            normalization_errors,
        )


@contextmanager
def bounded_twitter_client_factory() -> Iterator[None]:
    """Make CycleRunner's existing factory return one hard-bounded client.

    The management command is synchronous and each Render cron invocation is
    its own process, so the short-lived classmethod replacement cannot leak to
    another workload.  The original descriptor is restored even on failure.
    """

    from x_monitor.x_client import XClient

    original_descriptor = XClient.__dict__["from_env"]
    original_factory = XClient.from_env

    pulse_run = bool(os.environ.get("PULSE_STAGING_BUDGET_WINDOW_ID"))
    shared_client = None
    factory_lock = Lock()

    def _from_env(_cls, purpose: TwitterApiCredentialPurpose):
        nonlocal shared_client
        if not pulse_run:
            return BoundedXClient(original_factory(purpose))
        if purpose != TwitterApiCredentialPurpose.ON_DEMAND:
            raise StagingAcceptanceError("pulse_staging_route_mismatch")
        with factory_lock:
            if shared_client is None:
                shared_client = BoundedXClient(original_factory(purpose))
            return shared_client

    XClient.from_env = classmethod(_from_env)
    try:
        yield
    finally:
        XClient.from_env = original_descriptor


@contextmanager
def bounded_pulse_staging_budget(window_id: str, cfg: Config) -> Iterator[None]:
    """Charge guarded Pulse test traffic to one pilot window across invocations."""
    from monitor.enrichment_budget import (
        config_fingerprint,
        request_cost_bound,
        reserve_charge,
    )
    from x_monitor.deepinfra import DeepInfraChatCompletionsClient

    if (
        os.environ.get(DEPLOYMENT_ENVIRONMENT) != EXPECTED_DEPLOYMENT_ENVIRONMENT
        or os.environ.get("RENDER_SERVICE_NAME") != EXPECTED_SERVICE_NAME
        or cfg.llm.classifier_pipeline != "two_role"
        or cfg.llm.classifier_provider != "deepinfra"
        or cfg.llm.translator_provider != "deepinfra"
        or os.environ.get("X_DATA_PROVIDER_ORDER_ON_DEMAND") != "twitterapi:on_demand"
        or os.environ.get("TWEXAPI_FORCE_SEARCH") == "1"
        or os.environ.get("TWITTERAPI_SEARCH_MAX_RETRIES", "0") != "0"
    ):
        raise StagingAcceptanceError("pulse_staging_route_mismatch")

    fingerprint = config_fingerprint(cfg)

    def reserve(cost):
        return reserve_charge(
            window_id=window_id, fingerprint=fingerprint, cost=cost,
            scope="pilot", window_ceiling=Decimal(20),
        )

    # One standard page at 300 credits, plus the existing Jev per-cycle hard
    # limit. Leave both charged even when the response or its accounting is lost.
    reserve(Decimal(MAX_RARE_TYPE_SEARCH_CREDITS) / 100_000 + cfg.discovery.rare_types.jev.cycle_budget_usd)
    original_send = DeepInfraChatCompletionsClient._send_request

    def send(client, request, *, timeout):
        # The final provider payload may include a schema or other profile
        # instructions. Include those bytes in the existing conservative bound.
        profile_fields = {
            key: value for key, value in request.items()
            if key not in {"model", "messages", "max_tokens", "system"}
        }
        priced = request
        if profile_fields:
            priced = {**request, "system": request.get("system", "") + json.dumps(profile_fields)}
        reserve(request_cost_bound(priced))
        return original_send(client, request, timeout=timeout)

    # Shared by inline classification, translation and targeted extraction.
    # At the actual transport boundary every retry reserves separately.
    with patch.object(DeepInfraChatCompletionsClient, "_send_request", send):
        yield


@contextmanager
def bounded_runtime_settings(settings_object) -> Iterator[None]:
    """Install exact CycleRunner settings and restore prior process state."""

    values = {
        "X_MONITOR_CYCLE_LIMIT_PER_CALL": MAX_RESULTS,
        "X_MONITOR_CYCLE_MAX_PAGES_PER_CALL": MAX_PAGES,
        "X_MONITOR_CYCLE_MAX_PER_PAGE": MAX_PER_PAGE,
        "X_MONITOR_CYCLE_SKIP_FETCH": False,
    }
    missing = object()
    previous = {name: getattr(settings_object, name, missing) for name in values}
    for name, value in values.items():
        setattr(settings_object, name, value)
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is missing:
                delattr(settings_object, name)
            else:
                setattr(settings_object, name, value)
