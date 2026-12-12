"""Internal, read-only requests for product-release charts."""

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from urllib.parse import quote
from uuid import UUID

from django.core.exceptions import ValidationError

from core.benchmark_attribution import UseNotPermitted, enforce_use
from core.classification_contract import (
    AUDIENCE_TOPIC_KEYS,
    CANONICAL_POST_TYPE_KEYS,
    COMPATIBLE_TAXONOMY_VERSIONS,
    CONTRACT_VERSION,
    GEOPOLITICAL_MODE_KEYS,
    SENTIMENT_KEYS,
    TAXONOMY_KEY_CROSSWALK,
)
from core.collection_identity import dedicated_product_mapping, unapproved_release_metric_draft
from core.models import (
    EventDossierClaim,
    Product,
    ProductReleaseDetail,
    SourceSubjectMapping,
)


@dataclass(frozen=True)
class ReleaseAnchor:
    product_key: UUID | str
    date: date | None
    source: str
    review_id: UUID | None = None
    claim_id: UUID | None = None
    dossier_id: UUID | None = None
    fingerprint: str | None = None
    pulse: bool = False

    @classmethod
    def from_qualified(cls, release, *, pulse=False):
        return cls(
            product_key=release.product_key,
            date=release.date,
            source=release.source,
            dossier_id=release.dossier_id,
            claim_id=release.claim_id,
            review_id=release.review_id,
            fingerprint=release.fingerprint,
            pulse=pulse,
        )


def single_brand_dates(release_day):
    """First and last UTC calendar days in the public release chart, inclusive."""
    return release_day - timedelta(days=14), release_day + timedelta(days=28)


@dataclass(frozen=True)
class MetricSelection:
    product_key: UUID | str
    contract_id: UUID | str
    mapping_id: UUID | str
    metric_key: str
    release: str | None = None


@dataclass(frozen=True)
class ChartRequest:
    target: ReleaseAnchor
    start: datetime
    end: datetime
    cutoff: datetime
    comparison: ReleaseAnchor | None = None
    comparison_start: datetime | None = None
    comparison_end: datetime | None = None
    classifications: tuple[tuple[str, str], ...] = ()
    metrics: tuple[MetricSelection, ...] = ()
    history_mode: str = "strict"
    comparable_collection_accounting: bool = False


@dataclass(frozen=True)
class ResolvedRelease:
    product: Product
    date: date | None
    anchor_source: str
    reviewed: bool
    claim_id: UUID | None = None
    dossier_id: UUID | None = None
    fingerprint: str | None = None
    milestone_kind: str | None = None


@dataclass(frozen=True)
class ResolvedRequest:
    request: ChartRequest
    target: ResolvedRelease
    comparison: ResolvedRelease | None
    metrics: tuple["ResolvedMetric", ...]
    limited_sources: tuple[str, ...] = ()
    release_catalog_states: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ResolvedMetric:
    selection: MetricSelection
    mapping: SourceSubjectMapping | None
    unavailable_reason: str | None = None


def _resolve_metric(
    selection: MetricSelection,
    product_keys: set[UUID],
    *,
    source_use_override=False,
    discovered=None,
    catalog_states=None,
) -> ResolvedMetric:
    if not isinstance(selection, MetricSelection):
        raise TypeError("invalid metric selection")
    if selection.release not in {None, "target", "comparison"}:
        raise ValueError("unknown release selection")
    if discovered is not None:
        mapping = discovered[selection.mapping_id]
    else:
        try:
            mapping = (
                SourceSubjectMapping.objects.select_related("subject", "contract")
                .filter(
                    pk=selection.mapping_id,
                    contract_id=selection.contract_id,
                    purpose="metric",
                )
                .first()
            )
        except (ValidationError, ValueError):
            mapping = None
    if mapping is None or mapping.contract is None:
        return ResolvedMetric(selection, None, "mapping_unavailable")
    if (
        not mapping.reviewed_by.strip()
        or not mapping.evidence_url.strip()
        or not mapping.contract.reviewed_by.strip()
    ):
        return ResolvedMetric(selection, None, "mapping_unreviewed")
    try:
        requested_product = UUID(str(selection.product_key))
    except (TypeError, ValueError):
        return ResolvedMetric(selection, None, "product_unavailable")
    if (
        requested_product not in product_keys
        or mapping.subject.subject_kind != "product"
        or mapping.subject.product_id != requested_product
    ):
        return ResolvedMetric(selection, None, "mapping_product_mismatch")
    from core.collection_identity import release_metric_catalog_state

    if catalog_states is None:
        catalog_states = {}
    if mapping.pk not in catalog_states:
        catalog_states[mapping.pk] = release_metric_catalog_state(mapping)
    if catalog_states[mapping.pk] == "":
        return ResolvedMetric(selection, None, "release_mapping_no_longer_qualified")
    configured = mapping.contract.source_configuration.get(mapping.source_id, {})
    if not any(
        row.get("metric_key") == selection.metric_key
        for row in configured.get("definitions", [])
    ):
        return ResolvedMetric(selection, None, "metric_not_in_contract")
    if not source_use_override:
        try:
            enforce_use(
                mapping.contract,
                {"lines": [{"source": mapping.source_id}]},
                "internal_analysis",
            )
        except UseNotPermitted:
            return ResolvedMetric(selection, None, "source_use_not_permitted")
    return ResolvedMetric(selection, mapping)


def _discover_metrics(
    product_keys: set[UUID], *, single_template=False
) -> tuple[
    tuple[MetricSelection, ...], dict[UUID, SourceSubjectMapping], tuple[str, ...]
]:
    queryset = (
        SourceSubjectMapping.objects.filter(
            purpose="metric",
            contract__isnull=False,
            subject__subject_kind="product",
            subject__product_id__in=product_keys,
        )
        .select_related("subject", "contract")
        .order_by("source_id", "pk")
    )
    limited = []
    supported = {(src, key) for src, key, _, _ in SINGLE_BRAND_METRICS}
    if single_template:
        mappings = []
        for source in sorted({src for src, _ in supported}):
            cohort = list(queryset.filter(source_id=source)[:101])
            if len(cohort) > 100:
                limited.append(source)
                continue
            mappings.extend(cohort)
    else:
        mappings = list(queryset[:101])
    if not single_template and len(mappings) > 100:
        raise ValueError("too many reviewed source mappings; select metrics explicitly")
    selections = []
    for mapping in mappings:
        config = mapping.contract.source_configuration.get(mapping.source_id, {})
        for definition in config.get("definitions", []):
            if (
                single_template
                and mapping.source_id != "arena"
                and (mapping.source_id, definition.get("metric_key")) not in supported
            ):
                continue
            if definition.get("metric_key"):
                selections.append(
                    MetricSelection(
                        mapping.subject.product_id,
                        mapping.contract_id,
                        mapping.pk,
                        definition["metric_key"],
                    )
                )
    if not single_template and len(selections) > 100:
        raise ValueError("too many metrics; select a smaller set")
    return (
        tuple(selections),
        {mapping.pk: mapping for mapping in mappings},
        tuple(limited),
    )


def _resolve_anchor(
    anchor: ReleaseAnchor, *, cutoff: datetime, history_mode: str
) -> ResolvedRelease:
    if not (anchor.pulse and anchor.dossier_id and anchor.date is None) and (
        not isinstance(anchor.date, date) or isinstance(anchor.date, datetime)
    ):
        raise TypeError("release anchor requires a date")
    if not anchor.source or not anchor.source.strip():
        raise ValueError("release anchor requires a source")
    try:
        product = Product.objects.get(product_key=anchor.product_key)
    except (Product.DoesNotExist, ValidationError, ValueError) as exc:
        raise ValueError("unknown product") from exc
    if anchor.dossier_id is not None:
        from core.release_chart_handoff import (
            resolve_pulse_chart_release,
            resolve_release,
        )

        resolve = resolve_pulse_chart_release if anchor.pulse else resolve_release
        qualified = resolve(anchor.dossier_id, cutoff=cutoff)
        if (
            qualified.product_key != product.product_key
            or qualified.date != anchor.date
            or qualified.source != anchor.source
            or qualified.claim_id != anchor.claim_id
            or qualified.review_id != anchor.review_id
            or qualified.fingerprint != anchor.fingerprint
        ):
            raise ValueError("qualified release evidence changed")
        return ResolvedRelease(
            product,
            anchor.date,
            qualified.source,
            qualified.review_id is not None,
            qualified.claim_id,
            qualified.dossier_id,
            qualified.fingerprint,
            qualified.milestone_kind,
        )
    if anchor.source in {"p2-qualified", "dossier-reviewed"} or anchor.fingerprint:
        raise ValueError("qualified release requires dossier evidence")
    if (anchor.review_id is None) != (anchor.claim_id is None):
        raise ValueError("review and claim must be provided together")
    if anchor.review_id is None:
        return ResolvedRelease(product, anchor.date, anchor.source, False)

    release = (
        ProductReleaseDetail.objects.filter(review_id=anchor.review_id, product=product)
        .select_related("review")
        .first()
    )
    claim = (
        EventDossierClaim.objects.filter(
            pk=anchor.claim_id,
            claim_kind_reference__code__in=("announcement", "release_report"),
            event_dossier_source__event_dossier_id=release.review.event_dossier_id,
            review_decisions__review=release.review,
            review_decisions__disposition="accepted",
        ).first()
        if release
        else None
    )
    if claim is None or (
        claim.reported_product_id is not None
        and claim.reported_product_id != product.pk
    ):
        raise ValueError("release claim does not match product review")
    claim_date = claim.effective_date or (
        claim.effective_at.date() if claim.effective_at else None
    )
    if claim_date != anchor.date:
        raise ValueError("release claim date does not match anchor")
    if history_mode == "strict" and (
        claim.recorded_at > cutoff
        or claim.event_dossier_source.linked_at > cutoff
        or release.review.recorded_at > cutoff
    ):
        raise ValueError("release claim or review was recorded after cutoff")
    return ResolvedRelease(product, anchor.date, anchor.source, True, claim.pk)


