"""Public, bounded read-only release chart requests for General."""

import fcntl
import hashlib
import logging
import os
import re
import time as clock
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from threading import Lock
from uuid import UUID

from django.core.cache import caches
from django.db import DatabaseError, connection, transaction
from django.db.models import Count, Max, Q
from django.db.models.functions import Collate
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.utils import timezone, translation
from django.utils.translation import gettext
from django.views.decorators.http import require_GET

from core.chart_engine import (
    ChartRequest,
    ReleaseAnchor,
    build_single_brand_chart,
    single_brand_dates,
)
from core.models import CollectionObservation, MetricValue, Product
from monitor.content_views import content_locale, private_response

logger = logging.getLogger(__name__)
try:
    cache = caches["chartengine"]
except OSError:
    logger.warning("Chart cache unavailable; using process-local cache", exc_info=True)
    cache = caches["default"]
_CHART_CACHE_SECONDS = 300
_CHART_BUILD_LOCK = Lock()
_CHART_BUILD_INTERVAL_SECONDS = 3
_LAST_BUILD_FINISHED = float("-inf")


def _public_products():
    return Product.objects.all()


def _cached_chart(key):
    try:
        cached = cache.get(key)
        states = cached.get("_release_catalog_states", ()) if cached is not None else ()
        if states:
            from core.collection_identity import release_metric_catalog_state
            from core.models import SourceSubjectMapping

            mappings = SourceSubjectMapping.objects.filter(
                purpose="metric",
                pk__in=[pk for pk, _ in states],
            ).select_related("subject__product", "contract")
            current = {str(m.pk): release_metric_catalog_state(m) for m in mappings}
            if current != dict(states):
                return None
        return cached
    except (OSError, DatabaseError):
        logger.warning("Chart cache or ownership check unavailable", exc_info=True)
        return None


def _build_lock_name(product_key, anchor):
    # A fixed set of stripes bounds lock files while allowing different charts
    # to build concurrently. Both provenance variants share a stripe.
    token = f"{product_key}:{anchor.isoformat()}".encode()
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
    return f"{rows['max_id'] or 0}:{rows['count']}:{checks['max_id'] or 0}:{checks['count']}"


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


@require_GET
def chart(request):
    global _LAST_BUILD_FINISHED
    product_id = request.GET.get("product")
    release = request.GET.get("release_date")
    now = timezone.now().astimezone(UTC)
    qualified = None
    if "release" in request.GET:
        if "product" in request.GET or "release_date" in request.GET:
            return HttpResponseBadRequest(
                "Choose one release or enter a product and date."
            )
        from core.release_chart_handoff import resolve_pulse_chart_release

        try:
            dossier_id = UUID(request.GET["release"])
            qualified = resolve_pulse_chart_release(dossier_id, cutoff=now)
            readings_version = _metric_cache_version(qualified.product_key, now)
        except ValueError:
            return JsonResponse({"code": "release_pending", "error": "Release evidence is incomplete."}, status=400)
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
    today = now.date()
    recent_first = today - timedelta(days=14)
    first, last = single_brand_dates(anchor) if anchor else (recent_first, today)
    if qualified and qualified.update_date and anchor and qualified.update_date >= anchor:
        last = max(last, qualified.update_date)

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
    cache_key = f"single-brand-comp:v2:{product_key}:{anchor}:{anchor_source}"
    if qualified:
        cache_key += f":pulse-v3:{qualified.dossier_id}:{qualified.fingerprint}:{today}:{history_page}:{readings_version}"
    refresh = request.GET.get("refresh") == "1"
    result = None if refresh else _cached_chart(cache_key)
    if result is None:
        if not _CHART_BUILD_LOCK.acquire(blocking=False):
            return _busy()
        lock_file = None
        try:
            # File cache is shared by workers on this instance; its build lock
            # must share the same scope to keep old calculations from winning.
            cache_dir = getattr(cache, "_dir", None)
            if cache_dir:
                try:
                    Path(cache_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
                    fd = os.open(
                        str(Path(cache_dir) / _build_lock_name(product_key, anchor or today)),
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
            # Recheck after acquiring the shared admission lock.
            result = None if refresh else _cached_chart(cache_key)
            if result is None:
                if (
                    clock.monotonic() - _LAST_BUILD_FINISHED
                    < _CHART_BUILD_INTERVAL_SECONDS
                ):
                    return _busy()
                try:
                    result = _calculate_chart(request_data)
                except (ValueError, TypeError):
                    return HttpResponseBadRequest("The requested chart is unavailable.")
                except DatabaseError:
                    return JsonResponse(
                        {"error": "Chart data is temporarily unavailable."}, status=503
                    )
                finally:
                    _LAST_BUILD_FINISHED = clock.monotonic()
                try:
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
                        cache.delete(other_key)
                    cache.set(cache_key, result, timeout=_CHART_CACHE_SECONDS)
                except OSError:
                    logger.warning("Chart cache write failed", exc_info=True)
        finally:
            if lock_file is not None:
                lock_file.close()
            _CHART_BUILD_LOCK.release()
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
