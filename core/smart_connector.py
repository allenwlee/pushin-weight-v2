"""Reconcile Product affiliations from publisher ownership and independent identity evidence."""

from collections import defaultdict

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

from core import models
from core.collection_identity import (
    HF_REPOSITORY_OWNERSHIP,
    current_claim_support,
    dedicated_product_mapping,
    exact_hf_publisher_claims,
)

BATCH_SIZE = 100
_RECEIPT = "publisher_brand_v1"


class _CommittedTargets:
    """One drain at the end of the surviving connector notifications."""

    def __init__(self):
        self.targets = defaultdict(set)

    def __call__(self):
        # A Product may acquire its first publisher binding concurrently with an
        # ownership change. Check bound accounts after commit, using only the
        # changed account IDs; never enqueue a Product check for unrelated X users.
        candidates = list(self.targets.pop("publisher_candidates", ()))
        for offset in range(0, len(candidates), BATCH_SIZE):
            accounts = models.Account.objects.filter(pk__in=candidates[offset:offset + BATCH_SIZE]).filter(
                Q(data_source_id="hf") | Exists(models.Product.objects.filter(publisher_account_id=OuterRef("pk")))
            )
            self.targets["account"].update(accounts.values_list("pk", flat=True))
        if any(self.targets.values()):
            _run_targets(self.targets)


class _SavepointTargets:
    """Merge this savepoint's targets only when Django commits it."""

    def __init__(self, batch):
        self.batch = batch
        self.targets = defaultdict(set)

    def __call__(self):
        for kind, ids in self.targets.items():
            self.batch.targets[kind].update(ids)


def _schedule(kind, ids):
    keys = set(ids)
    if not keys:
        return
    connection = transaction.get_connection()
    # Django owns rollback and discards its registrations for aborted
    # savepoints. Only examine our two callback types. Keep the original drain
    # registration (and thus its rollback scope) after any new merge callback.
    queue = connection.run_on_commit
    slots = [(index, slot) for index, slot in enumerate(queue)
             if isinstance(slot[1], (_CommittedTargets, _SavepointTargets))]
    if not slots:
        batch = _CommittedTargets()
        batch.targets[kind].update(keys)
        transaction.on_commit(batch)
        return
    drain_index, drain = slots[-1]
    batch = drain[1]
    scope = set(connection.savepoint_ids)
    matching = None
    for _, (savepoints, callback, _) in slots:
        keys.difference_update(callback.targets.get(kind, ()))
        if scope == savepoints:
            matching = callback
    if not keys:
        return
    if matching is None:
        matching = _SavepointTargets(batch)
        transaction.on_commit(matching)
        queue.append(queue.pop(drain_index))
    matching.targets[kind].update(keys)


def schedule_identified_entity(entity):
    if entity.pk is None:
        raise ValueError("SmartConnector requires a saved entity")
    if not isinstance(entity, (models.Product, models.Company, models.Brand)):
        raise TypeError("Expected a Product, Brand or Company")
    _schedule(entity._meta.model_name, [entity.pk])


def _run_targets(targets):
    targets = defaultdict(set, targets)
    query = Q(pk__in=targets["product"]) | Q(brand_id__in=targets["brand"])
    if targets["account"] or targets["company"] or targets["brand"]:
        companies = models.BrandCompany.objects.filter(brand_id__in=targets["brand"]).values("company_id")
        company_accounts = models.CompanyAccount.objects.filter(
            Q(company_id__in=targets["company"]) | Q(company_id__in=companies),
        ).values("account_id")
        brand_accounts = models.BrandAccount.objects.filter(brand_id__in=targets["brand"]).values("account_id")
        publishers = (Q(publisher_account_id__in=targets["account"]) | Q(publisher_account_id__in=company_accounts)
                      | Q(publisher_account_id__in=brand_accounts))
        # Non-HF accounts enter only via Product's explicit publisher link.
        # A reviewed HF mapping can precede projection onto that field.
        mapped = models.SourceSubjectMapping.objects.filter(
            publishers, purpose="catalog", source_id="hf", source_subject_kind="repository",
            identifier_scope__code="model", subject__subject_kind="product",
        ).values("subject__product_id")
        query |= publishers | Q(product_key__in=mapped)
    products = models.Product.objects.filter(query)
    after = 0
    while True:
        batch = list(products.filter(pk__gt=after).order_by("pk").values_list("pk", flat=True)[:BATCH_SIZE])
        if not batch:
            return
        for pk in batch:
            _check_product(pk)
        after = batch[-1]


