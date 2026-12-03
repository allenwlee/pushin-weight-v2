import pytest
from django.db import transaction

from core import models, smart_connector
from core.publisher_accounts import link_brand_company, register_publisher
from core.release_provider_identity import bind_corroborated_hf_capture
from tests.test_release_acquisition_product_reuse import execute_exact_capture

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]


def publisher(company, confirmed):
    return register_publisher(source="hf", identifier="ming", company=company, confirmed=confirmed)[0]


def capture(slug="Ming-Image"):
    execute_exact_capture(f"ming/{slug}")
    claim = models.EventDossierClaim.objects.get(
        event_dossier_source__post_id=f"availability-{slug}", claim_kind_reference__code="release_report",
    )
    product = bind_corroborated_hf_capture(
        claim, {"observed_name": slug, "novelty": "new_release", "category": "model-other"},
        claim.event_dossier_source.event_dossier,
    )
    assert product is not None
    product.refresh_from_db()
    return product


@pytest.mark.parametrize("owner_first", [False, True])
def test_exact_capture_and_confirmation_in_either_order(owner_first):
    company = models.Company.objects.create(nickname="ming-company")
    brand = models.Brand.objects.create(nickname="ming")
    link_brand_company(brand=brand, company=company)
    if owner_first:
        publisher(company, True)
    product = capture()
    if not owner_first:
        assert product.brand_id is None
        publisher(company, True)
        product.refresh_from_db()
    assert product.brand_id == brand.pk
    publisher(company, False)
    product.refresh_from_db()
    assert product.brand_id is None


def test_ambiguous_company_and_independent_post_support():
    company = models.Company.objects.create(nickname="ming-company")
    brand, sibling = [models.Brand.objects.create(nickname=name) for name in ("ming", "other")]
    link_brand_company(brand=brand, company=company)
    link_brand_company(brand=sibling, company=company)
    publisher(company, True)
    product = capture()
    assert product.brand_id is None
    models.BrandCompany.objects.filter(company=company, brand=sibling).delete()
    product.refresh_from_db()
    assert product.brand_id == brand.pk
    post = models.Post.objects.create(tweet_id="separate-confirmation")
    models.PostBrandProduct.objects.create(
        product=product, post=post, brand=brand, observed_name="Ming Image",
        source_evidence={"post": str(post.pk)}, verification_policy_version="reviewed",
    )
    publisher(company, False)
    product.refresh_from_db()
    assert product.brand_id == brand.pk


def test_duplicate_notifications_and_rolled_back_savepoint(monkeypatch):
    product = models.Product.objects.create(repo_id="ming/no-proof")
    calls = []
    monkeypatch.setattr(smart_connector, "_check_product", calls.append)
    with transaction.atomic():
        with pytest.raises(ValueError), transaction.atomic():
            smart_connector.schedule_identified_entity(product)
            raise ValueError
        assert not transaction.get_connection().run_on_commit
        smart_connector.schedule_identified_entity(product)
        smart_connector.schedule_identified_entity(product)
        assert len(transaction.get_connection().run_on_commit) == 1
        assert not calls
    assert calls == [product.pk]
    from core.product_metadata import apply_metadata
    calls.clear()
    apply_metadata(product, {"downloads": 23, "likes": 2}, group="detail")
    assert not calls


def test_ownership_change_reaches_products_across_batches(monkeypatch):
    company = models.Company.objects.create(nickname="ming-company")
    link_brand_company(brand=models.Brand.objects.create(nickname="ming"), company=company)
    products = [capture(f"Ming-{index}") for index in range(3)]
    monkeypatch.setattr(smart_connector, "BATCH_SIZE", 1)
    publisher(company, True)
    assert list(models.Product.objects.filter(pk__in=[p.pk for p in products]).values_list(
        "brand_id", flat=True,
    )) == ["ming"] * 3


def test_reviewed_mapping_restores_missing_native_publisher_and_direct_brand():
    company = models.Company.objects.create(nickname="ming-company")
    brands = [models.Brand.objects.create(nickname=value) for value in ("ming", "sibling")]
    for brand in brands:
        link_brand_company(brand=brand, company=company)
    owner = publisher(company, True)
    product = capture()
    assert product.brand_id is None
    models.Product.objects.filter(pk=product.pk).update(publisher_account=None)
    direct = models.BrandAccount.objects.create(brand=brands[0], account=owner.account, role=owner.role)
    product.refresh_from_db()
    assert (product.brand_id, product.publisher_account_id) == ("ming", owner.account_id)
    receipt = product.hf_metadata["publisher_brand_v1"]
    assert receipt["mapping"] and receipt["official_account_brands"] == ["ming"]
    direct.delete()
    product.refresh_from_db()
    assert product.brand_id is None