def validate_request(
    request: ChartRequest, *, source_use_override=False, single_template=False
) -> ResolvedRequest:
    """Validate exact half-open bounds and resolve named Products without writes."""
    if not isinstance(request.comparable_collection_accounting, bool):
        raise TypeError("collection accounting declaration must be boolean")
    timestamps = [request.start, request.end, request.cutoff]
    if any(
        not isinstance(value, datetime) or value.utcoffset() is None
        for value in timestamps
    ):
        raise ValueError("window and cutoff must be timezone-aware")
    if any(value.utcoffset() != timedelta(0) for value in timestamps):
        raise ValueError("window and cutoff must use UTC")
    if request.start >= request.end:
        raise ValueError("window end must follow start")
    if request.end - request.start > timedelta(days=366):
        raise ValueError("window may not exceed 366 days")
    if request.history_mode not in {"strict", "hindsight"}:
        raise ValueError("unknown history mode")
    if request.comparison is None:
        if request.comparison_start is not None or request.comparison_end is not None:
            raise ValueError("comparison window requires a comparison release")
    else:
        start, end = request.comparison_start, request.comparison_end
        if (
            not all(
                isinstance(value, datetime) and value.utcoffset() == timedelta(0)
                for value in (start, end)
            )
            or start >= end
            or end - start > timedelta(days=366)
        ):
            raise ValueError("invalid comparison window")
    categories = {
        "post_type": set(CANONICAL_POST_TYPE_KEYS)
        | {
            canonical
            for dimension, _, canonical in TAXONOMY_KEY_CROSSWALK
            if dimension == "post_type"
        },
        "sentiment": set(SENTIMENT_KEYS),
        "audience": set(AUDIENCE_TOPIC_KEYS),
        "geopolitics": set(GEOPOLITICAL_MODE_KEYS),
    }
    if any(
        not isinstance(item, (tuple, list))
        or len(item) != 2
        or item[0] not in categories
        or item[1] not in categories[item[0]]
        for item in request.classifications
    ):
        raise ValueError("invalid classification filter")
    target = _resolve_anchor(
        request.target, cutoff=request.cutoff, history_mode=request.history_mode
    )
    comparison = (
        _resolve_anchor(
            request.comparison, cutoff=request.cutoff, history_mode=request.history_mode
        )
        if request.comparison
        else None
    )
    product_keys = {target.product.product_key}
    if comparison:
        product_keys.add(comparison.product.product_key)
    selections, discovered, limited = request.metrics, None, ()
    if not selections:
        selections, discovered, limited = _discover_metrics(
            product_keys, single_template=single_template
        )
    if (
        not request.metrics
        and comparison
        and comparison.product.product_key == target.product.product_key
    ):
        selections = tuple(
            replace(selection, release=role)
            for selection in selections
            for role in ("target", "comparison")
        )
    if (request.metrics or not single_template) and len(selections) > 100:
        raise ValueError("too many metrics; select a smaller set")
    catalog_states = {}
    metrics = tuple(
        _resolve_metric(
            metric,
            product_keys,
            source_use_override=source_use_override,
            discovered=discovered,
            catalog_states=catalog_states,
        )
        for metric in selections
    )
    for metric in metrics:
        expected = comparison if metric.selection.release == "comparison" else target
        if metric.selection.release is not None and (
            expected is None
            or str(metric.selection.product_key) != str(expected.product.product_key)
        ):
            raise ValueError("metric selection does not match its release")
    return ResolvedRequest(
        request,
        target,
        comparison,
        metrics,
        limited,
        tuple(
            (str(pk), state)
            for pk, state in catalog_states.items()
            if state is not None
        ),
    )


def brand_discussion(resolved: ResolvedRequest, *, comparison: bool = False) -> dict:
    """Count current brand discussion without writing persistent snapshots.

    Post-brand memberships and current classification projections do not retain
    enough history for strict as-known replay. Hindsight is explicitly labeled.
    """
    from collections import Counter

    from core.discussion_windows import _calculate, _inputs
    from core.models import Post

    request = resolved.request
    release = resolved.comparison if comparison else resolved.target
    if release is None:
        raise ValueError("comparison release is unavailable")
    if not release.product.brand_id:
        return {
            "scope": "brand_discussion",
            "status": "brand_unavailable",
            "post_count": None,
        }
    if request.history_mode == "strict":
        return {
            "scope": "brand_discussion",
            "status": "historical_membership_unavailable",
            "post_count": None,
            "warning": "Stored brand membership and classifications lack complete as-known history.",
        }
    start = request.comparison_start if comparison else request.start
    end = request.comparison_end if comparison else request.end
    end = min(end, request.cutoff)
    if end <= start:
        return {
            "scope": "brand_discussion",
            "status": "outside_cutoff",
            "post_count": None,
            "warning": "The requested window begins at or after the evidence cutoff.",
        }
    if (
        Post.objects.filter(
            brands__brand_id=release.product.brand_id,
            created_at__gte=start,
            created_at__lt=end,
        )
        .values("pk")[:100001]
        .count()
        > 100000
    ):
        return {
            "scope": "brand_discussion",
            "status": "window_too_large",
            "post_count": None,
            "warning": "Narrow the window to at most 100,000 stored posts.",
        }
    posts, states, projections = _inputs(release.product.brand_id, start, end)
    requested = set(request.classifications)
    counts = Counter()
    daily = Counter()
    selected = 0
    for post in posts:
        post_id = post["tweet_id"]
        state = states.get(post_id)
        if state is None:
            counts["unclassified"] += 1
            counts["legacy"] += 1
        elif not (
            state["contract_version"] == CONTRACT_VERSION
            and state["taxonomy_version"] in COMPATIBLE_TAXONOMY_VERSIONS
        ):
            counts["excluded"] += 1
        elif state["outcome"] != "classified":
            counts["unclassified"] += 1
        else:
            counts["classified"] += 1
        if requested:
            categories = {
                (row["dimension"], row["category"])
                for row in _calculate(
                    [post], states, projections, "historical_inclusive"
                )
                if row["count"]
            }
            if not categories.intersection(requested):
                continue
        selected += 1
        daily[post["created_at"].date().isoformat()] += 1
    bucket = datetime.combine(start.date(), datetime.min.time(), tzinfo=UTC)
    while bucket < end:
        daily.setdefault(bucket.date().isoformat(), 0)
        bucket += timedelta(days=1)
    return {
        "scope": "brand_discussion",
        "status": "stored_only",
        "post_count": selected,
        "total_post_count": len(posts),
        "classification": dict(counts),
        "daily": dict(sorted(daily.items())),
        "history_mode": "hindsight",
        "coverage": "historical_completeness_unknown",
        "warning": "Current stored projections may include later evidence; historical collection may be incomplete.",
    }


_SEMANTIC_DEFINITION_EXCLUDED_FIELDS = frozenset({"id", "version", "required"})

_FALLBACK_CATALOG_SCOPES = {
    "hf": ("model", "repo_id"),
    "github": ("repository_id",),
    "openrouter": ("rankings_permaslug", "catalog_id"),
    "arena": ("arena_model_name",),
    "opencode": ("model_id",),
}


@dataclass(frozen=True)
class _FallbackIdentity:
    """Read-only hindsight identity descriptor backed by a reviewed catalog row or unique HF repo_id."""

    source_id: str
    product: Product
    external_identifier: str
    normalized_identifier: str
    observation_subject_kind: str
    exact_identifiers: tuple[str, ...]
    state_token: tuple[str, str]
    mapping: SourceSubjectMapping | None = None
    arena_board: str | None = None
    arena_category: str | None = None
    arena_reasoning: str = ""
    arena_board_label: str = ""


def _semantic_definition_signature(snapshot_or_metric):
    """Semantic measurement contract ignoring id, version, and required flags."""
    from core.benchmark_metric_identity import definition_snapshot

    snap = (
        snapshot_or_metric
        if isinstance(snapshot_or_metric, dict)
        else definition_snapshot(snapshot_or_metric)
    )
    return {
        k: v for k, v in snap.items() if k not in _SEMANTIC_DEFINITION_EXCLUDED_FIELDS
    }


def _fallback_chart_definition(source, key):
    """Resolve the canonical semantic SourceMetric definition for a hindsight fallback read."""
    from decimal import Decimal, InvalidOperation

    from core.benchmark_metric_identity import definition_snapshot
    from core.models import SourceMetric

    objs = list(SourceMetric.objects.filter(source_id=source, metric_key=key).order_by("version", "pk"))
    if not objs:
        return None
    snapshots = [definition_snapshot(obj) for obj in objs]
    signatures = [_semantic_definition_signature(snap) for snap in snapshots]
    if any(sig != signatures[0] for sig in signatures[1:]):
        return None
    frozen = snapshots[0]
    try:
        rolling_days = Decimal(str(frozen.get("window_amount")))
    except (InvalidOperation, TypeError, ValueError):
        rolling_days = None
    if (
        source == "hf"
        and key == "downloads"
        and not (
            frozen.get("unit") == "downloads"
            and frozen.get("window_mode") == "rolling"
            and rolling_days == Decimal(30)
            and frozen.get("window_unit") == "day"
        )
    ):
        return None
    return frozen


