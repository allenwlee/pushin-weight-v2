from datetime import date

import pytest

from core.release_publisher_recovery import publisher_article

ARTICLE = """<html><head><script type="application/ld+json">
{"@type":"BlogPosting","headline":"Introducing Soma-1X Lite","datePublished":"2026-11-25T15:00:00Z"}
</script></head><body><h1>Introducing Soma-1X Lite</h1>
<a href="https://x.com/AminiTech">Amini</a>
<a href="https://huggingface.co/AminiTech/Soma-1X-lite">Weights</a></body></html>"""


def test_article_confirms_exact_model_repo_publisher_and_original_date():
    actual = publisher_article(ARTICLE.encode(), "Soma-1X Lite", "AminiTech")
    assert actual.repo == "AminiTech/Soma-1X-lite"
    assert actual.day == date(2026, 11, 25)


@pytest.mark.parametrize(
    "old,new",
    [
        ("/AminiTech/Soma-1X-lite", "/spaces/AminiTech/Soma-1X-lite"),
        ("/AminiTech/Soma-1X-lite", "/OtherLab/Soma-1X-lite"),
        ("/AminiTech/Soma-1X-lite", "/AminiTech/Soma-1X-lite-instruct"),
        ("https://x.com/AminiTech", "https://x.com/AminiNews"),
        ("Introducing Soma-1X Lite", "Benchmarks for Soma-1X Lite"),
        ('"datePublished"', '"dateModified"'),
    ],
)
def test_article_rejects_wrong_identity_scope_and_dates(old, new):
    assert (
        publisher_article(
            ARTICLE.replace(old, new).encode(), "Soma-1X Lite", "AminiTech"
        )
        is None
    )


def test_valueless_html_attributes_do_not_break_a_verified_launch_article():
    from core.release_publisher_recovery import publisher_article

    links = (
        '<a href="https://huggingface.co/Other" rel></a>'
        '<a class="social-link" aria-label href="https://github.com/Other"></a>'
        '<div class></div>'
    )
    expected = publisher_article(ARTICLE.encode(), "Soma-1X Lite", "AminiTech")
    assert expected is not None
    assert publisher_article((links + ARTICLE).encode(), "Soma-1X Lite", "AminiTech") == expected


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_weights_reply_requires_one_exact_target_from_the_original_author_before_cutoff():
    from datetime import timedelta

    from django.utils import timezone

    from core.release_publisher_recovery import _cited_weights_reply
    from monitor.cycle import persist_x_post

    start = timezone.now() - timedelta(days=2)
    original = {
        "id": "9801000000000001", "author_id": "98010001", "author_handle": "AminiTech",
        "author_display_name": "Amini", "created_at": start.isoformat(),
        "text": "Introducing Soma-1X Lite. Weights and blog below.",
    }
    parent, _ = persist_x_post(original)
    cutoff = start + timedelta(hours=1)

    def reply(index, repo, **changes):
        short_url = "https://t.co/weights"
        row, _ = persist_x_post({
            **original, "id": str(int(parent.pk) + index), "in_reply_to_id": parent.pk,
            "created_at": (start + timedelta(seconds=index)).isoformat(),
            "text": "Download Soma-1X Lite on Hugging Face: " + short_url,
            "entities": {"urls": [{"url": short_url, "expanded_url": "https://huggingface.co/" + repo}]},
            **changes,
        })
        return row

    repo = "AminiTech/Soma-1X-lite"
    reply(1, repo, author_id="98010002", author_handle="AminiNews")
    reply(2, repo + "-instruct")
    reply(3, repo, created_at=(cutoff + timedelta(seconds=1)).isoformat())
    reply(4, repo, in_reply_to_id="9801999999999999")
    assert _cited_weights_reply(parent, "Soma-1X Lite", cutoff) is None

    evidence = reply(5, repo)
    assert _cited_weights_reply(parent, "Soma-1X Lite", cutoff) == (evidence, repo)
    reply(6, "OtherLab/Soma-1X-lite")
    assert _cited_weights_reply(parent, "Soma-1X Lite", cutoff) is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.requires_postgres
@pytest.mark.parametrize(
    "weights_public, mapping_rejected", [(True, False), (False, False), (True, True)]
)
def test_cold_reporter_uses_publisher_post_and_article_then_replays_without_io(
    monkeypatch, settings, weights_public, mapping_rejected
):
    from datetime import timedelta

    import httpx
    from django.utils import timezone

    from core import models
    from core import release_publisher_recovery as recovery
    from core.classified_product_releases import read_publication_findings
    from core.release_chart_collection import collect_due_release_metrics
    from tests.test_classified_product_releases import setup_cycle
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    state, runner, _ = setup_cycle(monkeypatch, sentinel=True)
    assert not models.Brand.objects.filter(nickname="amini").exists()
    assert not models.BrandAccount.objects.exists()
    assert not models.SourceSubjectMapping.objects.exists()
    text = "Amini (@AminiTech) released Soma-1X Lite this week."
    report = state.post
    report.author_handle, report.text = "SouthBrief", text
    report.created_at = timezone.now()
    report.save(update_fields=["text", "author_handle", "created_at"])
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True

    class ReleaseTransport(FixedSlotTwoRoleTransport):
        def messages_create(self, **kwargs):
            response = super().messages_create(**kwargs)
            for decision in response["decisions"].values():
                if "post_types" in decision:
                    decision["post_types"] = ["releases_updates"]
            return response

    runner._post_fetch_clients["classification"] = ReleaseTransport()
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {
        "records": [
            {
                "model_name": "Soma-1X Lite",
                "organization_name": "Amini",
                "publisher_relation": "source_author",
                "novelty": "new_release",
                "source_excerpt": text,
                "categories": ["model-other"],
            }
        ]
    }
    runner._run_post_fetch([], run_id="cold-reporter-intake")
    (row,) = read_publication_findings(report.pk)
    anchor = models.EventDossierClaim.objects.get(pk=row["anchor_claim_id"])
    dossier = anchor.event_dossier_source.event_dossier
    assert not models.Product.objects.filter(display_name="Soma-1X Lite").exists()
    source_url = "https://www.amini.ai/blog-post/introducing-soma"
    published = report.created_at - timedelta(days=2)
    source_text = f"Introducing Soma-1X Lite. {source_url}"
    original = {
        "author_id": "12311223344",
        "author_handle": "AminiTech",
        "author_display_name": "Amini",
        "text": source_text,
        "id": "9998762000000001",
        "created_at": published.isoformat(),
        "author_url": "https://amini.ai",
        "tweet_url": "https://x.com/AminiTech/status/9998762000000001",
    }
    search = []
    monkeypatch.setattr(
        recovery, "_search_publisher", lambda *a: search.append(a) or [original]
    )
    expected_date = published.date() - timedelta(days=1)
    profile = '<a rel="me" href="https://huggingface.co/AminiTech">Official HF</a>'
    page = (ARTICLE + profile).replace("2026-11-25", expected_date.isoformat()).encode()
    from core.staff_assets import public_fetch

    monkeypatch.setattr(
        public_fetch, "fetch_before_deadline", lambda url, **_: (page, url, "text/html")
    )

    def metadata(request):
        assert request.url.path == "/api/models/AminiTech/Soma-1X-lite"
        if not weights_public:
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "id": "AminiTech/Soma-1X-lite",
                "_id": "6b067d23d5ae3eca49eb4edc",
                "private": False,
                "createdAt": "2026-11-25T06:16:03.000Z",
            },
        )

    if mapping_rejected:
        from core import release_provider_identity

        def reject_mapping(**kwargs):
            raise ValueError("reviewed publisher ownership changed")

        monkeypatch.setattr(
            release_provider_identity, "review_catalog_mapping", reject_mapping
        )
    # This fixture serves the HF API only; the other catalogs have dedicated worker tests.
    monkeypatch.setattr("core.release_catalog_discovery.CATALOGS", {})
    settings.BENCHMARK_COLLECTION_ENABLED = False
    with httpx.Client(transport=httpx.MockTransport(metadata)) as client:
        # Let the ordinary recovery selection find the published cold report.
        summary = collect_due_release_metrics(client=client, confirm_identities=True)
        assert summary["selected"] == 1
        assert summary["requests"] == 2 and summary["status"] == "identity_only"
    product = models.Product.objects.get(display_name="Soma-1X Lite")
    org = models.BrandAccount.objects.get(
        brand=product.brand, role_id="official", account__data_source_id="hf"
    ).account
    assert org.normalized_identifier == "aminitech"
    mappings = models.SourceSubjectMapping.objects.filter(
        purpose="catalog", subject__product=product
    )
    if weights_public and not mapping_rejected:
        assert (
            product.repo_id == "AminiTech/Soma-1X-lite"
            and org.pk == product.publisher_account_id
        )
        assert (
            mappings.get().evidence_url
            == "https://huggingface.co/AminiTech/Soma-1X-lite"
        )
    else:
        assert (
            not product.repo_id
            and not product.publisher_account_id
            and not mappings.exists()
        )
    if weights_public and not mapping_rejected:
        from core.collection_budgets import invocation_budget
        from core.release_provider_identity import hf_model_metadata

        with httpx.Client(
            transport=httpx.MockTransport(lambda r: pytest.fail("duplicate request"))
        ) as client:
            cached = hf_model_metadata(
                product.repo_id, invocation_budget(client, requests=1, seconds=3)
            )
        assert cached[1]["id"] == product.repo_id
    original_claim = models.EventDossierClaim.objects.get(
        scope_key=f"pulse-history-v1:{product.product_key}", source_locator=source_url
    )
    assert original_claim.effective_date == expected_date
    assert original_claim.event_dossier_source.post_id == original["id"]
    proof = models.EventDossierClaim.objects.get(
        scope_key="official-hf-model:AminiTech/Soma-1X-lite"
    )
    assert proof.reported_product_id == product.pk
    assert models.BrandAccount.objects.filter(
        brand=product.brand, account__author_id=original["author_id"]
    ).exists()
    assert not recovery.recover_release_publisher(
        dossier, client=None, now=report.created_at, budget=None
    )
    assert len(search) == 1


