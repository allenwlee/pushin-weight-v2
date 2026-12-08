from datetime import timedelta

import httpx
import pytest
from django.utils import timezone

from core import models
from core.classified_product_releases import read_publication_findings
from core.collection_budgets import invocation_budget
from core.product_release_acquisition import execute_hf_name_search
from core.product_release_native_publishers import (
    HUB,
    card_publications,
    catalog_named_repository,
    documentation_agrees,
    published_release,
    recover_native_publisher_model,
    saved_named_repository,
)
from core.release_chart_handoff import resolve_pulse_chart_release
from tests.test_pulse_product_handoff_replay import publish

NAME = "Cloudforge Beacon"
REPO = "NativeLabModels/Beacon"
DOC = "https://docs.cloudforge.com/guide/beacon-v1"
ARTICLE = "https://cloudforgenews.com/releases/beacon"
SHA = "1" * 40
CREATED = "2024-01-15T01:02:03Z"
PUBLISHED = "2024-01-20T01:02:03Z"
CARD = f'<a href="{ARTICLE}">Launch Blog</a> | <a href="{DOC}">Try Cloudforge online</a>\n\n{NAME} is an open-weights software model.'


def page(url, title, links, milestone=False):
    return (
        f'<title>{title}</title><link rel="canonical" href="{url}"><meta property="og:title" content="{title}">'
        + (
            f'<meta property="article:published_time" content="{PUBLISHED}">'
            if milestone
            else ""
        )
        + "".join(f'<a href="{u}">Source</a>' for u in links)
    ).encode()


NATIVE = {
    "id": REPO,
    "modelId": REPO,
    "author": "NativeLabModels",
    "_id": "a" * 24,
    "private": False,
    "gated": False,
    "sha": SHA,
    "pipeline_tag": "text-generation",
    "createdAt": CREATED,
    "lastModified": "2024-01-27T01:02:03Z",
    "downloads": 98,
}
CORPORATE = page(DOC, "Cloudforge Beacon-1.0", [ARTICLE, HUB + "/" + REPO])
NEWS = page(ARTICLE, "Introducing Cloudforge Beacon", [HUB + "/" + REPO], True)


LISTING = {
    "id": "cloudforge/beacon-1.0",
    "canonical_slug": "cloudforge/beacon-1.0-20240120",
    "name": NAME,
    "hugging_face_id": REPO,
    "created": 1705712523,
}


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "cloudforge/beacon-latest"},
        {"id": "cloudforge/beacon-1.0:free"},
        {"id": "other/beacon-1.0"},
        {"created": 9999999999},
        {"canonical_slug": "cloudforge/beacon-1.0-20560120"},
        {"canonical_slug": "cloudforge/beacon-1.0-20240132"},
        {"name": "Cloudforge Beacon GGUF"},
        {"hugging_face_id": "NewOwner/Beacon-GGUF"},
    ],
)
def test_independent_catalog_rejects_alias_owner_variant_future_and_discrepant_row(
    changes,
):
    row = {**LISTING, **changes}
    assert not catalog_named_repository(
        {"data": [row]}, ("Cloudforge", "Beacon"), timezone.now()
    )


def test_registry_rejects_multiple_full_names_partial_listing_and_duplicate_provider_ids():
    args = ("Cloudforge", "Beacon"), timezone.now()
    assert catalog_named_repository({"data": [LISTING]}, *args) == REPO
    assert not catalog_named_repository(
        {"data": [LISTING, {**LISTING, "id": "someone/other"}]}, *args
    )
    assert not catalog_named_repository(
        {"data": [LISTING, {**LISTING, "name": "Other product"}]}, *args
    )
    assert not catalog_named_repository(
        {"data": [LISTING], "links": {"next": "next"}}, *args
    )