def test_bulk_ownership_withdrawal_and_repeat(monkeypatch):
    company = models.Company.objects.create(nickname="ming-company")
    owner = publisher(company, True)
    link_brand_company(brand=models.Brand.objects.create(nickname="ming"), company=company)
    product = capture()
    assert product.brand_id == "ming"
    owner.ownership_confirmed = False
    models.CompanyAccount.objects.bulk_update([owner], ["ownership_confirmed"])
    product.refresh_from_db()
    assert product.brand_id is None
    calls = []
    monkeypatch.setattr(smart_connector, "_run_targets", calls.append)
    models.CompanyAccount.objects.filter(pk=owner.pk).update(ownership_confirmed=False)
    assert calls == []


def test_fresh_committed_change_while_check_holds_product_lock(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import connections

    company = models.Company.objects.create(nickname="ming-company")
    link_brand_company(brand=models.Brand.objects.create(nickname="ming"), company=company)
    publisher(company, True)
    product = capture()
    assert product.brand_id == "ming"

    evidence_read, withdrawal_committed = Event(), Event()
    read_evidence = smart_connector._brand_evidence
    process_batch = smart_connector._run_targets

    def read_and_wait(account, receipt):
        decision = read_evidence(account, receipt)
        if not evidence_read.is_set():
            evidence_read.set()
            assert withdrawal_committed.wait(timeout=10)
        return decision

    def process_committed(targets):
        if targets.get("account"):
            withdrawal_committed.set()
        return process_batch(targets)

    def withdraw():
        try:
            assert evidence_read.wait(timeout=10)
            publisher(company, False)
        finally:
            connections.close_all()

    monkeypatch.setattr(smart_connector, "_brand_evidence", read_and_wait)
    monkeypatch.setattr(smart_connector, "_run_targets", process_committed)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(withdraw)
        smart_connector.schedule_identified_entity(product)
        future.result(timeout=10)
    product.refresh_from_db()
    assert product.brand_id is None


def test_existing_curated_brand_survives_conflicting_owner():
    company = models.Company.objects.create(nickname="ming-company")
    primary = models.Brand.objects.create(nickname="ming")
    sibling = models.Brand.objects.create(nickname="curated")
    link_brand_company(brand=primary, company=company)
    product = capture()
    models.Product.objects.filter(pk=product.pk).update(brand=sibling)
    publisher(company, True)
    publisher(company, False)
    product.refresh_from_db()
    assert product.brand_id == sibling.pk
    assert "assigned_brand" not in product.hf_metadata["publisher_brand_v1"]


def test_archived_native_claim_and_independent_identity_survive_mapping_deletion():
    from core.collection_identity import HF_REPOSITORY_OWNERSHIP
    from core.event_dossiers import add_claim

    company = models.Company.objects.create(nickname="ming-company")
    brand = models.Brand.objects.create(nickname="ming")
    link_brand_company(brand=brand, company=company)
    publisher(company, True)
    product = capture()
    owner = product.dossier_claims.get(extraction_version=HF_REPOSITORY_OWNERSHIP)
    models.SourceSubjectMapping.objects.get(purpose="catalog", subject__product=product).delete()
    product.refresh_from_db()
    assert product.brand_id == "ming"
    assert product.hf_metadata["publisher_brand_v1"]["ownership_claim"] == str(owner.pk)
    add_claim(
        owner.event_dossier_source_id, claim_kind="release_context", scope_key="pulse-self-identity-v1:ming",
        assertion_text="Official source identifies Ming", source_excerpt="Ming-Image",
        extraction_version="pulse-product-identity-v1", source_archive_id=owner.source_archive_id,
        reported_product_id=product.pk, reported_brand_id=brand.pk,
    )
    publisher(company, False)
    product.refresh_from_db()
    assert product.brand_id == brand.pk


def test_rebinding_native_repository_cannot_confirm_its_own_derived_brand():
    from core.release_provider_identity import bind_hf_model, validated_hf_model_payload

    company = models.Company.objects.create(nickname="ming-company")
    brand = models.Brand.objects.create(nickname="ming")
    link_brand_company(brand=brand, company=company)
    publisher(company, True)
    product = capture()
    assert product.brand_id == brand.pk
    observed = models.CollectionObservation.objects.get(product=product, projection_kind="hf-release-exact-v1")
    raw = bytes(observed.inputs.get().input_request.archive.body)
    payload = validated_hf_model_payload(product.repo_id, raw)
    with transaction.atomic():
        assert bind_hf_model(product, payload, f"https://huggingface.co/{product.repo_id}")
    from types import SimpleNamespace

    from core.collection_identity import HF_REPOSITORY_OWNERSHIP
    from core.event_dossiers import add_claim
    from core.release_provider_identity import discover_verified_hf_model

    owner = product.dossier_claims.get(extraction_version=HF_REPOSITORY_OWNERSHIP)
    add_claim(
        owner.event_dossier_source_id, claim_kind="release_context", scope_key="official-hf-model:" + product.repo_id,
        assertion_text="Release identifies exact HF model", source_excerpt=product.repo_id,
        extraction_version="pulse-publisher-source-v1", source_archive_id=owner.source_archive_id,
        reported_product_id=product.pk,
    )
    release = SimpleNamespace(product_key=product.product_key, dossier_id=owner.event_dossier_source.event_dossier_id)
    assert not discover_verified_hf_model(release, budget=None)
    assert not models.BrandAccount.objects.filter(brand=brand, account=product.publisher_account).exists()
    link_brand_company(brand=models.Brand.objects.create(nickname="sibling"), company=company)
    product.refresh_from_db()
    assert product.brand_id is None


def test_overlapping_sources_share_one_check_and_discard_rolled_back_sources(monkeypatch):
    company = models.Company.objects.create(nickname="ming-company")
    brand = models.Brand.objects.create(nickname="ming")
    product = capture()
    from core.release_provider_identity import bind_hf_model, validated_hf_model_payload

    observed = models.CollectionObservation.objects.get(product=product, projection_kind="hf-release-exact-v1")
    raw = bytes(observed.inputs.get().input_request.archive.body)
    payload = validated_hf_model_payload(product.repo_id, raw)
    models.Product.objects.filter(pk=product.pk).update(hf_type="")
    other = models.Product.objects.create(repo_id="unrelated/other")
    seen = []
    original = smart_connector._check_product

    def check(pk):
        seen.append(pk)
        original(pk)

    monkeypatch.setattr(smart_connector, "_check_product", check)
    with transaction.atomic():
        owner = publisher(company, True)
        with transaction.atomic():
            link_brand_company(brand=brand, company=company)
            models.BrandAccount.objects.create(brand=brand, account=owner.account, role=owner.role)
        with pytest.raises(ValueError), transaction.atomic():
            smart_connector.schedule_identified_entity(other)
            raise ValueError
        assert bind_hf_model(product, payload, "https://huggingface.co/" + product.repo_id)
        smart_connector.schedule_identified_entity(brand)
        assert seen == []
    product.refresh_from_db()
    assert seen == [product.pk]
    assert product.brand_id == brand.pk


def review_claims(claim, decisions, product):
    from django.utils import timezone

    from core.event_dossiers import ClaimDecision, ProductReleaseInput, complete_review
    dossier = claim.event_dossier_source.event_dossier
    dossier.refresh_from_db()
    return complete_review(
        dossier.pk, expected_current_review_id=dossier.current_review_id, display_title="Ming Image",
        review_state="confirmed", evidence_cutoff_at=timezone.now(), method_version="fixture", actor="tester",
        reason="Source review", product_release=ProductReleaseInput(observed_name="Ming Image", product_key=product.product_key),
        claims=[ClaimDecision(claim_id=row.pk, disposition=state, reason=state) for row, state in decisions],
    )


def test_new_review_accepts_withdraws_and_restores_independent_affiliation():
    from core.collection_identity import HF_REPOSITORY_OWNERSHIP
    from core.event_dossiers import add_claim
    company = models.Company.objects.create(nickname="ming-company")
    brand = models.Brand.objects.create(nickname="ming")
    link_brand_company(brand=brand, company=company)
    publisher(company, True)
    product = capture()
    owner = product.dossier_claims.get(extraction_version=HF_REPOSITORY_OWNERSHIP)
    identity = add_claim(
        owner.event_dossier_source_id, claim_kind="release_context", scope_key="pulse-self-identity-v1:ming",
        assertion_text="Official source identifies Ming", source_excerpt="Ming-Image",
        extraction_version="pulse-product-identity-v1", source_archive_id=owner.source_archive_id,
        reported_product_id=product.pk, reported_brand_id=brand.pk,
    )
    # P2's edge and its archived claim are two records of one assertion.
    # A legacy unverified edge is also insufficient to retain a reviewed value.
    for key, policy, evidence in (
        ("p2-source", "pulse-product-identity-v1", {"finding_claim_id": str(identity.pk)}),
        ("legacy-empty", "", {}),
        ("unverified", "", {"post": "unverified"}),
        ("empty-proof", "fixture-policy", {}),
        ("proposal-copy", "product-x-hf-v2", {"proposal_key": "superseded-intake"}),
    ):
        post = models.Post.objects.create(tweet_id=key)
        models.PostBrandProduct.objects.create(
            product=product, post=post, brand=brand, observed_name="Ming Image",
            source_evidence=evidence, verification_policy_version=policy,
        )
    review_claims(owner, [(owner, "accepted"), (identity, "accepted")], product)
    publisher(company, False)
    product.refresh_from_db()
    assert product.brand_id == brand.pk
    review_claims(owner, [(owner, "accepted"), (identity, "rejected")], product)
    product.refresh_from_db()
    assert product.brand_id is None
    review_claims(owner, [(owner, "accepted"), (identity, "accepted")], product)
    product.refresh_from_db()
    assert product.brand_id == brand.pk


def test_rejected_archive_claim_cannot_qualify_or_keep_a_company_derived_brand():
    from core.collection_identity import (
        HF_REPOSITORY_OWNERSHIP,
        qualified_catalog_ownership,
    )
    company = models.Company.objects.create(nickname="ming-company")
    brand = models.Brand.objects.create(nickname="ming")
    link_brand_company(brand=brand, company=company)
    product = capture()
    owner = product.dossier_claims.get(extraction_version=HF_REPOSITORY_OWNERSHIP)
    account = product.publisher_account
    models.SourceSubjectMapping.objects.get(purpose="catalog", subject__product=product).delete()
    assert qualified_catalog_ownership(account, product=product)
    review_claims(owner, [(owner, "rejected")], product)
    assert not qualified_catalog_ownership(account, product=product)
    publisher(company, True)
    product.refresh_from_db()
    assert product.brand_id is None
    review_claims(owner, [(owner, "accepted")], product)
    product.refresh_from_db()
    assert product.brand_id == brand.pk
    review_claims(owner, [(owner, "rejected")], product)
    product.refresh_from_db()
    assert product.brand_id is None


def test_instance_save_restoring_an_uncommitted_withdrawal_reschedules():
    from concurrent.futures import ThreadPoolExecutor
    from queue import Queue
    from threading import Event
    from time import monotonic, sleep

    from django.db import connection, connections

    company = models.Company.objects.create(nickname="ming-company")
    brand = models.Brand.objects.create(nickname="ming")
    link_brand_company(brand=brand, company=company)
    owner = publisher(company, True)
    product = capture()
    assert product.brand_id == brand.pk
    stale = models.CompanyAccount.objects.get(pk=owner.pk)
    restoring_pid, allow_commit = Queue(), Event()

    def restore():
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                restoring_pid.put(cursor.fetchone()[0])
                stale.save(update_fields=["ownership_confirmed"])
                assert allow_commit.wait(timeout=10)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                owner.ownership_confirmed = False
                owner.save(update_fields=["ownership_confirmed"])
                future = executor.submit(restore)
                pid = restoring_pid.get(timeout=10)
                timeout = monotonic() + 10
                while monotonic() < timeout:
                    cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid])
                    if cursor.fetchone()[0]:
                        break
                    sleep(0.01)
                else:
                    pytest.fail("Restoration never waited for the withdrawal's row lock")
            product.refresh_from_db()
            assert product.brand_id is None
        finally:
            allow_commit.set()
        future.result(timeout=10)
    product.refresh_from_db()
    assert product.brand_id == brand.pk