def test_amini_visible_byline_and_multiple_hf_links():
    from core.release_publisher_recovery import publisher_article

    # Exact elements from the original publisher article, including benchmark dataset links.
    fragment = b"""<h1 class="blog_header_title u-text-style-h4">Introducing Soma-1X Lite: A 2B Model for Document Intelligence</h1>
    <div blocks-name="paragraph-8" class="resources_featured_meta-text u-text-style-small u-color-faded">November 25, 2026</div>
    <a href="https://huggingface.co/AminiTech/Soma-1X-lite">model</a>
    <a href="https://huggingface.co/datasets/allenai/olmOCR-bench">benchmark</a>
    <a href="https://huggingface.co/datasets/datalab-to/omni_parse_bench">benchmark</a>
    <a href="https://x.com/AminiTech">X</a>"""
    article = publisher_article(fragment, "Soma-1X Lite", "AminiTech")
    assert article.day == date(2026, 11, 25)
    assert article.repo == "AminiTech/Soma-1X-lite"
    conflicting = (
        fragment + b'<div class="resources_featured_meta-text">November 26, 2026</div>'
    )
    assert publisher_article(conflicting, "Soma-1X Lite", "AminiTech") is None


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_guarded_search_outage_charges_once_across_retries(monkeypatch):
    import time
    from types import SimpleNamespace

    from core.release_publisher_recovery import _search_publisher
    from monitor import enrichment_budget
    from x_monitor.x_client import XClient, XClientServerError

    monkeypatch.setenv("PULSE_STAGING_BUDGET_WINDOW_ID", "window")
    monkeypatch.setenv("X_MONITOR_DEPLOYMENT_ENVIRONMENT", "staging")
    monkeypatch.setenv("TWITTERAPI_IO_ON_DEMAND_API_KEY", "fixture")
    charges = []
    monkeypatch.setattr(
        enrichment_budget, "reserve_charge", lambda **kwargs: charges.append(kwargs)
    )

    def outage(client, *_args, **_kwargs):
        client.before_request(1)
        raise XClientServerError("upstream 503")

    monkeypatch.setattr(XClient, "run_search", outage)
    budget = SimpleNamespace(
        remaining=4,
        max_bytes=1024 * 1024,
        total_bytes_read=0,
        check=lambda: None,
        deadline=time.monotonic() + 60,
        clock=time.monotonic,
    )
    for _ in range(2):
        assert _search_publisher("AminiTech", "Soma-1X Lite", budget) == []
    from core.models import SearchQuery

    assert (
        SearchQuery.objects.filter(
            plan_calls_run_id="window", query_text='from:AminiTech "Soma-1X Lite"'
        ).count()
        == 1
    )
    assert len(charges) == 1
    assert budget.remaining == 3
    monkeypatch.setenv("PULSE_STAGING_PUBLISHER_RETRY_POST_ID", "2125967917942452381")
    assert (
        _search_publisher("AminiTech", "Soma-1X Lite", budget, "different-report") == []
    )
    for _ in range(2):
        assert (
            _search_publisher(
                "AminiTech", "Soma-1X Lite", budget, "2125967917942452381"
            )
            == []
        )
    assert len(charges) == 2 and budget.remaining == 2
    assert (
        SearchQuery.objects.filter(
            query_id__endswith=":article-v2", plan_calls_run_id="window"
        ).count()
        == 1
    )


def test_retrospective_keeps_model_link_and_does_not_invent_a_launch_day():
    from datetime import UTC, datetime

    from core.release_publisher_recovery import (
        _announcement_effective,
        _model_repo,
        _original_post,
        _urls,
    )

    timestamp = datetime(2026, 11, 25, 12, tzinfo=UTC)
    text = "We released Soma-1X Lite on November 20. https://huggingface.co/AminiTech/Soma-1X-lite"
    raw = {"author_handle": "AminiTech", "author_id": "123", "text": text}
    assert _original_post(raw, "AminiTech", "Soma-1X Lite")
    assert (
        _model_repo(_urls(raw), "Soma-1X Lite", "AminiTech") == "AminiTech/Soma-1X-lite"
    )
    assert _announcement_effective(text, timestamp) is None
    assert _announcement_effective(
        text.replace("November 20", "2026-11-20"), timestamp
    ) == {
        "effective_precision": "day",
        "effective_date": date(2026, 11, 20),
    }


