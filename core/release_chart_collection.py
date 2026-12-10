"""Connect a qualified Pulse release to existing reviewed product measurement jobs."""

import logging
from contextlib import contextmanager
from datetime import UTC, datetime, time, timedelta
from itertools import groupby, zip_longest

import httpx
from django.conf import settings
from django.contrib.postgres.aggregates import BoolOr
from django.db import connection
from django.db.models import Exists, F, Max, Min, OuterRef, Q, Value, Window
from django.db.models.functions import Lower, Replace, RowNumber, Substr
from django.utils import timezone

from core.event_dossiers import unbound_review_q
from core.benchmark_metric_identity import SOURCE_STATISTICS_POLICY
from core.collection_budgets import (
    PlanningDeadline,
    bounded_planning,
    invocation_budget,
)
from core.collection_identity import (
    RELEASE_IDENTIFIER_SCOPES,
    dedicated_product_mapping,
    release_metric_mapping_is_current,
    unapproved_release_metric_draft,
)
from core.collection_jobs import register_job, set_job_state
from core.collection_scheduling import (
    dispatch_due,
    metric_authority,
    take_metric_authority,
)
from core.measurement_taxonomy import digest, require
from core.models import (
    CollectionJob,
    EventDossier,
    EventDossierClaim,
    EventDossierClaimCollectionJob,
    MetricValue,
    Product,
    SourceSubjectMapping,
)
from core.product_release_findings import MODEL_CATEGORIES
from core.release_chart_handoff import (
    lock_pulse_chart_release,
    resolve_catalog_release,
    resolve_pulse_chart_release,
    resolve_release,
)

# GitHub statistics are already collected through catalog/release observations and
# their dedicated projection worker. They are not a direct numeric HTTP adapter.
DIRECT_SOURCES = ("hf", "openrouter", "opencode", "arena")
FRESH_READING_WINDOW = timedelta(minutes=15)
# One cold release can need X, the publisher article, model identity and a measurement.
RELEASE_REQUEST_LIMIT = 4
CATALOG_REQUEST_LIMIT = 8


def _contract_from_recipe(recipe, product, reviewed_by):
    from core.benchmark_metric_identity import configure_collection
    from core.measurement_taxonomy import configure_taxonomy, resolve_subject_id

    reviewed_by = recipe.get("reviewed_by") or reviewed_by
    taxonomy = configure_taxonomy(
        {
            "reviewed_by": reviewed_by,
            "subjects": [{"kind": "product", "key": str(product.product_key)}],
        }
    )
    row = recipe["mapping"]
    return configure_collection(
        {
            "reviewed_by": reviewed_by,
            "taxonomy_version": str(taxonomy.pk),
            "mappings": [
                {
                    **row,
                    "subject_id": str(
                        resolve_subject_id("product", product.product_key)
                    ),
                }
            ],
            "source_configuration": {row["source"]: recipe["configuration"]},
            "methodology": recipe["methodology"],
        }
    )


