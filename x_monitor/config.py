# {{AGENT_ATTRIBUTION}}
"""Pydantic config schema for x-monitor."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from .query_plan import XQuerySpec

# Canonical model registry — adding a model here is the only "code change" needed.
# The data/queries/<brand_id>.yaml and data/accounts/<brand_id>.yaml files
# drop in alongside enabled_models in config.yaml.
KNOWN_MODELS: frozenset[str] = frozenset(
    {
        "minimax",
        "qwen",
        "deepseek",
        "glm",
        "mimo",
        "moonshot_kimi",
        "inclusionai",
        "mistral",
        "sakana_ai",
        "stepfun",
        "ernie",
        "hunyuan",
        "llama",
        "nemo_megatron",
        "doubao",
        "yi",
        "sensechat",
        "exaone",
        "kuaishou",
        "upstage",
    }
)

VALID_REVIEW_REASONS: frozenset[str] = frozenset(
    {
        "low_engagement",
        "off_topic",
        "suspicious_actor",
        "ambiguous_role",
        "banned_token",
    }
)

# Allowed base-call IDs for the policy-derived scheduler. This is independent
# of KNOWN_MODELS: the latter is a frozen compatibility registry for legacy
# consumers, while policy/config own the live call vocabulary.
VALID_CALL_IDS: tuple[str, ...] = ("A", "B1", "B2", "B3", "B4", "B5", "B6", "B7", "B8", "B9", "C1", "C2", "C3", "C4", "C5", "C6")
# Keep this in lockstep with onboard_brand's existing natural-key contract.
_NICKNAME_RE = re.compile(r"^[a-z0-9][a-z0-9_]*$")


class ClusteringConfig(BaseModel):
    min_commenters: int = Field(default=3, ge=2)
    min_posts: int = Field(default=2, ge=1)


class DashboardConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 5000
    poll_seconds: int = 30
    window_days: int = 14
    # Treemap volume + polarity-change window (days). The current and prior
    # windows for the polarity score are both this length, so the prior window
    # is always [anchor - 2*N, anchor - N). Must be <= window_days so the prior
    # window is fully covered by the post history; the model_validator below
    # enforces that.
    treemap_volume_window_days: int = 7

    @model_validator(mode="after")
    def _validate_treemap_window(self) -> DashboardConfig:
        # treemap_volume_window_days must be positive and <= window_days so the
        # prior window [anchor - 2N, anchor - N) is fully covered by post history.
        if self.treemap_volume_window_days <= 0:
            raise ValueError(
                f"treemap_volume_window_days must be positive (got {self.treemap_volume_window_days})"
            )
        if self.treemap_volume_window_days > self.window_days:
            raise ValueError(
                f"treemap_volume_window_days ({self.treemap_volume_window_days}) "
                f"must be <= window_days ({self.window_days}) so the polarity prior "
                f"window is fully covered by post history"
            )
        return self


class QuoteTweetConfig(BaseModel):
    """Quote-tweet capture knobs (2026-06-22). All optional with defaults;
    the QT-capture regimes run with no config.yaml entry."""

    # Official/staff regime (adaptive, every cycle): fetch a post's new QTs
    # when its quote_count grew by >= official_delta since the last fetch.
    official_delta: int = Field(default=5, ge=1)
    # How long (days) to keep refreshing an official post's quote_count after
    # it was created. Bounds the tracked set; old posts stop being polled.
    track_recency_days: int = Field(default=14, ge=1)
    # Max pages (20 QTs each) per get_quote_tweets call — bounds mega-floods.
    max_pages: int = Field(default=5, ge=1)
    # Hard cap on QT-fetch CALLS per cycle for the official regime.
    official_call_budget: int = Field(default=20, ge=0)

    # Non-official regime (daily pass; see plan Unit 5).
    daily_enabled: bool = True
    daily_recency_days: int = Field(default=7, ge=1)
    daily_call_budget: int = Field(default=50, ge=0)


class MetricsRefreshConfig(BaseModel):
    """One-shot metrics re-fetch knobs (plan 2026-08-10-002).

    After first ingest, each post is eligible for exactly one by-ID
    metrics refresh once it is at least `delay_hours` old (by
    `fetched_at`). Expire historical work after `max_age_hours` so
    unavailable old posts cannot block early engagement measurements.
    """

    enabled: bool = True
    delay_hours: float = Field(default=0.25, gt=0)
    max_age_hours: float = Field(default=24.0, gt=0)
    per_cycle_cap: int = Field(default=200, ge=1)

    @model_validator(mode="after")
    def _check_refresh_window(self):
        if self.max_age_hours <= self.delay_hours:
            raise ValueError("metrics refresh max_age_hours must exceed delay_hours")
        return self


class SearchConfig(BaseModel):
    """Search-cap knobs (U1, 2026-07-02). All optional with defaults;
    the main-loop search runs with no config.yaml entry.

    `max_results` is the upper bound on tweets returned per logical search
    call. `max_per_page` is the per-page request size passed to TwitterAPI.io
    (the platform caps responses at 20; we clamp to that). `max_pages` is a
    defensive cap on pagination depth — guards against a runaway cursor
    draining the credit budget.

    Defaults match today's hardcoded values (50 / 20 / 5) — this is a pure
    config-exposure refactor; omitting the `search:` block in config.yaml
    yields identical ship-path behavior.
    """

    max_results: int = Field(default=50, ge=1)
    max_per_page: int = Field(default=20, ge=1)
    max_pages: int = Field(default=5, ge=1)


class DiscoveryQueryConfig(BaseModel):
    """One stable global-discovery query inside a disabled-by-default lane."""

    query_id: str = Field(pattern=r"^[A-Z][A-Z0-9_]+$")
    language: Literal["en", "zh-cn", "ja"]
    query_family: str = Field(min_length=1, max_length=32)
    primary_terms: list[str] = Field(min_length=1)
    co_occurrence: list[str] = Field(min_length=1)
    not_include: list[str] = Field(default_factory=list)

    @field_validator("primary_terms", "co_occurrence", "not_include")
    @classmethod
    def _validate_query_terms(cls, values: list[str]) -> list[str]:
        if any(not isinstance(value, str) or not value.strip() for value in values):
            raise ValueError("discovery query terms must be nonblank strings")
        if len(set(values)) != len(values):
            raise ValueError("discovery query terms must be unique")
        return values


class DiscoveryLaneConfig(BaseModel):
    """Cost and scheduling boundary for one optional discovery lane."""

    enabled: bool = False
    query_pack_version: str = Field(min_length=1, max_length=64)
    cadence_minutes: int = Field(default=60, ge=15)
    max_lookback_hours: float = Field(default=24.0, gt=0, le=168)
    max_results: int = Field(default=20, ge=1, le=100)
    max_pages: int = Field(default=1, ge=1, le=5)
    max_per_page: int = Field(default=20, ge=1, le=20)
    request_timeout_seconds: int = Field(default=30, ge=5, le=60)
    per_cycle_call_ceiling: int = Field(default=1, ge=1, le=12)
    daily_credit_ceiling: int = Field(default=1500, ge=1)
    credits_per_result: int = Field(default=15, ge=1)
    minimum_credits_per_call: int = Field(default=15, ge=1)
    queries: list[DiscoveryQueryConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_enabled_lane(self) -> DiscoveryLaneConfig:
        if self.enabled and not self.queries:
            raise ValueError("enabled discovery lane requires at least one query")
        if self.max_results > self.max_pages * self.max_per_page:
            raise ValueError(
                "discovery max_results must fit within max_pages * max_per_page"
            )
        if self.daily_credit_ceiling < self.minimum_credits_per_call:
            raise ValueError(
                "discovery daily credit ceiling must cover one call minimum"
            )
        query_ids = [query.query_id for query in self.queries]
        if len(query_ids) != len(set(query_ids)):
            raise ValueError("discovery query_id values must be unique within a lane")
        return self


class JevDecisionsConfig(BaseModel):
    """Pinned Decisions API, identity, pricing, and resource limits."""

    endpoint: Literal["https://api.typesafe.ai/v1/systemone"] = (
        "https://api.typesafe.ai/v1/systemone"
    )
    model: Literal["jev-1.13.0"] = "jev-1.13.0"
    provider: Literal["TypeSafe"] = "TypeSafe"
    question_set_version: str = Field(
        default="rare-types-jev-questions-v1", min_length=1, max_length=63
    )
    question_content_sha256: str = Field(
        default="2fd756cd9548eb0521066aa31fccd186ccf4d5daaeafdd4b4739f288fcc003df",
        pattern=r"^[0-9a-f]{64}$",
    )
    threshold_version: str = Field(
        default="rare-types-jev-routing-v3", min_length=1, max_length=63
    )
    threshold_values_sha256: str = Field(
        default="1c6dc92d61493569059ba2ea2de6a0a3dd2bf660080689b98617f3be40a808d8",
        pattern=r"^[0-9a-f]{64}$",
    )
    yes_threshold: Decimal = Field(default=Decimal("0.80"), ge=0, le=1)
    no_threshold: Decimal = Field(default=Decimal("0.20"), ge=0, le=1)
    role_opening_threshold: Decimal = Field(default=Decimal("0.30"), ge=0, le=1)
    attendance_event_threshold: Decimal = Field(default=Decimal("0.50"), ge=0, le=1)
    input_price_per_million_usd: Decimal = Field(default=Decimal("0.042"), gt=0)
    output_price_per_million_usd: Decimal = Field(default=Decimal(0), ge=0)
    request_timeout_seconds: float = Field(default=10, gt=0, le=10)
    max_concurrency: int = Field(default=2, ge=1, le=2)
    gate_allocation_seconds: int = Field(default=60, ge=1, le=60)
    normal_decisions_per_cycle: int = Field(default=20, ge=1, le=20)
    staging_decisions_per_cycle: int = Field(default=5, ge=1, le=5)
    cycle_budget_usd: Decimal = Field(default=Decimal("0.02"), gt=0, le=Decimal("0.02"))
    daily_budget_usd: Decimal = Field(default=Decimal("0.50"), gt=0, le=Decimal("0.50"))
    # Capacity is enforced by the pinned provider, using its own tokenizer.
    max_request_tokens: Literal[64_000] = 64_000
    max_response_bytes: int = Field(default=65_536, ge=1, le=65_536)

    @model_validator(mode="after")
    def _validate_thresholds(self) -> JevDecisionsConfig:
        if self.no_threshold >= self.yes_threshold:
            raise ValueError("Jev no threshold must be below yes threshold")
        if not (
            self.no_threshold < self.role_opening_threshold <= self.yes_threshold
            and self.no_threshold
            < self.attendance_event_threshold
            <= self.yes_threshold
        ):
            raise ValueError("Jev type thresholds must be above no and at most yes")
        if self.output_price_per_million_usd != 0:
            raise ValueError("pinned Jev output pricing must remain zero")
        return self


class RareTypeSearchConfig(BaseModel):
    """Shared search/decision limits; changing packs requires its own assessment."""

    enabled: bool = False
    query_pack: Literal["legacy", "special-events-v1"] = "legacy"
    assessment_path: str = ""
    assessment_digest: str = Field(default="", pattern=r"^$|^[0-9a-f]{64}$")
    max_results: Literal[20] = 20
    max_pages: Literal[1] = 1
    max_per_page: Literal[20] = 20
    daily_credit_ceiling: Literal[28800] = 28800
    reserved_credits_per_call: Literal[300] = 300
    jev: JevDecisionsConfig = JevDecisionsConfig()
    product_verification_enabled: bool = False
    targeted_extraction_enabled: bool = False
    product_verification_normal_requests: Literal[3] = 3
    product_verification_staging_requests: Literal[1] = 1

    @model_validator(mode="after")
    def _validate_enablement_evidence(self) -> RareTypeSearchConfig:
        if self.enabled and (not self.assessment_path or not self.assessment_digest):
            raise ValueError(
                "enabled rare-types lane requires pinned assessment evidence"
            )
        return self


class DiscoveryConfig(BaseModel):
    jobs: DiscoveryLaneConfig = DiscoveryLaneConfig(
        query_pack_version="jobs-discovery-v1"
    )
    personnel: DiscoveryLaneConfig = DiscoveryLaneConfig(
        query_pack_version="personnel-discovery-v1"
    )
    rare_types: RareTypeSearchConfig = RareTypeSearchConfig()

    @model_validator(mode="after")
    def _validate_global_query_ids(self) -> DiscoveryConfig:
        query_ids = [
            query.query_id
            for lane in (self.jobs, self.personnel)
            for query in lane.queries
        ]
        if len(query_ids) != len(set(query_ids)):
            raise ValueError("discovery query_id values must be globally unique")
        return self


TARGETED_EXTRACTION_ROLES = frozenset(
    {
        "event_extraction",
        "opportunity_extraction",
        "job_listing_extraction",
        "personnel_change_extraction",
        "profile_affiliation_extraction",
        "model_release_extraction",
    }
)


class TargetedExtractionRoleConfig(BaseModel):
    model: str = Field(min_length=1, max_length=256)
    prompt_version: str = Field(min_length=1, max_length=64)
    max_tokens: int = Field(default=2_000, ge=256, le=16_000)


def _default_targeted_roles() -> dict[str, TargetedExtractionRoleConfig]:
    versions = {
        "job_listing_extraction": "job-listing-extraction-v2",
        "personnel_change_extraction": "personnel-change-extraction-v2",
        "profile_affiliation_extraction": "profile-affiliation-extraction-v2",
        "model_release_extraction": "model-release-extraction-v2",
    }
    return {
        role: TargetedExtractionRoleConfig(
            model=DEEPSEEK_0731_MODEL,
            prompt_version=versions.get(role, f"{role}-v1"),
        )
        for role in sorted(TARGETED_EXTRACTION_ROLES)
    }


class TargetedExtractionConfig(BaseModel):
    enabled: bool = False
    # A zero cap is the fail-closed service-manifest value.  An enabled
    # extraction lane must still name a positive, bounded cap below.
    max_calls_per_cycle: int = Field(default=20, ge=0, le=200)
    request_timeout_seconds: int = Field(default=30, ge=5, le=90)
    roles: dict[str, TargetedExtractionRoleConfig] = Field(
        default_factory=_default_targeted_roles
    )

    @field_validator("roles")
    @classmethod
    def _validate_roles(
        cls, value: dict[str, TargetedExtractionRoleConfig]
    ) -> dict[str, TargetedExtractionRoleConfig]:
        if set(value) != TARGETED_EXTRACTION_ROLES:
            raise ValueError(
                "targeted extraction roles must be exactly "
                f"{sorted(TARGETED_EXTRACTION_ROLES)}"
            )
        return value

    @model_validator(mode="after")
    def _validate_enabled_cap(self) -> TargetedExtractionConfig:
        if self.enabled and self.max_calls_per_cycle < 1:
            raise ValueError("enabled targeted extraction requires a positive cap")
        return self


class OfficialCompanyConfig(BaseModel):
    enabled: bool = False
    hf_verification_enabled: bool = False
    registration_enabled: bool = False
    list_sync_enabled: bool = False
    model: str = "deepseek-ai/DeepSeek-V4-Flash-0731"
    max_calls_per_cycle: int = Field(default=2, ge=0, le=20)
    max_tokens: int = Field(default=4096, ge=128, le=4096)
    max_input_bytes: int = Field(default=262144, ge=4096, le=1048576)
    request_timeout_seconds: int = Field(default=20, ge=5, le=60)
    lane_deadline_seconds: int = Field(default=45, ge=10, le=120)
    max_usd_per_cycle: Decimal = Field(default=Decimal(0), ge=0)
    max_usd_per_day: Decimal = Field(default=Decimal(0), ge=0)
    initial_scan_max_usd: Decimal = Field(default=Decimal(0), ge=0)
    input_usd_per_million: Decimal = Field(default=Decimal("0.06"), ge=0)
    output_usd_per_million: Decimal = Field(default=Decimal("0.18"), ge=0)
    list_id: str = "2067062923525275922"
    owner_id: str = "17456158"
    max_list_writes: int = Field(default=2, ge=0, le=10)

    @model_validator(mode="after")
    def _validate_activation(self):
        if self.registration_enabled and not self.enabled:
            raise ValueError("official company registration requires discovery")
        if self.list_sync_enabled and not self.registration_enabled:
            raise ValueError("official company list sync requires registration")
        if self.model != "deepseek-ai/DeepSeek-V4-Flash-0731":
            raise ValueError(
                "official company model needs an explicitly reviewed pricing route"
            )
        if self.list_id != "2067062923525275922" or self.owner_id != "17456158":
            raise ValueError(
                "official company list adapter requires the configured owner list"
            )
        return self


class CycleConfig(BaseModel):
    """Cycle-level runtime constants (plan 2026-08-01-001).

    Defaults mirror the prior hardcoded values in monitor/cycle.py
    (_CURSOR_OVERLAP, _MAX_LOOKBACK, _C1_MAX_RESULTS, _C1_MAX_PAGES,
    _MAX_TRUNCATION_WALKS) so omitting the `cycle:` block in
    config.yaml preserves existing behavior.
    """

    cursor_overlap_seconds: int = Field(default=60, ge=0)
    max_lookback_hours: float = Field(default=0.25, gt=0, le=24)
    c1_max_results: int = Field(default=150, ge=1)
    c1_max_pages: int = Field(default=8, ge=1)
    max_truncation_walks: int = Field(default=5, ge=1)


@dataclass(frozen=True)
class MonotonicDeadline:
    """One cycle-wide budget shared by every scheduled consumer."""

    started_at: float
    deadline_at: float
    tip_target_at: float

    def remaining(self, *, monotonic: Callable[[], float] = time.monotonic) -> float:
        return max(self.deadline_at - monotonic(), 0.0)

    def can_start(
        self,
        worst_case_seconds: float,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> bool:
        return worst_case_seconds <= self.remaining(monotonic=monotonic)


class BacklogConfig(BaseModel):
    pending_per_call: int = Field(default=8, ge=1)
    quarantined_per_call: int = Field(default=4, ge=1)
    max_attempts: int = Field(default=8, ge=1)
    max_age_hours: int = Field(default=24, ge=1)
    replays_per_cycle: int = Field(default=2, ge=1)


class ListMembershipConfig(BaseModel):
    page_size: int = Field(default=20, ge=1)
    max_pages: int = Field(default=100, ge=1)
    reconcile_interval_hours: int = Field(default=6, ge=1)
    request_timeout_seconds: int = Field(default=30, ge=1)


@dataclass(frozen=True)
class EnrichmentAttemptDeadline:
    """One monotonic budget for a single enrichment stage."""

    deadline_at: float
    request_timeout_seconds: float
    monotonic: Callable[[], float] = time.monotonic

    def remaining(self) -> float:
        return max(self.deadline_at - self.monotonic(), 0.0)

    def expired(self) -> bool:
        return self.remaining() <= 0.0

    def request_timeout(self) -> float:
        return min(float(self.request_timeout_seconds), self.remaining())


class EnrichmentConfig(BaseModel):
    """Bounded durable translation/classification queue."""

    claim_per_cycle: int = Field(default=100, ge=1)
    current_cycle_claim_per_cycle: int = Field(default=50, ge=0)
    carryover_claim_per_cycle: int = Field(default=50, ge=0)
    max_attempts: int = Field(default=8, ge=1)
    max_age_hours: int = Field(default=24, ge=1)
    claim_ttl_seconds: int = Field(default=660, ge=1)
    request_timeout_seconds: int = Field(default=90, ge=1)
    attempt_budget_seconds: int = Field(default=300, ge=1)
    short_post_budget_seconds: int = Field(default=240, ge=1)
    long_post_budget_seconds: int = Field(default=60, ge=1)
    terminalization_reserve_seconds: int = Field(default=30, ge=1)
    mode: Literal["inline", "worker"] = "inline"
    provider_calls_active: bool = False
    batch_size: int = Field(default=100, ge=1, le=100)
    fresh_batch_size: int = Field(default=80, ge=0, le=100)
    fresh_minutes: int = Field(default=30, ge=1)
    translation_concurrency: int = Field(default=3, ge=1, le=20)
    classification_concurrency: int = Field(default=3, ge=1, le=20)
    pulse_classification_concurrency: int = Field(default=6, ge=1, le=20)
    targeted_extraction_max_calls_per_batch: int = Field(default=60, ge=1, le=200)
    targeted_extraction_concurrency: int = Field(default=6, ge=1, le=20)
    max_worker_processes: int = Field(default=1, ge=1, le=8)
    poll_seconds: int = Field(default=5, ge=1, le=60)
    max_calls_per_batch: int = Field(default=600, ge=1, le=1200)
    classifier_reserved_calls: int = Field(default=120, ge=2, le=600)
    gemma_concurrency_limit: int = Field(default=20, ge=1, le=100)
    # Two commentary slots plus a separate three-slot staging/production peer.
    other_gemma_concurrency: int = Field(default=7, ge=0, le=100)
    budget_window_id: str = ""

    @model_validator(mode="after")
    def _validate_attempt_budget(self) -> EnrichmentConfig:
        if self.fresh_batch_size > self.batch_size:
            raise ValueError("fresh_batch_size must not exceed batch_size")
        if self.classifier_reserved_calls >= self.max_calls_per_batch:
            raise ValueError("classifier allowance must leave room for translation")
        if self.translation_concurrency * self.max_worker_processes + self.other_gemma_concurrency > self.gemma_concurrency_limit:
            raise ValueError("combined Gemma concurrency exceeds its declared allowance")
        if (
            self.current_cycle_claim_per_cycle + self.carryover_claim_per_cycle
            > self.claim_per_cycle
        ):
            raise ValueError(
                "current_cycle_claim_per_cycle + carryover_claim_per_cycle "
                "must not exceed claim_per_cycle"
            )
        if self.request_timeout_seconds > self.attempt_budget_seconds:
            raise ValueError(
                "request_timeout_seconds must not exceed attempt_budget_seconds"
            )
        if self.short_post_budget_seconds + self.long_post_budget_seconds > self.attempt_budget_seconds:
            raise ValueError("short and long translation budgets exceed stage budget")
        if self.claim_ttl_seconds < self.claim_safe_envelope_seconds:
            raise ValueError(
                "claim_ttl_seconds must cover both enrichment stage budgets "
                "and terminalization reserve"
            )
        return self

    @property
    def claim_safe_envelope_seconds(self) -> int:
        return 2 * self.attempt_budget_seconds + self.terminalization_reserve_seconds

    def start_attempt_deadline(
        self, *, monotonic: Callable[[], float] = time.monotonic,
        budget_seconds: int | None = None,
    ) -> EnrichmentAttemptDeadline:
        return EnrichmentAttemptDeadline(
            deadline_at=monotonic() + (budget_seconds or self.attempt_budget_seconds),
            request_timeout_seconds=self.request_timeout_seconds,
            monotonic=monotonic,
        )


class HarvestConfig(BaseModel):
    """Bounded recovery and one-deadline scheduling contract."""

    run_deadline_seconds: int = Field(default=13 * 60, ge=1)
    next_slot_reserve_seconds: int = Field(default=2 * 60, ge=1)
    tip_sweep_target_seconds: int = Field(default=120, ge=1)
    relevancy_timeout_seconds: int = Field(default=30, ge=1)
    backlog: BacklogConfig = BacklogConfig()
    list_membership: ListMembershipConfig = ListMembershipConfig()
    enrichment: EnrichmentConfig = EnrichmentConfig()

    @model_validator(mode="after")
    def _validate_deadline_budget(self) -> HarvestConfig:
        if self.run_deadline_seconds + self.next_slot_reserve_seconds > 15 * 60:
            raise ValueError(
                "run_deadline_seconds + next_slot_reserve_seconds must fit "
                "inside the 15-minute schedule"
            )
        if self.tip_sweep_target_seconds > self.run_deadline_seconds:
            raise ValueError(
                "tip_sweep_target_seconds must not exceed run_deadline_seconds"
            )
        if self.relevancy_timeout_seconds > self.tip_sweep_target_seconds:
            raise ValueError(
                "relevancy_timeout_seconds must not exceed tip_sweep_target_seconds"
            )
        return self

    def start_deadline(
        self, *, monotonic: Callable[[], float] = time.monotonic
    ) -> MonotonicDeadline:
        started_at = monotonic()
        return MonotonicDeadline(
            started_at=started_at,
            deadline_at=started_at + self.run_deadline_seconds,
            tip_target_at=started_at + self.tip_sweep_target_seconds,
        )


def legacy_request_envelope(timeout_s: float, max_retries: int) -> float:
    """Worst case for one ``XClient._get`` exchange at the client's settings."""
    return float(timeout_s) * (int(max_retries) + 1) + 8.0


