"""Bounded parallel HTTP; all accounting, replay and Post writes stay serial.

Workers receive immutable request parameters and never use the ORM. Returned
bytes are archived by the controller before the shared ingestion path sees them.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import threading
import time
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from django.db import connections
from django.db.models import Count, Exists, OuterRef, Q, Sum

from core.collection_capture import (
    begin_request,
    ensure_x_provider_catalog,
    finish_request,
    read_document,
)
from core.collection_state import fenced_run, x_scope_ownership
from core.measurement_taxonomy import require
from core.models import (
    CollectionAttempt,
    CollectionEvidenceArchive,
    CollectionRequest,
    CollectionScopeCursorReceipt,
    CollectionScopeRequestUse,
    CollectionScopeRun,
)
from monitor.backfill_resources import BackfillBudgetExhausted
from monitor.run_lock import _lock_keys
from x_monitor.search_provider_circuit import cooldown_ladder
from x_monitor.twitterapi_credentials import TwitterApiCredentialPurpose
from x_monitor.x_client import (
    SEARCH_PATH,
    TWITTERAPI_BASE,
    XClient,
    XClientServerError,
    _search_results,
    search_page_from_response,
    twex_empty_with_cursor,
    twexapi_search_page,
    unexpected_empty_search_page,
)

MAX_BUFFERED_BYTES_CAP = 32 * 1024 * 1024
MIN_RESPONSE_HEADROOM_BYTES = 1024 * 1024
MAX_CURSOR_5XX_RETRIES = 5
CURSOR_5XX_WINDOW_SECONDS = 900
CONFIRMED_5XX_STATUSES = frozenset({500, 502, 503, 504})
UNRESOLVED_TRANSPORT_OUTCOMES = frozenset({"pending", "unknown", "timeout", "transport_error"})
_CLEAN_BUDGET_REASONS = frozenset({"live_yield", "deadline", "request_cap"})
_PARSE_SUMMARY_CACHE_MAX = 2000


class _SharedParseCache:
    """Bounded LRU summary cache shared across 2s live-writer polls (metadata only, never bodies)."""

    def __init__(self, max_entries: int = _PARSE_SUMMARY_CACHE_MAX) -> None:
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple, dict] = OrderedDict()

    def get(self, key: tuple) -> dict | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            self._entries.move_to_end(key)
            return dict(entry)

    def put(self, key: tuple, value: dict) -> None:
        with self._lock:
            self._entries[key] = dict(value)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_SHARED_PARSE_CACHE = _SharedParseCache()


def _parse_cache_key(request, owner: dict) -> tuple:
    return (
        str(request.pk),
        str(request.archive_id),
        request.response_sha256,
        request.http_status,
        request.error_code,
        request.response_bytes,
        owner["since_epoch"],
        owner["until_epoch"],
    )


def _cache_get(parse_cache, key: tuple) -> dict | None:
    if parse_cache is None:
        return _SHARED_PARSE_CACHE.get(key)
    if isinstance(parse_cache, _SharedParseCache):
        return parse_cache.get(key)
    return parse_cache.get(key)


def _cache_put(parse_cache, key: tuple, value: dict) -> None:
    if parse_cache is None:
        _SHARED_PARSE_CACHE.put(key, value)
    elif isinstance(parse_cache, _SharedParseCache):
        parse_cache.put(key, value)
    else:
        parse_cache[key] = value


@dataclass(frozen=True)
class PrefetchOptions:
    concurrency: int = 1
    starts_per_second: float = 10
    max_buffered_pages: int = 60

    @classmethod
    def parse(cls, value=None):
        value = {} if value is None else value
        require(
            isinstance(value, dict)
            and set(value) <= {"concurrency", "starts_per_second", "max_buffered_pages"},
            "invalid collection execution options",
        )
        selected = cls(**value)
        require(
            type(selected.concurrency) is int and 1 <= selected.concurrency <= 20,
            "collection concurrency must be 1–20",
        )
        rate = selected.starts_per_second
        require(
            type(rate) in {int, float} and math.isfinite(rate) and 0 < rate <= 20,
            "collection request-start rate must be greater than zero and at most20",
        )
        require(
            type(selected.max_buffered_pages) is int and 1 <= selected.max_buffered_pages <= 500,
            "collection buffered page cap must be 1–500",
        )
        return selected


@dataclass
class CapturedPage:
    request: CollectionRequest
    response: dict
    replayed: bool
    body: dict | None = None

    def pages(self):
        # Lazy parsing lets CycleRunner retain its existing invalid-page handling.
        body = self.body if self.body is not None else read_document(self.request.archive)
        if self.request.endpoint_url.startswith("https://api.twexapi.io/"):
            page = twexapi_search_page(body, received_at=self.request.received_at)
            if twex_empty_with_cursor(body):
                page = replace(page, continuation_invalid=True, has_more=False, next_cursor=None)
            elif page.next_cursor:
                page = replace(page, next_cursor="twexapi:" + page.next_cursor)
            yield page
        else:
            page = search_page_from_response(body, received_at=self.request.received_at)
            provider = _recorded_provider(self.request)
            if page.next_cursor and provider and provider.startswith("twitterapi:"):
                page = replace(page, next_cursor=provider + ":" + page.next_cursor)
            yield page


@dataclass(frozen=True)
class TransportResult:
    body: bytes | None
    response: dict
    error: str | None
    received_at: datetime
    seconds: float
    retry_after_seconds: int | None = None
    inconclusive_empty: bool = False


@dataclass(frozen=True)
class PrefetchRoute:
    """One physical request; no credential is included in logs or receipts."""
    name: str
    key: str = field(repr=False)


class PrefetchRateDeferred(BackfillBudgetExhausted):
    def __init__(self, seconds):
        self.seconds = seconds
        super().__init__("TwexAPI pacing slot is not yet available")


class PrefetchCircuitDeferred(BackfillBudgetExhausted):
    """Provider circuit is cooling down; wait until eligible_at rather than failing."""

    def __init__(self, eligible_at: datetime):
        self.eligible_at = eligible_at
        super().__init__("Provider cursor held while its circuit is unavailable")


class _ProbeInFlight(Exception):
    """Current wave already owns the circuit's single half-open probe."""


class _SingleProviderBreaker:
    """In-process threshold-2 consecutive-5xx breaker for single-key clients without provider_circuits."""

    def __init__(self, *, threshold: int = 2, cooldown_cap: int = 180):
        self.threshold = max(1, threshold)
        self.cooldown_cap = max(1, cooldown_cap)
        self.consecutive_failures = 0
        self.open_until: datetime | None = None

    def next_eligible_at(self, now: datetime) -> datetime | None:
        if self.open_until is None or self.open_until <= now:
            return None
        return self.open_until

    def record_failure(self, now: datetime) -> None:
        self.consecutive_failures += 1
        if self.consecutive_failures >= self.threshold:
            step = max(0, self.consecutive_failures - self.threshold)
            ladder = cooldown_ladder(self.cooldown_cap)
            delay = ladder[min(step, len(ladder) - 1)]
            self.open_until = now + timedelta(seconds=delay)

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.open_until = None