def test_generic_product_independent_proof_without_repository_or_publisher():
    from core.product_identity import find_or_create_product

    brand = models.Brand.objects.create(nickname="workshop")
    product, _ = find_or_create_product(
        allow_new=True,
        defaults={"display_name": "Desktop editor", "hf_type": "", "private": True},
    )
    product.refresh_from_db()
    assert product.hf_metadata == {}
    post = models.Post.objects.create(tweet_id="desktop-owner")
    edge = models.PostBrandProduct.objects.create(
        product=product, post=post, brand=brand, observed_name=product.display_name,
        source_evidence={"post": post.pk}, verification_policy_version="reviewed",
    )
    product.refresh_from_db()
    assert (product.brand_id, product.publisher_account_id, product.repo_id) == (brand.pk, None, None)
    assert product.hf_metadata["publisher_brand_v1"]["independent_brands"][brand.pk]["post"] == post.pk
    edge.delete()
    product.refresh_from_db()
    assert product.brand_id is None


@pytest.mark.parametrize("owner_first", [True, False])
def test_explicit_non_hf_publisher_and_company_evidence(owner_first):
    from core.product_identity import find_or_create_product

    company = models.Company.objects.create(nickname="software-company")
    brand = models.Brand.objects.create(nickname="tool-line")
    account = models.Account.objects.create(author_id="80001", handle="softwarepublisher")
    role, _ = models.Role.objects.get_or_create(pk="official")
    link_brand_company(brand=brand, company=company)

    def confirm():
        return models.CompanyAccount.objects.create(account=account, company=company, role=role, ownership_confirmed=True)

    if owner_first:
        link = confirm()
    product, _ = find_or_create_product(
        allow_new=True, defaults={"hf_type": "", "publisher_account": account, "display_name": "Design editor"},
    )
    if not owner_first:
        link = confirm()
    product.refresh_from_db()
    assert product.brand_id == brand.pk and product.publisher_account_id == account.pk
    assert product.hf_metadata["publisher_brand_v1"]["account"] == str(account.pk)
    sibling = models.Brand.objects.create(nickname="sibling")
    link_brand_company(brand=sibling, company=company)
    product.refresh_from_db()
    assert product.brand_id is None
    direct = models.BrandAccount.objects.create(brand=brand, account=account, role=role)
    product.refresh_from_db()
    assert product.brand_id == brand.pk
    direct.delete()
    product.refresh_from_db()
    assert product.brand_id is None
    models.BrandCompany.objects.filter(company=company, brand=sibling).delete()
    product.refresh_from_db()
    assert product.brand_id == brand.pk
    models.CompanyAccount.objects.filter(pk=link.pk).update(ownership_confirmed=False)
    product.refresh_from_db()
    assert product.brand_id is None and product.publisher_account_id == account.pk