def search_tail_seconds(cfg: Config, *, metrics_request_envelope: float) -> float:
    """Seconds the multi-route search phase must leave for the steps after it.

    KTD6 (plan 2026-11-24-012909): derived from existing settings, never a
    literal. It reserves the rare-type decision drain allocation (when that
    lane is enabled) plus one metrics-refresh chunk envelope (when metrics
    refresh is enabled; ``run_metrics_refresh`` stops at the first chunk the
    deadline cannot admit).

    The 630 s inline enrichment admission (``claim_safe_envelope_seconds``)
    is deliberately not reserved. ``config.yaml`` declares
    ``harvest.enrichment.mode: inline`` for every service, including the
    harvest cron, while the separate enrichment worker holds the process
    slot (``process_slots_busy``), so the cron classifies nothing inline.
    Reserving 630 s on top of the other steps would exceed the 780 s
    deadline and stop every search. The search share therefore keeps the
    pre-change trade-off: a long search can still defer inline enrichment,
    exactly as the 188 s admission allowed before.
    """
    tail = 0.0
    rare = cfg.discovery.rare_types
    if rare.enabled:
        tail += float(rare.jev.gate_allocation_seconds)
    if cfg.metrics_refresh.enabled:
        tail += float(metrics_request_envelope)
    return tail


