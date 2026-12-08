"""Smart-Matcher first build: identify from our own records, triage gaps, schedule one re-check."""

from datetime import date, timedelta

import pytest
from django.utils import timezone

from core.models import Brand, CollectionJob, EventDossier, EventDossierClaim, Post, Product, ProductReleaseDetail
from core.smart_matcher import (
    IDENTITY_SCOPE, SEARCH_JOB_PREFIX, TRIAGE_SCOPE, RECHECK_DELAY, identify_product, is_bare_token, triage,
)

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]


def saved_finding(tweet_id, name, *, brand=None, category="model-llm", author_id=None, created_at=None,
                  text=None, key=None, assertions=None):
    """A saved Pulse finding with no PostBrandProduct edge: only Smart-Matcher can link it."""
    from core.product_release_dossiers import persist_classified_release_findings
    from tests.test_pulse_finding_persistence import finding

    post = Post.objects.create(tweet_id=tweet_id, text=text or f"Released {name}")
    if created_at is not None:
        Post.objects.filter(pk=post.pk).update(created_at=created_at)
    import hashlib

    item = finding(name, key or hashlib.sha256(tweet_id.encode()).hexdigest())
    item["category"] = category
    item["brand_id"] = brand.pk if brand is not None else None
    for assertion in item["assertions"]:
        assertion["assertion_text"] = assertion["source_excerpt"] = f"Released {name}"
    if assertions is not None:
        item["assertions"] = assertions
    result = persist_classified_release_findings(
        source={"kind": "post", "id": post.pk}, revision_id="b" * 64,
        content_fingerprint="c" * 64, extraction_version="test", findings=[item],
    )
    row = result["findings"][0]
    return post, EventDossier.objects.get(pk=row["dossier_id"]), row["anchor_claim_id"]


def test_bare_tokens_are_recognised():
    assert all(is_bare_token(t) for t in ("M4", "H3", "V4.1", "R1", "GPT"))
    assert not any(is_bare_token(t) for t in ("Crashtral", "GLM-5.4", "MiniMax M4", "Model A"))


def test_brand_attributed_report_links_to_the_publishers_confirmed_name():
    """A confirmed Product name under the finding's verified brand identifies the offering (R4/R5)."""
    from core.product_identity import resolve_saved_release_finding

    brand = Brand.objects.create(nickname="mistral-sm", display_name_en="Mistral")
    product = Product.objects.create(display_name="Crashtral", brand=brand)
    _, pending, pending_anchor = saved_finding("sm-third-party", "Crashtral")
    assert resolve_saved_release_finding(claim_id=pending_anchor)["product_id"] is None, "a name alone is a lead, not a link"
    post, event, anchor_id = saved_finding("sm-brand-report", "Crashtral", brand=brand)
    outcome = resolve_saved_release_finding(claim_id=anchor_id)
    assert outcome["status"] == "matched" and outcome["product_id"] == product.pk
    identity = EventDossierClaim.objects.get(scope_key__startswith=IDENTITY_SCOPE, event_dossier_source__event_dossier=event)
    assert identity.reported_product_id == product.pk and "Smart-Matcher" in identity.assertion_text
    event.refresh_from_db()
    assert ProductReleaseDetail.objects.get(review=event.current_review).product_id == product.product_key
    assert Product.objects.count() == 1, "identify never creates a Product"


def test_bare_token_qualified_with_the_verified_brand():
    from core.product_identity import resolve_saved_release_finding

    brand = Brand.objects.create(nickname="minimax-sm", display_name_en="MiniMax")
    product = Product.objects.create(display_name="MiniMax M4", brand=brand)
    _, event, anchor_id = saved_finding("sm-bare-brand", "M4", brand=brand)
    outcome = resolve_saved_release_finding(claim_id=anchor_id)
    assert outcome["product_id"] == product.pk
    event.refresh_from_db()
    assert ProductReleaseDetail.objects.get(review=event.current_review).product_id == product.product_key


def test_bare_token_without_a_brand_stays_pending():

    brand = Brand.objects.create(nickname="minimax-sm2", display_name_en="MiniMax")
    Product.objects.create(display_name="MiniMax M4", brand=brand)
    _, event, anchor_id = saved_finding("sm-bare-nobrand", "M4")
    outcome = resolve_and_follow_up(anchor_id)
    assert outcome["product_id"] is None
    found = identify_product("M4", finding={"observed_name": "M4", "category": "model-llm"})
    assert found.status == "pending" and found.names[0].grade == "observed"
    anchor = EventDossierClaim.objects.get(pk=anchor_id)
    assert triage(event, anchor, {"observed_name": "M4", "category": "model-llm"}, None)["product_link"][0] == "blocked"
    assert not EventDossierClaim.objects.filter(scope_key__startswith=TRIAGE_SCOPE, event_dossier_source__event_dossier=event).exists(), \
        "an unresolved mention writes no decision claims"


