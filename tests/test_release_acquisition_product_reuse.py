"""Exact HF capture after an independent, publisher-linked Product announcement."""

import httpx
import pytest

from core import models
from core.product_release_acquisition import (
    execute_hf_name_search,
    queue_hf_name_search,
)
from core.product_release_dossiers import record_release_report
from tests.publisher_fixtures import hf_publisher

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]

PREVIEW = "ERNIE 5.5 Flash Preview"
BASE = "ERNIE 5.5 Flash Base"


def publisher_models(brand_key, namespace, author_id, handle):
    brand = models.Brand.objects.create(nickname=brand_key)
    company = models.Company.objects.create(nickname=brand_key + "-company")
    models.BrandCompany.objects.create(brand=brand, company=company)
    hf = hf_publisher(namespace=namespace, company=company, confirmed=True)
    role, _ = models.Role.objects.get_or_create(pk="official")
    account = models.Account.objects.create(author_id=author_id, handle=handle)
    models.BrandAccount.objects.create(brand=brand, account=account, role=role)
    post = models.Post.objects.create(
        tweet_id="announcement-" + brand_key, author=account, author_handle=handle,
        text=f"Introducing {PREVIEW}, first post-trained model built on the {BASE} we released earlier.",
    )
    products = {}
    for name in (PREVIEW, BASE):
        product = models.Product.objects.create(
            brand=brand, display_name=name, hf_type="",
            product_type=models.ProductType.objects.get(code="model-llm"),
        )
        models.PostBrandProduct.objects.create(
            brand=brand, product=product, post=post, observed_name=name,
            source_evidence={"issuer_claim": "source_author"}, verification_policy_version="pulse-product-identity-v1",
        )
        products[name] = product
    return hf, products


def execute_exact_capture(repo, *, expect_busy=False):
    slug = repo.split("/")[1]
    url = "https://huggingface.co/" + repo
    post = models.Post.objects.create(
        tweet_id="availability-" + slug, author_handle="BaiduResearch",
        text=f"A quick update on {slug.replace('-', ' ')}: model weights are now available on Hugging Face. {url}",
    )
    dossier, _, _ = record_release_report(
        post=post, record={"model_name": slug, "source_url": url}, release_identity=repo,
        observed_name=slug, source_url=url, maturity_code="unknown", release_value=None,
        release_precision="unknown", extraction_version="test",
    )
    report = models.EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=dossier, claim_kind_reference__code="release_report",
    )
    job = queue_hf_name_search(report.pk, exact_only=True)

    # Selected fields from the archived November 30 exact responses. Negative
    # cases change the publisher or model slug while preserving the detail shape.
    if slug.endswith("Base"):
        detail = {
            "sha": "028544b2ffceea189b2d8768ed2b9d09b06f2343", "_id": "6ad87a9af61e4361c57b8f15",
            "createdAt": "2026-10-21T08:40:58.000Z", "likes": 356, "downloads": 6687,
        }
    else:
        detail = {
            "sha": "ace1100dcde7bf4eb06add6ae11ce4f43a11ddfe", "_id": "6b0400ad0d321c6d6c870687",
            "createdAt": "2026-11-23T09:00:29.000Z", "likes": 472, "downloads": 4711,
        }
    payload = {"id": repo, "author": repo.split("/")[0], "private": False, **detail}

    def respond(request):
        assert request.url.path == "/api/models/" + repo
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = execute_hf_name_search(job.pk, client=client)
        if expect_busy:
            assert result["integration"]["status"] == "busy"
            return job.pk
        assert result["integration"]["status"] == "complete"
        observation = models.CollectionObservation.objects.get(run__job=job, projection_kind="hf-release-exact-v1")
        observation_state = (observation.product_id, observation.updated_at)
        mappings = models.SourceSubjectMapping.objects.filter(purpose="catalog", external_identifier=repo)
        mapping_state = list(mappings.values_list("pk", "mapping_hash", "reviewed_at"))
        repeat = execute_hf_name_search(job.pk, client=client)
        assert repeat["physical_requests"] == 0
        observation.refresh_from_db()
        assert (observation.product_id, observation.updated_at) == observation_state
        assert list(mappings.values_list("pk", "mapping_hash", "reviewed_at")) == mapping_state
    return observation


