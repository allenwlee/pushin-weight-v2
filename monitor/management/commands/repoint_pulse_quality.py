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
from django.db.models import Exists, OuterRef

from core.artificial_analysis import backfill_unlinked_observations
from core.models import (
    Brand,
    BrandKeyword,
    PostBrand,
    PostBrandProduct,
    Product,
    ProductAlias,
)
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
        # AND that have zero posts in posts_brands. Use EXISTS per Brand rather than scanning
        # the multi-million-row posts_brands table with SELECT DISTINCT.
        brands_with_posts = set(
            Brand.objects.filter(
                Exists(PostBrand.objects.filter(brand_id=OuterRef("pk")))
            ).values_list("nickname", flat=True)
        )
        brands_with_posts_cf = {b.casefold() for b in brands_with_posts}
        brands_with_keywords = set(
            BrandKeyword.objects.values_list("brand_id", flat=True).distinct()
        )
        candidate_brands = (
            Brand.objects.filter(
                Exists(Product.objects.filter(brand_id=OuterRef("pk"))),
                is_sentinel=False,
            )
            .exclude(nickname__in=brands_with_posts | brands_with_keywords)
            .order_by("nickname")
        )
        for brand in candidate_brands:
            target = (
                resolve_company_brand_alias(brand.display_name)
                or resolve_company_brand_alias(brand.nickname)
            )
            if (
                not target
                or target.casefold() == brand.nickname.casefold()
                or target.casefold() not in brands_with_posts_cf
            ):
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
                from core.product_aliases import normalize_name_alias
                from monitor.management.commands.merge_duplicate_products import (
                    merge_duplicate_product_into_winner,
                )

                with transaction.atomic():
                    existing_target_by_norm = {
                        normalize_name_alias(p.display_name or ""): p
                        for p in Product.objects.select_for_update()
                        .filter(brand_id=target)
                        .exclude(disabled=True)
                        .order_by("pk")
                        if normalize_name_alias(p.display_name or "")
                    }
                    repoint_ids = []
                    for prod in list(qs.select_for_update().order_by("pk")):
                        norm = normalize_name_alias(prod.display_name or "")
                        collision = existing_target_by_norm.get(norm) if norm else None
                        if collision is not None and collision.pk != prod.pk:
                            merge_duplicate_product_into_winner(collision, prod)
                        else:
                            Product.objects.filter(pk=prod.pk).update(brand_id=target)
                            repoint_ids.append(prod.pk)
                            if norm:
                                existing_target_by_norm[norm] = prod
                    if repoint_ids:
                        ProductAlias.objects.filter(
                            product_id__in=repoint_ids,
                            scoped_brand_id=brand.nickname,
                        ).update(scoped_brand_id=target)
                        old_edges = list(
                            PostBrandProduct.objects.filter(
                                product_id__in=repoint_ids,
                                brand_id=brand.nickname,
                            )
                        )
                        if old_edges:
                            PostBrandProduct.objects.bulk_create(
                                [
                                    PostBrandProduct(
                                        post_id=edge.post_id,
                                        brand_id=target,
                                        product_id=edge.product_id,
                                        observed_name=edge.observed_name,
                                        source_evidence=edge.source_evidence,
                                        verification_policy_version=edge.verification_policy_version,
                                        created_at=edge.created_at,
                                    )
                                    for edge in old_edges
                                ],
                                ignore_conflicts=True,
                            )
                            PostBrandProduct.objects.filter(
                                product_id__in=repoint_ids,
                                brand_id=brand.nickname,
                            ).delete()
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