@pytest.mark.parametrize(
    "change",
    (
        "different publisher domain",
        "different repository",
        "two exact repositories",
        "modified reporting title",
        "future release",
        "misleading launch title",
    ),
)
def test_first_party_and_exact_hub_identity_are_independently_required(change):
    if change == "different publisher domain":
        assert not card_publications(
            CARD.replace("docs.cloudforge.com", "docs.cloudforge.com.impostor.org"),
            "Cloudforge",
            NAME,
        )
    elif change == "different repository":
        assert not documentation_agrees(
            CORPORATE.replace(REPO.encode(), b"ThirdParty/Beacon-GGUF"),
            DOC,
            NAME,
            REPO,
            ARTICLE,
        )
    elif change == "two exact repositories":
        assert not documentation_agrees(
            CORPORATE + b'<a href="https://huggingface.co/ThirdParty/Beacon">Copy</a>',
            DOC,
            NAME,
            REPO,
            ARTICLE,
        )
    elif change == "modified reporting title":
        assert not published_release(
            NEWS.replace(b"Introducing", b"An audit of"),
            ARTICLE,
            NAME,
            REPO,
            timezone.now(),
        )
    elif change == "future release":
        assert not published_release(
            NEWS.replace(PUBLISHED.encode(), b"2125-01-20T01:02:03Z"),
            ARTICLE,
            NAME,
            REPO,
            timezone.now(),
        )
    else:
        assert not published_release(
            NEWS.replace(NAME.encode(), (NAME + "-GGUF").encode()),
            ARTICLE,
            NAME,
            REPO,
            timezone.now(),
        )


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("registry_matches", [True, False])
def test_independent_catalog_maps_only_native_product_despite_same_name_registered_company(
    settings, monkeypatch, registry_matches
):
    from core.release_publisher_recovery import recover_release_publisher
    from core.staff_assets import public_fetch

    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}
    }
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    settings.PULSE_PRODUCT_PROCESSOR_ENABLED = False
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hub", "source_type": "model_adoption"}
    )
    models.Brand.objects.get_or_create(
        pk="industry", defaults={"display_name": "Industry"}
    )
    company = models.Company.objects.create(pk="cloudforge-unrelated")
    brand = models.Brand.objects.create(pk="cloudforge", display_name="Cloudforge")
    models.BrandCompany.objects.create(brand=brand, company=company)
    before_accounts = (
        models.BrandAccount.objects.count(),
        models.CompanyAccount.objects.count(),
        models.Company.objects.count(),
        models.Brand.objects.count(),
    )
    sentence = "Cloudforge released its open-weights model Cloudforge Beacon."
    post_id = "2120123456700920100"
    source = {
        "post": {
            "tweet_id": post_id,
            "author_id": "35076392122",
            "author_handle": "SourceReporter",
            "author_name": "Source Reporter",
            "tweet_url": "https://x.com/SourceReporter/status/" + post_id,
            "text": sentence,
            "created_at": timezone.now() - timedelta(days=1),
        },
        "brand_ids": ["industry"],
        "official_links": [],
        "release_receipt": {
            "release_records": [
                {
                    "model_name": NAME,
                    "categories": ["model-llm"],
                    "claim_kind": "availability",
                    "access_channel": "weights",
                    "source_excerpt": sentence,
                    "novelty": "new_release",
                }
            ]
        },
    }
    post = publish(source)
    (entry,) = read_publication_findings(post.pk)
    finding = entry["finding"]
    anchor = models.EventDossierClaim.objects.get(pk=entry["anchor_claim_id"])
    dossier = anchor.event_dossier_source.event_dossier
    native = []
    html = []

    def wire(req):
        url = str(req.url)
        native.append(url)
        assert req.method == "GET" and "Authorization" not in req.headers
        if req.url.host == "openrouter.ai" and req.url.path == "/api/v1/models":
            data = (
                LISTING
                if registry_matches
                else {**LISTING, "name": "A different Beacon"}
            )
            return httpx.Response(200, json={"data": [data]})
        if req.url.path == "/api/models/" + REPO:
            return httpx.Response(200, json=NATIVE)
        raise AssertionError(url)

    def web(url, **limits):
        html.append(url)
        assert limits["max_requests"] == 1
        data = {
            HUB + "/" + REPO + "/raw/" + SHA + "/README.md": (
                CARD.encode(),
                "text/plain",
            ),
            DOC: (CORPORATE, "text/html"),
            ARTICLE: (NEWS, "text/html"),
        }
        body, mime = data[url]
        return body, url, mime

    monkeypatch.setattr(public_fetch, "fetch_before_deadline", web)
    from core.product_release_native_publishers import reported_open_model

    assert reported_open_model(post, finding) == ("Cloudforge", "Beacon"), finding
    with httpx.Client(transport=httpx.MockTransport(wire)) as client:
        if not registry_matches:
            assert not recover_native_publisher_model(
                anchor, finding, invocation_budget(client, requests=2)
            )
            assert not models.Product.objects.filter(repo_id=REPO).exists()
            assert not anchor.collection_job_links.exists() and not html
            assert before_accounts == (
                models.BrandAccount.objects.count(),
                models.CompanyAccount.objects.count(),
                models.Company.objects.count(),
                models.Brand.objects.count(),
            )
            return
        for _ in range(3):
            assert recover_release_publisher(
                dossier,
                client=client,
                now=timezone.now(),
                budget=invocation_budget(client, requests=2),
            )
        assert not recover_native_publisher_model(
            anchor, finding, invocation_budget(client, requests=2)
        )
        assert saved_named_repository(anchor, finding) == REPO
        (link,) = anchor.collection_job_links.all()
        assert link.job.targets.get().native_identifier == REPO
        result = execute_hf_name_search(link.job_id, client=client)
        assert result["integration"]["status"] == "complete", result
    assert before_accounts == (
        models.BrandAccount.objects.count(),
        models.CompanyAccount.objects.count(),
        models.Company.objects.count(),
        models.Brand.objects.count(),
    )
    product = models.Product.objects.get(repo_id=REPO)
    assert product.brand_id is None
    assert (
        product.hf_type == "model"
        and product.publisher_account.external_identifier == "NativeLabModels"
    )
    assert len(html) == 3
    link = models.SourceSubjectMapping.objects.get(
        source_id="hf", external_identifier=REPO
    )
    assert (
        link.subject.product_id == product.product_key
        and link.publisher_account_id == product.publisher_account_id
    )
    assert models.EventDossierClaim.objects.filter(
        event_dossier_source__post=post,
        reported_product=product,
        scope_key__startswith="pulse-event-member-v1:",
    ).exists()
    chart = resolve_pulse_chart_release(dossier.pk)
    assert (
        chart.product_key == product.product_key and chart.intake_at == post.fetched_at
    )
    mark = anchor.event_dossier_source.claims.get(
        scope_key__startswith="native-model-launch:"
    )
    assert mark.reported_brand_id is None and mark.source_locator == ARTICLE
    assert bytes(
        mark.source_archive.body
    ) == NEWS and mark.effective_at.isoformat().startswith("2024-01-20T01:02:03")