@dataclass
class ScopePrefetchState:
    scope: CollectionScopeRun
    pending_captures: list[CapturedPage]
    next_cursor: str | None
    can_fetch_next: bool
    buffered_bytes: int
    cursor_5xx_count: int
    retry_after_at: datetime | None
    cursor_5xx_by_provider: dict[str | None, int] = field(default_factory=dict)
    retry_after_by_provider: dict[str | None, datetime | None] = field(default_factory=dict)


def _virtual_scope(scope, cursor):
    """Shallow copy of a CollectionScopeRun with an overridden cursor for URL/config derivation only."""
    cloned = copy(scope)
    cloned.cursor = cursor
    return cloned


def cursor_route_name(cursor: str) -> str:
    if cursor.startswith("twexapi:"):
        return "twexapi"
    if cursor.startswith("twitterapi:"):
        return ":".join(cursor.split(":", 2)[:2])
    # Untagged historical cursors were obtained with the on-demand key.
    return "twitterapi:on_demand"


def route_circuit(router, name: str | None):
    if not router or not name:
        return None
    if name == "twexapi":
        return router.twex_circuit
    return router.provider_circuits.get(name)


def _circuit_next_eligible_at(
    circuit, now: datetime, cache: dict[int, datetime | None] | None = None,
) -> datetime | None:
    if circuit is None:
        return None
    key = id(circuit)
    if cache is not None and key in cache:
        return cache[key]
    eligible_at = circuit.next_eligible_at(now)
    if cache is not None:
        cache[key] = eligible_at
    return eligible_at


def _route_next_eligible_at(
    router,
    cursor: str | None,
    now: datetime,
    *,
    single_breaker: _SingleProviderBreaker | None = None,
    cache: dict[int, datetime | None] | None = None,
) -> datetime | None:
    if not router or not (router.provider_circuits or router.twexapi_key):
        return single_breaker.next_eligible_at(now) if single_breaker is not None else None
    if cursor:
        return _circuit_next_eligible_at(route_circuit(router, cursor_route_name(cursor)), now, cache)
    eligible_times: list[datetime] = []
    for name in router.provider_order or ():
        ts = _circuit_next_eligible_at(route_circuit(router, name), now, cache)
        if ts is None:
            return None
        eligible_times.append(ts)
    return min(eligible_times) if eligible_times else None


def _route_circuit_eligible_read_only(
    router, cursor: str | None, now: datetime, *, cache: dict[int, datetime | None] | None = None,
) -> bool:
    return _route_next_eligible_at(router, cursor, now, cache=cache) is None


def _scope_5xx_exhausted(state: ScopePrefetchState, router) -> bool:
    if not state.can_fetch_next:
        return False
    if state.next_cursor is not None or not router or not router.provider_order:
        return state.cursor_5xx_count >= MAX_CURSOR_5XX_RETRIES
    return all(
        state.cursor_5xx_by_provider.get(name, 0) >= MAX_CURSOR_5XX_RETRIES
        for name in router.provider_order
    )


def _scope_effective_retry_at(
    state: ScopePrefetchState,
    router,
    now: datetime,
    *,
    single_breaker: _SingleProviderBreaker | None = None,
    cache: dict[int, datetime | None] | None = None,
) -> datetime | None:
    circuit_wait = _route_next_eligible_at(
        router, state.next_cursor, now, single_breaker=single_breaker, cache=cache,
    )
    if circuit_wait is not None and circuit_wait > now:
        return circuit_wait
    if state.next_cursor is not None or not router or not router.provider_order:
        return state.retry_after_at if state.retry_after_at and state.retry_after_at > now else None
    # On initial pages with multiple providers, wait only if the next eligible
    # non-exhausted provider itself has an active per-scope cooldown.
    for name in router.provider_order:
        if state.cursor_5xx_by_provider.get(name, 0) >= MAX_CURSOR_5XX_RETRIES:
            continue
        if _circuit_next_eligible_at(route_circuit(router, name), now, cache) is not None:
            continue
        provider_retry = state.retry_after_by_provider.get(name)
        return provider_retry if provider_retry and provider_retry > now else None
    return None


def _is_confirmed_5xx(result: TransportResult) -> bool:
    return bool(
        result.error
        and result.body is not None
        and result.response.get("status_code") in CONFIRMED_5XX_STATUSES
    )


def _writer_lock_held_by_other(*, environment: str | None = None, using: str = "default") -> bool:
    """Read-only advisory lock check; avoids acquiring/releasing or inflating contention counters."""
    database = connections[using]
    if database.vendor != "postgresql":
        return False
    env = (
        environment
        or os.environ.get("X_MONITOR_DEPLOYMENT_ENVIRONMENT")
        or os.environ.get("RENDER_GIT_BRANCH")
        or str(database.settings_dict.get("NAME") or "default")
    )
    _, _, class_id, object_id = _lock_keys(env)
    with database.cursor() as cursor:
        cursor.execute(
            """
            SELECT EXISTS (
                SELECT 1
                  FROM pg_locks AS held
                 WHERE held.locktype = 'advisory'
                   AND held.database = (SELECT oid FROM pg_database WHERE datname = current_database())
                   AND held.granted
                   AND held.objsubid = 2
                   AND held.pid <> pg_backend_pid()
                   AND held.classid::bigint = %s
                   AND held.objid::bigint = %s
            )
            """,
            [class_id, object_id],
        )
        return bool(cursor.fetchone()[0])


def _route_config(scope, provider=None, *, params=None):
    require(
        provider in {None, "twitterapi:scheduled", "twitterapi:on_demand", "twexapi"},
        "unknown recorded search provider",
    )
    identity = _request_identity(scope, params=params)
    return identity + ":" + provider if provider else identity


def _request_provider_fields(route):
    provider, _, purpose = (route or "twitterapi:on_demand").partition(":")
    return {"provider_source_id": provider, "credential_purpose": purpose or None}


def _recorded_provider(request):
    value = request.request_config or ""
    return value[65:] if len(value) > 65 and value[64] == ":" else None