def test_description_links_to_the_named_sibling_on_the_same_brand():
    """AE5: the description arrives first; the named sibling explains it later."""

    brand = Brand.objects.create(nickname="mistral-ae5", display_name_en="Mistral")
    now = timezone.now()
    _, described, described_anchor = saved_finding(
        "ae5-description", "new AI model for car crash simulation", brand=brand, created_at=now - timedelta(minutes=2),
        text="Mistral unveils new AI model for car crash simulation",
    )
    first = resolve_and_follow_up(described_anchor)
    assert first["product_id"] is None and Product.objects.count() == 0, "a description never creates a Product"

    product = Product.objects.create(display_name="Crashtral", brand=brand)
    from core.models import PostBrandProduct
    post, named, named_anchor = saved_finding("ae5-named", "Crashtral", brand=brand, created_at=now)
    PostBrandProduct.objects.create(post=post, brand=brand, product=product, observed_name="Crashtral",
                                    source_evidence={"source": "reviewed"}, verification_policy_version="test")
    assert resolve_and_follow_up(named_anchor)["product_id"] == product.pk

    described.refresh_from_db()
    detail = ProductReleaseDetail.objects.get(review=described.current_review)
    assert detail.product_id == product.product_key, "the earlier description now carries the sibling's Product"
    assert EventDossierClaim.objects.filter(
        scope_key__startswith=IDENTITY_SCOPE, event_dossier_source__event_dossier=described, reported_product_id=product.pk,
    ).exists()


def resolve_and_follow_up(anchor_id):
    """What the detection drain does for one saved finding."""
    from core.product_identity import resolve_saved_release_finding
    from core.smart_matcher import follow_up_saved_finding

    outcome = resolve_saved_release_finding(claim_id=anchor_id)
    follow_up_saved_finding(anchor_id, outcome.get("product_id"))
    return outcome


def test_identity_itself_registers_no_collection_work():
    from core.product_identity import resolve_saved_release_finding

    brand = Brand.objects.create(nickname="minimax-ident", display_name_en="MiniMax")
    Product.objects.create(display_name="MiniMax-M3", brand=brand, repo_id="MiniMaxAI/MiniMax-M3")
    Product.objects.create(display_name="MiniMax M4", brand=brand)
    _, event, anchor_id = saved_finding("ident-only", "M4", brand=brand)
    before = CollectionJob.objects.count()
    resolve_saved_release_finding(claim_id=anchor_id)
    assert CollectionJob.objects.count() == before
    assert not EventDossierClaim.objects.filter(scope_key__startswith=TRIAGE_SCOPE, event_dossier_source__event_dossier=event).exists()


def test_expected_open_weights_schedule_one_delayed_recheck():
    """R11 / rows 69-71: a model with brand repository history and no repository gets a linked job."""
    from core.models import EventDossierClaimCollectionJob

    brand = Brand.objects.create(nickname="minimax-r11", display_name_en="MiniMax")
    Product.objects.create(display_name="MiniMax-M3", brand=brand, repo_id="MiniMaxAI/MiniMax-M3")
    product = Product.objects.create(display_name="MiniMax M4", brand=brand)
    _, event, anchor_id = saved_finding("r11-m4", "M4", brand=brand)
    before = timezone.now()
    resolve_and_follow_up(anchor_id)
    link = EventDossierClaimCollectionJob.objects.get(claim_id=anchor_id)
    job = link.job if hasattr(link, "job") else CollectionJob.objects.get(pk=link.job_id)
    assert job.job_key.startswith(SEARCH_JOB_PREFIX) and job.source_id == "hf" and job.state == "ready"
    assert job.targets.get().native_identifier == "MiniMax M4"
    assert job.next_retry_at is not None and job.next_retry_at > before + RECHECK_DELAY - timedelta(minutes=5)
    gap = EventDossierClaim.objects.get(scope_key__startswith=TRIAGE_SCOPE, scope_key__endswith=":follow_up_job",
                                        event_dossier_source__event_dossier=event)
    assert gap.effective_precision == "day" and gap.effective_date == job.next_retry_at.date()
    # Replaying the same evidence reuses the job and adds no second link or decision.
    resolve_and_follow_up(anchor_id)
    assert EventDossierClaimCollectionJob.objects.filter(claim_id=anchor_id).count() == 1
    assert EventDossierClaim.objects.filter(scope_key__startswith=TRIAGE_SCOPE, event_dossier_source__event_dossier=event).count() == 1