def _catalog_recipe(mapping, *, coordinate=None):
    from urllib.parse import urlsplit

    from core.chart_engine import SINGLE_BRAND_METRICS
    from core.collection_identity import (
        qualified_catalog_ownership,
    )

    source = mapping.source_id
    require(
        source in DIRECT_SOURCES
        and mapping.identifier_scope_code == RELEASE_IDENTIFIER_SCOPES[source]
        and dedicated_product_mapping(mapping),
        "catalog mapping does not establish the measurement endpoint",
    )
    require(
        mapping.publisher_account_id
        and qualified_catalog_ownership(mapping.publisher_account, mapping.subject),
        "confirmed catalog publisher required",
    )
    metadata = {
        "role": mapping.identity_snapshot["role"],
        "release_catalog": {
            "mapping_hash": mapping.mapping_hash,
            "publisher_account_key": str(mapping.publisher_account_id),
        },
    }
    if source == "arena":
        fields = (
            coordinate or mapping.identifier_metadata.get("release_endpoint", {})
        ).get("source_fields", {})
        metadata["release_endpoint"] = {
            "source_fields": {
                k: fields[k]
                for k in ("config", "category", "board", "reasoning", "model_name")
                if k in fields
            }
        }
    configuration = {
        "scheduling_enabled": True,
        "metrics": [key for src, key, _, _ in SINGLE_BRAND_METRICS if src == source],
    }
    scope = ""
    fields = (
        coordinate or mapping.identifier_metadata.get("release_endpoint", {})
    ).get("source_fields", {})
    if source == "hf":
        from core.data_source_backfill_hf import catalog_repo_creation

        creation = catalog_repo_creation(
            mapping.subject, mapping.external_identifier, mapping.publisher_account_id
        )
        metadata["archive_row_key"] = creation["hf_archive_row_id"]
        ref = mapping.identifier_metadata.get("release_endpoint") or {}
        metadata["release_catalog"]["hf_receipt"] = digest(
            [
                ref.get("archive_sha256"),
                ref.get("selector"),
                ref.get("url"),
            ]
        )
        configuration["metric_versions"] = {"downloads": 2}
        scope = "model"
    elif source == "opencode":
        from scripts.benchmark_download_collector.sources import opencode_url

        url = mapping.identifier_metadata.get("release_endpoint", {}).get("url", "")
        path = mapping.identifier_metadata.get("endpoint_path") or urlsplit(url).path
        opencode_url(path)
        metadata["endpoint_path"] = path
    elif source == "openrouter":
        configuration["completed_day_lag"] = 1
    elif source == "arena":
        config = fields.get("config") or mapping.identifier_metadata.get("config")
        if (
            not config
            and coordinate is None
            and not mapping.identifier_metadata.get("release_endpoint_coordinates")
            and mapping.identifier_scope_code == "arena_model_name"
            and fields.get("board") in (None, "", "text")
        ):
            config = "text"
        require(
            config in {"text", "text_style_control"}
            and fields.get("category", "overall") == "overall",
            "Arena board or category has no supported historical numeric adapter",
        )
        configuration.update(
            config=config,
            metric_versions={"rating_lower": 2, "rating_upper": 2, "vote_count": 2},
        )
        metadata["category"] = fields.get("category") or "overall"
    return {
        "mapping": {
            "source": source,
            "external_identifier": mapping.external_identifier,
            "identifier_scope": scope,
            "source_subject_kind": mapping.source_subject_kind,
            "evidence_url": mapping.evidence_url,
            "identifier_metadata": metadata,
            # Some provider metrics name another company's model. Publisher credentials on those
            # catalog entries attest the producer, while the numeric writer expects source accounts.
            "publisher_account_key": str(mapping.publisher_account_id)
            if source == "hf"
            else None,
        },
        "configuration": configuration,
        "methodology": {"aggregation": "fixed_cohort"},
    }


def matches_non_hf_release_recipe(subject, row, config, spec):
    """Admit a single exact release adapter without expanding the benchmark cohort."""
    source = row["source"]
    if source == "hf" or source not in DIRECT_SOURCES or len(spec["mappings"]) != 1 or set(config) != {source}:
        return False
    marker = row.get("identifier_metadata", {}).get("release_catalog")
    if not isinstance(marker, dict):
        return False
    catalog = SourceSubjectMapping.objects.filter(
        purpose="catalog", source_id=source, subject=subject,
        source_subject_kind="model",
        identifier_scope__code=RELEASE_IDENTIFIER_SCOPES[source],
        normalized_identifier=row["external_identifier"],
        mapping_hash=marker.get("mapping_hash"),
    ).select_related("publisher_account", "identifier_scope").first()
    if catalog is None:
        return False
    coordinates = catalog.identifier_metadata.get("release_endpoint_coordinates") or [None]
    if len(coordinates) != 1:
        return False
    recipe = _catalog_recipe(catalog, coordinate=coordinates[0])
    return (
        all(row.get(key) == value for key, value in recipe["mapping"].items())
        and all(config[source].get(key) == value for key, value in recipe["configuration"].items())
        and spec.get("methodology") == recipe["methodology"]
    )


def _release_page(now, *, discovery_enabled=False):
    """Rotate through dated Products. Discovery also accepts an empty crosswalk."""
    from core.chart_engine import single_brand_dates

    start, end = single_brand_dates(now.date())
    # Invert chart offsets: a release qualifies when today's UTC date lies in its chart.
    oldest = now.date() - (end - now.date())
    newest = now.date() + (now.date() - start)
    mapped = SourceSubjectMapping.objects.filter(
        source_id__in=DIRECT_SOURCES,
        subject__subject_kind="product",
    ).values("subject__product_id")
    lookup, eligible = ("__isnull", False) if discovery_enabled else ("__in", mapped)
    member = EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier_id=OuterRef(
            "event_dossier_source__event_dossier_id"
        ),
        scope_key__startswith="pulse-event-member-v1:",
        **{"reported_product__product_key" + lookup: eligible},
    )
    # Start at dated evidence instead of repeatedly scanning every release and
    # counting two separate cohorts. The full resolver still verifies the exact
    # claim, source revision, date, and product before a job can be linked.
    event = "event_dossier_source__event_dossier__"
    recent = Q(effective_date__range=(oldest, newest)) | Q(
        effective_at__gte=datetime.combine(oldest, time.min, UTC),
        effective_at__lt=datetime.combine(newest + timedelta(days=1), time.min, UTC),
    )
    candidates = (
        EventDossierClaim.objects.filter(
            **{
                event + "merged_into__isnull": True,
                event + "event_kind_reference__code": "product_release",
            },
            claim_kind_reference__code__in=[
                "announcement",
                "release_report",
                "source_stated_release",
            ],
            effective_precision__in=["day", "datetime"],
        )
        .filter(
            Q(
                **{
                    event + "current_review__review_state": "confirmed",
                    event + "current_review__product_release__product_id" + lookup: eligible,
                }
            )
            | (unbound_review_q(event + "current_review") & Exists(member))
        )
        .order_by()
        .values("event_dossier_source__event_dossier_id")
        .annotate(active=BoolOr(recent, default=False))
    )
    query, params = candidates.query.sql_with_params()
    slot = int(now.timestamp()) // 900
    with connection.cursor() as cursor:
        cursor.execute(
            f"""WITH eligible(id, active) AS ({query}), numbered AS (
                SELECT id, active, row_number() OVER (PARTITION BY active ORDER BY id) - 1 AS position,
                       count(*) OVER (PARTITION BY active) AS total,
                       CASE WHEN active THEN 8 ELSE 4 END AS size FROM eligible
            )
            SELECT id FROM numbered WHERE position / size = mod(%s, (total+size-1) / size)
            ORDER BY CASE WHEN mod(%s, 2)=0 THEN active ELSE NOT active END DESC,
                     mod(position + %s, total)""",
            (*params, slot, slot, slot),
        )
        return [row[0] for row in cursor.fetchall()]


