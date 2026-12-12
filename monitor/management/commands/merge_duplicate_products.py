"""Online, zero-lock deduplication of active branded duplicate Products (U2).

Collapses active branded Product rows (`brand_id IS NOT NULL`, `disabled IS NOT TRUE`)
that share the same `(brand_id, normalize_name_alias(display_name))` onto one canonical
winner (preferring `repo_id IS NOT NULL`, then highest observation/mapping/edge/claim refs,
then lowest PK).

Safety guarantees:
- Strictly skips `brand_id IS NULL` rows (preserving legitimate community HF mirrors).
- Never runs `ALTER TABLE ... DISABLE TRIGGER` and never takes `ACCESS EXCLUSIVE` locks.
- Repoints all mutable operational tables (`PostBrandProduct`, `ProductAlias`,
  `ProductAliasEvidence`, `ProductVerificationProposal`, `TrendNarrativeSubject`,
  `CollectionObservation`, `ProductGroup`, `ProductRelationship`, `ProductGroupMembership`,
  and mutable `MeasurementSubject` children) to the canonical winner.
- Leaves immutable audit tables (`event_dossier_claims`, `product_release_details`,
  `discussion_window_snapshots`, `collection_corrections`, sealed `collection_job_targets`)
  untouched; if a duplicate still has frozen references, retires it via `disabled=True`
  (removing it from all active lookups, SmartMatcher, /pulse, and /general/chart/).
  Only deletes duplicates with zero frozen references.
"""

from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Count, Q

from core.models import (
    CollectionCorrection,
    CollectionJobTarget,
    CollectionObservation,
    DiscussionWindowSnapshot,
    EventDossierClaim,
    MeasurementSubject,
    PostBrandProduct,
    PostSubjectAttribution,
    Product,
    ProductAlias,
    ProductAliasEvidence,
    ProductGroup,
    ProductGroupMembership,
    ProductRelationship,
    ProductReleaseDetail,
    ProductVerificationProposal,
    SourceSubjectMapping,
    SubjectRelationship,
    TrendNarrativeSubject,
)
from core.product_aliases import normalize_name_alias

_TRUST_RANK = {"confirmed": 3, "corroborated": 2, "observed": 1, "rejected": 0}


