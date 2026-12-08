import base64
import hashlib

import httpx
import pytest

from core.product_release_document_models import _declaration, _publisher_agrees
from core.product_release_project_evidence import github_document_target

GITHUB = "https://github.com/Paper-lab/Paperforge-Nest3"
REPO = "https://api.github.com/repos/Paper-lab/Paperforge-Nest3"
OWNER = {
    "login": "Paper-lab",
    "id": 832,
    "type": "Organization",
    "html_url": "https://github.com/Paper-lab",
    "url": "https://api.github.com/users/Paper-lab",
}
PDF = "docs/Paperforge_Nest3_Technical_Report.pdf"
SOURCE = GITHUB + "/blob/main/" + PDF
SITE = "https://paperforge.test"
HF = "https://huggingface.co/PaperforgeAI"
PROFILE = f'<a class="leading-snug" href="{SITE}">Website</a><a class="leading-snug" href="{OWNER["html_url"]}">GitHub</a>'.encode()
TEXT = f"""# Paperforge-Nest3

[Paperforge Website]({SITE})

## Introducing Paperforge Nest3.

[Paperforge-Nest3 Technical Report]({PDF})

We present Paperforge-Nest3, an open-weight language model with a small footprint.

We will release the weights soon.
"""


def native_file(path, data):
    sha = hashlib.sha1(
        f"blob {len(data)}\0".encode() + data, usedforsecurity=False
    ).hexdigest()
    return {
        "name": path.rsplit("/", 1)[-1],
        "type": "file",
        "path": path,
        "size": len(data),
        "sha": sha,
        "git_url": REPO + "/git/blobs/" + sha,
        "url": REPO + "/contents/" + path + "?ref=main",
        "html_url": GITHUB + "/blob/main/" + path,
        "encoding": "base64",
        "content": base64.b64encode(data).decode(),
    }


