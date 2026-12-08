"""Identity decisions for the saved Kimi and ERNIE evidence, including conflicting catalog states."""

from copy import deepcopy

import pytest

from core import models
from core.classified_product_releases import read_publication_findings
from core.product_identity import resolve_saved_release_finding
from tests.test_pulse_product_handoff_replay import (
    ANNOUNCEMENT,
    BASE,
    DATA,
    KIMI,
    PREVIEW,
    REPORTER,
    WEIGHTS,
    publish,
)
from tests.test_pulse_product_handoff_replay import (
    catalog as handoff_catalog,  # noqa: F401 (pytest fixture)
)

pytestmark = [pytest.mark.django_db, pytest.mark.requires_postgres, pytest.mark.usefixtures("handoff_catalog")]


def native(repo, **kwargs):
    return models.Product.objects.create(repo_id=repo, display_name=repo.split("/")[1], hf_type="model", **kwargs)


def selected(post, name):
    return next(row for row in read_publication_findings(post.pk) if row["finding"]["observed_name"] == name)


def resolve(row):
    return resolve_saved_release_finding(claim_id=row["anchor_claim_id"])


@pytest.mark.parametrize(("categories", "independent_edge", "old_membership", "expect_model"), [
    (["agent"], False, False, False),
    ([], False, False, False),
    (["model-llm"], True, False, True),
    ([], True, False, True),
    (["agent"], False, True, False),
    ([], False, True, False),
])
def test_same_publisher_name_collision_cannot_sponsor_model_collection(
    settings, monkeypatch, categories, independent_edge, old_membership, expect_model,
):
    import httpx
    from django.utils import timezone

    from core.collection_scheduling import take_metric_authority
    from core.pulse_readers import release_page
    from core.release_chart_collection import collect_due_release_metrics
    from tests.test_collection_scheduling import scheduled
    from tests.test_pulse_product_handoff_replay import resolve_post

    job = scheduled(settings)
    take_metric_authority(job.pk)
    product = job.contract.mappings.get().subject.product
    product.display_name = "Orbit"
    product.save(update_fields=["display_name"])
    post_id = "2100000000000000901"
    url = f"https://x.com/Lab/status/{post_id}"
    statement = "We released Orbit, our new agent." if categories == ["agent"] else "We released Orbit."
    post = publish({
        "post": {"tweet_id": post_id, "author_id": "731000991", "author_handle": "Lab",
                 "author_name": "Lab", "tweet_url": url, "created_at": timezone.now(), "text": statement},
        "official_links": [["731000991", "Lab", "official", "lab"]],
        "brand_ids": ["lab"],
        "release_receipt": {"release_records": [{
            "source_excerpt": statement, "model_name": "Orbit", "organization_name": "Lab",
            "publisher_relation": "source_author", "brand_id": "lab", "categories": categories,
            "novelty": "new_release",
        }]},
    })
    if independent_edge:
        models.PostBrandProduct.objects.create(
            post=post, brand=product.brand, product=product, observed_name="Orbit",
            source_evidence={"repo_id": product.repo_id}, verification_policy_version="fixture-reviewed",
        )
    if old_membership:
        # Generate the older writer's persisted same-name decision. Run the actual
        # unfiltered collector below with current eligibility checks restored.
        with monkeypatch.context() as old_writer:
            old_writer.setattr("core.product_identity.release_category_supports_product", lambda *a, **kw: True)
            resolve_post(post.pk)
    else:
        resolve_post(post.pk)
    [entry] = release_page()["entries"]
    assert entry["name"] == "Orbit"
    if not old_membership:
        assert entry["product_key"] == (str(product.product_key) if expect_model else None)
        assert entry["category"] == ("model-llm" if expect_model else next(iter(categories), None))
    assert models.PostBrandProduct.objects.filter(post=post, product=product).exists() == (expect_model or old_membership)

    requests = []

    def respond(request):
        requests.append(request.url.path)
        return httpx.Response(200, json={"id": "lab/Model", "downloads": 41, "downloadsAllTime": 100})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = collect_due_release_metrics(client=client)
    assert result["linked_jobs"] == int(expect_model)
    assert models.EventDossierClaimCollectionJob.objects.filter(
        job=job, claim__event_dossier_source__post=post,
    ).exists() == expect_model
    assert requests == (["/api/models/lab/Model"] if expect_model else [])
    assert models.MetricValue.objects.filter(
        observation__mapping__subject__product=product, integer_value=41,
    ).exists() == expect_model


@pytest.mark.parametrize("case", ["name_collision", "foreign_brand", "wrong_publisher_account", "non_model"])
def test_announcement_stops_on_conflicting_native_identity(case):
    post = publish(DATA["sources"][ANNOUNCEMENT])
    preview = native(PREVIEW)
    if case == "name_collision":
        native("baidu/ERNIE_5.5_Flash_Preview")
    elif case == "foreign_brand":
        preview.brand_id = "wenxin"
        preview.save(update_fields=["brand"])
    elif case == "wrong_publisher_account":
        preview.publisher_account = models.Account.objects.get(data_source_id="hf", normalized_identifier="moonshotai")
        preview.save(update_fields=["publisher_account"])
    else:
        preview.hf_type = "dataset"
        preview.save(update_fields=["hf_type"])
    before = models.Product.objects.count()
    assert resolve(selected(post, "ERNIE 5.5 Flash Preview"))["status"] == "unresolved"
    assert models.Product.objects.count() == before
    assert not models.PostBrandProduct.objects.filter(post=post, observed_name="ERNIE 5.5 Flash Preview").exists()