def fetch_page(api_key, params, *, max_bytes, timeout):
    """One physical call, using the same client and status mapping as harvesting."""
    bodies, receipts = [], []
    route = api_key if isinstance(api_key, PrefetchRoute) else None
    key = route.key if route else api_key
    client = XClient(
        api_key=key, max_retries=0, timeout_s=timeout,
        max_response_bytes=max_bytes, after_response=receipts.append,
    )
    start = time.monotonic()
    error = None
    delay = None
    try:
        if route and route.name == "twexapi":
            payload = {"searchTerms": [params["query"]], "sortBy": "Latest"}
            if params.get("cursor"):
                payload["next_cursor"] = params["cursor"]
            response = client._bounded_request(
                "POST", "https://api.twexapi.io/twitter/advanced_search/page", timeout,
                payload=payload, headers={"Authorization": "Bearer " + key}, max_bytes=max_bytes,
            )
            bodies.append(response.content)
            receipts.append({
                "provider": "twexapi", "path": "/twitter/advanced_search/page",
                "status_code": response.status_code, "response_bytes": len(response.content),
                "raw_results": 0, "has_next_page": False,
            })
            if response.status_code >= 400:
                exc = RuntimeError(f"provider_http_{response.status_code}")
                retry = str(response.headers.get("Retry-After", ""))
                if response.status_code == 429 and retry.isdigit():
                    exc.retry_after_seconds = int(retry)
                raise exc
            body = response.json()
            if not isinstance(body, dict) or body.get("code") != 200:
                raise ValueError("invalid TwexAPI response")
            items = _search_results(body)
            receipts[-1]["raw_results"] = len(items)
            receipts[-1]["has_next_page"] = bool(body.get("has_next_page"))
            if not items and body.get("has_next_page") and not body.get("next_cursor"):
                raise ValueError("empty page has invalid continuation")
        else:
            body = client._get(SEARCH_PATH, params, raw_sink=bodies.append)
            items = _search_results(body)
            if not items and body.get("has_next_page") and not body.get("next_cursor"):
                raise ValueError("empty page has invalid continuation")
    except Exception as exc:  # noqa: BLE001 - return every worker failure for durable accounting
        # Never retain provider text, headers or credentials in operator reports.
        error = type(exc).__name__
        delay = getattr(exc, "retry_after_seconds", None)
    if route and receipts and route.name.startswith("twitterapi:"):
        receipts[0].update(provider="twitterapi", credential_purpose=route.name)
    return TransportResult(
        body=bodies[0] if bodies else None,
        response=receipts[0] if receipts else {}, error=error,
        received_at=datetime.now(UTC), seconds=time.monotonic() - start,
        retry_after_seconds=delay,
    )


def _params(scope, *, owner=None):
    owner = owner if owner is not None else x_scope_ownership(scope)
    query = XClient._effective_search_query(
        owner["query"], since=None, since_time=owner["since_epoch"], until_time=owner["until_epoch"],
    )
    params = {"query": query, "queryType": "Latest", "limit": 20}
    if scope.cursor:
        cursor = scope.cursor
        if cursor.startswith("twexapi:"):
            cursor = cursor.removeprefix("twexapi:")
        elif cursor.startswith("twitterapi:"):
            cursor = cursor.split(":", 2)[2]
        params["cursor"] = cursor
    return params


def _request_identity(scope, *, params=None):
    effective = params if params is not None else _params(scope)
    return hashlib.sha256(json.dumps(effective, sort_keys=True).encode()).hexdigest()


def _endpoint(scope, provider=None, *, params=None):
    if provider == "twexapi":
        return "https://api.twexapi.io/twitter/advanced_search/page"
    effective = params if params is not None else _params(scope)
    return TWITTERAPI_BASE + SEARCH_PATH + "?" + urlencode(effective)


def _advance_prefetch_cursor(scope, capture, expected_cursor, seen_cursors, *, owner=None):
    """Return (can_fetch_next, next_cursor) mirroring CycleRunner._fetch_backfill_pages stop rules."""
    from monitor.cycle import _item_created_epoch

    try:
        parsed = next(capture.pages())
    except (ValueError, TypeError, StopIteration):
        return False, None
    owner = owner if owner is not None else x_scope_ownership(scope)
    since_epoch, until_epoch = owner["since_epoch"], owner["until_epoch"]
    for item in parsed.items:
        created_epoch = _item_created_epoch(item)
        if created_epoch is None or not since_epoch <= created_epoch < until_epoch:
            return False, None
    if parsed.clipped or parsed.continuation_invalid or not parsed.has_more:
        return False, None
    next_cursor = parsed.next_cursor
    if not next_cursor or next_cursor == expected_cursor or next_cursor in seen_cursors:
        return False, None
    return True, next_cursor


def unconsumed_prefetch_requests(job_id, *, scope_keys=None):
    """Query unconsumed x_backfill_prefetch requests for a job without materializing consumed UUIDs."""
    consumed = CollectionScopeRequestUse.objects.filter(
        request_id=OuterRef("pk"),
        scope_run__run__job_id=job_id,
        scope_run__scope_kind="x_query",
    )
    requests = CollectionRequest.objects.filter(
        attempt__run__job_id=job_id,
        request_category="x_backfill_prefetch",
    )
    if scope_keys is not None:
        consumed = consumed.filter(scope_run__scope_key__in=scope_keys)
        requests = requests.filter(scope_run__scope_key__in=scope_keys)
    return requests.filter(~Exists(consumed))


def has_unconsumed_replayable_pages(job_id, run_id) -> bool:
    """Return True if any incomplete non-blocked scope has an unconsumed HTTP 200 archive awaiting replay."""
    if run_id is None:
        return False
    incomplete_keys = list(
        CollectionScopeRun.objects.filter(
            run_id=run_id, scope_kind="x_query", enumeration_complete=False,
        )
        .exclude(outcome="blocked")
        .values_list("scope_key", flat=True)
    )
    if not incomplete_keys:
        return False
    return unconsumed_prefetch_requests(job_id, scope_keys=incomplete_keys).filter(
        http_status=200, error_code__isnull=True, transport_outcome="received",
    ).exists()


def _request_needs_archive(request, parse_cache, owner: dict) -> bool:
    if request.archive_id is None or request.transport_outcome in UNRESOLVED_TRANSPORT_OUTCOMES:
        return False
    cached = _cache_get(parse_cache, _parse_cache_key(request, owner))
    if cached is None or "response" not in cached:
        return True
    return request.http_status == 200 and not request.error_code and "advance" not in cached


def _ensure_archive_loaded(capture: CapturedPage) -> None:
    """Hydrate capture.request.archive outside harvest_writer_lock before yielding for replay."""
    request = capture.request
    if request.archive_id is not None and not CollectionRequest.archive.is_cached(request):
        request.archive = CollectionEvidenceArchive.objects.get(pk=request.archive_id)


def _load_recorded_cursors_by_scope(scope_ids) -> dict[int, list[str]]:
    if not scope_ids:
        return {}
    by_scope: dict[int, list[tuple[int, str]]] = defaultdict(list)
    for scope_id, position, cursor in (
        CollectionScopeCursorReceipt.objects.filter(scope_run_id__in=scope_ids)
        .order_by("scope_run_id", "position")
        .values_list("scope_run_id", "position", "cursor")
    ):
        by_scope[scope_id].append((position, cursor))
    result: dict[int, list[str]] = {}
    for scope_id in scope_ids:
        rows = by_scope.get(scope_id, [])
        require(
            [position for position, _ in rows] == list(range(1, len(rows) + 1)),
            "cursor history positions must be contiguous",
        )
        result[scope_id] = [cursor for _, cursor in rows]
    return result


def load_unconsumed_prefetch_requests(job_id, *, scope_keys=None, parse_cache=None):
    """Bulk-load unconsumed x_backfill_prefetch requests, fetching TOAST archives only when uncached."""
    rows = list(
        unconsumed_prefetch_requests(job_id, scope_keys=scope_keys)
        .select_related("scope_run__run__job", "scope_run__job_target__search_query")
        .order_by("started_at", "pk")
    )
    needed_archive_ids = {
        request.archive_id
        for request in rows
        if _request_needs_archive(request, parse_cache, x_scope_ownership(request.scope_run))
    }
    if needed_archive_ids:
        archives = CollectionEvidenceArchive.objects.in_bulk(needed_archive_ids)
        for request in rows:
            if request.archive_id in archives:
                request.archive = archives[request.archive_id]
    grouped = defaultdict(list)
    for request in rows:
        grouped[request.scope_run.scope_key].append(request)
    return grouped