DEEPSEEK_ANTHROPIC_BASE_URL = "https://api.deepseek.com/anthropic"
DEEPINFRA_OPENAI_BASE_URL = "https://api.deepinfra.com/v1/openai"
DEEPSEEK_0731_MODEL = "deepseek-ai/DeepSeek-V4-Flash-0731"


class LlmConfig(BaseModel):
    """LLM model-name configuration (plan 2026-08-01-002 U1).

    Committed non-null yaml model values are authoritative. Role-specific
    environment values apply when the corresponding yaml field is omitted or
    null. Routine harvest enrichment defaults to the explicit DeepSeek
    Anthropic-compatible endpoint for every role.
    """

    translator_model: str = Field(
        default="deepseek-v4-flash",
        description="Model name for the translator stage. Default is deepseek-v4-flash; a non-null yaml value wins over X_MONITOR_TRANSLATOR_MODEL.",
    )
    translator_base_url: str = Field(
        default=DEEPSEEK_ANTHROPIC_BASE_URL,
        description="Explicit translator base URL. The default routes to DeepSeek's Anthropic-compatible endpoint.",
    )
    translator_provider: Literal["anthropic", "deepinfra"] = "anthropic"
    # Direct DeepInfra is deliberately model-profiled rather than inferred
    # from the base URL. This keeps a stale provider URL or generic API key
    # from silently changing the scheduled translator route.
    translator_deepinfra_request_profile: Literal["gemma4_translation_v1"] | None = None
    classifier_model: str = Field(
        default="deepseek-v4-flash",
        description="Model name for the classifier stage. Default is deepseek-v4-flash; a non-null yaml value wins over X_MONITOR_CLASSIFIER_MODEL.",
    )
    classifier_base_url: str = Field(
        default=DEEPSEEK_ANTHROPIC_BASE_URL,
        description="Explicit classifier/relevancy base URL. The default routes to DeepSeek's Anthropic-compatible endpoint.",
    )
    classifier_provider: Literal["anthropic", "openrouter", "deepinfra"] = "anthropic"
    feed_catalog_mode: Literal["baseline", "compact_baseline"] = "compact_baseline"
    # The enrichment pin accounts for opt-in mode separately so baseline
    # campaigns retain their serialized configuration and existing pins.
    backfill_catalog_mode: Literal["baseline", "compact_baseline"] = Field(
        default="baseline", exclude=True,
    )
    classifier_pipeline: Literal["two_role", "compressed8_pulse_v1"] = "two_role"
    classifier_deepinfra_request_profile: Literal["deepseek_0731"] | None = None
    classifier_openrouter_provider: str | None = None
    classifier_openrouter_response_provider: str | None = None
    classifier_openrouter_response_model: str | None = None
    classifier_openrouter_zdr: bool = False
    classifier_openrouter_endpoint_tag: str | None = None
    classifier_openrouter_reasoning_enabled: bool | None = None
    classifier_openrouter_quantizations: list[str] | None = None
    # Opt-in model-specific transport contract.  The committed configuration
    # leaves this unset until the selected U18 route is explicitly activated.
    classifier_openrouter_request_profile: Literal["deepseek_0731"] | None = None
    classifier_openrouter_data_collection: Literal["allow", "deny"] = "deny"
    classifier_openrouter_max_input_price: Decimal | None = None
    classifier_openrouter_max_output_price: Decimal | None = None
    relevancy_model: str = Field(
        default="deepseek-v4-flash",
        description="Model name for the relevancy gate. Default matches x_monitor/relevancy.py::DEFAULT_RELEVANCY_MODEL.",
    )
    signal_model: str = Field(
        default="deepseek-v4-flash",
        description="Model name for the per-post signal classifier. Default matches x_monitor/attribution.py::_resolve_signal_model().",
    )
    literal_translation_v2_enabled: bool = False

    @model_validator(mode="after")
    def _validate_direct_deepinfra_routes(self) -> LlmConfig:
        """Keep the owner-selected direct routes from silently drifting."""
        classifier_is_drifted = (
            self.classifier_model != "deepseek-ai/DeepSeek-V4-Flash-0731"
            or self.classifier_base_url.rstrip("/") != DEEPINFRA_OPENAI_BASE_URL
            or self.classifier_deepinfra_request_profile != "deepseek_0731"
        )
        if self.classifier_provider == "deepinfra" and classifier_is_drifted:
            raise ValueError(
                "classifier DeepInfra route must use "
                "DeepSeek-V4-Flash-0731, the direct OpenAI endpoint, and "
                "the deepseek_0731 request profile"
            )
        translator_is_drifted = (
            self.translator_model != "google/gemma-4-31B-it-turbo"
            or self.translator_base_url.rstrip("/") != DEEPINFRA_OPENAI_BASE_URL
            or self.translator_deepinfra_request_profile != "gemma4_translation_v1"
        )
        if self.translator_provider == "deepinfra" and translator_is_drifted:
            raise ValueError(
                "translator DeepInfra route must use Gemma-4-31B-it-turbo, "
                "the direct OpenAI endpoint, and the "
                "gemma4_translation_v1 request profile"
            )
        return self


