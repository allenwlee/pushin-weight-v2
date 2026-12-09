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


def test_confirmed_alias_grades_confirmed_and_excludes_non_independent_posts():
    from django.db import connection

    from core.models import Account
    from core.product_aliases import record_manual_alias
    from core.smart_matcher import graded_names

    brand = Brand.objects.create(nickname="claude-grade", display_name_en="Claude")
    product = Product.objects.create(display_name="Claude Opus 5", brand=brand)
    record_manual_alias(product, "Opus Five", reviewed_by="allen", review_reason="test confirmed alias")

    # Confirmed alias grades as confirmed and identify_product writes zero DB rows
    queries = []

    def _spy(execute, sql_text, params, many, context):
        queries.append(sql_text.lstrip().upper())
        return execute(sql_text, params, many, context)

    with connection.execute_wrapper(_spy):
        assert graded_names("Opus Five")[0].grade == "confirmed"
        found = identify_product(
            "Opus Five",
            finding={"observed_name": "Opus Five", "brand_id": brand.pk, "category": "model-llm"},
        )
    assert found.status == "matched" and found.product_id == product.pk
    assert not any(q.startswith(("INSERT", "UPDATE", "DELETE")) for q in queries)

    # Uncataloged graded_names excludes NULL author, retweets, unharvested quotes, and same-thread replies
    a1 = Account.x.create(author_id="grade-a1")
    a2 = Account.x.create(author_id="grade-a2")
    p1, _d1, _c1 = saved_finding("grade-p1", "EsotericX 9")
    Post.objects.filter(pk=p1.pk).update(author=a1)
    p_null, _, _ = saved_finding("grade-null", "EsotericX 9")
    Post.objects.filter(pk=p_null.pk).update(author=None)
    p_rt, _, _ = saved_finding("grade-rt", "EsotericX 9")
    Post.objects.filter(pk=p_rt.pk).update(author=a2, is_retweet=True)
    p_uq, _, _ = saved_finding("grade-uq", "EsotericX 9")
    Post.objects.filter(pk=p_uq.pk).update(author=a2, is_quote=True, quoted_status_id=None)
    p_rep, _, _ = saved_finding("grade-rep", "EsotericX 9")
    Post.objects.filter(pk=p_rep.pk).update(author=a2, conversation_id=p1.pk, in_reply_to_id=p1.pk)

    assert graded_names("EsotericX 9")[0].grade == "observed"

    p_indep, _, _ = saved_finding("grade-indep", "EsotericX 9")
    Post.objects.filter(pk=p_indep.pk).update(author=a2)
    assert graded_names("EsotericX 9")[0].grade == "corroborated"


