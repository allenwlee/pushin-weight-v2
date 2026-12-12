"""Artificial Analysis API v2 (/free) daily snapshot collector and product matcher."""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from django.db import transaction
from django.utils import timezone

from core.benchmark_metric_identity import register_definitions
from core.collection_jobs import register_job, set_job_state
from core.collection_state import claim_job, fenced_run, finish_run
from core.models import (
    CollectionObservation,
    CollectionRun,
    DataSource,
    MetricValue,
    Product,
    ProductAlias,
    SourceMetric,
)
from core.product_aliases import normalize_name_alias as normalize_alias

BASE_URL = "https://artificialanalysis.ai/api/v2"
JOB_KEY = "artificial-analysis:daily-free-v2"
MAX_LANGUAGE_PAGES = 10
MEDIA_CATEGORIES = (
    ("text-to-image", f"{BASE_URL}/media/text-to-image/models/free"),
    ("image-editing", f"{BASE_URL}/media/image-editing/models/free"),
    ("text-to-video", f"{BASE_URL}/media/text-to-video/models/free"),
    ("image-to-video", f"{BASE_URL}/media/image-to-video/models/free"),
    ("text-to-video-audio", f"{BASE_URL}/media/text-to-video-audio/models/free"),
    ("image-to-video-audio", f"{BASE_URL}/media/image-to-video-audio/models/free"),
)
_PAREN_SUFFIX_RE = re.compile(r"\s*\([^)]*\)\s*$")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_EDITION_SUFFIX_RE = re.compile(
    r"(?:\s+|[-_])(?:instruct|preview|reasoning|non[\s\-]*reasoning|high|medium|low|minimal|adaptive|thinking)$",
    re.IGNORECASE,
)
CREATOR_BRAND_MAP: dict[str, tuple[str, ...]] = {
    "alibaba": ("qwen", "alibaba"),
    "alibabacloud": ("qwen", "alibaba"),
    "tencent": ("hunyuan", "tencent"),
    "baidu": ("ernie", "baidu"),
    "meta": ("llama", "meta"),
    "bytedance": ("doubao", "bytedance"),
    "bytedanceseed": ("doubao", "bytedance"),
    "zhipu": ("glm", "zhipu"),
    "zhipuai": ("glm", "zhipu"),
    "zai": ("glm", "zhipu"),
    "moonshot": ("moonshot_kimi", "moonshot"),
    "moonshotai": ("moonshot_kimi", "moonshot"),
    "minimax": ("minimax",),
    "deepseek": ("deepseek",),
    "google": ("google", "gemini", "gemma"),
    "openai": ("openai",),
    "anthropic": ("anthropic", "claude"),
    "xai": ("xai", "grok"),
    "mistral": ("mistral",),
    "stepfun": ("stepfun",),
    "meituan": ("meituan", "longcat"),
    "xiaomi": ("xiaomi", "mimo"),
}


def _compact_token(value: str) -> str:
    return _NON_ALNUM_RE.sub("", (value or "").casefold())


def _to_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite():
        return None
    return dec


def _default_fetch_json(url: str, api_key: str) -> dict[str, Any]:
    import time as _time
    import urllib.error

    req = urllib.request.Request(
        url,
        headers={
            "x-api-key": api_key,
            "Accept": "application/json",
            "User-Agent": "pushinweight-benchmark/1.0",
        },
    )
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                raw_retry = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    wait = min(5.0, max(0.5, float(raw_retry))) if raw_retry else (1.0 * (attempt + 1))
                except (TypeError, ValueError):
                    wait = 1.0 * (attempt + 1)
                _time.sleep(wait)
                continue
            raise
    assert last_exc is not None
    raise last_exc