@pytest.mark.django_db(transaction=True)
@pytest.mark.requires_postgres
def test_first_party_older_text_only_original_cannot_hide_later_repository(
    monkeypatch, settings
):
    from datetime import timedelta
    from types import SimpleNamespace

    from django.utils import timezone

    from core import models
    from core.classified_product_releases import read_publication_findings
    from core.release_publisher_recovery import recover_release_publisher
    from tests.test_classified_product_releases import setup_cycle

    state, runner, _ = setup_cycle(monkeypatch, official=True)
    now = timezone.now()
    post = state.post
    post.created_at = now
    post.save(update_fields=["created_at"])
    runner._run_post_fetch([], run_id="saved-source-author")
    (row,) = read_publication_findings(post.pk)
    anchor = models.EventDossierClaim.objects.get(pk=row["anchor_claim_id"])
    dossier = anchor.event_dossier_source.event_dossier
    older = models.Post.objects.create(
        tweet_id="9998880011",
        author=post.author,
        author_handle=post.author_handle,
        text="Introducing Qwen4.",
        created_at=now - timedelta(days=2),
    )
    budget = SimpleNamespace(
        check=lambda: None, remaining=5, max_bytes=65536, total_bytes_read=0
    )
    assert recover_release_publisher(dossier, client=None, now=now, budget=budget)
    assert models.EventDossierClaim.objects.filter(
        event_dossier_source__post=older,
        extraction_version="pulse-historical-announcement-v1",
    ).exists()
    assert not recover_release_publisher(dossier, client=None, now=now, budget=budget)
    newer = models.Post.objects.create(
        tweet_id="9998880012",
        author=post.author,
        author_handle=post.author_handle,
        text="Introducing Qwen4. https://huggingface.co/QwenOfficial/Qwen4",
        created_at=now - timedelta(days=1),
    )
    assert recover_release_publisher(dossier, client=None, now=now, budget=budget)
    assert models.EventDossierClaim.objects.filter(
        event_dossier_source__post=newer,
        scope_key="official-hf-model:QwenOfficial/Qwen4",
    ).exists()
    assert not models.EventDossierClaim.objects.filter(
        event_dossier_source__post=newer,
        extraction_version="pulse-historical-announcement-v1",
    ).exists()
    assert not recover_release_publisher(dossier, client=None, now=now, budget=budget)


@pytest.mark.parametrize(
    "case,expected",
    [
        ("original", True),
        ("http_profile", True),
        ("profile_conflict", False),
        ("spoof", False),
        ("nested", False),
        ("unrelated", False),
    ],
)
def test_original_post_and_publisher_page_reciprocally_confirm_exact_model(
    monkeypatch, case, expected
):
    from types import SimpleNamespace

    from core.release_publisher_recovery import _publisher_page
    from core.staff_assets import public_fetch

    article = "https://www.amini.ai/blog-post/introducing-soma-1x-lite-a-2b-model-for-document-intelligence"
    if case == "spoof":
        article = article.replace("amini.ai", "amini.ai.example.com")
    if case == "unrelated":
        article = article.replace(
            article.partition("/blog-post")[2], "/unrelated-product"
        )
    rows = [
        {
            "url": "https://t.co/TX0lw7Ufsd",
            "expanded_url": "https://huggingface.co/AminiTech/Soma-1X-lite-1120-preview",
        },
        {"url": "https://t.co/0BaALfqBmD", "expanded_url": article},
    ]
    raw = {
        "author_handle": "AminiTech",
        "author_id": "1615357145842581505",
        "author_url": "https://x.com/AminiTech",
        "text": "Introducing Soma-1X Lite, our open-weight 2B model for document intelligence.\n\nModel: https://t.co/TX0lw7Ufsd\n\nRead more about Soma 1X Lite: https://t.co/0BaALfqBmD",
        "entities": {"urls": rows},
    }
    if case == "nested":
        raw["entities"] = {"quoted_tweet": {"urls": rows}}
    if case in {"profile_conflict", "http_profile"}:
        domain = "different.example" if case == "profile_conflict" else "www.amini.ai"
        raw["author_entities"] = {
            "url": {
                "urls": [
                    {"url": "https://t.co/profile", "expanded_url": "http://" + domain}
                ]
            }
        }
    budget = SimpleNamespace(
        check=lambda: None,
        remaining=1,
        deadline=999,
        max_bytes=1024 * 1024,
        total_bytes_read=0,
    )
    calls = []

    def fetch(url, **kwargs):
        calls.append(url)
        assert kwargs["max_requests"] == 1
        return ARTICLE.encode(), url, "text/html"

    monkeypatch.setattr(public_fetch, "fetch_before_deadline", fetch)
    page = _publisher_page(
        raw, "Soma-1X Lite", "AminiTech", budget, publisher_name="Amini"
    )
    assert bool(page) is expected
    assert calls == ([article] if expected else [])
    if page:
        assert page[1].repo == "AminiTech/Soma-1X-lite"


@pytest.mark.parametrize(
    "case,expected",
    [
        ("verified", True),
        ("wrong_account", False),
        ("wrong_domain", False),
        ("other_model", False),
        ("review", False),
        ("wrong_publisher", False),
        ("extra_link", False),
        ("too_few_requests", False),
        ("third_party", False),
        ("expanded", True),
        ("wrong_canonical_page", False),
    ],
)
def test_invitation_only_announcement_verifies_issuer_without_borrowing_a_repo(
    monkeypatch, case, expected
):
    import json
    from types import SimpleNamespace

    from core.release_publisher_recovery import _publisher_page
    from core.staff_assets import public_fetch

    product = "StartLux-V1.0-27B-Preview"
    original = "https://t.co/Fvr8a63KQr"
    url = "https://startlux.com/benchmark/"
    raw = {
        "author_id": "2082016335425589248",
        "author_handle": "StartLuxAI",
        "text": f"Introducing {product}: a 27B dense model for local AI agents.\n{original}",
    }
    if case == "extra_link":
        raw["text"] += " https://t.co/OtherLink"
    if case == "third_party":
        raw["is_quote"] = True
    if case == "expanded":
        raw["entities"] = {"urls": [{"url": original, "expanded_url": url}]}
    organization = {
        "@type": "Organization",
        "@id": url + "#org",
        "url": "https://www.startlux.com/",
        "name": "StartLux",
    }
    article = {
        "@type": "Article",
        "headline": product + " 本地 Agent 模型正式发布",
        "about": [product, "MCP-Universe"],
        "publisher": {"@id": organization["@id"]},
        "mainEntityOfPage": url,
        "datePublished": "2026-08-30T10:30:01+08:00",
    }
    if case == "other_model":
        article["about"] = [product + "-distilled"]
    if case == "wrong_publisher":
        article["publisher"] = {"@id": "https://qwen.ai/#org"}
    if case == "wrong_canonical_page":
        article["mainEntityOfPage"] += "other/"
    if case == "review":
        article["headline"] = product + " benchmark results"
    handle = "OtherAccount" if case == "wrong_account" else "StartLuxAI"
    page = (
        '<script type="application/ld+json">'
        + json.dumps({"@graph": [article, organization]})
        + f'</script><a href="https://x.com/{handle}">X</a>'
        + '<a href="https://huggingface.co/startlux-models">HF organization</a>'
        + '<a href="https://huggingface.co/Qwen/Qwen3.6-27B">Base</a>'
    )

    def fetch(link, *, max_requests, **kwargs):
        assert link in (original, url) and max_requests <= 3
        return (
            page.encode(),
            "https://startlux.com.example.org/" if case == "wrong_domain" else url,
            "text/html",
        )

    monkeypatch.setattr(public_fetch, "fetch_before_deadline", fetch)
    budget = SimpleNamespace(
        check=lambda: None,
        remaining=1 if case == "too_few_requests" else 4,
        deadline=1000,
        max_bytes=100000,
        total_bytes_read=0,
    )
    result = _publisher_page(
        raw, product, "StartLuxAI", budget, publisher_name="StartLux"
    )
    assert bool(result) is expected
    if result:
        assert result[0] == url and result[1].day == date(2026, 8, 30)
        assert result[1].repo is None


@pytest.mark.parametrize(
    "case", ["publisher", "base", "ambiguous", "platform", "foreign"]
)
def test_launch_page_distinguishes_hf_publisher_profile_from_related_links(case):
    from core.release_publisher_recovery import publisher_article

    profile = '<a class="social-link" aria-label="StartLux 官方 Hugging Face" href="https://huggingface.co/startlux-models">HF</a>'
    if case == "base":
        profile = '<a href="https://huggingface.co/Qwen">base model publisher</a>'
    if case == "ambiguous":
        profile += profile.replace("startlux-models", "other-publisher")
    if case == "platform":
        profile = profile.replace("startlux-models", "models")
    if case == "foreign":
        profile = profile.replace("huggingface.co/", "huggingface.co.example.org/")
    body = ARTICLE.replace("AminiTech", "StartLuxAI").replace(
        "Soma-1X Lite", "Launch Model"
    )
    body = body.replace("StartLuxAI/Soma-1X-lite", "startlux-models/Launch-Model")
    article = publisher_article((body + profile).encode(), "Launch Model", "StartLuxAI")
    if case == "publisher":
        assert (
            article.profile == "startlux-models"
            and article.repo == "startlux-models/Launch-Model"
        )
    else:
        assert article is None