def _source_can_retry_contract(mapping):
    if not unapproved_release_metric_draft(mapping):
        return False
    from core.benchmark_attribution import validate_use_policy

    policy = mapping.source.metadata.get("use_policy", {})
    try:
        validate_use_policy(policy)
    except (TypeError, ValueError):
        return False
    return all(policy.get(use, {}).get("status") == "allowed" for use in ("collection", "retention")) and (
        not CollectionJob.objects.filter(contract_id=mapping.contract_id, source_id=mapping.source_id).exists()
    )


def _metric_mappings(release):
    """Reuse independently reviewed contracts before deriving one from a reviewed catalog link."""
    maps = SourceSubjectMapping.objects.filter(
        subject__product_id=release.product_key,
        source_id__in=DIRECT_SOURCES,
        source__enabled=True,
    ).select_related(
        "subject__product",
        "publisher_account",
        "contract",
        "source",
        "identifier_scope",
    )
    maps = (
        maps.filter(purpose__in=["metric", "catalog"])
        .defer(
            "contract__catalog_snapshot",
            "subject__product__raw",
            "subject__product__siblings",
            "subject__product__card_data",
            "subject__product__config",
        )
        .annotate(
            rank_in_source=Window(
                RowNumber(), partition_by=[F("source_id"), F("purpose")], order_by="pk"
            )
        )
        .filter(rank_in_source__lte=101)
        .order_by("source_id", "purpose", "pk")
    )
    by_source = {}
    for (source, purpose), rows in groupby(
        maps, key=lambda row: (row.source_id, row.purpose)
    ):
        subset = list(rows)
        by_source.setdefault(source, {})[purpose] = subset
    # One oversized table (often Arena boards) must not hide a small,
    # independent reviewed provider mapping for the same Product.
    metric, catalog = [], []
    for group in by_source.values():
        if any(len(rows) > 100 for rows in group.values()):
            continue
        metric.extend(group.get("metric", []))
        catalog.extend(group.get("catalog", []))
    catalog = [m for m in catalog if m.identifier_scope_code == RELEASE_IDENTIFIER_SCOPES.get(m.source_id)]
    # An HF statistics contract replays retained captures. It cannot read the
    # current model counter when the last saved capture predates this intake.
    existing_sources = {
        m.source_id for m in metric
        if (m.source_id != "hf" or m.contract.source_configuration["hf"].get(
            "eligibility_policy"
        ) != SOURCE_STATISTICS_POLICY) and not _source_can_retry_contract(m)
    }
    for m in catalog:
        if m.source_id in existing_sources:
            continue
        if sum(other.source_id == m.source_id for other in catalog) != 1:
            continue
        try:
            coordinates = m.identifier_metadata.get("release_endpoint_coordinates") or [
                None
            ]
            if len(coordinates) != 1:
                continue
            recipe = _catalog_recipe(m, coordinate=coordinates[0])
            contract = _contract_from_recipe(
                recipe, m.subject.product, "pulse release " + release.fingerprint
            )
        except (ValueError, KeyError):
            continue
        metric.append(
            contract.mappings.select_related(
                "subject__product",
                "publisher_account",
                "contract",
                "source",
                "identifier_scope",
            ).get()
        )
    return metric


