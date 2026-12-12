"""Celery tasks for monitor.

`run_cycle` is the main entry point — invoked by the Render cron or on-demand
via `python manage.py run_cycle --async`. Celery beat is intentionally not a
production scheduler.

The actual cycle logic lives in `monitor.cycle.CycleRunner`; this file
just wires the cycle loop to Celery + Django.
"""

from __future__ import annotations

import logging
from pathlib import Path

from celery import shared_task

from x_monitor.config import load_config

logger = logging.getLogger(__name__)


def _busy_release_integration(result):
    return any((job.get("integration") or {}).get("status") == "busy" for job in result.get("jobs", ()))


def _fresh_exact_release_capture(result):
    from django.db.models import F
    from django.utils import timezone

    from core.models import CollectionObservation, EventDossierClaimCollectionJob
    from core.product_release_findings import MODEL_CATEGORIES
    from core.release_chart_collection import FRESH_READING_WINDOW

    now = timezone.now()
    for job in result["jobs"]:
        if (job.get("integration") or {}).get("status") not in {"complete", "pending"} or not job.get("run_id"):
            continue
        products = CollectionObservation.objects.filter(
            run_id=job["run_id"], projection_kind="hf-release-exact-v1",
            product__product_type__code__in=MODEL_CATEGORIES,
        ).values("product_id")
        if EventDossierClaimCollectionJob.objects.filter(
            job_id=job["job_id"],
            claim__scope_key__startswith="pulse-finding-v1:",
            claim__event_dossier_source__post__fetched_at__range=(now - FRESH_READING_WINDOW, now),
            claim__event_dossier_source__claims__scope_key__startswith="pulse-event-member-v1:",
            claim__event_dossier_source__claims__source_archive_id=F("claim__source_archive_id"),
            claim__event_dossier_source__claims__reported_product_id__in=products,
        ).exists():
            return True
    return False


def _wake_release_acquisition_retry(result):
    from datetime import datetime
    from math import ceil

    from django.utils import timezone

    from core.product_release_acquisition import dispatch_due_recovery

    retries = [
        datetime.fromisoformat(job["fresh_acquisition_retry_at"]) for job in result.get("jobs", ())
        if job.get("fresh_acquisition_retry_at")
    ]
    if retries:
        dispatch_due_recovery(countdown=max(0, ceil((min(retries) - timezone.now()).total_seconds())))


def _schedule_release_identity_retry(attempt, **scope):
    from core.product_release_acquisition import dispatch_due_recovery

    # Keep contention retries finite on the existing shared queue.
    delays = (5, 15, 30)
    if not 0 <= attempt < len(delays):
        return False
    dispatch_due_recovery(countdown=delays[attempt], identity_retry=attempt + 1, **scope)
    return True


@shared_task(
    name="monitor.tasks.acquire_product_release",
    bind=False,
    autoretry_for=(),
    max_retries=0,
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=90,
    time_limit=120,
)
def acquire_product_release(*, job_id: str) -> dict[str, object]:
    """Run one bounded, durable acquisition job on the existing worker."""
    import httpx
    from django.conf import settings

    if not settings.PRODUCT_RELEASE_BACKGROUND_ENABLED:
        return {"status": "disabled", "provider_calls": 0}
    from core.product_release_acquisition import (
        clear_acquisition_job_wakeup,
        dispatch_due_recovery,
        drain_due_hf_acquisitions,
    )

    clear_acquisition_job_wakeup(job_id)
    with httpx.Client(follow_redirects=False, trust_env=False) as client:
        result = drain_due_hf_acquisitions(
            client=client, limit=1, execute=True, job_ids=[job_id], max_seconds=65.0
        )
    _wake_release_acquisition_retry(result)
    if _busy_release_integration(result):
        _schedule_release_identity_retry(0)
    elif settings.BENCHMARK_COLLECTION_ENABLED and _fresh_exact_release_capture(result):
        dispatch_due_recovery()
    return {"status": "processed", **result}