def _repoint_measurement_subject(winner: Product, duplicate: Product) -> dict[str, int]:
    """Merge mutable MeasurementSubject children from duplicate -> winner; delete duplicate subject if unreferenced."""
    counts = {
        "subject_relationships_updated": 0,
        "post_subject_attributions_updated": 0,
        "source_subject_mappings_updated": 0,
        "measurement_subjects_deleted": 0,
        "frozen_subject_refs": 0,
    }
    dup_subj = MeasurementSubject.objects.filter(product_id=duplicate.product_key).first()
    if dup_subj is None:
        return counts

    win_subj = MeasurementSubject.objects.filter(product_id=winner.product_key).first()
    if win_subj is None:
        # Updating product_key on dup_subj itself triggers no child table constraint!
        dup_subj.product_id = winner.product_key
        dup_subj.save(update_fields=["product"])
        return counts

    # Both winner and duplicate have a MeasurementSubject: merge children dup_subj -> win_subj.
    # 1. SubjectRelationship (dedup + delete self-loops)
    for rel in list(
        SubjectRelationship.objects.filter(
            Q(parent_subject=dup_subj) | Q(child_subject=dup_subj)
        )
    ):
        new_parent_id = win_subj.pk if rel.parent_subject_id == dup_subj.pk else rel.parent_subject_id
        new_child_id = win_subj.pk if rel.child_subject_id == dup_subj.pk else rel.child_subject_id
        if new_parent_id == new_child_id:
            rel.delete()
            continue
        exists = SubjectRelationship.objects.filter(
            taxonomy_version_id=rel.taxonomy_version_id,
            parent_subject_id=new_parent_id,
            child_subject_id=new_child_id,
            relation_kind=rel.relation_kind,
        ).exclude(pk=rel.pk).exists()
        if exists:
            rel.delete()
        else:
            SubjectRelationship.objects.filter(pk=rel.pk).update(
                parent_subject_id=new_parent_id,
                child_subject_id=new_child_id,
            )
            counts["subject_relationships_updated"] += 1

    # 2. PostSubjectAttribution (dedup on uq_post_subject_assertion)
    for psa in list(PostSubjectAttribution.objects.filter(subject=dup_subj)):
        exists = PostSubjectAttribution.objects.filter(
            post_id=psa.post_id,
            subject=win_subj,
            taxonomy_version_id=psa.taxonomy_version_id,
            policy_version=psa.policy_version,
            assertion_key=psa.assertion_key,
        ).exists()
        if exists:
            psa.delete()
        else:
            PostSubjectAttribution.objects.filter(pk=psa.pk).update(subject=win_subj)
            counts["post_subject_attributions_updated"] += 1

    # 3. SourceSubjectMapping (skip if referenced by sealed job targets or frozen corrections)
    for mapping in list(SourceSubjectMapping.objects.filter(subject=dup_subj)):
        has_sealed_target = CollectionJobTarget.objects.filter(
            mapping=mapping, job__instructions_sealed_at__isnull=False
        ).exists()
        has_correction = CollectionCorrection.objects.filter(
            Q(before_mapping=mapping) | Q(after_mapping=mapping)
        ).exists()
        if has_sealed_target or has_correction:
            counts["frozen_subject_refs"] += 1
            continue
        collision = SourceSubjectMapping.objects.filter(
            source_id=mapping.source_id,
            source_subject_kind=mapping.source_subject_kind,
            identifier_scope_id=mapping.identifier_scope_id,
            normalized_identifier=mapping.normalized_identifier,
            subject=win_subj,
            purpose=mapping.purpose,
        ).first()
        if collision is not None:
            CollectionObservation.objects.filter(mapping=mapping).update(mapping=collision)
            CollectionJobTarget.objects.filter(
                mapping=mapping, job__instructions_sealed_at__isnull=True
            ).update(mapping=collision, subject=win_subj)
            for alias in list(ProductAlias.objects.filter(source_subject_mapping=mapping)):
                alias_exists = ProductAlias.objects.filter(
                    product_id=alias.product_id,
                    source_subject_mapping=collision,
                    normalized_alias=alias.normalized_alias,
                ).exclude(pk=alias.pk).exists()
                if alias_exists:
                    alias.delete()
                else:
                    ProductAlias.objects.filter(pk=alias.pk).update(source_subject_mapping=collision)
            mapping.delete()
            counts["source_subject_mappings_updated"] += 1
        else:
            SourceSubjectMapping.objects.filter(pk=mapping.pk).update(subject=win_subj)
            CollectionJobTarget.objects.filter(
                mapping=mapping, job__instructions_sealed_at__isnull=True
            ).update(subject=win_subj)
            counts["source_subject_mappings_updated"] += 1

    # 4. Unsealed CollectionJobTargets pointing directly to dup_subj without mapping
    CollectionJobTarget.objects.filter(
        subject=dup_subj, mapping__isnull=True, job__instructions_sealed_at__isnull=True
    ).update(subject=win_subj)

    # 5. Check remaining frozen references on dup_subj before deleting it
    sealed_targets = CollectionJobTarget.objects.filter(subject=dup_subj).count()
    frozen_snapshots = DiscussionWindowSnapshot.objects.filter(subject=dup_subj).count()
    remaining_mappings = SourceSubjectMapping.objects.filter(subject=dup_subj).count()
    counts["frozen_subject_refs"] += sealed_targets + frozen_snapshots + remaining_mappings
    if counts["frozen_subject_refs"] == 0:
        dup_subj.delete()
        counts["measurement_subjects_deleted"] = 1
    return counts