def fetch_free_snapshots(
    *,
    api_key: str,
    fetch_json=_default_fetch_json,
    include_media: bool = True,
) -> tuple[list[dict[str, Any]], int, list[str]]:
    """Fetch all Artificial Analysis /free leaderboard rows (LLMs + 6 media boards)."""
    records: list[dict[str, Any]] = []
    request_count = 0
    errors: list[str] = []

    for page in range(1, MAX_LANGUAGE_PAGES + 1):
        request_count += 1
        try:
            payload = fetch_json(f"{BASE_URL}/language/models/free?page={page}", api_key)
        except Exception as exc:
            errors.append(f"language_p{page}:{type(exc).__name__}")
            break
        rows = payload.get("data") or []
        for item in rows:
            if not isinstance(item, dict):
                continue
            evals = item.get("evaluations") or {}
            pricing = item.get("pricing") or {}
            perf_v3 = item.get("performance_v3") or {}
            perf = item.get("performance") or {}
            speed = perf_v3.get("mean_output_tokens_per_second")
            if speed is None:
                speed = perf.get("median_output_tokens_per_second")
            records.append(
                {
                    "category": "language",
                    "aa_id": str(item.get("id") or ""),
                    "slug": str(item.get("slug") or "").strip(),
                    "name": str(item.get("name") or "").strip(),
                    "creator": str((item.get("model_creator") or {}).get("name") or "").strip(),
                    "release_date": item.get("release_date"),
                    "metrics": {
                        "intelligence_index": _to_decimal(
                            evals.get("artificial_analysis_intelligence_index")
                        ),
                        "output_tokens_per_sec": _to_decimal(speed),
                        "price_1m_output_tokens": _to_decimal(
                            pricing.get("price_1m_output_tokens")
                        ),
                    },
                }
            )
        pagination = payload.get("pagination") or {}
        if not pagination.get("has_more"):
            break

    if include_media:
        for category, url in MEDIA_CATEGORIES:
            request_count += 1
            try:
                payload = fetch_json(url, api_key)
            except Exception as exc:  # isolate single media board failure
                errors.append(f"{category}:{type(exc).__name__}")
                continue
            for item in payload.get("data") or []:
                if not isinstance(item, dict):
                    continue
                records.append(
                    {
                        "category": category,
                        "aa_id": str(item.get("id") or ""),
                        "slug": str(item.get("slug") or "").strip(),
                        "name": str(item.get("name") or "").strip(),
                        "creator": str((item.get("model_creator") or {}).get("name") or "").strip(),
                        "release_date": item.get("release_date"),
                        "metrics": {
                            "media_elo": _to_decimal(item.get("elo")),
                            "media_ci_95": _to_decimal(item.get("ci_95")),
                        },
                    }
                )

    return records, request_count, errors


def _build_product_lookup() -> tuple[dict[str, set[int]], dict[int, str]]:
    """Build read-only normalized identifier -> Product IDs and brand map."""
    by_norm: dict[str, set[int]] = defaultdict(set)
    brand_by_product: dict[int, str] = {}

    for pid, display_name, repo_id, brand_id in Product.objects.values_list(
        "id", "display_name", "repo_id", "brand_id"
    ):
        brand_by_product[pid] = (brand_id or "").casefold()
        for raw in (display_name, repo_id):
            if not raw:
                continue
            norm = normalize_alias(raw)
            if norm:
                by_norm[norm].add(pid)
            compact = _compact_token(raw)
            if compact:
                by_norm[f"compact:{compact}"].add(pid)
            if "/" in raw:
                tail = raw.rsplit("/", 1)[-1]
                tail_norm = normalize_alias(tail)
                if tail_norm:
                    by_norm[tail_norm].add(pid)
                tail_compact = _compact_token(tail)
                if tail_compact:
                    by_norm[f"compact:{tail_compact}"].add(pid)

    for pid, normalized in ProductAlias.objects.filter(
        trust_status__in=[
            ProductAlias.TrustStatus.CONFIRMED,
            ProductAlias.TrustStatus.CORROBORATED,
        ]
    ).values_list("product_id", "normalized_alias"):
        if normalized:
            by_norm[normalized].add(pid)
            compact = _compact_token(normalized)
            if compact:
                by_norm[f"compact:{compact}"].add(pid)

    return by_norm, brand_by_product