def test_saved_pruna_original_qualifies_exact_offering_and_announcement_time():
    from datetime import datetime

    from core.release_publisher_recovery import _announcement_effective, _original_post

    published = datetime.fromisoformat("2026-11-03T17:01:52+00:00")
    text = (
        "Today, we open-source P-H3-Image, an image generation and editing model "
        "built from MiniMax-H3 by @MiniMax_AI."
    )
    raw = {
        "id": "2117663564487926043", "author_handle": "PrunaAI",
        "author_id": "1647142216857419776", "text": text,
    }
    assert _original_post(raw, "PrunaAI", "P-H3-Image")
    assert _announcement_effective(text, published) == {
        "effective_precision": "datetime", "effective_at": published,
    }
    assert not _original_post(raw, "PrunaAI", "MiniMax-H3")
    assert not _original_post(raw, "MiniMax_AI", "P-H3-Image")
    assert not _original_post({**raw, "is_quote": True}, "PrunaAI", "P-H3-Image")


@pytest.mark.parametrize(
    "text",
    [
        "Today, we open-source P-H3-Image-Pro, an image generation model.",
        "Today, we may open-source P-H3-Image.",
        "Today, we plan to open-source P-H3-Image.",
        "Today, we open-source P-H3-Image on 2026-12-01.",
        "Today, we open-source P-H3-Image, if approved.",
        "Today, PrunaAI open-sourced P-H3-Image.",
    ],
)
def test_unconfirmed_or_other_pruna_offering_cannot_get_a_launch_time(text):
    from datetime import datetime

    from core.release_publisher_recovery import _announcement_effective, _original_post

    raw = {"author_handle": "PrunaAI", "author_id": "123", "text": text}
    published = datetime.fromisoformat("2026-11-03T17:01:52+00:00")
    assert not _original_post(raw, "PrunaAI", "P-H3-Image")
    if " if approved" in text or " on 2026-12-01" in text:
        assert _announcement_effective(text, published) is None


@pytest.mark.parametrize("opening, expected", [
    ("It’s here! Introducing Studio Image, and we’re releasing the model weights!", True),
    ("The reporter said! Introducing Studio Image, and we’re releasing the model weights!", False),
    ("It’s here! Introducing Studio Image Pro, our new model.", False),
])
def test_publisher_launch_after_short_intro_on_same_line(opening, expected):
    from core.release_publisher_recovery import _original_announcement_line
    post = {"author_id": "1234", "author_handle": "Studio", "text": opening}
    assert _original_announcement_line(post, "Studio", "Studio Image") == (opening if expected else None)


@pytest.mark.django_db(transaction=True)
@pytest.mark.requires_postgres
def test_sensenova_unicode_original_is_selected_by_publisher_and_source_time():
    from datetime import datetime, timedelta

    from core import models
    from core.release_publisher_recovery import (
        _original_announcement_line,
        _saved_originals,
    )
    from tests.test_release_publisher_identity import account

    original_time = datetime.fromisoformat("2026-10-28T14:09:24+00:00")
    author = account("1019503378517200897", "SenseTime_AI", "SenseTime")
    other = account("9036001", "another_account", "Other")
    headline = "Introducing 𝗦𝗲𝗻𝘀𝗲𝗡𝗼𝘃𝗮 𝟲.𝟴 𝗖𝗼𝗱𝗲𝟮𝗩𝗶𝗱𝗲𝗼, a video model."
    text = "🎬 𝗗𝗲𝘀𝗰𝗿𝗶𝗯𝗲 𝘆𝗼𝘂𝗿 𝗶𝗱𝗲𝗮. 𝗔𝗜 𝘄𝗿𝗶𝘁𝗲𝘀 𝘁𝗵𝗲 𝗰𝗼𝗱𝗲. 𝗧𝗵𝗲 𝗰𝗼𝗱𝗲 𝗿𝗲𝗻𝗱𝗲𝗿𝘀 𝘁𝗵𝗲 𝘃𝗶𝗱𝗲𝗼.\n" + headline
    report = models.Post.objects.create(
        tweet_id="1980001101", author=author, author_handle=author.handle,
        text="Our launch recap.", created_at=original_time + timedelta(days=11),
    )
    for key, acct, when, content in (
        ("2115445835068748044", author, original_time, text),
        ("1980001102", other, original_time, text),
        ("1980001103", author, report.created_at + timedelta(days=1), text),
        ("1980001104", author, original_time, text.replace("𝗖𝗼𝗱𝗲𝟮𝗩𝗶𝗱𝗲𝗼,", "𝗖𝗼𝗱𝗲𝟮𝗩𝗶𝗱𝗲𝗼-Pro,")),
        ("1980001105", author, original_time, "The developer wrote:\n" + headline),
    ):
        models.Post.objects.create(tweet_id=key, author=acct, author_handle=acct.handle, created_at=when, text=content)

    found = list(_saved_originals(author.handle, "SenseNova 6.8 Code2Video", report))
    assert [row.pk for row, _ in found] == ["2115445835068748044"]
    assert found[0][1]["text"] == text
    assert _original_announcement_line(found[0][1], author.handle, "SenseNova 6.8 Code2Video") == headline


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_reported_model_repo_needs_exact_p2_product_official_author_and_namespace():
    from core import models
    from core.release_publisher_recovery import (
        _confirmed_original_product,
        _publisher_model_repo,
    )
    from tests.test_release_publisher_identity import account

    brand = models.Brand.objects.create(nickname="pc_sense", display_name="SenseNova")
    company = models.Company.objects.create(nickname="SenseTime")
    models.BrandCompany.objects.create(brand=brand, company=company)
    product = models.Product.objects.create(brand=brand, display_name="SenseNova 6.8 Code2Video", hf_type="")
    publisher = account("1019503378517200897", "SenseTime_AI", "SenseTime")
    reporter = account("923445", "a_reporter", "Reporter")
    report = models.Post.objects.create(tweet_id="2119429592985563277", author=reporter)
    official, _ = models.Role.objects.get_or_create(pk="official")
    models.BrandAccount.objects.create(brand=brand, account=publisher, role=official)
    hf = models.Account.objects.create(data_source_id="hf", external_identifier="sensenova", normalized_identifier="sensenova")
    ownership = models.CompanyAccount.objects.create(company=company, account=hf, role=official, ownership_confirmed=True)
    models.PostBrandProduct.objects.create(post=report, brand=brand, product=product, observed_name=product.display_name,
                                           verification_policy_version="p2-test")
    assert _confirmed_original_product(report, publisher, product.display_name) == product
    assert _confirmed_original_product(report, reporter, product.display_name) is None
    assert _confirmed_original_product(report, publisher, product.display_name + "-Preview") is None
    repo = "sensenova/SenseNova-6.8-Code2Video"
    url = "https://huggingface.co/" + repo
    def match(url):
        return _publisher_model_repo([url], product.display_name, publisher.handle, product)
    assert match(url) == repo
    assert match(url + "-Preview") is None
    assert match(url.replace("co/sensenova/", "co/other-owner/")) is None
    ownership.ownership_confirmed = False
    ownership.save(update_fields=["ownership_confirmed"])
    assert match(url) is None
    ownership.delete()
    other = models.Company.objects.create(nickname="OtherCompany")
    models.CompanyAccount.objects.create(company=other, account=hf, role=official, ownership_confirmed=True)
    assert match(url) is None

