"""Public, bounded read-only release chart requests for General."""

import fcntl
import hashlib
import json
import logging
import os
import re
import tempfile
import time as clock
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from threading import BoundedSemaphore, Lock
from uuid import UUID, uuid4

from django.conf import settings
from django.core.cache import caches
from django.core.serializers.json import DjangoJSONEncoder
from django.db import DatabaseError, connection, transaction
from django.db.models import Count, Max, Q
from django.db.models.functions import Collate
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.utils import timezone, translation
from django.utils.translation import gettext
from django.views.decorators.http import require_GET
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

from core.chart_engine import (
    ChartRequest,
    ReleaseAnchor,
    build_single_brand_chart,
    single_brand_dates,
)
from core.models import CollectionObservation, MetricValue, Product, SourceSubjectMapping
from monitor.content_views import content_locale, private_response

logger = logging.getLogger(__name__)
try:
    cache = caches["chartengine"]
except OSError:
    logger.warning("Chart cache unavailable; using process-local cache", exc_info=True)
    cache = caches["default"]
_CHART_CACHE_SECONDS = 300
_RELEASE_META_CACHE_SECONDS = 60
_CHART_BUILD_LOCK = Lock()
_GLOBAL_CHART_BUILD_SEMAPHORE = BoundedSemaphore(value=4)
_CHART_BUILD_INTERVAL_SECONDS = 3
_LAST_BUILD_FINISHED = float("-inf")
_PRODUCT_LOCKS_GUARD = Lock()
_PRODUCT_LOCKS: dict[str, Lock] = {}
_LAST_BUILD_FINISHED_BY_PRODUCT: dict[str, float] = {}
_MAX_TRACKED_PRODUCT_KEYS = 512
_REDIS_CACHE_PREFIX = "pw:chartengine:v3:"
_REDIS_LOCK_PREFIX = "pw:chartengine:lock:"
_REDIS_LOCK_TTL_MS = 30000
_REDIS_CIRCUIT_OPEN_UNTIL = 0.0
_REDIS_CIRCUIT_COOLDOWN_SECONDS = 10.0
_REDIS_RELEASE_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


def _trip_redis_circuit():
    global _REDIS_CIRCUIT_OPEN_UNTIL
    _REDIS_CIRCUIT_OPEN_UNTIL = clock.monotonic() + _REDIS_CIRCUIT_COOLDOWN_SECONDS


@lru_cache(maxsize=4)
def _redis_client_for_url(url):
    return Redis.from_url(
        url,
        socket_connect_timeout=0.15,
        socket_timeout=0.25,
        retry=Retry(NoBackoff(), 0),
        decode_responses=True,
    )


def _shared_redis():
    url = getattr(settings, "PREPARED_READER_CACHE_URL", "")
    if not url:
        return None
    if clock.monotonic() < _REDIS_CIRCUIT_OPEN_UNTIL:
        return None
    try:
        return _redis_client_for_url(url)
    except (RedisError, ValueError):
        _trip_redis_circuit()
        logger.warning("Invalid or unavailable PREPARED_READER_CACHE_URL; using local cache")
        return None


def _redis_cache_key(key):
    return _REDIS_CACHE_PREFIX + hashlib.sha256(key.encode("utf-8")).hexdigest()


def _cache_get(key, *, use_shared_redis=True):
    client = _shared_redis() if use_shared_redis else None
    if client is not None:
        try:
            raw = client.get(_redis_cache_key(key))
            if raw is not None:
                return json.loads(raw)
        except (RedisError, ValueError, TypeError):
            _trip_redis_circuit()
            logger.warning("Shared chart Redis read failed; falling back to local cache")
    try:
        return cache.get(key)
    except OSError:
        logger.warning("Local chart cache read failed", exc_info=True)
        return None


def _cache_set(key, value, timeout=_CHART_CACHE_SECONDS, *, use_shared_redis=True):
    client = _shared_redis() if use_shared_redis else None
    if client is not None:
        try:
            payload = json.dumps(value, cls=DjangoJSONEncoder, separators=(",", ":"))
            client.set(_redis_cache_key(key), payload, ex=timeout)
        except (RedisError, ValueError, TypeError):
            _trip_redis_circuit()
            logger.warning("Shared chart Redis write failed; writing local cache only")
    try:
        cache.set(key, value, timeout=timeout)
    except OSError:
        logger.warning("Local chart cache write failed", exc_info=True)