@shared_task(
    name="monitor.tasks.drain_product_release_detections",
    bind=False,
    autoretry_for=(),
    max_retries=0,
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=50,
    time_limit=60,
)
def drain_product_release_detections(*, identity_retry: int = 0) -> dict[str, object]:
    """Drain due saved Pulse release detections without waiting on HF/metrics."""
    from django.conf import settings

    if not settings.PRODUCT_RELEASE_BACKGROUND_ENABLED:
        return {"status": "disabled"}
    from core.product_release_acquisition import (
        clear_detection_drain_wakeup,
        dispatch_detection_drain,
    )
    from monitor.pulse_processing import process_saved_findings

    clear_detection_drain_wakeup()
    detection = process_saved_findings(limit=25, max_seconds=15)
    delays = (5, 15, 30)
    if detection.get("status") == "busy" and 0 <= identity_retry < len(delays):
        dispatch_detection_drain(
            countdown=delays[identity_retry], identity_retry=identity_retry + 1
        )
    elif detection.get("due_remaining") and (
        detection.get("processed") or detection.get("failed")
    ):
        dispatch_detection_drain()
    return {"status": "processed", "detection": detection}


@shared_task(
    name="monitor.tasks.recover_due_product_releases",
    bind=False,
    autoretry_for=(),
    max_retries=0,
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=110,
    time_limit=120,
)
def recover_due_product_releases(*, identity_retry: int = 0, dossier_ids=None) -> dict[str, object]:
    """Process up to three due saved jobs; each owns its request budget."""
    from datetime import datetime
    from math import ceil

    import httpx
    from django.conf import settings
    from django.utils import timezone

    if not settings.PRODUCT_RELEASE_BACKGROUND_ENABLED:
        return {"status": "disabled", "provider_calls": 0}
    from time import monotonic

    from celery.exceptions import SoftTimeLimitExceeded

    from core.product_release_acquisition import (
        dispatch_due_recovery,
        drain_due_hf_acquisitions,
        pop_recovery_wakeup_dossiers,
        recover_release_registrations,
        requeue_recovery_wakeup_dossiers,
    )
    from core.product_release_source_queue import (
        drain_mapping_reconciliations,
        drain_observations,
    )
    from core.release_chart_collection import collect_due_release_metrics
    from core.source_metric_projection import (
        drain_pending_release_projections,
        recover_release_projection_followups,
    )

    # Clear wakeup coalescing token at task start and (for scoped turns only) pop <=25 dossiers.
    effective_dossier_ids, more_coalesced_dossiers = pop_recovery_wakeup_dossiers(
        dossier_ids=dossier_ids
    )
    # Cap acquisition/reconciliation steps at 85s and chart metrics at 100s so
    # the task finishes cleanly with headroom before soft_time_limit=110 / SIGKILL=120.
    started_at = monotonic()
    work_deadline = started_at + 85
    metric_deadline = started_at + 100
    budget_deferred = False
    scope = {"dossier_ids": effective_dossier_ids} if effective_dossier_ids is not None else {}
    chart_metrics_completed = False

    def _work_remaining() -> float:
        return work_deadline - monotonic()

    try:
        try:
            from monitor.pulse_processing import process_saved_findings

            detection = process_saved_findings()
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            logger.exception("Release detection recovery failed; later wake-up can retry")
            detection = {"status": "error"}

        mapping_budget = min(15, int(_work_remaining()))
        if mapping_budget >= 2:
            try:
                mapping_reconciliation = drain_mapping_reconciliations(
                    limit=10, page_size=25, max_seconds=mapping_budget,
                )
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                logger.exception("Release mapping reconciliation failed; later wake-up can retry")
                mapping_reconciliation = {"status": "error"}
        else:
            budget_deferred = True
            mapping_reconciliation = {"status": "deferred"}

        source_budget = min(15, int(_work_remaining()))
        if source_budget >= 2:
            try:
                source_detection = drain_observations(limit=25, max_seconds=source_budget)
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                logger.exception("Source release detection recovery failed; later wake-up can retry")
                source_detection = {"status": "error"}
        else:
            budget_deferred = True
            source_detection = {"status": "deferred"}

        if _work_remaining() >= 15:
            try:
                registrations = recover_release_registrations(limit=15)
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                logger.exception("Release registration recovery failed; later wake-up can retry")
                registrations = {"status": "error"}
        else:
            budget_deferred = True
            registrations = {"status": "deferred"}

        if _work_remaining() >= 15:
            try:
                projections = recover_release_projection_followups(limit=15)
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                logger.exception("Release measurement follow-up failed; later wake-up can retry")
                projections = {"status": "error"}
        else:
            budget_deferred = True
            projections = {"status": "deferred"}

        if _work_remaining() >= 12:
            try:
                projection_drain = drain_pending_release_projections(limit=8)
            except SoftTimeLimitExceeded:
                raise
            except Exception:
                logger.exception("Release numeric projection drain failed; later wake-up can retry")
                projection_drain = {"status": "error"}
        else:
            budget_deferred = True
            projection_drain = {"status": "deferred"}

        with httpx.Client(follow_redirects=False, trust_env=False) as client:
            hf_remaining = _work_remaining()
            if hf_remaining >= 8:
                hf_budget = min(25.0, hf_remaining)
                try:
                    result = drain_due_hf_acquisitions(
                        client=client, limit=3, execute=True, max_seconds=hf_budget,
                    )
                except SoftTimeLimitExceeded:
                    raise
                except Exception:
                    # Like every sibling step: one failed acquisition drain must not stop the
                    # chart metrics, the retry wake-up or the recovery dispatch below.
                    logger.exception("HF acquisition drain failed; next harvest can retry")
                    result = {"status": "error", "jobs": []}
            else:
                budget_deferred = True
                result = {"status": "deferred", "jobs": [], "provider_calls": 0}
            remaining = min(10, int(metric_deadline - monotonic()))
            can_collect = detection.get("status") in {"running", "uncontrolled"}
            chart_metrics = {"status": "deferred", "requests": 0}
            # Allow planning time before the collector needs a full second for work.
            if effective_dossier_ids == []:
                chart_metrics = {"status": "noop", "requests": 0}
                chart_metrics_completed = True
            elif remaining >= 2 and can_collect:
                try:
                    chart_metrics = collect_due_release_metrics(
                        client=client, max_seconds=remaining, confirm_identities=True, **scope
                    )
                    chart_metrics_completed = True
                except SoftTimeLimitExceeded:
                    raise
                except Exception:
                    logger.exception("Release chart metric recovery failed; next harvest can retry")
                    chart_metrics = {"status": "error", "requests": None}
    except SoftTimeLimitExceeded:
        if effective_dossier_ids and not chart_metrics_completed:
            requeue_recovery_wakeup_dossiers(effective_dossier_ids)
            dispatch_due_recovery(dossier_ids=[])
        elif more_coalesced_dossiers:
            dispatch_due_recovery(dossier_ids=[])
        raise

    _wake_release_acquisition_retry(result)
    detection_progress = detection.get("due_remaining") and (detection.get("processed") or detection.get("failed"))
    projection_progress = (
        projections.get("due_remaining") and (
            projections.get("queued") or projections.get("waiting") or projections.get("excluded")
            or projections.get("failed")
        )
    ) or (
        projection_drain.get("pending_remaining") and projection_drain.get("drained")
    )
    source_progress = source_detection.get("due_remaining") and (
        source_detection.get("processed") or source_detection.get("failed")
    )
    mapping_progress = mapping_reconciliation.get("due_remaining") and (
        mapping_reconciliation.get("processed") or mapping_reconciliation.get("failed")
    )
    identity_busy = detection.get("status") == "busy" or _busy_release_integration(result)
    identity_deferred = identity_busy or chart_metrics.get("fresh_publisher_deferred")
    delayed = identity_deferred and _schedule_release_identity_retry(identity_retry, **scope)
    # An exact capture can make the first chart measurement due after this
    # invocation has run out of time to collect it.
    retry_at = chart_metrics.get("fresh_retry_at")
    chart_deferred = (
        can_collect and settings.BENCHMARK_COLLECTION_ENABLED
        and chart_metrics.get("status") == "deferred" and not retry_at
    )
    if not delayed and (detection_progress or source_progress or projection_progress
                        or mapping_progress or budget_deferred
                        or chart_metrics.get("fresh_due_remaining")
                        or chart_metrics.get("fresh_publisher_progress")
                        or (chart_deferred and _fresh_exact_release_capture(result))):
        # Keep a fresh, productive source on its own turn. Unrelated backlog
        # still wakes the ordinary unscoped recovery page.
        target = scope if chart_metrics.get("fresh_publisher_progress") or chart_metrics.get("fresh_due_remaining") else {}
        dispatch_due_recovery(**target)
    if more_coalesced_dossiers:
        # Drain remaining coalesced scoped dossier IDs explicitly via a scoped follow-up
        # (independent of whether the current turn was delayed or unscoped).
        dispatch_due_recovery(dossier_ids=[])
    if retry_at:
        delay = (datetime.fromisoformat(retry_at) - timezone.now()).total_seconds()
        dispatch_due_recovery(countdown=max(0, ceil(delay)), **scope)
    total_calls = (result["provider_calls"] + chart_metrics["requests"]
                   if result.get("provider_calls") is not None and chart_metrics.get("requests") is not None else None)
    return {"status": "processed", "detection": detection, "source_detection": source_detection,
            "mapping_reconciliation": mapping_reconciliation,
            "registration_recovery": registrations,
            "measurement_followups": projections, "projection_drain": projection_drain,
            "chart_metrics": chart_metrics, **result, "provider_calls": total_calls}


