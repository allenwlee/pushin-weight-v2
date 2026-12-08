"""Bounded orchestration for one committed harvest completion envelope."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from decimal import ROUND_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from django.db import close_old_connections, connection, transaction
from django.utils import timezone

from core.models import (
    BrandTrendNarrative,
    TrendNarrativeProviderCall,
    TrendNarrativeRun,
    TrendNarrativeVisibleRun,
    TrendNarrativeWorkSlot,
)
from monitor.trend_narrative_candidates import (
    EvidenceSelectionPolicy,
    build_editor_batches,
    build_trend_analysis_snapshot,
    project_provider_packet,
)
from monitor.trend_narrative_constants import (
    HOUR_SOURCE_PREFIX,
    HOURLY_WORKFLOW,
    hourly_runtime_enabled,
    hourly_source_slot,
)
from monitor.trend_narrative_demand import (
    eligible_demand_exists,
    mark_run_demands_satisfied,
    select_demanded_snapshot,
)
from monitor.trend_narrative_facts import (
    ALLOWED_TREND_WINDOWS,
    TrendFactThresholds,
)
from monitor.trend_narrative_generation import (
    HeadlineGenerationError,
    build_per_brand_critic_request,
    build_per_brand_editor_request,
    build_per_brand_rank_request,
    execute_per_brand_provider_request,
    provider_request_for_budget,
    validate_per_brand_critic_response,
    validate_per_brand_editor_response,
    validate_per_brand_rank_response,
)
from monitor.trend_narrative_lifecycle import (
    activate_trend_narrative_run,
    claim_trend_narrative_provider_call,
    complete_trend_narrative_provider_call,
    expire_sent_trend_narrative_provider_call,
    fail_trend_narrative_provider_call,
    mark_trend_narrative_provider_call_ambiguous,
    mark_trend_narrative_provider_call_sent,
    prepare_brand_trend_narrative,
    reserve_trend_narrative_provider_call,
)
from x_monitor.config import HeadlineNarrativeConfig, load_config

logger = logging.getLogger(__name__)


class _PerBrandBudgetExceeded(RuntimeError):
    """Internal control-flow signal raised before an over-budget transport."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _load_config() -> HeadlineNarrativeConfig:
    return load_config(Path("config.yaml")).headline_narrative


def _thresholds(config: HeadlineNarrativeConfig) -> TrendFactThresholds:
    return TrendFactThresholds(
        min_posts=config.min_posts,
        min_authors=config.min_authors,
        contested_ratio=config.contested_ratio,
        minimum_coverage=config.minimum_coverage,
        long_window_allowance_bps=config.long_window_allowance_bps,
        surging_ratio=config.surging_ratio,
        rising_ratio=config.rising_ratio,
        steady_ratio=config.steady_ratio,
        episode_peak_ratio=config.episode_peak_ratio,
    )


def _evidence_policy(
    config: HeadlineNarrativeConfig,
) -> EvidenceSelectionPolicy:
    return EvidenceSelectionPolicy(
        version=config.evidence_policy_version,
        reservoir_rank_limit=config.evidence_reservoir_rank_limit,
        floor=config.evidence_floor,
        lead_ceiling=config.evidence_lead_ceiling,
        comparison_ceiling=config.evidence_comparison_ceiling,
        excerpt_characters=config.evidence_excerpt_characters,
        provider_packet_bytes=config.evidence_provider_packet_bytes,
    )


def _validate_envelope(envelope: dict[str, Any]) -> tuple[str, datetime]:
    if not isinstance(envelope, dict) or envelope.get("schema_version") != 1:
        raise ValueError("invalid trend narrative envelope schema")
    if envelope.get("dry_run") is not False:
        raise ValueError("dry-run harvests cannot generate narratives")
    if envelope.get("outcome") not in {"completed", "degraded"}:
        raise ValueError("ineligible harvest outcome")
    source_cycle_id = str(envelope.get("source_cycle_id") or "")
    if not source_cycle_id or len(source_cycle_id) > 128:
        raise ValueError("invalid source cycle id")
    raw_completed_at = str(envelope.get("completed_at") or "")
    try:
        completed_at = datetime.fromisoformat(raw_completed_at)
    except ValueError as exc:
        raise ValueError("invalid envelope completion time") from exc
    if completed_at.tzinfo is None or completed_at.utcoffset() is None:
        raise ValueError("envelope completion time must be timezone-aware")
    return source_cycle_id, completed_at.astimezone(UTC)


# U4 durable per-brand graph.  The legacy shared-headline helper above stays
# importable for historical rows, but the production Celery entrypoint calls
# this graph.  A provider call is always reserved and marked sent before the
# one transport below; a redelivery can therefore only observe a terminal or
# leased row and cannot issue a second request.


def reconcile_per_brand_trend_narratives(
    envelope: dict[str, Any], *, now: datetime | None = None, enqueue=None
) -> dict[str, Any]:
    """Schedule bounded durable work for one harvest envelope and ready runs."""
    source_cycle_id, facts_as_of = _validate_envelope(envelope)
    config = _load_config()
    current = now or timezone.now()
    if current > facts_as_of + timedelta(seconds=config.task_expiry_seconds):
        return {"status": "expired", "transport_started": 0, "scheduled": 0}
    if not config.provider_calls_active:
        return {"status": "provider_disabled", "transport_started": 0, "scheduled": 0}
    enqueue = enqueue or _enqueue_per_brand_stage
    scheduled = 0
    for window_days in sorted(ALLOWED_TREND_WINDOWS):
        if config.demand_shaping_enabled and not eligible_demand_exists(
            window_days=window_days, now=current
        ):
            continue
        scheduled += _coalesce_window_envelope(
            window_days=window_days,
            source_cycle_id=source_cycle_id,
            facts_as_of=facts_as_of,
            config=config,
            now=current,
            enqueue=enqueue,
        )
    return {
        "status": "reconciled",
        "transport_started": 0,
        "scheduled": scheduled,
    }


def reconcile_hourly_finance_summary(slot, *, now=None, enqueue=None):
    from monitor.trend_narrative_coverage import latest_trend_facts_cutoff

    current = now or timezone.now()
    if slot.tzinfo is None or slot.minute or slot.second or slot.microsecond:
        raise ValueError("hourly Finance slot must be a timezone-aware hour")
    observed_at = slot + timedelta(minutes=10)
    if not observed_at <= current < slot + timedelta(hours=1):
        return {"status": "expired", "scheduled": 0}
    config = _load_config()
    if not hourly_runtime_enabled() or not config.provider_calls_active:
        return {"status": "provider_disabled", "scheduled": 0}
    cutoff = latest_trend_facts_cutoff(observed_at)
    if cutoff is None:
        return {"status": "no_collection_receipt", "scheduled": 0}
    source = f"{HOUR_SOURCE_PREFIX}{int(slot.timestamp())}"
    enqueue_fn = enqueue or _enqueue_per_brand_stage
    scheduled = 0
    errors: list[dict[str, Any]] = []
    for window in sorted(ALLOWED_TREND_WINDOWS):
        try:
            scheduled += _coalesce_window_envelope(
                window_days=window,
                source_cycle_id=source,
                facts_as_of=cutoff,
                config=config,
                now=current,
                enqueue=enqueue_fn,
            )
        except Exception as exc:
            logger.exception(
                "hourly finance trend summary reconcile failed window=%s slot=%s",
                window,
                slot.isoformat(),
            )
            errors.append(
                {
                    "window_days": window,
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                }
            )
    result: dict[str, Any] = {"status": "reconciled", "scheduled": scheduled}
    if errors:
        result["errors"] = errors
    return result


