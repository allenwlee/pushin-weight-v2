"""Bounded G3 evidence reader; retrospective charts are not historical forecasts."""

from datetime import datetime

from django.db.models import Exists, F, OuterRef, Q

from core.benchmark_attribution import enforce_use
from core.benchmark_metric_store import aware_instant
from core.benchmark_serving import (
    github_asset_coordinates,
    github_asset_metric,
    metric_value_read_fields,
    observation_dimensions,
    observation_provenance_metadata,
)
from core.measurement_taxonomy import require
from core.models import CollectionObservationInput, MetricValue


def evidence_selection(contract, mapping_ids, cutoff):
    """Follow frozen history pins while retaining today's identity review boundary."""
    from core.benchmark_measurement_pins import measurement_contract

    mappings = contract.mappings.filter(purpose="metric")
    if mapping_ids is not None:
        require(0 < len(mapping_ids) <= 1000, "bounded mapping selection required")
        mappings = mappings.filter(pk__in=mapping_ids)
    if cutoff is not None:
        if (
            max(
                contract.reviewed_at,
                contract.created_at,
                contract.taxonomy_version.created_at,
            )
            > cutoff
        ):
            return Q(pk__in=[])
        mappings = mappings.filter(reviewed_at__lte=cutoff)
    selected = list(mappings)
    require(len(selected) <= 1000, "bounded mapping selection required")
    selection = Q(
        observation__run__job__contract=contract,
        observation__mapping_id__in=[m.pk for m in selected],
    )
    seen = set()
    for preset in contract.methodology.get("comparisons", {}).values():
        lines = [*preset["lines"]]
        if preset.get("arena_line"):
            lines.append(preset["arena_line"])
        for line in lines:
            if not line.get("measurement_contract"):
                continue
            parent = measurement_contract(contract, line)
            key = (
                parent.pk,
                line["source"],
                line["metric_key"],
                tuple(line["mapping_identifiers"]),
            )
            if key in seen:
                continue
            seen.add(key)
            for mapping in selected:
                if (
                    mapping.source_id != line["source"]
                    or mapping.external_identifier not in line["mapping_identifiers"]
                ):
                    continue
                retained = parent.mappings.get(
                    source_id=mapping.source_id,
                    external_identifier=mapping.external_identifier,
                    source_subject_kind=mapping.source_subject_kind,
                    identifier_scope_id=mapping.identifier_scope_id,
                    subject_id=mapping.subject_id,
                )
                selection |= Q(
                    observation__run__job__contract=parent,
                    observation__mapping=retained,
                )
    return selection