def test_unbound_social_accounts_curated_records_and_counters_do_not_schedule_work(monkeypatch):
    from core.product_identity import find_or_create_product

    company = models.Company.objects.create(nickname="independent")
    brand = models.Brand.objects.create(nickname="curated-line")
    product, _ = find_or_create_product(allow_new=True, defaults={"hf_type": "", "brand": brand})
    account = models.Account.objects.create(author_id="80002", handle="unrelated")
    role, _ = models.Role.objects.get_or_create(pk="official")
    calls = []
    monkeypatch.setattr(smart_connector, "_run_targets", calls.append)
    owner = models.CompanyAccount.objects.create(account=account, company=company, role=role, ownership_confirmed=True)
    models.CompanyAccount.objects.filter(pk=owner.pk).update(ownership_confirmed=False)
    owner.delete()
    models.Product.objects.filter(pk=product.pk).update(downloads=42, likes=8)
    assert calls == []
    product.refresh_from_db()
    assert (product.brand_id, product.hf_metadata, product.downloads, product.likes) == (brand.pk, {}, 42, 8)


def test_non_hf_direct_official_account_and_independent_reviews_without_company_or_repository():
    from core.event_dossiers import add_claim
    from core.product_release_dossiers import record_release_report

    account = models.Account.objects.create(author_id="80003", handle="publisher")
    role, _ = models.Role.objects.get_or_create(pk="official")
    brand = models.Brand.objects.create(nickname="standalone")
    product = models.Product.objects.create(display_name="Closed Model", private=True, publisher_account=account)
    direct = models.BrandAccount.objects.create(account=account, role=role, brand=brand)
    product.refresh_from_db()
    assert product.brand_id == brand.pk
    direct.delete()
    product.refresh_from_db()
    assert product.brand_id is None
    post = models.Post.objects.create(tweet_id="closed-launch", author=account, text="Announcing Closed Model.")
    proposal = models.ProductVerificationProposal.objects.create(
        proposal_key="f" * 64, source_post=post, account=account, observed_name=product.display_name,
        proposed_brand=brand, policy_version="reviewed", review_status="approved", resolved_product=product,
    )
    product.refresh_from_db()
    assert product.brand_id == brand.pk
    proposal.review_status = "rejected"
    proposal.save(update_fields=["review_status"])
    product.refresh_from_db()
    assert product.brand_id is None
    dossier, _, _ = record_release_report(
        post=post, record={"model_name": product.display_name}, release_identity="closed-fixture",
        observed_name=product.display_name, source_url=None, maturity_code="unknown",
        release_value=None, release_precision="unknown", extraction_version="test",
    )
    report = models.EventDossierClaim.objects.get(event_dossier_source__event_dossier=dossier)
    proof = add_claim(
        report.event_dossier_source_id, claim_kind="release_context", scope_key="historical-independent",
        assertion_text="Publisher confirmed", source_excerpt=post.text, extraction_version="fixture",
        source_archive_id=report.source_archive_id, reported_product_id=product.pk, reported_brand_id=brand.pk,
    )
    review_claims(proof, [(proof, "accepted")], product)
    product.refresh_from_db()
    assert product.brand_id == brand.pk
    review_claims(proof, [(proof, "rejected")], product)
    product.refresh_from_db()
    assert product.brand_id is None
    assert product.repo_id is None and product.publisher_account_id == account.pk
    assert not models.CollectionJob.objects.exists()


