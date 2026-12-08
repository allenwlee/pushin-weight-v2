import json
from unittest.mock import patch

import httpx
import pytest
from django.utils import timezone

from core import models
from core.classified_product_releases import read_publication_findings
from core.collection_budgets import invocation_budget
from core.product_release_findings import source_reference_links
from core.product_release_project_evidence import (
    _source_artifact,
    recover_source_project,
)
from core.product_release_publisher_services import (
    readme_service_links,
    reporting_citation,
)
from core.publisher_accounts import register_publisher
from core.release_publisher_recovery import recover_release_publisher
from tests.test_pulse_document_model_identity import (
    HF,
    OWNER,
    PDF,
    PROFILE,
    REPO,
    SITE,
    SOURCE,
    TEXT,
    native_file,
)
from tests.test_pulse_product_handoff_replay import publish

SERVICE = "Paperforge Code"
ENTRY = "https://agent.paperforge.test/"
DOCS = "https://paperforge-docs.test/docs/off-peak"
LABEL = f'<a href="{ENTRY}"><img src="button.svg" alt="{SERVICE}"></a>'
README = (
    TEXT + "\n" + LABEL + "\n"
    "[Paperforge Third](https://foreign.test/)\n"
    "[Paperforge Plus](https://agent.paperforge.test/plans)\n"
)
HTML = (
    '<link rel="canonical" href="'
    + ENTRY
    + '"><meta property="og:url" content="'
    + ENTRY
    + '">'
    '<meta property="og:site_name" content="Paperforge Code">'
    '<meta property="og:description" content="Paperforge Code offers a coding service.">'
    '<script type="application/ld+json">'
    + json.dumps({"@type": "WebSite", "name": SERVICE, "url": ENTRY})
    + "</script>"
).encode()


def publish_reports(number, names, content, target, *, brand="paperforge"):
    key = str(2120000000000650120 + number)
    post = publish(
        {
            "post": {
                "tweet_id": key,
                "author_id": "3951102960",
                "author_handle": "Reporter",
                "tweet_url": "https://x.com/Reporter/status/" + key,
                "created_at": timezone.now(),
                "text": content,
                "entities": {
                    "urls": [{"url": "https://t.co/native", "expanded_url": target}]
                },
            },
            "brand_ids": [brand],
            "official_links": [],
            "release_receipt": {
                "release_records": [
                    {
                        "model_name": name,
                        "categories": ["other"],
                        "source_excerpt": content,
                        "novelty": "new_release",
                        "claim_kind": "release_report",
                    }
                    for name in names
                ]
            },
        }
    )
    entries = {
        v["finding"]["observed_name"]: (
            models.EventDossierClaim.objects.get(pk=v["anchor_claim_id"]),
            v["finding"],
        )
        for v in read_publication_findings(post.pk)
    }
    return post, entries