def _source_job(mapping, now):
    source = mapping.source
    contract = mapping.contract
    config = contract.source_configuration[source.pk]
    if (
        not config.get("scheduling_enabled")
        or config.get("eligibility_policy") == SOURCE_STATISTICS_POLICY
        or not release_metric_mapping_is_current(mapping)
    ):
        return None
    # A contract may cover other products or publisher accounts. Never trigger a
    # whole benchmark cohort to populate the selected product's chart.
    if contract.mappings.filter(source=source).exclude(pk=mapping.pk).exists():
        return None
    active = metric_authority(source, contract.pk)
    if active:
        return CollectionJob.objects.filter(pk=active, state="ready").first()
    if CollectionJob.objects.filter(
        source=source, contract=contract, purpose="metric", mode="recurring"
    ).exists():
        return None  # preserve paused/withdrawn or separately managed collection instructions
    from core.benchmark_metric_operations import daily_collection_hour_utc

    hour = daily_collection_hour_utc(source)
    schedule = {"schedule_kind": "interval", "interval_seconds": config["poll_seconds"]}
    if hour is not None:
        schedule = {"schedule_kind": "daily_utc", "daily_utc_hour": hour}
    job = register_job(
        job_key=f"release-metric:{contract.pk}:{source.pk}",
        source=source,
        contract=contract,
        purpose="metric",
        operation="collect_metrics",
        mode="recurring",
        definition={"version": 2, "options": {}},
        settings={
            "owner_kind": "source",
            **schedule,
            "schedule_driver": "shared",
            "max_requests": config["max_requests"],
            "max_seconds": config["max_seconds"],
            "max_bytes": config["max_bytes"],
            "max_items": 100,
        },
    )
    # The old hourly dispatcher also reads this authority and the same successful
    # slot. It cannot independently collect a second copy after registration.
    set_job_state(job.pk, "ready", now=now)
    return take_metric_authority(job.pk)


def _eligible_metric_product(mapping):
    product = mapping.subject.product
    return (
        product is not None
        and not product.private
        and not product.disabled
        and product.product_type_code in MODEL_CATEGORIES
    )


def _release_metric_scope(job, now):
    """Pin the job to the current public offering and its supported evidence."""
    from core.chart_engine import single_brand_dates

    mappings = list(job.contract.mappings.filter(
        purpose="metric", source=job.source,
    ).select_related("contract", "subject__product__product_type", "identifier_scope")[:2])
    if len(mappings) != 1:
        return None, ()
    mapping = mappings[0]
    if not _eligible_metric_product(mapping) or not release_metric_mapping_is_current(mapping):
        return None, ()
    today = now.astimezone(UTC).date()
    start, end = single_brand_dates(today)
    oldest, newest = today - (end - today), today + (today - start)
    linked = job.dossier_claim_links.filter(
        Q(claim__effective_date__range=(oldest, newest))
        | Q(claim__effective_at__gte=datetime.combine(oldest, time.min, UTC),
            claim__effective_at__lt=datetime.combine(newest + timedelta(days=1), time.min, UTC))
        | Q(claim__event_dossier_source__post__fetched_at__range=(now - FRESH_READING_WINDOW, now))
    ).order_by("-created_at").values_list("claim_id", "claim__event_dossier_source__event_dossier_id")[:100]
    by_event = {}
    releases = []
    for claim_id, event_id in linked:
        if event_id not in by_event:
            try:
                by_event[event_id] = resolve_pulse_chart_release(event_id, cutoff=now)
            except ValueError:
                by_event[event_id] = None
        release = by_event[event_id]
        if (release and release.product_key == mapping.subject.product_id
                and claim_id in (release.claim_id, release.intake_claim_id)
                and release not in releases):
            releases.append(release)
    return mapping, releases


def _in_launch_window(release, now):
    from core.chart_engine import single_brand_dates

    if release.date is None:
        return False
    start, end = single_brand_dates(release.date)
    return start <= now.date() <= end


def release_metric_dispatch_state(job, now, *, early_candidate, allow_fresh):
    """Resolve once for this decision. The claim fence revalidates independently."""
    mapping, releases = _release_metric_scope(job, now)
    active = any(_in_launch_window(release, now) for release in releases)
    fresh_slot = _fresh_release_metric_slot(job, now, mapping, releases) if allow_fresh else None
    if early_candidate and active:
        from core.collection_identity import release_metric_catalog_state

        first = bool(release_metric_catalog_state(mapping)) and not MetricValue.objects.filter(
            observation__mapping__source_id=job.source_id,
            observation__mapping__subject_id=mapping.subject_id,
        ).exists()
        return active, first, fresh_slot
    return active, False, fresh_slot


def _fresh_intake(release, now):
    return release.intake_at is not None and now - FRESH_READING_WINDOW <= release.intake_at <= now


def _fresh_mapping_supported(mapping):
    return mapping.source_id == "hf" or (
        mapping.source_id in DIRECT_SOURCES
        and mapping.source_subject_kind == "model"
        and dedicated_product_mapping(mapping)
    )


