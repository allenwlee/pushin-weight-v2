"""An external report can cite an authenticated, multi-product first-party release."""

import pytest

from core.product_release_publisher_articles import (
    _Article,
    article_offering,
    official_home,
)

ARTICLE_URL = "https://news.paperforge.test/updates/current"
PROFILE_URL = "https://huggingface.co/paperforge"
PROFILE = b'<a class="leading-snug" href="https://www.paperforge.test/">Company</a>'
ARTICLE = (
    f'<link rel="canonical" href="{ARTICLE_URL}">'
    "<ul><li>Paperforge Nest 3 is available now, and the Atlas version will ship next month.</li>"
    "<li>Paperforge Nest 4 is expected to be available in spring.</li></ul>"
    "<p>Paperforge also introduced the Tape Deck to help maintainers.</p>"
    "<p>New Tape Deck equips teams with a framework for comparing results.</p>"
    '<p>Download <a href="https://huggingface.co/paperforge/Nest-3">Nest 3</a> '
    'or <a href="https://huggingface.co/paperforge/Nest-4-Fast">a fast variant</a>.</p>'
).encode()


def test_exact_owner_and_present_offering_only():
    page = _Article()
    page.feed(ARTICLE.decode())

    def offering(name, kind):
        return article_offering(
            page,
            "Paperforge",
            "paperforge",
            {
                "observed_name": name,
                "category": kind,
                "novelty": "new_release",
                "assertions": [],
            },
        )

    assert (
        official_home(PROFILE, ARTICLE_URL, "paperforge")
        == "https://www.paperforge.test/"
    )
    assert not official_home(
        PROFILE, ARTICLE_URL.replace(".test/", ".test.example/"), "paperforge"
    )
    assert not official_home(
        b'<a href="https://paperforge.test/">Featured repository</a>',
        ARTICLE_URL,
        "paperforge",
    )
    assert offering("Nest 3", "model-other")[1] == "paperforge/Nest-3"
    assert offering("Tape Deck", "other")[1] is None
    assert offering("Tape Deck", "harness")[1] is None
    for name, kind in [
        ("Nest", "model-other"),
        ("Nest 4", "model-other"),
        ("Tape Deck", "model-other"),
        ("Nest 3", "other"),
        ("Nest 3", "harness"),
        ("Atlas", "model-other"),
    ]:
        assert offering(name, kind) is None


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("old_evidence", [False, True])
def test_cited_article_reaches_existing_product_writer_and_preserves_archive(
    monkeypatch, settings, old_evidence
):
    from django.utils import timezone

    from core import models
    from core.classified_product_releases import read_publication_findings
    from core.collection_budgets import invocation_budget
    from core.product_identity import resolve_saved_release_finding
    from core.product_release_publisher_articles import VERSION, saved_publisher_article
    from core.publisher_accounts import register_publisher
    from core.release_publisher_recovery import recover_release_publisher
    from core.staff_assets import public_fetch
    from tests.test_pulse_product_handoff_replay import publish

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    for brand, label in [("paperforge", "Paperforge"), ("industry", "Industry")]:
        models.Brand.objects.get_or_create(pk=brand, defaults={"display_name": label})
    company, _ = models.Company.objects.get_or_create(pk="paperforge")
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hub", "source_type": "model_adoption"}
    )
    official, _ = register_publisher(
        source="hf", identifier="paperforge", company=company
    )
    # Historical registrations can predate the separately captured ownership decision.
    models.CompanyAccount.objects.filter(pk=official.pk).update(
        ownership_confirmed=None
    )
    software_kind = "other" if old_evidence else "harness"
    reported = {"Nest 3": "model-other", "Tape Deck": software_kind, "Nest 4": "model-other"}
    source = {
        "post": {
            "tweet_id": "2120000000000400911",
            "author_id": "3982000199",
            "author_handle": "Reporter",
            "author_name": "Reporter",
            "tweet_url": "https://x.com/Reporter/status/2120000000000400911",
            "created_at": timezone.now(),
            "text": "Paperforge's news lists Nest 3, Tape Deck, and Nest 4. https://t.co/release",
            "entities": {
                "urls": [{"url": "https://t.co/release", "expanded_url": ARTICLE_URL}]
            },
        },
        "brand_ids": ["industry"],
        "official_links": [],
        "release_receipt": {
            "release_records": [
                {
                    "model_name": name,
                    "categories": [kind],
                    "source_excerpt": name,
                    "novelty": "new_release",
                    "claim_kind": "release_report",
                }
                for name, kind in reported.items()
            ]
        },
    }
    post = publish(source)
    rows = {
        row["finding"]["observed_name"]: row
        for row in read_publication_findings(post.pk)
    }
    assert set(rows) == set(reported)
    assert all(
        resolve_saved_release_finding(claim_id=row["anchor_claim_id"])["product_id"]
        is None
        for row in rows.values()
    )
    calls = []

    def fetch(url, *, max_bytes, max_requests, deadline):
        assert max_requests == 1
        body = {ARTICLE_URL: ARTICLE, PROFILE_URL: PROFILE}[url]
        assert len(body) <= max_bytes
        calls.append(url)
        return body, url, "text/html"

    monkeypatch.setattr(public_fetch, "fetch_before_deadline", fetch)
    dossier = models.EventDossier.objects.get(pk=rows["Nest 3"]["dossier_id"])
    budget = invocation_budget(None, requests=2)
    with monkeypatch.context() as earlier:
        if old_evidence:
            earlier.setattr("core.product_release_publisher_articles.record_article_action", lambda *_: None)
        assert recover_release_publisher(dossier, client=None, now=timezone.now(), budget=budget)
    if old_evidence:
        assert not models.EventDossierClaim.objects.filter(scope_key__startswith="pulse-publisher-action:").exists()
    assert calls == [PROFILE_URL, ARTICLE_URL]
    assert budget.remaining == 0
    assert (
        models.BrandCompany.objects.get(brand_id="paperforge").company_id == company.pk
    )
    assert (
        models.CompanyAccount.objects.get(company=company).ownership_confirmed is True
    )
    assert not models.SourceSubjectMapping.objects.exists()
    canonical = models.Product.objects.filter(brand_id="paperforge")
    assert set(canonical.values_list("display_name", "product_type__code")) == {
        ("Nest 3", "model-other"),
        ("Tape Deck", software_kind),
    }
    assert not models.Product.objects.filter(display_name="Nest 4").exists()
    for name in ("Nest 3", "Tape Deck"):
        row = rows[name]
        anchor = models.EventDossierClaim.objects.get(pk=row["anchor_claim_id"])
        proof = saved_publisher_article(anchor, row["finding"])
        assert bytes(proof.source_archive.body) == ARTICLE
        assert (
            proof.extraction_version,
            proof.source_locator,
            proof.effective_precision,
        ) == (VERSION, ARTICLE_URL, "unknown")
        product = canonical.get(display_name=name)
        assert (
            resolve_saved_release_finding(claim_id=anchor.pk)["product_id"]
            == product.pk
        )
        assert (
            models.PostBrandProduct.objects.get(
                post=post, product=product
            ).source_evidence["issuer_claim"]
            == "attributed_party"
        )
    assert list(
        models.EventDossierClaim.objects.filter(
            scope_key__startswith="official-hf-model:"
        ).values_list("scope_key", "reported_product__display_name")
    ) == [("official-hf-model:paperforge/Nest-3", "Nest 3")]
    assert set(models.EventDossierClaim.objects.filter(scope_key__startswith="pulse-publisher-action:").values_list(
        "claim_kind_reference__code", "assertion_text", "effective_precision", "source_locator"
    )) == {
        ("availability", "Paperforge Nest 3 is available now", "unknown", ARTICLE_URL),
        ("announcement", "Paperforge also introduced the Tape Deck", "unknown", ARTICLE_URL),
    }
    # Newer model mentions must leave time for a proved locator's first reading.
    from datetime import timedelta

    from core.product_release_dossiers import persist_classified_release_findings
    from core.release_chart_collection import (
        _fresh_native_models,
        _recent_publisher_findings,
    )
    from tests.test_pulse_finding_persistence import finding as model_finding

    for i in range(10):
        name = f"Waiting Model {i}"
        text = f"We released {name}."
        waiting = models.Post.objects.create(tweet_id=f"waiting-{i}", text=text)
        item = model_finding(name=name, key=f"{i:064x}")
        item["category"] = "model-other"
        item["assertions"][0].update(source_excerpt=text, assertion_text=text)
        persist_classified_release_findings(
            source={"kind": "post", "id": waiting.pk}, revision_id="b" * 64,
            content_fingerprint="c" * 64, findings=[item], extraction_version="test",
        )
    now = timezone.now()
    assert _fresh_native_models(now) == [dossier.pk]
    assert _recent_publisher_findings(now, include_confirmed=True)[0] == dossier.pk
    assert not _fresh_native_models(now + timedelta(minutes=16))
    # An unknown release day still allows an exact public native metadata read.
    import httpx

    from core.release_chart_handoff import resolve_catalog_release
    from core.release_provider_identity import discover_reported_hf_model

    exact_url = "https://huggingface.co/api/models/paperforge/Nest-3"

    def native(request):
        assert str(request.url) == exact_url
        return httpx.Response(
            200,
            json={
                "_id": "a" * 24,
                "id": "paperforge/Nest-3",
                "author": "paperforge",
                "private": False,
                "createdAt": "2026-11-30T12:00:00Z",
            },
        )

    with httpx.Client(transport=httpx.MockTransport(native)) as client:
        owner = resolve_catalog_release(dossier.pk)
        assert discover_reported_hf_model(
            owner, budget=invocation_budget(client, requests=1)
        )
        assert not discover_reported_hf_model(
            owner, budget=invocation_budget(client, requests=1)
        )
    assert (
        models.SourceSubjectMapping.objects.get(source_id="hf").external_identifier
        == "paperforge/Nest-3"
    )
    assert calls == [PROFILE_URL, ARTICLE_URL]


def test_featured_model_and_longer_sibling_cannot_supply_type_or_launch():
    page = _Article()
    page.feed(
        "<p>Paperforge introduced Nest 3 Pro to builders.</p>"
        "<p>Nest 3 evaluates the newest open language model.</p>"
        "<p>Search Halo is now available.</p>"
        "<p>Paperforge introduced the Atlas.</p>"
        "<p>Atlas demonstrates a model using the competitor framework.</p>"
    )
    for name, kind in [
        ("Nest 3", "model-other"),
        ("Atlas", "model-other"),
        ("Atlas", "other"),
    ]:
        assert not article_offering(
            page,
            "Paperforge",
            "paperforge",
            {
                "observed_name": name,
                "category": kind,
                "novelty": "new_release",
                "assertions": [],
            },
        )