def test_native_capture_reuses_the_original_preview_and_base_separately():
    hf, originals = publisher_models("ernie", "baidu", "1001", "Baidu_ERNIE")
    _, others = publisher_models("unrelated", "another-publisher", "1002", "Unrelated")

    for name, product in originals.items():
        repo = "baidu/" + name.replace(" ", "-")
        observation = execute_exact_capture(repo)
        assert observation.product_id == product.pk
        assert not observation.created_product
        product.refresh_from_db()
        assert (product.display_name, product.repo_id, product.publisher_account_id) == (name, repo, hf.account_id)
        mapping = models.SourceSubjectMapping.objects.get(
            purpose="catalog", source_id="hf", external_identifier=repo, subject__product=product,
        )
        archive = observation.inputs.get().input_request.archive
        assert mapping.identifier_metadata["release_endpoint"]["archive_sha256"] == archive.content_sha256
        assert mapping.identity_snapshot["role"] == "dedicated_model"

    assert models.Product.objects.count() == len(originals) + len(others)
    for other in others.values():
        other.refresh_from_db()
        assert other.repo_id is None


@pytest.mark.parametrize("repo", [
    "unregistered/ERNIE-5.5-Flash-Preview",
    "baidu/ERNIE-5.5-Flash-Preview-GGUF",
    "baidu/ERNIE-55-Flash-Preview",
])
def test_native_capture_keeps_unconfirmed_namespaces_and_other_variants_separate(repo):
    _, originals = publisher_models("ernie", "baidu", "1001", "Baidu_ERNIE")
    observed = execute_exact_capture(repo)
    assert observed.product_id not in {product.pk for product in originals.values()}
    assert observed.created_product
    assert not models.SourceSubjectMapping.objects.filter(purpose="catalog", external_identifier=repo).exists()


@pytest.mark.parametrize(("role", "separate_native"), [
    ("dedicated_model", False), ("family_repository", False), ("dedicated_model", True),
])
def test_capture_preserves_previously_reviewed_mapping(role, separate_native):
    from core.collection_identity import review_catalog_mapping
    from core.measurement_taxonomy import product_measurement_subject

    hf, originals = publisher_models("ernie", "baidu", "1001", "Baidu_ERNIE")
    repo = "baidu/ERNIE-5.5-Flash-Preview"
    mapped = models.Product.objects.create(
        display_name="Reviewed offering", product_type=originals[BASE].product_type, brand=originals[BASE].brand,
    )
    mapping = review_catalog_mapping(
        source=models.DataSource.objects.get(pk="hf"), subject=product_measurement_subject(mapped),
        external_identifier=repo, source_subject_kind="repository", identifier_scope="model",
        publisher_account=hf.account, role=role, version_selector="release-v1" if role == "family_repository" else None,
        evidence_url="https://huggingface.co/" + repo, reviewed_by="fixture-review", identity_snapshot={},
    )
    if separate_native:
        models.Product.objects.create(repo_id=repo, display_name="Existing native Product")
    observed = execute_exact_capture(repo)
    mapping.refresh_from_db()
    assert mapping.reviewed_by == "fixture-review" and mapping.identity_snapshot["role"] == role
    assert observed.product_id != originals[PREVIEW].pk
    if separate_native:
        assert observed.product_id is None and observed.processing_outcome == "identity_conflict"
    elif role == "dedicated_model":
        assert observed.product_id == mapped.pk and not observed.created_product
    else:
        assert observed.product_id != mapped.pk and observed.created_product
    assert models.SourceSubjectMapping.objects.filter(purpose="catalog", external_identifier=repo).count() == 1


