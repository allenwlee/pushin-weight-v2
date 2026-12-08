from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid5

import httpx
import pytest

from core.linked_release_reports import linked_publication_packet
from core.product_release_preprint_projects import AuthorMetadata

PAPER = "https://arxiv.org/abs/2610.12345"
REPO = "https://github.com/example/Falcon-tiles"
NATIVE = "https://api.github.com/repos/example/Falcon-tiles"
SOURCE = "We describe the Falcon kernel for vector tiling on Volt chips in arXiv:2610.12345. We released the code."
ARTICLE = f"""<link rel="canonical" href="{PAPER}"><meta property="og:url" content="{PAPER}v2">
<meta name="citation_arxiv_id" content="2610.12345"><meta name="citation_author" content="Example, Author">
<meta name="citation_title" content="Vector tiling for Falcon on Volt chips"><meta name="citation_abstract" content="This kernel provides a software implementation of tiled Falcon, with fast Volt support.">
<td class="comments mathjax">Revised results. Code: <a href="{REPO}">this URL</a></td>
<div class="submission-history"><strong>[v2]</strong> Sat, 3 Oct 2026 12:00:00 UTC</div>"""


@pytest.mark.parametrize(
    "change", ["paper_only", "other_source", "model", "multiple", "ambiguous"]
)
def test_citation_alone_cannot_nominate_software(change):
    from x_monitor.compressed_classifier import RELEASE_LIMITS

    text = SOURCE
    subject = {
        "source_item": "post",
        "category": "other",
        "subjects": ["Falcon kernel"],
    }
    if change == "paper_only":
        text = text.replace("We released the code.", "The paper was published.")
    elif change == "other_source":
        subject["source_item"] = "context_0"
    elif change == "model":
        subject["category"] = "model-llm"
    elif change == "multiple":
        text += " Another preprint arXiv:2610.12346."
    else:
        text += " A second Falcon kernel was compared."
    assert not linked_publication_packet(
        text, {}, [], RELEASE_LIMITS, ["source_code"], {"findings": [subject]}
    )


