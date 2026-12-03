"""Preserve the deployed maintenance entry point while refreshing both datasets."""

import json
from time import monotonic

from django.conf import settings
from django.core.management.base import CommandError

from monitor.management.commands.refresh_materializations import (
    Command as RefreshCommand,
)


class Command(RefreshCommand):
    def format_results(self, results):
        return {**results['home.brand_time_counts.v1'], 'materializations': results}

    def handle(self, *args, **options):
        started = monotonic()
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
            remaining = 14 * 60 - (monotonic() - started)
            result = (
                publish_prepared_readers(seconds=remaining)
                if remaining >= COMPONENT_SECONDS else {"status": "maintenance_budget"}
            )
            self.stderr.write(json.dumps({"prepared_readers": result}, sort_keys=True))