class HeadlineNarrativeConfig(BaseModel):
    """Cost-bounded role configuration for shared V22 trend narratives."""

    provider: Literal["anthropic", "deepseek", "minimax", "deepinfra"] = "deepseek"
    base_url: str = "https://api.deepseek.com/anthropic"
    model: str = "deepseek-v4-flash"
    rank_prompt_version: str = Field(
        default="headline-rank-v1", min_length=1, max_length=64
    )
    editor_prompt_version: str = Field(
        default="headline-editor-v6", min_length=1, max_length=64
    )
    critic_prompt_version: str = Field(
        default="headline-critic-v6", min_length=1, max_length=64
    )
    rank_request_profile: Literal["headline_rank_v1", "headline_rank_v2"] = "headline_rank_v1"
    editor_request_profile: Literal["headline_editor_v1", "headline_editor_v2", "headline_editor_v3", "headline_editor_v4"] = "headline_editor_v1"
    critic_request_profile: Literal["headline_critic_v1", "headline_critic_v2", "headline_critic_v3", "headline_critic_v4", "headline_critic_v5", "headline_critic_v6"] = "headline_critic_v1"
    rank_max_tokens: int = Field(default=2_400, ge=256, le=16_000)
    editor_max_tokens: int = Field(default=8_000, ge=512, le=16_000)
    critic_max_tokens: int = Field(default=9_000, ge=512, le=16_000)
    timeout_seconds: int = Field(default=60, ge=5, le=300)
    prompt_version: str = Field(
        default="headline-v10-why-first-quantitative-color",
        min_length=1,
        max_length=64,
    )
    publication_epoch: int = Field(default=10, ge=1)
    materiality_policy_version: str = Field(
        default="pending-live-review-v1",
        min_length=1,
        max_length=64,
    )
    demand_shaping_enabled: bool = False
    demand_hot_minutes: int = Field(default=180, ge=15, le=10_080)
    prewarm_brand_keys: list[str] = Field(default_factory=list, max_length=5)
    prewarm_windows: list[Literal[1, 7, 30, 365]] = Field(
        default_factory=list, max_length=2
    )
    critic_risk_routing_enabled: bool = False
    critic_audit_percent: int = Field(default=5, ge=0, le=100)
    cadence_minutes: dict[int, int] = Field(
        default_factory=lambda: {1: 60, 7: 1_440, 30: 10_080, 365: 43_200}
    )
    stale_minutes: dict[int, int] = Field(
        default_factory=lambda: {1: 120, 7: 2_880, 30: 20_160, 365: 86_400}
    )
    min_posts: int = Field(default=20, ge=1)
    min_authors: int = Field(default=10, ge=1)
    contested_ratio: Decimal = Field(default=Decimal("0.80"), ge=0, le=1)
    minimum_coverage: Decimal = Field(default=Decimal("0.75"), ge=0, le=1)
    long_window_allowance_bps: int = Field(default=100, ge=0, le=500)
    surging_ratio: Decimal = Field(default=Decimal("1.50"), ge=0)
    rising_ratio: Decimal = Field(default=Decimal("1.15"), ge=0)
    steady_ratio: Decimal = Field(default=Decimal("0.85"), ge=0)
    episode_peak_ratio: Decimal = Field(default=Decimal("3.0"), ge=1)
    fingerprint_band_percent: Literal[5] = 5
    evidence_policy_version: str = Field(
        default="adaptive-v1",
        min_length=1,
        max_length=64,
    )
    evidence_reservoir_rank_limit: int = Field(default=32, ge=4, le=64)
    evidence_floor: int = Field(default=4, ge=1, le=64)
    evidence_lead_ceiling: int = Field(default=48, ge=1, le=64)
    evidence_comparison_ceiling: int = Field(default=12, ge=1, le=64)
    evidence_excerpt_characters: int = Field(default=1_000, ge=200, le=1_000)
    evidence_provider_packet_bytes: int = Field(
        default=128 * 1024,
        ge=32 * 1024,
        le=128 * 1024,
    )
    call_cap: Literal[4] = 4
    # U4's durable per-brand graph has a separate budget from the retired
    # shared-headline four-window cap.  It intentionally permits the exact
    # successful graph: one rank plus editor and critic for each five-brand
    # batch (seventeen calls for forty eligible brands).
    per_brand_call_cap: int = Field(default=25, ge=1, le=200)
    per_brand_input_token_cap: int = Field(default=700_000, ge=1_000)
    per_brand_output_token_cap: int = Field(default=160_000, ge=1_000)
    per_brand_cost_cap_usd: Decimal = Field(
        default=Decimal("1.50"), gt=0, decimal_places=4
    )
    per_brand_input_usd_per_million: Decimal = Field(
        default=Decimal("0.44"), ge=0, decimal_places=4
    )
    per_brand_output_usd_per_million: Decimal = Field(
        default=Decimal("1.32"), ge=0, decimal_places=4
    )
    per_brand_pricing_version: str = Field(
        default="deepseek-v4-flash-peak-2026-09-02", min_length=1, max_length=64
    )
    per_brand_expected_max_brands: int = Field(default=40, ge=1, le=100)
    per_brand_batch_size: int = Field(default=5, ge=1, le=5)
    per_brand_p95_latency_seconds: Decimal = Field(default=Decimal(45), gt=0, le=120)
    per_brand_worker_concurrency: int = Field(default=1, ge=1, le=3)
    max_body_en_chars: int = Field(default=240, ge=80, le=500)
    max_body_zh_cn_chars: int = Field(default=120, ge=40, le=300)
    task_expiry_seconds: int = Field(default=1800, ge=60, le=3600)
    lease_seconds: int = Field(default=900, ge=30, le=900)
    retention_days: int = Field(default=90, ge=1)
    retention_rows_per_window: int = Field(default=20, ge=1)
    activation_state: Literal["pending", "owner_override", "reviewed"] = "pending"
    serving_enabled: bool = False
    enqueue_enabled: bool = False
    provider_calls_enabled: bool = False
    publication_source: Literal["prefer_per_brand", "legacy_only"] = "prefer_per_brand"
    legacy_fallback_enabled: bool = True
    control_revision: str = Field(default="off-v1", min_length=1, max_length=64)

    @property
    def serving_active(self) -> bool:
        return self.serving_enabled and self.activation_state != "pending"

    @property
    def enqueue_active(self) -> bool:
        return self.enqueue_enabled and self.activation_state != "pending"

    @property
    def provider_calls_active(self) -> bool:
        return self.provider_calls_enabled and self.activation_state != "pending"

    @model_validator(mode="after")
    def _validate_headline_route_and_cadence(self) -> HeadlineNarrativeConfig:
        routes = {
            "anthropic": (
                "https://api.anthropic.com",
                "claude-haiku-4-5-20251001",
            ),
            "deepseek": (
                "https://api.deepseek.com/anthropic",
                "deepseek-v4-flash",
            ),
            "minimax": (
                "https://api.minimax.io/anthropic",
                "MiniMax-M3",
            ),
            "deepinfra": (
                "https://api.deepinfra.com/v1/openai",
                "deepseek-ai/DeepSeek-V4-Flash-0731",
            ),
        }
        required_url, required_model = routes[self.provider]
        if self.base_url != required_url or self.model != required_model:
            raise ValueError(
                "headline provider, exact base_url, and evaluated model must match"
            )
        for stage in ("editor", "critic"):
            prompt_parts = getattr(self, f"{stage}_prompt_version").casefold().split("-")
            finance = "finance" in prompt_parts
            profile = getattr(self, f"{stage}_request_profile")
            if finance != (profile in {f"headline_{stage}_v3", f"headline_{stage}_v4", "headline_critic_v5", "headline_critic_v6"}) or (
                finance and (self.provider != "deepinfra" or "ja" not in prompt_parts)
            ):
                raise ValueError("headline finance prompt requires its trilingual DeepInfra v3 schema")
            if stage == "critic" and (
                ("source-audit" in self.critic_prompt_version) != (profile in {"headline_critic_v5", "headline_critic_v6"})
                or ("source-ledger" in self.critic_prompt_version) != (profile == "headline_critic_v6")
                or ("ledger-only" in self.critic_prompt_version and "source-ledger" not in self.critic_prompt_version)
            ):
                raise ValueError("headline source audit and ledger require matching critic profiles")
        windows = {1, 7, 30, 365}
        if set(self.cadence_minutes) != windows:
            raise ValueError("headline cadences must cover 1, 7, 30, and 365 days")
        if set(self.stale_minutes) != windows:
            raise ValueError("headline stale limits must cover all fixed windows")
        if len(set(self.prewarm_brand_keys)) != len(self.prewarm_brand_keys):
            raise ValueError("headline prewarm brands must be unique")
        if len(set(self.prewarm_windows)) != len(self.prewarm_windows):
            raise ValueError("headline prewarm windows must be unique")
        if any(
            self.stale_minutes[window] != self.cadence_minutes[window] * 2
            for window in windows
        ):
            raise ValueError("headline stale limits must be twice each cadence")
        if not (self.surging_ratio >= self.rising_ratio >= self.steady_ratio):
            raise ValueError("headline momentum ratios must descend")
        if not (
            self.evidence_floor
            <= self.evidence_comparison_ceiling
            <= self.evidence_lead_ceiling
        ):
            raise ValueError("headline evidence allocation limits must ascend")
        if self.lease_seconds <= self.timeout_seconds:
            raise ValueError("headline lease must exceed provider timeout")
        expected_batches = (
            self.per_brand_expected_max_brands + self.per_brand_batch_size - 1
        ) // self.per_brand_batch_size
        expected_calls = 1 + 2 * expected_batches
        if expected_calls > self.per_brand_call_cap:
            raise ValueError("per-brand call cap cannot fit the expected brand graph")
        packet_tokens = (self.evidence_provider_packet_bytes + 3) // 4 + 1_000
        expected_input_tokens = packet_tokens + expected_batches * (
            packet_tokens + packet_tokens + self.editor_max_tokens
        )
        if expected_input_tokens > self.per_brand_input_token_cap:
            raise ValueError("per-brand input cap cannot fit the expected brand graph")
        expected_output_tokens = self.rank_max_tokens + expected_batches * (
            self.editor_max_tokens + self.critic_max_tokens
        )
        if expected_output_tokens > self.per_brand_output_token_cap:
            raise ValueError("per-brand output cap cannot fit the expected brand graph")
        expected_cost = (
            Decimal(expected_input_tokens) * self.per_brand_input_usd_per_million
            + Decimal(expected_output_tokens) * self.per_brand_output_usd_per_million
        ) / Decimal(1_000_000)
        if expected_cost > self.per_brand_cost_cap_usd:
            raise ValueError("per-brand dollar cap cannot fit the expected brand graph")
        calls_per_hour = sum(
            Decimal(expected_calls * 60) / Decimal(self.cadence_minutes[window])
            for window in windows
        )
        drain_utilization = (
            calls_per_hour
            * self.per_brand_p95_latency_seconds
            / Decimal(3600 * self.per_brand_worker_concurrency)
        )
        max_utilization = Decimal("0.75") if self.provider == "deepinfra" else Decimal(1)
        if self.provider_calls_active and drain_utilization >= max_utilization:
            raise ValueError(
                "headline worker drain rate must exceed the configured arrival rate"
            )
        if (
            self.activation_state == "reviewed"
            and self.materiality_policy_version.strip().casefold().startswith("pending")
        ):
            raise ValueError(
                "reviewed headline activation requires a reviewed materiality policy"
            )
        if self.publication_source == "legacy_only" and (
            self.enqueue_enabled or self.provider_calls_enabled
        ):
            raise ValueError(
                "legacy-only headline rollback requires enqueue and provider calls disabled"
            )
        return self