def forecast_inputs(
    contract,
    cutoff,
    *,
    mapping_ids=None,
    mode="operational",
    use="forecast_fitting",
    isolated_review=False,
    chart_source_use_override=False,
    chart_metric_key=None,
    chart_window_start=None,
    chart_window_end=None,
    direct_hf_snapshot=False,
    captured_hf_snapshot=False,
    capture_since=None,
    limit=10000,
):
    cutoff = aware_instant(
        cutoff.isoformat() if isinstance(cutoff, datetime) else cutoff
    )
    require(
        mode in {"operational", "retrospective_research"},
        "invalid forecast evidence mode",
    )
    require(type(limit) is int and 1 <= limit <= 10000, "invalid evidence limit")
    values = MetricValue.objects.filter(
        observation__run__status__in=["success", "partial"],
        observation__status="ok",
        observation__mapping__isnull=False,
    )
    values = values.filter(
        evidence_selection(
            contract, mapping_ids, cutoff if mode == "operational" else None
        )
    )
    if chart_metric_key is not None:
        require(chart_source_use_override, "chart scope requires chart source override")
        require(bool(chart_metric_key), "chart metric key required")
        require(
            chart_window_start is not None and chart_window_end is not None,
            "chart window required",
        )
        start = aware_instant(chart_window_start.isoformat())
        end = aware_instant(chart_window_end.isoformat())
        require(start < end, "invalid chart window")
        # Include previous-day inputs for adjacent-counter calculations while
        # excluding unrelated metrics and unrelated historical measurements.
        from datetime import timedelta

        start -= timedelta(days=1)
        window = (
            Q(period_label_date__gte=start.date(), period_label_date__lt=end.date())
            | Q(as_of_date__gte=start.date(), as_of_date__lt=end.date())
            | Q(as_of_at__gte=start, as_of_at__lt=end)
            | Q(
                observation__run__job__source_id="arena",
                observation__published_date__gte=start.date(),
                observation__published_date__lt=end.date(),
            )
            | Q(
                observation__run__job__source_id="arena",
                observation__source_record_date__gte=start.date(),
                observation__source_record_date__lt=end.date(),
            )
            | Q(
                observation__archive_snapshot_date__gte=start.date(),
                observation__archive_snapshot_date__lt=end.date(),
            )
            | Q(
                observation__reconstruction_date__gte=start.date(),
                observation__reconstruction_date__lt=end.date(),
            )
            | Q(
                period_label_date__isnull=True,
                as_of_date__isnull=True,
                as_of_at__isnull=True,
                observation__archive_snapshot_date__isnull=True,
                observation__reconstruction_date__isnull=True,
                observation__observed_at__gte=start,
                observation__observed_at__lt=end,
            )
        )
        if (
            direct_hf_snapshot
            and chart_metric_key == "downloads"
            and (capture_since is not None or end.time() != datetime.min.time())
        ):
            snapshot = Q(observation__run__direct_ingestion=True)
            if captured_hf_snapshot:
                from core.benchmark_metric_identity import SOURCE_STATISTICS_POLICY

                origin = CollectionObservationInput.objects.filter(
                    observation_id=OuterRef("observation_id"),
                    input_role="numeric_projection",
                    input_sha256=F("input_observation__observation_key"),
                    input_observation__projection_kind="hf-release-exact-v1",
                    input_observation__source_identifier__iexact=OuterRef("observation__source_identifier"),
                    input_observation__observed_at=OuterRef("observation__observed_at"),
                    input_observation__status="ok",
                    input_observation__run__job__source_id="hf",
                    input_observation__run__job__operation="release_acquisition",
                    input_observation__inputs__input_request__archive__isnull=False,
                    input_observation__inputs__input_request__http_status=200,
                )
                values = values.annotate(hf_release_capture_proven=Exists(origin))
                snapshot |= Q(
                    hf_release_capture_proven=True,
                    observation__projection_kind=SOURCE_STATISTICS_POLICY,
                    observation__source_identifier__iexact=F("observation__mapping__external_identifier"),
                )
            window |= snapshot & Q(
                period_label_date=end.date(),
                observation__run__job__source_id="hf",
                observation__observed_at__gte=start,
                observation__observed_at__lte=end,
                observation__run__completed_at__lte=end,
            )
        if capture_since is not None:
            from core.benchmark_metric_identity import SOURCE_STATISTICS_POLICY

            live = Q(observation__run__direct_ingestion=True)
            if captured_hf_snapshot:
                live |= Q(
                    hf_release_capture_proven=True,
                    observation__projection_kind=SOURCE_STATISTICS_POLICY,
                    observation__source_identifier__iexact=F("observation__mapping__external_identifier"),
                )
            window = live & Q(
                observation__observed_at__range=(capture_since, cutoff),
                observation__run__completed_at__lte=cutoff,
            )
            if "opencode" in contract.source_configuration:
                endpoint_checks = CollectionObservationInput.objects.filter(
                    input_observation_id=OuterRef("observation_id"),
                    input_role="endpoint_revision_row",
                    observation__mapping_id=OuterRef("observation__mapping_id"),
                    observation__observation_kind="endpoint_check",
                    observation__status="ok",
                    observation__run__job__source_id="opencode",
                    observation__run__job__contract=contract,
                    observation__run__direct_ingestion=True,
                    observation__run__status__in=["success", "partial"],
                    observation__observed_at__range=(capture_since, cutoff),
                    observation__run__completed_at__lte=cutoff,
                )
                window |= Q(Exists(endpoint_checks))
            values = values.exclude(observation__history_reconstructed=True)
        values = values.filter(source_metric__metric_key=chart_metric_key).filter(window)
    if mode == "operational":
        # Observed/imported locally is a conservative availability boundary. Never
        # promote a date-only archive label into a precise availability instant.
        values = (
            values.filter(
                observation__observed_at__lte=cutoff,
                observation__run__completed_at__lte=cutoff,
                observation__mapping__reviewed_at__lte=cutoff,
                observation__run__job__contract__reviewed_at__lte=cutoff,
                observation__run__job__contract__created_at__lte=cutoff,
                observation__run__job__contract__taxonomy_version__created_at__lte=cutoff,
            )
            .filter(
                Q(observation__run__source_as_of__isnull=True)
                | Q(observation__run__source_as_of__lte=cutoff)
            )
            # Reconstructed history was not known at the historical cutoff.
            .exclude(observation__history_reconstructed=True)
        )
    if mode == "operational":
        for field in ("as_of_at", "window_end_at"):
            values = values.filter(
                Q(**{field + "__isnull": True}) | Q(**{field + "__lte": cutoff})
            )
        for field in ("as_of_date", "period_label_date"):
            values = values.filter(
                Q(**{field + "__isnull": True}) | Q(**{field + "__lte": cutoff.date()})
            )
    selected = list(
        values.select_related(
            "observation__run__job",
            "observation__mapping",
            "source_metric",
            "observation__source_dataset",
        )
        .only(
            *metric_value_read_fields(),
            "observation__mapping__subject_id",
            "observation__mapping__reviewed_at",
            "observation__source_dataset__code",
            "observation__revision_conflict",
            "observation__published_date",
        )
        .order_by("id")[: limit + 1]
    )
    require(
        len(selected) <= limit,
        "forecast input budget exceeded; select a smaller mapping cohort",
    )
    require(
        all(
            value.observation.run.job.source_id
            in {"arena", "openrouter", "opencode", "hf", "github"}
            for value in selected
        ),
        "unsupported forecast metric source",
    )
    github_assets = github_asset_coordinates(
        {
            value.observation_id
            for value in selected
            if value.observation.run.job.source_id == "github"
            and github_asset_metric(value.source_metric)
        }
    )
    rows, datasets = [], set()
    for value in selected:
        observation, definition = value.observation, value.source_metric
        run = observation.run
        # Every supported measurement source keeps its forecast coordinates
        # and provenance outside the retired observation documents.
        metadata = observation_provenance_metadata(observation)
        if run.job.source_id == "arena":
            publication = observation.published_date or observation.source_record_date
            if publication:
                metadata["publication_date"] = publication.isoformat()
        dimensions = observation_dimensions(observation)
        if run.job.source_id == "github" and github_asset_metric(definition):
            require(
                observation.pk in github_assets,
                "GitHub asset coordinates are not retained",
            )
            dimensions = github_assets[observation.pk]
        rows.append(
            {
                "value_id": value.pk,
                "observation_id": observation.pk,
                "run_id": str(run.pk),
                "mapping_id": str(observation.mapping_id),
                "subject_id": str(observation.mapping.subject_id),
                "source": run.job.source_id,
                "source_identifier": observation.source_identifier,
                "metric": definition.metric_key,
                "metric_definition_id": definition.pk,
                "revision_conflict": observation.revision_conflict,
                **({"hf_release_capture_proven": value.hf_release_capture_proven}
                   if hasattr(value, "hf_release_capture_proven") else {}),
                "value": str(value.integer_value)
                if value.integer_value is not None
                else value.float_value,
                "unit": definition.unit_reference_id,
                "measurement_kind": definition.measurement_kind,
                "window_mode": definition.window_mode,
                "source_timezone": value.source_timezone_reference_id or "unknown",
                "temporal_status": value.temporal_status,
                "dimensions": dimensions,
                "source_metadata": metadata,
                "first_local_observed_at": observation.observed_at.isoformat(),
                "import_completed_at": run.completed_at.isoformat(),
                "provider_as_of": run.source_as_of.isoformat()
                if run.source_as_of
                else None,
                "availability_basis": "first_local_observation_and_completed_import",
                "mapping_reviewed_at": observation.mapping.reviewed_at.isoformat(),
                "payload_sha256": run.payload_sha256,
                **{
                    field: getattr(value, field).isoformat()
                    if getattr(value, field)
                    else None
                    for field in (
                        "as_of_at",
                        "as_of_date",
                        "window_start_at",
                        "window_end_at",
                        "period_label_date",
                    )
                },
            }
        )
        from core.collection_datasets import observation_dataset_code

        datasets.add((run.job.source_id, observation_dataset_code(observation)))
    if not chart_source_use_override:
        enforce_use(
            contract,
            {
                "lines": [{"source": s} for s, _ in datasets],
                "attributions": [{"source": s, "dataset_id": d} for s, d in datasets],
            },
            use,
            isolated_review=isolated_review,
        )
    return {
        "schema_version": 1,
        "contract_id": str(contract.pk),
        "contract_hash": contract.contract_hash,
        "taxonomy_version_id": str(contract.taxonomy_version_id),
        "cutoff": cutoff.isoformat(),
        "mode": mode,
        "not_past_known_evidence": mode != "operational",
        "revision_policy": "eligible immutable observations retained; consumer must pin selected IDs",
        "native_posts": "excluded: current post classifications cannot establish past knowledge",
        "values": rows,
    }