def _cache_delete(key, *, use_shared_redis=True):
    client = _shared_redis() if use_shared_redis else None
    if client is not None:
        try:
            client.delete(_redis_cache_key(key))
        except RedisError:
            _trip_redis_circuit()
            logger.warning("Shared chart Redis delete failed")
    try:
        cache.delete(key)
    except OSError:
        logger.warning("Local chart cache delete failed", exc_info=True)


def _product_build_slot(slot_key):
    token = str(slot_key)
    with _PRODUCT_LOCKS_GUARD:
        lock = _PRODUCT_LOCKS.get(token)
        if lock is None:
            if len(_PRODUCT_LOCKS) >= _MAX_TRACKED_PRODUCT_KEYS:
                unlocked = [k for k, v in _PRODUCT_LOCKS.items() if not v.locked()]
                for stale in unlocked[: len(unlocked) // 2 or 1]:
                    _PRODUCT_LOCKS.pop(stale, None)
                    _LAST_BUILD_FINISHED_BY_PRODUCT.pop(stale, None)
            lock = Lock()
            _PRODUCT_LOCKS[token] = lock
    return token, lock


def _try_acquire_redis_lock(slot_token):
    client = _shared_redis()
    if client is None:
        return None, None
    lock_key = _REDIS_LOCK_PREFIX + hashlib.sha256(slot_token.encode("utf-8")).hexdigest()
    owner = uuid4().hex
    try:
        acquired = bool(client.set(lock_key, owner, nx=True, px=_REDIS_LOCK_TTL_MS))
        return (lock_key, owner) if acquired else (False, None)
    except RedisError:
        _trip_redis_circuit()
        logger.warning("Shared chart Redis lock unavailable; falling back to local lock")
        return None, None


def _release_redis_lock(lock_key, owner):
    if not lock_key or not owner:
        return
    client = _shared_redis()
    if client is None:
        return
    try:
        client.eval(_REDIS_RELEASE_SCRIPT, 1, lock_key, owner)
    except RedisError:
        _trip_redis_circuit()
        logger.warning("Shared chart Redis lock release failed")


def _public_products():
    return (
        Product.objects.exclude(private=True)
        .exclude(disabled=True)
        .exclude(brand__is_sentinel=True)
    )


def _cached_chart(key, *, use_shared_redis=True):
    try:
        cached = _cache_get(key, use_shared_redis=use_shared_redis)
        states = cached.get("_release_catalog_states", ()) if cached is not None else ()
        if states:
            from core.collection_identity import (
                catalog_fallback_state,
                release_metric_catalog_state,
            )

            metric_expected = {}
            catalog_expected = {}
            repo_expected = {}
            for pk, expected in states:
                if isinstance(pk, str) and pk.startswith("catalog:"):
                    catalog_expected[pk.removeprefix("catalog:")] = expected
                elif isinstance(pk, str) and pk.startswith("repo:"):
                    repo_expected[pk.removeprefix("repo:")] = expected
                else:
                    metric_expected[str(pk)] = expected
            if metric_expected:
                mappings = SourceSubjectMapping.objects.filter(
                    purpose="metric",
                    pk__in=list(metric_expected),
                ).select_related("subject__product", "contract")
                current = {str(m.pk): release_metric_catalog_state(m) for m in mappings}
                if current != metric_expected:
                    return None
            if catalog_expected:
                catalogs = SourceSubjectMapping.objects.filter(
                    purpose="catalog",
                    pk__in=list(catalog_expected),
                ).select_related("subject__product", "publisher_account")
                current_cat = {str(m.pk): catalog_fallback_state(m) for m in catalogs}
                if current_cat != catalog_expected:
                    return None
            if repo_expected:
                prods = Product.objects.filter(
                    product_key__in=list(repo_expected),
                    hf_type="model",
                ).exclude(private=True).exclude(disabled=True).only("product_key", "repo_id")
                current_repo = {
                    str(p.product_key): f"hf:{p.repo_id}"
                    for p in prods
                    if p.repo_id
                }
                if current_repo != repo_expected:
                    return None
                norm_to_pk = {
                    expected_val.removeprefix("hf:").casefold(): product_key
                    for product_key, expected_val in repo_expected.items()
                }
                conflicts = SourceSubjectMapping.objects.filter(
                    source_id="hf",
                    normalized_identifier__in=list(norm_to_pk),
                ).values_list("normalized_identifier", "subject__subject_kind", "subject__product_id")
                for norm_id, subject_kind, subject_pid in conflicts:
                    expected_pk = norm_to_pk.get(norm_id)
                    if not (subject_kind == "product" and str(subject_pid) == str(expected_pk)):
                        return None
        return cached
    except (OSError, DatabaseError):
        logger.warning("Chart cache or ownership check unavailable", exc_info=True)
        return None


def _build_lock_name(slot_token, release_date=None):
    # A fixed set of stripes bounds lock files while allowing different charts
    # to build concurrently.
    if release_date is not None:
        token = f"{slot_token}:{release_date}".encode("utf-8")
    else:
        token = str(slot_token).encode("utf-8")
    stripe = int.from_bytes(hashlib.sha256(token).digest()[:2], "big") % 128
    return f"build-{stripe:03d}.lock"


def _busy():
    response = JsonResponse({"error": "Chart is busy. Try again shortly."}, status=429)
    response["Retry-After"] = str(_CHART_BUILD_INTERVAL_SECONDS)
    return response


def _chart_window(request_data):
    offsets = {}
    if request_data.target.pulse:
        origin = request_data.target.date or request_data.start.date()
        offsets = {
            "start_day": (request_data.start.date() - origin).days,
            "end_day": (request_data.end.date() - origin).days,
        }
    return build_single_brand_chart(request_data, cache_catalog_states=True, **offsets)


def _metric_cache_version(product_key, cutoff):
    # The response depends on commits made by the metrics worker. Include the
    # latest stored value in the server cache key even after an empty request.
    recent = {
        "mapping__subject__product_id": product_key,
        "observed_at__range": (cutoff - timedelta(days=1), cutoff),
        "run__completed_at__lte": cutoff,
        "run__status__in": ("success", "partial"),
    }
    rows = MetricValue.objects.filter(
        **{f"observation__{key}": value for key, value in recent.items()}
    ).aggregate(max_id=Max("pk"), count=Count("pk"))
    checks = CollectionObservation.objects.filter(
        **recent,
        observation_kind="endpoint_check",
        run__job__source_id="opencode",
        run__direct_ingestion=True,
    ).aggregate(max_id=Max("pk"), count=Count("pk"))
    # Include unmapped native observations (via idx_obs_native_chart) so Path 2
    # catalog/repo_id fallback charts refresh promptly when new snapshots land.
    native_ids = list(
        SourceSubjectMapping.objects.filter(
            purpose="catalog",
            subject__subject_kind="product",
            subject__product_id=product_key,
            source_id__in=("hf", "github", "openrouter", "arena", "opencode"),
        )
        .values_list("external_identifier", flat=True)[:25]
    )
    repo_id = (
        Product.objects.filter(product_key=product_key)
        .values_list("repo_id", flat=True)
        .first()
    )
    if repo_id and repo_id not in native_ids:
        native_ids.append(repo_id)
    native_max_id = 0
    if native_ids:
        native_max_id = (
            CollectionObservation.objects.filter(
                mapping__isnull=True,
                source_subject_kind__in=("model", "repository"),
                source_identifier__in=native_ids,
                observed_at__range=(cutoff - timedelta(days=1), cutoff),
                status="ok",
            ).aggregate(max_id=Max("pk"))["max_id"]
            or 0
        )
    aa_max_id = (
        CollectionObservation.objects.filter(
            mapping__isnull=True,
            product__product_key=product_key,
            run__job__source_id="artificial_analysis",
            observed_at__range=(cutoff - timedelta(days=1), cutoff),
            status="ok",
        ).aggregate(max_id=Max("pk"))["max_id"]
        or 0
    )
    return (
        f"{rows['max_id'] or 0}:{rows['count']}:{checks['max_id'] or 0}:"
        f"{checks['count']}:{native_max_id}:{aa_max_id}"
    )


def _calculate_chart(request_data):
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                )
                cursor.execute("SET LOCAL statement_timeout = '15000ms'")
        return _chart_window(request_data)


