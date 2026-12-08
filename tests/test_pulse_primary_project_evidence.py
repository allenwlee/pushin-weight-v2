"""Exact public project changes, documents and host integrations use distinct native identities."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import httpx
import pytest

from core.product_release_project_evidence import github_project

API = "https://api.github.com"
ORIGIN = API + "/repos/old-lab/term/pulls/37"
MOVED = API + "/repositories/781/pulls/37"
PUBLISHED = datetime(2026, 10, 8, tzinfo=UTC)


def repository(name="term", full_name="new-lab/term"):
    return {
        "id": 781,
        "name": name,
        "full_name": full_name,
        "html_url": "https://github.com/" + full_name,
        "owner": {"id": 98, "login": full_name.split("/")[0]},
        "private": False,
        "fork": False,
        "language": "Rust",
        "default_branch": "main",
    }


def pull():
    return {
        "id": 715,
        "number": 37,
        "state": "closed",
        "merged": True,
        "merged_at": "2026-10-07T12:00:00Z",
        "title": "Fix handling for older terminals",
        "html_url": "https://github.com/new-lab/term/pull/37",
        "base": {"repo": repository()},
    }


def source(kind):
    if kind == "pull":
        name, role = "the Terminal project", "change"
        content = "My change was merged into the Terminal project (#37); another is in review (#40)."
        link = "https://github.com/old-lab/term/pull/37"
    elif kind == "repo":
        name, role = "alpine-cli", "project"
        content = "The alpine-cli project is now published, including its setup script."
        link = "https://github.com/new-lab/alpine-cli"
    elif kind == "document":
        name, role = "Scaling a Small System", "publication"
        content = 'A 20-page report describes our work in "Scaling a Small System".'
        link = (
            "https://github.com/new-lab/term/blob/main/docs/Term_Technical_Report.pdf"
        )
    else:
        name, role = "Echo", "access"
        content = "Echo is now on Host Directory. Other models are also listed."
        link = "https://hostdirectory.test/providers/echo"
    return name, role, content + " https://t.co/primary", link


def page(
    site="Host Directory",
    heading="Echo API",
    path="https://hostdirectory.test/providers/echo",
):
    return (
        f'<link rel="canonical" href="{path}"><meta property="og:url" content="{path}">'
        f'<meta property="og:title" content="{heading} | {site}">'
        f'<meta property="og:description" content="Access Echo models through {site} via its API.">'
        f"<h1>{heading}</h1><h2>A featured model</h2>"
    ).encode()


@pytest.mark.parametrize(
    "case",
    [
        "wrong_pr",
        "later_merge",
        "not_merged",
        "wrong_target",
        "other_origin",
        "other_ticket",
    ],
)
def test_github_redirect_and_landed_change_must_agree(case):
    from core.collection_budgets import invocation_budget

    data = pull()
    terminal = MOVED
    if case == "wrong_pr":
        data["number"] = 40
    elif case == "later_merge":
        data["merged_at"] = "2026-10-09T12:00:00Z"
    elif case == "not_merged":
        data["merged"] = False
    elif case == "wrong_target":
        data["base"]["repo"]["id"] = 99
    elif case == "other_origin":
        terminal = MOVED.replace("api.github.com", "example.com")
    elif case == "other_ticket":
        terminal = MOVED.replace("/37", "/40")

    def send(request):
        if str(request.url) == ORIGIN:
            return httpx.Response(301, headers={"location": terminal})
        assert str(request.url) == MOVED
        return httpx.Response(200, json=data)

    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        assert not github_project(
            ("repository", "old-lab/term", "37"),
            SimpleNamespace(created_at=PUBLISHED),
            invocation_budget(client),
        )


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", ["pull", "saved_pull", "repo", "document", "hosted"])
def test_current_publication_writes_the_exact_native_product(
    kind, monkeypatch, settings
):
    from django.utils import timezone

    from core import models
    from core import product_release_project_evidence as project_evidence
    from core.classified_product_releases import read_publication_findings
    from core.collection_budgets import invocation_budget
    from core.product_identity import (
        _resolved_anchor_product,
        resolve_saved_release_finding,
    )
    from core.product_release_project_evidence import VERSION
    from core.release_publisher_recovery import recover_release_publisher
    from core.staff_assets import public_fetch
    from tests import test_pulse_product_handoff_replay as publications

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    models.Brand.objects.get_or_create(
        pk="industry", defaults={"display_name": "Industry"}
    )
    saved_only = kind == "saved_pull"
    if saved_only:
        kind = "pull"
    name, role, excerpt, citation = source(kind)
    extractor = publications.targeted_release_findings

    def classified(**kwargs):
        rows = extractor(**kwargs)
        for row in rows:
            row["reference_evidence"] = [
                {
                    "role": role,
                    "source_excerpt": excerpt,
                    "source_locator": "post",
                    "url": citation,
                }
            ]
        return rows

    monkeypatch.setattr(publications, "targeted_release_findings", classified)
    post = publications.publish(
        {
            "post": {
                "tweet_id": "2120000000000400911",
                "author_id": "3982000199",
                "author_handle": "Reporter",
                "author_name": "Reporter",
                "tweet_url": "https://x.com/Reporter/status/2120000000000400911",
                "created_at": PUBLISHED,
                "text": excerpt,
                "entities": {
                    "urls": [{"url": "https://t.co/primary", "expanded_url": citation}]
                },
            },
            "brand_ids": ["industry"],
            "official_links": [],
            "release_receipt": {
                "release_records": [
                    {
                        "model_name": name,
                        "categories": ["other"],
                        "source_excerpt": excerpt,
                        "novelty": "availability_update",
                        "claim_kind": "availability",
                    }
                ]
            },
        }
    )
    (item,) = read_publication_findings(post.pk)
    assert item["finding"]["reference_evidence"][0]["url"] == citation
    assert (
        resolve_saved_release_finding(claim_id=item["anchor_claim_id"])["product_id"]
        is None
    )
    requests = []

    def send(request):
        url = str(request.url)
        requests.append(url)
        if kind == "pull":
            if url == ORIGIN:
                return httpx.Response(301, headers={"Location": MOVED})
            assert url == MOVED
            return httpx.Response(200, json=pull())
        if kind == "repo":
            assert url == API + "/repos/new-lab/alpine-cli"
            return httpx.Response(
                200, json=repository("alpine-cli", "new-lab/alpine-cli")
            )
        assert kind == "document"
        if url == API + "/repos/new-lab/term":
            return httpx.Response(200, json=repository())
        assert (
            url
            == API
            + "/repos/new-lab/term/contents/docs/Term_Technical_Report.pdf?ref=main"
        )
        sha = "a" * 40
        return httpx.Response(
            200,
            json={
                "type": "file",
                "name": "Term_Technical_Report.pdf",
                "path": "docs/Term_Technical_Report.pdf",
                "sha": sha,
                "size": 15000,
                "html_url": citation,
                "url": url,
                "git_url": API + "/repos/new-lab/term/git/blobs/" + sha,
            },
        )

    def html(url, **limits):
        requests.append(url)
        assert kind == "hosted" and url == citation and limits["max_requests"] == 1
        return page(), url, "text/html"

    monkeypatch.setattr(public_fetch, "fetch_before_deadline", html)
    dossier = models.EventDossier.objects.get(pk=item["dossier_id"])
    with monkeypatch.context() as first_writer, httpx.Client(transport=httpx.MockTransport(send)) as client:
        if saved_only:
            first_writer.setattr(project_evidence, "_record_merged_change", lambda *args: False)
        assert recover_release_publisher(
            dossier, client=client, now=timezone.now(), budget=invocation_budget(client)
        )
    receipt = dossier.sources.get(post=post).claims.get(
        extraction_version=VERSION, reported_product__isnull=False, scope_key__startswith="pulse-primary-project:"
    )
    product = receipt.reported_product
    anchor = models.EventDossierClaim.objects.get(pk=item["anchor_claim_id"])
    assert anchor.reported_product_id is None
    assert _resolved_anchor_product(anchor, dossier) == product.pk
    identity = dossier.sources.get(post=post).claims.get(
        scope_key="pulse-self-identity-v1:" + item["finding"]["finding_key"],
        source_archive_id=anchor.source_archive_id,
    )
    assert identity.reported_product_id == product.pk
    if kind == "hosted":
        assert product.product_key == uuid5(NAMESPACE_URL, citation)
    expected = {
        "pull": "term",
        "repo": "alpine-cli",
        "document": "Term Technical Report",
        "hosted": "Echo API",
    }[kind]
    assert (
        product.product_type.code,
        product.display_name,
        product.brand_id,
        product.publisher_account_id,
    ) == ("other", expected, None, None)
    assert (
        resolve_saved_release_finding(claim_id=item["anchor_claim_id"])["product_id"]
        == product.pk
    )
    assert not models.EventDossierClaim.objects.filter(
        reported_product=product, effective_at__isnull=False
    ).exists()
    assert len(requests) == (2 if kind in {"pull", "document"} else 1)
    assert bytes(receipt.source_archive.body)
    assert not models.SourceSubjectMapping.objects.exists()
    if kind == "pull":
        source_claims = anchor.event_dossier_source.claims
        if saved_only:
            assert not source_claims.filter(scope_key__startswith="project-merged-change:").exists()
            assert project_evidence.recover_source_project(anchor, item["finding"], SimpleNamespace(remaining=0))
        assert not project_evidence.recover_source_project(anchor, item["finding"], SimpleNamespace(remaining=0))
        change = source_claims.get(scope_key__startswith="project-merged-change:")
        assert change.claim_kind_reference.code == "attributed_statement"
        assert (change.assertion_text, change.source_excerpt) == (
            "Pull request #37 merged. Fix handling for older terminals", pull()["title"]
        )
        assert (change.reported_product_id, change.source_archive_id, change.source_locator, change.effective_precision) == (
            product.pk, receipt.source_archive_id, MOVED, "unknown"
        )
        assert product.product_key == uuid5(NAMESPACE_URL, API + "/repositories/781")
        assert (
            dossier.sources.get(post=post)
            .claims.get(scope_key__startswith="project-redirect:")
            .source_locator
            == ORIGIN
        )


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("case", ["known", "cold", "wrong_status", "wrong_text", "featured"])
def test_service_host_requires_its_own_footer_and_exact_native_status(case, settings, monkeypatch):
    from django.utils import timezone

    from core import models
    from core.classified_product_releases import read_publication_findings
    from core.collection_budgets import invocation_budget
    from core.product_identity import _resolved_anchor_product
    from core.release_publisher_recovery import recover_release_publisher
    from core.staff_assets import public_fetch
    from tests import test_pulse_product_handoff_replay as pubs

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    models.Brand.objects.get_or_create(pk="industry", defaults={"display_name":"Industry"})
    name,role,excerpt,url=source("hosted")
    native="3022222301"
    tweet_id="2120000000000400940"
    status=f"https://x.com/HostDirectory/status/{tweet_id}"
    extract=pubs.targeted_release_findings
    def recorded(**kw):
        findings=extract(**kw)
        for finding in findings:
            finding["reference_evidence"]=[{"source_locator":"post","source_excerpt":excerpt,"url":url,"role":role}]
        return findings
    monkeypatch.setattr(pubs,"targeted_release_findings",recorded)
    post=pubs.publish({"post":{"tweet_id":tweet_id,"author_id":native,"author_handle":"HostDirectory","author_name":"Host Directory",
                               "tweet_url":status,"text":excerpt,"created_at":PUBLISHED,
                               "entities":{"urls":[{"url":"https://t.co/primary","expanded_url":url}]}},
                       "brand_ids":["industry"],"official_links":[],"release_receipt":{"release_records":[
                           {"model_name":name,"categories":["other"],"source_excerpt":excerpt,"novelty":"availability_update","claim_kind":"availability"}]}})
    if case != "known":
        models.Post.objects.filter(pk=post.pk).update(author_id=None,native_author_id=None)
        post.refresh_from_db()
        assert post.author_id is None and post.native_author_id is None
    (row,)=read_publication_findings(post.pk)
    anchor=models.EventDossierClaim.objects.get(pk=row["anchor_claim_id"])
    absolute='<a href="https://x.com/HostDirectory">X</a>'
    html=page() + (absolute if case=="featured" else f"<footer>{absolute}</footer>").encode()
    monkeypatch.setattr(public_fetch,"fetch_before_deadline",lambda endpoint,**limits: (html,endpoint,"text/html"))
    calls=[]
    def status_lookup(post,handle,name,budget):
        calls.append((post.pk,handle,name))
        return [{"id":"12" if case=="wrong_status" else tweet_id,"author_id":native,"author_handle":"HostDirectory","tweet_url":status,
                 "text":"A different announcement." if case=="wrong_text" else excerpt,"is_retweet":False}]
    monkeypatch.setattr("core.product_release_host_accounts._read_host_status",status_lookup)
    dossier=anchor.event_dossier_source.event_dossier
    with httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected network"))) as client:
        assert recover_release_publisher(dossier,client=client,budget=invocation_budget(client),now=timezone.now())
    product=models.Product.objects.get(pk=_resolved_anchor_product(anchor,dossier))
    if case in {"known","cold"}:
        assert product.publisher_account.external_identifier == native and product.brand_id is None
        assert set(anchor.event_dossier_source.claims.filter(scope_key__startswith="pulse-project-host:").values_list("source_locator",flat=True))=={url,status}
    else:
        assert product.publisher_account_id is None
    assert len(calls) == int(case in {"cold","wrong_status","wrong_text"})
    post.refresh_from_db()
    if case != "known":
        assert post.native_author_id is None and post.author_id is None
