"""PostgreSQL regression tests for the HF release_acquisition -> metric_values handoff."""

from datetime import timedelta

import httpx
import pytest
from django.utils import timezone

from core.collection_jobs import register_job, set_job_state
from core.collection_scheduling import take_metric_authority
from core.models import (
    Brand,
    BrandAccount,
    BrandCompany,
    CollectionObservation,
    Company,
    CompanyAccount,
    DataSource,
    EventDossierClaim,
    MetricValue,
    Post,
    Product,
    Role,
    TimeZone,
)
from core.product_release_acquisition import (
    drain_due_hf_acquisitions,
    execute_hf_name_search,
    queue_hf_name_search,
)
from core.product_release_dossiers import record_release_report
from core.source_metric_projection import (
    _authorized_release_contracts,
    _hf_release_product_allows_measurement,
    _ownership_pin_compatible,
    drain_pending_release_projections,
    recover_release_projection_followups,
)
from tests.product_factory import product_type_fields
from tests.test_source_metric_projection import configured, evidence, project

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.requires_postgres]


@pytest.fixture(autouse=True)
def seed_utc_timezone():
    TimeZone.objects.get_or_create(pk="UTC")


def _register_hf_authority(contract, *, key="hf-handoff-authority"):
    job = register_job(
        job_key=key,
        source=DataSource.objects.get(pk="hf"),
        purpose="metric",
        operation="collect_metrics",
        mode="recurring",
        contract=contract,
        definition={"version": 2, "options": {}},
        settings={
            "owner_kind": "source",
            "schedule_kind": "interval",
            "interval_seconds": 86400,
            "schedule_driver": "shared",
            "max_requests": 20,
            "max_seconds": 120,
            "max_bytes": 10 * 1024 * 1024,
            "max_items": 1000,
        },
    )
    set_job_state(job.pk, "ready")
    return take_metric_authority(job.pk)


def _capture_release_observation(product, *, tweet_id, repo="lab/Model", downloads=17, likes=4):
    url = f"https://huggingface.co/{repo}"
    post = Post.objects.create(tweet_id=tweet_id, text=f"Announcing {repo} {url}")
    dossier, _, _ = record_release_report(
        post=post,
        record={"model_name": repo.split("/", 1)[1], "source_url": url},
        release_identity=tweet_id,
        observed_name=repo.split("/", 1)[1],
        source_url=url,
        brand=product.brand,
        maturity_code="unknown",
        release_value=None,
        release_precision="unknown",
        extraction_version="test",
    )
    claim = EventDossierClaim.objects.get(
        event_dossier_source__event_dossier=dossier,
        claim_kind_reference__code="release_report",
    )
    job = queue_hf_name_search(claim.pk)
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(
            200,
            json={"id": repo, "author": repo.split("/", 1)[0], "downloads": downloads, "likes": likes},
        )

    client = httpx.Client(transport=httpx.MockTransport(respond))
    capture = execute_hf_name_search(job.pk, client=client)
    observation = CollectionObservation.objects.get(run_id=capture["run_id"])
    return job, observation, calls