@receiver(post_delete, sender=models.BrandAccount)
@receiver(post_delete, sender=models.CompanyAccount)
def _deleted_link(sender, instance, **kwargs):
    schedule_publisher_accounts([instance.account_id])


def schedule_publisher_accounts(account_ids):
    _schedule("publisher_candidates", account_ids)


@receiver(post_delete, sender=models.BrandCompany)
@receiver(post_save, sender=models.BrandCompany)
def _changed_brand_company(sender, instance, created=None, **kwargs):
    if created is not False:
        _schedule("company", [instance.company_id])


@receiver(post_delete, sender=models.SourceSubjectMapping)
def _deleted_mapping(sender, instance, **kwargs):
    if instance.purpose == "catalog" and instance.source_id == "hf" and instance.subject.subject_kind == "product":
        schedule_identified_entity(instance.subject.product)


def _publisher_evidence(product, prior):
    bound = product.publisher_account
    if bound and bound.data_source_id != "hf":
        return bound, {"account": str(bound.pk), "source": bound.data_source_id, "publisher_binding": "product"}
    if not product.repo_id or product.hf_type != "model":
        return None, {}
    receipt = {"repo": product.repo_id}
    mappings = models.SourceSubjectMapping.objects.filter(
        purpose="catalog", source_id="hf", source_subject_kind="repository",
        identifier_scope__code="model", normalized_identifier=product.repo_id.casefold(),
    ).select_related("subject", "publisher_account").order_by("pk")
    rows = list(mappings[:2])
    if not rows and product.publisher_account_id:
        account = product.publisher_account
        if (account.data_source_id == "hf"
                and account.normalized_identifier == product.repo_id.partition("/")[0].casefold()):
            claim = exact_hf_publisher_claims(account, product).order_by("pk").first()
            if claim:
                return account, {**receipt, "account": str(account.pk), "ownership_claim": str(claim.pk),
                                 "source_archive": str(claim.source_archive_id)}
    if len(rows) != 1 or rows[0].subject.product_id != product.product_key or not dedicated_product_mapping(rows[0]):
        return None, {**receipt, "reason": "missing_exact_mapping"}
    mapping = rows[0]
    account = mapping.publisher_account
    receipt.update(mapping=str(mapping.pk), mapping_hash=mapping.mapping_hash)
    if (not account or account.data_source_id != "hf"
            or account.normalized_identifier != product.repo_id.partition("/")[0].casefold()):
        return None, {**receipt, "reason": "mapping_owner_conflict"}
    if (product.publisher_account_id and product.publisher_account_id != account.pk
            and prior.get("assigned_account") != str(product.publisher_account_id)):
        return None, {**receipt, "reason": "existing_publisher_conflict"}
    receipt["account"] = str(account.pk)
    return account, receipt


