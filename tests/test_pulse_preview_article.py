from datetime import UTC, datetime

import pytest

from core.product_release_preview_articles import preview_statement

CANONICAL = "https://testforge.test/news/stone/"
POSTED = datetime(2026, 10, 8, tzinfo=UTC)
ARTICLE = (
    f'<link rel="canonical" href="{CANONICAL}"><p>Stone is a physics foundation model. '
    "Stone is available as an early preview. Weights will be released in January 2027.</p>"
    '<footer><a href="https://x.com/TestForgeLab">X</a></footer>'
).encode()


@pytest.mark.parametrize(
    "bad", ["other_model", "wrong_month", "past", "unrelated", "not_available"]
)
def test_preview_and_weights_need_a_same_model_future_statement(bad):
    name, as_of, month = "Stone", POSTED, (1, 2027)
    body = ARTICLE
    if bad == "other_model":
        name = "Slate"
    elif bad == "wrong_month":
        month = (2, 2027)
    elif bad == "past":
        as_of = datetime(2027, 2, 4, tzinfo=UTC)
    elif bad == "unrelated":
        body = body.replace(b" Weights", b"</p><p>Quartz is another model. Weights")
    else:
        body = body.replace(b"is available as", b"is not available as")
    assert preview_statement(body, name, month, as_of) is None


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("wrong_footer", [False, True])
def test_cited_preview_records_actual_publisher_and_future_month(
    monkeypatch, settings, wrong_footer
):
    from core import models
    from core.classified_product_releases import read_publication_findings
    from core.collection_budgets import invocation_budget
    from core.product_identity import resolve_saved_release_finding
    from core.product_release_preview_articles import recover_preview_article
    from core.publisher_accounts import link_brand_company, register_publisher
    from core.staff_assets import public_fetch
    from tests.test_pulse_product_handoff_replay import publish

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    brand = models.Brand.objects.create(pk="testforge", display_name="TestForge")
    company = models.Company.objects.create(pk="testforge_org")
    link_brand_company(brand=brand, company=company)
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hub", "source_type": "model_adoption"}
    )
    register_publisher(source="hf", identifier="TestForgeLab", company=company, confirmed=True)
    text = "Introducing Stone, our foundation model. Stone is an early preview. Open weights are planned for January 2027. https://t.co/stone"
    post = publish(
        {
            "post": {
                "tweet_id": "2120000000000400842",
                "author_id": "654445205",
                "author_handle": "TestForgeLab",
                "author_name": "TestForge",
                "tweet_url": "https://x.com/TestForgeLab/status/2120000000000400842",
                "text": text,
                "created_at": POSTED,
                "entities": {
                    "urls": [
                        {"url": "https://t.co/stone", "expanded_url": CANONICAL[:-1]}
                    ]
                },
            },
            "brand_ids": [brand.pk],
            "official_links": [("654445205", "TestForgeLab", "official", brand.pk)],
            "release_receipt": {
                "release_records": [
                    {
                        "model_name": "Stone",
                        "source_excerpt": text,
                        "brand_id": "testforge",
                        "organization_handle": "TestForgeLab",
                        "publisher_relation": "source_author",
                        "categories": ["model-other"],
                        "novelty": "new_release",
                        "claim_kind": "release_report",
                    }
                ]
            },
        }
    )
    models.CompanyAccount.objects.create(
        company=company, account=post.author, role_id="official"
    )
    (row,) = read_publication_findings(post.pk)
    anchor = models.EventDossierClaim.objects.get(pk=row["anchor_claim_id"])
    product = models.Product.objects.get(
        pk=resolve_saved_release_finding(claim_id=anchor.pk)["product_id"]
    )
    # Simulate reports preceding the article-backed attribution.
    assert product.brand_id == brand.pk
    product.publisher_account = None
    product.save(update_fields=["publisher_account"])
    calls = []

    def fetch(url, *, max_requests, deadline, max_bytes):
        calls.append((url, max_requests))
        if url == "https://huggingface.co/TestForgeLab":
            return (
                b'<a class="leading-snug" href="https://testforge.test">Site</a>',
                url,
                "text/html",
            )
        assert url == CANONICAL[:-1]
        body = (
            ARTICLE.replace(b"x.com/TestForgeLab", b"x.com/OtherLab")
            if wrong_footer
            else ARTICLE
        )
        return body, CANONICAL, "text/html"

    monkeypatch.setattr(public_fetch, "fetch_before_deadline", fetch)
    applied = recover_preview_article(
        anchor, row["finding"], invocation_budget(None, requests=3)
    )
    assert applied is (not wrong_footer)
    assert calls == [("https://huggingface.co/TestForgeLab", 1), (CANONICAL[:-1], 2)]
    product.refresh_from_db()
    claims = anchor.event_dossier_source.claims.filter(
        scope_key__startswith="pulse-preview-article:"
    )
    if wrong_footer:
        assert product.publisher_account_id is None and not claims.exists()
        return
    assert product.publisher_account_id == post.author_id
    future = claims.get(release_access_channel_reference__code="weights")
    assert (
        future.claim_kind_reference.code,
        future.effective_precision,
        future.effective_year,
        future.effective_month,
        future.effective_date,
    ) == ("announcement", "month", 2027, 1, None)
    assert (
        future.reported_product_id == product.pk
        and future.source_locator == CANONICAL
        and bytes(future.source_archive.body) == ARTICLE
    )
    assert (
        claims.get(
            claim_kind_reference__code="availability"
        ).release_maturity_reference.code
        == "preview"
    )
    assert not recover_preview_article(
        anchor, row["finding"], invocation_budget(None, requests=3)
    )
    assert len(calls) == 2
