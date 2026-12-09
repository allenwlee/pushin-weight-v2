"""Exercise an empty HF crosswalk through the scheduled release collector."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from django.utils import timezone

from core import models
from core.collection_scheduling import due_job
from core.collection_state import BusyJob, claim_job
from core.event_dossiers import add_claim
from core.release_chart_collection import collect_due_release_metrics
from tests.product_factory import product_type_fields
from tests.test_benchmark_download_db_identity import setup_spec
from tests.test_release_chart_metric_collection import release_for

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db]


@pytest.mark.parametrize(
    ("namespace", "returned_repo", "schedule_case"),
    [
        ("AminiTech", "AminiTech/Soma-1X-lite", "existing"),
        ("AminiTech", "AminiTech/Soma-1X-lite", "before-daily-slot"),
        ("AminiTech", "AminiTech/Soma-1X-lite", "fresh-before-daily-slot"),
        ("AminiTech", "AminiTech/Soma-1X-lite", "fresh-before-daily-slot-retry"),
        ("AminiTech", "AminiTech/Soma-1X-lite", "offline-first"),
        ("UnrelatedOrg", None, "existing"),
        ("AminiTech", "OtherOrg/Soma-1X-lite", "existing"),
    ],
)
def test_scheduled_discovery_binds_only_verified_product_and_records_zero(
    settings, namespace, returned_repo, schedule_case, monkeypatch
):
    setup_spec()  # Install the existing metrics and the fixture's collection grants.
    models.DataSource.objects.filter(pk="hf").update(enabled=True)
    daily = schedule_case != "existing"
    fresh = schedule_case.startswith("fresh-")
    transient = schedule_case == "fresh-before-daily-slot-retry"
    if daily:
        # Staging's HF daily slot is 10 UTC. Launch the day after fixtures were
        # recorded so the release is visible at this simulated 08 UTC wake.
        launch = (timezone.now() + timedelta(days=1)).replace(
            hour=8, minute=0, second=0, microsecond=0
        )
        clock = [launch]
        monkeypatch.setattr(timezone, "now", lambda: clock[0])
        from scripts.benchmark_download_collector import sources

        class CaptureClock(datetime):
            @classmethod
            def now(cls, tz=UTC):
                return clock[0].astimezone(tz)

        monkeypatch.setattr(sources, "datetime", CaptureClock)
        hf = models.DataSource.objects.get(pk="hf")
        hf.metadata["daily_collection_hour_utc"] = 10
        hf.save(update_fields=["metadata"])
    settings.BENCHMARK_COLLECTION_ENABLED = True
    brand = models.Brand.objects.create(nickname="amini", display_name="Amini")
    account = models.Account.objects.create(author_id="987654321", handle="AminiTech")
    role, _ = models.Role.objects.get_or_create(key="official")
    models.BrandAccount.objects.create(brand=brand, account=account, role=role)
    product = models.Product.objects.create(
        brand=brand,
        display_name="Soma-1X-lite",
        **product_type_fields(models.Product, "model-other"),
    )
    _, announcement = release_for(product)
    if daily and not fresh:
        models.Post.objects.filter(pk=announcement.event_dossier_source.post_id).update(
            fetched_at=launch - timedelta(hours=1)
        )
    intake = announcement.event_dossier_source.post.fetched_at
    repo = namespace + "/Soma-1X-lite"
    add_claim(
        announcement.event_dossier_source_id,
        claim_kind="release_context",
        scope_key="official-hf-model:" + repo,
        reported_product_id=product.pk,
        assertion_text="Release repository",
        source_excerpt="https://huggingface.co/" + repo,
        extraction_version="pulse-publisher-source-v1",
    )

    # The upstream original-X and article fetches use the same invocation budget.
    # Exercise the two remaining physical HF fetches on the same wake.
    def recovered_at_source(dossier, *, client, now, budget):
        if (
            not calls
            and dossier.pk == announcement.event_dossier_source.event_dossier_id
        ):
            budget.remaining -= 2
        return False

    monkeypatch.setattr(
        "core.release_publisher_recovery.recover_release_publisher", recovered_at_source
    )
    calls = []

    def respond(request):
        calls.append(str(request.url))
        assert namespace == "AminiTech"
        assert request.url.path == "/api/models/" + repo
        if transient and len(calls) == 2:
            raise httpx.ConnectError("fixture transport failure", request=request)
        return httpx.Response(
            200,
            json={
                "id": returned_repo,
                "_id": "6b067d23d5ae3eca49eb4edc",
                "createdAt": "2026-11-25T06:16:03.000Z",
                "private": False,
                "downloads": 0,
                "likes": 6,
            },
        )

    now = timezone.now()
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        if schedule_case == "offline-first":
            replay = collect_due_release_metrics(client=client, cutoff=now)
            assert replay["linked_jobs"] == 1 and replay["applied"] == 0
        first = collect_due_release_metrics(
            client=client, cutoff=None if daily else now
        )
        measured = first
        if daily:
            job = models.CollectionJob.objects.get(
                job_key__startswith="release-metric:", source_id="hf"
            )
            if transient:
                assert first["applied"] == 0
                failed = job.last_attempt
                assert failed.status == "failed"
                assert failed.attempts.get().requests.get().transport_outcome == "transport_error"
                assert "fresh_retry_at" in first
                assert failed.scheduled_slot_at == intake
                retry_at = datetime.fromisoformat(first["fresh_retry_at"])
                assert intake < retry_at < intake + timedelta(minutes=15)
                assert collect_due_release_metrics(client=client)["requests"] == 0
                clock[0] = retry_at
                measured = collect_due_release_metrics(client=client)
                assert measured["requests"] == 1 and "fresh_retry_at" not in measured
                job.refresh_from_db()
            assert measured["applied"] == 1
            slot = launch.replace(hour=10)
            assert job.last_success.scheduled_slot_at == (intake if fresh else slot)
            assert job.next_due_at == slot + timedelta(days=1)
            with pytest.raises(BusyJob):
                claim_job(
                    job.pk,
                    typed=True,
                    expected_slot=slot.isoformat(),
                    initial_release_reading=True,
                )
            repeat = collect_due_release_metrics(client=client)
            clock[0] = slot
            assert not due_job(job, now=clock[0])["due"]
            assert collect_due_release_metrics(client=client)["requests"] == 0
            clock[0] = launch + timedelta(days=1)
            assert collect_due_release_metrics(client=client)["applied"] == 0
            clock[0] = slot + timedelta(days=1)
            assert collect_due_release_metrics(client=client)["applied"] == 1
            if fresh:
                assert job.runs.filter(scheduled_slot_at=intake).count() == 1 + transient
        else:
            repeat = collect_due_release_metrics(client=client, cutoff=now)
    product.refresh_from_db()
    mappings = models.SourceSubjectMapping.objects.filter(
        source_id="hf", subject__product=product
    )
    if returned_repo != repo:
        assert bool(calls) == (namespace == "AminiTech")
        assert not mappings.exists() and not product.repo_id
        assert not models.MetricValue.objects.filter(
            observation__mapping__subject__product=product
        ).exists()
        return
    assert measured["applied"] == 1 and repeat["applied"] == 0
    assert repeat["requests"] == 0
    assert product.repo_id == repo
    assert not models.CompanyAccount.objects.filter(
        account=product.publisher_account
    ).exists()
    assert product.publisher_account.normalized_identifier == "aminitech"
    assert mappings.filter(purpose="catalog", external_identifier=repo).count() == 1
    values = models.MetricValue.objects.filter(
        source_metric__metric_key="downloads",
        observation__mapping__subject__product=product,
    )
    assert values.count() == (2 if daily else 1)
    value = values.first()
    assert (
        value.integer_value == 0
        and value.observation.inputs.get().input_request.archive_id
    )


def test_publisher_profile_reuses_account_and_only_links_an_established_company():
    from core.release_provider_identity import bind_hf_publisher

    setup_spec()
    brand = models.Brand.objects.create(nickname="startlux", display_name="StartLux")
    source = "https://startlux.com/benchmark/"
    account = bind_hf_publisher(brand.pk, "startlux-models", source)
    assert account.normalized_identifier == "startlux-models"
    assert (
        models.BrandAccount.objects.get(brand=brand, account=account).role_id
        == "official"
    )
    assert not models.CompanyAccount.objects.filter(account=account).exists()
    company = models.Company.objects.create(nickname="startlux-labs")
    models.BrandCompany.objects.create(brand=brand, company=company)
    assert bind_hf_publisher(brand.pk, "STARTLUX-MODELS", source).pk == account.pk
    link = models.CompanyAccount.objects.get(account=account)
    assert link.company == company and link.ownership_confirmed
    other = models.Brand.objects.create(nickname="different", display_name="Different")
    assert bind_hf_publisher(other.pk, "startlux-models", source) is None
    assert not models.BrandAccount.objects.filter(brand=other, account=account).exists()

    models.BrandCompany.objects.create(brand=other, company=company)
    assert bind_hf_publisher(other.pk, "startlux-models", source).pk == account.pk
    assert models.CompanyAccount.objects.filter(account=account).count() == 1


@pytest.mark.parametrize(
    "case",
    [
        "confirmed",
        "wrong-handle",
        "ambiguous",
        "wrong-variant",
        "outage",
        "unsupported-owner",
    ],
)
def test_hf_discovery_without_a_url_requires_the_exact_product_and_issuer(case):
    from core.collection_budgets import invocation_budget
    from core.release_provider_identity import lookup_release_hf_model

    paths = []
    repo = "example-models/Agent-One"

    def respond(request):
        path = request.url.path
        paths.append(path)
        if path == "/api/models":
            if case == "outage":
                return httpx.Response(503)
            rows = [{"id": repo + "-GGUF" if case == "wrong-variant" else repo}]
            if case == "ambiguous":
                rows.append({"id": "OtherNamespace/Agent_One"})
            return httpx.Response(200, json=rows)
        if path.endswith("/socials"):
            return httpx.Response(
                200,
                json={
                    "org": "example-models",
                    "socialHandles": {
                        "twitter": "AnotherLab"
                        if case == "wrong-handle"
                        else "ExampleLab"
                    },
                },
            )
        assert path == "/api/models/" + repo
        return httpx.Response(
            200,
            json={
                "id": repo,
                "_id": "6b067d23d5ae3eca49eb4edc",
                "createdAt": "2026-11-25T06:16:03Z",
                "private": False,
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        payload = lookup_release_hf_model(
            {
                "author_id": "987654",
                "author_handle": "ExampleLab",
                "text": "Introducing Agent One"
                if case == "unsupported-owner"
                else "Introducing Agent One https://huggingface.co/" + repo,
            },
            "Agent One",
            None,
            None,
            invocation_budget(client, requests=4, seconds=5),
        )
    assert bool(payload) == (case == "confirmed")
    assert ("/api/models/" + repo in paths) == (case == "confirmed")


def test_identity_confirmation_remains_enabled_without_chart_measurements(
    monkeypatch, settings
):
    import uuid
    from unittest.mock import Mock

    from core import release_chart_collection as collection

    settings.PRODUCT_RELEASE_BACKGROUND_ENABLED = True
    settings.BENCHMARK_COLLECTION_ENABLED = False
    # No eligible dossier or budget means no network demand or scheduler write.
    monkeypatch.setattr(
        collection, "_recent_publisher_findings", lambda now, **kwargs: [uuid.uuid4()]
    )
    monkeypatch.setattr(
        collection,
        "_release_page",
        Mock(side_effect=AssertionError("scanned metric jobs")),
    )
    with httpx.Client(
        transport=httpx.MockTransport(lambda r: pytest.fail("unexpected network"))
    ) as client:
        result = collection.collect_due_release_metrics(
            client=client, confirm_identities=True
        )
    assert (
        result["selected"] == 1
        and result["requests"] == 0
        and result["status"] == "identity_only"
    )


@pytest.mark.parametrize("location", [
    "/api/models/PrunaAI/P-Image-OSS",
    "/api/models/AnotherLab/P-Image-OSS",
    "https://example.org/api/models/PrunaAI/P-Image-OSS",
    "/login", "/api/models/PrunaAI/P-Image-OSS?download=1",
])
def test_official_hub_model_move_keeps_the_old_citation_and_one_canonical_product(location):
    from core.collection_budgets import invocation_budget
    from core.release_chart_handoff import resolve_release
    from core.release_provider_identity import discover_verified_hf_model

    setup_spec()
    old, current = "PrunaAI/P-H3-Image", "PrunaAI/P-Image-OSS"
    brand = models.Brand.objects.create(nickname="pruna", display_name="Pruna AI")
    account = models.Account.objects.create(author_id="1647142216857419776", handle="PrunaAI")
    role, _ = models.Role.objects.get_or_create(key="official")
    models.BrandAccount.objects.create(brand=brand, account=account, role=role)
    product = models.Product.objects.create(
        brand=brand, display_name="P-H3-Image", **product_type_fields(models.Product, "model-other"),
    )
    _, announcement = release_for(product)
    add_claim(
        announcement.event_dossier_source_id, claim_kind="release_context",
        scope_key="official-hf-model:" + old, reported_product_id=product.pk,
        assertion_text="https://huggingface.co/" + old, source_excerpt="https://huggingface.co/" + old,
        extraction_version="pulse-publisher-source-v1",
    )
    release = resolve_release(announcement.event_dossier_source.event_dossier_id, cutoff=timezone.now())
    requests = []

    def respond(request):
        requests.append(str(request.url))
        if request.url.path == "/api/models/" + old:
            return httpx.Response(307, headers={"Location": location})
        assert str(request.url) == "https://huggingface.co/api/models/" + current
        return httpx.Response(200, json={
            "id": current, "_id": "6ae06c0a47bfb08eb1bba8c7", "private": False,
            "createdAt": "2026-10-27T09:16:58Z", "downloads": 3397,
        })

    valid = location == "/api/models/" + current
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        assert discover_verified_hf_model(release, budget=invocation_budget(client, requests=2, seconds=4)) is valid
        if valid:
            assert not discover_verified_hf_model(release, budget=invocation_budget(client, requests=2, seconds=4))
    product.refresh_from_db()
    assert len(requests) == (2 if valid else 1)
    mappings = models.SourceSubjectMapping.objects.filter(source_id="hf", purpose="catalog", subject__product=product)
    if valid:
        mapping = mappings.get()
        assert product.repo_id == mapping.external_identifier == current
        assert "aliases" not in mapping.identifier_metadata
        assert list(
            models.ProductAlias.objects.filter(
                product=product,
                source_subject_mapping=mapping,
                alias_kind=models.ProductAlias.AliasKind.PROVIDER_SLUG,
                trust_status=models.ProductAlias.TrustStatus.CONFIRMED,
            ).values_list("alias", flat=True)
        ) == [old]
        assert models.Product.objects.filter(brand=brand).count() == 1
    else:
        assert product.repo_id is None and not mappings.exists()