def match_product_id(
    record: dict[str, Any],
    by_norm: dict[str, set[int]],
    brand_by_product: dict[int, str],
) -> int | None:
    """Resolve an Artificial Analysis model row to a unique Product ID, or None if ambiguous."""
    name = record.get("name") or ""
    slug = record.get("slug") or ""
    creator_compact = _compact_token(record.get("creator") or "")
    stripped_name = _PAREN_SUFFIX_RE.sub("", name).strip()

    candidate_keys = []
    raw_forms = [name, stripped_name, slug, slug.replace("-", " ")]
    for base in (stripped_name, slug.replace("-", " ")):
        if base:
            trimmed = _EDITION_SUFFIX_RE.sub("", base).strip(" -_/")
            if trimmed and trimmed != base:
                raw_forms.append(trimmed)
    for raw in raw_forms:
        if not raw:
            continue
        norm = normalize_alias(raw)
        if norm and norm not in candidate_keys:
            candidate_keys.append(norm)
        compact = _compact_token(raw)
        if compact and f"compact:{compact}" not in candidate_keys:
            candidate_keys.append(f"compact:{compact}")

    creator_brands = set(CREATOR_BRAND_MAP.get(creator_compact, ()))
    if creator_compact:
        creator_brands.add(creator_compact)

    all_known_brands = {b for brands in CREATOR_BRAND_MAP.values() for b in brands}

    def _creator_compatible(pid: int, *, strict: bool) -> bool:
        if len(creator_compact) < 3:
            return True
        p_brand = brand_by_product.get(pid, "")
        p_brand_compact = _compact_token(p_brand)
        if len(p_brand_compact) < 3:
            return True
        if (
            p_brand in creator_brands
            or p_brand_compact in creator_brands
            or creator_compact in p_brand_compact
            or p_brand_compact in creator_compact
        ):
            return True
        if not strict:
            # For a unique single hit, only reject when BOTH creator and product brand
            # are known distinct vendors in CREATOR_BRAND_MAP (e.g. OpenAI vs DeepSeek).
            return not (creator_compact in CREATOR_BRAND_MAP and p_brand in all_known_brands)
        return False

    for key in candidate_keys:
        hits = by_norm.get(key)
        if not hits:
            continue
        if len(hits) == 1:
            sole = next(iter(hits))
            if _creator_compatible(sole, strict=False):
                return sole
            continue
        if len(creator_compact) >= 3:
            narrowed = {pid for pid in hits if _creator_compatible(pid, strict=True)}
            if len(narrowed) == 1:
                return next(iter(narrowed))
    return None


def backfill_unlinked_observations(
    *,
    source_ids: tuple[str, ...] = ("artificial_analysis", "opencode"),
    dry_run: bool = False,
) -> dict[str, int]:
    """Match and backfill product_id on unlinked CollectionObservation rows."""
    by_norm, brand_by_product = _build_product_lookup()
    distinct_identifiers = list(
        CollectionObservation.objects.filter(
            run__job__source_id__in=source_ids,
            product_id__isnull=True,
        )
        .values_list("run__job__source_id", "source_identifier")
        .distinct()
    )
    identifiers_matched = 0
    rows_updated = 0
    for src_id, identifier in distinct_identifiers:
        if not identifier:
            continue
        creator_hint = ""
        tail = identifier
        if "/" in identifier:
            creator_hint, tail = identifier.split("/", 1)
        pid = match_product_id(
            {"name": tail, "slug": tail, "creator": creator_hint},
            by_norm,
            brand_by_product,
        )
        if pid is None:
            continue
        identifiers_matched += 1
        qs = CollectionObservation.objects.filter(
            run__job__source_id=src_id,
            source_identifier=identifier,
            product_id__isnull=True,
        )
        if dry_run:
            rows_updated += qs.count()
        else:
            rows_updated += qs.update(product_id=pid)
    return {
        "distinct_unlinked_checked": len(distinct_identifiers),
        "identifiers_matched": identifiers_matched,
        "rows_updated": rows_updated,
    }


POLL_INTERVAL_SECONDS = 6 * 3600  # 4 sweeps/day = 40 req/day (free limit: 100/day)


def artificial_analysis_due(
    *,
    now: datetime | None = None,
    interval_seconds: int = POLL_INTERVAL_SECONDS,
) -> bool:
    """Return True when no succeeded Artificial Analysis run exists within the last interval."""
    current = (now or timezone.now()).astimezone(UTC)
    cutoff = current - timedelta(seconds=interval_seconds)
    return not CollectionRun.objects.filter(
        job__job_key=JOB_KEY,
        status="success",
        started_at__gte=cutoff,
    ).exists()


def artificial_analysis_due_today(*, now: datetime | None = None) -> bool:
    """Compatibility wrapper checking the active 6-hour Artificial Analysis poll interval."""
    return artificial_analysis_due(now=now)