def test_same_model_name_on_two_company_brands_stays_unresolved():
    hf, originals = publisher_models("ernie", "baidu", "1001", "Baidu_ERNIE")
    _, siblings = publisher_models("sibling", "sibling-hf", "1002", "Sibling")
    models.BrandCompany.objects.filter(brand_id="sibling").update(company_id=hf.company_id)
    repo = "baidu/ERNIE-5.5-Flash-Preview"
    observed = execute_exact_capture(repo)
    assert observed.created_product
    assert observed.product_id not in {originals[PREVIEW].pk, siblings[PREVIEW].pk}
    assert not models.SourceSubjectMapping.objects.filter(purpose="catalog", external_identifier=repo).exists()


def test_fresh_capture_binds_an_already_native_publisher_product():
    hf, originals = publisher_models("ernie", "baidu", "1001", "Baidu_ERNIE")
    repo = "baidu/ERNIE-5.5-Flash-Preview"
    product = originals[PREVIEW]
    product.repo_id = repo
    product.save(update_fields=["repo_id"])
    observed = execute_exact_capture(repo)
    assert observed.product_id == product.pk and not observed.created_product
    mapping = models.SourceSubjectMapping.objects.get(purpose="catalog", external_identifier=repo)
    assert mapping.subject.product_id == product.product_key and mapping.publisher_account_id == hf.account_id


def test_uncommitted_publisher_identity_retries_the_saved_capture_without_creating_a_product():
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connections, transaction
    from django.utils import timezone

    from core.product_identity_locks import lock_hf_offering_name

    hf, originals = publisher_models("ernie", "baidu", "1001", "Baidu_ERNIE")
    repo = "baidu/ERNIE-5.5-Flash-Preview"

    def capture():
        try:
            return execute_exact_capture(repo, expect_busy=True)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
        lock_hf_offering_name(PREVIEW)
        job_id = pool.submit(capture).result(timeout=15)
        observation = models.CollectionObservation.objects.get(run__job_id=job_id)
        assert observation.product_id is None
        assert not models.Product.objects.filter(repo_id=repo).exists()
    scope = observation.run.scopes.get(scope_kind="release_integration")
    assert scope.raw_count == 0 and scope.error_code == "identity_busy"
    scope.retry_at = timezone.now()
    scope.save(update_fields=["retry_at"])

    def unexpected_request(request):
        pytest.fail(f"Retry attempted another provider call to {request.url}")

    with httpx.Client(transport=httpx.MockTransport(unexpected_request)) as client:
        result = execute_hf_name_search(job_id, client=client)
    assert result["physical_requests"] == 0 and result["integration"]["status"] == "complete"
    observation.refresh_from_db()
    assert observation.product_id == originals[PREVIEW].pk
    mapping = models.SourceSubjectMapping.objects.get(purpose="catalog", external_identifier=repo)
    assert mapping.subject.product_id == originals[PREVIEW].product_key and mapping.publisher_account_id == hf.account_id


@pytest.mark.parametrize("confirmed", [True, False])
def test_exact_capture_binds_brandless_product_with_independent_publisher_ownership(confirmed):
    company = models.Company.objects.create(nickname="brandless-repository-publisher")
    hf = hf_publisher(namespace="baidu", company=company, confirmed=confirmed)
    repo = "baidu/ERNIE-5.5-Flash-Preview"
    product = models.Product.objects.create(
        repo_id=repo, hf_type="model", publisher_account=hf.account,
        product_type=models.ProductType.objects.get(code="model-llm"),
    )

    observed = execute_exact_capture(repo)

    assert observed.product_id == product.pk and not observed.created_product
    if confirmed:
        mapping = models.SourceSubjectMapping.objects.get(purpose="catalog", external_identifier=repo)
        assert mapping.subject.product_id == product.product_key and mapping.publisher_account_id == hf.account_id
    else:
        assert not models.SourceSubjectMapping.objects.filter(purpose="catalog", external_identifier=repo).exists()
    product.refresh_from_db()
    assert product.brand_id is None