def _discover_hindsight_fallbacks(product, sources):
    """Find guarded read-only catalog or unique HF repo_id identities for unmapped sources."""
    from collections import defaultdict

    from core.collection_identity import catalog_fallback_state
    from core.models import DataSource

    if not sources or not isinstance(product, Product):
        return {}, {}, ()
    enabled_sources = {
        ds.pk: ds
        for ds in DataSource.objects.filter(pk__in=sources, enabled=True)
    }
    fallbacks = defaultdict(list)
    diagnostics = {}
    state_tokens = []
    for source in sources:
        if source not in enabled_sources:
            diagnostics[source] = "source_use_not_permitted"
    active_sources = [s for s in sources if s in enabled_sources]
    if not active_sources:
        return fallbacks, diagnostics, tuple(state_tokens)

    allowed_scopes = {
        scope for s in active_sources for scope in _FALLBACK_CATALOG_SCOPES.get(s, ())
    }
    raw_catalog = list(
        SourceSubjectMapping.objects.filter(
            purpose="catalog",
            source_id__in=active_sources,
            subject__subject_kind="product",
            subject__product_id=product.product_key,
            identifier_scope__code__in=allowed_scopes,
        )
        .select_related("subject__product", "publisher_account", "identifier_scope")
        .order_by("source_id", "pk")[:501]
    )
    by_source = defaultdict(list)
    for row in raw_catalog:
        if row.identifier_scope_code in _FALLBACK_CATALOG_SCOPES.get(row.source_id, ()):
            by_source[row.source_id].append(row)

    for source in active_sources:
        rows = by_source.get(source, [])
        if len(rows) > 100:
            diagnostics[source] = "source_mapping_limit_exceeded"
            continue
        valid = []
        saw_non_dedicated = False
        saw_unqualified = False
        for row in rows:
            if not dedicated_product_mapping(row):
                saw_non_dedicated = True
                continue
            state = catalog_fallback_state(row)
            if not state:
                saw_unqualified = True
                continue
            valid.append((row, state))
        if valid:
            obs_kind = "repository" if source in {"hf", "github"} else "model"
            if source != "arena":
                distinct_norms = {row.normalized_identifier for row, _ in valid}
                if len(distinct_norms) != 1:
                    diagnostics[source] = "mapping_ambiguous"
                    continue
                row, state = valid[0]
                exact_ids = [row.external_identifier]
                if (
                    source == "hf"
                    and product.repo_id
                    and product.repo_id.casefold() == row.normalized_identifier
                    and product.repo_id not in exact_ids
                ):
                    exact_ids.append(product.repo_id)
                token = (f"catalog:{row.pk}", state)
                state_tokens.append(token)
                fallbacks[source].append(
                    _FallbackIdentity(
                        source_id=source,
                        product=product,
                        external_identifier=row.external_identifier,
                        normalized_identifier=row.normalized_identifier,
                        observation_subject_kind=obs_kind,
                        exact_identifiers=tuple(exact_ids),
                        state_token=token,
                        mapping=row,
                    )
                )
            else:
                for row, state in valid:
                    board, category, reasoning = _arena_mapping_dimensions(row)
                    token = (f"catalog:{row.pk}", state)
                    state_tokens.append(token)
                    fallbacks[source].append(
                        _FallbackIdentity(
                            source_id="arena",
                            product=product,
                            external_identifier=row.external_identifier,
                            normalized_identifier=row.normalized_identifier,
                            observation_subject_kind="model",
                            exact_identifiers=(row.external_identifier,),
                            state_token=token,
                            mapping=row,
                            arena_board=board,
                            arena_category=category,
                            arena_reasoning=reasoning,
                            arena_board_label=_arena_source_fields(row).get("board") or "",
                        )
                    )
            continue

        # Tier 2 fallback: attested unique products.repo_id (HF models only).
        if (
            source == "hf"
            and not rows
            and product.repo_id
            and "/" in product.repo_id
            and product.hf_type == "model"
            and product.private is not True
            and product.disabled is not True
        ):
            repo_norm = product.repo_id.casefold()
            duplicate_product = (
                Product.objects.filter(repo_id=product.repo_id)
                .exclude(pk=product.pk)
                .exists()
            )
            conflicting_mapping = (
                SourceSubjectMapping.objects.filter(
                    source_id="hf",
                    normalized_identifier=repo_norm,
                )
                .exclude(
                    subject__subject_kind="product",
                    subject__product_id=product.product_key,
                )
                .exists()
            )
            if duplicate_product or conflicting_mapping:
                diagnostics["hf"] = "mapping_ambiguous"
            else:
                token = (f"repo:{product.product_key}", f"hf:{product.repo_id}")
                state_tokens.append(token)
                fallbacks["hf"].append(
                    _FallbackIdentity(
                        source_id="hf",
                        product=product,
                        external_identifier=product.repo_id,
                        normalized_identifier=repo_norm,
                        observation_subject_kind="repository",
                        exact_identifiers=(product.repo_id,),
                        state_token=token,
                        mapping=None,
                    )
                )
            continue

        if saw_non_dedicated:
            diagnostics[source] = "non_dedicated_mapping"
        elif saw_unqualified:
            diagnostics[source] = "mapping_unreviewed"
        else:
            diagnostics[source] = "no_catalog_mapping"
    return fallbacks, diagnostics, tuple(state_tokens)


def _single_chart_definition(mapping, key):
    """Resolve the reviewed frozen definition, rejecting drift and wrong windows."""
    from decimal import Decimal, InvalidOperation

    from core.benchmark_metric_identity import definition_snapshot
    from core.models import SourceMetric

    definitions = [
        d
        for d in mapping.contract.source_configuration.get(mapping.source_id, {}).get(
            "definitions", []
        )
        if d.get("metric_key") == key
    ]
    if len(definitions) != 1:
        return None
    frozen = definitions[0]
    obj = SourceMetric.objects.filter(pk=frozen.get("id")).first()
    if obj is None or definition_snapshot(obj) != frozen:
        return None
    try:
        rolling_days = Decimal(str(frozen.get("window_amount")))
    except (InvalidOperation, TypeError, ValueError):
        rolling_days = None
    if (
        mapping.source_id == "hf"
        and key == "downloads"
        and not (
            frozen.get("unit") == "downloads"
            and frozen.get("window_mode") == "rolling"
            and rolling_days == Decimal(30)
            and frozen.get("window_unit") == "day"
        )
    ):
        return None
    return frozen


def _exact_utc_day(value, day, *, partial_through=None):
    """Check the actual UTC period, with a separately verified open-day cutoff."""
    try:
        midnight = datetime.combine(
            date.fromisoformat(day), datetime.min.time(), tzinfo=UTC
        )
        start = value["window_start_at"]
        end = value["window_end_at"]
        if isinstance(start, str):
            start = datetime.fromisoformat(start)
        if isinstance(end, str):
            end = datetime.fromisoformat(end)
        if partial_through is not None:
            return (
                value.get("temporal_status") == "date_only"
                and value.get("source_timezone") == "UTC"
                and start == midnight
                and end == datetime.fromisoformat(partial_through)
                and midnight < end < midnight + timedelta(days=1)
            )
        return (
            value.get("temporal_status") == "exact"
            and value.get("source_timezone") == "UTC"
            and start == midnight
            and end == midnight + timedelta(days=1)
        )
    except (KeyError, ValueError, TypeError):
        return False


def _opencode_chart_dates(packet, start, end, capture_since):
    if capture_since is None:
        return [(start.date() - timedelta(days=1)).isoformat(), end.date().isoformat()]
    return sorted({
        row["period_label_date"] or row["as_of_date"]
        for row in packet["values"]
        if row["period_label_date"] or row["as_of_date"]
    })


def metric_series(
    resolved: ResolvedRequest,
    index: int,
    *,
    source_use_override=False,
    single_template=False,
    split_arena=False,
    capture_since=None,
) -> dict:
    """Read retained metric evidence with source rights and availability checks."""
    from collections import defaultdict

    from core.benchmark_forecast_inputs import forecast_inputs

    metric = resolved.metrics[index]
    if metric.mapping is None:
        return {
            "status": "unavailable",
            "reason": metric.unavailable_reason,
            "product_key": str(metric.selection.product_key),
            "mapping_id": str(metric.selection.mapping_id),
            "metric": metric.selection.metric_key,
            "points": [],
        }
    request = resolved.request
    mapping = metric.mapping
    release_is_comparison = metric.selection.release == "comparison" or (
        metric.selection.release is None
        and resolved.comparison is not None
        and resolved.comparison.product.product_key
        != resolved.target.product.product_key
        and str(metric.selection.product_key)
        == str(resolved.comparison.product.product_key)
    )
    if release_is_comparison and resolved.comparison is None:
        return {
            "status": "unavailable",
            "reason": "comparison_unavailable",
            "points": [],
        }
    start = request.comparison_start if release_is_comparison else request.start
    end = request.comparison_end if release_is_comparison else request.end
    if single_template and capture_since is None and start >= min(end, request.cutoff):
        return {"status": "unavailable", "reason": "outside_cutoff", "points": []}
    definition = (
        _single_chart_definition(mapping, metric.selection.metric_key)
        if single_template
        else None
    )
    if single_template and definition is None:
        return {
            "status": "unavailable",
            "reason": "definition_incompatible",
            "source": mapping.source_id,
            "metric": metric.selection.metric_key,
            "points": [],
        }
    try:
        packet = forecast_inputs(
            mapping.contract,
            request.cutoff,
            mapping_ids=[mapping.pk],
            mode="operational"
            if request.history_mode == "strict"
            else "retrospective_research",
            use="internal_analysis",
            chart_source_use_override=source_use_override,
            **(
                {
                    "chart_metric_key": metric.selection.metric_key,
                    "chart_window_start": capture_since or start,
                    "chart_window_end": request.cutoff if capture_since else min(end, request.cutoff),
                    "capture_since": capture_since,
                    "direct_hf_snapshot": bool(
                        getattr(getattr(request, "target", None), "dossier_id", None)
                        and mapping.source_id == "hf"
                        and metric.selection.metric_key == "downloads"
                    ),
                    "captured_hf_snapshot": bool(
                        getattr(request.target, "pulse", False)
                        and mapping.source_id == "hf"
                        and metric.selection.metric_key == "downloads"
                        and dedicated_product_mapping(mapping)
                    ),
                }
                if single_template and (capture_since is not None or start < min(end, request.cutoff))
                else {}
            ),
        )
    except (UseNotPermitted, ValueError) as exc:
        return {
            "status": "unavailable",
            "reason": str(exc),
            "source": mapping.source_id,
            "metric": metric.selection.metric_key,
            "mapping_id": str(mapping.pk),
            "points": [],
        }
    opencode_rows = None
    checked_at = {}
    if mapping.source_id == "opencode":
        from core.benchmark_opencode import selected_rows
        from core.models import CollectionRun

        days = _opencode_chart_dates(packet, start, end, capture_since)
        opencode_rows = selected_rows(
            mapping.contract,
            [mapping.pk],
            days[0],
            days[-1],
            cutoff=request.cutoff if capture_since or request.history_mode == "strict" else None,
            canonical=True,
        ) if days else {}
        if capture_since is not None:
            checked_at = {
                str(run_id): observed for run_id, observed in CollectionRun.objects.filter(
                    pk__in={row["check_run_id"] for row in opencode_rows.values()},
                    direct_ingestion=True,
                    observed_at__range=(capture_since, request.cutoff),
                ).values_list("pk", "observed_at")
            }
    direct_runs = set()
    if mapping.source_id == "hf":
        from core.models import CollectionRun

        direct_runs = {
            str(run_id)
            for run_id in CollectionRun.objects.filter(
                pk__in=[row["run_id"] for row in packet["values"]],
                direct_ingestion=True,
            ).values_list("pk", flat=True)
        }
    by_scope = defaultdict(lambda: defaultdict(list))
    if split_arena:
        native_board, native_category, _ = _arena_mapping_dimensions(mapping)

    for value in packet["values"]:
        if value["metric"] != metric.selection.metric_key:
            continue
        if single_template and str(value.get("metric_definition_id")) != str(
            definition["id"]
        ):
            continue
        scope = None
        if single_template and mapping.source_id == "arena":
            dims = value.get("dimensions") or {}
            scope = (dims.get("config"), dims.get("category"))
            if split_arena and (
                (native_board and scope[0] != native_board)
                or (native_category and scope[1] != native_category)
            ):
                continue
            if not all(scope) or (not split_arena and scope != ("text", "overall")):
                continue
        metadata = value["source_metadata"]
        if single_template and mapping.source_id == "arena":
            day = metadata.get("publication_date") or value["as_of_date"]
        elif single_template and mapping.source_id in {"opencode", "openrouter"}:
            day = value["period_label_date"] or value["as_of_date"]
        else:
            day = (
                metadata.get("archive_snapshot_date")
                or metadata.get("reconstruction_date")
                or value["period_label_date"]
                or value["as_of_date"]
                or (value["as_of_at"] or "")[:10]
                or (
                    (value["first_local_observed_at"] or "")[:10]
                    if mapping.source_id == "hf"
                    else None
                )
            )
        if not day:
            continue
        partial_capture = (
            capture_since is not None and single_template and mapping.source_id == "opencode"
            and metadata.get("period_status") == "partial"
        )
        if (
            single_template
            and mapping.source_id in {"openrouter", "opencode"}
            and not partial_capture
            and not _exact_utc_day(value, day)
        ):
            continue
        if opencode_rows is not None:
            chosen = opencode_rows.get((mapping.external_identifier, day))
            if chosen is None or chosen["observation_id"] != value["observation_id"]:
                continue
            if capture_since is not None:
                capture = checked_at.get(chosen["check_run_id"])
                if capture is None or chosen["check"].get("revision_anomaly"):
                    continue
                value["capture"] = {"checked_at": capture.isoformat(), "check_run_id": chosen["check_run_id"]}
                if partial_capture:
                    through = chosen["check"]["updated_at"]
                    if not _exact_utc_day(value, day, partial_through=through) or datetime.fromisoformat(through) > capture:
                        continue
                    value["capture"].update(period_status="partial", source_period_end=through)
        bucket_start = datetime.fromisoformat(day).replace(tzinfo=UTC)
        bucket_end = bucket_start + timedelta(days=1)
        if bucket_start >= request.cutoff or (
            capture_since is None
            and (bucket_end <= start - timedelta(days=1) or bucket_start >= end)
        ):
            continue
        by_scope[scope][day].append(value)
    if split_arena:
        return {
            "arena_scopes": {
                scope: _metric_points(
                    metric,
                    request,
                    start,
                    end,
                    candidates,
                    direct_runs,
                    single_template,
                    capture_since=capture_since,
                )
                for scope, candidates in by_scope.items()
            }
        }
    scope = (
        ("text", "overall")
        if single_template and mapping.source_id == "arena"
        else None
    )
    return _metric_points(
        metric, request, start, end, by_scope[scope], direct_runs, single_template,
        capture_since=capture_since,
    )


