"""Prime public component results without collecting posts or publishing stories."""

import json

from django.core.management.base import BaseCommand, CommandError

from monitor.prepared_reader_publisher import publish_prepared_readers


class Command(BaseCommand):
    help = "Prime the configured shared store for prepared public reads."

    def add_arguments(self, parser):
        parser.add_argument("--home-only", action="store_true")

    def handle(self, *args, **options):
        result = publish_prepared_readers(home_only=options["home_only"])
        self.stdout.write(json.dumps(result, sort_keys=True))
        if result["status"] != "published":
            raise CommandError(f"Prepared reader prime status {result['status']}")