def _merge_product_aliases(winner: Product, duplicate: Product) -> int:
    """Repoint ProductAlias and ProductAliasEvidence rows from duplicate -> winner safely."""
    merged = 0
    for alias in list(ProductAlias.objects.filter(product=duplicate).order_by("pk")):
        existing = ProductAlias.objects.filter(
            product=winner,
            source_subject_mapping_id=alias.source_subject_mapping_id,
            normalized_alias=alias.normalized_alias,
        ).first()
        if existing is None:
            ProductAlias.objects.filter(pk=alias.pk).update(product=winner)
            merged += 1
            continue
        # Merge evidence onto existing alias, keeping highest trust status (preserving rejected only if existing is rejected)
        for ev in list(ProductAliasEvidence.objects.filter(product_alias=alias)):
            if ev.source_claim_id is not None:
                dup_ev = ProductAliasEvidence.objects.filter(
                    product_alias=existing, source_claim_id=ev.source_claim_id
                ).exists()
            elif ev.source_post_id is not None:
                dup_ev = ProductAliasEvidence.objects.filter(
                    product_alias=existing,
                    source_post_id=ev.source_post_id,
                    source_claim_id__isnull=True,
                ).exists()
            else:
                dup_ev = False
            if dup_ev:
                ev.delete()
            else:
                ProductAliasEvidence.objects.filter(pk=ev.pk).update(product_alias=existing)
        if _TRUST_RANK.get(alias.trust_status, 0) > _TRUST_RANK.get(existing.trust_status, 0):
            ProductAlias.objects.filter(pk=existing.pk).update(trust_status=alias.trust_status)
        alias.delete()
        merged += 1
    return merged