def _snapshot_observed_at(value, bucket, cutoff):
    """Keep an actual observation only when its complete evidence was available."""
    try:
        observed = datetime.fromisoformat(value["first_local_observed_at"])
        if not (bucket <= observed <= cutoff and observed < bucket + timedelta(days=1)):
            return None
        for name in ("import_completed_at", "provider_as_of", "as_of_at", "window_end_at"):
            if value.get(name) and datetime.fromisoformat(value[name]) > cutoff:
                return None
    except (KeyError, TypeError, ValueError):
        return None
    return observed


def _metric_points(
    metric, request, start, end, candidates, direct_runs, single_template, *,
    capture_since=None,
):
    import json
    from decimal import Decimal

    mapping = metric.mapping
    selected = {}
    for day, values in sorted(candidates.items()):
        bucket_start = datetime.fromisoformat(day).replace(tzinfo=UTC)
        complete = bucket_start + timedelta(days=1) <= request.cutoff
        if (
            single_template
            and mapping.source_id == "arena"
            and any(row.get("revision_conflict") for row in values)
        ):
            selected[day] = {
                "date": day,
                "value": None,
                "coverage": "ambiguous_observations",
            }
            continue
        dimensions = {json.dumps(row["dimensions"], sort_keys=True) for row in values}
        if len(dimensions) != 1:
            selected[day] = {
                "date": day,
                "value": None,
                "coverage": "ambiguous_dimensions",
            }
            continue
        def observation_order(row, *, complete=complete):
            direct = row["run_id"] in direct_runs
            proved_capture = row.get("hf_release_capture_proven", False)
            timestamp = row["provider_as_of"] or row["import_completed_at"]
            if not complete and (direct or proved_capture):
                timestamp = row["first_local_observed_at"]
            return (
                mapping.source_id == "hf" and (direct or proved_capture),
                timestamp,
                row["import_completed_at"],
                row["run_id"],
                row["value_id"],
            )

        value = max(values, key=observation_order)
        same_revision = [
            row
            for row in values
            if row["run_id"] == value["run_id"]
            and row["provider_as_of"] == value["provider_as_of"]
            and row["import_completed_at"] == value["import_completed_at"]
        ]
        if len({(row["value"], row["unit"]) for row in same_revision}) > 1:
            selected[day] = {
                "date": day,
                "value": None,
                "coverage": "ambiguous_observations",
            }
            continue
        partial_source = value["source_metadata"].get("period_status") == "partial"
        captured_partial = capture_since is not None and bool(value.get("capture", {}).get("source_period_end"))
        observed_at = None
        if (
            not complete
            and single_template
            and getattr(getattr(request, "target", None), "dossier_id", None)
            and mapping.source_id == "hf"
            and metric.selection.metric_key == "downloads"
            and (value["run_id"] in direct_runs or value.get("hf_release_capture_proven"))
            and value["window_mode"] == "rolling"
            and not value.get("revision_conflict")
            and not partial_source
        ):
            # This is the provider's rolling counter at retrieval, not a daily total.
            evidence_cutoff = request.cutoff if capture_since is not None else min(end, request.cutoff)
            observed = _snapshot_observed_at(value, bucket_start, evidence_cutoff)
            if observed is not None:
                observed_at = observed.isoformat()
        available = complete or observed_at is not None
        if capture_since is not None and mapping.source_id == "arena":
            # A published board is evidence on its publication day as soon as
            # it is actually acquired, independent of the daily plot bins.
            available = True
        if (complete or capture_since is not None) and getattr(request.target, "pulse", False):
            retained_time = value.get("first_local_observed_at")
            if retained_time and datetime.fromisoformat(retained_time) <= request.cutoff:
                observed_at = retained_time
        selected[day] = {
            "date": day,
            "value": value["value"] if captured_partial or (available and not partial_source) else None,
            "coverage": "partial_source"
            if partial_source
            else "observed"
            if available
            else "partial_window",
            "evidence": {
                "value_id": value["value_id"],
                "observation_id": value["observation_id"],
                **({"observed_at": observed_at} if observed_at else {}),
                **value.get("capture", {}),
            },
            "unit": value["unit"],
            "window_mode": value["window_mode"],
            "measurement_kind": value["measurement_kind"],
        }
    points = []
    bucket = datetime.combine(start.date(), datetime.min.time(), tzinfo=UTC)
    if capture_since is not None:
        points = list(selected.values())
    while capture_since is None and bucket < min(end, request.cutoff):
        day = bucket.date().isoformat()
        point = dict(
            selected.get(day, {"date": day, "value": None, "coverage": "missing"})
        )
        if bucket < start or (
            bucket + timedelta(days=1) > min(end, request.cutoff)
            and not point.get("evidence", {}).get("observed_at")
        ):
            point.update(value=None, coverage="partial_window")
        if mapping.source_id == "hf" and metric.selection.metric_key == "downloads":
            previous = selected.get((bucket.date() - timedelta(days=1)).isoformat(), {})
            point["net_change"] = (
                str(Decimal(str(point["value"])) - Decimal(str(previous["value"])))
                if point["value"] is not None and previous.get("value") is not None
                else None
            )
        points.append(point)
        bucket += timedelta(days=1)
    return {
        "status": "available"
        if any(point["value"] is not None for point in points)
        else "no_observations",
        "source": mapping.source_id,
        "metric": metric.selection.metric_key,
        "history_mode": request.history_mode,
        "points": points,
        "warning": "Hindsight may include later-recovered evidence."
        if request.history_mode == "hindsight"
        else None,
    }


SINGLE_BRAND_METRICS = (
    ("github", "stars", "GitHub stars", "stars"),
    ("github", "forks", "GitHub forks", "forks"),
    ("github", "open_issues", "GitHub open issues", "issues"),
    ("github", "subscribers", "GitHub subscribers", "subscribers"),
    ("github", "repository_size_kb", "GitHub repository size", "kilobytes"),
    ("github", "asset_downloads", "GitHub release asset downloads", "downloads"),
    ("github", "asset_size_bytes", "GitHub release asset size", "bytes"),
    ("openrouter", "total_tokens", "OpenRouter tokens", "tokens / day"),
    ("hf", "downloads", "Hugging Face rolling downloads", "rolling 30-day downloads"),
    ("opencode", "tokens", "OpenCode tokens", "tokens / day"),
    ("opencode", "unique_users", "OpenCode users", "users / day"),
    ("opencode", "sessions", "OpenCode sessions", "sessions / day"),
    ("arena", "rating", "Arena rating", "rating"),
    ("arena", "rank", "Arena rank · last published", "rank · lower is better"),
    ("arena", "rating_lower", "Arena rating lower bound", "rating"),
    ("arena", "rating_upper", "Arena rating upper bound", "rating"),
    ("arena", "variance", "Arena variance", "variance"),
    ("arena", "vote_count", "Arena votes", "votes"),
)


def _arena_source_fields(mapping):
    return mapping.identifier_metadata.get("release_endpoint", {}).get(
        "source_fields", {}
    )


def _arena_mapping_dimensions(mapping):
    native = _arena_source_fields(mapping)
    reasoning = native.get("reasoning")
    if isinstance(reasoning, bool):
        reasoning = "true" if reasoning else "false"
    return (
        native.get("config"),
        native.get("category"),
        str(reasoning) if reasoning is not None else "",
    )