def _refresh_idle_db_connections() -> None:
    """Release idle connections in standalone CLI runs without disrupting test transactions."""
    if connection.get_autocommit() and not connection.in_atomic_block:
        close_old_connections()


def run_hourly_finance_summary(
    slot: datetime, *, now: datetime | None = None, max_steps: int = 500
) -> dict[str, Any]:
    """Run one hourly Finance Trend Summary slot end-to-end in-process without Celery."""
    snapshots: list[dict[str, Any]] = []
    work: list[tuple[str, dict[str, Any]]] = []

    def local_enqueue(kind: str, **kwargs: Any) -> None:
        if kind == "snapshot":
            snapshots.append(kwargs)
        else:
            work.append((kind, kwargs))

    reconcile = reconcile_hourly_finance_summary(slot, now=now, enqueue=local_enqueue)
    errors: list[dict[str, Any]] = list(reconcile.get("errors") or [])
    counts = {"snapshots": 0, "stages": 0, "finalized": 0}
    steps = 0
    while (work or snapshots) and steps < max_steps:
        _refresh_idle_db_connections()
        if work:
            kind, kwargs = work.pop(0)
        else:
            kind, kwargs = "snapshot", snapshots.pop(0)
        steps += 1
        try:
            if kind == "snapshot":
                facts_as_of = kwargs["facts_as_of"]
                if isinstance(facts_as_of, str):
                    facts_as_of = datetime.fromisoformat(facts_as_of)
                initialize_per_brand_snapshot(
                    source_cycle_id=str(kwargs["source_cycle_id"]),
                    window_days=int(kwargs["window_days"]),
                    facts_as_of=facts_as_of,
                    owner=str(kwargs.get("owner") or ""),
                    fence=int(kwargs.get("fence") or 0),
                    now=now,
                    enqueue=local_enqueue,
                )
                counts["snapshots"] += 1
            elif kind == "stage":
                execute_per_brand_stage(
                    int(kwargs["call_id"]),
                    owner=str(kwargs.get("owner") or ""),
                    fence=int(kwargs.get("fence") or 0),
                    now=now,
                    enqueue=local_enqueue,
                )
                counts["stages"] += 1
            elif kind == "finalize":
                if finalize_per_brand_run(
                    int(kwargs["run_id"]), now=now, enqueue=local_enqueue
                ):
                    counts["finalized"] += 1
            else:
                raise ValueError(f"unsupported trend narrative stage kind: {kind}")
        except Exception as exc:
            logger.exception(
                "hourly finance trend summary step failed kind=%s kwargs=%s",
                kind,
                kwargs,
            )
            errors.append(
                {
                    "kind": kind,
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                }
            )
    remaining = len(work) + len(snapshots)
    if remaining:
        errors.append(
            {
                "kind": "drain",
                "error_type": "StepLimitExceeded",
                "message": f"max_steps={max_steps} reached with {remaining} pending items",
            }
        )
    return {
        "status": reconcile["status"],
        "slot": slot.isoformat(),
        "scheduled": int(reconcile.get("scheduled") or 0),
        "steps": steps,
        **counts,
        "errors": errors,
    }


def initialize_per_brand_snapshot(
    *,
    source_cycle_id: str,
    window_days: int,
    facts_as_of: datetime,
    owner: str = "",
    fence: int = 0,
    now: datetime | None = None,
    enqueue=None,
) -> TrendNarrativeRun | None:
    """Create one immutable run and resolve no-content/data-quality rows."""
    current = now or timezone.now()
    slot_time = hourly_source_slot(source_cycle_id)
    if hourly_runtime_enabled() != (slot_time is not None):
        return None
    if slot_time and current >= slot_time + timedelta(hours=1):
        return None
    if not _owns_snapshot_slot(
        window_days=window_days,
        source_cycle_id=source_cycle_id,
        facts_as_of=facts_as_of,
        owner=owner,
        fence=fence,
        now=current,
    ):
        return None
    existing = TrendNarrativeRun.objects.filter(
        source_cycle_id=source_cycle_id, window_days=window_days
    ).first()
    if existing is not None:
        _attach_run_to_work_slot(existing)
        _reconcile_run(
            existing,
            config=_load_config(),
            now=current,
            enqueue=enqueue or _enqueue_per_brand_stage,
        )
        return existing
    config = _load_config()
    snapshot_options = {"thresholds": _thresholds(config), "evidence_policy": _evidence_policy(config)}
    if slot_time:
        from monitor.trend_narrative_hourly_snapshot import build_hourly_snapshot

        snapshot = build_hourly_snapshot(
            window_days, as_of=facts_as_of, observed_at=now,
            **snapshot_options,
        )
    else:
        snapshot = build_trend_analysis_snapshot(
            window_days, as_of=facts_as_of, brand_cap=config.per_brand_expected_max_brands,
            **snapshot_options,
        )
        if config.demand_shaping_enabled:
            snapshot = select_demanded_snapshot(snapshot, config=config, now=current)
    dossiers = list(snapshot.get("dossiers") or [])
    manifest = [str(row["brand_key"]) for row in dossiers]
    with transaction.atomic():
        run, created = TrendNarrativeRun.objects.get_or_create(
            source_cycle_id=source_cycle_id,
            window_days=window_days,
            defaults={
                "workflow_key": HOURLY_WORKFLOW if slot_time else "brand-window",
                "interval": slot_time,
                "workflow_version": hashlib.sha256(config.model_dump_json().encode()).hexdigest(),
                "scope_key": f"{HOURLY_WORKFLOW if slot_time else 'trend-window'}:{window_days}",
                "config_snapshot": config.model_dump(mode="json"),
                "facts_as_of": facts_as_of,
                "packet_schema_version": int(
                    snapshot.get("packet_schema_version") or 3
                ),
                "snapshot": snapshot,
                "brand_manifest": manifest,
                "internal_order": manifest if slot_time else sorted(manifest, key=str.casefold),
            },
        )
        slot = TrendNarrativeWorkSlot.objects.select_for_update().get(
            window_days=window_days
        )
        if (
            slot.active_source_cycle_id != source_cycle_id
            or slot.active_facts_as_of != facts_as_of
        ):
            return None
        slot.active_run = run
        slot.snapshot_claim_owner = ""
        slot.snapshot_claim_fence = 0
        slot.snapshot_claimed_at = None
        slot.snapshot_claim_expires_at = None
        slot.save(
            update_fields=[
                "active_run",
                "snapshot_claim_owner",
                "snapshot_claim_fence",
                "snapshot_claimed_at",
                "snapshot_claim_expires_at",
                "updated_at",
            ]
        )
    if not created:
        return run
    expected_calls = (0 if slot_time else 1) + 2 * (
        (
            len([d for d in dossiers if d.get("outcome") == "narrative_eligible"])
            + config.per_brand_batch_size
            - 1
        )
        // config.per_brand_batch_size
    )
    if not slot_time and expected_calls > config.per_brand_call_cap:
        _suspend_run(
            run,
            reason="call_cap",
            config=config,
            now=current,
            enqueue=enqueue or _enqueue_per_brand_stage,
        )
        return run
    _reconcile_run(
        run, config=config, now=current, enqueue=enqueue or _enqueue_per_brand_stage
    )
    return run