@pytest.mark.parametrize(
    "defect", ["other_pdf", "future", "sibling", "bad_blob", "copycat", "benchmark"]
)
def test_only_the_named_publisher_model_and_actual_cited_pdf_qualify(defect):
    readme = TEXT
    if defect == "other_pdf":
        readme = readme.replace(PDF, "docs/older.pdf")
    if defect == "future":
        readme = readme.replace("We present", "We will present")
    if defect == "benchmark":
        readme = readme.replace(
            "an open-weight language model", "a benchmark for a language model"
        )
    if defect == "sibling":
        readme = readme.replace(
            "We present Paperforge-Nest3,", "We present Paperforge-Nest3-Pro,"
        )
    native = native_file("README.md", readme.encode())
    if defect == "bad_blob":
        native["sha"] = "0" * 40
    declaration = _declaration(native, "Paper-lab/Paperforge-Nest3", "main", PDF)
    if defect == "copycat":
        agreed = _publisher_agrees(
            PROFILE.replace(b"/Paper-lab", b"/Another-lab"),
            OWNER,
            {**OWNER, "blog": SITE},
            declaration.websites,
        )
        assert not agreed
    else:
        assert declaration is None
    assert not github_document_target(SOURCE.replace("/docs/", "/../docs/"))
    assert not github_document_target(
        SOURCE.replace("github.com/", "github.com.example/")
    )


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("earlier_version", [False, True])
def test_paper_and_model_are_distinct_and_same_model_reports_reenter_normal_identity(
    settings, monkeypatch, earlier_version
):
    from django.utils import timezone

    from core import models
    from core.classified_product_releases import read_publication_findings
    from core.collection_budgets import invocation_budget
    from core.product_identity import (
        _resolved_anchor_product,
        resolve_saved_release_finding,
    )
    from core.product_release_detection_queue import drain_posts
    from core.product_release_document_models import PENDING_WEIGHTS, VERSION
    from core.publisher_accounts import register_publisher
    from core.release_chart_handoff import resolve_catalog_release
    from core.release_provider_identity import reported_product_repo
    from core.release_publisher_recovery import recover_release_publisher
    from core.staff_assets import public_fetch
    from tests.test_pulse_product_handoff_replay import publish

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = False
    settings.PULSE_PRODUCT_PROCESSOR_ENABLED = False
    for code, label in [("paperforge", "Paperforge"), ("industry", "Industry")]:
        models.Brand.objects.get_or_create(pk=code, defaults={"display_name": label})
    models.DataSource.objects.get_or_create(
        pk="hf", defaults={"name": "Hub", "source_type": "model_adoption"}
    )
    models.DataSource.objects.get_or_create(
        pk="github", defaults={"name": "GitHub", "source_type": "model_adoption"}
    )
    company, _ = models.Company.objects.get_or_create(pk="paperforge")
    models.BrandCompany.objects.create(brand_id="paperforge", company=company)
    link, _ = register_publisher(
        source="hf", identifier="PaperforgeAI", company=company, confirmed=True
    )
    models.BrandAccount.objects.create(
        brand_id="paperforge", account=link.account, role_id="official"
    )

    def selected(n, name, content, *, paper=False):
        key = str(2120000000000400900 + n)
        post = publish(
            {
                "post": {
                    "tweet_id": key,
                    "author_id": "3982000199",
                    "author_handle": "Reporter",
                    "author_name": "Reporter",
                    "tweet_url": "https://x.com/Reporter/status/" + key,
                    "created_at": timezone.now(),
                    "text": content,
                    "entities": {
                        "urls": [{"url": "https://t.co/paper", "expanded_url": SOURCE}]
                        if paper
                        else []
                    },
                },
                "brand_ids": ["industry"],
                "official_links": [],
                "release_receipt": {
                    "release_records": [
                        {
                            "model_name": name,
                            "categories": ["other" if paper else "model-llm"],
                            "source_excerpt": content,
                            "novelty": "new_release",
                            "claim_kind": "release_report",
                        }
                    ]
                },
            }
        )
        (entry,) = read_publication_findings(post.pk)
        return post, models.EventDossierClaim.objects.get(pk=entry["anchor_claim_id"])

    report, r1 = selected(
        1, "paperforge nest3", "The paperforge nest3 model is available."
    )
    alias, r2 = selected(2, "Nest3", "The new Paperforge Nest3 model is here.")
    wrong, r3 = selected(3, "Nest3", "A different lab has launched Nest3.")
    _, doc = selected(
        4,
        "Scaling a Small System",
        'Our new report is called "Scaling a Small System". https://t.co/paper',
        paper=True,
    )
    assert all(
        not _resolved_anchor_product(x, x.event_dossier_source.event_dossier)
        for x in (r1, r2, r3, doc)
    )
    originals = {r.pk: str(r.source_archive_id) for r in [r1, r2, r3, doc]}
    req = []

    def send(request):
        url = str(request.url)
        req.append(url)
        data = {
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
                PDF, b"published document"
            ),
            REPO + "/contents/README.md?ref=main": native_file(
                "README.md", TEXT.encode()
            ),
        }
        return httpx.Response(200, json=data[url])

    def webpage(url, **limits):
        req.append(url)
        assert url == HF and limits["max_requests"] == 1
        return PROFILE, HF, "text/html"

    monkeypatch.setattr(public_fetch, "fetch_before_deadline", webpage)
    dossier = doc.event_dossier_source.event_dossier
    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        with monkeypatch.context() as old_writer:
            if earlier_version:
                old_writer.setattr(
                    "core.product_release_document_models._record_documented_model",
                    lambda *_: False,
                )
            for limit in (2, 2, 1):
                assert recover_release_publisher(
                    dossier,
                    client=client,
                    budget=invocation_budget(client, requests=limit),
                    now=timezone.now(),
                )
        if earlier_version:
            assert (
                not dossier.sources.get()
                .claims.filter(reported_relationship_type__code="documents")
                .exists()
            )
            assert recover_release_publisher(
                dossier,
                client=client,
                budget=invocation_budget(client, requests=1),
                now=timezone.now(),
            )
    assert len(req) == len(set(req)) == 5
    assert set(
        models.ProductReleaseDetectionState.objects.filter(
            post_id__in=[report.pk, alias.pk]
        ).values_list("post_id", flat=True)
    ) == {report.pk, alias.pk}
    # Only normal detection/identity readers and a new invocation's frozen outbox are used.
    results = drain_posts(
        post_ids=[report.pk, alias.pk, wrong.pk], classified_only=True
    )
    assert results["failed"] == 0, results
    ids = [
        _resolved_anchor_product(x, x.event_dossier_source.event_dossier)
        for x in (r1, r2, r3, doc)
    ]
    assert (
        ids[0] and ids[0] == ids[1] and ids[2] is None and ids[3] and ids[3] != ids[0]
    )
    model = models.Product.objects.get(pk=ids[0])
    doc_product = models.Product.objects.get(pk=ids[3])
    assert (
        model.brand_id,
        model.display_name,
        model.repo_id,
        model.product_type.code,
    ) == ("paperforge", "Paperforge Nest3", None, "model-llm")
    assert (
        doc_product.brand_id,
        doc_product.product_type.code,
        doc_product.publisher_account.external_identifier,
    ) == ("paperforge", "other", "832")
    proof = dossier.sources.get().claims.get(
        extraction_version=VERSION, scope_key__startswith="pulse-publisher-model-name:"
    )
    assert (
        proof.source_locator == REPO + "/contents/README.md?ref=main"
        and "We present" in proof.source_excerpt
    )
    assert models.EventDossierClaim.objects.filter(
        reported_product=model, scope_key__startswith=PENDING_WEIGHTS
    ).exists()
    relationship = dossier.sources.get().claims.get(
        reported_relationship_type__code="documents"
    )
    assert (relationship.reported_product_id, relationship.related_offering_name) == (
        doc_product.pk,
        "Paperforge Nest3",
    )
    assert (
        relationship.source_archive_id == proof.source_archive_id
        and relationship.source_excerpt in TEXT
    )
    assert not reported_product_repo(
        resolve_catalog_release(r1.event_dossier_source.event_dossier_id),
        model,
        "hf",
        allow_owned_coordinate=True,
    )
    assert not models.SourceSubjectMapping.objects.filter(source_id="hf").exists()
    assert resolve_saved_release_finding(claim_id=r2.pk)["product_id"] == model.pk
    for x in (r1, r2, r3, doc):
        x.refresh_from_db()
        assert (
            x.reported_product_id is None
            and str(x.source_archive_id) == originals[x.pk]
        )