def _unmapped_exact_values(
    mapping, key, start, end, *, split_arena=False, include_cutoff_day=False
):
    """Read pre-crosswalk evidence through a reviewed mapping or guarded hindsight fallback."""
    from collections import defaultdict

    from django.db.models import Q

    from core.models import MetricValue, SourceSubjectMapping

    is_fallback = isinstance(mapping, _FallbackIdentity)
    source = mapping.source_id
    if source not in {"hf", "github", "openrouter", "opencode", "arena"}:
        return {}
    if is_fallback:
        if source == "github" and (
            mapping.mapping is None or not dedicated_product_mapping(mapping.mapping)
        ):
            return {}
        frozen = _fallback_chart_definition(source, key)
        product_key = mapping.product.product_key
        subject_id = mapping.mapping.subject_id if mapping.mapping is not None else None
        obs_subject_kind = mapping.observation_subject_kind
        exact_identifiers = list(mapping.exact_identifiers)
        normalized_identifier = mapping.normalized_identifier
        source_mapping = mapping.mapping
    else:
        if source == "github" and not dedicated_product_mapping(mapping):
            return {}
        frozen = _single_chart_definition(mapping, key)
        product_key = mapping.subject.product_id
        subject_id = mapping.subject_id
        obs_subject_kind = "repository" if source in {"hf", "github"} else "model"
        exact_identifiers = [mapping.external_identifier]
        if (
            source == "hf"
            and getattr(mapping.subject, "product", None) is not None
            and mapping.subject.product.repo_id
            and mapping.subject.product.repo_id.casefold() == mapping.normalized_identifier
            and mapping.subject.product.repo_id not in exact_identifiers
        ):
            exact_identifiers.append(mapping.subject.product.repo_id)
        normalized_identifier = mapping.normalized_identifier
        source_mapping = mapping
    if frozen is None:
        return {}
    expected_signature = _semantic_definition_signature(frozen)
    ambiguous_qs = SourceSubjectMapping.objects.filter(
        source_id=source,
        normalized_identifier=normalized_identifier,
    )
    if subject_id is not None:
        ambiguous_qs = ambiguous_qs.exclude(subject_id=subject_id)
    else:
        ambiguous_qs = ambiguous_qs.exclude(
            subject__subject_kind="product", subject__product_id=product_key
        )
    identity_ambiguous = ambiguous_qs.exists()
    rows = MetricValue.objects.filter(
        source_metric__source_id=source,
        source_metric__metric_key=key,
        observation__source_identifier__in=exact_identifiers,
        observation__source_subject_kind=obs_subject_kind,
        observation__run__job__source_id=source,
        observation__mapping__isnull=True,
        observation__status="ok",
        observation__run__status__in=["success", "partial"],
    ).filter(
        Q(observation__product__isnull=True)
        | Q(observation__product__product_key=product_key)
    )
    if identity_ambiguous:
        # An unscoped observation may still be attributed when the existing
        # product relation independently identifies this exact product.
        rows = rows.filter(observation__product__product_key=product_key)
    rows = rows.filter(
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
    )
    if split_arena:
        if is_fallback:
            native_board = mapping.arena_board
            native_category = mapping.arena_category
            reasoning = mapping.arena_reasoning
            board_label = mapping.arena_board_label
            configured_board = native_board
        else:
            native_board, native_category, reasoning = _arena_mapping_dimensions(mapping)
            board_label = _arena_source_fields(mapping).get("board")
            configured_board = mapping.contract.source_configuration[source].get("config")
        if native_board:
            rows = rows.filter(observation__config_key=native_board)
        if native_category:
            rows = rows.filter(observation__category_key=native_category)
        # A legacy row stores its model ID, board and category. There is no
        # reasoning column. It cannot establish which same-ID setting applied.
        other_variant_scopes = []
        if not reasoning and source_mapping is not None:
            siblings = list(
                SourceSubjectMapping.objects.filter(
                    Q(
                        identifier_metadata__release_endpoint__source_fields__has_key="reasoning"
                    )
                    | Q(
                        identifier_metadata__release_endpoint__source_fields__has_key="board"
                    ),
                    purpose=source_mapping.purpose,
                    source_id=source,
                    subject_id=source_mapping.subject_id,
                    normalized_identifier=source_mapping.normalized_identifier,
                )
                .exclude(pk=source_mapping.pk)
                .select_related("contract")[:101]
            )
            if len(siblings) > 100:
                raise ValueError("too many Arena variants")
            for sibling in siblings:
                other_config, other_category, other_reasoning = (
                    _arena_mapping_dimensions(sibling)
                )
                other_board = _arena_source_fields(sibling).get("board")
                if other_reasoning or (other_board and other_board != board_label):
                    sibling_cfg = (
                        sibling.contract.source_configuration[source].get("config")
                        if sibling.contract_id
                        else None
                    )
                    other_variant_scopes.append(
                        (
                            other_config or sibling_cfg,
                            other_category,
                        )
                    )
        if configured_board:
            # A historical row on another board needs its own Product attribution.
            rows = rows.filter(
                Q(observation__config_key=configured_board)
                | Q(observation__product__product_key=product_key)
            )
    if source == "arena" and not split_arena:
        rows = rows.filter(
            observation__config_key="text", observation__category_key="overall"
        )
    rows = list(
        rows.select_related("source_metric", "observation__run__job").order_by("pk")[
            :10001
        ]
    )
    if len(rows) > 10000:
        raise ValueError("source evidence exceeds the bounded read")
    groups = defaultdict(lambda: defaultdict(list))
    conflicts = defaultdict(set)
    ambiguous = defaultdict(set)
    for row in rows:
        obs = row.observation
        scope = (obs.config_key, obs.category_key) if split_arena else None
        if split_arena and not all(scope):
            continue
        if source == "arena":
            day = obs.published_date or obs.source_record_date or row.as_of_date
        elif source in {"opencode", "openrouter"}:
            day = row.period_label_date or row.as_of_date
        else:
            day = (
                obs.archive_snapshot_date
                or obs.reconstruction_date
                or row.period_label_date
                or row.as_of_date
                or (row.as_of_at.date() if row.as_of_at else None)
            )
        if include_cutoff_day:
            if day is None or not start.date() <= day <= end.date():
                continue
            bucket_start = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
            if bucket_start < start or bucket_start > end:
                continue
        else:
            if day is None or not start.date() <= day < end.date():
                continue
            bucket_start = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
            if bucket_start < start or bucket_start + timedelta(days=1) > end:
                continue
        if split_arena and (
            reasoning
            or any(
                (not board or board == scope[0])
                and (not category or category == scope[1])
                for board, category in other_variant_scopes
            )
        ):
            ambiguous[scope].add(day)
            continue
        if obs.revision_conflict or obs.period_status == "partial":
            if source == "arena":
                conflicts[scope].add(day)
            continue
        if source in {"openrouter", "opencode"} and not _exact_utc_day(
            {
                "temporal_status": row.temporal_status,
                "source_timezone": row.source_timezone_reference_id,
                "window_start_at": row.window_start_at,
                "window_end_at": row.window_end_at,
            },
            day.isoformat(),
        ):
            continue
        definition = row.source_metric
        if _semantic_definition_signature(definition) != expected_signature:
            if source == "arena":
                conflicts[scope].add(day)
            continue
        groups[scope][day].append(row)
    if split_arena:
        result = {}
        for scope in groups.keys() | conflicts.keys() | ambiguous.keys():
            days = _legacy_daily_values(
                source, groups[scope], conflicts[scope], mapping
            )
            for day in ambiguous[scope]:
                days.setdefault(
                    day.isoformat(), {"value": None, "coverage": "ambiguous_variant"}
                )
            result[scope] = days
        return result
    return _legacy_daily_values(source, groups[None], conflicts[None], mapping)


def _legacy_daily_values(source, grouped, invalid_days, mapping):
    from decimal import Decimal

    is_fallback = isinstance(mapping, _FallbackIdentity)
    identity_mapping = mapping.mapping if is_fallback else mapping
    result = {}
    epoch = datetime.min.replace(tzinfo=UTC)
    for day, candidates in grouped.items():

        def revision(row):
            run = row.observation.run
            return (
                source == "hf" and bool(run.direct_ingestion),
                run.source_as_of or run.completed_at or epoch,
                run.completed_at or epoch,
            )

        newest = max(revision(row) for row in candidates)
        latest = [row for row in candidates if revision(row) == newest]
        numbers = {
            Decimal(
                str(
                    row.integer_value
                    if row.integer_value is not None
                    else row.float_value
                )
            )
            for row in latest
        }
        if len(numbers) != 1:
            invalid_days.add(day)
            continue
        row = max(latest, key=lambda value: value.pk)
        evidence_payload = {
            "value_id": row.pk,
            "observation_id": row.observation_id,
            "mapping_id": None,
        }
        if identity_mapping is not None:
            evidence_payload["identity_mapping_id"] = str(identity_mapping.pk)
        else:
            evidence_payload["identity_basis"] = "product_repo_id"
            evidence_payload["product_repo_id"] = mapping.external_identifier
        result[day.isoformat()] = {
            "value": next(iter(numbers)),
            "evidence": evidence_payload,
        }
    for day in invalid_days:
        result[day.isoformat()] = {
            "value": None,
            "coverage": "conflict",
            "evidence": None,
        }
    return result


def _complete_utc_window(start, end, cutoff):
    start_day = datetime.combine(start.date(), datetime.min.time(), tzinfo=UTC)
    if start_day < start:
        start_day += timedelta(days=1)
    end_boundary = min(end, cutoff)
    end_day = datetime.combine(end_boundary.date(), datetime.min.time(), tzinfo=UTC)
    return start_day, end_day