def _coalesce_window_envelope(
    *,
    window_days: int,
    source_cycle_id: str,
    facts_as_of: datetime,
    config: HeadlineNarrativeConfig,
    now: datetime,
    enqueue,
) -> int:
    """Keep one active cutoff and replace only the one newer queued cutoff."""
    hourly = hourly_source_slot(source_cycle_id)
    snapshot_job: dict[str, Any] | None = None
    active_run: TrendNarrativeRun | None = None
    with transaction.atomic():
        TrendNarrativeWorkSlot.objects.get_or_create(window_days=window_days)
        slot = (
            TrendNarrativeWorkSlot.objects.select_for_update(of=("self",))
            .select_related("active_run")
            .get(window_days=window_days)
        )
        if slot.active_run is not None and slot.active_run.status in {
            TrendNarrativeRun.Status.ACTIVE,
            TrendNarrativeRun.Status.SUPERSEDED,
            TrendNarrativeRun.Status.SUSPENDED,
        }:
            _promote_or_clear_slot(slot)
        if hourly:
            active_hour = hourly_source_slot(slot.active_source_cycle_id)
            if slot.queued_source_cycle_id and hourly_source_slot(slot.queued_source_cycle_id) is None:
                slot.queued_source_cycle_id = ""
                slot.queued_facts_as_of = None
            if slot.active_source_cycle_id and (
                active_hour is None or (active_hour < hourly and slot.active_run_id is None)
            ):
                _promote_or_clear_slot(slot)
        same_active_source = (
            slot.active_source_cycle_id == source_cycle_id
            and slot.active_facts_as_of == facts_as_of
        )
        same_queued_source = (
            slot.queued_source_cycle_id == source_cycle_id
            and slot.queued_facts_as_of == facts_as_of
        )
        cadence_suppressed = False
        if not hourly and not same_active_source and not same_queued_source:
            cutoffs = [
                cutoff
                for cutoff in (slot.active_facts_as_of, slot.queued_facts_as_of)
                if cutoff is not None
            ]
            latest_run_cutoff = (
                TrendNarrativeRun.objects.filter(window_days=window_days)
                .order_by("-facts_as_of")
                .values_list("facts_as_of", flat=True)
                .first()
            )
            if latest_run_cutoff is not None:
                cutoffs.append(latest_run_cutoff)
            if cutoffs and facts_as_of < max(cutoffs) + timedelta(
                minutes=config.cadence_minutes[window_days]
            ):
                cadence_suppressed = True
        if not cadence_suppressed:
            if not slot.active_source_cycle_id:
                slot.active_source_cycle_id = source_cycle_id
                slot.active_facts_as_of = facts_as_of
            elif (
                source_cycle_id != slot.active_source_cycle_id
                and (
                    hourly > hourly_source_slot(slot.active_source_cycle_id)
                    and (not slot.queued_source_cycle_id or hourly > hourly_source_slot(slot.queued_source_cycle_id))
                    if hourly else facts_as_of > slot.active_facts_as_of and (
                        slot.queued_facts_as_of is None or facts_as_of > slot.queued_facts_as_of
                    )
                )
            ):
                slot.queued_source_cycle_id = source_cycle_id
                slot.queued_facts_as_of = facts_as_of
        if slot.active_run_id is None:
            snapshot_job = _claim_snapshot_slot(slot, config=config, now=now)
        else:
            active_run = slot.active_run
        slot.save()
    scheduled = 0
    if snapshot_job is not None:
        try:
            enqueue("snapshot", **snapshot_job)
            scheduled += 1
        except Exception:
            logger.exception(
                "trend narrative snapshot broker handoff failed window=%s",
                window_days,
            )
    if active_run is not None and active_run.status in {
        TrendNarrativeRun.Status.PREPARING,
        TrendNarrativeRun.Status.TERMINAL,
    }:
        scheduled += _reconcile_run(active_run, config=config, now=now, enqueue=enqueue)
    return scheduled


def _claim_snapshot_slot(
    slot: TrendNarrativeWorkSlot,
    *,
    config: HeadlineNarrativeConfig,
    now: datetime,
) -> dict[str, Any] | None:
    """Claim an unbuilt active snapshot before its best-effort broker handoff."""
    if not slot.active_source_cycle_id or slot.active_facts_as_of is None:
        return None
    if (
        slot.snapshot_claim_expires_at is not None
        and slot.snapshot_claim_expires_at > now
    ):
        return None
    slot.snapshot_claim_fence += 1
    slot.snapshot_claim_owner = (
        f"snapshot:{slot.window_days}:{slot.snapshot_claim_fence}"
    )[:128]
    slot.snapshot_claimed_at = now
    slot.snapshot_claim_expires_at = now + timedelta(seconds=config.lease_seconds)
    return {
        "source_cycle_id": slot.active_source_cycle_id,
        "window_days": slot.window_days,
        "facts_as_of": slot.active_facts_as_of.isoformat(),
        "owner": slot.snapshot_claim_owner,
        "fence": slot.snapshot_claim_fence,
    }


def _owns_snapshot_slot(
    *,
    window_days: int,
    source_cycle_id: str,
    facts_as_of: datetime,
    owner: str,
    fence: int,
    now: datetime,
) -> bool:
    """Validate the durable snapshot handoff, with a direct-test adoption path."""
    with transaction.atomic():
        TrendNarrativeWorkSlot.objects.get_or_create(window_days=window_days)
        slot = TrendNarrativeWorkSlot.objects.select_for_update().get(
            window_days=window_days
        )
        if not owner and not fence:
            if not slot.active_source_cycle_id:
                slot.active_source_cycle_id = source_cycle_id
                slot.active_facts_as_of = facts_as_of
                slot.save()
            return (
                slot.active_source_cycle_id == source_cycle_id
                and slot.active_facts_as_of == facts_as_of
            )
        return (
            slot.active_source_cycle_id == source_cycle_id
            and slot.active_facts_as_of == facts_as_of
            and slot.snapshot_claim_owner == owner
            and slot.snapshot_claim_fence == fence
            and slot.snapshot_claim_expires_at is not None
            and slot.snapshot_claim_expires_at >= now
        )


def _attach_run_to_work_slot(run: TrendNarrativeRun) -> None:
    """Repair a committed run whose task died before attaching its work slot."""
    with transaction.atomic():
        TrendNarrativeWorkSlot.objects.get_or_create(window_days=run.window_days)
        slot = TrendNarrativeWorkSlot.objects.select_for_update().get(
            window_days=run.window_days
        )
        if not slot.active_source_cycle_id:
            slot.active_source_cycle_id = run.source_cycle_id
            slot.active_facts_as_of = run.facts_as_of
        if (
            slot.active_source_cycle_id == run.source_cycle_id
            and slot.active_facts_as_of == run.facts_as_of
        ):
            slot.active_run = run
            slot.snapshot_claim_owner = ""
            slot.snapshot_claim_fence = 0
            slot.snapshot_claimed_at = None
            slot.snapshot_claim_expires_at = None
            slot.save()


def _promote_or_clear_slot(slot: TrendNarrativeWorkSlot) -> None:
    """Promote the latest queued cutoff or make the window idle."""
    if slot.queued_source_cycle_id:
        slot.active_source_cycle_id = slot.queued_source_cycle_id
        slot.active_facts_as_of = slot.queued_facts_as_of
    else:
        slot.active_source_cycle_id = ""
        slot.active_facts_as_of = None
    slot.active_run = None
    slot.snapshot_claim_owner = ""
    slot.snapshot_claim_fence = 0
    slot.snapshot_claimed_at = None
    slot.snapshot_claim_expires_at = None
    slot.queued_source_cycle_id = ""
    slot.queued_facts_as_of = None