@shared_task(
    name="monitor.tasks.refresh_trend_narratives",
    bind=False,
    autoretry_for=(),
    max_retries=0,
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=11 * 60,
    time_limit=12 * 60,
)
def refresh_trend_narratives(
    envelope: dict[str, object],
) -> dict[str, object]:
    """Consume one committed harvest envelope on the headline-only queue."""
    from monitor.trend_narrative_constants import hourly_runtime_enabled

    if hourly_runtime_enabled():
        return {"status": "legacy_retired"}
    from monitor.trend_narrative_queue import coalesce_envelope
    from monitor.trend_narrative_tasks import (
        reconcile_per_brand_trend_narratives,
    )

    newest = coalesce_envelope(envelope)
    if newest is None:
        return {
            "status": "superseded_source",
            "source_cycle_id": envelope.get("source_cycle_id", ""),
            "slots_consumed": 0,
            "transport_started": 0,
            "published": 0,
            "failed": 0,
            "errors": [],
        }
    return reconcile_per_brand_trend_narratives(newest)


@shared_task(
    name="monitor.tasks.refresh_hourly_finance_trend_summary",
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
    soft_time_limit=11 * 60,
    time_limit=12 * 60,
)
def refresh_hourly_finance_trend_summary(*, slot: str) -> dict[str, object]:
    from datetime import datetime

    from monitor.trend_narrative_tasks import reconcile_hourly_finance_summary

    return reconcile_hourly_finance_summary(datetime.fromisoformat(slot))


