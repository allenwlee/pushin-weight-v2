from __future__ import annotations

import json
import logging
import os
import signal
import threading
import time
import uuid
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections
from django.db.models import F, Q

from monitor.cycle import CycleRunner
from monitor.enrichment_budget import config_fingerprint
from scripts.database_lock import DatabaseLockError
from x_monitor.config import load_config

logger = logging.getLogger(__name__)
HEARTBEAT_INTERVAL_SECONDS = 600


def emit_enrichment_queue_heartbeat() -> dict[str, int]:
    """Emit one lightweight index-backed depth snapshot for the 3 enrichment queues."""
    from core.models import (
        PostEnrichmentState,
        ProductReleaseDetectionState,
        TargetedExtractionState,
    )
    from core.product_release_detection_queue import MAX_ATTEMPTS as DETECTION_MAX_ATTEMPTS

    counts = {
        "stage1_pending": PostEnrichmentState.objects.filter(
            classification_status="pending", source_collection_job_id__isnull=True
        ).count(),
        "mre_pending": TargetedExtractionState.objects.filter(
            role="model_release_extraction",
            prompt_version="model-release-extraction-v2",
            status__in=["pending", "failed"],
        ).count(),
        "pulse_detection_pending": ProductReleaseDetectionState.objects.filter(
            Q(completed_at__isnull=True) | Q(completed_at__lt=F("requested_at")),
            attempts__lt=DETECTION_MAX_ATTEMPTS,
        ).count(),
    }
    logger.info("enrichment_queue_heartbeat %s", json.dumps(counts, sort_keys=True))
    return counts


class Command(BaseCommand):
    help = "Drain the existing scheduled enrichment queue without collecting posts."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--json", action="store_true", dest="as_json")
        parser.add_argument("--pilot", action="store_true")
        parser.add_argument("--post-ids-file", type=Path)
        parser.add_argument("--max-batches", type=int)

    def handle(self, *args, **options):
        cfg = load_config(Path("config.yaml"))
        control = cfg.harvest.enrichment
        environment = os.environ.get("X_MONITOR_DEPLOYMENT_ENVIRONMENT")
        if environment not in {"staging", "production"} or not os.environ.get(
            "DATABASE_URL"
        ):
            raise CommandError("enrichment worker database/environment is invalid")
        max_batches = options["max_batches"]
        if max_batches is not None and max_batches < 1:
            raise CommandError("--max-batches must be positive")
        ids = None
        if options["post_ids_file"]:
            ids = set(json.loads(options["post_ids_file"].read_text()))
            if not ids or any(not isinstance(value, str) or not value for value in ids):
                raise CommandError("post IDs must be a nonempty JSON list of strings")
        if options["pilot"] and (ids is None or len(ids) > 200 or max_batches is None):
            raise CommandError(
                "pilot requires at most 200 exact post IDs and --max-batches"
            )
        if control.provider_calls_active and control.mode != "worker":
            raise CommandError("active worker requires worker mode")
        if options["pilot"] and not control.budget_window_id:
            raise CommandError("pilot requires an explicit budget window")
        if cfg.synthesis.concurrency > control.other_gemma_concurrency:
            raise CommandError(
                "commentary concurrency exceeds its declared Gemma allowance"
            )
        if not control.provider_calls_active and options["once"]:
            raise CommandError("enrichment provider calls are disabled")

        stopped = threading.Event()
        previous = {}
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGTERM, signal.SIGINT):
                previous[signum] = signal.signal(signum, lambda *_: stopped.set())
        batches = 0
        next_heartbeat_at = 0.0

        def maybe_emit_heartbeat() -> None:
            nonlocal next_heartbeat_at
            now_mono = time.monotonic()
            if now_mono < next_heartbeat_at:
                return
            next_heartbeat_at = now_mono + HEARTBEAT_INTERVAL_SECONDS
            try:
                emit_enrichment_queue_heartbeat()
            except Exception:
                logger.warning("enrichment_queue_heartbeat failed", exc_info=True)
        try:
            self.stdout.write(
                json.dumps(
                    {
                        "enrichment_worker": "active"
                        if control.provider_calls_active
                        else "idle",
                        "revision": os.environ.get("RENDER_GIT_COMMIT", "local"),
                        "config_fingerprint": config_fingerprint(cfg),
                        "process_limit": control.max_worker_processes,
                        "translation_slots": control.translation_concurrency,
                        "classification_slots": control.classification_concurrency,
                        "funding_mode": "fixed_pilot_allowance"
                        if options["pilot"] else "provider_key",
                    },
                    sort_keys=True,
                )
            )
            while not stopped.is_set():
                if not control.provider_calls_active:
                    maybe_emit_heartbeat()
                    stopped.wait(control.poll_seconds)
                    continue
                from x_monitor.reattribute import (
                    build_classifier_client_from_env,
                    build_translator_client_from_env,
                )

                purpose = (
                    {"deepinfra_key_env": "DEEPINFRA_ON_DEMAND"}
                    if options["pilot"]
                    else {}
                )
                clients = {
                    "translation": build_translator_client_from_env(cfg, **purpose),
                    "classification": build_classifier_client_from_env(cfg, **purpose),
                }
                if any(client is None for client in clients.values()):
                    raise CommandError("enrichment provider credential unavailable")
                runner = CycleRunner(
                    cfg=cfg,
                    cycle_kind="enrichment",
                    _post_fetch_clients=clients,
                    _max_llm_calls=control.max_calls_per_batch,
                )
                result = runner._run_post_fetch(
                    [],
                    run_id=f"enrichment-{uuid.uuid4().hex}",
                    fair_queue=True,
                    coalesce_feed_batches=ids is None and not options["once"] and max_batches is None,
                    post_ids=ids,
                    scope="pilot" if options["pilot"] else "continuous",
                    stop_event=stopped,
                )
                batches += 1
                self.stdout.write(json.dumps(result, sort_keys=True, default=str))
                maybe_emit_heartbeat()
                close_old_connections()
                reason = result.get("enrichment_stop_reason")
                if reason and reason not in {
                    "enrichment_batch_budget_exhausted",
                    "enrichment_stopping",
                }:
                    raise CommandError(reason)
                if options["once"] or (
                    max_batches is not None and batches >= max_batches
                ):
                    return
                if result.get("classification_batch_wait_only"):
                    remaining = result["classification_batch_wait_until"] - time.time()
                    stopped.wait(min(control.poll_seconds, max(0, remaining)))
                elif not result.get("n_enrichment_claimed"):
                    stopped.wait(control.poll_seconds)
        except DatabaseLockError as exc:
            raise CommandError(str(exc)) from exc
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