def _complete_work_slot(
    run: TrendNarrativeRun,
    *,
    config: HeadlineNarrativeConfig,
    now: datetime,
    enqueue,
) -> int:
    """Release one terminal run and durably hand off its latest queued cutoff."""
    snapshot_job: dict[str, Any] | None = None
    with transaction.atomic():
        slot = (
            TrendNarrativeWorkSlot.objects.select_for_update()
            .filter(window_days=run.window_days)
            .first()
        )
        if slot is None or (
            slot.active_run_id not in {None, run.pk}
            or slot.active_source_cycle_id != run.source_cycle_id
        ):
            return 0
        _promote_or_clear_slot(slot)
        if slot.active_source_cycle_id:
            snapshot_job = _claim_snapshot_slot(slot, config=config, now=now)
        slot.save()
    if snapshot_job is None:
        return 0
    try:
        enqueue("snapshot", **snapshot_job)
    except Exception:
        logger.exception(
            "trend narrative promoted snapshot handoff failed window=%s",
            run.window_days,
        )
        return 0
    return 1


def _suspend_run(
    run: TrendNarrativeRun,
    *,
    reason: str,
    config: HeadlineNarrativeConfig,
    now: datetime,
    enqueue,
) -> None:
    """Persist a pre-send budget stop and release the window for newer work."""
    if run.workflow_key == HOURLY_WORKFLOW:
        with transaction.atomic():
            locked = TrendNarrativeRun.objects.select_for_update().get(pk=run.pk)
            if locked.status != TrendNarrativeRun.Status.PREPARING:
                return
            done = set(
                locked.brand_narratives.values_list("brand_key_snapshot", flat=True)
            )
            for dossier in locked.snapshot["dossiers"]:
                if dossier["brand_key"] in done:
                    continue
                outcome = dossier.get("outcome")
                if outcome == "narrative_eligible":
                    status = BrandTrendNarrative.Status.HELD
                    error_code = reason
                elif outcome == "no_content":
                    status = BrandTrendNarrative.Status.NO_CONTENT
                    error_code = outcome
                else:
                    status = BrandTrendNarrative.Status.DATA_QUALITY_UNAVAILABLE
                    error_code = (
                        outcome
                        if outcome == "observed_count"
                        else dossier.get("outcome_reason") or outcome or status
                    )
                _prepare_outcome(
                    locked,
                    dossier,
                    status=status,
                    now=now,
                    error_code=error_code,
                )
            locked.status = TrendNarrativeRun.Status.TERMINAL
            locked.save(update_fields=["status", "updated_at"])
        enqueue("finalize", run_id=run.pk)
        return
    with transaction.atomic():
        locked = TrendNarrativeRun.objects.select_for_update().get(pk=run.pk)
        if locked.status != TrendNarrativeRun.Status.PREPARING:
            return
        locked.status = TrendNarrativeRun.Status.SUSPENDED
        locked.suspension_reason = reason[:64]
        locked.save(update_fields=["status", "suspension_reason", "updated_at"])
    _complete_work_slot(locked, config=config, now=now, enqueue=enqueue)


def execute_per_brand_stage(
    call_id: int,
    *,
    owner: str = "",
    fence: int = 0,
    now: datetime | None = None,
    enqueue=None,
) -> dict[str, Any]:
    """Execute exactly one rank, editor, or critic transport for a claimed call."""
    current = now or timezone.now()
    config = _load_config()
    next_enqueue = enqueue or _enqueue_per_brand_stage
    call = TrendNarrativeProviderCall.objects.select_related("run").get(pk=call_id)
    if hourly_runtime_enabled() != (call.run.workflow_key == HOURLY_WORKFLOW):
        _terminalize_expired_sent(call, now=current)
        return {"status": "workflow_inactive", "call_id": call_id}
    if call.run.workflow_key == HOURLY_WORKFLOW and current >= call.run.interval + timedelta(minutes=55):
        _reconcile_run(call.run, config=config, now=current, enqueue=next_enqueue)
        return {"status": "expired", "call_id": call_id}
    if not config.provider_calls_active:
        return {"status": "provider_disabled", "call_id": call_id}
    if owner and fence:
        claimed = (
            call
            if call.claim_owner == owner
            and call.claim_fence == fence
            and call.claim_expires_at
            and call.claim_expires_at >= current
            else None
        )
    else:
        owner = f"per-brand:{call.pk}"[:128]
        claimed = claim_trend_narrative_provider_call(
            call.pk, owner=owner, now=current, lease_seconds=config.lease_seconds
        )
    if claimed is None:
        return {"status": "not_claimed", "call_id": call_id}
    if not mark_trend_narrative_provider_call_sent(
        claimed.pk, owner=owner, fence=claimed.claim_fence, now=current
    ):
        return {"status": "claim_lost", "call_id": call_id}
    _refresh_idle_db_connections()
    try:
        response = execute_per_brand_provider_request(
            claimed.request_packet["provider_request"],
            config,
            telemetry_context={
                "call_id": claimed.pk,
                "run_id": str(claimed.run_id),
                "stage": claimed.stage,
                "batch_key": claimed.batch_key,
                "request_identity": claimed.request_identity,
            },
        )
    except HeadlineGenerationError as exc:
        _refresh_idle_db_connections()
        # Once sent, even a timeout is unknown rather than safely retryable.
        marker = (
            mark_trend_narrative_provider_call_ambiguous
            if not exc.transport_completed
            else fail_trend_narrative_provider_call
        )
        recorded = marker(
            claimed.pk,
            owner=owner,
            fence=claimed.claim_fence,
            error_code=exc.code,
            now=timezone.now(),
        )
        if recorded and exc.provider_usage is not None:
            usage = exc.provider_usage
            TrendNarrativeProviderCall.objects.filter(
                pk=claimed.pk,
                claim_owner=owner,
                claim_fence=claimed.claim_fence,
                state=TrendNarrativeProviderCall.State.FAILED,
            ).update(
                response_payload={"provider_usage": usage},
                input_tokens=int(usage.get("input_tokens") or 0),
                output_tokens=int(usage.get("output_tokens") or 0),
            )
        _reconcile_run(
            claimed.run,
            config=config,
            now=timezone.now(),
            enqueue=next_enqueue,
        )
        return {"status": "terminal_failure", "call_id": call_id}
    _refresh_idle_db_connections()
    payload = {
        "raw_text": response.raw_text,
        "input_tokens": response.input_tokens,
        "output_tokens": response.output_tokens,
        "latency_ms": response.latency_ms,
    }
    if response.provider_usage is not None:
        payload["provider_usage"] = response.provider_usage
    complete_trend_narrative_provider_call(
        claimed.pk,
        owner=owner,
        fence=claimed.claim_fence,
        response_hash=hashlib.sha256(response.raw_text.encode("utf-8")).hexdigest(),
        response_payload=payload,
        now=timezone.now(),
    )
    TrendNarrativeProviderCall.objects.filter(pk=claimed.pk).update(
        input_tokens=response.input_tokens,
        output_tokens=response.output_tokens,
        latency_ms=response.latency_ms,
    )
    _reconcile_run(
        claimed.run, config=config, now=timezone.now(), enqueue=next_enqueue
    )
    return {"status": "completed", "call_id": call_id}