def test_repo_only_conflict_preserved_and_cross_brand_runtime_alias_does_not_preempt(monkeypatch):
    from core.models import ProductAlias
    from core.product_aliases import record_manual_alias

    brand_a = Brand.objects.create(nickname="alpha-cb", display_name_en="Alpha")
    brand_b = Brand.objects.create(nickname="beta-cb", display_name_en="Beta")

    # Two repo-only products with display_name=None preserve conflict on shared alias
    r1 = Product.objects.create(brand=brand_a, display_name=None, repo_id="alpha/model-one")
    r2 = Product.objects.create(brand=brand_a, display_name=None, repo_id="alpha/model-two")
    record_manual_alias(r1, "SharedRepoAlias", reviewed_by="allen", review_reason="conflict test 1")
    record_manual_alias(r2, "SharedRepoAlias", reviewed_by="allen", review_reason="conflict test 2")
    conflict = identify_product(
        "SharedRepoAlias",
        finding={"observed_name": "SharedRepoAlias", "brand_id": brand_a.pk, "category": "model-llm"},
    )
    assert conflict.status == "conflict"
    assert set(conflict.candidate_ids) == {r1.pk, r2.pk}

    # Cross-brand corroborated runtime_observed alias (with real independent witnesses) on Brand A
    # must resolve for Brand A yet NOT preempt Brand B explicit finding
    from core.models import Account, ProductAliasEvidence
    from core.product_aliases import record_release_claim_alias
    from tests.test_product_aliases_service import _create_release_post_and_dossier

    prod_a = Product.objects.create(brand=brand_a, display_name="Alpha Nova 2")
    prod_b = Product.objects.create(brand=brand_b, display_name="Beta Nova 2")
    cb_a1 = Account.x.create(author_id="cb-nova-a1")
    cb_a2 = Account.x.create(author_id="cb-nova-a2")
    cb_p1 = Post.objects.create(tweet_id="cb-nova-p1", author=cb_a1, text="Testing Nova 2 from Alpha")
    cb_p2 = Post.objects.create(tweet_id="cb-nova-p2", author=cb_a2, text="Benchmarks on Nova 2")
    nova_alias = ProductAlias.objects.create(
        product=prod_a,
        alias="Nova 2",
        normalized_alias="nova-2",
        alias_kind=ProductAlias.AliasKind.RUNTIME_OBSERVED,
        trust_status=ProductAlias.TrustStatus.CORROBORATED,
        policy_version="test-v1",
    )
    ProductAliasEvidence.objects.create(product_alias=nova_alias, source_post=cb_p1, author_account=cb_a1, root_post_id=cb_p1.tweet_id)
    ProductAliasEvidence.objects.create(product_alias=nova_alias, source_post=cb_p2, author_account=cb_a2, root_post_id=cb_p2.tweet_id)
    monkeypatch.setattr("core.product_aliases.DEPLOY1_INCLUDE_RUNTIME_CORROBORATED", True)
    # Positive check: witness-backed corroborated alias DOES resolve for Brand A
    matched_a = identify_product(
        "Nova 2",
        finding={"observed_name": "Nova 2", "brand_id": brand_a.pk, "category": "model-llm"},
    )
    assert matched_a.status == "matched" and matched_a.product_id == prod_a.pk
    # Negative check: Brand B explicit finding still matches Brand B's own product
    matched_b = identify_product(
        "Nova 2",
        finding={"observed_name": "Nova 2", "brand_id": brand_b.pk, "category": "model-llm"},
    )
    assert matched_b.status == "matched" and matched_b.product_id == prod_b.pk

    # Cross-brand alias conflict guard catches Brand B finding declaring Brand A's release_claim alias
    p_rel_a, _, anc_rel_a, _ = _create_release_post_and_dossier(
        tweet_id="cb-rel-a",
        author=cb_a1,
        brand=brand_a,
        product=prod_a,
        text="Alpha Nova 2 aka NovaCoreX is live.",
        observed_name="Alpha Nova 2",
        alternate_name="NovaCoreX",
    )
    record_release_claim_alias(prod_a, "NovaCoreX", post=p_rel_a, anchor_claim=anc_rel_a)
    conflict_guard = identify_product(
        "Beta Nova 2",
        finding={
            "observed_name": "Beta Nova 2",
            "brand_id": brand_b.pk,
            "category": "model-llm",
            "alias_evidence": {"observed_name": "NovaCoreX"},
        },
    )
    assert conflict_guard.status == "conflict"
    assert set(conflict_guard.candidate_ids) == {prod_a.pk, prod_b.pk}

    # graded_names() grades unbackfilled Deploy 1 legacy pulse-release-alias-v1 claim as 'confirmed'
    from core.event_dossiers import add_claim
    from core.smart_matcher import graded_names

    p_leg, _, anc_leg, _ = _create_release_post_and_dossier(
        tweet_id="cb-leg-grade",
        author=cb_a1,
        brand=brand_b,
        product=prod_b,
        text="Beta Nova 2 aka LegacyGradeName is live.",
        observed_name="Beta Nova 2",
        alternate_name="LegacyGradeName",
    )
    add_claim(
        anc_leg.event_dossier_source_id,
        claim_kind="release_context",
        scope_key="pulse-release-alias-v1:" + anc_leg.scope_key.removeprefix("pulse-finding-v1:"),
        assertion_text="LegacyGradeName",
        source_excerpt=p_leg.text,
        source_locator=p_leg.tweet_url,
        extraction_version="pulse-release-alias-v1",
        source_archive_id=anc_leg.source_archive_id,
        reported_product_id=prod_b.pk,
        reported_brand_id=brand_b.pk,
    )
    assert graded_names("LegacyGradeName", finding={"brand_id": brand_b.pk})[0].grade == "confirmed"