class SynthesisConfig(BaseModel):
    """Fail-closed PostgreSQL worker controls for rich post synthesis."""

    provider: Literal["deepinfra"] = "deepinfra"
    base_url: str = DEEPINFRA_OPENAI_BASE_URL
    model: str = "google/gemma-4-31B-it-turbo"
    request_profile: Literal["gemma4_tagged"] = "gemma4_tagged"
    response_format: Literal["tagged_text"] = "tagged_text"
    prompt_version: str = Field(default="post-synthesis-direct-source-v3", max_length=64)
    output_schema_version: int = Field(default=2, ge=1, le=32)
    activation_state: Literal["pending", "owner_override", "reviewed"] = "pending"
    provider_calls_enabled: bool = False
    control_revision: str = Field(default="off-v1", min_length=1, max_length=64)
    batch_size: int = Field(default=5, ge=1, le=20)
    concurrency: int = Field(default=1, ge=1, le=20)
    poll_seconds: int = Field(default=2, ge=1, le=30)
    lease_seconds: int = Field(default=600, ge=30, le=900)
    timeout_seconds: int = Field(default=300, ge=5, le=300)
    max_attempts: int = Field(default=3, ge=1, le=5)
    # Historical name; synthesis enforces this as a character count on the full prompt.
    max_input_tokens_per_post: int = Field(default=32_000, ge=256, le=32_000)
    max_output_tokens_per_post: int = Field(default=1_024, ge=256, le=8_192)
    input_usd_per_million: Decimal = Field(default=Decimal("0.09"), ge=0)
    output_usd_per_million: Decimal = Field(default=Decimal("0.34"), ge=0)
    pricing_version: str = Field(
        default="deepinfra-gemma4-31b-standard-2026-09-18", min_length=1, max_length=96
    )
    demand_batch_limit: int = Field(default=20, ge=1, le=50)
    visible_expiry_minutes: int = Field(default=120, ge=15, le=1440)
    lookahead_expiry_minutes: int = Field(default=15, ge=1, le=120)
    prewarm_enabled: bool = False
    prewarm_per_cycle: int = Field(default=0, ge=0, le=10)

    @property
    def provider_calls_active(self) -> bool:
        return self.provider_calls_enabled and self.activation_state != "pending"

    @model_validator(mode="after")
    def _validate_route(self) -> SynthesisConfig:
        if self.concurrency > self.batch_size:
            raise ValueError("synthesis batch_size must be at least concurrency")
        if (
            self.provider != "deepinfra"
            or self.base_url.rstrip("/") != DEEPINFRA_OPENAI_BASE_URL
            or self.model != "google/gemma-4-31B-it-turbo"
            or self.request_profile != "gemma4_tagged"
            or self.response_format != "tagged_text"
        ):
            raise ValueError("synthesis provider route must match the selected direct Gemma route")
        if self.prewarm_enabled and self.prewarm_per_cycle < 1:
            raise ValueError("enabled synthesis prewarm requires a positive cap")
        if self.prewarm_per_cycle > self.demand_batch_limit:
            raise ValueError(
                "synthesis prewarm cap must not exceed demand batch limit"
            )
        if self.lease_seconds < self.timeout_seconds + 60:
            raise ValueError(
                "synthesis lease must exceed provider timeout by at least 60 seconds"
            )
        return self