def finalize_per_brand_run(
    run_id: int, *, now: datetime | None = None, enqueue=None
) -> bool:
    current = now or timezone.now()
    run = TrendNarrativeRun.objects.get(pk=run_id)
    if hourly_runtime_enabled() != (run.workflow_key == HOURLY_WORKFLOW):
        return False
    activated = activate_trend_narrative_run(run_id, now=current)
    completed = activated
    if not activated:
        visible = TrendNarrativeVisibleRun.objects.filter(
            window_days=run.window_days,
            facts_as_of__gte=run.facts_as_of,
        )
        if run.workflow_key == HOURLY_WORKFLOW:
            visible = visible.filter(run__workflow_key=HOURLY_WORKFLOW, run__interval__gte=run.interval)
        visible = visible.first()
        if visible is not None:
            with transaction.atomic():
                locked = TrendNarrativeRun.objects.select_for_update().get(pk=run_id)
                if locked.status in {
                    TrendNarrativeRun.Status.PREPARING,
                    TrendNarrativeRun.Status.TERMINAL,
                }:
                    locked.status = TrendNarrativeRun.Status.SUPERSEDED
                    locked.activated_at = current
                    locked.save(update_fields=["status", "activated_at", "updated_at"])
            completed = True
    if completed:
        if activated and run.workflow_key != HOURLY_WORKFLOW:
            mark_run_demands_satisfied(run, now=current)
        _complete_work_slot(
            run,
            config=_load_config(),
            now=current,
            enqueue=enqueue or _enqueue_per_brand_stage,
        )
    return completed


def _prepare_nonwriter_outcomes(run, *, now):
    done = set(run.brand_narratives.values_list("brand_key_snapshot", flat=True))
    for dossier in run.snapshot.get("dossiers", []):
        outcome = dossier.get("outcome")
        if dossier["brand_key"] in done or outcome == "narrative_eligible":
            continue
        status = (BrandTrendNarrative.Status.NO_CONTENT if outcome == "no_content"
                  else BrandTrendNarrative.Status.DATA_QUALITY_UNAVAILABLE)
        _prepare_outcome(run, dossier, status=status, now=now,
                         error_code=(outcome if outcome == "observed_count" else
                                     dossier.get("outcome_reason") or outcome or status))


def _reuse_hourly_outcomes(run, *, now):
    """Carry identical same-cutoff copy and its original citations into a new slot."""
    from monitor.trend_narrative_packet import project_dossier

    visible = TrendNarrativeVisibleRun.objects.select_related("run").filter(
        window_days=run.window_days, facts_as_of=run.facts_as_of,
        run__workflow_key=HOURLY_WORKFLOW, run__workflow_version=run.workflow_version,
        run__interval__lt=run.interval,
    ).first()
    if visible is None:
        return
    previous = {d["brand_key"]: d for d in visible.run.snapshot["dossiers"]}
    current = {d["brand_key"]: d for d in run.snapshot["dossiers"] if d["outcome"] == "narrative_eligible"}
    prior_outcomes = visible.run.brand_narratives.filter(
        brand_key_snapshot__in=current, status=BrandTrendNarrative.Status.APPROVED,
    ).prefetch_related("localized_texts__producing_call")
    for outcome in prior_outcomes:
        key = outcome.brand_key_snapshot
        dossier = current[key]
        if key not in previous or project_dossier(dossier) != project_dossier(previous[key]):
            continue
        texts = {text.locale: text for text in outcome.localized_texts.all()}
        japanese = texts.get("ja")
        producer = next((text.producing_call for text in texts.values() if text.producing_call_id), None)
        prepare_brand_trend_narrative(
            run=run, brand_key=key, brand_name_en=dossier["display_name_en"],
            brand_name_zh_cn=dossier["display_name_zh_cn"], status=outcome.status,
            attempted_at=now, verified_at=now, headline_en=outcome.headline_en,
            secondary_en=outcome.secondary_en, headline_zh_cn=outcome.headline_zh_cn,
            secondary_zh_cn=outcome.secondary_zh_cn, headline_ja=japanese.headline if japanese else "",
            secondary_ja=japanese.secondary if japanese else "", critic_decision=outcome.critic_decision,
            critic_review_state=outcome.critic_review_state, narrative_kind=outcome.narrative_kind,
            confidence=outcome.confidence, propositions=outcome.propositions, events=outcome.events,
            cited_fact_ids=outcome.cited_fact_ids, cited_evidence_ids=outcome.cited_evidence_ids,
            selected_evidence_packet=dossier["evidence"], final_critic_payload=outcome.final_critic_payload,
            producing_call=producer, reused_from=outcome,
            collection_coverage=dossier.get("collection_coverage"),
        )