def test_additive_same_company_brand_link_preserves_ownership_pin_and_rejects_drift():
    contract, raw, product, _ = configured("hf", product_type="model-llm", mapped=False)
    account = product.publisher_account
    company_edge = CompanyAccount.objects.get(account=account, role_id="official")
    company = company_edge.company
    mapping = contract.mappings.get(purpose="metric", source_id="hf", source_subject_kind="account")
    pin = mapping.identifier_metadata["publisher_ownership"]
    role, _ = Role.objects.get_or_create(pk="official")

    # Additive BrandAccount for a brand owned by the same pinned confirmed company
    # (including a duplicate normalized alias company like inclusion_ai / inclusionai).
    alias_company, _ = Company.objects.get_or_create(nickname=company.nickname.replace("_", "") + "alias")
    same_brand = Brand.objects.create(nickname="lab-brand-line", display_name="Lab Brand Line")
    BrandCompany.objects.create(brand=same_brand, company=company)
    BrandAccount.objects.create(brand=same_brand, account=account, role=role)
    assert _ownership_pin_compatible(pin, account) is True

    # Normalized company alias (e.g., inclusion_ai vs inclusionai) also passes.
    norm_alias_nick = company.nickname.replace("-", "").replace("_", "")
    if norm_alias_nick != company.nickname:
        norm_alias, _ = Company.objects.get_or_create(nickname=norm_alias_nick)
        BrandCompany.objects.get_or_create(brand=same_brand, company=norm_alias)
        assert _ownership_pin_compatible(pin, account) is True

    # Projection succeeds with the additive same-company brand link.
    run = project(contract, "hf", [evidence("hf", raw)])
    assert run.status == "success"
    assert MetricValue.objects.count() == 2

    # Negative 1: Brand belonging to a different company MUST be rejected.
    foreign_brand = Brand.objects.create(nickname="foreign-brand", display_name="Foreign Brand")
    BrandCompany.objects.create(brand=foreign_brand, company=alias_company)
    foreign_link = BrandAccount.objects.create(brand=foreign_brand, account=account, role=role)
    assert _ownership_pin_compatible(pin, account) is False
    foreign_link.delete()

    # Negative 2: Brand with no BrandCompany link MUST be rejected.
    orphan_brand = Brand.objects.create(nickname="orphan-brand", display_name="Orphan Brand")
    orphan_link = BrandAccount.objects.create(brand=orphan_brand, account=account, role=role)
    assert _ownership_pin_compatible(pin, account) is False
    orphan_link.delete()

    # Negative 3: Unconfirming the pinned company MUST be rejected.
    CompanyAccount.objects.filter(pk=company_edge.pk).update(ownership_confirmed=False)
    assert _ownership_pin_compatible(pin, account) is False
    CompanyAccount.objects.filter(pk=company_edge.pk).update(ownership_confirmed=True)

    # Negative 4: Removing a previously pinned brand MUST be rejected.
    pin_with_brand = {**pin, "brands": ["pinned-existing-brand"]}
    assert _ownership_pin_compatible(pin_with_brand, account) is False


def test_untyped_public_catalog_hf_product_allowed_while_non_model_and_private_blocked():
    contract, _, product, _ = configured("hf", product_type=None, mapped=False)
    _register_hf_authority(contract, key="hf-untyped-authority")
    assert product.product_type_id is None and product.private is False and product.disabled is False

    job, observation, _ = _capture_release_observation(
        product, tweet_id="hf-untyped-catalog-model", downloads=42, likes=9
    )
    assert _hf_release_product_allows_measurement(observation) is True
    assert [c.pk for c in _authorized_release_contracts(observation)] == [contract.pk]

    drained = drain_pending_release_projections(limit=10)
    assert drained["drained"] == 1 and drained["written_values"] == 2
    assert {int(v.integer_value) for v in MetricValue.objects.all()} == {42, 9}

    # Private untyped product MUST be blocked.
    Product.objects.filter(pk=product.pk).update(private=True)
    assert _hf_release_product_allows_measurement(observation) is False
    Product.objects.filter(pk=product.pk).update(private=False, disabled=True)
    assert _hf_release_product_allows_measurement(observation) is False

    # Explicit non-model product_type ("agent") MUST be blocked.
    Product.objects.filter(pk=product.pk).update(
        disabled=False, **product_type_fields(Product, "agent")
    )
    assert _hf_release_product_allows_measurement(observation) is False