def _fresh_release_metric_slot(job, now, mapping, releases):
    """A real post intake opens one immediate slot for an exact model reading."""
    if job.source_id not in DIRECT_SOURCES or job.operation != "collect_metrics":
        return None
    intake = max((r.intake_at for r in releases if _fresh_intake(r, now)), default=None)
    if intake is None or not _fresh_mapping_supported(mapping):
        return None
    if job.source_id == "hf" and MetricValue.objects.filter(
        observation__mapping__subject_id=mapping.subject_id,
        observation__mapping__source_id="hf",
        observation__mapping__normalized_identifier=mapping.normalized_identifier,
        observation__observed_at__range=(intake, now),
        source_metric__metric_key="downloads",
    ).exists():
        return None
    # A successful request that carries no usable metric is a measured miss.
    # The same intake must not dispatch indefinitely while the provider has no value.
    if job.runs.filter(scheduled_slot_at=intake, status="success").exists():
        return None
    # Periodic direct collection may already have checked this endpoint after
    # intake. OpenCode checks retain references when its published values are unchanged.
    if job.source_id != "hf" and job.runs.filter(
        direct_ingestion=True, observed_at__range=(intake, now), status="success",
    ).exists():
        return None
    return intake


def collect_due_release_metrics(
    *, client, dossier_ids=None, cutoff=None, max_seconds=10, discover_saved_endpoints=None,
    confirm_identities=False,
):
    """Advance one due source job on the existing release worker, across restarts."""
    require(
        type(max_seconds) is int and 1 <= max_seconds <= 30,
        "invalid metric cycle budget",
    )
    result = {
        "selected": 0,
        "qualified": 0,
        "linked_jobs": 0,
        "applied": 0,
        "history_applied": 0,
        "requests": 0,
    }
    measure = settings.BENCHMARK_COLLECTION_ENABLED
    if not measure and not (confirm_identities and settings.PRODUCT_RELEASE_BACKGROUND_ENABLED):
        return {**result, "status": "disabled"}
    budget = invocation_budget(
        client, requests=RELEASE_REQUEST_LIMIT, seconds=max_seconds, max_bytes=4 * 1024**2
    )
    now = (cutoff or timezone.now()).astimezone(UTC)
    # Public identity reads have a separate physical quota so cold catalogs cannot
    # consume the requests reserved for publisher recovery and chart measurements.
    catalog_budget = None
    if confirm_identities and cutoff is None and discover_saved_endpoints is None:
        catalog_budget = invocation_budget(client, requests=CATALOG_REQUEST_LIMIT, seconds=max_seconds, max_bytes=4 * 1024**2)
        # Leave part of the worker deadline to the existing metric writer.
        reserve = min(3, max_seconds / 2) if measure else 0
        catalog_budget.deadline = budget.deadline - reserve
    try:
        _advance_metrics(dossier_ids, now, budget, result, discover_saved_endpoints, live=cutoff is None, measure=measure, catalog_budget=catalog_budget)
    except PlanningDeadline:
        result["status"] = "deferred"
    result["requests"] = RELEASE_REQUEST_LIMIT - budget.remaining
    if catalog_budget is not None:
        result["catalog_requests"] = CATALOG_REQUEST_LIMIT - catalog_budget.remaining
        result["requests"] += result["catalog_requests"]
    return result