def _reconcile_run(run: TrendNarrativeRun, *, config, now: datetime, enqueue) -> int:
    """Materialize successors after durable terminal state, then enqueue them."""
    run.refresh_from_db()
    if run.status == TrendNarrativeRun.Status.TERMINAL:
        enqueue("finalize", run_id=run.pk)
        return 1
    if run.status != TrendNarrativeRun.Status.PREPARING:
        return 0
    _prepare_nonwriter_outcomes(run, now=now)
    hourly = run.workflow_key == HOURLY_WORKFLOW
    if hourly and not run.provider_calls.exists() and not run.batch_manifest:
        _reuse_hourly_outcomes(run, now=now)
    done = set(run.brand_narratives.values_list("brand_key_snapshot", flat=True)) if hourly else set()
    eligible = [
        d for d in run.snapshot.get("dossiers", [])
        if d.get("outcome") == "narrative_eligible" and d["brand_key"] not in done
    ]
    if not eligible:
        TrendNarrativeRun.objects.filter(
            pk=run.pk, status=TrendNarrativeRun.Status.PREPARING
        ).update(status=TrendNarrativeRun.Status.TERMINAL)
        enqueue("finalize", run_id=run.pk)
        return 1
    if hourly:
        if now >= run.interval + timedelta(minutes=55):
            _suspend_run(run, reason="hourly_deadline", config=config, now=now, enqueue=enqueue)
            return 1
        if not run.batch_manifest:
            with transaction.atomic():
                locked = TrendNarrativeRun.objects.select_for_update().get(pk=run.pk)
                if not locked.batch_manifest:
                    snapshot = {**locked.snapshot, "dossiers": eligible}
                    locked.batch_manifest = [
                        {"batch_key": batch["batch_key"], "brand_keys": batch["manifest_brand_keys"]}
                        for batch in _batches_for_order(snapshot, list(run.internal_order), config=config)
                    ]
                    locked.save(update_fields=["batch_manifest", "updated_at"])
                run.batch_manifest = locked.batch_manifest
        keys = {key for batch in run.batch_manifest for key in batch["brand_keys"]}
        batches = _batches_for_order({**run.snapshot, "dossiers": [
            dossier for dossier in run.snapshot["dossiers"] if dossier["brand_key"] in keys
        ]}, list(run.internal_order), config=config)
    else:
        try:
            rank = _ensure_call(
                run,
                "rank",
                "rank",
                config=config,
                packet=project_provider_packet(run.snapshot),
                now=now,
            )
        except _PerBrandBudgetExceeded as exc:
            _suspend_run(
                run,
                reason=exc.reason,
                config=config,
                now=now,
                enqueue=enqueue,
            )
            return 0
        if rank.state == TrendNarrativeProviderCall.State.RESERVED:
            _claim_and_enqueue(rank, config=config, now=now, enqueue=enqueue)
            return 1
        rank = _terminalize_expired_sent(rank, now=now)
        if rank.state == TrendNarrativeProviderCall.State.SENT:
            return 0
        batches = _resolved_batches(run, rank, config=config)
    scheduled = 0
    for batch in batches:
        key = str(batch["batch_key"])
        try:
            editor = _ensure_call(
                run, "editor", key, config=config, packet=batch, now=now
            )
        except _PerBrandBudgetExceeded as exc:
            _suspend_run(
                run,
                reason=exc.reason,
                config=config,
                now=now,
                enqueue=enqueue,
            )
            return scheduled
        editor = _terminalize_expired_sent(editor, now=now)
        if editor.state == TrendNarrativeProviderCall.State.RESERVED:
            scheduled += int(_claim_and_enqueue(editor, config=config, now=now, enqueue=enqueue))
            if hourly:
                return scheduled
            continue
        if editor.state in {
            TrendNarrativeProviderCall.State.AMBIGUOUS,
            TrendNarrativeProviderCall.State.FAILED,
        }:
            for dossier in batch["dossiers"]:
                _prepare_outcome(
                    run,
                    dossier,
                    status=BrandTrendNarrative.Status.HELD,
                    now=now,
                    error_code=editor.error_code or "editor_terminal",
                )
            continue
        if editor.state != TrendNarrativeProviderCall.State.COMPLETED:
            if hourly:
                return scheduled
            continue
        raw = str((editor.response_payload or {}).get("raw_text") or "")
        parse = _parse_editor(raw, editor.request_packet["envelope"])
        risk_reasons, audit_eligible = _critic_risk_reasons(
            batch=batch,
            parsed_editor=parse.get("response"),
            editor_envelope=editor.request_packet["envelope"],
            config=config,
        )
        if (
            config.critic_risk_routing_enabled
            and parse["status"] == "valid"
            and not risk_reasons
        ):
            _apply_editor_bypass(
                run,
                batch,
                parse["response"],
                now=now,
                audit_eligible=audit_eligible,
            )
            continue
        try:
            critic_envelope, _request = build_per_brand_critic_request(
                editor.request_packet["envelope"], raw, parse, config
            )
        except HeadlineGenerationError:
            for dossier in batch["dossiers"]:
                _prepare_outcome(
                    run,
                    dossier,
                    status=BrandTrendNarrative.Status.HELD,
                    now=now,
                    error_code="editor_packet_invalid",
                )
            continue
        try:
            critic = _ensure_call(
                run,
                "critic",
                key,
                config=config,
                packet=critic_envelope,
                now=now,
                provider_request=_request,
                routing_metadata={
                    "reason_codes": risk_reasons,
                    "audit_eligible": audit_eligible,
                },
            )
        except _PerBrandBudgetExceeded as exc:
            _suspend_run(
                run,
                reason=exc.reason,
                config=config,
                now=now,
                enqueue=enqueue,
            )
            return scheduled
        critic = _terminalize_expired_sent(critic, now=now)
        if critic.state == TrendNarrativeProviderCall.State.RESERVED:
            scheduled += int(_claim_and_enqueue(critic, config=config, now=now, enqueue=enqueue))
            if hourly:
                return scheduled
        elif critic.state in {
            TrendNarrativeProviderCall.State.AMBIGUOUS,
            TrendNarrativeProviderCall.State.FAILED,
        }:
            for dossier in batch["dossiers"]:
                _prepare_outcome(
                    run,
                    dossier,
                    status=BrandTrendNarrative.Status.HELD,
                    now=now,
                    error_code=critic.error_code or "critic_terminal",
                )
        elif critic.state == TrendNarrativeProviderCall.State.COMPLETED:
            _apply_critic(run, batch, critic, now=now)
        elif hourly:
            return scheduled
    if set(run.brand_narratives.values_list("brand_key_snapshot", flat=True)) == set(
        run.brand_manifest
    ):
        TrendNarrativeRun.objects.filter(
            pk=run.pk, status=TrendNarrativeRun.Status.PREPARING
        ).update(status=TrendNarrativeRun.Status.TERMINAL)
        enqueue("finalize", run_id=run.pk)
        scheduled += 1
    return scheduled


def _terminalize_expired_sent(call, *, now):
    """Turn only an expired sent lease into the documented ambiguous terminal."""
    if call.state == TrendNarrativeProviderCall.State.SENT:
        expire_sent_trend_narrative_provider_call(call.pk, now=now)
        call.refresh_from_db()
    return call


def _resolved_batches(
    run: TrendNarrativeRun, rank: TrendNarrativeProviderCall, *, config: HeadlineNarrativeConfig
) -> list[dict[str, Any]]:
    """Use model order, then prior visible order and deterministic fact signals."""
    if not run.batch_manifest:
        order = _fallback_brand_order(run)
        if rank.state == TrendNarrativeProviderCall.State.COMPLETED:
            try:
                parsed = json.loads(
                    str((rank.response_payload or {}).get("raw_text") or "")
                )
                valid = validate_per_brand_rank_response(
                    parsed, rank.request_packet["envelope"]
                )
                order = [str(row["brand_key"]) for row in valid["ordered_brands"]]
            except (ValueError, TypeError, HeadlineGenerationError):
                pass
        batches = _batches_for_order(run.snapshot, order, config=config)
        run.internal_order = order
        run.batch_manifest = [
            {"batch_key": b["batch_key"], "brand_keys": b["manifest_brand_keys"]}
            for b in batches
        ]
        run.save(update_fields=["internal_order", "batch_manifest", "updated_at"])
    return _batches_for_order(run.snapshot, list(run.internal_order), config=config)


def _fallback_brand_order(run: TrendNarrativeRun) -> list[str]:
    """Preserve last-good overlap, then rank remaining brands from packet facts."""
    dossiers = {
        str(dossier["brand_key"]): dossier
        for dossier in run.snapshot.get("dossiers", [])
        if dossier.get("outcome") == "narrative_eligible"
    }
    prior = (
        TrendNarrativeVisibleRun.objects.filter(window_days=run.window_days)
        .select_related("run")
        .first()
    )
    order = []
    if prior is not None:
        order.extend(key for key in prior.run.internal_order if key in dossiers)
    missing = [key for key in dossiers if key not in order]
    missing.sort(key=lambda key: _fallback_dossier_sort_key(dossiers[key]))
    return [*order, *missing]


def _fallback_dossier_sort_key(dossier: dict[str, Any]) -> tuple[Any, ...]:
    """Order by within-window movement, mix/content signal, then stable key."""
    shape = dossier.get("shape_summary") or {}
    dominant = shape.get("dominant_transition") or {}
    movement = max(
        abs(_decimal_or_zero(shape.get("total_change_pct"))),
        abs(_decimal_or_zero(dominant.get("post_count_change"))),
        abs(
            Decimal(int(shape.get("end_segment_post_count") or 0))
            - Decimal(int(shape.get("start_segment_post_count") or 0))
        ),
    )
    mix_change = max(
        (
            abs(_decimal_or_zero(fact.get("source_value")))
            for fact in dossier.get("facts", [])
            if str(fact.get("family") or "") != "volume"
        ),
        default=Decimal(0),
    )
    content_signal = Decimal(
        len(dossier.get("corpus_signals") or []) + len(dossier.get("evidence") or [])
    )
    key = str(dossier["brand_key"])
    return (-movement, -mix_change, -content_signal, key.casefold(), key)