@require_GET
def products(request):
    query = request.GET.get("q", "").strip()
    if not 2 <= len(query) <= 80:
        return HttpResponseBadRequest("Enter at least two characters.")
    results = (
        _public_products()
        .annotate(search_repo=Collate("repo_id", "C"))
        .filter(Q(display_name__icontains=query) | Q(search_repo__icontains=query))
        .order_by("display_name", "id")
        .values("product_key", "display_name", "repo_id")[:20]
    )
    return private_response(
        JsonResponse(
            {
                "products": [
                    {
                        "key": str(row["product_key"]),
                        "label": row["display_name"] or row["repo_id"],
                    }
                    for row in results
                ]
            }
        )
    )


def _can_refresh_chart(request) -> bool:
    if request.GET.get("refresh") != "1":
        return False
    user = getattr(request, "user", None)
    if not getattr(user, "is_authenticated", False):
        return False
    if getattr(user, "is_staff", False):
        return True
    from project.middleware import is_verified_allowed_owner

    return is_verified_allowed_owner(
        user, getattr(settings, "OWNER_ALLOWED_EMAILS", frozenset())
    )


def _release_meta_cache_key(dossier_id: UUID, today: date) -> str:
    return f"single-brand-release-meta:v1:{dossier_id}:{today.isoformat()}"