def test_native_authority_wakes_followups_and_drains_automatically_behind_backlog(monkeypatch, settings):
    from monitor.tasks import recover_due_product_releases

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    settings.BENCHMARK_COLLECTION_ENABLED = False

    contract, _, product, _ = configured("hf", product_type=None, mapped=False)

    # Create 5 older uncaptured release_acquisition jobs FIRST so they naturally sit
    # ahead of `job` in created_at order (simulating the production backlog).
    for idx in range(5):
        backlog_post = Post.objects.create(
            tweet_id=f"backlog-post-{idx}", text=f"Announcing BacklogModel{idx}"
        )
        b_dossier, _, _ = record_release_report(
            post=backlog_post,
            record={"model_name": f"BacklogModel{idx}"},
            release_identity=f"backlog-post-{idx}",
            observed_name=f"BacklogModel{idx}",
            source_url=None,
            brand=product.brand,
            maturity_code="unknown",
            release_value=None,
            release_precision="unknown",
            extraction_version="test",
        )
        b_claim = EventDossierClaim.objects.get(
            event_dossier_source__event_dossier=b_dossier,
            claim_kind_reference__code="release_report",
        )
        queue_hf_name_search(b_claim.pk)

    # Capture BEFORE metric authority exists -> sits in awaiting_reviewed_contract with future retry_at.
    job, observation, calls = _capture_release_observation(
        product, tweet_id="hf-wakeup-and-drain", downloads=123, likes=7
    )
    assert len(calls) == 1
    assert recover_release_projection_followups(observation_ids=[observation.pk])["waiting"] == 1
    marker = observation.run.scopes.get(scope_kind="release_metric_followup")
    assert marker.error_code == "awaiting_reviewed_contract"
    assert marker.retry_at > timezone.now()

    # Enable native-partition HF metric authority -> must wake the awaiting_reviewed_contract followup!
    _register_hf_authority(contract, key="hf-native-wakeup-authority")
    marker.refresh_from_db()
    assert marker.retry_at is None

    # Stub unrelated sibling steps in recover_due_product_releases so we exercise the real
    # recover_release_projection_followups -> drain_pending_release_projections chain with 0 HTTP.
    monkeypatch.setattr("monitor.pulse_processing.process_saved_findings", lambda: {"status": "idle"})
    monkeypatch.setattr("core.product_release_source_queue.drain_mapping_reconciliations", lambda **_: {"status": "idle"})
    monkeypatch.setattr("core.product_release_source_queue.drain_observations", lambda **_: {"status": "idle"})
    monkeypatch.setattr("core.product_release_acquisition.recover_release_registrations", lambda **_: {"status": "idle"})
    monkeypatch.setattr("core.product_release_acquisition.drain_due_hf_acquisitions", lambda **_: {"selected": 0, "provider_calls": 0, "jobs": []})
    monkeypatch.setattr(recover_due_product_releases, "apply_async", lambda **_: None)
    monkeypatch.setattr("core.product_release_acquisition.dispatch_due_recovery", lambda **_: None)

    outcome = recover_due_product_releases.run()
    assert outcome["measurement_followups"]["queued"] == 1
    assert outcome["projection_drain"]["drained"] == 1
    assert outcome["projection_drain"]["written_values"] == 2
    assert outcome["provider_calls"] == 0
    assert {int(v.integer_value) for v in MetricValue.objects.all()} == {123, 7}
    assert len(calls) == 1  # Zero refetch!


def test_drain_due_hf_acquisitions_prioritizes_projection_pending_with_zero_http():
    contract, _, product, _ = configured("hf", product_type="model-llm", mapped=False)
    # Create 4 older uncaptured backlog jobs FIRST so they naturally sit ahead of `job`.
    for idx in range(4):
        p = Post.objects.create(tweet_id=f"fair-backlog-{idx}", text=f"Announcing FairBacklog{idx}")
        d, _, _ = record_release_report(
            post=p,
            record={"model_name": f"FairBacklog{idx}"},
            release_identity=f"fair-backlog-{idx}",
            observed_name=f"FairBacklog{idx}",
            source_url=None,
            brand=product.brand,
            maturity_code="unknown",
            release_value=None,
            release_precision="unknown",
            extraction_version="test",
        )
        c = EventDossierClaim.objects.get(
            event_dossier_source__event_dossier=d,
            claim_kind_reference__code="release_report",
        )
        queue_hf_name_search(c.pk)

    job, observation, _ = _capture_release_observation(
        product, tweet_id="hf-fair-slot-proj", downloads=55, likes=11
    )

    _register_hf_authority(contract, key="hf-fair-slot-authority")
    assert recover_release_projection_followups(observation_ids=[observation.pk])["queued"] == 1

    # With limit=2 (fair_jobs enabled), the pending projection job gets a priority turn
    # and drains via projection_only with 0 HTTP requests for itself.
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=[]))
    )
    res = drain_due_hf_acquisitions(client=client, limit=2, execute=True)
    proj_rows = [row for row in res["jobs"] if row["job_id"] == str(job.pk)]
    assert len(proj_rows) == 1
    assert proj_rows[0]["outcome"] == "projection_only"
    assert proj_rows[0]["physical_requests"] == 0
    assert proj_rows[0]["projection"]["written_values"] == 2
    assert {int(v.integer_value) for v in MetricValue.objects.all()} == {55, 11}