def _brand_evidence(account, receipt):
    owners = list(models.CompanyAccount.objects.filter(account=account).order_by("company_id").values_list(
        "company_id", "role_id", "ownership_confirmed",
    )[:2])
    direct = list(models.BrandAccount.objects.filter(account=account, role_id="official", brand__is_sentinel=False)
                  .order_by("brand_id").values_list("brand_id", flat=True))
    if len(owners) != 1 or owners[0][1:] != ("official", True):
        if account.data_source_id != "hf" and direct and len(owners) < 2:
            receipt["official_account_brands"] = direct
            if len(direct) == 1:
                return direct[0], receipt
            return None, {**receipt, "reason": "ambiguous_brand"}
        if len(owners) > 1:
            receipt["competing_companies"] = [row[0] for row in owners]
        return None, {**receipt, "reason": "missing_unique_confirmed_owner"}
    company = owners[0][0]
    brands = list(models.BrandCompany.objects.filter(company_id=company, brand__is_sentinel=False)
                  .order_by("brand_id").values_list("brand_id", flat=True))
    receipt.update(company=company, brands=brands, official_account_brands=direct)
    if direct and not set(direct).issubset(brands):
        return None, {**receipt, "reason": "conflicting_brand_ownership"}
    candidates = direct or brands
    if len(candidates) != 1:
        return None, {**receipt, "reason": "ambiguous_brand" if candidates else "missing_brand"}
    return candidates[0], receipt


def connector_assigned_brand(product):
    return bool(product.brand_id and product.hf_metadata.get(_RECEIPT, {}).get("assigned_brand") == product.brand_id)


_SELF_IDENTITY = Q(scope_key__startswith="pulse-self-identity-v1:", extraction_version="pulse-product-identity-v1")
_NATIVE_OWNER = Q(scope_key__startswith=HF_REPOSITORY_OWNERSHIP + ":", extraction_version=HF_REPOSITORY_OWNERSHIP)


def _independent_brands(product):
    """Retain one supporting record per source and Brand, or expose ambiguity."""
    claims = product.dossier_claims.filter(current_claim_support(_SELF_IDENTITY), reported_brand_id__isnull=False,
                                          source_archive_id__isnull=False)
    # P2 edges and proposal-backed edges point back to evidence reviewed
    # below. Counting the edge again would preserve a superseded decision.
    posts = product.post_evidence.exclude(verification_policy_version__in=("", "pulse-product-identity-v1")).exclude(
        source_evidence={},
    ).exclude(source_evidence__has_any_keys=["proposal_key", "finding_claim_id"])
    sources = [
        ("post", posts, "brand_id", "post_id"),
        ("proposal", product.verification_proposals.filter(review_status="approved", proposed_brand_id__isnull=False),
         "proposed_brand_id", "pk"),
        ("claim", claims, "reported_brand_id", "pk"),
    ]
    support = defaultdict(dict)
    for source, rows, brand_field, key_field in sources:
        by_brand = rows.order_by(brand_field, key_field).distinct(brand_field)
        witnesses = list(by_brand.values_list(brand_field, key_field)[:2])
        if len(witnesses) == 2 and product.brand_id and not any(brand == product.brand_id for brand, _ in witnesses):
            # A supported current Brand must survive even when it sorts after
            # two other competing Brands.
            current = rows.filter(**{brand_field: product.brand_id}).order_by(key_field)
            witness = current.values_list(brand_field, key_field).first()
            if witness:
                witnesses.append(witness)
        for brand, key in witnesses:
            support[brand][source] = str(key)
    return dict(support)


def review_evidence_changed(dossier, previous, current):
    relevant = models.EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier_id=dossier.pk, reported_product__isnull=False,
        source_archive_id__isnull=False,
    ).filter(_NATIVE_OWNER | Q(reported_brand_id__isnull=False))

    def accepted(review):
        from core.event_dossiers import review_is_binding

        if review is None or not review_is_binding(review):
            return relevant.filter(_NATIVE_OWNER | _SELF_IDENTITY)
        if review.review_state == "confirmed":
            return relevant.filter(review_decisions__review=review, review_decisions__disposition="accepted")
        return relevant.none()

    changed = relevant.filter(Q(pk__in=accepted(previous).values("pk")) ^ Q(pk__in=accepted(current).values("pk")))
    _schedule("product", changed.order_by().values_list("reported_product_id", flat=True).distinct())


