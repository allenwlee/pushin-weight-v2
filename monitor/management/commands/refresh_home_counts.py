"""Preserve the deployed maintenance entry point while refreshing both datasets."""

import json
from time import monotonic

from django.conf import settings
from django.core.management.base import CommandError

from monitor.management.commands.refresh_materializations import (
    Command as RefreshCommand,
)


class Command(RefreshCommand):
    MAINTENANCE_BUDGET_SECONDS = 14 * 60
    PUBLICATION_FLOOR_MARGIN_SECONDS = 30

    def format_results(self, results):
        return {**results['home.brand_time_counts.v1'], 'materializations': results}

    def _allow_materialization_start(self, definition):
        if not settings.PREPARED_READER_CACHE_URL:
            return True
        from monitor.prepared_reader_publisher import PUBLISH_SECONDS

        floor = PUBLISH_SECONDS + self.PUBLICATION_FLOOR_MARGIN_SECONDS
        elapsed = monotonic() - self._started
        return elapsed < (self.MAINTENANCE_BUDGET_SECONDS - floor)

    def handle(self, *args, **options):
        started = monotonic()
        self._started = started
        try:
            super().handle(*args, **options)
        except CommandError:
            # The native command has already attempted each registered dataset.
            self._publish_prepared(started)
            raise
        self._publish_prepared(started)

    def _publish_prepared(self, started):
        if settings.PREPARED_READER_CACHE_URL:
            from monitor.prepared_reader_publisher import COMPONENT_SECONDS, publish_prepared_readers

            # Leave the next 15-minute maintenance opportunity room to start.
            remaining = self.MAINTENANCE_BUDGET_SECONDS - (monotonic() - started)
            result = (
                publish_prepared_readers(seconds=remaining)
                if remaining >= COMPONENT_SECONDS else {"status": "maintenance_budget"}
            )
            self.stderr.write(json.dumps({"prepared_readers": result}, sort_keys=True))