@pytest.mark.parametrize(
    "body,expected",
    [
        (
            "**Sulphur 3**\nAn uncensored video generation model based on MiniMax H3.\nFollow us on **[X](https://x.com/FusionCow11)**",
            ("fusioncow11", "model-other"),
        ),
        ("Thanks to [X](https://x.com/BaseLab) for our base.", None),
        ("Follow us on [X](https://x.com/FusionCow11/status/123)", None),
        ("Follow us on [X](https://example.org/FusionCow11)", None),
        (
            "Follow us on [X](https://x.com/First)\nFollow us on [X](https://x.com/Second)",
            None,
        ),
        (
            "Follow us on [X](https://x.com/Lab)\nWe evaluated a competing video generation model.",
            ("lab", None),
        ),
    ],
)
def test_card_requires_a_single_explicit_publisher_contact(body, expected):
    from core.release_publisher_recovery import _card_publisher_contact

    assert _card_publisher_contact(body) == expected


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("reciprocal, profile, resolved", [(True, None, True), (False, None, False),
    (False, {"id":"887776665500001","handle":"FusionCow11","name":"SulphurAI"}, True),
    (False, {"id":"887776665500001","handle":"FusionCow11","name":"Someone else"}, False)])
def test_source_linked_model_card_and_dedicated_x_account_resolve_only_the_exact_release(
    monkeypatch, settings, reciprocal, profile, resolved
):
    from datetime import timedelta

    import httpx
    from django.utils import timezone

    from core import models
    from core import release_publisher_recovery as recovery
    from core.classified_product_releases import read_publication_findings
    from core.release_chart_collection import collect_due_release_metrics
    from tests.test_classified_product_releases import setup_cycle
    from tests.test_u18_two_role_foundation import FixedSlotTwoRoleTransport

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    state, runner, _ = setup_cycle(monkeypatch)
    report = state.post
    name, repo = "Sulphur-3", "SulphurAI/Sulphur-3"
    url = "https://huggingface.co/" + repo
    text = "The video model Sulphur-3 is now released. " + url
    report.text, report.author_handle, report.created_at = (
        text,
        "Reporter",
        timezone.now(),
    )
    report.save(update_fields=["text", "author_handle", "created_at"])
    runner.cfg.llm.classifier_pipeline = "two_role"
    runner.cfg.targeted_extraction.enabled = True

    class ReleaseTransport(FixedSlotTwoRoleTransport):
        def messages_create(self, **kwargs):
            response = super().messages_create(**kwargs)
            for decision in response["decisions"].values():
                if "post_types" in decision:
                    decision["post_types"] = ["releases_updates"]
            return response

    runner._post_fetch_clients["classification"] = ReleaseTransport()
    runner._targeted_extraction_calls["model_release_extraction"] = lambda *_: {
        "records": [
            {
                "model_name": name,
                "source_excerpt": text,
                "categories": ["model-llm"],
                "novelty": "new_release",
            }
        ]
    }
    runner._run_post_fetch([], run_id="cold-repo-account")
    (row,) = read_publication_findings(report.pk)
    anchor = models.EventDossierClaim.objects.get(pk=row["anchor_claim_id"])
    pub = {
        "id": "998877665500001",
        "author_id": "887776665500001",
        "author_name": "SulphurAI",
        "author_handle": "FusionCow11",
        "created_at": (report.created_at - timedelta(days=1)).isoformat(),
        "text": "Introducing Sulphur 3. " + (url if reciprocal else url + "-base"),
        "tweet_url": "https://x.com/FusionCow11/status/998877665500001",
    }
    monkeypatch.setattr(recovery, "_search_publisher", lambda *args: [pub])

    def lookup(*args, profile=False, period=None):
        if period:
            return [{**pub, "id": "998877665500091", "text": "Introducing Sulphur 3. " + url,
                     "tweet_url": "https://x.com/FusionCow11/status/998877665500091"}]
        return saved_profile if profile else []

    saved_profile = profile
    monkeypatch.setattr(recovery, "_metered_publisher_lookup", lookup)

    def provider(request):
        if request.url.path == "/api/models/" + repo:
            return httpx.Response(
                200,
                json={
                    "id": repo,
                    "author": "SulphurAI",
                    "sha": "a" * 40,
                    "_id": "a" * 24,
                    "createdAt": (report.created_at - timedelta(days=2)).isoformat(),
                    "private": False,
                },
            )
        if request.url.path.endswith("/README.md"):
            return httpx.Response(
                200,
                text="A video generation model based on MiniMax.\nFollow us on **[X](https://x.com/FusionCow11)**",
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(provider)) as client:
        collect_due_release_metrics(
            client=client,
            dossier_ids=[anchor.event_dossier_source.event_dossier_id],
            confirm_identities=True,
        )
    edges = models.PostBrandProduct.objects.filter(post=report, product__repo_id=repo)
    assert edges.exists() == resolved
    if resolved:
        edge = edges.select_related("product", "brand").get()
        expected_post = pub["id"] if reciprocal else "998877665500091"
        dates = models.EventDossierClaim.objects.filter(
            event_dossier_source__event_dossier_id=anchor.event_dossier_source.event_dossier_id,
            scope_key__startswith="pulse-history-v1:",
        )
        assert list(dates.values_list("event_dossier_source__post_id", flat=True)) == [expected_post]
        assert edge.product.product_type_code == "model-other"
        assert edge.brand.display_name == "SulphurAI"
        assert models.BrandAccount.objects.filter(
            brand=edge.brand,
            role_id="official",
            account__normalized_handle="fusioncow11",
        ).exists()
    else:
        assert not models.Brand.objects.filter(display_name="SulphurAI").exists()


@pytest.mark.parametrize("opening, expected", [
    ("🎙️ Meet Hy4, a full-duplex speech model.", True),
    ("Meet Hy4, coming soon.", False),
    ("👋Hy4 is here, new with vision.", True),
    ("Hy4 Flash is here, new with vision.", False),
    ("Hy4 is here to help.", False),
    ("Hy4 is here?", False),
    ("Someone says Hy4 is here.", False),
])
def test_first_party_model_introduction(opening, expected):
    from core.release_publisher_recovery import _original_announcement_line

    raw = {"author_id": "1810933558703493120", "author_handle": "TencentHunyuan", "text": opening}
    assert _original_announcement_line(raw, "TencentHunyuan", "Hy4") == (opening if expected else None)
    assert _original_announcement_line({**raw, "is_quote": True}, "TencentHunyuan", "Hy4") is None


@pytest.mark.parametrize("subject,tail,accepted", [
    ("Bel-0", "a research preview of the first end-to-end encrypted LLM.", True),
    ("Bel-0 Preview", "a different preview.", False),
    ("Bel-0", "if the final setup is ready tomorrow.", False),
])
def test_belfort_original_recognizes_the_present_tense_launch_after_a_preamble(subject, tail, accepted):
    from core.release_publisher_recovery import _original_announcement_line

    line = f"Today we’re releasing {subject}, {tail}"
    raw = {
        "author_id": "123456789", "author_handle": "laurensdp",
        "text": f"Four years ago today, ChatGPT launched, and AI started reading everything we type.\n\n{line}",
    }
    assert _original_announcement_line(raw, "laurensdp", "Bel-0") == (line if accepted else None)


