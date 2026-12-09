"""Preview or apply operator curation actions on ``product_aliases``."""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError
from django.core.serializers.json import DjangoJSONEncoder

from core.models import Product, ProductAlias
from core.product_aliases import (
    record_manual_alias,
    review_product_alias,
    validate_manual_alias,
)


def _serialize_alias(row: ProductAlias) -> dict:
    return {
        "id": row.pk,
        "product_id": row.product_id,
        "product_display_name": row.product.display_name,
        "alias": row.alias,
        "normalized_alias": row.normalized_alias,
        "alias_kind": row.alias_kind,
        "trust_status": row.trust_status,
        "scoped_brand_id": row.scoped_brand_id,
        "source_id": row.source_id,
        "policy_version": row.policy_version,
        "reviewed_by": row.reviewed_by,
        "reviewed_at": row.reviewed_at,
        "review_reason": row.review_reason,
    }


class Command(BaseCommand):
    help = "List, add, confirm, or reject ProductAlias rows. Dry-run preview unless --apply is passed."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["list", "add", "confirm", "reject"])
        parser.add_argument("--alias-id", type=int)
        parser.add_argument("--product-id", type=int)
        parser.add_argument("--alias")
        parser.add_argument("--scoped-brand")
        parser.add_argument("--trust-status", choices=ProductAlias.TrustStatus.values)
        parser.add_argument("--alias-kind", choices=ProductAlias.AliasKind.values)
        parser.add_argument("--limit", type=int, default=50)
        parser.add_argument("--reviewed-by")
        parser.add_argument("--reason")
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **options):
        action = options["action"]
        try:
            if action == "list":
                qs = ProductAlias.objects.select_related("product").order_by("-updated_at", "-id")
                if options["product_id"] is not None:
                    qs = qs.filter(product_id=options["product_id"])
                if options["trust_status"]:
                    qs = qs.filter(trust_status=options["trust_status"])
                if options["alias_kind"]:
                    qs = qs.filter(alias_kind=options["alias_kind"])
                rows = [_serialize_alias(row) for row in qs[: max(1, options["limit"])]]
                self._emit({"action": "list", "count": len(rows), "aliases": rows})
                return

            reviewed_by = (options.get("reviewed_by") or "").strip()
            reason = (options.get("reason") or "").strip()
            if not reviewed_by:
                raise ValueError("--reviewed-by is required")
            if not reason:
                raise ValueError("--reason is required")

            if action == "add":
                if options["product_id"] is None or not (options.get("alias") or "").strip():
                    raise ValueError("--product-id and --alias are required for add")
                product = Product.objects.get(pk=options["product_id"])
                raw_alias, normalized = validate_manual_alias(
                    product,
                    options["alias"],
                    reviewed_by=reviewed_by,
                    review_reason=reason,
                    scoped_brand_id=options.get("scoped_brand"),
                )
                if not options["apply"]:
                    self._emit(
                        {
                            "action": "add",
                            "applied": False,
                            "writes": 0,
                            "preview": {
                                "product_id": product.pk,
                                "product_display_name": product.display_name,
                                "alias": raw_alias,
                                "normalized_alias": normalized,
                                "alias_kind": ProductAlias.AliasKind.MANUAL_ALIAS,
                                "trust_status": ProductAlias.TrustStatus.CONFIRMED,
                                "scoped_brand_id": options.get("scoped_brand"),
                                "reviewed_by": reviewed_by,
                                "review_reason": reason,
                            },
                        }
                    )
                    return
                saved = record_manual_alias(
                    product,
                    raw_alias,
                    reviewed_by=reviewed_by,
                    review_reason=reason,
                    scoped_brand_id=options.get("scoped_brand"),
                )
                saved = ProductAlias.objects.select_related("product").get(pk=saved.pk)
                self._emit({"action": "add", "applied": True, "alias": _serialize_alias(saved)})
                return

            if options["alias_id"] is None:
                raise ValueError(f"--alias-id is required for {action}")
            current = ProductAlias.objects.select_related("product").get(pk=options["alias_id"])
            if current.trust_status == ProductAlias.TrustStatus.REJECTED and action == "confirm":
                raise ValueError("Cannot confirm a terminally rejected product alias")
            target_status = (
                ProductAlias.TrustStatus.CONFIRMED
                if action == "confirm"
                else ProductAlias.TrustStatus.REJECTED
            )
            if not options["apply"]:
                self._emit(
                    {
                        "action": action,
                        "applied": False,
                        "writes": 0,
                        "preview": {
                            "alias_id": current.pk,
                            "product_id": current.product_id,
                            "alias": current.alias,
                            "from_trust_status": current.trust_status,
                            "to_trust_status": target_status,
                            "reviewed_by": reviewed_by,
                            "review_reason": reason,
                        },
                    }
                )
                return
            updated = review_product_alias(
                current.pk,
                decision=action,
                reviewed_by=reviewed_by,
                review_reason=reason,
            )
            updated = ProductAlias.objects.select_related("product").get(pk=updated.pk)
            self._emit({"action": action, "applied": True, "alias": _serialize_alias(updated)})
        except (ValueError, Product.DoesNotExist, ProductAlias.DoesNotExist) as exc:
            raise CommandError(str(exc)) from exc

    def _emit(self, payload: dict) -> None:
        self.stdout.write(json.dumps(payload, cls=DjangoJSONEncoder, ensure_ascii=False, indent=2))