class Config(BaseModel):
    enabled_models: list[str] = Field(min_length=1)
    daily_ceiling: int = Field(gt=0)
    apify_actor: str = "automation-lab/twitter-scraper"
    clustering: ClusteringConfig = ClusteringConfig()
    quote_tweets: QuoteTweetConfig = QuoteTweetConfig()
    metrics_refresh: MetricsRefreshConfig = MetricsRefreshConfig()
    search: SearchConfig = SearchConfig()
    discovery: DiscoveryConfig = DiscoveryConfig()
    targeted_extraction: TargetedExtractionConfig = TargetedExtractionConfig()
    official_company: OfficialCompanyConfig = OfficialCompanyConfig()
    cycle: CycleConfig = CycleConfig()
    harvest: HarvestConfig = HarvestConfig()
    llm: LlmConfig = LlmConfig()
    headline_narrative: HeadlineNarrativeConfig = HeadlineNarrativeConfig()
    synthesis: SynthesisConfig = SynthesisConfig()
    query_rot_streak_threshold: int = Field(default=3, ge=1)
    query_rot_streak_threshold_per_model: dict[str, int] = Field(default_factory=dict)
    review_reasons: list[str] = Field(
        default_factory=lambda: list(VALID_REVIEW_REASONS)
    )
    # Explicit degradation order mirrors config.yaml; list A stays last.
    # Group IDs come from policy and never encode a brand permanently.
    degraded_skip_order: list[Literal["A", "B1", "B2", "B3", "B4", "B5", "B6", "B7", "B8", "B9", "C1", "C2", "C3", "C4", "C5", "C6"]] = Field(
        default_factory=lambda: ["B9", "B8", "B7", "C6", "B6", "B5", "B4", "C5", "B3", "B2", "B1", "C4", "C3", "C2", "C1", "A"]
    )

    @model_validator(mode="after")
    def _validate_rare_targeted_extraction(self) -> Config:
        rare = self.discovery.rare_types
        targeted = self.targeted_extraction
        if rare.targeted_extraction_enabled and not rare.enabled:
            raise ValueError(
                "rare-types targeted extraction requires rare-types activation"
            )
        if rare.targeted_extraction_enabled and not targeted.enabled:
            raise ValueError(
                "rare-types targeted extraction requires the extraction lane"
            )
        if rare.targeted_extraction_enabled and not (
            1 <= targeted.max_calls_per_cycle <= 20
        ):
            raise ValueError(
                "rare-types targeted extraction requires a cap from 1 through 20"
            )
        return self
    # v1.7: x.com list ID for Call A (list-based fan-in). The list is
    # operator-managed (see v1.7 plan §"Operator manual step"). When
    # None, the pipeline runs in v1.6-compatible mode (per-brand
    # account calls) — this is a transitional affordance; v1.8 will
    # require the list unconditionally. See
    # docs/plans/2026-06-17-001-refactor-two-call-wide-net-translation-plan.md
    # §"Call A — list-based fan-in".
    x_monitor_list_id: int | None = None
    # v2 (plan 2026-07-11-001): unified per-cycle call specs. Replaces
    # the v1.7.x `call_c_specs:` field. Each entry is an XQuerySpec
    # (see x_monitor.query_plan.XQuerySpec). Empty brands + empty
    # co_occurrence = Call A (the curated X-list wide net, rendered
    # with the list ID below). Non-empty brands = Call C-body shape
    # (the legacy co-occurrence-constrained form). See KTD1 / KTD5
    # in docs/plans/2026-07-11-001-*.md.
    #
    # For backwards compatibility with v1.7.x config files that still
    # use the old field name, ``load_config`` normalizes the legacy
    # `call_c_specs:` block to `x_query_specs:` at parse time.
    x_query_specs: list[XQuerySpec] = Field(default_factory=list)
    # Retired v1.7-era alias — kept so legacy config files parse
    # cleanly. U4 (smoketest) removal is a future plan.
    call_c_specs: list[XQuerySpec] = Field(default_factory=list)
    # Plan 2026-07-13-002 U4: the wide-net B path's per-brand split.
    # Brands listed here MUST NOT also appear in any call_c_specs /
    # x_query_specs entry — the C specs already cover polysemous
    # brands (llama, mimo, moonshot_kimi, yi via C1; ernie, upstage
    # via C2) via the co-occurrence AND-filter, so listing them in B
    # is duplicate TwitterAPI credit spend with no recall gain. The
    # model_validator below emits a warning if a future config
    # reintroduces a dupe.
    call_b_groups: list[list[str]] = Field(default_factory=list)
    dashboard: DashboardConfig = DashboardConfig()

    @field_validator("x_query_specs")
    @classmethod
    def _validate_x_query_spec_call_ids(cls, v: list[XQuerySpec]) -> list[XQuerySpec]:
        """Reject duplicate call_ids -- they would share a cursor row and
        one call's advance would overwrite the other's, collapsing the
        second call's next window to a 1-minute overlap.

        For B/C specs the cursor key also includes the planner's brand
        placeholder (first brand or first wide_net_brand), so two specs
        with the same call_id but different first brands are technically
        distinct. We only flag the truly-colliding case where the first
        brand also matches (the empty-brands fallback to "*" is treated
        as a match for that spec).
        """

        def _placeholder(spec: XQuerySpec) -> str:
            if spec.is_wide_net and spec.wide_net_brands:
                return spec.wide_net_brands[0]
            return next(iter(spec.brands), "*") if spec.brands else "*"

        seen: dict[tuple[str, str], int] = {}
        for i, spec in enumerate(v):
            key = (spec.call_id, _placeholder(spec))
            if key in seen:
                raise ValueError(
                    f"duplicate call_id+brand_placeholder {key} in "
                    f"x_query_specs (at indices {seen[key]} and {i}). Two "
                    "specs sharing both will address the same call_state "
                    "row, and one's advance will overwrite the other's, "
                    "collapsing the second call's next window to a 1-minute "
                    "overlap (peer finding, 2026-07-27)."
                )
            seen[key] = i
        return v

    @field_validator("enabled_models")
    @classmethod
    def _validate_models(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("enabled_models must be non-empty (operator must opt in)")
        seen: set[str] = set()
        for m in v:
            if not isinstance(m, str) or not _NICKNAME_RE.fullmatch(m):
                raise ValueError(
                    f"enabled_models entry {m!r} must be a lowercase nickname "
                    "(letters, numbers, and underscores)"
                )
            if m in seen:
                raise ValueError(f"duplicate nickname '{m}' in enabled_models")
            seen.add(m)
        return v

    @field_validator("review_reasons")
    @classmethod
    def _validate_reasons(cls, v: list[str]) -> list[str]:
        for r in v:
            if r not in VALID_REVIEW_REASONS:
                raise ValueError(
                    f"unknown review_reason '{r}'. Known: {sorted(VALID_REVIEW_REASONS)}"
                )
        return v

    @field_validator("degraded_skip_order")
    @classmethod
    def _validate_skip_order(cls, v: list[str]) -> list[str]:
        # Plan 2026-07-11-002 (U3): skip-order keys on call_ids now
        # (the legacy Q IDs are no longer valid here).
        if set(v) != set(VALID_CALL_IDS):
            raise ValueError(
                f"degraded_skip_order must contain exactly {list(VALID_CALL_IDS)}, got {v}"
            )
        if len(v) != len(VALID_CALL_IDS):
            raise ValueError(f"degraded_skip_order has duplicates: {v}")
        return v

    @model_validator(mode="after")
    def _warn_on_call_b_call_c_duplicates(self) -> "Config":
        """Plan 2026-07-13-002 U4: surface a warning when a brand
        appears in BOTH call_b_groups AND any x_query_specs / call_c_specs
        entry.

        The C specs cover polysemous brands (llama, mimo, moonshot_kimi,
        yi via C1; ernie, upstage via C2) via the co-occurrence
        AND-filter, so they should not also appear in the wide-net B
        path — that's duplicate TwitterAPI credit spend on the same
        recall. The validator emits logging.warning (NOT raise) so
        operators can override for A/B comparison runs.

        Reads x_query_specs (the v2 field) AND call_c_specs (the v1.7
        legacy alias) so legacy configs that still use call_c_specs:
        also get checked."""
        c_brands: set[str] = set()
        for spec in self.x_query_specs:
            c_brands.update((spec.brands or {}).keys())
        for spec in self.call_c_specs:
            c_brands.update((spec.brands or {}).keys())
        b_brands: set[str] = set()
        for group in self.call_b_groups:
            b_brands.update(group)
        dupes = sorted(b_brands & c_brands)
        if dupes:
            logging.warning(
                "call_b_groups shares %d brands with x_query_specs/"
                "call_c_specs: %s. The C specs already cover these via "
                "co-occurrence; removing them from B halves TwitterAPI "
                "credit spend on the wide-net path with no recall "
                "loss. See plan 2026-07-13-002 U4.",
                len(dupes),
                dupes,
            )
        return self

    @field_validator("query_rot_streak_threshold_per_model")
    @classmethod
    def _validate_rot_per_model(cls, v: dict[str, int]) -> dict[str, int]:
        for m, t in v.items():
            if t < 1:
                raise ValueError(
                    f"query_rot_streak_threshold_per_model[{m}] must be >= 1, got {t}"
                )
        return v

    @model_validator(mode="after")
    def _validate_rot_override_models(self) -> Config:
        """Per-brand overrides must belong to this config instance.

        This intentionally does not consult ``KNOWN_MODELS``. A newly
        onboarded brand is valid as soon as its nickname is enabled here.
        """
        unknown = sorted(
            set(self.query_rot_streak_threshold_per_model) - set(self.enabled_models)
        )
        if unknown:
            raise ValueError(
                "query_rot_streak_threshold_per_model contains brands not enabled "
                f"in this config: {unknown}"
            )
        return self


def load_config(path: Path) -> Config:
    """Load and validate config.yaml. Raises ValidationError on bad input."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return Config.model_validate(raw)
    # Plan 2026-07-11-001 renamed `call_c_specs:` to `x_query_specs:` in
    # config.yaml. Older config files may still use the old key — copy
    # it into the new key when present so the Config model loads
    # regardless of which name the operator has.
    if "x_query_specs" not in raw and "call_c_specs" in raw:
        raw = {**raw, "x_query_specs": raw["call_c_specs"]}
    # Plan 2026-07-13-002 U4: same rename handling for call_b_groups.
    # Legacy v1.7.x config files may also carry this under a different
    # shape — pass through as-is when the key is present.
    # Role-specific environment values may fill omitted/null Config.llm
    # fields. Non-null YAML values remain authoritative, so shared provider
    # environment variables cannot redirect scheduled enrichment.
    import os

    official_overrides = {
        name: os.environ['X_MONITOR_OFFICIAL_COMPANY_' + name.upper()]
        for name in OfficialCompanyConfig.model_fields
        if 'X_MONITOR_OFFICIAL_COMPANY_' + name.upper() in os.environ
    }
    if official_overrides:
        raw['official_company'] = {**(raw.get('official_company') or {}), **official_overrides}

    # Operational handoff controls use this single validated configuration
    # path. Stage capacities remain checked-in values, not ambient overrides.
    enrichment_controls = {
        field: os.environ[name]
        for field, name in {
            "mode": "X_MONITOR_ENRICHMENT_MODE",
            "provider_calls_active": "X_MONITOR_ENRICHMENT_PROVIDER_CALLS_ACTIVE",
            "budget_window_id": "X_MONITOR_ENRICHMENT_BUDGET_WINDOW_ID",
        }.items() if name in os.environ
    }
    if enrichment_controls:
        harvest = raw.get("harvest") or {}
        raw["harvest"] = {**harvest, "enrichment": {
            **(harvest.get("enrichment") or {}), **enrichment_controls,
        }}

    raw_llm = raw.get("llm", {}) if isinstance(raw.get("llm"), dict) else {}
    env_llm_overrides = {
        k: v
        for k, v in {
            "translator_model": os.environ.get("X_MONITOR_TRANSLATOR_MODEL"),
            "translator_provider": os.environ.get("X_MONITOR_TRANSLATOR_PROVIDER"),
            "translator_deepinfra_request_profile": os.environ.get(
                "X_MONITOR_TRANSLATOR_DEEPINFRA_REQUEST_PROFILE"
            ),
            "classifier_model": os.environ.get("X_MONITOR_CLASSIFIER_MODEL"),
            "classifier_provider": os.environ.get("X_MONITOR_CLASSIFIER_PROVIDER"),
            "feed_catalog_mode": os.environ.get("X_MONITOR_FEED_CATALOG_MODE"),
            "backfill_catalog_mode": os.environ.get("X_MONITOR_BACKFILL_CATALOG_MODE"),
            "classifier_pipeline": os.environ.get("X_MONITOR_CLASSIFIER_PIPELINE"),
            "classifier_deepinfra_request_profile": os.environ.get(
                "X_MONITOR_CLASSIFIER_DEEPINFRA_REQUEST_PROFILE"
            ),
            "relevancy_model": os.environ.get("X_MONITOR_RELEVANCY_MODEL"),
            "signal_model": os.environ.get("X_MONITOR_SIGNAL_MODEL"),
            "translator_base_url": os.environ.get("X_MONITOR_TRANSLATOR_BASE_URL"),
            "classifier_base_url": os.environ.get("X_MONITOR_CLASSIFIER_BASE_URL"),
            "literal_translation_v2_enabled": os.environ.get(
                "X_MONITOR_LITERAL_TRANSLATION_V2_ENABLED"
            ),
        }.items()
        if v is not None
    }
    # Plan 2026-08-04-001: yaml wins over env, BUT a yaml `null` is
    # not "set" — it uses the role-specific env value when present and
    # otherwise the Pydantic default. Always filter nulls, including
    # when no role-specific env value exists.
    raw_llm_filtered = {k: v for k, v in raw_llm.items() if v is not None}
    if raw_llm or env_llm_overrides:
        merged_llm = {
            **env_llm_overrides,
            **raw_llm_filtered,
        }  # yaml wins over env (non-null only)
        raw = {**raw, "llm": merged_llm}
    raw_headline = (
        raw.get("headline_narrative", {})
        if isinstance(raw.get("headline_narrative"), dict)
        else {}
    )
    headline_env_names = {
        "provider": "X_MONITOR_HEADLINE_PROVIDER",
        "base_url": "X_MONITOR_HEADLINE_BASE_URL",
        "model": "X_MONITOR_HEADLINE_MODEL",
        "timeout_seconds": "X_MONITOR_HEADLINE_TIMEOUT_SECONDS",
        "prompt_version": "X_MONITOR_HEADLINE_PROMPT_VERSION",
        "publication_epoch": "X_MONITOR_HEADLINE_PUBLICATION_EPOCH",
        "activation_state": "X_MONITOR_HEADLINE_ACTIVATION_STATE",
        "serving_enabled": "X_MONITOR_HEADLINE_SERVING_ENABLED",
        "enqueue_enabled": "X_MONITOR_HEADLINE_ENQUEUE_ENABLED",
        "provider_calls_enabled": "X_MONITOR_HEADLINE_PROVIDER_CALLS_ENABLED",
        "publication_source": "X_MONITOR_HEADLINE_PUBLICATION_SOURCE",
        "legacy_fallback_enabled": "X_MONITOR_HEADLINE_LEGACY_FALLBACK_ENABLED",
        "control_revision": "X_MONITOR_HEADLINE_CONTROL_REVISION",
        "demand_shaping_enabled": "X_MONITOR_HEADLINE_DEMAND_SHAPING_ENABLED",
        "critic_risk_routing_enabled": "X_MONITOR_HEADLINE_CRITIC_RISK_ROUTING_ENABLED",
    }
    env_headline_overrides = {
        field: os.environ[env_name]
        for field, env_name in headline_env_names.items()
        if env_name in os.environ
    }
    raw_headline_filtered = {
        key: value for key, value in raw_headline.items() if value is not None
    }
    if raw_headline or env_headline_overrides:
        raw = {
            **raw,
            "headline_narrative": {
                **env_headline_overrides,
                **raw_headline_filtered,
            },
        }
    raw_synthesis = (
        raw.get("synthesis", {})
        if isinstance(raw.get("synthesis"), dict)
        else {}
    )
    synthesis_env_names = {
        "activation_state": "X_MONITOR_SYNTHESIS_ACTIVATION_STATE",
        "provider_calls_enabled": "X_MONITOR_SYNTHESIS_PROVIDER_CALLS_ENABLED",
        "control_revision": "X_MONITOR_SYNTHESIS_CONTROL_REVISION",
        "prewarm_enabled": "X_MONITOR_SYNTHESIS_PREWARM_ENABLED",
        "prewarm_per_cycle": "X_MONITOR_SYNTHESIS_PREWARM_PER_CYCLE",
    }
    env_synthesis_overrides = {
        field: os.environ[env_name]
        for field, env_name in synthesis_env_names.items()
        if env_name in os.environ
    }
    raw_synthesis_filtered = {
        key: value for key, value in raw_synthesis.items() if value is not None
    }
    if raw_synthesis or env_synthesis_overrides:
        raw = {
            **raw,
            "synthesis": {
                **env_synthesis_overrides,
                **raw_synthesis_filtered,
            },
        }

    # These lane switches are deliberate operational activation controls.
    # Unlike role/model values above, the checked-in config stays fail-closed
    # while a bounded staging job can explicitly open one lane. A truthy enable
    # is invalid outside staging: production needs a separately reviewed
    # Blueprint/config change, never a transient environment override. The
    # discovery caps are explicit so a trial cannot widen to every due query.
    activation_env_paths = {
        "X_MONITOR_DISCOVERY_JOBS_ENABLED": ("discovery", "jobs", "enabled"),
        "X_MONITOR_DISCOVERY_JOBS_PER_CYCLE_CALL_CEILING": (
            "discovery",
            "jobs",
            "per_cycle_call_ceiling",
        ),
        "X_MONITOR_DISCOVERY_JOBS_MAX_RESULTS": (
            "discovery",
            "jobs",
            "max_results",
        ),
        "X_MONITOR_DISCOVERY_JOBS_MAX_PAGES": (
            "discovery",
            "jobs",
            "max_pages",
        ),
        "X_MONITOR_DISCOVERY_PERSONNEL_ENABLED": (
            "discovery",
            "personnel",
            "enabled",
        ),
        "X_MONITOR_DISCOVERY_PERSONNEL_PER_CYCLE_CALL_CEILING": (
            "discovery",
            "personnel",
            "per_cycle_call_ceiling",
        ),
        "X_MONITOR_DISCOVERY_PERSONNEL_MAX_RESULTS": (
            "discovery",
            "personnel",
            "max_results",
        ),
        "X_MONITOR_DISCOVERY_PERSONNEL_MAX_PAGES": (
            "discovery",
            "personnel",
            "max_pages",
        ),
        "X_MONITOR_TARGETED_EXTRACTION_ENABLED": (
            "targeted_extraction",
            "enabled",
        ),
        "X_MONITOR_TARGETED_EXTRACTION_MAX_CALLS_PER_CYCLE": (
            "targeted_extraction",
            "max_calls_per_cycle",
        ),
        "X_MONITOR_SYNTHESIS_PREWARM_ENABLED": (
            "synthesis",
            "prewarm_enabled",
        ),
        "X_MONITOR_SYNTHESIS_PREWARM_PER_CYCLE": (
            "synthesis",
            "prewarm_per_cycle",
        ),
    }
    temporary_enable_names = frozenset(
        {
            "X_MONITOR_DISCOVERY_JOBS_ENABLED",
            "X_MONITOR_DISCOVERY_PERSONNEL_ENABLED",
            "X_MONITOR_TARGETED_EXTRACTION_ENABLED",
            "X_MONITOR_SYNTHESIS_PREWARM_ENABLED",
        }
    )
    truthy_values = frozenset({"1", "on", "t", "true", "y", "yes"})
    enabled_outside_staging = [
        env_name
        for env_name in temporary_enable_names
        if os.environ.get(env_name, "").strip().casefold() in truthy_values
    ]
    if (
        enabled_outside_staging
        and os.environ.get("X_MONITOR_DEPLOYMENT_ENVIRONMENT") != "staging"
    ):
        raise ValueError(
            "temporary Stage 1 activation requires "
            "X_MONITOR_DEPLOYMENT_ENVIRONMENT=staging"
        )
    for env_name, path_parts in activation_env_paths.items():
        if env_name not in os.environ:
            continue
        target = raw
        for part in path_parts[:-1]:
            child = target.get(part)
            if not isinstance(child, dict):
                child = {}
                target[part] = child
            target = child
        target[path_parts[-1]] = os.environ[env_name]

    # Rare-type collection has its own reviewed runtime activation tuple.  It
    # may run in either deployed environment, but never in an unlabelled/local
    # process.  The rare-scoped extraction switch intentionally supersedes the
    # old broad temporary enable flag without changing the configured cap.
    rare_activation_env_paths = {
        "X_MONITOR_RARE_TYPES_ENABLED": ("discovery", "rare_types", "enabled"),
        "X_MONITOR_RARE_TYPES_QUERY_PACK": ("discovery", "rare_types", "query_pack"),
        "X_MONITOR_RARE_TYPES_ASSESSMENT_PATH": (
            "discovery",
            "rare_types",
            "assessment_path",
        ),
        "X_MONITOR_RARE_TYPES_ASSESSMENT_DIGEST": (
            "discovery",
            "rare_types",
            "assessment_digest",
        ),
        "X_MONITOR_RARE_TYPES_HF_VERIFICATION_ENABLED": (
            "discovery",
            "rare_types",
            "product_verification_enabled",
        ),
        "X_MONITOR_RARE_TYPES_TARGETED_EXTRACTION_ENABLED": (
            "discovery",
            "rare_types",
            "targeted_extraction_enabled",
        ),
    }
    rare_runtime_enabled = (
        os.environ.get("X_MONITOR_RARE_TYPES_ENABLED", "").strip().casefold()
        in truthy_values
    )
    rare_targeted_extraction_enabled = (
        os.environ.get(
            "X_MONITOR_RARE_TYPES_TARGETED_EXTRACTION_ENABLED", ""
        )
        .strip()
        .casefold()
        in truthy_values
    )
    if rare_runtime_enabled:
        deployment_environment = os.environ.get(
            "X_MONITOR_DEPLOYMENT_ENVIRONMENT", ""
        ).strip()
        if deployment_environment not in {"staging", "production"}:
            raise ValueError(
                "rare-types activation requires "
                "X_MONITOR_DEPLOYMENT_ENVIRONMENT=staging or production"
            )
        if not rare_targeted_extraction_enabled:
            raise ValueError(
                "rare-types activation requires its targeted extraction switch"
            )
    for env_name, path_parts in rare_activation_env_paths.items():
        if env_name not in os.environ:
            continue
        target = raw
        for part in path_parts[:-1]:
            child = target.get(part)
            if not isinstance(child, dict):
                child = {}
                target[part] = child
            target = child
        target[path_parts[-1]] = os.environ[env_name]
    if rare_targeted_extraction_enabled:
        targeted = raw.get("targeted_extraction")
        if not isinstance(targeted, dict):
            targeted = {}
            raw["targeted_extraction"] = targeted
        targeted["enabled"] = True
    try:
        return Config.model_validate(raw)
    except ValidationError:
        raise