@pytest.mark.parametrize(
    "bad", ["reference", "related", "other_id", "competing_links", "spoof", "late"]
)
def test_only_the_author_declared_project_matches_the_printed_identifier(bad):
    html = ARTICLE
    if bad == "reference":
        html = html.replace('class="comments mathjax"', 'class="related-works"')
    elif bad == "related":
        html = html.replace("Code: ", "Comparison code: ")
    elif bad == "other_id":
        html = html.replace('content="2610.12345"', 'content="2610.12341"')
    elif bad == "competing_links":
        html = html.replace(
            "</td>", '. Code: <a href="https://github.com/example/Sibling">B</a></td>'
        )
    elif bad == "late":
        html = html.replace("3 Oct 2026", "3 Oct 2027")
    else:
        html = html.replace("github.com/", "github.com.example/")
    paper = AuthorMetadata()
    paper.feed(html)
    assert not paper.project("2610.12345", datetime(2026, 12, 3, tzinfo=UTC))


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("matches_host", [True, False])
def test_native_authors_code_becomes_software_for_the_current_selected_finding(
    settings, monkeypatch, matches_host
):
    from django.utils import timezone

    from core import models
    from core.classified_product_releases import read_publication_findings
    from core.collection_budgets import invocation_budget
    from core.product_identity import _resolved_anchor_product
    from core.product_release_project_evidence import VERSION
    from core.release_publisher_recovery import recover_release_publisher
    from core.staff_assets import public_fetch
    from tests.test_pulse_product_handoff_replay import publish
    from x_monitor.compressed_classifier import RELEASE_LIMITS

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    models.Brand.objects.get_or_create(
        pk="industry", defaults={"display_name": "Industry"}
    )
    text = SOURCE.replace("We released the code.", "We released the code with a Vector plugin.")
    proposals = {
        "findings": [
            {"source_item": "post", "subjects": ["Falcon kernel", "Vector plugin"], "category": "other"}
        ]
    }
    packet = linked_publication_packet(
        text, {}, [], RELEASE_LIMITS, ["source_code"], proposals
    )
    (nominal,) = packet["findings"]
    assert nominal["observed_name"] == "Falcon kernel" and all(
        s["source_excerpt"] in text for s in nominal["assertions"]
    )
    assert not nominal.get("reference_evidence")
    post = publish(
        {
            "post": {
                "tweet_id": "2120000000000400933",
                "author_id": "3020200285",
                "author_handle": "Reporter",
                "author_name": "Reporter",
                "tweet_url": "https://x.com/Reporter/status/2120000000000400933",
                "created_at": timezone.now(),
                "text": text,
                "entities": {},
            },
            "brand_ids": ["industry"],
            "official_links": [],
            "release_receipt": {
                "release_records": [
                    {
                        "model_name": nominal["observed_name"],
                        "categories": ["other"],
                        "source_excerpt": text,
                        "novelty": "new_release",
                        "claim_kind": "release_report",
                    },
                ]
            },
        }
    )
    (item,) = read_publication_findings(post.pk)
    anchor = models.EventDossierClaim.objects.get(pk=item["anchor_claim_id"])
    dossier = anchor.event_dossier_source.event_dossier
    assert _resolved_anchor_product(anchor, dossier) is None
    calls = []

    def page(url, **limits):
        assert url == PAPER and limits["max_requests"] == 1
        calls.append(url)
        return ARTICLE.encode(), url, "text/html"

    def native(request):
        assert str(request.url) == NATIVE
        calls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "id": 725,
                "name": "Falcon-tiles",
                "full_name": "example/Falcon-tiles",
                "html_url": REPO,
                "owner": {"id": 288, "login": "example"},
                "private": False,
                "fork": False,
                "language": "Python",
                "description": ("Vector" if matches_host else "Other") + " plugin: Falcon kernel for vector tiling on Volt chips.",
                "created_at": "2026-09-01T12:00:00Z",
            },
        )

    monkeypatch.setattr(public_fetch, "fetch_before_deadline", page)
    with httpx.Client(transport=httpx.MockTransport(native)) as client:
        assert recover_release_publisher(
            dossier,
            client=client,
            budget=invocation_budget(client, requests=2),
            now=timezone.now(),
        )
    product = models.Product.objects.get(pk=_resolved_anchor_product(anchor, dossier))
    assert (
        product.product_key,
        product.display_name,
        product.product_type.code,
        product.brand_id,
    ) == (
        uuid5(NAMESPACE_URL, "https://api.github.com/repositories/725"),
        "Falcon-tiles",
        "other",
        None,
    )
    native_claim = anchor.event_dossier_source.claims.get(
        extraction_version=VERSION, scope_key__startswith="project-publication:"
    )
    assert (
        native_claim.reported_product_id == product.pk
        and native_claim.source_locator == PAPER
    )
    assert (
        native_claim.source_excerpt == REPO
        and bytes(native_claim.source_archive.body) == ARTICLE.encode()
    )
    assert calls == [PAPER, NATIVE]
    relations = anchor.event_dossier_source.claims.filter(reported_relationship_type__code="integrates_with")
    if matches_host:
        edge = relations.get()
        assert (edge.related_offering_name, edge.reported_product_id, edge.source_locator) == ("Vector", product.pk, NATIVE)
        assert edge.source_excerpt.startswith("Vector plugin:")
    else:
        assert not relations.exists()


def test_two_separately_described_implementations_remain_ambiguous():
    from x_monitor.compressed_classifier import RELEASE_LIMITS

    text = SOURCE + " A Finch plugin also implements vector tiling."
    proposals = {"findings": [{"category": "other", "subjects": ["Falcon kernel", "Finch plugin"]}]}
    assert not linked_publication_packet(text, {}, [], RELEASE_LIMITS, ["source_code"], proposals)