@receiver(post_delete, sender=models.PostBrandProduct)
@receiver(post_save, sender=models.PostBrandProduct)
def _post_evidence_changed(sender, instance, created=None, **kwargs):
    if (created is not False and instance.verification_policy_version not in ("", "pulse-product-identity-v1")
            and instance.source_evidence and not {"proposal_key", "finding_claim_id"}.intersection(instance.source_evidence)):
        _schedule("product", [instance.product_id])


def _approved_proposal(proposal):
    if proposal.review_status == "approved" and proposal.proposed_brand_id and proposal.resolved_product_id:
        return proposal.resolved_product_id, proposal.proposed_brand_id
    return None


@receiver(pre_save, sender=models.ProductVerificationProposal)
def _previous_proposal(sender, instance, update_fields, **kwargs):
    if instance._state.adding or (update_fields is not None and not set(update_fields).intersection({
        "review_status", "proposed_brand", "proposed_brand_id", "resolved_product", "resolved_product_id",
    })):
        return
    instance._connector_proposal = sender.objects.filter(pk=instance.pk, review_status="approved",
        proposed_brand__isnull=False, resolved_product__isnull=False).values_list(
            "resolved_product_id", "proposed_brand_id",
        ).first()


@receiver(post_save, sender=models.ProductVerificationProposal)
def _saved_proposal(sender, instance, created, **kwargs):
    if not created and "_connector_proposal" not in instance.__dict__:
        return
    previous = instance.__dict__.pop("_connector_proposal", None)
    current = _approved_proposal(instance)
    if previous != current:
        _schedule("product", [pair[0] for pair in (previous, current) if pair])


@receiver(post_delete, sender=models.ProductVerificationProposal)
def _deleted_proposal(sender, instance, **kwargs):
    if pair := _approved_proposal(instance):
        _schedule("product", [pair[0]])


@receiver(post_delete, sender=models.EventDossierClaim)
@receiver(post_save, sender=models.EventDossierClaim)
def _archived_claim_changed(sender, instance, created=None, **kwargs):
    if created is False or not instance.reported_product_id or not instance.source_archive_id:
        return
    native = instance.extraction_version == HF_REPOSITORY_OWNERSHIP and instance.scope_key.startswith(HF_REPOSITORY_OWNERSHIP + ":")
    identity = (instance.reported_brand_id and instance.extraction_version == "pulse-product-identity-v1"
                and instance.scope_key.startswith("pulse-self-identity-v1:"))
    if native or identity:
        _schedule("product", [instance.reported_product_id])


@transaction.atomic
def _check_product(pk):
    # Each transaction takes the Product lock before reading the current
    # relationships. A concurrent evidence writer's committed callback
    # subsequently takes the same lock and sees the newer evidence.
    product = models.Product.objects.select_for_update().filter(pk=pk).first()
    if product is None:
        return
    metadata = product.hf_metadata or {}
    old = metadata.get(_RECEIPT, {})
    account, receipt = _publisher_evidence(product, old)
    updates = []
    managed_account = old.get("assigned_account")
    if account and (not product.publisher_account_id or managed_account == str(product.publisher_account_id)):
        receipt["assigned_account"] = str(account.pk)
        if product.publisher_account_id != account.pk:
            product.publisher_account = account
            updates.append("publisher_account")
    elif not account and managed_account and managed_account == str(product.publisher_account_id):
        product.publisher_account = None
        updates.append("publisher_account")
    proposed = None
    if account:
        proposed, receipt = _brand_evidence(account, receipt)
    current = product.brand_id
    if not current or old.get("assigned_brand") == current:
        independent = _independent_brands(product)
        if not old and not independent and not updates and not any(
            receipt.get(key) for key in ("mapping", "ownership_claim", "company", "competing_companies", "official_account_brands")
        ):
            return
        if independent:
            receipt["independent_brands"] = independent
            if len(independent) == 1 and (current in independent or not proposed or proposed in independent):
                proposed = next(iter(independent))
            else:
                proposed = None
                receipt["reason"] = "conflicting_independent_brands"
        if not receipt and old:
            receipt["reason"] = "missing_affiliation_evidence"
        if proposed:
            if "reason" in receipt:
                receipt["publisher_reason"] = receipt.pop("reason")
            receipt["assigned_brand"] = proposed
        if proposed != current:
            # Prevent creating a duplicate active branded Product when an active canonical
            # Product already exists under (proposed, normalized_display_name) (U2).
            skip_brand_collision = False
            if proposed and (product.display_name or "").strip():
                from core.models import Product as _Product
                from core.product_aliases import normalize_name_alias
                from core.product_identity import _acquire_product_create_lock

                norm_disp = normalize_name_alias(product.display_name)
                if norm_disp:
                    _acquire_product_create_lock(proposed, product.display_name)
                    for other_id, other_name in (
                        _Product.objects.filter(brand_id=proposed)
                        .exclude(pk=product.pk)
                        .exclude(disabled=True)
                        .values_list("pk", "display_name")[:200]
                    ):
                        if normalize_name_alias(other_name or "") == norm_disp:
                            skip_brand_collision = True
                            receipt["reason"] = f"brand_duplicate_collision:{other_id}"
                            break
            if not skip_brand_collision:
                product.brand_id = proposed
                updates.append("brand")
    elif not old and not updates:
        return  # The existing Brand belongs to its original writer.
    if old == receipt and not updates:
        return
    product.hf_metadata = {**metadata, _RECEIPT: receipt}
    product.save(update_fields=[*updates, "hf_metadata"])
    if "brand" in updates and product.brand_id:
        _propagate_verified_product_brand(product)