def test_stated_weights_month_sets_the_recheck_date():
    from core.models import EventDossierClaimCollectionJob

    brand = Brand.objects.create(nickname="mistral-r11", display_name_en="Mistral")
    Product.objects.create(display_name="Crashtral", brand=brand)
    stated = [{
        "claim_kind": "announcement", "assertion_text": "Weights will be released in January 2099.",
        "source_excerpt": "Weights will be released in January 2099.", "source_locator": None,
        "access_channel": "weights", "effective_precision": "month", "event_timezone": None,
        "effective_at": None, "effective_date": None, "effective_year": 2099, "effective_month": 1,
        "not_before": None, "not_after": None,
    }]
    _, event, anchor_id = saved_finding("r11-crashtral", "Crashtral", brand=brand, assertions=stated)
    resolve_and_follow_up(anchor_id)
    job = CollectionJob.objects.get(pk=EventDossierClaimCollectionJob.objects.get(claim_id=anchor_id).job_id)
    assert job.next_retry_at.date() == timezone.now().date() + RECHECK_DELAY, "the stated date is later than the delay"


def test_closed_models_and_non_models_get_no_recheck():
    from core.models import EventDossierClaimCollectionJob

    brand = Brand.objects.create(nickname="openai-r7", display_name_en="OpenAI")
    Product.objects.create(display_name="GPT-9", brand=brand)
    _, event, anchor_id = saved_finding("r7-closed", "GPT-9", brand=brand, text="GPT-9 is closed-source", assertions=[{
        "claim_kind": "announcement", "assertion_text": "GPT-9 is closed-source", "source_excerpt": "GPT-9 is closed-source",
        "source_locator": None, "access_channel": None, "effective_precision": "unknown", "event_timezone": None,
        "effective_at": None, "effective_date": None, "effective_year": None, "effective_month": None,
        "not_before": None, "not_after": None,
    }])
    resolve_and_follow_up(anchor_id)
    assert not EventDossierClaimCollectionJob.objects.filter(claim_id=anchor_id).exists()
    closed = {"observed_name": "GPT-9", "category": "model-llm", "brand_id": brand.pk,
              "assertions": [{"source_excerpt": "GPT-9 is closed-source"}]}
    assert triage(event, EventDossierClaim.objects.get(pk=anchor_id), closed, None)["repository"][0] == "not_applicable"
    assert not EventDossierClaim.objects.filter(scope_key__startswith=TRIAGE_SCOPE, event_dossier_source__event_dossier=event).exists()

    plan_brand = Brand.objects.create(nickname="kimi-r7", display_name_en="Kimi")
    _, other, other_anchor = saved_finding("r7-plan", "Kimi Go", brand=plan_brand, category="other")
    resolve_and_follow_up(other_anchor)
    assert not EventDossierClaimCollectionJob.objects.filter(claim_id=other_anchor).exists()
    finding = {"observed_name": "Kimi Go", "category": "other", "brand_id": plan_brand.pk}
    assert triage(other, EventDossierClaim.objects.get(pk=other_anchor), finding, None)["repository"][0] == "not_applicable"


def test_a_source_that_names_a_repository_gets_no_name_search():
    """R8: the exact-repository path owns a post that links a repository, even a variant one."""
    from core.models import EventDossierClaimCollectionJob

    brand = Brand.objects.create(nickname="mistral-r8", display_name_en="Mistral")
    Product.objects.create(display_name="Mistral-Old", brand=brand, repo_id="mistralai/Mistral-Old")
    Product.objects.create(display_name="Clipstral", brand=brand)
    _, event, anchor_id = saved_finding("r8-linked", "Clipstral", brand=brand,
                                        text="Released Clipstral\nhttps://huggingface.co/mistralai/Clipstral-Preview")
    resolve_and_follow_up(anchor_id)
    assert not EventDossierClaimCollectionJob.objects.filter(claim_id=anchor_id, job__job_key__startswith=SEARCH_JOB_PREFIX).exists()
    linked = {"observed_name": "Clipstral", "category": "model-llm", "brand_id": brand.pk, "assertions": []}
    state, reason = triage(event, EventDossierClaim.objects.get(pk=anchor_id), linked, None)["repository"]
    assert (state, reason.startswith("the source names a repository")) == ("blocked", True)