def _rotating_dossier_page(ids, slot, size=4):
    count = ids.count()
    if not count:
        return []
    offset = (slot % ((count + size - 1) // size)) * size
    return list(ids[offset:offset + size])


def _fresh_native_models(now):
    """Use two of the existing fresh slots for models whose first reading can run now."""
    native_prefix = "official-hf-model:"
    reading = MetricValue.objects.filter(
        observation__mapping__source_id="hf",
        observation__mapping__subject__product_id=OuterRef("reported_product__product_key"),
        observation__mapping__normalized_identifier=Lower(Substr(OuterRef("scope_key"), len(native_prefix) + 1)),
        observation__observed_at__gte=OuterRef("event_dossier_source__post__fetched_at"),
        observation__observed_at__lte=now,
        source_metric__metric_key="downloads",
    )
    native = EventDossierClaim.objects.filter(
        ~Exists(reading),
        event_dossier_source_id=OuterRef("event_dossier_source_id"),
        reported_product_id=OuterRef("reported_product_id"),
        reported_brand_id=OuterRef("reported_product__brand_id"),
        scope_key__startswith=native_prefix,
        extraction_version="pulse-publisher-source-v1",
        recorded_at__lte=now, source_archive__isnull=False,
    )
    # Different findings can share one Post and dossier. Match the self-identity
    # to its own positive release decision and archive before granting a turn.
    launched = EventDossierClaim.objects.filter(
        event_dossier_source_id=OuterRef("event_dossier_source_id"),
        source_archive_id=OuterRef("source_archive_id"),
        scope_key=Replace(OuterRef("scope_key"), Value("pulse-self-identity-v1:"), Value("pulse-novelty-v1:")),
        assertion_text__in=("new_release", "historical_release", "availability_update"),
        recorded_at__lte=now,
    )
    dossier_key = "event_dossier_source__event_dossier_id"
    intake = "event_dossier_source__post__fetched_at"
    ready = EventDossierClaim.objects.filter(
        Exists(native), Exists(launched),
        extraction_version="pulse-product-identity-v1", scope_key__startswith="pulse-self-identity-v1:",
        source_archive__isnull=False, recorded_at__lte=now,
        event_dossier_source__event_dossier__merged_into__isnull=True,
        reported_product__product_type__code__in=MODEL_CATEGORIES,
        reported_product__brand__is_sentinel=False,
        **{intake + "__range": (now - FRESH_READING_WINDOW, now)},
    ).exclude(reported_product__private=True).exclude(reported_product__disabled=True)
    return list(
        ready.order_by().values(dossier_key).annotate(first=Min(intake))
        .order_by("first", dossier_key).values_list(dossier_key, flat=True)[:2]
    )


def _recent_publisher_findings(now, *, include_confirmed=False):
    """Admit a just-harvested launch even while its Product or date is pending."""
    dossier_key = "event_dossier_source__event_dossier_id"
    proof = EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier_id=OuterRef(dossier_key),
        extraction_version="pulse-publisher-source-v1",
    )
    pending = EventDossierClaim.objects.filter(
        recorded_at__range=(now - timedelta(days=1), now),
        scope_key__startswith="pulse-novelty-v1:",
        assertion_text__in=("new_release", "historical_release", "availability_update"),
        event_dossier_source__event_dossier__merged_into__isnull=True,
    )
    if not include_confirmed:
        pending = pending.filter(
            ~Exists(proof),
        ).filter(unbound_review_q("event_dossier_source__event_dossier__current_review"))
    pending = pending.order_by().values(dossier_key).annotate(latest=Max("recorded_at"))
    # Prioritize a model still inside its intake window without treating a
    # category on another finding or revision as evidence for this offering.
    model_category = EventDossierClaim.objects.filter(
        event_dossier_source_id=OuterRef("event_dossier_source_id"),
        source_archive_id=OuterRef("source_archive_id"),
        extraction_version=OuterRef("extraction_version"),
        scope_key=Replace(OuterRef("scope_key"), Value("pulse-novelty-v1:"), Value("pulse-category-v1:")),
        assertion_text__in=MODEL_CATEGORIES,
    )
    fresh_model = Q(
        event_dossier_source__post__fetched_at__range=(now - FRESH_READING_WINDOW, now),
    ) & Q(Exists(model_category))
    # Retain the regular recent and rotating overflow turns for older or
    # unresolved evidence. Category only affects order for the first page.
    fresh = _fresh_native_models(now) if include_confirmed else []
    remaining = pending.filter(latest__gte=now - timedelta(minutes=30))
    if fresh:
        remaining = remaining.exclude(**{dossier_key + "__in": fresh})
    fresh.extend(
        remaining.annotate(latest_fresh_model=Max("recorded_at", filter=fresh_model))
        .order_by(F("latest_fresh_model").desc(nulls_last=True), "-latest", dossier_key)
        .values_list(dossier_key, flat=True)[:8 - len(fresh)]
    )
    overflow = pending.exclude(**{dossier_key + "__in": fresh}).order_by(dossier_key)
    slot = int(now.timestamp()) // 900
    fresh.extend(_rotating_dossier_page(overflow.values_list(dossier_key, flat=True), slot))
    if not include_confirmed:
        return fresh

    # Start from the decision time: an old post can receive its first confirmed
    # model today, even before anyone can establish the launch date.
    reviewed = (
        EventDossier.objects.filter(
            merged_into__isnull=True,
            event_kind_reference__code="product_release",
            current_review__review_state="confirmed",
            current_review__recorded_at__range=(now - timedelta(days=1), now),
            current_review__product_release__product__product_type__code__in=MODEL_CATEGORIES,
        )
        .exclude(current_review__product_release__disclosure_state="unannounced")
        .exclude(current_review__product_release__product__brand__is_sentinel=True)
        .exclude(current_review__product_release__product__private=True)
        .exclude(current_review__product_release__product__disabled=True)
        .order_by("-current_review__recorded_at", "pk")
        .values_list("pk", flat=True)
    )
    reviewed_page = _rotating_dossier_page(reviewed, slot)
    # Alternate first place for tight deadlines and retain each lane's own slots.
    lanes = (reviewed_page, fresh) if slot % 2 else (fresh, reviewed_page)
    return [key for pair in zip_longest(*lanes) for key in pair if key is not None]


def _discover_public_catalogs(release, budget, result, now):
    from core.product_availability_identity import record_saved_weights_availability
    from core.release_catalog_discovery import (
        confirm_saved_openrouter_ranking,
        discover_release_catalogs,
    )
    from core.release_github_identity import discover_github_release
    from core.release_provider_identity import discover_reported_hf_model

    try:
        if record_saved_weights_availability(release, now):
            result["weights_availability_saved"] = result.get("weights_availability_saved", 0) + 1
    except ValueError as exc:
        logging.getLogger(__name__).info("Weights delivery pending for %s: %s", release.dossier_id, type(exc).__name__)
    try:
        if budget.remaining and discover_reported_hf_model(release, budget=budget):
            result["hf_identities_saved"] = result.get("hf_identities_saved", 0) + 1
    except (ValueError, TimeoutError, httpx.HTTPError) as exc:
        logging.getLogger(__name__).info("HF identity pending for %s: %s", release.dossier_id, type(exc).__name__)
    try:
        if discover_github_release(release, budget=budget):
            result["github_identities_saved"] = result.get("github_identities_saved", 0) + 1
    except (ValueError, TimeoutError, httpx.HTTPError) as exc:
        logging.getLogger(__name__).info("GitHub identity pending for %s: %s", release.dossier_id, type(exc).__name__)
    outcomes = discover_release_catalogs(release, budget, now=now)
    if outcomes.get("openrouter") in {"existing", "mapped"}:
        try:
            if confirm_saved_openrouter_ranking(release, timezone.now()):
                result["openrouter_rankings_saved"] = result.get("openrouter_rankings_saved", 0) + 1
        except ValueError as exc:
            logging.getLogger(__name__).info("OpenRouter ranking pending for %s: %s", release.dossier_id, type(exc).__name__)
    for source, state in outcomes.items():
        counts = result.setdefault("catalog_checks", {}).setdefault(source, {})
        counts[state] = counts.get(state, 0) + 1


@contextmanager
def _discovery_budget(budget, reserve):
    """Keep one request and clock time for a ready metric in this same invocation."""
    if not reserve:
        yield budget
        return
    deadline = budget.deadline
    remaining = budget.remaining
    if remaining <= 1 or deadline - budget.clock() <= reserve:
        yield None
        return
    budget.deadline -= reserve
    budget.remaining -= 1
    try:
        yield budget
    finally:
        budget.deadline = deadline
        budget.remaining += 1


def _advance_metrics(dossier_ids, now, budget, result, discover_saved_endpoints, *, live, measure=True, catalog_budget=None):
    from core.benchmark_attribution import UseNotPermitted, enforce_source_collection

    if dossier_ids is None:
        with bounded_planning(budget):
            dossier_ids = _recent_publisher_findings(now, include_confirmed=catalog_budget is not None or measure)
            if measure:
                dossier_ids += _release_page(now, discovery_enabled=True)
    else:
        require(
            isinstance(dossier_ids, (list, tuple)) and len(dossier_ids) <= 25,
            "invalid release metric page",
        )
    from core.release_chart_history import HISTORY_SOURCES, collect_missing_history

    histories = []
    job_ids = set()
    fresh_jobs = False
    reserve = min(3, max(1, (budget.deadline - budget.clock()) / 2)) if measure else 0
    candidates = list(dict.fromkeys(dossier_ids))
    skipped_publishers = []
    for position, identifier in enumerate(candidates):
        if budget.deadline - budget.clock() < 1:
            result["status"] = "deferred"
            skipped_publishers.extend(candidates[position:])
            break
        result["selected"] += 1
        from core.release_provider_identity import discover_verified_hf_model
        from core.release_publisher_recovery import PublisherEvidenceProgress, recover_release_publisher

        dossier = EventDossier.objects.filter(pk=identifier).first()
        if dossier is None:
            continue
        evidence_cutoff = now
        recovered = False
        discovery = None
        try:
            with _discovery_budget(budget, reserve) as discovery:
                if discovery is not None:
                    recovered = recover_release_publisher(dossier, client=budget.client, now=now, budget=discovery)
            if recovered and live:
                evidence_cutoff = timezone.now()
                if isinstance(recovered, PublisherEvidenceProgress) and _fresh_intake(recovered, evidence_cutoff):
                    result["fresh_publisher_progress"] = True
        except PlanningDeadline:
            raise
        except (ValueError, httpx.HTTPError, TimeoutError) as exc:
            # Release reconciliation raises a plain TimeoutError when its own budget
            # ends; the dossier stays due and the remaining dossiers still collect.
            logging.getLogger(__name__).warning("Publisher recovery pending for %s: %s", identifier, type(exc).__name__)
        try:
            with bounded_planning(budget):
                release = resolve_pulse_chart_release(identifier, cutoff=evidence_cutoff)
        except ValueError:
            # Catalog identity can be confirmed before its launch date is known.
            if discovery is None:
                skipped_publishers.append(identifier)
            if catalog_budget is not None:
                try:
                    with bounded_planning(budget):
                        identity = resolve_catalog_release(identifier, cutoff=evidence_cutoff)
                except ValueError:
                    continue
                _discover_public_catalogs(identity, catalog_budget, result, now)
            continue
        if not Product.objects.filter(product_key=release.product_key,
                                      product_type__code__in=MODEL_CATEGORIES).exists():
            continue
        active = _in_launch_window(release, now)
        fresh = live and _fresh_intake(release, now)
        result["qualified"] += active or fresh
        # Discovery and historical collectors keep their stricter milestone and publisher pins.
        try:
            strict = resolve_release(identifier, cutoff=evidence_cutoff)
        except ValueError:
            strict = None
        if discover_saved_endpoints is not None:
            # This operation only reads retained identity evidence. Metric HTTP
            # requests remain under the worker's shared invocation budget.
            with bounded_planning(budget):
                discover_saved_endpoints(release, now)
        elif not recovered and strict is not None:
            try:
                with _discovery_budget(budget, reserve) as discovery:
                    if discovery is not None:
                        discover_verified_hf_model(strict, budget=discovery)
            except PlanningDeadline:
                raise
            except (ValueError, httpx.HTTPError, TimeoutError) as exc:
                logging.getLogger(__name__).warning("HF mapping pending for %s: %s", identifier, type(exc).__name__)
        if catalog_budget is not None:
            identity = strict
            if identity is None:
                try:
                    identity = resolve_catalog_release(identifier, cutoff=evidence_cutoff)
                except ValueError:
                    pass
            if identity is not None:
                _discover_public_catalogs(identity, catalog_budget, result, now)
        if not measure:
            continue
        with bounded_planning(budget):
            try:
                lock_pulse_chart_release(
                    release.dossier_id, fingerprint=release.fingerprint
                )
            except ValueError:
                continue
            for mapping in _metric_mappings(release):
                if not release_metric_mapping_is_current(mapping):
                    continue
                try:
                    enforce_source_collection(mapping.contract, mapping.source_id)
                except UseNotPermitted:
                    continue
                if strict is not None and mapping.source_id in HISTORY_SOURCES and (
                    not active or mapping.source_id != "opencode"
                ):
                    histories.append((strict, mapping))
                fresh_mapping = fresh and _fresh_mapping_supported(mapping)
                if not active and not fresh_mapping:
                    continue
                job = _source_job(mapping, now)
                if job is None:
                    continue
                claim_id = release.claim_id if active else release.intake_claim_id
                EventDossierClaimCollectionJob.objects.get_or_create(claim_id=claim_id, job=job)
                job_ids.add(job.pk)
                fresh_jobs |= fresh_mapping
    if not measure:
        result["status"] = "identity_only"
        return
    if live and skipped_publishers and EventDossierClaim.objects.filter(
        event_dossier_source__event_dossier_id__in=skipped_publishers,
        event_dossier_source__post__fetched_at__range=(now - FRESH_READING_WINDOW, now),
        scope_key__startswith="pulse-category-v1:", assertion_text__in=MODEL_CATEGORIES,
    ).exists():
        result["fresh_publisher_deferred"] = True
    result["linked_jobs"] = len(job_ids)
    # Alternate priority when both lanes have due work; a continuously busy
    # live stream must not keep closed release windows waiting indefinitely.
    history_first = not fresh_jobs and int(now.timestamp()) // 900 % 2 == 0

    def advance_history():
        for release, mapping in histories:
            if budget.deadline - budget.clock() < 1:
                break
            try:
                attempted = collect_missing_history(
                    release, mapping, cutoff=now, budget=budget
                )
            except (ValueError, UseNotPermitted):
                continue
            if attempted:
                result["history_applied"] = 1
                break

    if history_first:
        advance_history()
    if not result["history_applied"] and job_ids:
        if budget.deadline - budget.clock() < 1:
            result["status"] = "deferred"
            return
        # Live recovery can establish the launch after selection began. The dispatcher's
        # independent release check must see that evidence. Historical checks keep their cutoff.
        rows = dispatch_due(
            job_ids=job_ids, execute=True, budget=budget,
            limit=RELEASE_REQUEST_LIMIT if fresh_jobs else 1,
            now=timezone.now() if live else now, allow_initial_release=live, require_pulse_scope=True,
        )
        result["applied"] = sum(row["applied"] for row in rows)
        retry_at = min((row["fresh_retry_at"] for row in rows if row.get("fresh_retry_at")), default=None)
        if retry_at is not None:
            result["fresh_retry_at"] = retry_at
        if live and any(row.get("initial_release_reading") and row.get("status") == "success" for row in rows):
            # A new wake gets the same fixed budget. Only real progress can
            # sponsor another wake, including when this one used its deadline.
            result["fresh_due_remaining"] = any(
                row.get("initial_release_reading") and row["reason"] == "invocation_budget_exhausted"
                for row in rows
            ) or (
                len(job_ids) > len(rows)
                and all(row.get("initial_release_reading") for row in rows)
            )
    if not history_first and not result["applied"]:
        advance_history()
    result.setdefault("status", "checked")
