import pytest

from core.models import Brand, BrandKeyword, Company, CompanyLabel, Locale, Product
from core.smart_identifier import smartidentifier

pytestmark = [pytest.mark.django_db, pytest.mark.requires_postgres]


def test_catalog_spelling_and_table_scope():
    brand = Brand.objects.create(nickname="deepseek")
    product = Product.objects.create(brand=brand, display_name="DeepSeek V4")
    preview = Product.objects.create(brand=brand, display_name="DeepSeek V4 Preview")
    for spelling in ("deepseek-v4", "deepseek v4"):
        result = smartidentifier("product", spelling)
        assert (result.status, result.record_id) == ("matched", product.pk)
        assert result.evidence
    assert smartidentifier("product", "deepseek-v4-preview").record_id == preview.pk
    assert smartidentifier("product", "dsv4").status == "pending"
    assert smartidentifier("brand", "@deepseek_ai").record_id == brand.pk
    assert smartidentifier("company", "@deepseek_ai").status == "pending"
    BrandKeyword.objects.create(brand=brand, pattern="V4.1F")
    assert smartidentifier("brand", "V4.1F").status == "pending"
    assert smartidentifier("brand", "V4.1F model").record_id == brand.pk


def test_conflict_and_localized_company_label():
    for nick in ("alpha-test", "beta-test"):
        brand = Brand.objects.create(nickname=nick)
        BrandKeyword.objects.create(brand=brand, pattern="shared-test")
    result = smartidentifier("brand", "shared-test")
    assert result.status == "conflict" and result.record_id is None
    company = Company.objects.create(nickname="company-test")
    locale, _ = Locale.objects.get_or_create(code="und")
    CompanyLabel.objects.create(company=company, locale=locale, label="共同研究")
    assert smartidentifier("company", "共同研究").record_id == company.pk


def test_reviewed_native_mapping_preserves_scope_and_role():
    from core.collection_identity import register_github_mapping
    from tests.test_collection_identity import identities

    _, _, subject, repo = identities()
    mapping = register_github_mapping(
        subject=subject,
        repo=repo,
        role="dedicated_product",
        evidence_url="https://github.com/publisher/family",
        reviewed_by="fixture",
    )
    for spelling in (
        "github:repository_id:123",
        "publisher/family",
        subject.product.repo_id,
    ):
        result = smartidentifier("product", spelling)
        assert result.record_id == subject.product.pk
    assert str(mapping.pk) in smartidentifier("product", "publisher/family").evidence[0]
    assert smartidentifier("product", "123").status == "pending"
    assert smartidentifier("product", "hf:repository_id:123").status == "pending"
    mapping.identity_snapshot["role"] = "family_repository"
    mapping.save(update_fields=["identity_snapshot"])
    assert smartidentifier("product", "publisher/family").status == "pending"


def test_qualified_writer_hands_off_only_on_creation(monkeypatch):
    from core import smart_connector
    from core.product_identity import register_hf_product

    calls = []
    monkeypatch.setattr(
        smart_connector, "schedule_identified_entity", lambda row: calls.append(row.pk)
    )
    product, created = register_hf_product(
        "publisher/qual", defaults={"display_name": "Qualified"}
    )
    assert created
    assert register_hf_product("publisher/qual", defaults={}) == (product, False)
    assert smartidentifier("product", "Qualified").record_id == product.pk
    assert calls == [product.pk]


def test_brand_search_hashtag_and_confirmed_token_roles():
    from django.utils import timezone

    from core.models import (
        BrandDiscoveryCandidate,
        BrandDiscoveryCandidateToken,
        BrandHashtag,
        BrandSearchTerm,
    )
    from core.smart_identifier import brand_label_candidates

    brand = Brand.objects.create(nickname="test-labels")
    BrandSearchTerm.objects.create(brand=brand, term="indexed spelling")
    BrandHashtag.objects.create(brand=brand, hashtag="testspelling")
    assert smartidentifier("brand", "indexed spelling").record_id == brand.pk
    assert not brand_label_candidates("indexed spelling").exists()
    assert smartidentifier("brand", "#testspelling").record_id == brand.pk
    assert smartidentifier("brand", "testspelling").status == "pending"
    now = timezone.now()
    candidate = BrandDiscoveryCandidate.objects.create(
        observed_name="Spelling",
        candidate_identity="labels-test",
        reviewed_brand=brand,
        first_observed_at=now,
        last_observed_at=now,
    )
    BrandDiscoveryCandidateToken.objects.create(
        candidate=candidate,
        form="Spelling",
        kind="spelling",
        script="Latin",
        first_observed_at=now,
        last_observed_at=now,
    )
    assert smartidentifier("brand", "Spelling").status == "pending"
    candidate.verification_status = "confirmed"
    candidate.save(update_fields=["verification_status"])
    assert smartidentifier("brand", "Ｓpelling").record_id == brand.pk