@pytest.mark.django_db
@pytest.mark.parametrize("same_owner", [True, False])
def test_saved_quote_checks_the_original_post_id_and_publisher(same_owner):
    from datetime import timedelta

    from django.utils import timezone

    from core import models
    from core.release_publisher_recovery import _saved_originals
    from tests.test_release_publisher_identity import account

    today = timezone.now()
    author = account("1810933558703493120", "TencentHunyuan", "Tencent")
    other = account("9804001", "Unrelated", "Other")
    parent = models.Post.objects.create(tweet_id="2117870250838630539", author=author if same_owner else other,
        author_handle=author.handle if same_owner else other.handle, text="👋Hy4 is here, new with vision.",
        created_at=today - timedelta(days=16, hours=1))
    # Earlier discussion exhausts the ordinary 24-row text search. The quoted post
    # must still resolve by its own ID, without applying the quote's timestamp.
    models.Post.objects.bulk_create([models.Post(tweet_id=str(8100000+i), author=author,
        author_handle=author.handle, text="Prior discussion of Hy4", created_at=today-timedelta(days=20)) for i in range(24)])
    models.Post.objects.create(tweet_id="2117887087815139440", author=author, author_handle=author.handle,
        text="Introducing Hy4 https://t.co/q", is_quote=True, quoted_status_id=parent, created_at=today-timedelta(days=16))
    report = models.Post.objects.create(tweet_id="2123625549147070538", author=author, author_handle=author.handle,
        text="Today, we’re releasing the open weights for Hy4.", created_at=today)
    found = [p.pk for p, _ in _saved_originals(author.handle, "Hy4", report)]
    assert (parent.pk in found) == same_owner


def test_archived_ocria_report_points_to_the_publishers_native_status():
    from types import SimpleNamespace

    from core.release_publisher_recovery import _cited_publisher_status

    excerpt = "LlamaIndex 刚开源了一款仅 810 万参数的轻量模型 OCRia-nano-1"
    token = "https://t.co/ZjNNYxw7iX"
    report = SimpleNamespace(
        pk="2127428761167470771",
        author_handle="AYi_AInotes",
        tweet_url="https://x.com/AYi_AInotes/status/2127428761167470771",
        tweet_twitter_url=None,
        text=f"{excerpt}，离线就能把复杂 PDF 拆得明明白白。 {token}",
        entities={"urls": [{
            "url": token,
            "expanded_url": "https://x.com/llama_index/status/2124952874316632394/video/1?a=ooLS8K7mPxSMY8Or-uw&s=46",
        }]},
    )
    finding = {
        "observed_name": "OCRia-nano-1",
        "issuer_evidence": {
            "relation": "attributed_party", "observed_name": "LlamaIndex",
            "source_excerpt": excerpt, "source_locator": report.tweet_url,
        },
    }
    assert _cited_publisher_status(report, finding, None) == ("llama_index", "2124952874316632394")
    assert _cited_publisher_status(report, finding, "different_author") is None
    report.text = excerpt
    assert _cited_publisher_status(report, finding, None) is None


