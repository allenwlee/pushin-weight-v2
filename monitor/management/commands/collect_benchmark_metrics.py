"""Bounded manual collection; no catalog refresh and no scheduler activation."""

import json
import os
import uuid
from contextlib import nullcontext
from datetime import date

import httpx
from django.core.exceptions import ObjectDoesNotExist
from django.core.management.base import BaseCommand, CommandError

from core.benchmark_gdpx import GdpxError
from core.benchmark_metric_identity import SOURCE_STATISTICS_POLICY
from core.benchmark_metric_store import collection_lock, persist_source
from core.benchmark_metric_timing import aware_instant
from core.measurement_taxonomy import digest, require
from core.models import MetricCollectionContract
from scripts.benchmark_download_collector import sources
from scripts.benchmark_download_collector.identity import days

READERS = frozenset({"hf", "openrouter", "opencode", "arena", "gdpx"})


def reader_requests(requests):
    """Request references as plain strings; stored payloads reject UUID objects."""
    return [
        {
            **request,
            "request_id": None
            if request["request_id"] is None
            else str(request["request_id"]),
        }
        for request in requests
    ]


def gdpx_previous_probe(contract):
    """The version probe recorded on this contract's latest GDPx publication."""
    from core.models import CollectionObservation

    marker = (
        CollectionObservation.objects.filter(
            run__job__contract=contract,
            run__job__source_id="gdpx",
            run__job__purpose="metric",
            run__status__in=["success", "partial"],
            observation_kind="publication_marker",
        )
        .order_by("-published_date", "-observed_at", "-pk")
        .first()
    )
    if marker is None:
        return None
    return {
        "label": marker.provider_revision,
        "task_totals_sha256": marker.payload_sha256,
    }


def record_failure_code(run, code):
    """Replace the generic rejected-payload code with the reader's typed cause.

    The store marks any error payload ``invalid_source_data``; a typed GDPx
    failure is more specific, and ``collection_status`` reports it from the run.
    """
    from django.db import transaction
    from django.utils import timezone

    from core.models import CollectionAttempt, CollectionRun

    if run.status != "failed" or run.error_code != "invalid_source_data":
        return
    with transaction.atomic():
        CollectionRun.objects.filter(
            pk=run.pk, status="failed", error_code="invalid_source_data"
        ).update(error_code=code, updated_at=timezone.now())
        CollectionAttempt.objects.filter(
            run_id=run.pk, stop_reason="invalid_source_data"
        ).update(stop_reason=code)
    run.refresh_from_db(fields=["error_code", "updated_at"])