def test_resolve_to_link_call_chain_promotes_alias_and_attaches_existing_dossier(monkeypatch):
    from django.db import connection

    from core.models import Account, ProductAlias
    from core.product_identity import resolve_saved_release_finding
    from core.smart_matcher import find_existing_release_dossier

    brand = Brand.objects.create(nickname="claude-chain", display_name_en="Claude")
    product = Product.objects.create(display_name="Claude Haiku 5.5", brand=brand)
    a1 = Account.x.create(author_id="chain-a1")
    a2 = Account.x.create(author_id="chain-a2")

    # Author 1 post with suffix name "Haiku 5.5" resolves via SmartMatcher and writes observed brand-scoped alias
    p1, d1, anc1 = saved_finding("chain-p1", "Haiku 5.5", brand=brand, text="Claude launches Haiku 5.5 today")
    Post.objects.filter(pk=p1.pk).update(author=a1)
    out1 = resolve_saved_release_finding(claim_id=anc1)
    assert out1["product_id"] == product.pk
    alias_row = ProductAlias.objects.get(product=product, normalized_alias="haiku-5.5")
    assert alias_row.alias_kind == ProductAlias.AliasKind.RUNTIME_OBSERVED
    assert alias_row.trust_status == ProductAlias.TrustStatus.OBSERVED
    assert alias_row.scoped_brand_id == brand.pk

    # Author 2 independent post promotes "Haiku 5.5" to corroborated
    p2, _d2, anc2 = saved_finding("chain-p2", "Haiku 5.5", brand=brand, text="Hands-on with Haiku 5.5")
    Post.objects.filter(pk=p2.pk).update(author=a2)
    out2 = resolve_saved_release_finding(claim_id=anc2)
    assert out2["product_id"] == product.pk
    alias_row.refresh_from_db()
    assert alias_row.trust_status == ProductAlias.TrustStatus.CORROBORATED

    # Third post attaches directly to existing EventDossier via find_existing_release_dossier (read-only)
    queries = []

    def _spy(execute, sql_text, params, many, context):
        queries.append(sql_text.lstrip().upper())
        return execute(sql_text, params, many, context)

    monkeypatch.setattr("core.product_aliases.DEPLOY1_INCLUDE_RUNTIME_CORROBORATED", True)
    p3 = Post.objects.create(tweet_id="chain-p3", text="Benchmarking Haiku 5.5 speed")
    with connection.execute_wrapper(_spy):
        found_dossier = find_existing_release_dossier(
            {"observed_name": "Haiku 5.5", "brand_id": brand.pk, "category": "model-llm", "assertions": []},
            post=p3,
            brand_id=brand.pk,
        )
    assert found_dossier == d1.pk
    assert not any(q.startswith(("INSERT", "UPDATE", "DELETE")) for q in queries)

    # Bare token resolution writes zero product_aliases rows
    mm_brand = Brand.objects.create(nickname="minimax-chain", display_name_en="MiniMax")
    mm_prod = Product.objects.create(display_name="MiniMax M4", brand=mm_brand)
    p_bare, _d_bare, anc_bare = saved_finding("chain-bare", "M4", brand=mm_brand, text="MiniMax M4 is here")
    Post.objects.filter(pk=p_bare.pk).update(author=a1)
    assert resolve_saved_release_finding(claim_id=anc_bare)["product_id"] == mm_prod.pk
    assert not ProductAlias.objects.filter(product=mm_prod).exists()

    # Pass 2 uncataloged esoteric dossier matching remains intact (R14)
    _p_eso, d_eso, _anc_eso = saved_finding("chain-eso", "EsotericZ 7", text="Released EsotericZ 7")
    p_eso2 = Post.objects.create(tweet_id="chain-eso2", text="Benchmarks for EsotericZ 7")
    assert find_existing_release_dossier(
        {"observed_name": "EsotericZ 7", "category": "model-llm", "assertions": []},
        post=p_eso2,
    ) == d_eso.pk