def _decimal_or_zero(value: object) -> Decimal:
    try:
        return Decimal(str(value)) if value is not None else Decimal(0)
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(0)


def _batches_for_order(
    snapshot: dict[str, Any], order: list[str], *, config: HeadlineNarrativeConfig
) -> list[dict[str, Any]]:
    """Freeze the resolved rank/fallback order into bounded packets."""
    return build_editor_batches(
        snapshot, brand_order=order,
        max_brands_per_batch=config.per_brand_batch_size,
    )


def _ensure_call(
    run,
    stage: str,
    batch_key: str,
    *,
    config,
    packet,
    now,
    provider_request=None,
    routing_metadata=None,
):
    if stage == "rank":
        envelope, request = build_per_brand_rank_request(packet, config)
    elif stage == "editor":
        envelope, request = build_per_brand_editor_request(packet, config)
    else:
        envelope, request = packet, provider_request
    if not isinstance(request, dict):
        raise HeadlineGenerationError("headline_provider_request_binding_failed")
    canonical = json.dumps(envelope, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    identity = f"tnr:{run.pk}:{stage}:{batch_key}:{digest[:24]}"[:128]
    with transaction.atomic():
        if run.workflow_key == HOURLY_WORKFLOW:
            from django.db import connection

            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)",
                               [145941, int(run.interval.timestamp() // 3600)])
        locked_run = TrendNarrativeRun.objects.select_for_update().get(pk=run.pk)
        existing = TrendNarrativeProviderCall.objects.filter(
            run=locked_run, stage=stage, batch_key=batch_key
        ).first()
        if existing is not None:
            return existing
        budget_reason = _provider_budget_reason(
            locked_run, next_request=request, next_stage=stage, config=config
        )
        if budget_reason:
            raise _PerBrandBudgetExceeded(budget_reason)
        reservation = Decimal(0)
        if run.workflow_key == HOURLY_WORKFLOW:
            input_tokens, output_tokens = _estimate_request_tokens(
                provider_request_for_budget(request, config, stage)
            )
            reservation = _token_cost(input_tokens, output_tokens, config).quantize(
                Decimal("0.000001"), rounding=ROUND_UP,
            )
        reserved = reserve_trend_narrative_provider_call(
            run=locked_run,
            stage=stage,
            batch_key=batch_key,
            request_identity=identity,
            request_hash=digest,
            reserved_usd=reservation,
            request_packet={
                "envelope": envelope,
                "provider_request": request,
                **({"routing": routing_metadata} if routing_metadata else {}),
            },
            now=now,
        )
        return reserved or TrendNarrativeProviderCall.objects.get(
            run=locked_run, stage=stage, batch_key=batch_key
        )


def _provider_budget_reason(
    run: TrendNarrativeRun,
    *,
    next_request: dict[str, Any],
    config: HeadlineNarrativeConfig,
    next_stage: str = "editor",
) -> str:
    """Return a closed pre-send budget reason, including reserved work."""
    portfolio = (TrendNarrativeProviderCall.objects.filter(run__workflow_key=HOURLY_WORKFLOW, run__interval=run.interval)
                 if run.workflow_key == HOURLY_WORKFLOW else run.provider_calls.all())
    calls = list(
        portfolio.only(
            "state",
            "input_tokens",
            "output_tokens",
            "request_packet",
            "stage",
        )
    )
    if len(calls) + 1 > config.per_brand_call_cap:
        return "call_cap"
    input_tokens = 0
    output_tokens = 0
    for call in calls:
        if call.state == TrendNarrativeProviderCall.State.COMPLETED and (
            call.input_tokens or call.output_tokens
        ):
            input_tokens += call.input_tokens
            output_tokens += call.output_tokens
            continue
        request = (call.request_packet or {}).get("provider_request") or {}
        estimated_input, estimated_output = _estimate_request_tokens(
            provider_request_for_budget(request, config, call.stage)
        )
        input_tokens += estimated_input
        output_tokens += estimated_output
    estimated_input, estimated_output = _estimate_request_tokens(
        provider_request_for_budget(next_request, config, next_stage)
    )
    input_tokens += estimated_input
    output_tokens += estimated_output
    if input_tokens > config.per_brand_input_token_cap:
        return "input_token_cap"
    if output_tokens > config.per_brand_output_token_cap:
        return "output_token_cap"
    if _token_cost(input_tokens, output_tokens, config) > config.per_brand_cost_cap_usd:
        return "dollar_cap"
    return ""


def _token_cost(input_tokens, output_tokens, config):
    return (
        Decimal(input_tokens) * config.per_brand_input_usd_per_million
        + Decimal(output_tokens) * config.per_brand_output_usd_per_million
    ) / Decimal(1_000_000)


def _estimate_request_tokens(request: dict[str, Any]) -> tuple[int, int]:
    """Conservatively estimate request input and reserve the full output bound."""
    canonical = json.dumps(request, sort_keys=True, separators=(",", ":"))
    input_tokens = max(1, (len(canonical.encode("utf-8")) + 3) // 4)
    output_tokens = max(0, int(request.get("max_tokens") or 0))
    return input_tokens, output_tokens


def _parse_editor(raw: str, envelope: dict[str, Any]) -> dict[str, Any]:
    try:
        response = validate_per_brand_editor_response(json.loads(raw), envelope)
    except (TypeError, ValueError, HeadlineGenerationError):
        return {
            "status": "invalid",
            "error_codes": ["editor_json_invalid"],
            "response": None,
        }
    return {"status": "valid", "error_codes": [], "response": response}


_CAUSAL_LANGUAGE = re.compile(
    r"\b(?:because|caused?|driv(?:e|en|ing)|led to|result(?:ed)? in|due to)\b",
    re.IGNORECASE,
)
_QUOTE_MARKS = re.compile(r"[\"“”‘’「」『』]")


def _critic_risk_reasons(
    *,
    batch: dict[str, Any],
    parsed_editor: dict[str, Any] | None,
    editor_envelope: dict[str, Any],
    config: HeadlineNarrativeConfig,
) -> tuple[list[str], bool]:
    """Return deterministic semantic-risk codes and stable audit eligibility."""
    packet_hash = str(editor_envelope.get("packet_hash") or "")
    batch_key = str(batch.get("batch_key") or "")
    bucket = (
        int(hashlib.sha256(f"{packet_hash}:{batch_key}".encode()).hexdigest()[:8], 16)
        % 100
    )
    audit_eligible = bucket < config.critic_audit_percent
    reasons: set[str] = set()
    if any(
        (dossier.get("finance_context") or {}).get("peak_windows")
        for dossier in batch.get("dossiers", [])
    ):
        reasons.add("fact_alignment")
    if parsed_editor is None:
        reasons.add("editor_invalid")
    else:
        for narrative in parsed_editor.get("brands", []):
            text = " ".join(
                str(narrative.get(key) or "")
                for key in (
                    "headline_en",
                    "headline_zh_cn",
                    "headline_ja",
                    "secondary_en",
                    "secondary_zh_cn",
                    "secondary_ja",
                )
            )
            claim_types = {
                str(row.get("claim_type") or "")
                for row in narrative.get("propositions", [])
            }
            if _CAUSAL_LANGUAGE.search(text):
                reasons.add("causal_language")
            if _QUOTE_MARKS.search(text) or "quote" in claim_types:
                reasons.add("quotation")
            if narrative.get("narrative_kind") == "event_led" or narrative.get(
                "events"
            ):
                reasons.add("event_led")
            if "quantity" in claim_types or any(
                row.get("measurements") for row in narrative.get("propositions", [])
            ):
                reasons.add("fact_alignment")
        if any(
            (evidence.get("brand_relevance") or {}).get("status") in {"uncertain", "multiple_brands"}
            for dossier in batch.get("dossiers", []) for evidence in dossier.get("evidence", [])
        ):
            reasons.add("brand_relevance")
        if any(
            (dossier.get("enrichment_coverage") or {}).get("classification_status")
            != "complete"
            for dossier in batch.get("dossiers", [])
        ):
            reasons.add("insufficient_coverage")
    if audit_eligible:
        reasons.add("audit_sample")
    return sorted(reasons), audit_eligible


def _apply_editor_bypass(
    run,
    batch,
    response,
    *,
    now,
    audit_eligible: bool,
) -> None:
    dossier_by_key = {str(d["brand_key"]): d for d in batch["dossiers"]}
    for narrative in response["brands"]:
        dossier = dossier_by_key[str(narrative["brand_key"])]
        prepare_brand_trend_narrative(
            run=run,
            brand_key=str(dossier["brand_key"]),
            brand_name_en=str(dossier.get("display_name_en") or dossier["brand_key"]),
            brand_name_zh_cn=str(
                dossier.get("display_name_zh_cn") or dossier["brand_key"]
            ),
            status=BrandTrendNarrative.Status.APPROVED,
            attempted_at=now,
            verified_at=now,
            headline_en=narrative["headline_en"],
            headline_zh_cn=narrative["headline_zh_cn"],
            secondary_en=narrative["secondary_en"],
            secondary_zh_cn=narrative["secondary_zh_cn"],
            headline_ja=narrative.get("headline_ja", ""),
            secondary_ja=narrative.get("secondary_ja", ""),
            critic_review_state="bypassed",
            critic_reason_codes=["mechanically_valid_low_risk"],
            critic_audit_eligible=audit_eligible,
            narrative_kind=narrative["narrative_kind"],
            confidence=narrative["confidence"],
            propositions=narrative["propositions"],
            events=narrative["events"],
            cited_fact_ids=sorted(
                {
                    str(fact_id)
                    for proposition in narrative["propositions"]
                    for fact_id in proposition.get("fact_ids", [])
                }
            ),
            cited_evidence_ids=sorted(
                {
                    str(evidence_id)
                    for proposition in narrative["propositions"]
                    for evidence_id in proposition.get("evidence_ids", [])
                }
            ),
            selected_evidence_packet=dossier.get("evidence", []),
            collection_coverage=dossier.get("collection_coverage"),
            final_critic_payload={
                "decision": "bypass",
                "reason_codes": ["mechanically_valid_low_risk"],
            },
        )


def _apply_critic(run, batch, call, *, now):
    routing = (call.request_packet or {}).get("routing") or {}
    try:
        response = json.loads(str((call.response_payload or {}).get("raw_text") or ""))
        valid = validate_per_brand_critic_response(
            response, call.request_packet["envelope"]
        )
    except (TypeError, ValueError, HeadlineGenerationError):
        valid = {
            "decisions": [
                {
                    "brand_key": d["brand_key"],
                    "decision": "hold",
                    "hold_code": "critic_response_invalid",
                    "narrative": None,
                }
                for d in batch["dossiers"]
            ]
        }
    dossier_by_key = {str(d["brand_key"]): d for d in batch["dossiers"]}
    for decision in valid["decisions"]:
        dossier = dossier_by_key[str(decision["brand_key"])]
        if decision["decision"] == "hold":
            _prepare_outcome(
                run,
                dossier,
                status=BrandTrendNarrative.Status.HELD,
                now=now,
                error_code=str(decision.get("hold_code") or "critic_hold"),
            )
            continue
        narrative = decision["narrative"]
        prepare_brand_trend_narrative(
            run=run,
            brand_key=str(dossier["brand_key"]),
            brand_name_en=str(dossier.get("display_name_en") or dossier["brand_key"]),
            brand_name_zh_cn=str(
                dossier.get("display_name_zh_cn") or dossier["brand_key"]
            ),
            status=BrandTrendNarrative.Status.APPROVED,
            attempted_at=now,
            verified_at=now,
            headline_en=narrative["headline_en"],
            headline_zh_cn=narrative["headline_zh_cn"],
            secondary_en=narrative["secondary_en"],
            secondary_zh_cn=narrative["secondary_zh_cn"],
            headline_ja=narrative.get("headline_ja", ""),
            secondary_ja=narrative.get("secondary_ja", ""),
            critic_decision=decision["decision"],
            critic_review_state="reviewed",
            critic_reason_codes=list(routing.get("reason_codes") or ["risk_routed"]),
            critic_audit_eligible=bool(routing.get("audit_eligible")),
            narrative_kind=narrative["narrative_kind"],
            confidence=narrative["confidence"],
            propositions=narrative["propositions"],
            events=narrative["events"],
            cited_fact_ids=sorted(
                {
                    str(fact_id)
                    for proposition in narrative["propositions"]
                    for fact_id in proposition.get("fact_ids", [])
                }
            ),
            cited_evidence_ids=sorted(
                {
                    str(evidence_id)
                    for proposition in narrative["propositions"]
                    for evidence_id in proposition.get("evidence_ids", [])
                }
            ),
            selected_evidence_packet=dossier.get("evidence", []),
            collection_coverage=dossier.get("collection_coverage"),
            final_critic_payload=decision,
            producing_call=call,
        )


def _prepare_outcome(run, dossier, *, status, now, error_code):
    return prepare_brand_trend_narrative(
        run=run,
        brand_key=str(dossier["brand_key"]),
        brand_name_en=str(dossier.get("display_name_en") or dossier["brand_key"]),
        brand_name_zh_cn=str(dossier.get("display_name_zh_cn") or dossier["brand_key"]),
        status=status,
        attempted_at=now,
        error_code=error_code,
        selected_evidence_packet=dossier.get("evidence", []),
        collection_coverage=dossier.get("collection_coverage"),
        observed_count=dossier.get("observed_count"),
    )


def _enqueue_per_brand_stage(kind: str, **kwargs) -> None:
    """Broker handoff is intentionally best-effort; the next reconcile recovers it."""
    from monitor import tasks

    mapping = {
        "snapshot": tasks.initialize_trend_narrative_snapshot,
        "stage": tasks.execute_trend_narrative_stage,
        "finalize": tasks.finalize_trend_narrative_run,
    }
    mapping[kind].apply_async(kwargs=kwargs, queue="trend-narratives")


def _claim_and_enqueue(call, *, config, now, enqueue) -> bool:
    """Persist the broker handoff lease before enqueue; expiry repairs loss."""
    owner = f"enqueue:{call.pk}:{call.claim_fence + 1}"[:128]
    claim = claim_trend_narrative_provider_call(
        call.pk, owner=owner, now=now, lease_seconds=config.lease_seconds
    )
    if claim is None:
        return False
    try:
        enqueue("stage", call_id=call.pk, owner=owner, fence=claim.claim_fence)
    except Exception:
        logger.exception("trend narrative stage broker handoff failed call=%s", call.pk)
        return False
    return True