class Command(BaseCommand):
    stealth_options = ("http_client", "initial_release_reading", "require_pulse_scope")
    help = "Collect a reviewed source into shared metric history; requires --apply."

    def add_arguments(self, parser):
        parser.add_argument("--contract", required=True)
        parser.add_argument(
            "--source",
            required=True,
            choices=["hf", "github", "openrouter", "arena", "opencode", "gdpx"],
        )
        parser.add_argument("--start-date", required=True)
        parser.add_argument("--end-date", required=True)
        parser.add_argument("--batch-id", default=None)
        parser.add_argument("--job", default=None)
        parser.add_argument("--slot", default=None)
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--isolated-review", action="store_true")
        parser.add_argument("--max-requests", type=int, default=20)
        parser.add_argument("--max-seconds", type=int, default=120)
        parser.add_argument("--max-bytes", type=int, default=8 * 1024 * 1024)
        parser.add_argument(
            "--openrouter-key-env", default="BENCHMARK_OPENROUTER_API_KEY"
        )

    def handle(self, *args, **options):
        claim = None
        budget = None
        try:
            contract = MetricCollectionContract.objects.get(pk=options["contract"])
            source = options["source"]
            days(options["start_date"], options["end_date"])
            if source not in contract.source_configuration:
                raise ValueError("source outside contract")
            if (
                not 1 <= options["max_requests"] <= 100
                or not 1 <= options["max_seconds"] <= 300
                or not 1 <= options["max_bytes"] <= 32 * 1024 * 1024
            ):
                raise ValueError("resource budget outside allowed range")
            for key in ("max_requests", "max_seconds", "max_bytes"):
                options[key] = min(
                    options[key],
                    contract.source_configuration[source].get(key, options[key]),
                )
            if not options["apply"]:
                self.stdout.write(
                    json.dumps(
                        {
                            "applied": False,
                            "source": source,
                            "selected_subjects": contract.mappings.filter(
                                purpose="metric", source_id=source
                            ).count(),
                        }
                    )
                )
                return
            if (
                contract.source_configuration[source].get("eligibility_policy")
                == SOURCE_STATISTICS_POLICY
            ):
                from core.models import CollectionJob
                from core.source_metric_projection import replay_saved_evidence

                if not options["job"]:
                    raise ValueError("source statistics require a reviewed source job")
                selected = CollectionJob.objects.get(pk=options["job"])
                if (
                    selected.contract_id != contract.pk
                    or selected.source_id != source
                    or selected.campaign_settings.get("phase") != "replay"
                ):
                    raise ValueError(
                        "source-statistics acquisition hook is unavailable; select a saved-evidence replay job"
                    )
                run = replay_saved_evidence(selected.pk)
                self.stdout.write(
                    json.dumps(
                        {
                            "run_id": str(run.pk),
                            "status": run.status,
                            "selected_count": run.selected_count,
                            "success_count": run.success_count,
                            "request_count": run.request_count,
                        }
                    )
                )
                return
            if source not in READERS:
                raise ValueError("unsupported metric source")
            if options["job"]:
                from core.benchmark_attribution import enforce_source_collection
                from core.collection_state import claim_job, fenced_run
                from core.models import CollectionJob

                job = CollectionJob.objects.get(pk=options["job"])
                enforce_source_collection(
                    contract, source, isolated_review=options["isolated_review"]
                )
                if (
                    job.contract_id != contract.pk
                    or job.source_id != source
                    or job.operation != "collect_metrics"
                ):
                    raise ValueError("metric job/contract/source mismatch")
                from core.data_source_backfill_opencode import (
                    history_window,
                    is_opencode_history,
                    is_release_publication_history,
                )
                if is_opencode_history(job) or is_release_publication_history(job):
                    first, last = history_window(job)
                    require((options['start_date'], options['end_date']) == (first, last),
                            'requested dates differ from sealed source history bounds')
                for flag, name in (
                    ("max_requests", "requests"),
                    ("max_seconds", "seconds"),
                    ("max_bytes", "bytes"),
                ):
                    options[flag] = min(options[flag], job.budgets[name])
                claim = claim_job(
                    job.pk, typed=True, expected_slot=options["slot"],
                    initial_release_reading=options.get("initial_release_reading", False),
                    require_pulse_scope=options.get("require_pulse_scope", False),
                )
                with fenced_run(claim) as (_, active):
                    require(options["slot"] is None or active.scheduled_slot_at == aware_instant(options["slot"]),
                            "metric schedule slot differs from claimed slot")
            batch = (
                uuid.UUID(options["batch_id"]) if options["batch_id"] else uuid.uuid4()
            )
            params = {
                "start_date": options["start_date"],
                "end_date": options["end_date"],
            }
            key = digest([contract.contract_hash, source, str(batch), params])
            if claim is not None:
                key = active.ingestion_key
            with (
                (nullcontext(options["http_client"]) if options.get("http_client") else httpx.Client()) as client,
                (
                    collection_lock(contract, source)
                    if claim is not None
                    else nullcontext()
                ),
            ):
                budget = sources.Budget(
                    client,
                    max_requests=options["max_requests"],
                    max_seconds=options["max_seconds"],
                    max_bytes=options["max_bytes"],
                    cumulative=claim is not None,
                )

                failure = {}

                def fetch():
                    try:
                        return fetch_source()
                    except sources.SourceError as exc:
                        result = {
                            "status": "error",
                            "rows": [],
                            "request_count": options["max_requests"] - budget.remaining,
                        }
                        if isinstance(exc, GdpxError):
                            failure["code"] = exc.code
                            result.update(
                                error_code=exc.code,
                                error_detail=exc.detail,
                                requests=reader_requests(exc.requests),
                            )
                        return result

                def fetch_source():
                    if source == "hf":
                        selected = [
                            {
                                "product_key": str(m.subject.product_id),
                                **(
                                    {
                                        "account_identifier": m.external_identifier,
                                        "account_kind": m.identifier_scope_code,
                                    }
                                    if m.source_subject_kind == "account"
                                    else {"repo_id": m.external_identifier}
                                ),
                            }
                            for m in contract.mappings.filter(
                                purpose="metric", source_id="hf"
                            ).select_related("subject")
                        ]
                        result = sources.hf(budget, selected)
                    elif source == "openrouter":
                        result = sources.openrouter(
                            budget,
                            params["start_date"],
                            params["end_date"],
                            key=os.environ.get(options["openrouter_key_env"]),
                        )
                    elif source == "opencode":
                        result = sources.opencode(
                            budget,
                            [
                                {
                                    "external_identifier": m.external_identifier,
                                    "endpoint_path": m.identifier_metadata[
                                        "endpoint_path"
                                    ],
                                }
                                for m in contract.mappings.filter(
                                    purpose="metric", source_id=source
                                )
                            ],
                        )
                        if options["job"] and job.job_key.startswith(("release-metric:", "release-history:")):
                            # capture_budget owns the full wire response. Keep
                            # only its digest and selected rows in this payload.
                            for check in result.get("endpoint_checks", []):
                                check.pop("native_payload", None)
                        if options['job'] and is_opencode_history(job):
                            from core.data_source_backfill_opencode import (
                                select_history_window,
                            )
                            result = select_history_window(result, params['start_date'], params['end_date'])
                    elif source == "gdpx":
                        result = sources.gdpx(
                            budget, previous_probe=gdpx_previous_probe(contract)
                        )
                        result["requests"] = reader_requests(result["requests"])
                    elif source == "arena":
                        result = sources.arena(
                            budget,
                            params["start_date"],
                            params["end_date"],
                            # A sealed missing-day window cannot use today's board
                            # or bring unrelated carry-in publications into storage.
                            **({"history": True, "carry_in_days": 0}
                               if options["job"] and is_release_publication_history(job) else {}),
                            config=contract.source_configuration[source].get(
                                "config", "text_style_control"
                            ),
                        )
                    else:
                        raise ValueError("unsupported metric source")
                    if (options["job"] and (
                        options.get("require_pulse_scope")
                        or options.get("initial_release_reading")
                        or job.job_key.startswith(("release-metric:", "release-history:"))
                    )
                            and source in {"openrouter", "arena"} and result.get("status") == "ok"):
                        from core.model_history_publications import (
                            select_publication_rows,
                        )

                        native_ids = set(contract.mappings.filter(source_id=source, purpose="metric")
                                         .values_list("external_identifier", flat=True))
                        require(len(native_ids) == 1, "release measurement must select one native product")
                        result = select_publication_rows(result, source, native_ids)
                    result["request_count"] = options["max_requests"] - budget.remaining
                    return result

                fetched = None
                if claim is not None:
                    from core.collection_capture import capture_budget

                    with capture_budget(
                        claim,
                        budget,
                        scope_kind="metric_fetch",
                        scope_key="source",
                        ownership={"contract_id": str(contract.pk)},
                        typed=True,
                        requested_start_date=date.fromisoformat(params["start_date"]),
                        requested_end_date=date.fromisoformat(params["end_date"]),
                    ):
                        fetched = fetch()
                if (
                    claim is not None
                    and len(fetched.get("rows", [])) > job.budgets["items"]
                ):
                    raise ValueError("metric job item cap")
                run = persist_source(
                    contract,
                    source,
                    key,
                    isolated_review=options["isolated_review"],
                    request_params=params,
                    source_metadata={
                        "ingestion_mode": "direct",
                        "adapter_version": contract.source_configuration[source][
                            "adapter_key"
                        ],
                        "batch_id": str(batch),
                        "physical_bytes_received": budget.total_bytes_read,
                    },
                    payload=fetched,
                    fetch=fetch if claim is None else None,
                    batch_id=batch,
                    claim=claim,
                    transport_budget=budget,
                )
                if failure:
                    record_failure_code(run, failure["code"])
            self.stdout.write(
                json.dumps(
                    {
                        "run_id": str(run.pk),
                        "status": run.status,
                        "selected_count": run.selected_count,
                        "success_count": run.success_count,
                        "request_count": run.request_count,
                    }
                )
            )
            if run.status in {"failed", "aborted"}:
                raise CommandError(
                    f"Collection {run.status}: {run.error_code or 'no usable selected subjects'}"
                )
        except (ValueError, KeyError, ObjectDoesNotExist) as exc:
            if claim is not None:
                from core.collection_state import StaleClaim, fenced_run, finish_run

                try:
                    with fenced_run(claim) as (_, failed):
                        failed.physical_bytes_received = budget.total_bytes_read if budget else 0
                        failed.save(update_fields=["physical_bytes_received", "updated_at"])
                        finish_run(
                            claim, status="failed", typed=True,
                            physical_accounting_complete=False,
                            error_code="invalid_metric_execution",
                            request_count=options["max_requests"] - budget.remaining if budget else 0,
                        )
                except StaleClaim:
                    pass
            raise CommandError(str(exc)) from exc