def test_official_handle_independently_identifies_brand_and_confirmed_company():
    from core.account_identity import upsert_account
    from core.models import BrandAccount, CompanyAccount, DataSource, Role

    DataSource.objects.get_or_create(
        id="x", defaults={"name": "X", "source_type": "social"}
    )
    account = upsert_account(
        source="x", external_identifier="86843", handle="issuer_test"
    )
    official, _ = Role.objects.get_or_create(key="official")
    brand = Brand.objects.create(nickname="brand-issuer")
    company = Company.objects.create(nickname="company-issuer")
    BrandAccount.objects.create(brand=brand, account=account, role=official)
    relation = CompanyAccount.objects.create(
        company=company, account=account, role=official
    )
    assert smartidentifier("brand", "@Issuer_Test").record_id == brand.pk
    assert smartidentifier("company", "@Issuer_Test").status == "pending"
    relation.ownership_confirmed = True
    relation.save(update_fields=["ownership_confirmed"])
    assert smartidentifier("company", "@Issuer_Test").record_id == company.pk


@pytest.mark.parametrize("table", ("company", "brand"))
def test_accepted_registration_requires_existing_switch_and_saved_decision(
    monkeypatch, table
):
    from types import SimpleNamespace

    from core.models import Account, OfficialCompanyAccountState
    from x_monitor import config

    cfg = SimpleNamespace(registration_enabled=False)
    monkeypatch.setattr(
        config, "load_config", lambda path: SimpleNamespace(official_company=cfg)
    )
    account = Account.objects.create(author_id="33445566", handle="Fixture_Org")
    state = OfficialCompanyAccountState.objects.create(
        account=account,
        evidence_hash="a" * 64,
        decision={"organization_name": "Fixture Org"},
        status="accepted",
    )
    assert smartidentifier(table, "Fixture Org").status == "pending"
    assert not Brand.objects.filter(nickname="fixture-org").exists()
    cfg.registration_enabled = True
    result = smartidentifier(table, "Fixture Org")
    assert result.status == "matched" and result.record_id == "fixture-org"
    state.refresh_from_db()
    assert state.status == "registered"
    assert state.registered_brand_id == state.registered_company_id == "fixture-org"


def test_metric_family_mapping_cannot_identify_product():
    from core.collection_identity import register_github_mapping
    from tests.test_benchmark_download_db_models import measurement
    from tests.test_collection_identity import identities

    _, _, subject, repo = identities()
    _, _, observation = measurement()
    mapping = register_github_mapping(
        subject=subject,
        repo=repo,
        role="family_repository",
        version_selector="v2",
        evidence_url="https://github.com/publisher/family",
        reviewed_by="fixture",
    )
    mapping.purpose = "metric"
    mapping.contract = observation.run.job.contract
    mapping.save(update_fields=["contract", "purpose"])
    assert smartidentifier("product", "github:repository_id:123").status == "pending"


def test_policy_version_standalone_regex_and_ignored_tokens():
    brand = Brand.objects.create(nickname="hunyuan")
    other = Brand.objects.create(nickname="nemo_megatron")
    BrandKeyword.objects.create(brand=other, pattern="DLSS")
    BrandKeyword.objects.create(
        brand=brand, pattern=r"private-alias[0-9]+", is_regex=True
    )
    assert smartidentifier("brand", "Hy5-preview").record_id == brand.pk
    assert smartidentifier("brand", "NeMo").status == "pending"
    assert smartidentifier("brand", "NeMo speech").record_id == other.pk
    assert smartidentifier("brand", "TensorRT").record_id == other.pk
    assert smartidentifier("brand", "private-alias21").record_id == brand.pk
    assert smartidentifier("brand", "private-alias21-beta").status == "pending"
    assert smartidentifier("brand", "DLSS").status == "pending"
    assert smartidentifier("product", "Hy5-preview").status == "pending"


@pytest.mark.parametrize("known", ("none", "distinct", "same"))
def test_competing_accepted_accounts_do_not_register(monkeypatch, known):
    from types import SimpleNamespace

    from core.models import Account, BrandAccount, OfficialCompanyAccountState, Role
    from x_monitor import config

    monkeypatch.setattr(
        config,
        "load_config",
        lambda path: SimpleNamespace(
            official_company=SimpleNamespace(registration_enabled=True)
        ),
    )
    known_ids = set()
    official, _ = Role.objects.get_or_create(key="official")
    for index in range(2):
        account = Account.objects.create(
            author_id=str(98000 + index), handle=f"Lab_{index}"
        )
        if known != "none":
            brand, _ = Brand.objects.get_or_create(
                nickname=f"verified-{index}" if known == "distinct" else "verified"
            )
            BrandAccount.objects.create(brand=brand, account=account, role=official)
            known_ids.add(brand.pk)
        OfficialCompanyAccountState.objects.create(
            account=account,
            evidence_hash=str(index) * 64,
            decision={"organization_name": "Shared Lab"},
            status="accepted",
        )
    result = smartidentifier("brand", "Shared Lab")
    assert result.status == ("matched" if known == "same" else "conflict")
    assert set(result.candidate_ids) == known_ids
    assert len(result.evidence) == 2
    assert not Brand.objects.filter(nickname="shared-lab").exists()
    assert OfficialCompanyAccountState.objects.filter(status="accepted").count() == 2