@pytest.mark.django_db
@pytest.mark.parametrize(("official", "same_native_actor", "expected"), [
    (True, True, True), (True, False, False), (False, True, False),
])
def test_archived_clipstral_status_uses_the_stable_reviewed_issuer(
    official, same_native_actor, expected,
):
    from datetime import timedelta
    from types import SimpleNamespace

    from django.utils import timezone

    from core import models
    from core.release_publisher_recovery import _cited_original, _cited_publisher_status

    now = timezone.now()
    account = models.Account.objects.create(
        author_id="1667249535519805451", handle="MistralAI", display_name="Mistral AI",
    )
    if official:
        brand = models.Brand.objects.create(nickname="mistral", display_name="Mistral AI")
        role, _ = models.Role.objects.get_or_create(pk="official")
        models.BrandAccount.objects.create(brand=brand, account=account, role=role)
    actor = account if same_native_actor else models.Account.objects.create(
        author_id="9988112277", handle="AnotherAccount", display_name="Mistral",
    )
    original = models.Post.objects.create(
        tweet_id="2127405079850271079", author=actor, author_handle="MistralAI",
        text="We released Clipstral.", created_at=now - timedelta(days=1),
    )
    quote = "Mistral released Clipstral"
    link = "https://t.co/EdJ9dycgEI"
    report = SimpleNamespace(
        pk="2127427537999683638", author_handle="window98se", created_at=now,
        tweet_url="https://x.com/window98se/status/2127427537999683638",
        tweet_twitter_url=None,
        text=f"{quote} (Mistral Multimodal Embed), a 1.2B open-weight model. {link}",
        entities={"urls": [{
            "url": link, "expanded_url": f"https://x.com/MistralAI/status/{original.pk}",
        }]},
    )
    issuer = {"relation": "attributed_party", "observed_name": "Mistral",
              "source_excerpt": quote, "source_locator": report.tweet_url}
    handle, target = _cited_publisher_status(report, {"observed_name": "Clipstral", "issuer_evidence": issuer}, None)
    rows = list(_cited_original(handle, target, "Clipstral", report, issuer, now, None))
    assert [saved.pk for saved, _ in rows] == ([original.pk] if expected else [])


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("mode", "status_link"), [
    ("found", False), ("not_found", False), ("ambiguous", False), ("clipped_ambiguous", False),
    ("unfunded", False), ("exhausted", False), ("found", True), ("wrong_actor", True),
    ("unfunded", True), ("exhausted", True), ("wrong_publisher", True), ("known_label", True),
    ("archived_first", True), ("deferred_article", True), ("rolled_back_product", True),
    ("decorated_label", True), ("decorated_wrong_actor", True), ("weights_reply", True),
])
def test_compressed_cold_publisher_recovery_uses_citation_in_report(
    monkeypatch, settings, tmp_path, request, mode, status_link,
):
    import json
    from datetime import timedelta
    from decimal import Decimal
    from pathlib import Path
    from urllib.parse import urlsplit

    import httpx
    from django.core.cache.backends.locmem import LocMemCache
    from django.utils import timezone
    from playwright.sync_api import expect, sync_playwright

    from core import models
    from core.benchmark_attribution import USES
    from core.benchmark_metric_identity import register_definitions
    from core.classified_product_releases import read_publication_findings
    from core.pulse_readers import release_page
    from core.staff_assets import public_fetch
    from monitor import enrichment_budget, pulse_control, single_brand_chart
    from monitor.tasks import acquire_product_release, recover_due_product_releases
    from tests.test_benchmark_use_policy import decision
    from tests.test_classified_product_releases import setup_cycle
    from tests.test_compressed_classifier import answers
    from x_monitor.config import load_config
    from x_monitor.x_client import XClient

    replay = mode in {"deferred_article", "rolled_back_product"}
    succeeds = mode in {"found", "known_label", "archived_first", "decorated_label", "weights_reply"} or replay
    known_publisher = mode == "known_label"
    settings.PULSE_CONTROL_DIRECTORY = str(tmp_path)
    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    settings.BENCHMARK_COLLECTION_ENABLED = succeeds
    pulse_control.initialize(directory=tmp_path, state="running", actor="fixture", reason="test")

    # Test-only authority, debited by the real budget writer.
    window = None
    if mode == "unfunded":
        monkeypatch.delenv("PULSE_STAGING_BUDGET_WINDOW_ID", raising=False)
    else:
        cfg = load_config(Path("config.yaml"))
        now = timezone.now()
        window = models.EnrichmentBudgetWindow.objects.create(
            enrichment_window_kind="pilot", starts_at=now - timedelta(minutes=1),
            ends_at=now + timedelta(minutes=15), request_limit=1, usd_limit=Decimal("0.01"),
            reserved_requests=int(mode == "exhausted"),
            reserved_usd=Decimal("0.003") if mode == "exhausted" else Decimal(0),
            config_fingerprint=enrichment_budget.config_fingerprint(cfg),
        )
        monkeypatch.setenv("PULSE_STAGING_BUDGET_WINDOW_ID", str(window.pk))
    monkeypatch.setenv("X_MONITOR_DEPLOYMENT_ENVIRONMENT", "staging")
    monkeypatch.setenv("TWITTERAPI_IO_ON_DEMAND_API_KEY", "fixture")
    searches = []
    lookups = []

    article_url = "https://www.amini.ai/blog-post/introducing-soma"
    article_day = timezone.now().date() - timedelta(days=2)
    original = {
        "author_id": "12311223344", "author_handle": "AminiTech", "author_display_name": "Amini AI" if known_publisher else "Amini",
        "id": "9998762000000001", "text": f"Introducing Soma-1X Lite. {article_url}",
        "created_at": (timezone.now() - timedelta(days=1)).isoformat(),
        "author_url": "https://amini.ai", "tweet_url": "https://x.com/AminiTech/status/9998762000000001",
    }
    if mode.startswith("decorated_"):
        original["author_display_name"] = "Amini 🦙"
    repository = "AminiTech/Soma-1X-lite"
    if mode == "weights_reply":
        repository = "AminiModels/Soma-1X-lite"
        from monitor.cycle import persist_x_post

        original["text"] = "Introducing Soma-1X Lite. Weights and blog below."
        weights_reply, _ = persist_x_post({
            **original, "id": "9998762000000002", "in_reply_to_id": original["id"],
            "created_at": (timezone.now() - timedelta(hours=23)).isoformat(),
            "tweet_url": "https://x.com/AminiTech/status/9998762000000002",
            "text": "Download Soma-1X Lite on Hugging Face: https://t.co/weights\nDownload the parser: https://t.co/tool",
            "entities": {"urls": [
                {"url": "https://t.co/weights", "expanded_url": f"https://huggingface.co/{repository}"},
                {"url": "https://t.co/tool", "expanded_url": "https://github.com/Example/parser"},
            ]},
        })
    page = ARTICLE.replace("2026-11-25", article_day.isoformat()).replace(
        "</body>", '<a rel="me" href="https://huggingface.co/AminiTech">Official HF</a></body>',
    ).encode()

    downstream_ready = not replay

    def fetch_article(url, **kwargs):
        assert succeeds and url == article_url
        if mode == "deferred_article" and not downstream_ready:
            raise OSError("Fixture article temporarily unavailable")
        return page, url, "text/html"

    monkeypatch.setattr(public_fetch, "fetch_before_deadline", fetch_article)

    def search(client, query, **kwargs):
        client.before_request(1)
        searches.append((query, kwargs))
        return ([original] if succeeds else []), {}

    monkeypatch.setattr(XClient, "run_search", search)

    def fetch_status(client, url, params, timeout):
        from requests import Response

        assert url == "https://api.twitterapi.io/twitter/tweets"
        assert params == {"tweet_ids": original["id"]}
        assert timeout <= 8
        lookups.append(params["tweet_ids"])
        response = Response()
        response.status_code = 200
        response._content = json.dumps({"tweets": [{
            "id": original["id"], "text": original["text"], "url": original["tweet_url"],
            "createdAt": (timezone.now() - timedelta(days=1)).strftime("%a %b %d %H:%M:%S %z %Y"),
            "author": {
                "id": original["author_id"],
                "userName": original["author_handle"] if mode not in {"wrong_actor", "decorated_wrong_actor"} else "otheraccount",
                "name": original["author_display_name"] if mode != "wrong_publisher" else "Unrelated",
                "url": original["author_url"],
            },
        }]}).encode()
        return response

    monkeypatch.setattr(XClient, "_get_bounded", fetch_status)
    wakes = []
    monkeypatch.setattr(acquire_product_release, "apply_async", lambda **_: pytest.fail("No cited repository"))
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **message: wakes.append(message))

    state, runner, transport = setup_cycle(monkeypatch, sentinel=True, post_id="2125967917942452381")
    report = state.post
    reporter = models.Account.objects.create(author_id="87654321", handle="southbrief")
    if known_publisher:
        official = models.Account.objects.create(
            author_id=original["author_id"], handle=original["author_handle"],
            display_name=original["author_display_name"],
        )
        brand = models.Brand.objects.create(nickname="amini", display_name="Amini AI")
        role, _ = models.Role.objects.get_or_create(pk="official")
        models.BrandAccount.objects.create(brand=brand, account=official, role=role)
    sentence = (
        "Amini (@AminiTech) released Soma-1X Lite this week, a small open model "
        "that turns scanned documents into structured text and tables."
    )
    if status_link:
        sentence = sentence.replace(" (@AminiTech)", "")
        link = "https://t.co/publisher"
        report.entities = {"urls": [{
            "url": link, "expanded_url": original["tweet_url"] + "/video/1?ref=source",
        }]}
        sentence += " " + link
    conflict = " Amini (@AminiNews) released Soma-1X Lite this week."
    if mode == "ambiguous":
        sentence += conflict
    report.text = sentence + (conflict if mode == "clipped_ambiguous" else "")
    report.author = reporter
    report.author_handle = reporter.handle
    report.created_at = timezone.now()
    report.tweet_url = f"https://x.com/{reporter.handle}/status/{report.pk}"
    report.save(update_fields=["text", "author", "author_handle", "created_at", "tweet_url", "entities"])

    finding = transport.document["release_findings"]["findings"][0]
    finding.update(observed_name="Soma-1X Lite", category="model-other")
    finding["assertions"][0].update(
        claim_kind="announcement", assertion_text=sentence, source_excerpt=sentence, access_channel=None,
    )
    finding["issuer_evidence"] = {
        "relation": "attributed_party", "source_locator": "post",
        "source_excerpt": sentence, "observed_name": "Amini",
    }
    transport.document["entities"] = []
    original_call = transport.messages_create

    def classify(**kwargs):
        if kwargs["model"].startswith("deepseek"):
            return original_call(**kwargs)
        request = json.loads(kwargs["messages"][0]["content"])
        return answers(request, choices={"release:0:category": "model-other"},
                       positive_keys={"release:0:issuer_supported"})

    monkeypatch.setattr(transport, "messages_create", classify)
    runner.cycle_kind = "enrichment"
    retired = []
    if mode == "archived_first":
        from itertools import count
        from uuid import UUID

        # Make the publication writer generate claim IDs in sorting order.
        ids = count(1)
        monkeypatch.setattr(models.EventDossierClaim._meta.pk, "get_default", lambda: UUID(int=next(ids)))
        for revision in range(4):
            retired_status = original["tweet_url"].replace(original["id"], str(9998762000000010 + revision))
            old_sentence = sentence + " More details." * (revision + 1)
            report.text = old_sentence
            report.entities["urls"][0]["expanded_url"] = retired_status
            report.save(update_fields=["text", "entities"])
            finding["assertions"][0].update(assertion_text=old_sentence, source_excerpt=old_sentence)
            finding["issuer_evidence"]["source_excerpt"] = old_sentence
            runner._run_post_fetch([], run_id=f"cold-handle-retired-{revision}")
            [old] = read_publication_findings(report.pk)
            retired.append(old)
            models.PostEnrichmentState.objects.filter(pk=state.pk).update(
                classification_status="pending", classification_next_attempt_at=None,
            )

        report.text = sentence
        report.entities["urls"][0]["expanded_url"] = original["tweet_url"]
        report.save(update_fields=["text", "entities"])
        finding["assertions"][0].update(assertion_text=sentence, source_excerpt=sentence)
        finding["issuer_evidence"]["source_excerpt"] = sentence

    runner._run_post_fetch([], run_id="cold-handle-ordinary-enrichment")

    [published] = read_publication_findings(report.pk)
    assert published["finding"]["issuer_evidence"]["observed_name"] == "Amini"
    assert published["finding"]["candidate_repo_id"] is None
    assert len(wakes) == 1 + len(retired)
    if retired:
        assert {old["dossier_id"] for old in retired} == {published["dossier_id"]}
        assert len({old["finding"]["finding_key"] for old in [*retired, published]}) == 5
        assert all(old["anchor_claim_id"] < published["anchor_claim_id"] for old in retired)
    assert models.BrandAccount.objects.count() == int(known_publisher)
    if known_publisher:
        known_product = models.Product.objects.get(display_name="Soma-1X Lite")
        assert not known_product.repo_id
    else:
        assert not models.Product.objects.exists()
    assert not models.SourceSubjectMapping.objects.exists()

    if succeeds:
        register_definitions(sources={"hf"})
        source = models.DataSource.objects.get(pk="hf")
        source.enabled = True
        source.metadata["use_policy"] = {use: decision() for use in USES}
        source.save(update_fields=["enabled", "metadata"])
    ready_product = None
    if mode == "exhausted":
        from core.collection_scheduling import take_metric_authority
        from tests.test_collection_scheduling import scheduled
        from tests.test_release_chart_metric_collection import release_for

        ready_job = scheduled(settings)
        take_metric_authority(ready_job.pk)
        ready_product = ready_job.contract.mappings.get().subject.product
        release_for(ready_product, key="ready-beside-cold-budget")
    monkeypatch.setattr("core.release_catalog_discovery.CATALOGS", {})
    requests = []

    def fetch_hf(request):
        if ready_product is not None:
            assert request.url.path == "/api/models/" + ready_product.repo_id
            return httpx.Response(200, json={
                "id": ready_product.repo_id, "downloads": 0, "downloadsAllTime": 100,
            })
        assert succeeds and request.url.path == "/api/models/" + repository
        requests.append(request.url)
        return httpx.Response(200, json={
            "id": repository, "author": repository.split("/")[0], "private": False,
            "_id": "6b067d23d5ae3eca49eb4edc",
            "createdAt": (timezone.now() - timedelta(days=2)).isoformat(), "downloads": 0,
        })

    if mode == "rolled_back_product":
        from core import product_identity

        real_resolve = product_identity.resolve_saved_release_finding

        def resolve_product(**kwargs):
            if downstream_ready:
                return real_resolve(**kwargs)
            return {"product_id": None}

        monkeypatch.setattr(product_identity, "resolve_saved_release_finding", resolve_product)

    actual_client = httpx.Client
    with monkeypatch.context() as provider:
        provider.setattr(httpx, "Client", lambda **kwargs: actual_client(
            transport=httpx.MockTransport(fetch_hf), **kwargs,
        ))
        if mode == "weights_reply":
            # The first worker can save the publisher's link after exhausting its HF quota.
            with monkeypatch.context() as first_worker:
                first_worker.setattr("core.release_provider_identity.lookup_release_hf_model", lambda *args: None)
                wake_count = len(wakes)
                first = recover_due_product_releases.run(**wakes[-1].get("kwargs", {}))
            assert first["chart_metrics"]["fresh_publisher_progress"]
            assert len(wakes) > wake_count
            assert not models.MetricValue.objects.exists()
        result = recover_due_product_releases.run(**wakes[-1].get("kwargs", {}))
        if replay:
            assert result["chart_metrics"]["selected"] >= 1
            assert lookups == [original["id"]]
            assert models.Post.objects.filter(
                pk=original["id"], author__author_id=original["author_id"],
                created_at__lt=report.created_at,
            ).exists()
            assert not models.Brand.objects.filter(nickname="amini").exists()
            assert not models.BrandAccount.objects.exists()
            assert not models.Product.objects.exists()
            assert not models.EventDossierClaim.objects.filter(
                extraction_version="pulse-historical-announcement-v1",
            ).exists()
            downstream_ready = True
            result = recover_due_product_releases.run(**wakes[-1].get("kwargs", {}))

    assert result["chart_metrics"]["selected"] >= 1
    did_search = not status_link and mode in {"found", "not_found"}
    did_lookup = status_link and (succeeds or mode in {"wrong_actor", "wrong_publisher", "decorated_wrong_actor"})
    if did_search:
        assert len(searches) == 1
        assert searches[0][0].casefold() == 'from:aminitech "soma-1x lite"'
        assert searches[0][1] == {"max_results": 20, "max_pages": 1}
    else:
        assert searches == []
    assert lookups == ([original["id"]] if did_lookup else [])
    did_fetch = did_search or did_lookup
    assert models.SearchQuery.objects.filter(query_id__startswith="pulse-publisher-search-v1:").count() == int(did_fetch)
    if window is not None:
        window.refresh_from_db()
        assert window.reserved_requests == int(did_fetch or mode == "exhausted")
        assert window.reserved_usd == (Decimal("0.003") if did_fetch or mode == "exhausted" else Decimal(0))
    if not succeeds:
        assert not models.Post.objects.filter(pk=original["id"]).exists()
        assert not models.Brand.objects.filter(nickname="amini").exists()
        assert not models.Product.objects.filter(display_name="Soma-1X Lite").exists()
        if ready_product is not None:
            assert result["chart_metrics"]["applied"] == 1, result["chart_metrics"]
            assert models.MetricValue.objects.filter(
                observation__mapping__subject__product=ready_product, integer_value=0,
            ).exists()
        return

    product = models.Product.objects.get(repo_id=repository)
    assert product.display_name == "Soma-1X Lite"
    if known_publisher:
        assert product.pk == known_product.pk
    assert product.publisher_account.normalized_identifier == repository.split("/")[0].casefold()
    assert not models.BrandAccount.objects.filter(account=reporter).exists()
    if mode == "weights_reply":
        assert models.EventDossierClaim.objects.filter(
            scope_key=f"official-hf-model:{repository}", reported_product=product,
            event_dossier_source__post=weights_reply, source_locator=weights_reply.tweet_url,
        ).exists()
        assert models.EventDossierClaim.objects.filter(
            extraction_version="pulse-historical-announcement-v1", reported_product=product,
            event_dossier_source__post_id=original["id"], source_locator=original["tweet_url"],
        ).exists()
    else:
        assert models.EventDossierClaim.objects.filter(
            source_locator=article_url, effective_date=article_day, reported_product=product,
        ).exists()
    assert result["chart_metrics"]["applied"] == 1, result["chart_metrics"]
    value = models.MetricValue.objects.get(
        source_metric__metric_key="downloads", observation__mapping__subject__product=product,
    )
    assert value.integer_value == 0
    assert report.fetched_at <= value.observation.observed_at <= report.fetched_at + timedelta(minutes=15)
    [card] = [row for row in release_page()["entries"] if row["product_key"] == str(product.product_key)]
    assert card["name"] == "Soma-1X Lite"
    assert len(requests) == (3 if mode == "rolled_back_product" else 2)
    if retired or replay:
        return

    settings.SECURE_SSL_REDIRECT = False
    server = request.getfixturevalue("live_server")
    monkeypatch.setattr(single_brand_chart, "cache", LocMemCache("cold-model-chart", {}))
    with sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True)
        page = browser.new_page()
        page.route("**/*", lambda route: route.continue_() if (
            urlsplit(route.request.url).netloc == urlsplit(server.url).netloc
        ) else route.abort())
        page.goto(f"{server.url}/pulse?locale=en")
        card = page.locator(".release-card").filter(has=page.get_by_role("heading", name="Soma-1X Lite", exact=True))
        with page.expect_response(lambda reply: "/general/chart/?" in reply.url) as received:
            card.get_by_role("link", name="View chart").click()
        assert received.value.status == 200, received.value.text()
        body = received.value.json()
        assert body["product"]["key"] == str(product.product_key)
        [reading] = [item for item in body["latest_observations"] if item["value_id"] == value.pk]
        assert reading["value"] == "0"
        expect(page.locator("#ce-latest-values").get_by_text(
            f"{reading['label']}: 0 {reading['unit']}", exact=False,
        )).to_be_visible()
        assert timezone.now() <= report.fetched_at + timedelta(minutes=15)
        browser.close()
