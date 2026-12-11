"""Idempotent maintenance command for Rollout 1 Pulse data quality:
1. Repoint stranded Products on 0-post shadow Brand rows (e.g. alibaba, tencent,
   baidu, or Chinese-named publisher-* brands) to their canonical tracked Brand.
2. Backfill CollectionObservation.product_id for unlinked artificial_analysis and
   opencode observations using the unified product matcher.
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand
from django.db import transaction

from core.artificial_analysis import backfill_unlinked_observations
from core.models import Brand, BrandKeyword, PostBrand, Product
from core.publisher_accounts import resolve_company_brand_alias


class Command(BaseCommand):
    help = "Repoint shadow-brand products to tracked brands and backfill unlinked AA/OpenCode observations."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report planned updates without modifying the database.",
        )

    def handle(self, *args, **options):
        dry_run = bool(options["dry_run"])

        repointed_brands = []
        products_repointed = 0

        # Identify shadow brands whose display_name or nickname maps to a different tracked brand
        # AND that have zero posts in posts_brands.
        brands_with_posts = set(
            PostBrand.objects.values_list("brand_id", flat=True).distinct()
        )
        brands_with_keywords = set(
            BrandKeyword.objects.values_list("brand_id", flat=True).distinct()
        )
        for brand in Brand.objects.filter(is_sentinel=False).order_by("nickname"):
            if brand.nickname in brands_with_posts or brand.nickname in brands_with_keywords:
                continue
            target = (
                resolve_company_brand_alias(brand.display_name)
                or resolve_company_brand_alias(brand.nickname)
            )
            if not target or target == brand.nickname or target not in brands_with_posts:
                continue
            qs = Product.objects.filter(brand_id=brand.nickname)
            count = qs.count()
            if count == 0:
                continue
            repointed_brands.append(
                {
                    "from_brand": brand.nickname,
                    "from_display_name": brand.display_name,
                    "to_brand": target,
                    "products": count,
                }
            )
            if not dry_run:
                with transaction.atomic():
                    qs.update(brand_id=target)
            products_repointed += count

        obs_result = backfill_unlinked_observations(
            source_ids=("artificial_analysis", "opencode"),
            dry_run=dry_run,
        )

        summary = {
            "dry_run": dry_run,
            "shadow_brands_repointed": repointed_brands,
            "products_repointed": products_repointed,
            "observations_backfill": obs_result,
        }
        self.stdout.write(json.dumps(summary, indent=2, ensure_ascii=False))
