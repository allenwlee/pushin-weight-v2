"""Collect daily Artificial Analysis API v2 (/free) LLM & media snapshots."""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError

from core.artificial_analysis import collect_artificial_analysis_snapshot


class Command(BaseCommand):
    help = "Fetch Artificial Analysis API v2 (/free) snapshots into collection_observations and metric_values."

    def add_arguments(self, parser):
        parser.add_argument(
            "--no-media",
            action="store_true",
            help="Skip the 6 image/video media endpoints and fetch only LLMs.",
        )
        parser.add_argument(
            "--require-key",
            action="store_true",
            help="Fail with CommandError if ARTIFICIAL_ANALYSIS_API_KEY is missing.",
        )

    def handle(self, *args, **options):
        result = collect_artificial_analysis_snapshot(
            include_media=not options["no_media"],
        )
        if options["require_key"] and result.get("status") == "skipped":
            raise CommandError("ARTIFICIAL_ANALYSIS_API_KEY is not set.")
        self.stdout.write(json.dumps(result))