def collect_artificial_analysis_snapshot(
    *,
    api_key: str | None = None,
    now: datetime | None = None,
    fetch_json=_default_fetch_json,
    include_media: bool = True,
) -> dict[str, Any]:
    """Fetch Artificial Analysis /free snapshots and persist idempotent daily MetricValues."""
    resolved_key = (
        api_key if api_key is not None else os.environ.get("ARTIFICIAL_ANALYSIS_API_KEY", "")
    ).strip()
    if not resolved_key:
        return {"status": "skipped", "reason": "missing_api_key"}

    current = (now or timezone.now()).astimezone(UTC)
    snapshot_date: date = current.date()

    register_definitions()
    source = DataSource.objects.get(pk="artificial_analysis")
    if not source.enabled:
        return {"status": "skipped", "reason": "source_disabled"}
    metrics_by_key = {
        sm.metric_key: sm
        for sm in SourceMetric.objects.filter(source=source, version=1)
    }

    job = register_job(
        job_key=JOB_KEY,
        source=source,
        purpose="catalog",
        operation="model_inventory",
        mode="recurring",
        definition={
            "version": 1,
            "scope": {"tier": "free"},
            "schedule": {
                "kind": "interval",
                "seconds": 86400,
                "driver": "shared",
            },
            "budgets": {
                "requests": 20,
                "seconds": 300,
                "bytes": 16_777_216,
                "items": 2000,
            },
        },
    )
    set_job_state(job.pk, "ready")
    claim = claim_job(job.pk, typed=True, now=current)

    observations_written = 0
    observations_refreshed = 0
    metric_values_written = 0
    matched_products = 0
    request_count = 0
    media_errors: list[str] = []

    try:
        records, request_count, media_errors = fetch_free_snapshots(
            api_key=resolved_key,
            fetch_json=fetch_json,
            include_media=include_media,
        )
        by_norm, brand_by_product = _build_product_lookup()

        with fenced_run(claim, now=current) as (_, run):
            existing_by_key = {
                obs_key: (obs_id, prod_id)
                for obs_key, obs_id, prod_id in CollectionObservation.objects.filter(
                    run__job__source_id="artificial_analysis",
                    published_date=snapshot_date,
                ).values_list("observation_key", "id", "product_id")
            }
            with transaction.atomic():
                for record in records:
                    source_id_token = record["slug"] or record["aa_id"] or record["name"]
                    if not source_id_token:
                        continue
                    valid_metrics = {
                        k: v
                        for k, v in record["metrics"].items()
                        if v is not None and k in metrics_by_key
                    }
                    if not valid_metrics:
                        continue

                    obs_key = hashlib.sha256(
                        f"aa-v2:{snapshot_date.isoformat()}:{record['category']}:{source_id_token}:{record['aa_id']}".encode(
                            "utf-8"
                        )
                    ).hexdigest()
                    existing_entry = existing_by_key.get(obs_key)
                    if existing_entry is not None:
                        existing_obs_id, existing_prod_id = existing_entry
                        if existing_prod_id is None:
                            matched_pid = match_product_id(record, by_norm, brand_by_product)
                            if matched_pid is not None:
                                CollectionObservation.objects.filter(
                                    pk=existing_obs_id, product_id__isnull=True
                                ).update(product_id=matched_pid)
                                existing_by_key[obs_key] = (existing_obs_id, matched_pid)
                                matched_products += 1
                        for metric_key, value in valid_metrics.items():
                            sm = metrics_by_key[metric_key]
                            MetricValue.objects.update_or_create(
                                observation_id=existing_obs_id,
                                source_metric=sm,
                                defaults={
                                    "as_of_date": snapshot_date,
                                    "float_value": float(value),
                                },
                            )
                            metric_values_written += 1
                        observations_refreshed += 1
                        continue

                    matched_pid = match_product_id(record, by_norm, brand_by_product)
                    if matched_pid is not None:
                        matched_products += 1

                    obs = CollectionObservation.objects.create(
                        run=run,
                        mapping=None,
                        product_id=matched_pid,
                        source_identifier=source_id_token,
                        source_subject_kind="model",
                        observation_kind="publication_row",
                        status="ok",
                        observed_at=current,
                        published_date=snapshot_date,
                        publication_precision="date",
                        config_key="free-v2",
                        category_key=record["category"],
                        observation_key=obs_key,
                    )
                    existing_by_key[obs_key] = (obs.pk, matched_pid)
                    observations_written += 1

                    for metric_key, value in valid_metrics.items():
                        sm = metrics_by_key[metric_key]
                        MetricValue.objects.create(
                            observation=obs,
                            source_metric=sm,
                            as_of_date=snapshot_date,
                            float_value=float(value),
                        )
                        metric_values_written += 1
        run_status = "failed" if not records else ("partial" if media_errors else "success")
        finish_run(
            claim,
            status=run_status,
            request_count=request_count,
            selected_count=len(records),
            success_count=observations_written + observations_refreshed,
            typed=True,
            physical_accounting_complete=True,
            now=current,
        )
    except Exception as exc:
        finish_run(
            claim,
            status="failed",
            request_count=request_count,
            selected_count=0,
            success_count=0,
            error_code=type(exc).__name__,
            typed=True,
            physical_accounting_complete=True,
            now=current,
        )
        raise

    return {
        "status": run_status,
        "snapshot_date": snapshot_date.isoformat(),
        "requests": request_count,
        "records_fetched": len(records),
        "observations_written": observations_written,
        "observations_refreshed": observations_refreshed,
        "metric_values_written": metric_values_written,
        "matched_products": matched_products,
        "media_errors": media_errors,
    }
