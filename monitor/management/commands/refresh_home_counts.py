"""Preserve the deployed maintenance entry point while refreshing both datasets."""

import json
from time import monotonic

from django.conf import settings

from monitor.management.commands.refresh_materializations import (
    Command as RefreshCommand,
)


class Command(RefreshCommand):
    def format_results(self, results):
        return {**results['home.brand_time_counts.v1'], 'materializations': results}

    def handle(self, *args, **options):
        started = monotonic()
        super().handle(*args, **options)
        if settings.PREPARED_READER_CACHE_URL:
            from monitor.prepared_reader_publisher import COMPONENT_SECONDS, publish_prepared_readers

            # Leave the next 15-minute maintenance opportunity room to start.
            remaining = 14 * 60 - (monotonic() - started)
            result = (
                publish_prepared_readers(seconds=remaining)
                if remaining >= COMPONENT_SECONDS else {"status": "maintenance_budget"}
            )
            self.stderr.write(json.dumps({"prepared_readers": result}, sort_keys=True))