def inspect_scope_chain(
    scope,
    requests,
    *,
    budget=None,
    parse_cache=None,
    recorded_cursors=None,
    now: datetime | None = None,
    min_5xx_started_at: datetime | None = None,
) -> ScopePrefetchState:
    """Validate and walk a scope's unconsumed archive chain from scope.cursor.

    Pure read-only when ``budget`` is None. When ``budget`` is supplied, repairs
    unaccounted captured responses once (skipping rows already selection_accounted).
    """
    scope_owner = x_scope_ownership(scope)
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(seconds=CURSOR_5XX_WINDOW_SECONDS)
    if min_5xx_started_at is not None and min_5xx_started_at > cutoff:
        cutoff = min_5xx_started_at
    ok_by_cursor: dict[str | None, tuple[CapturedPage, dict | None]] = {}
    confirmed_5xx_by_cursor: dict[tuple[str | None, str | None], list[datetime | None]] = defaultdict(list)

    for request in requests:
        if request.scope_run_id != scope.pk:
            require(
                x_scope_ownership(request.scope_run) == scope_owner,
                "prefetch scope ancestry changed",
            )
        if request.transport_outcome in UNRESOLVED_TRANSPORT_OUTCOMES:
            raise ValueError("prefetch physical request outcome unknown; reconcile before retry")
        require(request.archive_id is not None, "prefetch response archive missing")

        cache_key = _parse_cache_key(request, scope_owner)
        cached = _cache_get(parse_cache, cache_key)
        body = None
        if cached is not None and "response" in cached:
            response = cached["response"]
        else:
            try:
                body = read_document(request.archive)
            except ValueError:
                body = None  # Retain/account malformed paid evidence before failing replay.
            raw = body.get("tweets", body.get("data", [])) if isinstance(body, dict) else []
            response = {
                "path": SEARCH_PATH,
                "status_code": request.http_status,
                "raw_results": len(raw) if isinstance(raw, list) else 0,
                "response_bytes": request.response_bytes or 0,
            }
            _cache_put(parse_cache, cache_key, {"response": response})

        if budget is not None and not request.selection_accounted:
            budget.record_captured_response(request, response)

        is_ok = request.http_status == 200 and not request.error_code
        is_confirmed_5xx = (
            not is_ok
            and request.http_status in CONFIRMED_5XX_STATUSES
            and request.transport_outcome == "received"
        )
        if not is_ok and not is_confirmed_5xx:
            continue

        provider = _recorded_provider(request)
        vscope = _virtual_scope(scope, request.cursor_before)
        params = _params(vscope, owner=scope_owner)
        require(
            request.request_config == _route_config(vscope, provider, params=params)
            and request.endpoint_url == _endpoint(vscope, provider, params=params),
            "prefetch cursor or query ancestry changed",
        )
        if is_confirmed_5xx:
            if request.started_at is None or request.started_at >= cutoff:
                confirmed_5xx_by_cursor[(request.cursor_before, provider)].append(
                    request.retry_after_at
                )
            continue

        require(request.cursor_before not in ok_by_cursor, "duplicate unconsumed prefetch page")
        # Keep body only transiently for chain advancement; CapturedPage stays lazy for replay.
        ok_by_cursor[request.cursor_before] = (CapturedPage(request, response, True), body)

    expected_cursor = scope.cursor
    pending_captures: list[CapturedPage] = []
    buffered_bytes = 0
    can_fetch_next = True

    if ok_by_cursor:
        seen_cursors = set(
            recorded_cursors if recorded_cursors is not None else scope.recorded_cursors
        )
        if expected_cursor:
            seen_cursors.add(expected_cursor)
        while expected_cursor in ok_by_cursor:
            capture, transient_body = ok_by_cursor.pop(expected_cursor)
            pending_captures.append(capture)
            buffered_bytes += capture.response["response_bytes"]
            cache_key = _parse_cache_key(capture.request, scope_owner)
            cache_entry = _cache_get(parse_cache, cache_key)
            if cache_entry is not None and "advance" in cache_entry:
                page_ok, next_cursor = cache_entry["advance"]
                if page_ok and (
                    not next_cursor or next_cursor == expected_cursor or next_cursor in seen_cursors
                ):
                    page_ok, next_cursor = False, None
            else:
                inspect_capture = (
                    CapturedPage(capture.request, capture.response, True, body=transient_body)
                    if transient_body is not None
                    else capture
                )
                page_ok, next_cursor = _advance_prefetch_cursor(
                    scope, inspect_capture, expected_cursor, seen_cursors, owner=scope_owner,
                )
                updated = dict(cache_entry) if cache_entry is not None else {"response": capture.response}
                # Cache intrinsic page continuation (loop check still runs against seen_cursors).
                updated["advance"] = (page_ok, next_cursor)
                _cache_put(parse_cache, cache_key, updated)
            if not page_ok:
                can_fetch_next = False
                expected_cursor = None
                break
            expected_cursor = next_cursor
            seen_cursors.add(expected_cursor)

    if ok_by_cursor:
        if not can_fetch_next:
            raise ValueError("duplicate unconsumed prefetch page")
        raise ValueError("prefetch cursor or query ancestry changed")

    cursor_5xx_by_provider: dict[str | None, int] = {}
    retry_after_by_provider: dict[str | None, datetime | None] = {}
    if can_fetch_next:
        all_tip_retries: list[datetime] = []
        total_tip_5xx = 0
        for (cur, prov), retries in confirmed_5xx_by_cursor.items():
            if cur != expected_cursor:
                continue
            cursor_5xx_by_provider[prov] = len(retries)
            total_tip_5xx += len(retries)
            max_retry = max((ts for ts in retries if ts is not None), default=None)
            retry_after_by_provider[prov] = max_retry
            if max_retry is not None:
                all_tip_retries.append(max_retry)
        cursor_5xx_count = (
            max(cursor_5xx_by_provider.values(), default=0)
            if expected_cursor is None
            else total_tip_5xx
        )
        retry_after_at = max(all_tip_retries, default=None)
    else:
        cursor_5xx_count = 0
        retry_after_at = None

    return ScopePrefetchState(
        scope=scope,
        pending_captures=pending_captures,
        next_cursor=expected_cursor if can_fetch_next else None,
        can_fetch_next=can_fetch_next,
        buffered_bytes=buffered_bytes,
        cursor_5xx_count=cursor_5xx_count,
        retry_after_at=retry_after_at,
        cursor_5xx_by_provider=cursor_5xx_by_provider,
        retry_after_by_provider=retry_after_by_provider,
    )