@pytest.mark.parametrize("different", [False, True])
def test_selected_anchors_across_posts(monkeypatch, different):
    from core import classified_product_releases, models
    from core.event_dossiers import add_claim
    from core.product_release_dossiers import persist_classified_release_findings
    from tests.test_pulse_finding_persistence import finding

    product = Product.objects.create(display_name="Model A")
    other = Product.objects.create(display_name="Other") if different else product
    stale = Product.objects.create(display_name="Superseded")
    publications = {}
    calls = []
    for index, target in enumerate((product, other)):
        post = models.Post.objects.create(
            tweet_id=str(98100 + index), text="Released Model A"
        )
        item = finding()
        if index:
            item["assertions"][0]["source_locator"] = (
                f"https://x.com/i/status/{post.pk}"
            )
        for revision in ("c", "d"):
            rows = persist_classified_release_findings(
                source={"kind": "post", "id": post.pk},
                revision_id=revision * 64,
                content_fingerprint="e" * 64,
                extraction_version="fixture",
                findings=[item],
            )
            result = rows["findings"][0]
            claim = models.EventDossierClaim.objects.get(pk=result["anchor_claim_id"])
            add_claim(
                claim.event_dossier_source_id,
                claim_kind="release_context",
                scope_key="pulse-self-identity-v1:" + item["finding_key"],
                assertion_text="Fixture identity",
                source_excerpt=post.text,
                extraction_version="pulse-product-identity-v1",
                source_archive_id=claim.source_archive_id,
                reported_product_id=target.pk if revision == "d" else stale.pk,
            )
        publications[post.pk] = (
            {"revision_id": "d" * 64, "content_fingerprint": "e" * 64},
            classified_product_releases._output_manifest([item]),
            ("fixture",),
        )

    def selected_publication(post_id):
        calls.append(post_id)
        return publications[post_id]

    monkeypatch.setattr(
        classified_product_releases,
        "_selected_release_publication",
        selected_publication,
    )
    result = smartidentifier("product", string1="Model A")
    assert result.status == ("conflict" if different else "matched")
    assert set(result.candidate_ids) == {product.pk, other.pk}
    assert sum("selected release claim" in row for row in result.evidence) == 2
    assert sorted(calls) == sorted(publications)


