import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import httpx
import pytest

from core.collection_budgets import invocation_budget
from core.product_release_project_evidence import (
    _source_artifact,
    recover_source_project,
)
from core.product_release_service_home import verified_service_home

HOME = "https://signal.test/"
REPOSITORY = "https://github.com/SignalLab/signal"
API = "https://api.github.com/repos/SignalLab/signal"
POST = "https://x.com/field_report/status/2120000000000401881"
TEXT = "Signal went live in April. Signal Desktop is a separate program. https://t.co/site"


def homepage(*, creator="SignalLab", linked=REPOSITORY, app_name="Signal", canonical=HOME):
    data = {"@context": "https://schema.org", "@type": "SoftwareApplication", "name": app_name, "url": HOME,
            "creator": {"@type": "Organization", "url": HOME, "name": creator, "sameAs": [linked]}}
    return (f'<link rel="canonical" href="{canonical}"><meta property="og:url" content="{HOME}">'
            '<meta property="og:site_name" content="Signal"><meta property="og:description" content="Signal is an open network.">'
            f'<script type="application/ld+json">{json.dumps(data)}</script><a href="{linked}">Project</a>').encode()


def repository():
    return {"created_at": "2025-03-20T12:00:00Z", "id": 44, "name": "signal", "full_name": "SignalLab/signal", "url": API, "html_url": REPOSITORY,
            "fork": False, "private": False, "archived": False, "homepage": HOME, "description": "Signal is an open network.",
            "owner": {"id": 29, "login": "SignalLab", "type": "Organization", "html_url": "https://github.com/SignalLab"}}


def source(name, web="http://signal.test"):
    evidence = "Signal went live in April." if name == "Signal" else "Signal Desktop is a separate program."
    return SimpleNamespace(text=TEXT, tweet_url=POST, tweet_twitter_url=None, is_retweet=False, created_at=True,
                           entities={"urls": [{"url": "https://t.co/site", "expanded_url": web}]}), {
        "observed_name": name, "category": "other", "novelty": "historical_release",
        "assertions": [{"source_excerpt": evidence, "source_locator": POST}],
    }


@pytest.mark.parametrize("name, url, expected", [
    ("Signal", "http://signal.test", True), ("Signal Desktop", "http://signal.test", False),
    ("Signal", "https://unrelated.test", False), ("Signal", "https://signal.test/desktop", False),
])
def test_only_the_selected_network_gets_the_source_root(name, url, expected):
    post, finding = source(name, url)
    assert bool(_source_artifact(post, finding)) is expected


@pytest.mark.parametrize("case", ["reciprocal", "foreign_home", "wrong_owner", "fork", "ambiguous_page", "same_name_foreign", "redirect", "future_project"])
def test_application_repository_and_publisher_must_agree(case, monkeypatch):
    from core.staff_assets import public_fetch
    page = homepage()
    repo = repository()
    final = HOME
    if case == "future_project":
        repo["created_at"] = "2030-01-01T00:00:00Z"
    if case == "foreign_home":
        repo["homepage"] = "https://unrelated.test/"
    if case == "wrong_owner":
        repo["owner"]["login"] = None
    if case == "fork":
        repo["fork"] = True
    if case == "ambiguous_page":
        page += homepage(app_name="Signal Desktop")
    if case == "same_name_foreign":
        page = homepage(creator="Different", linked=REPOSITORY)
    if case == "redirect":
        final = "https://different.test/"
    def site(url, **opts):
        assert url == "http://signal.test" and opts["max_requests"] == 2
        return page, final, "text/html"
    def native(request):
        assert str(request.url) == API
        return httpx.Response(200, json=repo)
    monkeypatch.setattr(public_fetch, "fetch_before_deadline", site)
    with httpx.Client(transport=httpx.MockTransport(native)) as client:
        result = verified_service_home("http://signal.test", {"observed_name": "Signal"}, invocation_budget(client, requests=3),
                                       source_time=datetime(2026, 12, 4, tzinfo=UTC))
    if case == "reciprocal":
        assert result.key == uuid5(NAMESPACE_URL, HOME)
        assert result.name == "Signal" and result.native_id is None
        assert result.source_url == HOME and result.response_body == page
        assert result.repository_evidence[0] == API
        assert json.loads(result.repository_evidence[1]) == repo
    else:
        assert result is None


@pytest.mark.requires_postgres
@pytest.mark.django_db
@pytest.mark.parametrize("collision", [False, True])
def test_selected_service_is_written_by_the_existing_resolver_and_same_named_product_is_protected(
    settings, monkeypatch, collision
):
    from django.utils import timezone

    from core import models
    from core.classified_product_releases import read_publication_findings
    from core.collection_capture import read_document
    from core.product_identity import resolve_saved_release_finding
    from core.release_publisher_recovery import recover_release_publisher
    from core.staff_assets import public_fetch
    from tests import test_pulse_product_handoff_replay as publications

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    models.Brand.objects.get_or_create(pk="industry", defaults={"display_name": "Industry"})
    post = publications.publish({
        "post": {"tweet_id": POST.split("/")[-1], "author_id": "18231893", "author_handle": "field_report",
                 "author_name": "Field report", "tweet_url": POST, "created_at": timezone.now(), "text": TEXT,
                 "entities": {"urls": [{"url": "https://t.co/site", "expanded_url": "http://signal.test"}]}},
        "brand_ids": ["industry"], "official_links": [],
        "release_receipt": {"release_records": [{"model_name": "Signal", "categories": ["other"],
            "source_excerpt": "Signal went live in April.", "novelty": "historical_release", "company": None}]},
    })
    (selection,) = read_publication_findings(post.pk)
    dossier = models.EventDossier.objects.get(pk=selection["dossier_id"])
    if collision:
        models.Product.objects.create(product_key=uuid5(NAMESPACE_URL, "https://other.test/"),
                                      display_name="Signal", hf_type="")
    monkeypatch.setattr(public_fetch, "fetch_before_deadline", lambda *a, **kw: (homepage(), HOME, "text/html"))
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=repository()))) as client:
        budget = invocation_budget(client, requests=6, seconds=9)
        recover_release_publisher(dossier, client=client, now=timezone.now(), budget=budget)
    resolved = resolve_saved_release_finding(claim_id=selection["anchor_claim_id"])["product_id"]
    identity = models.EventDossierClaim.objects.filter(event_dossier_source__event_dossier=dossier,
                                                      scope_key__startswith="pulse-primary-project:")
    if collision:
        assert resolved is None and not identity.exists()
        return
    product = models.Product.objects.get(pk=resolved)
    assert (product.product_key, product.product_type.code, product.brand_id, product.publisher_account_id) == (
        uuid5(NAMESPACE_URL, HOME), "other", None, None,
    )
    claim = identity.get()
    assert claim.source_locator == HOME and claim.reported_product_id == product.pk
    proof = models.EventDossierClaim.objects.get(event_dossier_source=claim.event_dossier_source,
                                                 scope_key__startswith="service-publisher-repository:")
    assert proof.reported_product_id == product.pk and proof.source_locator == API
    assert read_document(proof.source_archive)["id"] == 44
    assert claim.effective_at is None and claim.effective_date is None and claim.effective_year is None
    with httpx.Client(transport=httpx.MockTransport(lambda r: pytest.fail("confirmed identity should reuse its archives"))) as client:
        assert not recover_source_project(models.EventDossierClaim.objects.get(pk=selection["anchor_claim_id"]),
                                          selection["finding"], invocation_budget(client))
    assert identity.count() == 1