def _propagate_verified_product_brand(product):
    """When Smart-Connector confirms a Product's Brand, upgrade any placeholder
    ``_unattributed`` PostBrandProduct edges and refresh provisional intake reviews
    whose issuer company was previously empty."""
    from core.event_dossiers import INTAKE_REVIEW_METHOD
    from core.product_release_dossiers import _read_pulse_packet
    from core.product_release_reviews import issuer_company, record_intake_conclusion

    for edge in list(models.PostBrandProduct.objects.filter(product=product, brand_id="_unattributed")):
        models.PostBrandProduct.objects.get_or_create(
            post_id=edge.post_id,
            brand_id=product.brand_id,
            product=product,
            defaults={
                "observed_name": edge.observed_name,
                "source_evidence": edge.source_evidence,
                "verification_policy_version": edge.verification_policy_version,
            },
        )
        models.PostBrandProduct.objects.filter(
            post_id=edge.post_id, brand_id="_unattributed", product=product,
        ).delete()

    company_id = issuer_company(product, {})
    if not company_id:
        return
    details = list(
        models.ProductReleaseDetail.objects.filter(
            product=product,
            release_issuer_company__isnull=True,
            review__method_version=INTAKE_REVIEW_METHOD,
            review__event_dossier__current_review_id=F("review_id"),
            review__event_dossier__merged_into__isnull=True,
        ).select_related("review__event_dossier")[:16]
    )
    for detail in details:
        dossier = detail.review.event_dossier
        anchor = (
            models.EventDossierClaim.objects.filter(
                event_dossier_source__event_dossier=dossier,
                scope_key__startswith="pulse-finding-v1:",
                extraction_version__startswith="pulse-classified-findings-v1:",
                source_archive__isnull=False,
            )
            .select_related("event_dossier_source__post", "source_archive")
            .order_by("recorded_at", "pk")
            .first()
        )
        if anchor is None:
            continue
        try:
            packet = _read_pulse_packet(anchor)
        except ValueError:
            continue
        identity_claim = (
            models.EventDossierClaim.objects.filter(
                event_dossier_source=anchor.event_dossier_source,
                scope_key="pulse-self-identity-v1:" + packet["finding"]["finding_key"],
                reported_product=product,
            )
            .order_by("recorded_at", "pk")
            .first()
        )
        record_intake_conclusion(
            dossier=dossier,
            anchor=anchor,
            finding=packet["finding"],
            product=product,
            identity_claim=identity_claim,
        )
