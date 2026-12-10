"""Regression net for Milestone 2 Phase 2A (Path 2 ChartEngine metric handoff)."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

import pytest
from django.core.cache.backends.locmem import LocMemCache
from django.db import connection, connections, transaction
from django.test import RequestFactory
from django.utils import timezone
from redis.exceptions import RedisError

from core.benchmark_metric_identity import (
    configure_collection,
    register_definitions,
)
from core.benchmark_metric_store import commit_prepared_rows, prepare_rows
from core.chart_engine import (
    ChartRequest,
    ReleaseAnchor,
    _semantic_definition_signature,
    build_single_brand_chart,
)
from core.collection_identity import catalog_fallback_state, review_catalog_mapping
from core.collection_jobs import register_job, set_job_state
from core.collection_state import claim_job, fenced_run, finish_run
from core.measurement_taxonomy import configure_taxonomy, resolve_subject_id
from core.models import (
    Account,
    Brand,
    BrandAccount,
    CollectionJob,
    CollectionObservation,
    CollectionRun,
    Company,
    CompanyAccount,
    DataSource,
    EventDossier,
    EventKind,
    MetricValue,
    Post,
    PostBrandProduct,
    PostSubjectAttribution,
    Product,
    ProductAlias,
    ProductType,
    Role,
    SourceMetric,
    SourceSubjectMapping,
)
from core.release_chart_collection import _catalog_recipe
from monitor import pulse_views, single_brand_chart
from tests.test_event_dossiers import dossier as make_dossier
from tests.test_geolocation_access import (
    serving_login,  # noqa: F401 -- production-style PostgreSQL role
)


def admit_catalog_mapping(spec: dict) -> SourceSubjectMapping:
    subject_id = resolve_subject_id(spec["subject"]["kind"], spec["subject"]["key"])
    from core.models import MeasurementSubject

    subject, _ = MeasurementSubject.objects.get_or_create(
        pk=subject_id,
        defaults={
            "subject_kind": spec["subject"]["kind"],
            "product_id": spec["subject"]["key"],
        },
    )
    account = Account.objects.get(pk=spec["publisher_account_key"])
    return review_catalog_mapping(
        source=DataSource.objects.get(pk=spec["source"]),
        subject=subject,
        external_identifier=spec["external_identifier"],
        source_subject_kind=spec["source_subject_kind"],
        identifier_scope=spec["identifier_scope"],
        publisher_account=account,
        role=spec["role"],
        version_selector=spec.get("version_selector") or ("v1" if spec["role"] == "family_repository" else None),
        evidence_url=spec["evidence_url"],
        reviewed_by=spec["reviewed_by"],
        identity_snapshot={"role": spec["role"], "publisher_account_key": str(account.pk)},
        identifier_metadata=spec.get("identifier_metadata") or {"role": spec["role"]},
    )


def _llm_type():
    pt, _ = ProductType.objects.get_or_create(
        code="model-llm", defaults={"label": "LLM model"}
    )
    return pt


def _setup_brand_and_publisher(slug: str, source_id: str, native_account: str):
    Role.objects.get_or_create(key="official")
    company, _ = Company.objects.get_or_create(nickname=f"co-{slug}")
    brand, _ = Brand.objects.get_or_create(
        nickname=f"br-{slug}", defaults={"display_name": f"Brand {slug}"}
    )
    account, _ = Account.objects.get_or_create(
        data_source_id=source_id,
        normalized_identifier=native_account.casefold(),
        account_kind="organization",
        defaults={"external_identifier": native_account, "display_name": native_account},
    )
    CompanyAccount.objects.get_or_create(
        company=company,
        account=account,
        role_id="official",
        defaults={"ownership_confirmed": True},
    )
    BrandAccount.objects.get_or_create(
        brand=brand, account=account, role_id="official"
    )
    return company, brand, account


def _record_unmapped_observation(
    *,
    source_id: str,
    metric_key: str,
    metric_version: int = 1,
    source_identifier: str,
    source_subject_kind: str,
    day: date,
    value: int | float,
    config_key: str = "",
    category_key: str = "",
    product: Product | None = None,
    window_start_basis: str | None = "adapter_supplied",
    window_end_basis: str | None = "adapter_supplied",
):
    register_definitions()
    sm = SourceMetric.objects.get(
        source_id=source_id, metric_key=metric_key, version=metric_version
    )
    job = register_job(
        job_key=f"test-unmapped:{source_id}:{uuid4().hex[:8]}",
        source=DataSource.objects.get(pk=source_id),
        purpose="catalog",
        operation="model_inventory",
        mode="manual",
        definition={
            "version": 1,
            "scope": {},
            "schedule": {"kind": "manual", "driver": "manual"},
            "budgets": {"requests": 1, "seconds": 60, "bytes": 100000, "items": 100},
        },
    )
    set_job_state(job.pk, "ready")
    obs_time = datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(hours=12)
    claim = claim_job(job.pk, typed=True)
    with fenced_run(claim) as (_, run):
        obs = CollectionObservation.objects.create(
            run=run,
            mapping=None,
            product=product,
            source_identifier=source_identifier,
            source_subject_kind=source_subject_kind,
            observation_key=uuid4().hex + uuid4().hex,
            observation_kind="publication_row" if source_id in {"arena", "openrouter"} else "repository",
            status="ok",
            observed_at=obs_time,
            config_key=config_key,
            category_key=category_key,
            published_date=day if source_id == "arena" else None,
            publication_precision="date" if source_id == "arena" else "unknown",
            archive_snapshot_date=day if source_id in {"hf", "github"} else None,
        )
        mv_kwargs = {
            "observation": obs,
            "source_metric": sm,
        }
        if sm.value_kind == "integer":
            mv_kwargs["integer_value"] = Decimal(str(value))
        else:
            mv_kwargs["float_value"] = float(value)
        if source_id in {"openrouter", "opencode"}:
            start_dt = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
            mv_kwargs.update(
                temporal_status="exact",
                source_timezone_reference_id="UTC",
                window_start_at=start_dt,
                window_end_at=start_dt + timedelta(days=1),
                period_label_date=day,
                window_start_basis=window_start_basis,
                window_end_basis=window_end_basis,
            )
        else:
            mv_kwargs.update(
                temporal_status="date_only",
                as_of_date=day,
            )
        mv = MetricValue.objects.create(**mv_kwargs)
        CollectionRun.objects.filter(pk=run.pk).update(
            status="success", completed_at=obs_time, source_as_of=obs_time
        )
    return obs, mv


def _chart_request(product_key, anchor_day, *, history_mode="hindsight", dossier_id=None, pulse=False):
    start_dt = datetime.combine(anchor_day - timedelta(days=2), datetime.min.time(), tzinfo=UTC)
    end_dt = datetime.combine(anchor_day + timedelta(days=5), datetime.min.time(), tzinfo=UTC)
    cutoff = datetime.combine(anchor_day + timedelta(days=6), datetime.min.time(), tzinfo=UTC)
    return ChartRequest(
        target=ReleaseAnchor(
            product_key=product_key,
            date=anchor_day,
            source="caller-supplied",
            dossier_id=dossier_id,
            pulse=pulse,
        ),
        start=start_dt,
        end=end_dt,
        cutoff=cutoff,
        history_mode=history_mode,
    )


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_path2_catalog_fallback_serves_dedicated_sources_and_blocks_strict_and_non_dedicated():
    register_definitions()
    DataSource.objects.filter(pk__in=["hf", "github", "arena", "openrouter", "opencode"]).update(enabled=True)
    anchor = date(2026, 11, 10)
    _, brand, gh_acc = _setup_brand_and_publisher("p2cat", "github", "p2lab-gh")
    _, _, or_acc = _setup_brand_and_publisher("p2cat", "openrouter", "p2lab-or")
    _, _, ar_acc = _setup_brand_and_publisher("p2cat", "arena", "p2lab-ar")

    product = Product.objects.create(
        display_name="Path2 Model X",
        brand=brand,
        product_type=_llm_type(),
        hf_type="model",
    )
    shared_product = Product.objects.create(
        display_name="Path2 Family Model",
        brand=brand,
        product_type=_llm_type(),
        hf_type="model",
    )

    # Dedicated GitHub, OpenRouter, Arena catalog mappings (ZERO purpose="metric" rows!)
    admit_catalog_mapping(
        {
            "source": "github",
            "source_subject_kind": "repository",
            "identifier_scope": "repository_id",
            "external_identifier": "99001122",
            "subject": {"kind": "product", "key": str(product.product_key)},
            "publisher_account_key": str(gh_acc.pk),
            "role": "dedicated_product",
            "reviewed_by": "test-reviewer",
            "evidence_url": "https://github.com/p2lab/model-x",
        }
    )
    admit_catalog_mapping(
        {
            "source": "openrouter",
            "source_subject_kind": "model",
            "identifier_scope": "rankings_permaslug",
            "external_identifier": "p2lab/model-x",
            "subject": {"kind": "product", "key": str(product.product_key)},
            "publisher_account_key": str(or_acc.pk),
            "role": "dedicated_model",
            "reviewed_by": "test-reviewer",
            "evidence_url": "https://openrouter.ai/models/p2lab/model-x",
        }
    )
    admit_catalog_mapping(
        {
            "source": "arena",
            "source_subject_kind": "model",
            "identifier_scope": "arena_model_name",
            "external_identifier": "p2lab-model-x",
            "subject": {"kind": "product", "key": str(product.product_key)},
            "publisher_account_key": str(ar_acc.pk),
            "role": "dedicated_model",
            "reviewed_by": "test-reviewer",
            "evidence_url": "https://lmarena.ai/leaderboard",
        }
    )
    # Non-dedicated GitHub family_repository on shared_product MUST be rejected!
    admit_catalog_mapping(
        {
            "source": "github",
            "source_subject_kind": "repository",
            "identifier_scope": "repository_id",
            "external_identifier": "99009999",
            "subject": {"kind": "product", "key": str(shared_product.product_key)},
            "publisher_account_key": str(gh_acc.pk),
            "role": "family_repository",
            "reviewed_by": "test-reviewer",
            "evidence_url": "https://github.com/p2lab/monorepo",
        }
    )

    _record_unmapped_observation(
        source_id="github",
        metric_key="stars",
        source_identifier="99001122",
        source_subject_kind="repository",
        day=anchor + timedelta(days=1),
        value=4200,
    )
    _record_unmapped_observation(
        source_id="github",
        metric_key="stars",
        source_identifier="99009999",
        source_subject_kind="repository",
        day=anchor + timedelta(days=1),
        value=88888,
    )
    _record_unmapped_observation(
        source_id="openrouter",
        metric_key="total_tokens",
        source_identifier="p2lab/model-x",
        source_subject_kind="model",
        day=anchor + timedelta(days=1),
        value=1234567,
    )
    _record_unmapped_observation(
        source_id="arena",
        metric_key="rating",
        source_identifier="p2lab-model-x",
        source_subject_kind="model",
        day=anchor + timedelta(days=1),
        value=1385.5,
        config_key="text",
        category_key="overall",
    )

    # Hindsight mode serves all three dedicated catalog fallback series!
    hindsight = build_single_brand_chart(
        _chart_request(product.product_key, anchor, history_mode="hindsight"),
        start_day=-2,
        end_day=5,
        cache_catalog_states=True,
    )
    by_key = {line["key"]: line for line in hindsight["lines"]}
    assert by_key["github:stars"]["status"] == "available"
    assert any(p["raw"] == 4200 for p in by_key["github:stars"]["points"])
    assert by_key["openrouter:total_tokens"]["status"] == "available"
    assert any(p["raw"] == 1234567 for p in by_key["openrouter:total_tokens"]["points"])
    assert by_key["arena:rating"]["status"] == "available"
    assert any(p["raw"] == 1385.5 for p in by_key["arena:rating"]["points"])
    assert any(k.startswith("catalog:") for k, _ in hindsight["_release_catalog_states"])

    # Strict mode MUST NOT use hindsight catalog fallback!
    strict = build_single_brand_chart(
        _chart_request(product.product_key, anchor, history_mode="strict"),
        start_day=-2,
        end_day=5,
    )
    strict_by_key = {line["key"]: line for line in strict["lines"]}
    assert strict_by_key["github:stars"]["status"] == "mapping_unavailable"
    assert strict_by_key["openrouter:total_tokens"]["status"] == "mapping_unavailable"

    # Non-dedicated GitHub family_repository MUST be blocked with non_dedicated_mapping diagnostic!
    shared_chart = build_single_brand_chart(
        _chart_request(shared_product.product_key, anchor, history_mode="hindsight"),
        start_day=-2,
        end_day=5,
    )
    shared_gh = next(line for line in shared_chart["lines"] if line["key"] == "github:stars")
    assert shared_gh["status"] == "mapping_unavailable"
    assert shared_gh["unavailable_reason"] == "non_dedicated_mapping"
    assert all(p["raw"] is None for p in shared_gh["points"])


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_path2_hf_repo_id_fallback_and_negative_guards():
    register_definitions()
    DataSource.objects.filter(pk="hf").update(enabled=True)
    anchor = date(2026, 11, 12)

    # 1. Unique public HF model product (ZERO SourceSubjectMappings)
    # Match real production HF flow storage: period_label_date set, as_of_date/archive_snapshot_date NULL
    good = Product.objects.create(
        display_name="Unique HF Model",
        repo_id="UniqueOrg/Unique-Model-7B",
        hf_type="model",
        product_type=_llm_type(),
        private=False,
        disabled=False,
    )
    obs_hf, mv_hf = _record_unmapped_observation(
        source_id="hf",
        metric_key="downloads",
        metric_version=2,
        source_identifier="UniqueOrg/Unique-Model-7B",
        source_subject_kind="repository",
        day=anchor + timedelta(days=1),
        value=54321,
    )
    CollectionObservation.objects.filter(pk=obs_hf.pk).update(archive_snapshot_date=None)
    MetricValue.objects.filter(pk=mv_hf.pk).update(
        as_of_date=None, as_of_at=None, period_label_date=anchor + timedelta(days=1)
    )
    res = build_single_brand_chart(
        _chart_request(good.product_key, anchor, history_mode="hindsight"),
        start_day=-2,
        end_day=5,
        cache_catalog_states=True,
    )
    hf_line = next(line for line in res["lines"] if line["key"] == "hf:downloads")
    assert hf_line["status"] == "available"
    assert hf_line["identifier"] == "UniqueOrg/Unique-Model-7B"
    assert any(p["raw"] == 54321 for p in hf_line["points"])
    assert (f"repo:{good.product_key}", "hf:UniqueOrg/Unique-Model-7B") in res["_release_catalog_states"]

    # 2. Private product MUST be rejected
    priv = Product.objects.create(
        display_name="Private HF Model",
        repo_id="PrivOrg/Secret-7B",
        hf_type="model",
        product_type=_llm_type(),
        private=True,
    )
    _record_unmapped_observation(
        source_id="hf",
        metric_key="downloads",
        metric_version=1,
        source_identifier="PrivOrg/Secret-7B",
        source_subject_kind="repository",
        day=anchor + timedelta(days=1),
        value=999,
    )
    priv_res = build_single_brand_chart(
        _chart_request(priv.product_key, anchor, history_mode="hindsight"),
        start_day=-2,
        end_day=5,
    )
    priv_hf = next(line for line in priv_res["lines"] if line["key"] == "hf:downloads")
    assert priv_hf["status"] == "mapping_unavailable"

    # 3. repo_id mapped to a different product in SourceSubjectMapping MUST be rejected as mapping_ambiguous
    _, brand_hf, hf_acc = _setup_brand_and_publisher("dupcheck", "hf", "DupOrg")
    dup1 = Product.objects.create(
        display_name="Dup HF 1",
        repo_id="DupOrg/Shared-Model",
        hf_type="model",
        product_type=_llm_type(),
    )
    other_prod = Product.objects.create(
        display_name="Other HF Owner",
        brand=brand_hf,
        hf_type="model",
        product_type=_llm_type(),
    )
    admit_catalog_mapping(
        {
            "source": "hf",
            "source_subject_kind": "repository",
            "identifier_scope": "model",
            "external_identifier": "DupOrg/Shared-Model",
            "subject": {"kind": "product", "key": str(other_prod.product_key)},
            "publisher_account_key": str(hf_acc.pk),
            "role": "dedicated_model",
            "reviewed_by": "test-reviewer",
            "evidence_url": "https://huggingface.co/DupOrg/Shared-Model",
        }
    )
    _record_unmapped_observation(
        source_id="hf",
        metric_key="downloads",
        metric_version=1,
        source_identifier="DupOrg/Shared-Model",
        source_subject_kind="repository",
        day=anchor + timedelta(days=1),
        value=7777,
    )
    dup_res = build_single_brand_chart(
        _chart_request(dup1.product_key, anchor, history_mode="hindsight"),
        start_day=-2,
        end_day=5,
    )
    dup_hf = next(line for line in dup_res["lines"] if line["key"] == "hf:downloads")
    assert dup_hf["status"] == "mapping_ambiguous"
    assert all(p["raw"] is None for p in dup_hf["points"])


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_v1_v2_source_metric_semantic_equivalence_admits_v1_rows_for_v2_contract():
    register_definitions()
    sm_v1 = SourceMetric.objects.get(source_id="hf", metric_key="downloads", version=1)
    sm_v2 = SourceMetric.objects.get(source_id="hf", metric_key="downloads", version=2)
    assert sm_v1.required is True and sm_v2.required is False
    assert _semantic_definition_signature(sm_v1) == _semantic_definition_signature(sm_v2)

    sm_ar_v1 = SourceMetric.objects.get(source_id="arena", metric_key="vote_count", version=1)
    sm_ar_v2 = SourceMetric.objects.get(source_id="arena", metric_key="vote_count", version=2)
    assert _semantic_definition_signature(sm_ar_v1) == _semantic_definition_signature(sm_ar_v2)

    # Confirm different metric_key / unit has a distinct semantic signature
    sm_likes = SourceMetric.objects.get(source_id="hf", metric_key="likes", version=1)
    assert _semantic_definition_signature(sm_v1) != _semantic_definition_signature(sm_likes)


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_discussion_includes_brandless_unattributed_posts_and_product_aliases():
    from tests.test_release_chart_handoff import confirmed

    anchor = date(2026, 11, 15)
    product, dossier, _, _ = confirmed(anchor)
    Product.objects.filter(pk=product.pk).update(brand=None, product_type=_llm_type())
    product.refresh_from_db()
    Brand.objects.get_or_create(
        nickname="_unattributed", defaults={"display_name": "Unattributed"}
    )
    from core.models import MeasurementSubject

    subject_id = resolve_subject_id("product", product.product_key)
    MeasurementSubject.objects.get_or_create(
        pk=subject_id,
        defaults={"subject_kind": "product", "product_id": product.product_key},
    )

    # Confirmed alias (before cutoff), observed-only alias (must be ignored), post-cutoff alias (must be ignored)
    a1 = ProductAlias.objects.create(
        product=product,
        alias="EsoNine",
        normalized_alias="esonine",
        alias_kind=ProductAlias.AliasKind.MANUAL_ALIAS,
        trust_status=ProductAlias.TrustStatus.CONFIRMED,
        policy_version="test-v1",
    )
    a2 = ProductAlias.objects.create(
        product=product,
        alias="UnverifiedNick",
        normalized_alias="unverifiednick",
        alias_kind=ProductAlias.AliasKind.RUNTIME_OBSERVED,
        trust_status=ProductAlias.TrustStatus.OBSERVED,
        policy_version="test-v1",
    )
    ProductAlias.objects.filter(pk__in=[a1.pk, a2.pk]).update(
        created_at=datetime(2026, 11, 14, tzinfo=UTC)
    )

    p1 = Post.objects.create(
        tweet_id="m2a-brandless-1",
        created_at=datetime(2026, 11, 16, 10, 0, tzinfo=UTC),
    )
    PostBrandProduct.objects.create(
        post=p1,
        brand_id="_unattributed",
        product=product,
        observed_name="EsotericModel-9B",
        source_evidence={"kind": "direct"},
        verification_policy_version="v1",
        created_at=datetime(2026, 11, 16, 10, 0, tzinfo=UTC),
    )
    p2 = Post.objects.create(
        tweet_id="m2a-alias-2",
        created_at=datetime(2026, 11, 16, 12, 0, tzinfo=UTC),
    )
    taxonomy = configure_taxonomy(
        {
            "reviewed_by": "test",
            "subjects": [{"kind": "product", "key": str(product.product_key)}],
        }
    )
    from core.product_preview_names import POLICY as preview_policy

    PostSubjectAttribution.objects.create(
        post=p2,
        subject_id=subject_id,
        taxonomy_version=taxonomy,
        assertion_key=uuid4().hex + uuid4().hex,
        attribution_kind="direct_mention",
        observed_name="EsoNine",
        policy_version=preview_policy,
        evidence={"match": "alias"},
        created_at=datetime(2026, 11, 16, 12, 0, tzinfo=UTC),
    )
    p3 = Post.objects.create(
        tweet_id="m2a-unverified-3",
        created_at=datetime(2026, 11, 16, 14, 0, tzinfo=UTC),
    )
    PostSubjectAttribution.objects.create(
        post=p3,
        subject_id=subject_id,
        taxonomy_version=taxonomy,
        assertion_key=uuid4().hex + uuid4().hex,
        attribution_kind="direct_mention",
        observed_name="UnverifiedNick",
        policy_version=preview_policy,
        evidence={"match": "alias"},
        created_at=datetime(2026, 11, 16, 14, 0, tzinfo=UTC),
    )

    from core.release_chart_handoff import resolve_pulse_chart_release

    cutoff = timezone.now() + timedelta(hours=1)
    qualified = resolve_pulse_chart_release(dossier.pk, cutoff=cutoff)
    res = build_single_brand_chart(
        ChartRequest(
            target=ReleaseAnchor.from_qualified(qualified, pulse=True),
            start=datetime.combine(anchor - timedelta(days=2), datetime.min.time(), tzinfo=UTC),
            end=datetime.combine(anchor + timedelta(days=5), datetime.min.time(), tzinfo=UTC),
            cutoff=cutoff,
            history_mode="hindsight",
        ),
        start_day=-2,
        end_day=5,
    )
    by_key = {line["key"]: line for line in res["lines"]}
    assert by_key["discussion:posts"]["status"] == "brand_unavailable"
    assert "discussion:product_posts" in by_key
    prod_line = by_key["discussion:product_posts"]
    assert prod_line["status"] == "available"
    day1 = next(p for p in prod_line["points"] if p["day"] == 1)
    # p1 (_unattributed edge) + p2 (confirmed ProductAlias "EsoNine"), excluding p3 (observed-only)
    assert day1["raw"] == 2


def test_pulse_views_can_open_chart_requires_non_conflicting_product_key():
    pending_row = {
        "review_state": "pending",
        "intake_outcome": "product_release",
        "release_dates": [],
        "novelty": "new_release",
        "product_key": None,
        "identity_conflict": False,
        "category": "model-llm",
        "category_source": "saved_finding",
        "reported_categories": [],
        "category_conflict": False,
        "discovered_at": datetime(2026, 12, 10, 1, 0, tzinfo=UTC),
        "claims": [],
        "sources": [],
    }
    assert pulse_views._card(pending_row)["can_open_chart"] is False

    conflict_row = {**pending_row, "product_key": str(uuid4()), "identity_conflict": True}
    assert pulse_views._card(conflict_row)["can_open_chart"] is False

    ready_row = {**pending_row, "product_key": str(uuid4()), "identity_conflict": False}
    assert pulse_views._card(ready_row)["can_open_chart"] is True


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_openrouter_legacy_null_window_start_basis_adopted_without_relaxing_conflicts():
    register_definitions()
    DataSource.objects.filter(pk="openrouter").update(enabled=True)
    _, brand, or_acc = _setup_brand_and_publisher("orlegacy", "openrouter", "orlegacy-pub")
    product = Product.objects.create(
        display_name="OR Legacy Model",
        brand=brand,
        product_type=_llm_type(),
    )
    taxonomy = configure_taxonomy(
        {
            "reviewed_by": "test",
            "subjects": [{"kind": "product", "key": str(product.product_key)}],
        }
    )
    contract = configure_collection(
        {
            "reviewed_by": "test",
            "taxonomy_version": str(taxonomy.pk),
            "mappings": [],
            "source_configuration": {
                "openrouter": {
                    "metrics": ["total_tokens"],
                    "publication_provenance": {
                        "dataset_id": "openrouter/rankings-daily",
                        "reviewed_by": "test",
                        "source_url": "https://openrouter.ai/rankings",
                    },
                }
            },
            "methodology": {"aggregation": "fixed_cohort"},
        },
        eligibility_policy="source-statistics-v1",
    )
    job = register_job(
        job_key=f"or-legacy:{uuid4().hex[:8]}",
        source=DataSource.objects.get(pk="openrouter"),
        contract=contract,
        purpose="metric",
        operation="collect_metrics",
        mode="manual",
        definition={
            "version": 1,
            "scope": {},
            "schedule": {"kind": "manual", "driver": "manual"},
            "budgets": {"requests": 1, "seconds": 60, "bytes": 100000, "items": 100},
        },
    )
    set_job_state(job.pk, "ready")
    payload = {
        "status": "ok",
        "meta": {"version": "v1"},
        "rows": [
            {
                "date": "2026-11-01",
                "model_permaslug": "orlegacy/model-1",
                "total_tokens": "500000",
                "_source_metadata": {"projection_kind": "source-statistics-v1"},
            }
        ],
    }
    claim1 = claim_job(job.pk, typed=True)
    with fenced_run(claim1) as (_, run1):
        prepared1 = prepare_rows(contract, "openrouter", payload)
        assert prepared1[0][1], prepared1[0][0]["source_metadata"]
        obs1, _ = commit_prepared_rows(run1, prepared1, reuse_snapshots=True)
        finish_run(claim1, status="success", typed=True, physical_accounting_complete=True, request_count=1, selected_count=1, success_count=1)

    # Simulate pre-0099 NULL provenance columns on the committed MetricValue
    mv = obs1[0].values.get()
    MetricValue.objects.filter(pk=mv.pk).update(
        window_start_basis=None, window_end_basis=None
    )

    # Replaying identical numeric value & timing MUST succeed and adopt "adapter_supplied"
    claim2 = claim_job(job.pk, typed=True)
    with fenced_run(claim2) as (_, run2):
        prepared2 = prepare_rows(contract, "openrouter", payload)
        commit_prepared_rows(run2, prepared2, reuse_snapshots=True)
        finish_run(claim2, status="success", typed=True, physical_accounting_complete=True, request_count=1, selected_count=1, success_count=1)
    mv.refresh_from_db()
    assert mv.window_start_basis == "adapter_supplied"
    assert mv.window_end_basis == "adapter_supplied"

    # Replaying a DIFFERENT numeric value MUST still raise immutable snapshot conflict
    bad_payload = {
        **payload,
        "rows": [{**payload["rows"][0], "total_tokens": "999999"}],
    }
    claim3 = claim_job(job.pk, typed=True)
    with fenced_run(claim3) as (_, run3):
        prepared3 = prepare_rows(contract, "openrouter", bad_payload)
        with pytest.raises(ValueError, match="immutable numeric snapshot conflict: integer_value"):
            commit_prepared_rows(run3, prepared3, reuse_snapshots=True)
        finish_run(claim3, status="failed", typed=True, physical_accounting_complete=True, request_count=1, selected_count=1, success_count=0)

    # Replaying a conflicting NON-NULL provenance basis MUST still raise conflict
    MetricValue.objects.filter(pk=mv.pk).update(window_start_basis="manual_override")
    claim4 = claim_job(job.pk, typed=True)
    with fenced_run(claim4) as (_, run4):
        prepared4 = prepare_rows(contract, "openrouter", payload)
        with pytest.raises(ValueError, match="immutable numeric snapshot conflict: window_start_basis"):
            commit_prepared_rows(run4, prepared4, reuse_snapshots=True)
        finish_run(claim4, status="failed", typed=True, physical_accounting_complete=True, request_count=1, selected_count=1, success_count=0)


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_arena_catalog_recipe_defaults_to_text_overall_when_source_fields_absent():
    register_definitions()
    _, brand, ar_acc = _setup_brand_and_publisher("ardef", "arena", "ardef-pub")
    product = Product.objects.create(
        display_name="Arena Default Model",
        brand=brand,
        product_type=_llm_type(),
    )
    mapping = admit_catalog_mapping(
        {
            "source": "arena",
            "source_subject_kind": "model",
            "identifier_scope": "arena_model_name",
            "external_identifier": "ardef-model-v1",
            "subject": {"kind": "product", "key": str(product.product_key)},
            "publisher_account_key": str(ar_acc.pk),
            "role": "dedicated_model",
            "reviewed_by": "test-reviewer",
            "evidence_url": "https://lmarena.ai/leaderboard",
        }
    )
    recipe = _catalog_recipe(mapping)
    assert recipe["configuration"]["config"] == "text"
    assert recipe["mapping"]["identifier_metadata"]["category"] == "overall"


def test_per_product_locks_allow_parallel_different_products_and_redis_fails_open(monkeypatch):
    monkeypatch.setattr(single_brand_chart, "cache", LocMemCache("m2a-parallel", {}))
    single_brand_chart._PRODUCT_LOCKS.clear()
    single_brand_chart._LAST_BUILD_FINISHED_BY_PRODUCT.clear()
    monkeypatch.setattr(single_brand_chart, "_CHART_BUILD_INTERVAL_SECONDS", 3)

    # Simulate broken Redis to verify fail-open to local cache/locks
    broken_redis = Mock()
    broken_redis.get.side_effect = RedisError("connection refused")
    broken_redis.set.side_effect = RedisError("connection refused")
    monkeypatch.setattr(single_brand_chart, "_shared_redis", lambda: broken_redis)

    p1 = SimpleNamespace(product_key=UUID("11111111-1111-4111-8111-111111111111"))
    p2 = SimpleNamespace(product_key=UUID("22222222-2222-4222-8222-222222222222"))
    by_key = {p1.product_key: p1, p2.product_key: p2}
    monkeypatch.setattr(
        single_brand_chart,
        "_public_products",
        lambda: SimpleNamespace(
            filter=lambda **kwargs: SimpleNamespace(first=lambda: by_key.get(kwargs.get("product_key")))
        ),
    )

    p1_started, p2_started, release = Event(), Event(), Event()

    def build(req):
        if req.target.product_key == p1.product_key:
            p1_started.set()
            assert p2_started.wait(timeout=3)
            release.set()
        else:
            p2_started.set()
            assert release.wait(timeout=3)
        return {"product": {"key": str(req.target.product_key)}, "lines": [], "notes": []}

    monkeypatch.setattr(single_brand_chart, "_calculate_chart", build)
    factory = RequestFactory()
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(
            single_brand_chart.chart,
            factory.get("/general/chart/", {"product": str(p1.product_key), "release_date": "2026-11-10"}),
        )
        f2 = pool.submit(
            single_brand_chart.chart,
            factory.get("/general/chart/", {"product": str(p2.product_key), "release_date": "2026-11-10"}),
        )
        r1 = f1.result(timeout=5)
        r2 = f2.result(timeout=5)
    assert r1.status_code == 200
    assert r2.status_code == 200


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_path2_fallback_runs_under_serving_role_and_uses_idx_obs_native_chart(serving_login):
    register_definitions()
    DataSource.objects.filter(pk="hf").update(enabled=True)
    anchor = date(2026, 11, 20)
    product = Product.objects.create(
        display_name="Serving Role HF Model",
        repo_id="ServeOrg/Serve-Model-1B",
        hf_type="model",
        product_type=_llm_type(),
    )
    _record_unmapped_observation(
        source_id="hf",
        metric_key="downloads",
        metric_version=1,
        source_identifier="ServeOrg/Serve-Model-1B",
        source_subject_kind="repository",
        day=anchor + timedelta(days=1),
        value=3210,
    )

    # Verify PostgreSQL query plan uses idx_obs_native_chart (disable seqscan inside atomic block)
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL enable_seqscan = off")
            cursor.execute(
                """
                EXPLAIN
                SELECT co.id
                FROM collection_observations co
                WHERE co.mapping_id IS NULL
                  AND co.source_subject_kind = 'repository'
                  AND co.source_identifier IN ('ServeOrg/Serve-Model-1B')
                """
            )
            plan = "\n".join(row[0] for row in cursor.fetchall())
    assert "idx_obs_native_chart" in plan

    # Verify serving role (SELECT-only) builds the Path 2 fallback chart cleanly
    serving, *_ = serving_login
    with patch.object(connections["default"], "connection", serving):
        res = build_single_brand_chart(
            _chart_request(product.product_key, anchor, history_mode="hindsight"),
            start_day=-2,
            end_day=5,
            cache_catalog_states=True,
        )
    hf_line = next(line for line in res["lines"] if line["key"] == "hf:downloads")
    assert hf_line["status"] == "available"
    assert any(p["raw"] == 3210 for p in hf_line["points"])