def has_prefetchable_work(
    job, scope, options, *, retry_blocked: bool, seconds: float, router, parse_cache=None,
) -> bool:
    """Pure read-only admission check for decoupled archive capture while live holds harvest_writer_lock."""
    if seconds < 38 or job.budgets["requests"] <= 0 or job.budgets["items"] < 20:
        return False
    spent = job.runs.aggregate(total=Sum("request_count"))["total"] or 0
    if scope["prior_api_requests"] + spent >= scope["maximum_api_requests"]:
        return False

    now = datetime.now(UTC)
    max_buffered_bytes = min(job.budgets["bytes"], MAX_BUFFERED_BYTES_CAP)
    if max_buffered_bytes <= 0:
        return False

    circuit_cache: dict[int, datetime | None] = {}
    scopes = (
        list(
            CollectionScopeRun.objects.filter(
                run_id=job.last_attempt_id, scope_kind="x_query",
            )
            .select_related("run__job", "job_target__search_query")
            .order_by("id")
        )
        if job.last_attempt_id is not None
        else []
    )
    if not scopes:
        incomplete_units = [u for u in scope["units"] if not u.get("enumeration_complete")]
        if not incomplete_units:
            return False
        if job.budgets["bytes"] < MIN_RESPONSE_HEADROOM_BYTES:
            planned = min(options.concurrency, len(incomplete_units), options.max_buffered_pages)
            if planned <= 0 or (max_buffered_bytes // planned) <= 0:
                return False
        return _route_circuit_eligible_read_only(router, None, now, cache=circuit_cache)

    incomplete = [
        s for s in scopes if not s.enumeration_complete and (retry_blocked or s.outcome != "blocked")
    ]
    if not incomplete:
        return False

    incomplete_keys = [s.scope_key for s in incomplete]
    ok_filter = Q(http_status=200, error_code__isnull=True, transport_outcome="received")
    counts = unconsumed_prefetch_requests(job.pk, scope_keys=incomplete_keys).aggregate(
        total=Count("pk"),
        unresolved=Count("pk", filter=Q(transport_outcome__in=UNRESOLVED_TRANSPORT_OUTCOMES)),
        buffered_pages=Count("pk", filter=ok_filter),
        buffered_bytes=Sum("response_bytes", filter=ok_filter),
    )

    # Never mask an unknown/pending transport outcome as waiting_for_live_writer.
    if counts["unresolved"]:
        return True
    if counts["buffered_pages"] >= options.max_buffered_pages:
        return False
    remaining_buffer_bytes = max_buffered_bytes - (counts["buffered_bytes"] or 0)
    if remaining_buffer_bytes <= 0:
        return False
    if (
        job.budgets["bytes"] >= MIN_RESPONSE_HEADROOM_BYTES
        and remaining_buffer_bytes < MIN_RESPONSE_HEADROOM_BYTES
    ):
        return False

    if not counts["total"]:
        return any(
            _route_circuit_eligible_read_only(router, scoped.cursor, now, cache=circuit_cache)
            for scoped in incomplete
        )

    grouped = load_unconsumed_prefetch_requests(
        job.pk, scope_keys=incomplete_keys, parse_cache=parse_cache,
    )
    ok_scope_ids = [
        scoped.pk
        for scoped in incomplete
        if any(r.http_status == 200 and not r.error_code for r in grouped.get(scoped.scope_key, ()))
    ]
    recorded_by_scope = _load_recorded_cursors_by_scope(ok_scope_ids)
    min_5xx_started_at = now if retry_blocked else None
    for scoped in incomplete:
        try:
            state = inspect_scope_chain(
                scoped,
                grouped.get(scoped.scope_key, ()),
                budget=None,
                parse_cache=parse_cache,
                recorded_cursors=recorded_by_scope.get(scoped.pk),
                now=now,
                min_5xx_started_at=min_5xx_started_at,
            )
        except ValueError:
            # Surface corruption / ancestry errors loudly rather than hiding them behind waiting_for_live_writer.
            return True
        if not state.can_fetch_next:
            continue
        if _scope_5xx_exhausted(state, router):
            return True
        if _scope_effective_retry_at(state, router, now, cache=circuit_cache) is not None:
            continue
        return True
    return False


class Prefetcher:
    def __init__(
        self,
        claim,
        job,
        budget,
        options,
        *,
        writer_busy: bool = False,
        router=None,
        parse_cache=None,
        min_5xx_started_at: datetime | None = None,
    ):
        self.claim, self.job, self.budget, self.options = claim, job, budget, options
        self.router = router
        self.routes = {}
        self.next_start = 0.0
        self._writer_busy = bool(writer_busy)
        self._yield_entered = False
        self.waiting_for_live_writer = False
        self.retry_at: datetime | None = None
        self._parse_cache = parse_cache if parse_cache is not None else _SHARED_PARSE_CACHE
        self._min_5xx_started_at = min_5xx_started_at
        self._single_breaker: _SingleProviderBreaker | None = None
        self.metrics = {
            "mode": "prefetch",
            "concurrency": options.concurrency,
            "starts_per_second": options.starts_per_second,
            "max_buffered_pages": options.max_buffered_pages,
            "captured_pages": 0,
            "replayed_pages": 0,
            "http_seconds_sum": 0.0,
            "max_outstanding": 0,
            "buffered_pages_peak": 0,
            "provider_5xx_count": 0,
        }

    def note_writer_busy(self) -> None:
        self._writer_busy = True

    def note_yield_entered(self) -> None:
        self._yield_entered = True

    def note_page_applied(self, capture: CapturedPage | None) -> None:
        if capture is not None and capture.replayed:
            self.metrics["replayed_pages"] += 1

    def _route_circuit(self, name: str | None):
        return route_circuit(self.router, name)

    def _has_fallback_provider(self, request, now: datetime) -> bool:
        provider = _recorded_provider(request)
        order = self.router.provider_order if self.router else ()
        if (
            request.cursor_before
            or not self.router
            or self.router.force_twexapi
            or provider not in order
        ):
            return False
        for later in order[order.index(provider) + 1 :]:
            circuit = self._route_circuit(later)
            if circuit is None or circuit.next_eligible_at(now) is None:
                return True
        return False

    def _should_failover_first_page(self, request, result: TransportResult) -> bool:
        if not self._has_fallback_provider(request, result.received_at):
            return False
        status = result.response.get("status_code")
        if status in (200, 401, 429):
            return True
        if not _is_confirmed_5xx(result):
            return False
        # Only skip backoff and immediately retry first-page failover when the failed
        # provider's circuit actually opened so a threshold-2 primary does not hammer itself at 0s.
        failed_circuit = self._route_circuit(_recorded_provider(request))
        return failed_circuit is None or failed_circuit.next_eligible_at(result.received_at) is not None

    def _select_route(self, scope):
        """Legacy route selection preserved unchanged for StagingPrefetcher."""
        if not self.router or not (self.router.provider_circuits or self.router.twexapi_key):
            return None
        cursor = scope.cursor or ""
        if cursor:
            name = cursor_route_name(cursor)
            circuit = self._route_circuit(name)
        else:
            name = self.router._choose_search_provider()
            circuit = self._route_circuit(name)
            # The selector has already claimed any half-open probe.
            return self._make_route(name, circuit)
        if circuit is None or not circuit.primary_permitted(datetime.now(UTC)):
            raise BackfillBudgetExhausted("Provider cursor held while its circuit is unavailable")
        return self._make_route(name, circuit)

    def _select_archive_route(self, scope):
        """Archive-prefetch route selection with circuit-open and half-open-probe deferral."""
        now = datetime.now(UTC)
        if not self.router or not (self.router.provider_circuits or self.router.twexapi_key):
            if self._single_breaker is not None:
                eligible_at = self._single_breaker.next_eligible_at(now)
                if eligible_at is not None:
                    raise PrefetchCircuitDeferred(eligible_at)
            return None
        cursor = scope.cursor or ""
        if cursor:
            name = cursor_route_name(cursor)
            circuit = self._route_circuit(name)
        else:
            try:
                name = self.router._choose_search_provider()
            except XClientServerError:
                circuits = [
                    self._route_circuit(candidate)
                    for candidate in (self.router.provider_order or ())
                ]
                if any(c is not None and c.is_probe() for c in circuits):
                    raise _ProbeInFlight() from None
                eligible = [
                    ts
                    for c in circuits
                    if c is not None
                    for ts in (c.next_eligible_at(now),)
                    if ts is not None
                ]
                if eligible:
                    raise PrefetchCircuitDeferred(min(eligible)) from None
                if any(c is not None for c in circuits):
                    # Circuit recovered between selection and eligibility read; retry cleanly.
                    raise PrefetchCircuitDeferred(now + timedelta(seconds=1)) from None
                raise
            circuit = self._route_circuit(name)
            # The selector has already claimed any half-open probe.
            return self._make_route(name, circuit)
        if circuit is None:
            raise BackfillBudgetExhausted("Provider cursor held while its circuit is unavailable")
        if not circuit.primary_permitted(now):
            if circuit.is_probe():
                raise _ProbeInFlight()
            eligible_at = circuit.next_eligible_at(now) or (now + timedelta(seconds=5))
            raise PrefetchCircuitDeferred(eligible_at)
        return self._make_route(name, circuit)

    def _make_route(self, name, circuit):
        if name == "twexapi":
            wait = self.router.circuit.acquire_fallback(datetime.now(UTC), 60)
            if wait:
                circuit.abandon_probe()
                raise PrefetchRateDeferred(wait)
            return PrefetchRoute(name, self.router.twexapi_key)
        return PrefetchRoute(name, self.router.provider_credentials[name])

    def _finish_route(self, request, result):
        route = self.routes.pop(request.pk, None)
        if route is None:
            return
        status = result.response.get("status_code")
        if route.name == "twexapi":
            delay = max(self.router.twexapi_interval_s, result.retry_after_seconds or 0)
            self.router.circuit.release_fallback(datetime.now(UTC), delay)
            circuit = self.router.twex_circuit
        else:
            circuit = self.router.provider_circuits[route.name]
        if result.inconclusive_empty:
            circuit.abandon_probe()
        elif status == 429:
            circuit.record_rate_limit(datetime.now(UTC), result.retry_after_seconds or 30)
        elif status == 401 or (status is not None and status >= 500) or (result.error and status in (None, 200)):
            circuit.record_failure(datetime.now(UTC))
        elif not result.error and status == 200:
            circuit.record_success(datetime.now(UTC))

    def _assess_route_result(self, request, result):
        route = self.routes.get(request.pk)
        if route is None or result.error or result.response.get("status_code") != 200:
            return result
        circuit = self._route_circuit(route.name)
        count = result.response.get("raw_results", 0)
        if not count and result.body and (route.name == "twexapi" or circuit.is_probe()):
            try:
                body = json.loads(result.body)
            except (TypeError, ValueError):
                return replace(result, error="XClientServerError")
            if isinstance(body, dict) and route.name == "twexapi" and twex_empty_with_cursor(body):
                if body["next_cursor"] == (request.cursor_before or "").removeprefix("twexapi:"):
                    return replace(result, error="XClientServerError")
                return replace(result, inconclusive_empty=True)
            if (
                not request.cursor_before
                and circuit.is_probe()
                and isinstance(body, dict)
                and (body.get("has_next_page") or body.get("next_cursor"))
            ):
                return replace(result, error="XClientServerError")
        if request.cursor_before:
            return result
        expected = circuit.observe_query(
            _params(request.scope_run)["query"],
            nonempty=bool(count),
            now=datetime.now(UTC),
        )
        if unexpected_empty_search_page(count, expected):
            return replace(result, error="XClientServerError")
        return result

    def _save(self, request, result):
        self._finish_route(request, result)
        outcome = "received" if result.body is not None else "transport_error"
        status = result.response.get("status_code")
        cursor = None
        if result.body is not None:
            try:
                body = json.loads(result.body)
                cursor = body.get("next_cursor") if isinstance(body, dict) else None
                cursor = cursor if isinstance(cursor, str) else None
            except (ValueError, TypeError):
                pass
        retry_after_at = None
        if _is_confirmed_5xx(result):
            self.metrics["provider_5xx_count"] += 1
            if self._single_breaker is not None:
                self._single_breaker.record_failure(result.received_at)
            if self._should_failover_first_page(request, result):
                retry_after_at = result.received_at
            else:
                delay = max(random.uniform(5, 10), result.retry_after_seconds or 0)
                retry_after_at = result.received_at + timedelta(seconds=delay)
        elif not result.error and status == 200 and self._single_breaker is not None:
            self._single_breaker.record_success()
        # Paid responses remain evidence even if ownership expired during HTTP.
        request = finish_request(
            request,
            outcome=outcome,
            body=result.body,
            http_status=status,
            cursor=cursor,
            error_code=result.error,
            retry_after_at=retry_after_at,
            now=result.received_at,
            returned_count=result.response.get("raw_results") if not result.error else None,
        )
        if result.response:
            self.budget.record_captured_response(request, result.response)
        self.metrics["captured_pages"] += int(result.body is not None)
        self.metrics["http_seconds_sum"] += result.seconds
        return CapturedPage(request, result.response, False)

    def _finalize_exit_state(self, *, deferred_retry_at: datetime | None, deferred_scopes) -> None:
        incomplete_keys = list(
            CollectionScopeRun.objects.filter(
                run_id=self.claim.run_id, scope_kind="x_query", enumeration_complete=False,
            )
            .exclude(outcome="blocked")
            .exclude(scope_key__in=deferred_scopes)
            .values_list("scope_key", flat=True)
        )
        if not incomplete_keys:
            self.waiting_for_live_writer = False
            self.retry_at = None
            return
        writer_busy = self._writer_busy or _writer_lock_held_by_other()
        if deferred_retry_at is None:
            self.waiting_for_live_writer = writer_busy
            self.retry_at = None
            return
        if not writer_busy:
            self.waiting_for_live_writer = False
            self.retry_at = deferred_retry_at
            return
        # Replay-over-cooldown precedence: if archived pages await replay while live
        # holds the lock, never set job.next_retry_at (which would sleep past the gap).
        has_unconsumed_200 = unconsumed_prefetch_requests(
            self.claim.job_id, scope_keys=incomplete_keys,
        ).filter(
            http_status=200, error_code__isnull=True, transport_outcome="received",
        ).exists()
        if has_unconsumed_200:
            self.waiting_for_live_writer = True
            self.retry_at = None
        else:
            self.waiting_for_live_writer = False
            self.retry_at = deferred_retry_at

    def _scope_ready_for_capture(
        self, scope: CollectionScopeRun, capture: CapturedPage, *, refresh: bool,
    ) -> CollectionScopeRun | None:
        current = (
            CollectionScopeRun.objects.select_related("run__job", "job_target__search_query").get(
                pk=scope.pk
            )
            if refresh
            else scope
        )
        if (
            current.enumeration_complete
            or current.outcome == "blocked"
            or capture.request.cursor_before != current.cursor
        ):
            return None
        return current

    def _release_aborted_route(self, request) -> None:
        route = self.routes.pop(request.pk, None)
        if route is None or not self.router:
            return
        if route.name == "twexapi":
            self.router.circuit.release_fallback(
                datetime.now(UTC), self.router.twexapi_interval_s
            )
        circuit = self._route_circuit(route.name)
        if circuit is not None and circuit.is_probe():
            circuit.abandon_probe()

    def _admit_wave(self, pool, fetchable: list[ScopePrefetchState], count: int, max_bytes: int, key: str):
        futures = {}
        admission_error = None
        rate_wait = 0
        circuit_retry_at: datetime | None = None
        try:
            for st in fetchable:
                if len(futures) >= count:
                    break
                # Observe completed errors before admitting more paid work.
                if any(f.done() and f.result().error for f in futures):
                    break
                delay = self.next_start - time.monotonic()
                if delay > 0:
                    time.sleep(min(delay, self.budget.remaining_seconds))
                if any(f.done() and f.result().error for f in futures):
                    break
                if not self.budget.can_start(31) or not self.budget.remaining_api_requests:
                    break
                vscope = _virtual_scope(st.scope, st.next_cursor)
                params = _params(vscope)
                try:
                    route = self._select_archive_route(vscope)
                except _ProbeInFlight:
                    continue
                except PrefetchRateDeferred as exc:
                    rate_wait = exc.seconds if not rate_wait else min(rate_wait, exc.seconds)
                    continue
                except PrefetchCircuitDeferred as exc:
                    circuit_retry_at = (
                        exc.eligible_at
                        if circuit_retry_at is None
                        else min(circuit_retry_at, exc.eligible_at)
                    )
                    continue
                provider = route.name if route else None
                circuit = self._route_circuit(provider)
                try:
                    with fenced_run(self.claim):
                        self.budget.claim_api_request(30)
                        attempt = CollectionAttempt.objects.get(pk=self.claim.attempt_id)
                        request = begin_request(
                            attempt,
                            st.scope,
                            endpoint_url=_endpoint(vscope, provider, params=params),
                            method="POST" if provider == "twexapi" else "GET",
                            cursor=st.next_cursor,
                            request_config=_route_config(vscope, provider, params=params),
                            request_category="x_backfill_prefetch",
                            **_request_provider_fields(
                                provider or getattr(self.router, "default_credential_route", None)
                            ),
                        )
                        request.body_lost = False
                        request.selection_accounted = False
                        request.save(update_fields=["body_lost", "selection_accounted"])
                    futures[
                        pool.submit(
                            fetch_page,
                            route or key,
                            params,
                            max_bytes=max_bytes,
                            timeout=30,
                        )
                    ] = (st, request)
                    if route:
                        self.routes[request.pk] = route
                except Exception:
                    if provider == "twexapi":
                        self.router.circuit.release_fallback(
                            datetime.now(UTC), self.router.twexapi_interval_s
                        )
                    if circuit is not None and circuit.is_probe():
                        circuit.abandon_probe()
                    raise
                self.next_start = time.monotonic() + 1 / self.options.starts_per_second
                self.metrics["max_outstanding"] = max(
                    self.metrics["max_outstanding"],
                    sum(not f.done() for f in futures),
                )
        except BackfillBudgetExhausted as exc:
            if exc.reason not in _CLEAN_BUDGET_REASONS:
                admission_error = exc
        except Exception as exc:  # noqa: BLE001 - archive outstanding responses before raising
            admission_error = exc
        return futures, admission_error, rate_wait, circuit_retry_at

    def _collect_wave(self, futures):
        # Never drop an already-started response because another scope
        # failed, live queued, or the controller lost its lease.
        captures = []
        save_error = None
        transport_error = None
        retry_first_page = False
        recoverable_5xx = False
        for future in as_completed(futures):
            st, request = futures[future]
            try:
                result = self._assess_route_result(request, future.result())
                capture = self._save(request, result)
                if not result.error:
                    captures.append((st.scope, capture))
            except Exception as exc:  # noqa: BLE001 - one capture failure cannot discard other responses
                self._release_aborted_route(request)
                save_error = save_error or exc
                continue
            if not result.error:
                continue
            status = result.response.get("status_code")
            confirmed_5xx = _is_confirmed_5xx(result)
            if self._should_failover_first_page(request, result):
                retry_first_page = True
                continue
            if confirmed_5xx:
                recorded_provider = _recorded_provider(request)
                if request.cursor_before is None and self.router and self.router.provider_order:
                    updated_counts = dict(st.cursor_5xx_by_provider)
                    updated_counts[recorded_provider] = updated_counts.get(recorded_provider, 0) + 1
                    exhausted = all(
                        updated_counts.get(name, 0) >= MAX_CURSOR_5XX_RETRIES
                        for name in self.router.provider_order
                    )
                else:
                    exhausted = st.cursor_5xx_count + 1 >= MAX_CURSOR_5XX_RETRIES
                if exhausted:
                    transport_error = transport_error or RuntimeError(
                        "prefetch cursor 5xx retry allowance exhausted"
                    )
                else:
                    recoverable_5xx = True
                continue
            if status in {401, 402, 403, 429}:
                from monitor.backfill_collection import BackfillProviderSafetyError

                transport_error = BackfillProviderSafetyError(
                    status, retry_after_seconds=result.retry_after_seconds
                )
            else:
                transport_error = transport_error or RuntimeError(
                    "prefetch transport or response failed"
                )
        return captures, save_error, transport_error, retry_first_page, recoverable_5xx

    def pages(self, deferred_scopes):
        if self.router is None:
            self.router = XClient.from_env(TwitterApiCredentialPurpose.ON_DEMAND)
        ensure_x_provider_catalog()
        key = self.router.api_key
        if not (self.router.provider_circuits or self.router.twexapi_key):
            threshold = max(1, int(os.getenv("TWEXAPI_BREAKER_FAILURE_THRESHOLD", "2") or 2))
            cooldown = max(1, int(os.getenv("TWEXAPI_BREAKER_COOLDOWN_SECONDS", "180") or 180))
            self._single_breaker = _SingleProviderBreaker(threshold=threshold, cooldown_cap=cooldown)
        else:
            self._single_breaker = None
        deferred_retry_at: datetime | None = None
        max_buffered_bytes = min(self.job.budgets["bytes"], MAX_BUFFERED_BYTES_CAP)
        skip_unlock_check = False

        with ThreadPoolExecutor(
            max_workers=self.options.concurrency, thread_name_prefix="x-backfill-http"
        ) as pool:
            while True:
                scopes = list(
                    CollectionScopeRun.objects.filter(
                        run_id=self.claim.run_id, scope_kind="x_query", enumeration_complete=False,
                    )
                    .exclude(outcome="blocked")
                    .exclude(scope_key__in=deferred_scopes)
                    .select_related("run__job", "job_target__search_query")
                    .order_by("id")
                )
                if not scopes:
                    self.waiting_for_live_writer = False
                    self.retry_at = None
                    return

                now = datetime.now(UTC)
                grouped = load_unconsumed_prefetch_requests(
                    self.claim.job_id,
                    scope_keys=[s.scope_key for s in scopes],
                    parse_cache=self._parse_cache,
                )
                ok_scope_ids = [
                    scope.pk
                    for scope in scopes
                    if any(
                        r.http_status == 200 and not r.error_code
                        for r in grouped.get(scope.scope_key, ())
                    )
                ]
                recorded_by_scope = _load_recorded_cursors_by_scope(ok_scope_ids)
                states = [
                    inspect_scope_chain(
                        scope,
                        grouped.get(scope.scope_key, ()),
                        budget=self.budget,
                        parse_cache=self._parse_cache,
                        recorded_cursors=recorded_by_scope.get(scope.pk),
                        now=now,
                        min_5xx_started_at=self._min_5xx_started_at,
                    )
                    for scope in scopes
                ]
                for st in states:
                    if _scope_5xx_exhausted(st, self.router):
                        raise RuntimeError("prefetch cursor 5xx retry allowance exhausted")

                total_buffered_pages = sum(len(st.pending_captures) for st in states)
                total_buffered_bytes = sum(st.buffered_bytes for st in states)
                self.metrics["buffered_pages_peak"] = max(
                    self.metrics["buffered_pages_peak"], total_buffered_pages
                )

                if skip_unlock_check:
                    skip_unlock_check = False
                elif self._writer_busy and not _writer_lock_held_by_other():
                    self._writer_busy = False

                if not self._writer_busy and total_buffered_pages > 0:
                    applied_any = False
                    for st in states:
                        if self._writer_busy:
                            break
                        for idx, capture in enumerate(st.pending_captures):
                            if self._writer_busy or st.scope.scope_key in deferred_scopes:
                                break
                            ready = self._scope_ready_for_capture(
                                st.scope, capture, refresh=idx > 0
                            )
                            if ready is None:
                                break
                            _ensure_archive_loaded(capture)
                            self._yield_entered = False
                            yield ready, capture
                            if self._yield_entered:
                                applied_any = True
                            if self._writer_busy:
                                if applied_any:
                                    skip_unlock_check = True
                                break
                    if applied_any:
                        continue

                if not self.budget.can_start(38) or not self.budget.remaining_api_requests:
                    break

                now = datetime.now(UTC)
                circuit_cache: dict[int, datetime | None] = {}
                fetchable: list[ScopePrefetchState] = []
                delayed_until: list[datetime] = []
                for st in states:
                    if not st.can_fetch_next or st.scope.scope_key in deferred_scopes:
                        continue
                    retry_wait = _scope_effective_retry_at(
                        st,
                        self.router,
                        now,
                        single_breaker=self._single_breaker,
                        cache=circuit_cache,
                    )
                    if retry_wait is not None and retry_wait > now:
                        delayed_until.append(retry_wait)
                        continue
                    fetchable.append(st)

                if not fetchable:
                    if delayed_until:
                        deferred_retry_at = min(delayed_until)
                    break

                remaining_buffer_pages = self.options.max_buffered_pages - total_buffered_pages
                remaining_buffer_bytes = max_buffered_bytes - total_buffered_bytes
                if remaining_buffer_pages <= 0 or remaining_buffer_bytes <= 0:
                    break

                with fenced_run(self.claim) as (_, run):
                    from monitor.backfill_collection import ensure_response_bytes

                    run_bytes_left = self.job.budgets["bytes"] - ensure_response_bytes(run)
                    items_left = self.job.budgets["items"] - run.selected_count
                    spent = self.job.runs.aggregate(n=Sum("request_count"))["n"] or 0
                    starts_left = (
                        self.job.scope["maximum_api_requests"]
                        - self.job.scope["prior_api_requests"]
                        - spent
                    )
                effective_bytes_left = min(run_bytes_left, remaining_buffer_bytes)
                count = min(
                    self.options.concurrency,
                    len(fetchable),
                    remaining_buffer_pages,
                    self.budget.remaining_api_requests,
                    max(0, items_left // 20),
                    max(0, starts_left),
                )
                if count <= 0 or effective_bytes_left <= 0:
                    break
                if self.job.budgets["bytes"] >= MIN_RESPONSE_HEADROOM_BYTES:
                    byte_slots = effective_bytes_left // MIN_RESPONSE_HEADROOM_BYTES
                    if byte_slots <= 0:
                        break
                    count = min(count, byte_slots)
                    max_bytes = MIN_RESPONSE_HEADROOM_BYTES
                else:
                    max_bytes = min(MIN_RESPONSE_HEADROOM_BYTES, effective_bytes_left // count)
                    if max_bytes <= 0:
                        break

                futures, admission_error, rate_wait, circuit_retry_at = self._admit_wave(
                    pool, fetchable, count, max_bytes, key
                )
                captures, save_error, transport_error, retry_first_page, recoverable_5xx = (
                    self._collect_wave(futures)
                )
                if save_error or admission_error or transport_error:
                    raise save_error or admission_error or transport_error

                if not captures:
                    if rate_wait:
                        wait_s = min(rate_wait, 30)
                        if not self.budget.can_start(wait_s + 38):
                            break
                        time.sleep(wait_s)  # No writer lock or database transaction is held.
                        continue
                    if retry_first_page:
                        continue
                    if recoverable_5xx:
                        # Re-evaluate next wave: either healthy routes proceed or circuit/cooldown defers cleanly.
                        continue
                    all_retries = list(delayed_until)
                    if circuit_retry_at is not None:
                        all_retries.append(circuit_retry_at)
                    if all_retries:
                        deferred_retry_at = min(all_retries)
                    break

                if not self._writer_busy:
                    for scope, capture in sorted(captures, key=lambda pair: pair[0].pk):
                        if self._writer_busy or scope.scope_key in deferred_scopes:
                            break
                        ready = self._scope_ready_for_capture(scope, capture, refresh=False)
                        if ready is None:
                            continue
                        _ensure_archive_loaded(capture)
                        self._yield_entered = False
                        yield ready, capture
                        if self._writer_busy:
                            if self._yield_entered:
                                skip_unlock_check = True
                            break
        self._finalize_exit_state(deferred_retry_at=deferred_retry_at, deferred_scopes=deferred_scopes)