@shared_task(
    name="monitor.tasks.initialize_trend_narrative_snapshot",
    bind=False,
    autoretry_for=(),
    max_retries=0,
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def initialize_trend_narrative_snapshot(
    *,
    source_cycle_id: str,
    window_days: int,
    facts_as_of: str,
    owner: str = "",
    fence: int = 0,
) -> dict[str, object]:
    """One bounded snapshot stage; no provider transport occurs here."""
    from datetime import datetime

    from monitor.trend_narrative_tasks import initialize_per_brand_snapshot

    run = initialize_per_brand_snapshot(
        source_cycle_id=source_cycle_id,
        window_days=window_days,
        facts_as_of=datetime.fromisoformat(facts_as_of),
        owner=owner,
        fence=fence,
    )
    return {"status": "initialized", "run_id": run.pk if run else None}


@shared_task(
    name="monitor.tasks.execute_trend_narrative_stage",
    bind=False,
    autoretry_for=(),
    max_retries=0,
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def execute_trend_narrative_stage(
    *, call_id: int, owner: str = "", fence: int = 0
) -> dict[str, object]:
    """One provider-call ledger row, hence at most one provider transport."""
    from monitor.trend_narrative_tasks import execute_per_brand_stage

    return execute_per_brand_stage(call_id, owner=owner, fence=fence)


@shared_task(
    name="monitor.tasks.finalize_trend_narrative_run",
    bind=False,
    autoretry_for=(),
    max_retries=0,
    ignore_result=True,
    acks_late=True,
    reject_on_worker_lost=True,
)
def finalize_trend_narrative_run(*, run_id: int) -> dict[str, object]:
    from monitor.trend_narrative_tasks import finalize_per_brand_run

    return {"status": "activated" if finalize_per_brand_run(run_id) else "waiting"}


@shared_task(name="monitor.tasks.run_cycle", bind=True, max_retries=2)
def run_cycle(self, dry_run: bool = False) -> dict:
    """Run one x-monitor v2 harvest cycle.

    Returns a stats dict that Celery stores in the result backend.
    """
    if dry_run:
        return _execute_cycle(dry_run=True)

    from monitor.run_lock import harvest_writer_lock

    with harvest_writer_lock(
        execution_mode="live",
        entrypoint="celery.run_cycle",
    ) as lease:
        if not lease.acquired:
            contention = lease.contention.as_dict() if lease.contention else {}
            logger.warning("monitor run_cycle skipped: %s", contention)
            return {
                "status": "skipped",
                "degraded": {"writer_lock": contention},
                "calls": [],
                "totals": {"n_calls_planned": 0, "n_calls_run": 0},
            }
        return _execute_cycle(dry_run=False)


def _execute_cycle(*, dry_run: bool) -> dict:
    from monitor.cycle import CycleRunner
    from x_monitor.relevancy import build_binary_relevancy_llm_call

    logger.info("monitor run_cycle starting (dry_run=%s)", dry_run)
    cfg = load_config(Path("config.yaml"))
    relevancy_client = None
    try:
        from x_monitor.reattribute import build_relevancy_client_from_env

        relevancy_client = build_relevancy_client_from_env(cfg)
    except Exception as exc:  # noqa: BLE001 - preserve existing no-op fallback
        logger.warning("failed to build relevancy client: %s", exc)
    relevancy_llm_call = build_binary_relevancy_llm_call(
        client=relevancy_client,
        model=cfg.llm.relevancy_model,
        timeout_seconds=cfg.harvest.relevancy_timeout_seconds,
    )
    targeted_extraction_calls = {}
    targeted_extraction = getattr(cfg, "targeted_extraction", None)
    if targeted_extraction is not None and targeted_extraction.enabled:
        from core.targeted_extraction import build_targeted_extraction_calls

        targeted_extraction_calls = build_targeted_extraction_calls(
            client=relevancy_client,
            roles=targeted_extraction.roles,
            timeout_seconds=targeted_extraction.request_timeout_seconds,
        )
    runner = CycleRunner(cfg=cfg,
        dry_run=dry_run,
        cycle_kind="scheduled",
        _relevancy_llm_call=relevancy_llm_call,
        _targeted_extraction_calls=targeted_extraction_calls,
    )
    try:
        stats = runner.run()
        from monitor.trend_narrative_dispatch import (
            dispatch_harvest_completion,
        )

        dispatch_harvest_completion(stats, dry_run=dry_run)
        logger.info("monitor run_cycle complete: %s", stats.get("status"))
        return stats
    except Exception:
        logger.exception("monitor run_cycle failed")
        # Don't auto-retry — Celery beat will fire the next cycle on schedule
        raise


@shared_task(name="monitor.tasks.refresh_editorial", autoretry_for=(), max_retries=0,
             ignore_result=True, acks_late=True, reject_on_worker_lost=True,
             soft_time_limit=660, time_limit=720)
def refresh_editorial(envelope):
    from django.utils import timezone

    from core.models import EditorialPicture
    from monitor.editorial.dispatch import dispatch_poll
    from monitor.editorial.service import run_editorial
    # Recover due polls after broker loss; the database claim coalesces duplicates.
    for pk in EditorialPicture.objects.filter(state="pending", next_poll_at__lte=timezone.now()).values_list("pk", flat=True)[:20]:
        dispatch_poll(pk)
    return run_editorial(envelope)


@shared_task(name="monitor.tasks.chatter_stage", autoretry_for=(), max_retries=0,
             ignore_result=True, acks_late=True, reject_on_worker_lost=True,
             soft_time_limit=600, time_limit=660)
def chatter_stage(stage, *args):
    from monitor.editorial.dispatch import clear_chatter_wakeup

    clear_chatter_wakeup(stage, args)
    if stage == "gather":
        from monitor.editorial.chatter_chain import enqueue
        from monitor.editorial.chatter_gathering import gather_trends

        return gather_trends(*args, enqueue=enqueue)

    from monitor.editorial.chatter_chain import (
        resume_chatter_discovery,
        review_chatter,
        run_chatter,
        select_chatter,
        write_chatter,
    )

    functions = {"discover": run_chatter, "resume-discovery": resume_chatter_discovery,
                 "select": select_chatter, "write": write_chatter, "review": review_chatter}
    if stage not in functions:
        raise ValueError("unsupported Chatter stage")
    return functions[stage](*args)


@shared_task(name="monitor.tasks.poll_editorial_picture", autoretry_for=(), max_retries=0,
             ignore_result=True, acks_late=True, reject_on_worker_lost=True,
             soft_time_limit=170, time_limit=180)
def poll_editorial_picture(picture_id):
    from monitor.editorial.config import load_editorial_config
    from monitor.editorial.dispatch import dispatch_poll
    from monitor.editorial.media import poll_derivative
    result = poll_derivative(picture_id, load_editorial_config())
    if result.reschedule:
        dispatch_poll(result.picture.pk)
    return {"state": result.picture.state}


@shared_task(name="monitor.tasks.edit_content_picture", autoretry_for=(), max_retries=0,
             ignore_result=True, acks_late=True, reject_on_worker_lost=True,
             soft_time_limit=170, time_limit=180)
def edit_content_picture(content_kind, content_id, source_platform="x"):
    from monitor.editorial.bindings import picture_for_content
    return picture_for_content(content_kind, content_id, source_platform=source_platform)


@shared_task(name='monitor.tasks.research_chatter_person', queue='graphics-review', autoretry_for=(), max_retries=0,
             ignore_result=True, acks_late=True, reject_on_worker_lost=True, soft_time_limit=450, time_limit=480)
def research_chatter_person(work_id):
    from core.staff_assets.person_research import run_research
    from monitor.editorial.graphics_dispatch import require_shared_media

    require_shared_media()
    return run_research(work_id)


@shared_task(name='monitor.tasks.advance_graphics_package', autoretry_for=(), max_retries=0,
             ignore_result=True, acks_late=True, reject_on_worker_lost=True,
             soft_time_limit=145, time_limit=150)
def advance_graphics_package(run_id):
    """Advance one persisted Graphics stage; no provider retry is implicit."""
    from monitor.editorial.graphics_dispatch import (
        dispatch_action,
        dispatch_review,
        require_shared_media,
    )
    from monitor.editorial.graphics_pipeline import advance_step, finalize_if_done

    require_shared_media()
    result = advance_step(run_id)
    action = result.get('next_action')
    if action:
        dispatch_action(run_id, result)
    # Review is independent of video generation and never gates publication.
    if result.get('review_due') and action != 'review':
        dispatch_review(run_id)
    finalize_if_done(run_id)
    return result


@shared_task(name='monitor.tasks.submit_graphics_video', autoretry_for=(), max_retries=0,
             ignore_result=True, acks_late=True, reject_on_worker_lost=True,
             soft_time_limit=145, time_limit=150)
def submit_graphics_video(run_id, text_id):
    """Submit at most one video with a fenced run lease."""
    from uuid import uuid4

    from monitor.editorial.graphics_dispatch import (
        dispatch_creation,
        dispatch_video_poll,
        require_shared_media,
    )
    from monitor.editorial.graphics_packages import claim_package, release_package
    from monitor.editorial.graphics_pipeline import finalize_if_done
    from monitor.editorial.graphics_video import submit_video_job

    require_shared_media()
    owner = f'graphics-video-{uuid4()}'
    claim = claim_package(run_id, owner=owner, lease_seconds=180)
    if claim is None:
        return {'state': 'busy'}
    try:
        result = submit_video_job(run_id, text_id, owner=claim.owner, fence=claim.fence)
    finally:
        release_package(run_id, owner=claim.owner, fence=claim.fence)
    if result.get('state') == 'pending' and result.get('job_id'):
        dispatch_video_poll(result['job_id'], countdown=result.get('countdown', 5))
    elif result.get('state') == 'failed':
        dispatch_creation(run_id=run_id)
    finalize_if_done(run_id)
    return result


@shared_task(name='monitor.tasks.poll_graphics_video', autoretry_for=(), max_retries=0,
             ignore_result=True, acks_late=True, reject_on_worker_lost=True,
             soft_time_limit=145, time_limit=150)
def poll_graphics_video(picture_id):
    """Poll one saved job ID; never re-submit its provider request."""
    from monitor.editorial.graphics_dispatch import (
        dispatch_creation,
        dispatch_video_poll,
        require_shared_media,
    )
    from monitor.editorial.graphics_pipeline import finalize_if_done
    from monitor.editorial.graphics_video import poll_video_job

    require_shared_media()
    result = poll_video_job(picture_id)
    if result.get('reschedule') and result.get('job_id'):
        dispatch_video_poll(result['job_id'], countdown=result.get('countdown', 5))
    elif result.get('state') in {'completed', 'failed'} and result.get('run_id'):
        dispatch_creation(run_id=result['run_id'])
    if result.get('run_id'):
        finalize_if_done(result['run_id'])
    return result


@shared_task(name='monitor.tasks.review_graphics_package', autoretry_for=(), max_retries=0,
             ignore_result=True, acks_late=True, reject_on_worker_lost=True,
             soft_time_limit=145, time_limit=150)
def review_graphics_package(run_id):
    """Generate one nonblocking admin review on its isolated queue."""
    from monitor.editorial.graphics_dispatch import require_shared_media
    from monitor.editorial.graphics_pipeline import finalize_if_done, review_step

    require_shared_media()
    result = review_step(run_id)
    finalize_if_done(run_id)
    return result


# Only explicitly configured Graphics workers start this recovery loop. It is
# not Celery beat and does not alter harvesting or any existing scheduler.
from celery.signals import worker_ready, worker_shutdown


@worker_ready.connect(weak=False)
def _start_graphics_reconciler(**kwargs):
    from monitor.editorial.graphics_dispatch import start_reconciler

    start_reconciler()
    # A one-time wake-up reuses the existing worker and harvest clock, no beat.
    from monitor.editorial.dispatch import recover_chatter_starts

    recover_chatter_starts()


@worker_shutdown.connect(weak=False)
def _stop_graphics_reconciler(**kwargs):
    from monitor.editorial.graphics_dispatch import stop_reconciler

    stop_reconciler()