def test_github_replay_cannot_turn_the_same_bound_publisher_into_independent_brand_proof(monkeypatch):
    from types import SimpleNamespace

    from core.account_identity import upsert_account
    from core.event_dossiers import add_claim
    from core.github_catalog import register_github_source
    from core.github_metadata_client import GitHubMetadataClient
    from core.product_identity import find_or_create_product
    from core.release_chart_handoff import resolve_release
    from core.release_github_identity import discover_github_release
    from tests.product_factory import product_type_fields
    from tests.test_release_chart_metric_collection import release_for

    register_github_source()
    publisher_account = upsert_account(source="github", external_identifier="90091", handle="LabOrg",
                                       account_kind="organization")
    company = models.Company.objects.create(nickname="model-company")
    brand = models.Brand.objects.create(nickname="model-brand")
    link_brand_company(brand=brand, company=company)
    role, _ = models.Role.objects.get_or_create(pk="official")
    owner = models.CompanyAccount.objects.create(company=company, account=publisher_account,
                                                 role=role, ownership_confirmed=True)
    product, _ = find_or_create_product(
        allow_new=True, defaults={"publisher_account": publisher_account, "display_name": "Model One",
                                  **product_type_fields(models.Product, "model-other")},
    )
    product.refresh_from_db()
    assert product.brand_id == brand.pk
    dossier, announcement = release_for(product)
    add_claim(
        announcement.event_dossier_source_id, claim_kind="release_context", scope_key="github-publisher:laborg",
        assertion_text="https://github.com/LabOrg", source_excerpt="https://github.com/LabOrg",
        source_locator="https://example.org/launch", extraction_version="pulse-github-source-v1",
        reported_brand_id=brand.pk, reported_product_id=product.pk,
    )
    monkeypatch.setattr(GitHubMetadataClient, "owner", lambda self, login: SimpleNamespace(
        status=200, payload={"id": 90091, "login": "LabOrg", "type": "Organization", "html_url": "https://github.com/LabOrg"},
    ))
    discover_github_release(resolve_release(dossier.pk), budget=SimpleNamespace(remaining=1))
    assert not models.BrandAccount.objects.filter(account=publisher_account).exists()
    models.CompanyAccount.objects.filter(pk=owner.pk).update(ownership_confirmed=False)
    product.refresh_from_db()
    assert product.brand_id is None