def test_lineage_and_narrative_callers_enforce_trust_and_kind_boundaries(monkeypatch):
    from core.models import (
        Account,
        DataSource,
        EventDossier,
        EventDossierSource,
        EventKind,
        MeasurementSubject,
        Post,
        ProductAlias,
        ProductAliasEvidence,
        SourceIdentifierNamespace,
        SourceSubjectMapping,
        TrendNarrativeSubject,
    )
    from core.product_aliases import (
        lookup_product_identifiers,
        record_manual_alias,
        record_mapping_alias,
        record_release_claim_alias,
    )
    from core.product_release_lineage import catalog_parent_ids, quoted_parent_spelling
    from monitor.trend_narrative_lifecycle import _resolve_evidence_subject_identities
    from tests.test_product_aliases_service import _create_release_post_and_dossier

    monkeypatch.setattr("core.product_aliases.DEPLOY1_INCLUDE_RUNTIME_CORROBORATED", True)
    brand = Brand.objects.create(nickname="lineage-u5", display_name="LineageBrand")
    inactive_parent = Product.objects.create(brand=brand, display_name="Legacy Parent 1", private=True)
    active_model = Product.objects.create(brand=brand, display_name="Active Model 2")

    record_manual_alias(inactive_parent, "LP-One", reviewed_by="allen", review_reason="historical parent alias")

    # Real witnessed release_claim alias that resolves in lookup_product_identifiers()
    a1 = Account.x.create(author_id="lin-u5-a1")
    a2 = Account.x.create(author_id="lin-u5-a2")
    p_rel, _d_rel, anc_rel, _ = _create_release_post_and_dossier(
        tweet_id="lin-u5-rel",
        author=a1,
        brand=brand,
        product=active_model,
        text="Active Model 2 aka ThirdPartyClaimAlias is live.",
        observed_name="Active Model 2",
        alternate_name="ThirdPartyClaimAlias",
    )
    record_release_claim_alias(active_model, "ThirdPartyClaimAlias", post=p_rel, anchor_claim=anc_rel)
    assert [h.product_id for h in lookup_product_identifiers("ThirdPartyClaimAlias")] == [active_model.pk]

    # Real witnessed corroborated runtime_observed alias that resolves when DEPLOY1 flag is True
    p_rt1 = Post.objects.create(tweet_id="lin-u5-rt1", author=a1, text="Testing CorroboratedRuntimeAlias")
    p_rt2 = Post.objects.create(tweet_id="lin-u5-rt2", author=a2, text="Benchmarks for CorroboratedRuntimeAlias")
    corrob = ProductAlias.objects.create(
        product=active_model,
        alias="CorroboratedRuntimeAlias",
        normalized_alias="corroboratedruntimealias",
        alias_kind=ProductAlias.AliasKind.RUNTIME_OBSERVED,
        trust_status=ProductAlias.TrustStatus.CORROBORATED,
        policy_version="test-v1",
    )
    ProductAliasEvidence.objects.create(product_alias=corrob, source_post=p_rt1, author_account=a1, root_post_id=p_rt1.tweet_id)
    ProductAliasEvidence.objects.create(product_alias=corrob, source_post=p_rt2, author_account=a2, root_post_id=p_rt2.tweet_id)
    assert [h.product_id for h in lookup_product_identifiers("CorroboratedRuntimeAlias")] == [active_model.pk]

    ProductAlias.objects.create(
        product=active_model,
        alias="ObservedOnlyAlias",
        normalized_alias="observedonlyalias",
        alias_kind=ProductAlias.AliasKind.RUNTIME_OBSERVED,
        trust_status=ProductAlias.TrustStatus.OBSERVED,
        policy_version="test-v1",
    )

    # Family repository provider_slug is excluded from quoted_parent_spelling()
    gh_src, _ = DataSource.objects.get_or_create(
        id="github",
        defaults={"name": "GitHub", "source_type": "model_adoption", "enabled": True, "adapter_key": "github"},
    )
    gh_ns, _ = SourceIdentifierNamespace.objects.get_or_create(
        data_source=gh_src, subject_kind="repository", code="repository_id"
    )
    subj, _ = MeasurementSubject.objects.get_or_create(subject_kind="product", product=inactive_parent)
    fam_mapping = SourceSubjectMapping.objects.create(
        purpose="catalog",
        source=gh_src,
        source_subject_kind="repository",
        identifier_scope=gh_ns,
        external_identifier="555123",
        normalized_identifier="555123",
        subject=subj,
        mapping_hash="f" * 64,
        evidence_url="https://github.com/org/family-repo",
        identity_snapshot={"role": "family_repository"},
        identifier_metadata={"role": "family_repository"},
        reviewed_by="tester",
    )
    record_mapping_alias(inactive_parent, fam_mapping, "org/family-repo")

    # catalog_parent_ids + quoted_parent_spelling resolve confirmed manual_alias including inactive parent,
    # exclude release_claim / runtime_observed, and ignore family_repository slugs in quoted_parent_spelling
    assert catalog_parent_ids("LP-One", 2) == {inactive_parent.pk}
    assert quoted_parent_spelling("Legacy Parent 1", "Fine-tuned from LP-One (repo org/family-repo)") == "LP-One"
    assert catalog_parent_ids("ThirdPartyClaimAlias", 2) == set()
    assert catalog_parent_ids("CorroboratedRuntimeAlias", 2) == set()

    # monitor/trend_narrative_lifecycle restricts unbranded lookups to confirmed aliases
    def _subject(obs_name):
        return {
            "support_type": TrendNarrativeSubject.SupportType.EVIDENCE_ONLY,
            "identity_type": TrendNarrativeSubject.IdentityType.UNRESOLVED,
            "observed_name": obs_name,
        }

    resolved_confirmed = _resolve_evidence_subject_identities([_subject("LP-One")])[0]
    assert resolved_confirmed["identity_type"] == TrendNarrativeSubject.IdentityType.PRODUCT
    assert resolved_confirmed["product_id"] == inactive_parent.pk

    for rejected_name in ("ObservedOnlyAlias", "CorroboratedRuntimeAlias"):
        res = _resolve_evidence_subject_identities([_subject(rejected_name)])[0]
        assert res["identity_type"] == TrendNarrativeSubject.IdentityType.UNRESOLVED

    # Brand-vs-Product tie stays UNRESOLVED
    record_manual_alias(active_model, "LineageBrand", reviewed_by="allen", review_reason="tie test")
    tie = _resolve_evidence_subject_identities([_subject("LineageBrand")])[0]
    assert tie["identity_type"] == TrendNarrativeSubject.IdentityType.UNRESOLVED