@require_GET
def chart(request):
    global _LAST_BUILD_FINISHED
    product_id = request.GET.get("product")
    release = request.GET.get("release_date")
    now = timezone.now().astimezone(UTC)
    today = now.date()
    refresh = _can_refresh_chart(request)
    qualified = None
    readings_version = ""
    if "release" in request.GET:
        if "product" in request.GET or "release_date" in request.GET:
            return HttpResponseBadRequest(
                "Choose one release or enter a product and date."
            )
        from core.release_chart_handoff import QualifiedRelease, resolve_pulse_chart_release

        try:
            dossier_id = UUID(request.GET["release"])
        except ValueError:
            return JsonResponse({"code": "release_pending", "error": "Release evidence is incomplete."}, status=400)
        meta_key = _release_meta_cache_key(dossier_id, today)
        cached_meta = (
            None
            if refresh or _RELEASE_META_CACHE_SECONDS <= 0
            else _cache_get(meta_key, use_shared_redis=True)
        )
        if cached_meta is not None:
            try:
                qualified = QualifiedRelease(
                    dossier_id=UUID(cached_meta["dossier_id"]),
                    product_key=UUID(cached_meta["product_key"]),
                    brand_id=cached_meta.get("brand_id"),
                    date=date.fromisoformat(cached_meta["date"]) if cached_meta.get("date") else None,
                    precision=cached_meta["precision"],
                    effective_at=datetime.fromisoformat(cached_meta["effective_at"]) if cached_meta.get("effective_at") else None,
                    source=cached_meta["source"],
                    claim_id=UUID(cached_meta["claim_id"]),
                    review_id=UUID(cached_meta["review_id"]) if cached_meta.get("review_id") else None,
                    issuer_company_id=cached_meta.get("issuer_company_id"),
                    fingerprint=cached_meta["fingerprint"],
                    milestone_kind=cached_meta.get("milestone_kind"),
                    update_date=date.fromisoformat(cached_meta["update_date"]) if cached_meta.get("update_date") else None,
                    intake_at=datetime.fromisoformat(cached_meta["intake_at"]) if cached_meta.get("intake_at") else None,
                    intake_claim_id=UUID(cached_meta["intake_claim_id"]) if cached_meta.get("intake_claim_id") else None,
                )
            except (KeyError, ValueError, TypeError):
                qualified = None
        if qualified is None:
            try:
                qualified = resolve_pulse_chart_release(dossier_id, cutoff=now)
            except ValueError:
                return JsonResponse({"code": "release_pending", "error": "Release evidence is incomplete."}, status=400)
            except DatabaseError:
                return JsonResponse(
                    {"error": "Chart data is temporarily unavailable."}, status=503
                )
            _cache_set(
                meta_key,
                {
                    "dossier_id": str(qualified.dossier_id),
                    "product_key": str(qualified.product_key),
                    "brand_id": getattr(qualified, "brand_id", None),
                    "date": qualified.date.isoformat() if qualified.date else None,
                    "precision": getattr(qualified, "precision", "day"),
                    "effective_at": (
                        qualified.effective_at.isoformat()
                        if getattr(qualified, "effective_at", None)
                        else None
                    ),
                    "source": qualified.source,
                    "claim_id": str(qualified.claim_id) if getattr(qualified, "claim_id", None) else None,
                    "review_id": str(qualified.review_id) if getattr(qualified, "review_id", None) else None,
                    "issuer_company_id": getattr(qualified, "issuer_company_id", None),
                    "fingerprint": qualified.fingerprint,
                    "milestone_kind": getattr(qualified, "milestone_kind", None),
                    "update_date": (
                        qualified.update_date.isoformat()
                        if getattr(qualified, "update_date", None)
                        else None
                    ),
                    "intake_at": (
                        qualified.intake_at.isoformat()
                        if getattr(qualified, "intake_at", None)
                        else None
                    ),
                    "intake_claim_id": (
                        str(qualified.intake_claim_id)
                        if getattr(qualified, "intake_claim_id", None)
                        else None
                    ),
                },
                timeout=_RELEASE_META_CACHE_SECONDS,
                use_shared_redis=True,
            )
        try:
            readings_version = _metric_cache_version(qualified.product_key, now)
        except DatabaseError:
            return JsonResponse(
                {"error": "Chart data is temporarily unavailable."}, status=503
            )
        product_key = qualified.product_key
        anchor = qualified.date
        anchor_source = qualified.source
    elif not product_id and not release:
        # Owner-confirmed release is a starting example, not a limitation of
        # the engine or the endpoint. The date is an explicitly supplied anchor.
        product = (
            _public_products()
            .filter(repo_id="deepseek-ai/DeepSeek-V4-Pro-0813")
            .first()
        )
        anchor = date(2026, 8, 13)
        anchor_source = "owner-confirmed"
    else:
        try:
            product_key = UUID(product_id)
            if not isinstance(release, str) or not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}", release
            ):
                raise ValueError("invalid release date")
            anchor = date.fromisoformat(release)
        except (ValueError, TypeError, AttributeError):
            return HttpResponseBadRequest("A product and release date are required.")
        product = _public_products().filter(product_key=product_key).first()
        anchor_source = "caller-supplied"
    if qualified is None:
        if product is None:
            raise Http404("Product is unavailable.")
        product_key = product.product_key
    if anchor is not None and (anchor.year < 1970 or anchor > now.date()):
        return HttpResponseBadRequest("Invalid release date.")
    recent_first = today - timedelta(days=14)
    first, last = single_brand_dates(anchor) if anchor else (recent_first, today)
    if qualified and qualified.update_date and anchor and qualified.update_date >= anchor:
        last = max(last, today)

    # ChartEngine bounds each request to 366 daily bins. Page the real
    # release timeline so older observations stay available on long updates.
    pages = (last - first).days // 366 + 1
    history_page = 1
    if "history_page" in request.GET:
        raw_page = request.GET["history_page"]
        if not qualified or not re.fullmatch(r"[1-9][0-9]{0,2}", raw_page):
            return HttpResponseBadRequest("Invalid chart history page.")
        history_page = min(int(raw_page), pages)
    first += timedelta(days=(history_page - 1) * 366)
    last = min(last, first + timedelta(days=365))
    target = (
        ReleaseAnchor.from_qualified(qualified, pulse=True)
        if qualified
        else ReleaseAnchor(product_key, anchor, anchor_source)
    )

    def request_for(first, last):
        return ChartRequest(
            target=target,
            start=datetime.combine(first, time.min, tzinfo=UTC),
            end=datetime.combine(last + timedelta(days=1), time.min, tzinfo=UTC),
            cutoff=now,
            history_mode="hindsight",
        )

    request_data = request_for(first, last)
    use_shared_redis = bool(qualified)
    cache_key = f"single-brand-comp:v2:{product_key}:{anchor}:{anchor_source}"
    if qualified:
        cache_key += f":pulse-v3:{qualified.dossier_id}:{qualified.fingerprint}:{today}:{history_page}:{readings_version}"
    result = None if refresh else _cached_chart(cache_key, use_shared_redis=use_shared_redis)
    if result is None:
        slot_key = cache_key if qualified else f"{product_key}:{anchor}"
        slot_token, product_lock = _product_build_slot(slot_key)
        acquired_local = product_lock.acquire(blocking=False)
        if not acquired_local:
            if not refresh:
                result = _cached_chart(cache_key, use_shared_redis=use_shared_redis)
            if result is None:
                return _busy()
        if result is None:
            lock_file = None
            redis_lock_key = None
            redis_lock_owner = None
            acquired_global = False
            try:
                if use_shared_redis:
                    redis_lock_key, redis_lock_owner = _try_acquire_redis_lock(slot_token)
                    if redis_lock_key is False:
                        if not refresh:
                            result = _cached_chart(cache_key, use_shared_redis=use_shared_redis)
                        if result is None:
                            return _busy()
                if result is None and redis_lock_key is None:
                    cache_dir = getattr(cache, "_dir", None) or os.path.join(
                        tempfile.gettempdir(), "pushinweight-chart-locks"
                    )
                    try:
                        Path(cache_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
                        fd = os.open(
                            str(Path(cache_dir) / _build_lock_name(slot_token)),
                            os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                            0o600,
                        )
                        lock_file = os.fdopen(fd, "a+")
                        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return _busy()
                    except OSError:
                        logger.exception("Chart build lock unavailable")
                        return JsonResponse(
                            {"error": "Chart data is temporarily unavailable."}, status=503
                        )
                # Recheck after acquiring the per-key admission lock.
                if result is None:
                    result = None if refresh else _cached_chart(cache_key, use_shared_redis=use_shared_redis)
                if result is None:
                    last_finished = _LAST_BUILD_FINISHED_BY_PRODUCT.get(
                        slot_token, float("-inf")
                    )
                    if (
                        not refresh
                        and clock.monotonic() - last_finished
                        < _CHART_BUILD_INTERVAL_SECONDS
                    ):
                        return _busy()
                    acquired_global = _GLOBAL_CHART_BUILD_SEMAPHORE.acquire(blocking=False)
                    if not acquired_global:
                        return _busy()
                    try:
                        result = _calculate_chart(request_data)
                    except (ValueError, TypeError):
                        return HttpResponseBadRequest("The requested chart is unavailable.")
                    except DatabaseError:
                        return JsonResponse(
                            {"error": "Chart data is temporarily unavailable."}, status=503
                        )
                    finished_at = clock.monotonic()
                    _LAST_BUILD_FINISHED_BY_PRODUCT[slot_token] = finished_at
                    _LAST_BUILD_FINISHED = finished_at
                    if refresh and not qualified:
                        other_source = (
                            "owner-confirmed"
                            if anchor_source == "caller-supplied"
                            else "caller-supplied"
                        )
                        other_key = (
                            f"single-brand-comp:v2:{product_key}:"
                            f"{anchor.isoformat()}:{other_source}"
                        )
                        _cache_delete(other_key, use_shared_redis=False)
                    _cache_set(
                        cache_key,
                        result,
                        timeout=_CHART_CACHE_SECONDS,
                        use_shared_redis=use_shared_redis,
                    )
            finally:
                if acquired_global:
                    _GLOBAL_CHART_BUILD_SEMAPHORE.release()
                _release_redis_lock(redis_lock_key, redis_lock_owner)
                if lock_file is not None:
                    lock_file.close()
                product_lock.release()
    locale = content_locale(request)
    result = {**result, "lines": [dict(line) for line in result["lines"]]}
    result.pop("_release_catalog_states", None)
    if qualified and pages > 1:
        result["history_pages"] = {"page": history_page, "total": pages}
    with translation.override("zh-hans" if locale == "zh-cn" else locale):
        for line in result["lines"]:
            line["label"] = gettext(line["label"])
            line["unit"] = gettext(line["unit"])
            if line.get("key") == "discussion:posts" and result["product"].get("brand_label"):
                line["label"] += f" ({result['product']['brand_label']})"
            scope = line.get("arena_scope")
            if scope:
                board = scope["config"]
                if scope.get("board") and scope["board"] != board:
                    board = f"{scope['board']} / {board}"
                line["label"] += (
                    f" · {board} / {scope['category']} · {scope['variant']}"
                )
                if scope.get("reasoning"):
                    line["label"] += (
                        f" · {gettext('Reasoning setting')}: {scope['reasoning']}"
                    )
        result["notes"] = [gettext(note) for note in result["notes"]]
        if "latest_observations" in result:
            labels = {line["key"]: (line["label"], line["unit"]) for line in result["lines"]}
            for reading in result["latest_observations"]:
                reading["label"], reading["unit"] = labels[reading["key"]]
    return private_response(JsonResponse(result))