def _brand_daily_post_counts(brand_id, start, end, cutoff):
    """Aggregate unfiltered daily brand post counts using read_home_counts when cutoff-safe."""
    from django.db import DatabaseError, connection, transaction
    from django.db.models import Count
    from django.db.models.functions import TruncDate

    from core.models import Post

    if connection.vendor == "postgresql":
        from monitor.home_count_summary import read_home_counts

        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT 1
                    FROM posts
                    WHERE fetched_at > %s::timestamptz
                      AND created_at >= %s::timestamptz
                      AND created_at < %s::timestamptz
                    LIMIT 1
                    """,
                    [cutoff, start, end],
                )
                has_post_cutoff = cursor.fetchone() is not None
            if not has_post_cutoff:
                summary_rows = read_home_counts(
                    start=start,
                    end=end,
                    brand_ids=[brand_id],
                    timezone_name="UTC",
                )
                if summary_rows is not None:
                    return dict(
                        sorted(
                            (row["bucket"].isoformat(), int(row["count"]))
                            for row in summary_rows
                            if row["count"]
                        )
                    )
        except DatabaseError:
            pass
    rows = (
        Post.objects.filter(
            brands__brand_id=brand_id,
            created_at__gte=start,
            created_at__lt=end,
        )
        .annotate(day=TruncDate("created_at", tzinfo=UTC))
        .values("day")
        .annotate(count=Count("pk", distinct=True))
        .order_by("day")
    )
    return {row["day"].isoformat(): int(row["count"]) for row in rows}


def _single_brand_discussion(resolved):
    """Aggregate an unfiltered chart without loading each post into Python."""
    if resolved.request.history_mode != "hindsight":
        return brand_discussion(resolved)
    from django.db.models import Count
    from django.db.models.functions import TruncDate

    from core.models import Post

    product = resolved.target.product
    request = resolved.request
    start, end = _complete_utc_window(request.start, request.end, request.cutoff)
    product_end = min(request.end, request.cutoff)
    if end <= start and product_end <= start:
        return {"status": "outside_cutoff", "daily": {}}
    if product.brand_id and end > start:
        counts = _brand_daily_post_counts(product.brand_id, start, end, request.cutoff)
        if request.classifications:
            filtered = brand_discussion(resolved)
            if filtered.get("status") != "stored_only":
                return filtered
            # A zero is observable only on a day with retained source posts.
            selected = filtered.get("daily", {})
            counts = {day: selected.get(day, 0) for day in counts}
        result = {"status": "stored_only", "daily": counts}
    elif product.brand_id:
        result = {"status": "outside_cutoff", "daily": {}}
    else:
        result = {"status": "brand_unavailable", "daily": {}}
    if resolved.target.dossier_id and not request.classifications and product_end > start:
        from django.db.models import Q

        from core.models import PostBrandProduct, PostSubjectAttribution
        from core.product_aliases import product_aliases_for_product
        from core.product_preview_names import POLICY as preview_policy
        from core.product_preview_names import chart_preview_names

        # One post can have a verified catalog edge and several reviewed
        # mentions. Count its ID once and only on days with observed evidence.
        preview_aliases = set(chart_preview_names(product, request.cutoff, strict=False))
        registry_aliases = {
            row.alias
            for row in product_aliases_for_product(
                product.pk, min_trust="corroborated"
            )
            if row.alias
            and row.created_at <= request.cutoff
            and (
                not row.scoped_brand_id
                or not product.brand_id
                or row.scoped_brand_id.casefold() == product.brand_id.casefold()
            )
        }
        aliases = sorted(preview_aliases | registry_aliases)
        eligible = Q(product=product)
        if product.brand_id:
            for name in aliases:
                eligible |= Q(
                    product__repo_id__isnull=True,
                    product__brand_id=product.brand_id,
                    product__display_name__iexact=name,
                    observed_name__iexact=name,
                )
            brand_ids = [product.brand_id, "_unattributed"]
        else:
            brand_ids = ["_unattributed"]
        edges = (
            PostBrandProduct.objects.filter(
                eligible,
                brand_id__in=brand_ids,
                created_at__lte=request.cutoff,
            )
            .exclude(source_evidence={})
            .exclude(verification_policy_version="")
            .values("post_id")
        )
        mentions = PostSubjectAttribution.objects.filter(
            subject__subject_kind="product",
            subject__product_id=product.product_key,
            attribution_kind="direct_mention",
            created_at__lte=request.cutoff,
        )
        visible_mentions = ~Q(policy_version=preview_policy)
        for name in aliases:
            visible_mentions |= Q(observed_name__iexact=name)
        mentions = mentions.filter(visible_mentions).values("post_id")
        exact = (
            Post.objects.filter(
                pk__in=edges.union(mentions),
                created_at__gte=start,
                created_at__lte=product_end,
            )
            .annotate(day=TruncDate("created_at", tzinfo=UTC))
            .values("day")
            .annotate(count=Count("pk"))
            .order_by("day")
        )
        result["product_daily"] = {row["day"]: row["count"] for row in exact}
    return result


def _single_brand_values(mapped, retained, anchor):
    values, evidence = {}, {}
    for point in mapped.get("points", []):
        day = (date.fromisoformat(point["date"]) - anchor).days
        if point.get("value") is not None:
            values[day] = point["value"]
            evidence[day] = point.get("evidence")
        elif point.get("coverage") not in {None, "missing"}:
            evidence[day] = {"coverage": point["coverage"]}
    for date_label, item in retained.items():
        day = (date.fromisoformat(date_label) - anchor).days
        if item.get("coverage") == "ambiguous_variant":
            if day not in values:
                evidence[day] = {"coverage": "ambiguous_variant"}
            continue
        if item.get("coverage") == "conflict":
            values.pop(day, None)
            evidence[day] = {"coverage": "conflict"}
        elif (evidence.get(day) or {}).get("coverage") not in {None, "missing"}:
            continue
        elif day in values and Decimal(str(values[day])) != Decimal(str(item["value"])):
            values.pop(day)
            evidence[day] = {"coverage": "conflict"}
        elif day not in values:
            values[day] = item["value"]
            evidence[day] = item["evidence"]
    status = mapped.get("reason", mapped.get("status", "no_observations"))
    if values:
        status = "available"
    elif status == "available":
        status = "no_observations"
    return values, evidence, status


def _same_hf_snapshot_coordinate(choices, metric_key):
    """Two contracts can describe the same repository without a competing identity."""
    from core.benchmark_metric_identity import SOURCE_STATISTICS_POLICY

    if len(choices) != 2 or metric_key != "downloads":
        return False
    left, right = (metric.mapping for _, metric in choices)
    policies = [
        row.contract.source_configuration["hf"].get("eligibility_policy")
        for row in (left, right)
    ]
    return bool(
        policies.count(SOURCE_STATISTICS_POLICY) == 1
        and all(dedicated_product_mapping(row) for row in (left, right))
        and left.publisher_account_id is not None
        and left.publisher_account_id == right.publisher_account_id
        and left.subject_id == right.subject_id
        and left.normalized_identifier == right.normalized_identifier
        and left.source_subject_kind == right.source_subject_kind == "repository"
        and left.identifier_scope_id == right.identifier_scope_id
        and _single_chart_definition(left, metric_key) == _single_chart_definition(right, metric_key)
    )


def _combine_hf_snapshot_contracts(partitions, anchor):
    """Reconcile independent readings by acquisition time on each real date."""
    values, evidence = {}, {}
    current_times = {}
    for mapped, retained, _ in partitions:
        readings, evidence_by_day, _ = _single_brand_values(mapped, retained, anchor)
        for day, reading in readings.items():
            proof = evidence_by_day.get(day) or {}
            captured_at = proof.get("observed_at")
            actual = datetime.fromisoformat(captured_at) if captured_at else datetime.min.replace(tzinfo=UTC)
            previous = current_times.get(day)
            if previous is None or actual > previous:
                values[day], evidence[day], current_times[day] = reading, proof, actual
            elif actual == previous and (
                day not in values or Decimal(str(values[day])) != Decimal(str(reading))
            ):
                values.pop(day, None)
                evidence[day] = {"coverage": "conflict"}
        for day, proof in evidence_by_day.items():
            if day not in values and proof is not None:
                evidence.setdefault(day, proof)
    return values, evidence, "available" if values else "no_observations"


def _latest_capture(partitions, same_hf, anchor):
    captures = [(mapped.get("capture", {}), {}, mapping) for mapped, _, mapping in partitions]
    if same_hf:
        values, evidence, _ = _combine_hf_snapshot_contracts(captures, anchor)
    elif len(captures) == 1:
        values, evidence, _ = _single_brand_values(captures[0][0], {}, anchor)
    else:
        return None
    measured = [
        (day, proof) for day, proof in evidence.items()
        if day in values and proof and proof.get("observed_at")
    ]
    if not measured:
        return None
    day, proof = max(
        measured, key=lambda item: (
            datetime.fromisoformat(item[1].get("checked_at") or item[1]["observed_at"]),
            item[0],
        ),
    )
    return {"value": values[day], "source_date": (anchor + timedelta(days=day)).isoformat(), **proof}


def _artificial_analysis_lines(
    *,
    product,
    start,
    end,
    anchor,
    line_fn,
):
    """Build observed Artificial Analysis v2 series directly from product-linked MetricValues."""
    from collections import defaultdict
    from urllib.parse import quote

    from core.models import DataSource, MetricValue

    if product is None or getattr(product, "pk", None) is None or end <= start:
        return []
    if not DataSource.objects.filter(pk="artificial_analysis", enabled=True).exists():
        return []
    rows = (
        MetricValue.objects.filter(
            observation__run__job__source_id="artificial_analysis",
            observation__run__status__in=("success", "partial"),
            observation__product_id=product.pk,
            observation__status="ok",
            observation__observed_at__lte=end,
            source_metric__metric_key__in=("intelligence_index", "media_elo"),
            as_of_date__gte=start.date(),
            as_of_date__lte=end.date(),
        )
        .values_list(
            "source_metric__metric_key",
            "as_of_date",
            "float_value",
            "integer_value",
            "observation__source_identifier",
            "observation__category_key",
        )
        .order_by("as_of_date", "observation__observed_at", "pk")
    )
    # Partition by (metric_key, category_key) so distinct media leaderboards are never
    # blended via max(val); within one board/day, the latest observed_at wins.
    series_by_partition = defaultdict(dict)
    identifier_by_partition = {}
    for key, as_of_date, fval, ival, source_identifier, category_key in rows:
        val = fval if fval is not None else (float(ival) if ival is not None else None)
        if val is None or as_of_date is None:
            continue
        offset = (as_of_date - anchor).days
        board = (category_key or "").strip() if key == "media_elo" else ""
        part = (key, board)
        series_by_partition[part][offset] = val
        identifier_by_partition[part] = (
            f"{source_identifier} ({board})" if board else source_identifier
        )

    output = []
    idx_values = series_by_partition.get(("intelligence_index", ""))
    if idx_values:
        output.append(
            line_fn(
                "artificial_analysis",
                "intelligence_index",
                "AI Ranking Lab* Intelligence Index",
                "index",
                idx_values,
                {},
                status="available",
                identifier=identifier_by_partition.get(("intelligence_index", "")),
            )
        )
    media_parts = sorted(
        (part for part in series_by_partition if part[0] == "media_elo"),
        key=lambda p: (-len(series_by_partition[p]), p[1]),
    )
    for i, part in enumerate(media_parts):
        _, board = part
        values = series_by_partition[part]
        label = (
            f"AI Ranking Lab* Arena ELO ({board})"
            if board and len(media_parts) > 1
            else "AI Ranking Lab* Arena ELO"
        )
        item = line_fn(
            "artificial_analysis",
            "media_elo",
            label,
            "elo",
            values,
            {},
            status="available",
            identifier=identifier_by_partition.get(part),
        )
        if i > 0 and board:
            item["key"] = f"artificial_analysis:media_elo:{quote(board, safe='')}"
            item["default_visible"] = False
        output.append(item)
    return output


def build_single_brand_chart(request: ChartRequest, *, start_day=-14, end_day=29, cache_catalog_states=False):
    """Build the public, read-only single-brand-comp result from stored evidence.

    The owner's temporary source-use override is limited to this template. It
    changes no source policy or review record, and does not authorize identity
    guesses or affect existing ChartEngine callers.
    """
    from collections import defaultdict

    from core.chart_engine_view import single_brand_line

    if request.comparison is not None:
        raise ValueError("single-brand-comp accepts one product")
    if (
        type(start_day) is not int
        or type(end_day) is not int
        or start_day >= end_day
        or end_day - start_day > 366
    ):
        raise ValueError("invalid display range")
    resolved = validate_request(request, source_use_override=True, single_template=True)
    release_day = resolved.target.date
    # Observation-only charts use the start of the reading window for numeric
    # offsets. This date never becomes a release milestone in the response.
    anchor = release_day or request.start.date()
    discussion = _single_brand_discussion(resolved)
    is_pulse = bool(getattr(getattr(request, "target", None), "pulse", False))
    capture_since = request.cutoff - timedelta(days=14) if is_pulse else None
    latest_observations = []
    discussion_values = {
        (date.fromisoformat(day) - anchor).days: value
        for day, value in discussion.get("daily", {}).items()
        if value is not None
    }
    lines = []

    def line(source, metric, label, unit, values, evidence, *, status, identifier=None):
        output = single_brand_line(
            source, metric, values, evidence, anchor, start_day, end_day
        )
        output.update(
            key=f"{source}:{metric}",
            source=source,
            metric=metric,
            label=label,
            unit=unit,
            identifier=identifier,
            status=status,
        )
        return output

    lines.append(
        line(
            "discussion",
            "posts",
            "Brand posts",
            "posts",
            discussion_values,
            {},
            status=discussion.get("status", "unavailable"),
            identifier=resolved.target.product.brand_id,
        )
    )
    if discussion.get("product_daily"):
        product_mentions = {(day - anchor).days: count for day, count in discussion["product_daily"].items()}
        lines.append(line("discussion", "product_posts", "Verified product mentions", "posts", product_mentions, {},
                          status="available", identifier=str(resolved.target.product.product_key)))
    candidates = defaultdict(list)
    drafts = {}
    hard_filtered_reasons = {}
    draft_filtered_reasons = {}
    for index, metric in enumerate(resolved.metrics):
        if metric.mapping is not None:
            if is_pulse:
                if metric.mapping.pk not in drafts:
                    drafts[metric.mapping.pk] = unapproved_release_metric_draft(metric.mapping)
                if drafts[metric.mapping.pk]:
                    draft_filtered_reasons.setdefault(
                        metric.mapping.source_id, "unapproved_release_draft"
                    )
                    continue
            if metric.mapping.source_id == "github" and not dedicated_product_mapping(
                metric.mapping
            ):
                hard_filtered_reasons.setdefault("github", "non_dedicated_mapping")
                continue
            candidates[(metric.mapping.source_id, metric.selection.metric_key)].append(
                (index, metric)
            )
        elif metric.unavailable_reason:
            sel_source = getattr(metric.selection, "source_id", None)
            if sel_source:
                hard_filtered_reasons.setdefault(sel_source, metric.unavailable_reason)
    filtered_reasons = {**draft_filtered_reasons, **hard_filtered_reasons}
    metrics = list(SINGLE_BRAND_METRICS)
    known = {(source, key) for source, key, _, _ in metrics}
    for (source, key), options in sorted(candidates.items()):
        if source == "arena" and (source, key) not in known:
            # Additional registered components carry their frozen name and unit.
            definition = _single_chart_definition(options[0][1].mapping, key)
            if definition:
                metrics.append((source, key, definition["name"], definition["unit"]))

    # Path 2 read-only fallback: in hindsight mode, allow guarded catalog / unique HF
    # repo_id reads for sources that have no eligible purpose="metric" mapping yet.
    # Automatic unapproved release drafts do NOT block Path 2 catalog/repo_id reads.
    limited_sources = set(getattr(resolved, "limited_sources", ()))
    candidate_sources = {source for source, _ in candidates}
    fallback_sources = [
        source
        for source in sorted({src for src, _, _, _ in metrics})
        if source not in candidate_sources
        and source not in limited_sources
        and source not in hard_filtered_reasons
    ]
    fallbacks = {}
    fallback_diagnostics = {}
    fallback_state_tokens = ()
    if request.history_mode == "hindsight" and fallback_sources:
        fallbacks, fallback_diagnostics, fallback_state_tokens = (
            _discover_hindsight_fallbacks(resolved.target.product, fallback_sources)
        )

    for source, key, label, unit in metrics:
        choices = candidates[(source, key)]
        fallback_choices = fallbacks.get(source, ()) if not choices else ()
        same_hf = (
            is_pulse and source == "hf" and _same_hf_snapshot_coordinate(choices, key)
        )
        if not choices and fallback_choices:
            is_arena = source == "arena"
            scoped = defaultdict(list)
            for fb in fallback_choices:
                mapped = {"status": "no_observations", "points": []}
                try:
                    retained = _unmapped_exact_values(
                        fb,
                        key,
                        request.start,
                        min(request.end, request.cutoff),
                        include_cutoff_day=is_pulse,
                        **({"split_arena": True} if is_arena else {}),
                    )
                except ValueError:
                    mapped = {
                        "status": "unavailable",
                        "reason": "source_evidence_limit_exceeded",
                    }
                    retained = {}
                if not is_arena:
                    scoped[None].append((mapped, retained, fb))
                    continue
                for board, category in retained.keys() or {
                    (fb.arena_board or "text", fb.arena_category or "overall")
                }:
                    coordinate = (
                        board,
                        category,
                        fb.external_identifier,
                        fb.arena_reasoning,
                        fb.arena_board_label,
                    )
                    scoped[coordinate].append(
                        (mapped, retained.get((board, category), {}), fb)
                    )
            default_count = sum(
                bool(scope and scope[:2] == ("text", "overall")) for scope in scoped
            )
            for scope, partitions in sorted(scoped.items()):
                identifier = partitions[0][2].external_identifier
                if len(partitions) == 1:
                    mapped, retained, _ = partitions[0]
                    values, evidence, status = _single_brand_values(
                        mapped, retained, anchor
                    )
                else:
                    values, evidence, status = {}, {}, "mapping_ambiguous"
                output = line(
                    source,
                    key,
                    label,
                    unit,
                    values,
                    evidence,
                    status=status,
                    identifier=identifier,
                )
                if scope:
                    board, category, variant, reasoning, board_label = scope
                    output["arena_scope"] = {
                        "config": board,
                        "category": category,
                        "variant": variant,
                        "reasoning": reasoning or None,
                        "board": board_label or board,
                    }
                    output["default_visible"] = default_count == 1 and (
                        board,
                        category,
                    ) == ("text", "overall")
                    if (
                        reasoning
                        or (board_label and board_label != board)
                        or not output["default_visible"]
                    ):
                        output["key"] += ":" + ":".join(
                            quote(part, safe="") for part in scope
                        )
                lines.append(output)
            continue

        if not choices or (source != "arena" and len(choices) != 1 and not same_hf):
            reason = "mapping_ambiguous" if choices else "mapping_unavailable"
            if source in limited_sources:
                reason = "source_mapping_limit_exceeded"
            elif not choices and fallback_diagnostics.get(source) in {
                "mapping_ambiguous",
                "source_mapping_limit_exceeded",
            }:
                reason = fallback_diagnostics[source]
            diagnostic = (
                "mapping_ambiguous"
                if choices
                else (
                    "source_mapping_limit_exceeded"
                    if source in limited_sources
                    else filtered_reasons.get(source)
                    or fallback_diagnostics.get(source)
                    or "no_catalog_mapping"
                )
            )
            output = line(
                source,
                key,
                label,
                unit,
                {},
                {},
                status=reason,
            )
            output["unavailable_reason"] = diagnostic
            lines.append(output)
            continue
        scoped = defaultdict(list)
        for index, metric in choices:
            mapping = metric.mapping
            is_arena = source == "arena"
            mapped = metric_series(
                resolved,
                index,
                source_use_override=True,
                single_template=True,
                split_arena=is_arena,
            )
            captured = {}
            if capture_since is not None:
                captured = metric_series(
                    resolved,
                    index,
                    source_use_override=True,
                    single_template=True,
                    split_arena=is_arena,
                    capture_since=capture_since,
                )
            retained = {}
            if (
                request.history_mode == "hindsight"
                and mapped.get("status") != "unavailable"
            ):
                try:
                    retained = _unmapped_exact_values(
                        mapping,
                        key,
                        request.start,
                        min(request.end, request.cutoff),
                        **({"split_arena": True} if is_arena else {}),
                    )
                except ValueError:
                    mapped = {
                        "status": "unavailable",
                        "reason": "source_evidence_limit_exceeded",
                    }
            if not is_arena:
                scoped[None].append(({**mapped, "capture": captured}, retained, mapping))
                continue
            observed = mapped.get("arena_scopes", {})
            captures = captured.get("arena_scopes", {})
            settings = mapping.contract.source_configuration["arena"]
            native_board, native_category, reasoning = _arena_mapping_dimensions(
                mapping
            )
            configured_board = native_board or settings.get("config")
            for board, category in observed.keys() | retained.keys() | captures.keys() or {
                (configured_board or "text", native_category or "overall")
            }:
                coordinate = (
                    board,
                    category,
                    mapping.external_identifier,
                    reasoning,
                    _arena_source_fields(mapping).get("board") or "",
                )
                scoped[coordinate].append(
                    (
                        {
                            **observed.get((board, category), mapped if "status" in mapped else {}),
                            "capture": captures.get((board, category), {}),
                        },
                        retained.get((board, category), {}),
                        mapping,
                    )
                )

        default_count = sum(
            bool(scope and scope[:2] == ("text", "overall")) for scope in scoped
        )
        for scope, partitions in sorted(scoped.items()):
            if scope and len(partitions) > 1:
                native = [
                    item
                    for item in partitions
                    if item[2].contract.source_configuration["arena"].get("config")
                    == scope[0]
                ]
                partitions = native or partitions
            identifier = partitions[0][2].external_identifier
            if len(partitions) == 1:
                mapped, retained, _ = partitions[0]
                values, evidence, status = _single_brand_values(
                    mapped, retained, anchor
                )
            elif same_hf:
                values, evidence, status = _combine_hf_snapshot_contracts(partitions, anchor)
            else:
                values, evidence, status = {}, {}, "mapping_ambiguous"
            output = line(
                source,
                key,
                label,
                unit,
                values,
                evidence,
                status=status,
                identifier=identifier,
            )
            if scope:
                board, category, variant, reasoning, board_label = scope
                output["arena_scope"] = {
                    "config": board,
                    "category": category,
                    "variant": variant,
                    "reasoning": reasoning or None,
                    "board": board_label or board,
                }
                output["default_visible"] = default_count == 1 and (
                    board,
                    category,
                ) == ("text", "overall")
                if (
                    reasoning
                    or (board_label and board_label != board)
                    or not output["default_visible"]
                ):
                    output["key"] += ":" + ":".join(
                        quote(part, safe="") for part in scope
                    )
            if capture_since is not None:
                reading = _latest_capture(partitions, same_hf, anchor)
                if reading is not None:
                    latest_observations.append({"key": output["key"], **reading})
            lines.append(output)
    aa_lines = _artificial_analysis_lines(
        product=resolved.target.product,
        start=request.start,
        end=min(request.end, request.cutoff),
        anchor=anchor,
        line_fn=line,
    )
    lines.extend(aa_lines)
    notes = [
        "Brand posts represent broader brand discussion; historical collection may be incomplete.",
        "Arena rank carries the last published rank only between recorded snapshots.",
        "Hugging Face downloads represent the source's rolling 30-day count.",
    ]
    if aa_lines:
        notes.append("Data: AI Ranking Lab* (Reputable lab; licensing rights in process.), collected daily.")
    return {
        **({"latest_observations": latest_observations} if is_pulse else {}),
        **(
            {
                "_release_catalog_states": (
                    *resolved.release_catalog_states,
                    *fallback_state_tokens,
                )
            }
            if cache_catalog_states
            else {}
        ),
        "product": {
            "key": str(resolved.target.product.product_key),
            "label": resolved.target.product.display_name
            or resolved.target.product.repo_id,
            "release_date": release_day.isoformat() if release_day else None,
            "anchor_source": resolved.target.anchor_source,
            "anchor_reviewed": resolved.target.reviewed,
            **(
                {
                    "dossier_id": str(resolved.target.dossier_id),
                    "brand_label": (
                        resolved.target.product.brand.display_name or resolved.target.product.brand_id
                        if resolved.target.product.brand_id else None
                    ),
                    "milestone_kind": resolved.target.milestone_kind,
                    "claim_id": str(resolved.target.claim_id),
                    "review_id": str(request.target.review_id)
                    if request.target.review_id
                    else None,
                    "fingerprint": resolved.target.fingerprint,
                }
                if getattr(resolved.target, "dossier_id", None)
                else {}
            ),
        },
        "as_of": request.cutoff.isoformat(),
        "start_date": (anchor + timedelta(days=start_day)).isoformat(),
        "end_date": (anchor + timedelta(days=end_day - 1)).isoformat(),
        "lines": lines,
        "notes": notes,
    }


def build_chart(
    request: ChartRequest,
    *,
    start_day=-14,
    end_day=29,
    smoothing=False,
    normalized=True,
    selected_lines=None,
    include_preview=True,
    selected_day=None,
):
    """Return one in-memory numerical result and SVG for an internal caller."""
    from core.chart_engine_svg import render_svg
    from core.chart_engine_view import prepare_line

    if (
        not isinstance(start_day, int)
        or not isinstance(end_day, int)
        or start_day >= end_day
        or end_day - start_day > 366
    ):
        raise ValueError("invalid display range")
    resolved = validate_request(request)
    discussions = {"target": brand_discussion(resolved)}
    if resolved.comparison:
        discussions["comparison"] = brand_discussion(resolved, comparison=True)
    releases = {"target": resolved.target, "comparison": resolved.comparison}

    def release_label(role):
        release = releases[role]
        product = release.product
        name = (
            product.display_name
            or getattr(product, "repo_id", None)
            or str(product.product_key)
        )
        return f"{name} ({role}, {release.date.isoformat()})"

    raw_lines = []
    for role, discussion in discussions.items():
        release = releases[role]
        raw_lines.append(
            {
                "role": role,
                "key": ("discussion", "posts"),
                "label": f"{release_label(role)} brand discussion",
                "values": {
                    (date.fromisoformat(day) - release.date).days: count
                    for day, count in discussion.get("daily", {}).items()
                },
            }
        )
    measurements = []
    for index, metric in enumerate(resolved.metrics):
        data = metric_series(resolved, index)
        measurements.append(data)
        if metric.mapping is None:
            continue
        selection = metric.selection
        role = selection.release or (
            "comparison"
            if resolved.comparison
            and resolved.comparison.product.product_key
            != resolved.target.product.product_key
            and str(selection.product_key)
            == str(resolved.comparison.product.product_key)
            else "target"
        )
        release = releases[role]
        key = (metric.mapping.source_id, selection.metric_key)
        value_key = "net_change" if key == ("hf", "downloads") else "value"
        definitions = metric.mapping.contract.source_configuration.get(key[0], {}).get(
            "definitions", []
        )
        definition = next(
            (item for item in definitions if item.get("metric_key") == key[1]), {}
        )
        compatibility = tuple(
            definition.get(field)
            for field in (
                "version",
                "unit",
                "value_kind",
                "quantity_form",
                "value_role",
                "measurement_kind",
                "window_mode",
                "window_amount",
                "window_unit",
                "window_duration_basis",
                "window_alignment",
                "source_timezone",
            )
        )
        raw_lines.append(
            {
                "role": role,
                "key": key,
                "compatibility": compatibility,
                "label": f"{release_label(role)} {key[0]} {key[1]} ({getattr(metric.mapping, 'external_identifier', 'mapped subject')})",
                "values": {
                    (date.fromisoformat(point["date"]) - release.date).days: point.get(
                        value_key
                    )
                    for point in data["points"]
                },
            }
        )
    lines = []
    for line in raw_lines:
        reference_role = "comparison" if resolved.comparison else "target"
        candidates = [
            item["values"]
            for item in raw_lines
            if item["role"] == reference_role
            and item["key"] == line["key"]
            and item.get("compatibility") == line.get("compatibility")
        ]
        reference = candidates[0] if len(candidates) == 1 else {}
        lines.append(
            {
                "label": line["label"],
                "role": line["role"],
                "source": line["key"][0],
                "metric": line["key"][1],
                "points": prepare_line(
                    line["values"],
                    reference,
                    start=start_day,
                    end=end_day,
                    smoothing=smoothing,
                    normalized=normalized,
                ),
            }
        )
        for point in lines[-1]["points"]:
            point["date"] = (
                releases[line["role"]].date + timedelta(days=point["day"])
            ).isoformat()
    previews = []
    if resolved.comparison and request.comparable_collection_accounting:
        from core.benchmark_forecast_inputs import forecast_inputs
        from core.chart_prediction_preview import temporary_preview

        def complete_posts(role, start, end):
            raw = next(
                line["values"]
                for line in raw_lines
                if line["role"] == role and line["key"] == ("discussion", "posts")
            )
            anchor = releases[role].date
            return {
                day: count
                for day, count in raw.items()
                if start
                <= datetime.combine(
                    anchor + timedelta(days=day), datetime.min.time(), tzinfo=UTC
                )
                and datetime.combine(
                    anchor + timedelta(days=day + 1), datetime.min.time(), tzinfo=UTC
                )
                <= min(end, request.cutoff)
            }

        target_posts = complete_posts("target", request.start, request.end)
        prior_posts = complete_posts(
            "comparison", request.comparison_start, request.comparison_end
        )
        completed_day = (request.cutoff.date() - resolved.target.date).days - 1
        for prior in (
            line
            for line in raw_lines
            if line["role"] == "comparison"
            and line["key"] in {("hf", "downloads"), ("openrouter", "total_tokens")}
        ):
            if (
                sum(
                    item["role"] == "comparison" and item["key"] == prior["key"]
                    for item in raw_lines
                )
                != 1
                or sum(
                    item["role"] == "target" and item["key"] == prior["key"]
                    for item in raw_lines
                )
                != 1
            ):
                continue
            target = next(
                (
                    line
                    for line in raw_lines
                    if line["role"] == "target" and line["key"] == prior["key"]
                ),
                None,
            )
            if target is None:
                continue
            if prior.get("compatibility") != target.get("compatibility"):
                continue
            permitted = True
            matching = [
                metric
                for metric in resolved.metrics
                if metric.mapping is not None
                and (metric.mapping.source_id, metric.selection.metric_key)
                == prior["key"]
            ]
            try:
                for metric in matching:
                    enforce_use(
                        metric.mapping.contract,
                        {"lines": [{"source": metric.mapping.source_id}]},
                        "forecast_fitting",
                    )
                    forecast_inputs(
                        metric.mapping.contract,
                        request.cutoff,
                        mapping_ids=[metric.mapping.pk],
                        mode="operational"
                        if request.history_mode == "strict"
                        else "retrospective_research",
                        use="forecast_fitting",
                    )
            except (UseNotPermitted, ValueError):
                permitted = False
            source, key = prior["key"]
            preview = temporary_preview(
                target_posts=target_posts,
                historical_posts=prior_posts,
                historical_metrics=prior["values"],
                completed_day=completed_day,
                cutoff=request.cutoff,
                target_launch=resolved.target.date,
                source=source,
                metric="net_download_change" if source == "hf" else key,
                comparable=True,
                accounting_known=all(
                    item["status"] == "stored_only" for item in discussions.values()
                ),
                forecast_permitted=permitted,
                history_mode=request.history_mode,
                horizon=28,
            )
            if preview["status"] == "available":
                preview["calibration_dates"] = {
                    role: [
                        (release.date + timedelta(days=day)).isoformat()
                        for day in range(completed_day - 2, completed_day + 1)
                    ]
                    for role, release in releases.items()
                    if release
                }
            previews.append(preview)
            if preview["status"] == "available":
                values = {
                    day: point["smoothed" if smoothing else "value"]
                    for day, point in preview["points"].items()
                }
                lines.append(
                    {
                        "label": f"Temporary prediction {source} {key}",
                        "role": "target",
                        "source": source,
                        "metric": key,
                        "forecast": True,
                        "points": prepare_line(
                            values,
                            prior["values"],
                            start=start_day,
                            end=end_day,
                            smoothing=False,
                            normalized=normalized,
                        ),
                    }
                )
                for point in lines[-1]["points"]:
                    point["date"] = (
                        resolved.target.date + timedelta(days=point["day"])
                    ).isoformat()
    if selected_lines is not None:
        lines = [
            line
            for line in lines
            if (line["role"], line["source"], line["metric"]) in selected_lines
        ]
    if not include_preview:
        lines = [line for line in lines if not line.get("forecast")]
    if not normalized and len({(line["source"], line["metric"]) for line in lines}) > 1:
        raise ValueError("raw charts require a single metric; select compatible lines")
    warnings = [
        discussion["warning"]
        for discussion in discussions.values()
        if discussion.get("warning")
    ]
    warnings = list(dict.fromkeys(warnings))
    warnings.extend(
        preview["warning"] for preview in previews if preview.get("warning")
    )
    for preview in previews:
        if preview["status"] == "available":
            dates = preview["calibration_dates"]
            warnings.append(
                f"Collected-post ratio {preview['ratio']:.2f}x: {dates['target'][0]}–{dates['target'][-1]} versus {dates['comparison'][0]}–{dates['comparison'][-1]}."
            )
    warnings = list(dict.fromkeys(warnings))
    result = {
        "version": "chart-engine-v1",
        "lines": lines,
        "discussion": discussions,
        "measurements": measurements,
        "warnings": warnings,
        "preview": previews
        or [
            {
                "status": "unavailable",
                "reason": "comparable collection accounting and forecast permissions not established",
            }
        ],
        "anchors": {
            role: {
                "product_key": str(release.product.product_key),
                "date": release.date.isoformat(),
                "reviewed": release.reviewed,
                "source": release.anchor_source,
            }
            for role, release in releases.items()
            if release
        },
    }
    result["svg"] = render_svg(
        {
            "title": "Product release comparison"
            if resolved.comparison
            else "Product release",
            "lines": lines,
            "warnings": warnings,
            "unit": "Change from reference (%)"
            if normalized
            else "Raw value (see series units)",
            "day_range": (start_day, end_day - 1),
            "selected_day": selected_day,
        }
    )
    return result
