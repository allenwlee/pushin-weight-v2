"""Enqueue the current hourly Finance Trend Summary slot."""

from datetime import UTC

from django.core.management.base import BaseCommand
from django.utils import timezone

from monitor.tasks import refresh_hourly_finance_trend_summary
from monitor.trend_narrative_constants import hourly_runtime_enabled
from monitor.trend_narrative_tasks import _load_config


class Command(BaseCommand):
    help = __doc__

    def handle(self, *args, **options):
        now = timezone.now().astimezone(UTC)
        if not hourly_runtime_enabled() or not _load_config().enqueue_active:
            self.stdout.write("Finance Trend Summary enqueue disabled")
            return
        if now.minute < 10:
            self.stdout.write("Finance Trend Summary slot is waiting for collection")
            return
        slot = now.replace(minute=0, second=0, microsecond=0)
        result = refresh_hourly_finance_trend_summary.apply_async(
            kwargs={"slot": slot.isoformat()}, queue="trend-narratives",
            expires=3600 - now.minute * 60 - now.second,
        )
        self.stdout.write(f"Enqueued Finance Trend Summary {slot.isoformat()} task={result.id}")