def test_publisher_link_requires_a_valid_blob_and_root_url():
    native = native_file("README.md", README.encode())
    locator = REPO + "/contents/README.md?ref=main"
    assert (SERVICE, ENTRY) in readme_service_links(native, locator)
    assert not any(
        label == "Paperforge Plus" for label, _ in readme_service_links(native, locator)
    )
    assert not readme_service_links({**native, "sha": "0" * 40}, locator)


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_service_joins_a_later_independent_publication_and_retains_reported_document(
    settings, monkeypatch
):
    from core.staff_assets import public_fetch

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    settings.PULSE_PRODUCT_PROCESSOR_ENABLED = False
    for key in ("paperforge", "sibling"):
        models.Brand.objects.get_or_create(
            pk=key, defaults={"display_name": key.capitalize()}
        )
    for code in ("github", "hf"):
        models.DataSource.objects.get_or_create(
            pk=code, defaults={"name": code, "source_type": "model_adoption"}
        )
    company, _ = models.Company.objects.get_or_create(pk="paperforge")
    models.BrandCompany.objects.create(brand_id="paperforge", company=company)
    publisher, _ = register_publisher(
        source="hf", identifier="PaperforgeAI", company=company, confirmed=True
    )
    models.BrandAccount.objects.create(
        brand_id="paperforge", account=publisher.account, role_id="official"
    )

    names = [SERVICE, "Paperforge Plus", "Paperforge Third"]
    content = (
        ", ".join(names)
        + " announced a special offer.\nOfficial documentation: https://t.co/native"
    )
    post, entries = publish_reports(1, names, content, DOCS)
    colliding, wrong = publish_reports(2, [SERVICE], content, DOCS, brand="sibling")
    assert all(not _source_artifact(post, finding) for _, finding in entries.values())
    assert reporting_citation(
        post, entries[SERVICE][1], source_reference_links(post.text, post.entities)
    ) == (DOCS, "Official documentation: https://t.co/native")
    _, paper = publish_reports(
        3,
        ["The Paper Report"],
        'Our new report is called "The Paper Report". https://t.co/native',
        SOURCE,
    )
    doc, _ = paper["The Paper Report"]
    resources = {
        REPO: {
            "id": 442,
            "name": "Paperforge-Nest3",
            "full_name": "Paper-lab/Paperforge-Nest3",
            "owner": OWNER,
            "private": False,
            "fork": False,
            "default_branch": "main",
        },
        OWNER["url"]: {**OWNER, "blog": SITE},
        REPO + "/contents/" + PDF + "?ref=main": native_file(
            PDF, b"separate published paper"
        ),
        REPO + "/contents/README.md?ref=main": native_file(
            "README.md", README.encode()
        ),
    }
    web, native, landing = [], [], [HTML]

    def get(request):
        url = str(request.url)
        native.append(url)
        return httpx.Response(200, json=resources[url])

    def webpage(url, **limits):
        assert limits["max_requests"] == 1
        web.append(url)
        return ({HF: PROFILE, ENTRY: landing[0]}[url], url, "text/html")

    monkeypatch.setattr(public_fetch, "fetch_before_deadline", webpage)
    with httpx.Client(transport=httpx.MockTransport(get)) as client:
        with patch(
            "core.product_release_acquisition.dispatch_due_recovery"
        ) as dispatch:
            for limit in (2, 2, 1):
                assert recover_release_publisher(
                    doc.event_dossier_source.event_dossier,
                    client=client,
                    now=timezone.now(),
                    budget=invocation_budget(client, requests=limit),
                )
        subject = entries[SERVICE][0]
        eligible = {str(subject.event_dossier_source.event_dossier_id)}
        assert any(
            set(call.kwargs.get("dossier_ids", [])) == eligible
            for call in dispatch.call_args_list
        )
        assert web == [HF] and set(native) == set(resources)
        selected = _source_artifact(post, entries[SERVICE][1])
        assert selected[:2] == ("publisher_service", ENTRY)
        assert all(not _source_artifact(post, entries[label][1]) for label in names[1:])
        assert not _source_artifact(colliding, wrong[SERVICE][1])
        landing[0] = HTML.replace(b"Paperforge Code", b"Paperforge sibling")
        assert not recover_source_project(
            subject, entries[SERVICE][1], invocation_budget(client, requests=1)
        )
        landing[0] = HTML
        assert recover_source_project(
            subject, entries[SERVICE][1], invocation_budget(client, requests=1)
        )
        assert not recover_source_project(
            subject, entries[SERVICE][1], invocation_budget(client, requests=1)
        )

    assert web == [HF, ENTRY, ENTRY]
    claims = subject.event_dossier_source.claims
    identity = claims.get(scope_key__startswith="pulse-primary-project:")
    assert (
        identity.reported_product.display_name == SERVICE
        and identity.reported_product.brand_id == "paperforge"
    )
    assert identity.reported_product.product_type.code == "other"
    assert (
        identity.source_locator == ENTRY and bytes(identity.source_archive.body) == HTML
    )
    assert (
        identity.reported_brand_id == "paperforge"
        and identity.reported_product.publisher_account_id is None
    )
    reported = claims.get(scope_key__startswith="service-reported-document:")
    assert reported.assertion_text == "Reporting source cites documentation at " + DOCS
    assert (
        reported.source_locator == post.tweet_url
        and reported.source_archive_id == subject.source_archive_id
    )
    certificate = claims.get(scope_key__startswith="service-publisher-link:")
    assert (
        certificate.source_locator == REPO + "/contents/README.md?ref=main"
        and certificate.source_excerpt == SERVICE
    )
    assert not claims.filter(reported_relationship_type__isnull=False).exists()
    document = doc.event_dossier_source.claims.get(
        scope_key__startswith="pulse-primary-project:"
    ).reported_product
    assert (
        document.pk != identity.reported_product_id
        and document.publisher_account.external_identifier == str(OWNER["id"])
    )
    assert "Technical Report" in document.display_name
