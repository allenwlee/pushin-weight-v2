"""Preserve the deployed maintenance entry point while refreshing both datasets."""

import json

from django.conf import settings

from monitor.management.commands.refresh_materializations import (
    Command as RefreshCommand,
)


class Command(RefreshCommand):
    def format_results(self, results):
        return {**results['home.brand_time_counts.v1'], 'materializations': results}

    def handle(self, *args, **options):
        super().handle(*args, **options)
        if settings.PREPARED_READER_CACHE_URL:
            from monitor.prepared_reader_publisher import publish_prepared_readers

            result = publish_prepared_readers()
            self.stderr.write(json.dumps({"prepared_readers": result}, sort_keys=True))