def merge_duplicate_product_into_winner(
    winner: Product,
    duplicate: Product,
) -> dict[str, Any]:
    """Merge mutable operational links from `duplicate` into `winner`, then delete or disable `duplicate`.

    Must be called inside an atomic transaction with `winner` and `duplicate` locked in PK order.
    """
    summary: dict[str, Any] = {
        "winner_id": winner.pk,
        "duplicate_id": duplicate.pk,
        "pbp_moved": 0,
        "aliases_moved": 0,
        "observations_moved": 0,
        "proposals_moved": 0,
        "narratives_moved": 0,
        "groups_moved": 0,
        "relationships_moved": 0,
        "memberships_moved": 0,
        "action": "disabled",
    }

    # 1. PostBrandProduct (composite PK (post, brand, product))
    old_edges = list(PostBrandProduct.objects.filter(product=duplicate))
    if old_edges:
        PostBrandProduct.objects.bulk_create(
            [
                PostBrandProduct(
                    post_id=edge.post_id,
                    brand_id=winner.brand_id or edge.brand_id,
                    product_id=winner.pk,
                    observed_name=edge.observed_name,
                    source_evidence=edge.source_evidence,
                    verification_policy_version=edge.verification_policy_version,
                    created_at=edge.created_at,
                )
                for edge in old_edges
            ],
            ignore_conflicts=True,
        )
        summary["pbp_moved"] = PostBrandProduct.objects.filter(product=duplicate).delete()[0]

    # 2. ProductAlias + ProductAliasEvidence
    summary["aliases_moved"] = _merge_product_aliases(winner, duplicate)

    # 3. Record spelling variant alias on winner if display_name differed in text
    dup_name = (duplicate.display_name or "").strip()
    win_name = (winner.display_name or "").strip()
    if dup_name and win_name and dup_name.casefold() != win_name.casefold():
        norm = normalize_name_alias(dup_name)
        if norm and not ProductAlias.objects.filter(
            product=winner, source_subject_mapping__isnull=True, normalized_alias=norm
        ).exists():
            ProductAlias.objects.create(
                product=winner,
                alias=dup_name,
                normalized_alias=norm,
                alias_kind="manual_alias",
                trust_status="confirmed",
                scoped_brand_id=winner.brand_id,
                policy_version="merge-duplicate-products-v1",
            )

    # 4. ProductVerificationProposal, TrendNarrativeSubject, CollectionObservation
    summary["proposals_moved"] = ProductVerificationProposal.objects.filter(
        resolved_product=duplicate
    ).update(resolved_product=winner)
    summary["narratives_moved"] = TrendNarrativeSubject.objects.filter(
        product=duplicate
    ).update(product=winner)
    summary["observations_moved"] = CollectionObservation.objects.filter(
        product=duplicate
    ).exclude(source_subject_kind="post").update(product=winner)

    # 5. ProductGroup, ProductRelationship, ProductGroupMembership (FK to Product.product_key)
    summary["groups_moved"] = ProductGroup.objects.filter(
        root_product_id=duplicate.product_key
    ).update(root_product_id=winner.product_key)

    for rel in list(
        ProductRelationship.objects.filter(
            Q(parent_product_id=duplicate.product_key)
            | Q(child_product_id=duplicate.product_key)
        )
    ):
        new_parent = (
            winner.product_key
            if rel.parent_product_id == duplicate.product_key
            else rel.parent_product_id
        )
        new_child = (
            winner.product_key
            if rel.child_product_id == duplicate.product_key
            else rel.child_product_id
        )
        if new_parent == new_child:
            rel.delete()
            continue
        exists = ProductRelationship.objects.filter(
            taxonomy_version_id=rel.taxonomy_version_id,
            parent_product_id=new_parent,
            child_product_id=new_child,
            product_relationship_type_id=rel.product_relationship_type_id,
        ).exclude(pk=rel.pk).exists()
        if exists:
            rel.delete()
        else:
            ProductRelationship.objects.filter(pk=rel.pk).update(
                parent_product_id=new_parent, child_product_id=new_child
            )
            summary["relationships_moved"] += 1

    for mem in list(ProductGroupMembership.objects.filter(product_id=duplicate.product_key)):
        exists = ProductGroupMembership.objects.filter(
            taxonomy_version_id=mem.taxonomy_version_id,
            group_id=mem.group_id,
            product_id=winner.product_key,
        ).exists()
        if exists:
            mem.delete()
        else:
            ProductGroupMembership.objects.filter(pk=mem.pk).update(product_id=winner.product_key)
            summary["memberships_moved"] += 1

    # 6. MeasurementSubject + its mutable children
    subj_summary = _repoint_measurement_subject(winner, duplicate)
    summary.update(subj_summary)

    # 7. Fill missing product_type on winner from duplicate when winner lacks one
    if not winner.product_type_id and duplicate.product_type_id:
        Product.objects.filter(pk=winner.pk, product_type__isnull=True).update(
            product_type_id=duplicate.product_type_id
        )

    # 8. Check immutable/frozen audit tables — NEVER disable ed_frozen or collection_correction_guard!
    frozen_claims = EventDossierClaim.objects.filter(reported_product_id=duplicate.pk).count()
    frozen_prds = ProductReleaseDetail.objects.filter(product_id=duplicate.product_key).count()
    frozen_corrs = CollectionCorrection.objects.filter(
        Q(before_product_id=duplicate.pk) | Q(after_product_id=duplicate.pk)
    ).count()
    remaining_subj = MeasurementSubject.objects.filter(product_id=duplicate.product_key).count()
    frozen_total = frozen_claims + frozen_prds + frozen_corrs + remaining_subj
    summary["frozen_refs"] = frozen_total

    if frozen_total == 0:
        duplicate.delete()
        summary["action"] = "deleted"
    else:
        Product.objects.filter(pk=duplicate.pk).update(disabled=True)
        summary["action"] = "disabled"
    return summary


