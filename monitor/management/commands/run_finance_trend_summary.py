"""Run the current hourly Finance Trend Summary slot end-to-end without Celery."""

import json
from datetime import UTC, datetime

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from monitor.trend_narrative_constants import hourly_runtime_enabled
from monitor.trend_narrative_tasks import _load_config, run_hourly_finance_summary


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument(
            "--slot",
            default="",
            help="Optional ISO-8601 UTC top-of-hour slot to run explicitly.",
        )

    def handle(self, *args, **options):
        now = timezone.now().astimezone(UTC)
        config = _load_config()
        if (
            not hourly_runtime_enabled()
            or not config.enqueue_active
            or not config.provider_calls_active
        ):
            self.stdout.write(
                json.dumps({"status": "disabled", "errors": []}, sort_keys=True)
            )
            return
        raw_slot = str(options.get("slot") or "").strip()
        if raw_slot:
            slot = datetime.fromisoformat(raw_slot).astimezone(UTC)
        else:
            if now.minute < 10:
                self.stdout.write(
                    json.dumps({"status": "waiting_for_collection", "errors": []}, sort_keys=True)
                )
                return
            slot = now.replace(minute=0, second=0, microsecond=0)
        result = run_hourly_finance_summary(slot)
        self.stdout.write(json.dumps(result, sort_keys=True))
        if result.get("errors"):
            raise CommandError(
                f"Finance Trend Summary completed with {len(result['errors'])} error(s)"
            )