def test_update_identifies_existing_model_without_affiliating_the_author():
    post = publish(DATA["sources"][WEIGHTS])
    preview, base = native(PREVIEW), native(BASE)
    row = selected(post, "ERNIE 5.5 Flash Preview")
    assert row["finding"]["novelty"] == "availability_update"
    assert row["finding"]["issuer_evidence"]["observed_name"] == "Baidu Research"
    result = resolve(row)
    assert (result["status"], result["product_id"]) == ("matched", preview.pk)
    assert models.PostBrandProduct.objects.filter(post=post, brand_id="ernie", product=preview).exists()
    assert not models.BrandAccount.objects.filter(account=post.author).exists()
    assert not models.PostBrandProduct.objects.filter(product=base).exists()


@pytest.mark.parametrize("case", ["unknown_namespace", "wrong_cited_owner", "sibling_repo", "uncited_url"])
def test_reporter_needs_matching_source_repo_and_publisher(case):
    source = deepcopy(DATA["sources"][REPORTER])
    record = source["release_receipt"]["release_records"][0]
    url = source["post"]["entities"]["urls"][0]
    if case == "unknown_namespace":
        models.BrandAccount.objects.filter(account__normalized_identifier="moonshotai").delete()
        models.CompanyAccount.objects.filter(account__normalized_identifier="moonshotai").delete()
    elif case == "wrong_cited_owner":
        record["organization_name"] = record["attributed_party"] = "Other Lab"
        record["source_excerpt"] = record["source_excerpt"].replace("Moonshot", "Other Lab")
        for milestone in record["milestones"]:
            milestone["source_excerpt"] = milestone["source_excerpt"].replace("Moonshot", "Other Lab")
        source["post"]["text"] = source["post"]["text"].replace("Moonshot", "Other Lab")
    elif case == "sibling_repo":
        url["expanded_url"] += "-Turbo"
        record["candidate_repo_id"] += "-Turbo"
    else:
        source["post"]["text"] = source["post"]["text"].replace(url["url"], "")
    product = native(KIMI, brand_id="moonshot_kimi")
    post = publish(source)
    assert resolve(selected(post, "Kimi K3.1 Pro"))["product_id"] != product.pk
    assert not models.PostBrandProduct.objects.filter(post=post, product=product).exists()


@pytest.mark.parametrize("conflict", ["foreign_fork", "competing_company", "different_author", "foreign_author_company", "second_brand_line"])
def test_weights_link_requires_unambiguous_model_owner(conflict):
    source = deepcopy(DATA["sources"][WEIGHTS])
    repo = PREVIEW
    if conflict == "foreign_fork":
        repo = PREVIEW.replace("baidu/", "moonshotai/")
        for url in source["post"]["entities"]["urls"]:
            url["expanded_url"] = url["expanded_url"].replace(PREVIEW, repo)
        source["release_receipt"]["release_records"][0]["candidate_repo_id"] = repo
    elif conflict == "competing_company":
        account = models.Account.objects.get(data_source_id="hf", normalized_identifier="baidu")
        models.CompanyAccount.objects.create(account=account, company_id="moonshot", role_id="official", ownership_confirmed=True)
    elif conflict == "different_author":
        source["post"]["author_handle"] = "MirrorNews"
        source["post"]["author_name"] = "Mirror News"
        source["release_receipt"]["release_records"][0]["organization_name"] = "Mirror News"
    elif conflict == "second_brand_line":
        source["brand_ids"].append("wenxin")
    model = native(repo)
    post = publish(source)
    if conflict == "foreign_author_company":
        models.CompanyAccount.objects.create(account=post.author, company_id="moonshot", role_id="official",
                                            ownership_confirmed=True)
    assert resolve(selected(post, "ERNIE 5.5 Flash Preview"))["status"] == "unresolved"
    assert not models.PostBrandProduct.objects.filter(post=post).exists()
    model.refresh_from_db()
    assert model.brand_id is None


def test_original_announcement_cannot_reuse_native_sibling_when_source_links_a_fork():
    source = deepcopy(DATA["sources"][ANNOUNCEMENT])
    fork = "moonshotai/ERNIE-5.5-Flash-Preview"
    source["post"]["text"] += "\nhttps://huggingface.co/" + fork
    source["release_receipt"]["release_records"][0]["candidate_repo_id"] = fork
    model = native(PREVIEW)
    post = publish(source)
    assert resolve(selected(post, "ERNIE 5.5 Flash Preview"))["status"] == "unresolved"
    assert not models.PostBrandProduct.objects.filter(product=model).exists()


@pytest.mark.parametrize("case", ["other_product", "family_repository"])
def test_cited_model_never_supersedes_a_conflicting_catalog_review(case):
    from core.collection_identity import review_catalog_mapping
    from core.measurement_taxonomy import product_measurement_subject

    model = native(KIMI, brand_id="moonshot_kimi")
    other = models.Product.objects.create(display_name="Earlier review", brand_id="moonshot_kimi")
    destination = other if case == "other_product" else model
    publisher = models.Account.objects.get(data_source_id="hf", normalized_identifier="moonshotai")
    mapping = review_catalog_mapping(
        source=models.DataSource.objects.get(pk="hf"), subject=product_measurement_subject(destination),
        external_identifier=KIMI, source_subject_kind="repository", identifier_scope="model",
        publisher_account=publisher, role="dedicated_model" if case == "other_product" else "family_repository",
        version_selector="earlier" if case == "family_repository" else None, evidence_url="https://huggingface.co/" + KIMI,
        reviewed_by="existing review", identity_snapshot={},
    )
    post = publish(DATA["sources"][REPORTER])
    assert resolve(selected(post, "Kimi K3.1 Pro"))["status"] == "unresolved"
    assert not models.PostBrandProduct.objects.filter(post=post).exists()
    assert models.SourceSubjectMapping.objects.get(pk=mapping.pk).subject.product == destination