def find_branded_duplicate_groups(*, brand_filter: str | None = None) -> list[dict[str, Any]]:
    """Find active branded Product duplicate groups keyed by (brand_id, normalize_name_alias(display_name))."""
    qs = (
        Product.objects.filter(brand_id__isnull=False)
        .exclude(disabled=True)
        .exclude(brand_id="")
    )
    if brand_filter:
        qs = qs.filter(brand_id=brand_filter)

    by_key: dict[tuple[str, str], list[Product]] = defaultdict(list)
    for prod in qs.order_by("pk"):
        norm = normalize_name_alias(prod.display_name or "")
        if not norm:
            continue
        by_key[(prod.brand_id, norm)].append(prod)

    dup_groups = [(key, prods) for key, prods in sorted(by_key.items()) if len(prods) > 1]
    if not dup_groups:
        return []

    all_ids = [p.pk for _, prods in dup_groups for p in prods]
    all_keys = [p.product_key for _, prods in dup_groups for p in prods]

    obs_counts = dict(
        CollectionObservation.objects.filter(product_id__in=all_ids, status="ok")
        .values("product_id")
        .annotate(n=Count("id"))
        .values_list("product_id", "n")
    )
    ssm_counts = dict(
        SourceSubjectMapping.objects.filter(
            subject__subject_kind="product", subject__product_id__in=all_keys
        )
        .values("subject__product_id")
        .annotate(n=Count("id"))
        .values_list("subject__product_id", "n")
    )
    pbp_counts = dict(
        PostBrandProduct.objects.filter(product_id__in=all_ids)
        .values("product_id")
        .annotate(n=Count("post_id"))
        .values_list("product_id", "n")
    )
    claim_counts = dict(
        EventDossierClaim.objects.filter(reported_product_id__in=all_ids)
        .values("reported_product_id")
        .annotate(n=Count("id"))
        .values_list("reported_product_id", "n")
    )

    plan = []
    for (brand_id, norm_name), prods in dup_groups:
        ranked = sorted(
            prods,
            key=lambda p: (
                bool((p.repo_id or "").strip()),
                obs_counts.get(p.pk, 0),
                ssm_counts.get(p.product_key, 0),
                pbp_counts.get(p.pk, 0),
                claim_counts.get(p.pk, 0),
                -p.pk,
            ),
            reverse=True,
        )
        winner = ranked[0]
        duplicates = ranked[1:]
        plan.append(
            {
                "brand_id": brand_id,
                "normalized_name": norm_name,
                "winner": winner,
                "duplicates": duplicates,
            }
        )
    return plan


class Command(BaseCommand):
    help = (
        "Safely merge and retire active branded duplicate Product rows without "
        "disabling immutability triggers or taking ACCESS EXCLUSIVE locks."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Execute merges (default is dry-run).",
        )
        parser.add_argument(
            "--brand",
            type=str,
            default=None,
            help="Restrict deduplication to one brand_id.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Maximum number of duplicate groups to process.",
        )

    def handle(self, *args, **options):
        apply_changes = bool(options["apply"])
        brand_filter = options["brand"]
        limit = options["limit"]

        groups = find_branded_duplicate_groups(brand_filter=brand_filter)
        if limit is not None:
            groups = groups[:limit]

        results = []
        total_merged = 0
        total_deleted = 0
        total_disabled = 0

        for group in groups:
            winner = group["winner"]
            dups = group["duplicates"]
            if not apply_changes:
                results.append(
                    {
                        "brand_id": group["brand_id"],
                        "normalized_name": group["normalized_name"],
                        "winner_id": winner.pk,
                        "winner_repo_id": winner.repo_id,
                        "duplicate_ids": [d.pk for d in dups],
                    }
                )
                continue

            member_pks = sorted([winner.pk, *(d.pk for d in dups)])
            with transaction.atomic():
                locked = {
                    p.pk: p
                    for p in Product.objects.select_for_update().filter(pk__in=member_pks).order_by("pk")
                }
                locked_winner = locked[winner.pk]
                group_summaries = []
                for dup in dups:
                    locked_dup = locked.get(dup.pk)
                    if locked_dup is None or locked_dup.disabled is True:
                        continue
                    res = merge_duplicate_product_into_winner(locked_winner, locked_dup)
                    group_summaries.append(res)
                    total_merged += 1
                    if res["action"] == "deleted":
                        total_deleted += 1
                    else:
                        total_disabled += 1
                results.append(
                    {
                        "brand_id": group["brand_id"],
                        "normalized_name": group["normalized_name"],
                        "winner_id": locked_winner.pk,
                        "merges": group_summaries,
                    }
                )

        output = {
            "mode": "apply" if apply_changes else "dry_run",
            "groups_found": len(groups),
            "duplicates_processed": total_merged,
            "duplicates_deleted": total_deleted,
            "duplicates_disabled": total_disabled,
            "groups": results,
        }
        self.stdout.write(json.dumps(output, indent=2, default=str))
