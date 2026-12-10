"""Scheduler entry point, inert unless environment and reviewed sources enable it."""

import json
import traceback
import uuid
from datetime import UTC, timedelta
from io import StringIO

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core.benchmark_metric_operations import daily_collection_hour_utc
from core.collection_scheduling import dispatch_collection_roles, metric_authority
from core.models import (
    CollectionJob,
    CollectionRun,
    DataSource,
    MetricCollectionContract,
)


class Command(BaseCommand):
    help = (
        "Inspect due collections; --apply also requires explicit collection activation."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--contract",
            action="append",
            required=True,
            help="Repeat to process several contracts in one invocation.",
        )
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **options):
        if options["apply"] and not settings.BENCHMARK_COLLECTION_ENABLED:
            raise CommandError("Benchmark collection is disabled in this environment")
        contracts = options["contract"]
        # call_command(contract="...") passes the keyword value through unparsed.
        contracts = [contracts] if isinstance(contracts, str) else contracts
        now = timezone.now().astimezone(UTC)
        output, failed = [], []
        for identifier in contracts:
            try:
                self.collect_contract(identifier, options, now, output)
            except Exception as exc:  # isolate each contract
                if len(contracts) == 1:
                    # A single contract keeps its original error and skips roles.
                    raise
                # Each contract is isolated; report after the others finish.
                failed.append(identifier)
                detail = (
                    str(exc)
                    if isinstance(exc, CommandError)
                    else "".join(traceback.format_exception(exc)).rstrip()
                )
                self.stderr.write(f"Collection contract {identifier} failed: {detail}")
        output.extend(dispatch_collection_roles(execute=options["apply"], now=now))
        if options["apply"]:
            from core.artificial_analysis import (
                artificial_analysis_due_today,
                collect_artificial_analysis_snapshot,
            )

            try:
                if artificial_analysis_due_today(now=now):
                    aa_result = collect_artificial_analysis_snapshot(now=now)
                    output.append({"source": "artificial_analysis", **aa_result})
            except Exception as exc:
                self.stderr.write(
                    "Artificial Analysis collection failed: "
                    + "".join(traceback.format_exception(exc)).rstrip()
                )
        self.stdout.write(json.dumps(output))
        if failed:
            raise CommandError(
                f"{len(failed)} of {len(contracts)} collection contracts failed: "
                + ", ".join(failed)
            )

    def collect_contract(self, identifier, options, now, output):
        try:
            contract = MetricCollectionContract.objects.get(pk=identifier)
        except (MetricCollectionContract.DoesNotExist, ValueError) as exc:
            raise CommandError("Unknown collection contract") from exc
        for source, config in contract.source_configuration.items():
            registry = DataSource.objects.get(pk=source)
            authority = metric_authority(registry, contract.pk)
            if authority:
                if not CollectionJob.objects.filter(
                    pk=authority,
                    source=registry,
                    contract=contract,
                    operation="collect_metrics",
                    mode="recurring",
                ).exists():
                    raise CommandError("invalid metric scheduling authority identity")
                out = StringIO()
                call_command(
                    "collect_jobs_due",
                    job=authority,
                    execute=options["apply"],
                    max_requests=config.get("max_requests", 20),
                    max_seconds=config.get("max_seconds", 120),
                    max_bytes=config.get("max_bytes", 8388608),
                    stdout=out,
                )
                shared = json.loads(out.getvalue())
                if not shared:
                    raise CommandError(
                        "metric scheduling authority references a missing job"
                    )
                output.append({**shared[0], "authority": "shared"})
                continue
            enabled = config.get("scheduling_enabled", False) and registry.enabled
            latest = (
                CollectionRun.objects.filter(
                    job__contract=contract, job__source_id=source
                )
                .order_by("-started_at")
                .first()
            )
            interval = config.get("poll_seconds", 86400)
            hour = daily_collection_hour_utc(registry)
            bucket = int(now.timestamp()) // interval
            if hour is None:
                due = enabled and (
                    latest is None
                    or (now - latest.started_at).total_seconds() >= interval
                )
            else:
                slot = now.replace(hour=hour, minute=0, second=0, microsecond=0)
                due = (
                    enabled
                    and now >= slot
                    and (latest is None or latest.started_at < slot)
                )
                bucket = f"daily:{slot.isoformat()}"
            row = {
                "source": source,
                "enabled": enabled,
                "due": due,
                "applied": False,
                "daily_collection_hour_utc": hour,
            }
            if due and options["apply"]:
                end = now.date() - timedelta(
                    days=config.get("completed_day_lag", 1)
                    if source == "openrouter"
                    else 0
                )
                start = (
                    end - timedelta(days=config.get("recheck_days", 7) - 1)
                    if source == "openrouter"
                    else end
                )
                batch = uuid.uuid5(
                    uuid.NAMESPACE_URL, f"pw-benchmark:{contract.pk}:{source}:{bucket}"
                )
                call_command(
                    "collect_benchmark_metrics",
                    contract=str(contract.pk),
                    source=source,
                    start_date=start.isoformat(),
                    end_date=end.isoformat(),
                    batch_id=str(batch),
                    max_requests=config.get("max_requests", 20),
                    max_seconds=config.get("max_seconds", 120),
                    max_bytes=config.get("max_bytes", 8388608),
                    apply=True,
                    stdout=self.stdout,
                )
                row["applied"] = True
            output.append(row)
