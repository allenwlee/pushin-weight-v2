"""General's server-rendered shell and progressive, read-only panel updates."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from datetime import datetime
from functools import wraps
import logging
from threading import BoundedSemaphore, Event
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core import signing
from django.db import OperationalError, connection, connections
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import render
from django.template.loader import render_to_string
from django.utils import timezone, translation
from django.utils.html import format_html
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop, pgettext
from django.views.decorators.http import require_GET

from monitor.content_views import content_locale, private_response
from monitor.editorial.readers import feed_payload as editorial_feed
from monitor.editorial.views import access as editorial_access
from monitor.editorial.views import pool_controls, pool_options
from monitor.general_budget import (
    GeneralReadBudget,
    GeneralReadTimeout,
    current_read_budget,
)
from monitor.general_readers import GENERAL_PAGE_SIZE, SECTIONS, general_feed, read_prepared_general
from monitor.prepared_reader_components import ComponentKey, reader_store
from monitor.views import (
    _home_preferences_namespace,
    _live_brand_projection,
    _open_home_brand_keys,
)

log = logging.getLogger(__name__)

PANEL_LABELS = {
    "calendar": "Calendar",
    "free": gettext_noop("Free stuff"),
    "jobs": gettext_noop("Jobs"),
    "moving": gettext_noop("Who’s moving"),
}
PANEL_GLYPHS = {
    "calendar": "icon-event",
    "free": "a-opportunity",
    "jobs": "a-jobs",
    "moving": "a-personnel",
}
_GENERAL_FEED_MAX_READERS = 2
_GENERAL_READ_BUDGET_SECONDS = 10
_PREPARED_PANEL_BUDGET_SECONDS = 1.0
_EDITORIAL_PANEL_BUDGET_SECONDS = 0.4
_GENERAL_FEED_SLOTS = BoundedSemaphore(_GENERAL_FEED_MAX_READERS)


def _bounded_general_request(view):
    @wraps(view)
    def bounded(request, *args, **kwargs):
        budget = GeneralReadBudget(_GENERAL_READ_BUDGET_SECONDS)
        try:
            with budget.on_connection():
                return view(request, *args, **kwargs)
        except GeneralReadTimeout:
            locale = content_locale(request)
            with translation.override("zh-hans" if locale == "zh-cn" else locale):
                response = HttpResponse(format_html(
                    '<main><p>{}</p><a href="{}">{}</a></main>',
                    _("General is temporarily unavailable. Please retry."),
                    request.get_full_path(), _("Retry"),
                ), status=503)
            response["Retry-After"] = "1"
            return private_response(response)
    return bounded


def _general_panel_read(section, options, budget, *, worker=False, failed=None, prepared=None, wait=True):
    admitted = (
        _GENERAL_FEED_SLOTS.acquire(timeout=budget.remaining()) if wait
        else _GENERAL_FEED_SLOTS.acquire(blocking=False)
    )
    if not admitted:
        raise GeneralReadTimeout("General reader admission deadline exceeded")
    try:
        if failed is not None and failed.is_set():
            return None
        with budget.on_connection(), translation.override("zh-hans" if options["locale"] == "zh-cn" else options["locale"]):
            if prepared is not None:
                key, record = prepared
                feed = read_prepared_general(key, record, now=options["as_of"])
                if feed is not None:
                    feed["cutoff"] = record.cutoff
                    return feed
            return general_feed(section, **options)
    except BaseException:
        if failed is not None:
            failed.set()
        raise
    finally:
        try:
            if worker and connection.connection is not None:
                connections.close_all()
        finally:
            _GENERAL_FEED_SLOTS.release()


def _general_panel_feeds(*, locale, brands, as_of):
    """Read independent panels with at most two database readers per worker."""
    options = {"locale": locale, "brands": brands, "as_of": as_of}
    budget = current_read_budget() or GeneralReadBudget(_GENERAL_READ_BUDGET_SECONDS)
    if (
        connection.vendor != "postgresql"
        or connection.in_atomic_block
        or not connection.get_autocommit()
    ):
        return {section: _general_panel_read(section, options, budget) for section in SECTIONS}

    failed = Event()

    def read(section):
        return _general_panel_read(section, options, budget, worker=True, failed=failed)

    executor = ThreadPoolExecutor(
        max_workers=_GENERAL_FEED_MAX_READERS, thread_name_prefix="general-feed"
    )
    try:
        futures = {executor.submit(read, section): section for section in SECTIONS}
        try:
            results = {futures[future]: future.result() for future in as_completed(futures, timeout=budget.remaining())}
        except TimeoutError as error:
            raise GeneralReadTimeout("General panel deadline exceeded") from error
    except BaseException:
        failed.set()
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    else:
        executor.shutdown(wait=True)
        return {section: results[section] for section in SECTIONS}


def _prepared_general_store(request, state):
    if (
        not settings.PREPARED_READER_GENERAL_ENABLED or state["weights"] != "open"
        or request.GET.getlist("brand")
    ):
        return None
    return reader_store()


def _prepared_general_panels(store, state, now):
    locale, brands = state["locale"], state["brands"]
    keys = {section: ComponentKey(f"general-{section}", locale, tuple(brands)) for section in SECTIONS}
    records = store.read_many(keys.values(), now)
    options = {"locale": locale, "brands": brands, "as_of": now}
    budget = GeneralReadBudget(_PREPARED_PANEL_BUDGET_SECONDS)
    # Ready panels use the bounded readers before a missing panel attempts a live rank.
    sections = sorted(SECTIONS, key=lambda section: keys[section] not in records)
    threaded = connection.vendor == "postgresql" and not connection.in_atomic_block and connection.get_autocommit()

    def read(section):
        key = keys[section]
        prepared = (key, records[key]) if key in records else None
        try:
            return _general_panel_read(section, options, budget, worker=threaded, prepared=prepared, wait=False)
        except (GeneralReadTimeout, OperationalError):
            return None

    if not threaded:
        return {section: read(section) for section in sections}
    executor = ThreadPoolExecutor(max_workers=_GENERAL_FEED_MAX_READERS, thread_name_prefix="general-prepared")
    reads = {executor.submit(read, section): section for section in sections}
    feeds = {}
    try:
        for future in as_completed(reads, timeout=budget.remaining()):
            feeds[reads[future]] = future.result()
    except TimeoutError:
        for future, section in reads.items():
            if future.done():
                feeds[section] = future.result()
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    return feeds


def _prepared_chatter_feed(
    cfg, *, locale, options, cursor="", stable_locale=False, limit=20,
):
    from monitor.editorial.readers import restore_prepared_chatter
    from monitor.original_content import shared_storage

    if (
        not settings.PREPARED_READER_CHATTER_ENABLED
        or cursor
        or not shared_storage()
        or not cfg.chatter.enabled
        or options != {"source_locale": locale, "editorial_group": "rest", "locale": locale}
    ):
        return None
    store = reader_store()
    if store is None:
        return None
    now = timezone.now()
    key = ComponentKey("chatter-feed", locale, ())
    record = store.read_many([key], now).get(key)
    return restore_prepared_chatter(
        record, cfg, requested_locale=locale, stable_locale=stable_locale, limit=limit, now=now,
    )


def editorial_panels(request, locale, *, bounded=False):
    """Present G2's global publications without changing selection or access."""
    try:
        cfg = editorial_access(request)
    except Http404:
        cfg = None
    panels = {}
    for track, title, glyph in (
        ("chatter", _("Chatter"), "icon-discourse"),
        ("pulse", _("Pulse"), "icon-rise"),
    ):
        panel = {
            "track": track,
            "title": title,
            "glyph": glyph,
            "status": "unavailable",
            "items": [],
            "history": [],
        }
        panels[track] = panel
        if track == "pulse":
            panel["framework"] = {"status": "unavailable"}
        if cfg is not None:
            options = pool_options(request, cfg, track, locale)
            feed = (
                _prepared_chatter_feed(
                    cfg, locale=locale, options=options, stable_locale=False, limit=6,
                )
                if track == "chatter"
                else None
            )
            if feed is None:
                allowance = GeneralReadBudget(_EDITORIAL_PANEL_BUDGET_SECONDS).on_connection() if bounded else nullcontext()
                try:
                    with allowance:
                        feed = editorial_feed(cfg, track=track, limit=6, **({"locale": locale} | options))
                except (GeneralReadTimeout, OperationalError):
                    if not bounded:
                        raise
                    log.warning("General %s published content did not complete within its serving allowance", track)
                    continue
            if options:
                panel["pool_controls"] = pool_controls(request, options)
                panel["archive_query"] = urlencode({"source_lang": options["source_locale"],
                                                    "group": options["editorial_group"], "edition_lang": options["locale"]})
                panel["delayed"] = feed.get("delay", {}).get("delayed", False)
            items = feed["items"]
            if track == "chatter":
                primary = feed["hero"] or next(iter(items), None)
                items = [primary] if primary else []
                panel["history"] = [
                    item
                    for item in feed["history"]
                    if not primary or item["story_id"] != primary["story_id"]
                ]
            panel.update(
                items=items,
                status="ready" if items else "empty",
                fallback=bool(items) and feed["locale"] != feed["requested_locale"],
            )
    return panels


def general_open_brands(locale, *, inventory=None):
    if inventory is None:
        inventory = _live_brand_projection(locale)
    return _open_home_brand_keys(inventory)


def selection(request):
    locale = content_locale(request)
    weights = request.GET.get("weights", "open")
    audience = request.GET.get("audience", "human")
    zone = request.GET.get("timezone", "local")
    if (
        weights not in {"open", "closed", "both", "none"}
        or audience not in {"human", "agent"}
        or zone not in {"local", "ca"}
    ):
        raise ValueError("Invalid preferences")
    # Closed coverage is not available yet; old saved URLs retain Open results.
    if weights in {"closed", "both"}:
        weights = "open"
    inventory = _live_brand_projection(locale)
    requested = request.GET.getlist("brand")
    if set(requested) - {row["nickname"] for row in inventory}:
        raise ValueError("Unknown brand")
    brands = [
        brand
        for brand in (general_open_brands(locale, inventory=inventory) if weights == "open" else [])
        if not requested or brand in requested
    ]
    return {
        "locale": locale,
        "weights": weights,
        "audience": audience,
        "timezone": zone,
        "brands": brands,
    }


def _duration(seconds):
    if seconds < 3600:
        return _("%(count)s min") % {"count": max(1, int(seconds // 60))}
    if seconds < 86400:
        return _("%(count)s hrs") % {"count": int(seconds // 3600)}
    return _("%(count)s days") % {"count": int(seconds // 86400)}


def present_feed(feed, *, now=None):
    at = now or datetime.fromisoformat(feed["as_of"])
    for item in feed["items"]:
        params = {"lang": feed["locale"]}
        if item["commentary"]["artifact_id"]:
            params["commentary"] = item["commentary"]["artifact_id"]
        item["share_url"] = item["url"] + "?" + urlencode(params)
        item["display_text"] = (
            item["commentary"]["text"]
            or item["source"]["translation"]["text"]
            or item["source"]["text"]
        )
        item["person"] = next(
            (fact for fact in item["facts"] if fact["kind"] == "personnel"), None
        )
        timing = item["timing"]
        if timing:
            state, target = timing["state"], timing["target"]
            remaining = (
                (datetime.fromisoformat(target) - at).total_seconds()
                if target
                else None
            )
            if state in {"live", "open"}:
                label = (
                    _("Live: ends in %(time)s") % {"time": _duration(remaining)}
                    if target
                    else _("Live: end time unavailable")
                )
            elif state == "upcoming":
                label = (
                    _("Starts in %(time)s") % {"time": _duration(remaining)}
                    if target
                    else _("Start time unavailable")
                )
            else:
                label = (
                    _("Postponed") if state == "postponed" else _("Date unavailable")
                )
        else:
            age = _duration(item["age_seconds"])
            label = (
                _("Just listed %(time)s ago!")
                if item["recent"]
                else _("Fetched %(time)s ago")
            ) % {"time": age}
        item["time_label"] = label
    return feed


def _settings_links(state, request, *, path="/general/"):
    options = {
        "weights": [("open", _("Open")), ("closed", _("Closed"))],
        "audience": [("human", _("Human")), ("agent", _("Agent"))],
        "lang": [("en", "EN"), ("zh-cn", "中"), ("ja", "日")],
        "timezone": [("local", _("Local")), ("ca", "CA")],
    }
    links = {}
    for key, values in options.items():
        rows = []
        for value, label in values:
            params = request.GET.copy()
            params.pop("cursor", None)
            params.pop("section", None)
            params.pop("locale", None)
            params.pop("notice", None)
            for pool_key in ("source_lang", "edition_lang"):
                if params.get(pool_key) == state["locale"]:
                    params.pop(pool_key, None)
            params["lang"] = state["locale"]
            params[key] = value
            if key == "weights":
                if value == "open":
                    params[key] = "none" if state[key] == "open" else "open"
                else:
                    params[key] = state[key]
                    params["notice"] = "closed-weights"
            rows.append(
                {
                    "value": value,
                    "label": label,
                    "active": state["locale" if key == "lang" else key] == value,
                    "url": path + "?" + params.urlencode(),
                }
            )
        links[key] = rows
    return links


@require_GET
@_bounded_general_request
def general(request):
    try:
        state = selection(request)
        store = _prepared_general_store(request, state)
        editorial = editorial_panels(request, state["locale"], bounded=store is not None)
    except ValueError:
        return HttpResponseBadRequest("Invalid General selection")
    locale = state["locale"]
    now = timezone.now()
    with translation.override("zh-hans" if locale == "zh-cn" else locale):
        feeds = (
            _prepared_general_panels(store, state, now) if store is not None
            else _general_panel_feeds(locale=locale, brands=state["brands"], as_of=now)
        )
        panels = {}
        for section in SECTIONS:
            feed = feeds.get(section)
            if feed is None:
                feed = {"section": section, "items": [], "next_cursor": None, "unavailable": True}
            else:
                feed = present_feed(feed, now=now)
            title = (
                pgettext("General page", "Calendar")
                if section == "calendar"
                else _(PANEL_LABELS[section])
            )
            feed.update({"title": title, "glyph": PANEL_GLYPHS[section]})
            panels[section] = feed
        context = {
            "state": state,
            "panels": panels,
            "editorial": editorial,
            "locale": locale,
            "preferences_namespace": _home_preferences_namespace(request),
            "settings_links": _settings_links(state, request, path=request.path),
            "return_path": request.get_full_path(),
            "initial_data": {
                "state": state,
                "closed_weights_notice": (
                    request.GET.get("weights") in {"closed", "both"}
                    or request.GET.get("notice") == "closed-weights"
                ),
                "feeds": {
                    key: {"next_cursor": panel["next_cursor"]}
                    for key, panel in panels.items()
                },
                "as_of": now.isoformat(),
            },
        }
        return private_response(render(request, "monitor/general.html", context))


@_bounded_general_request
@require_GET
def chatter(request):
    """Read saved Chatter editions through the same publication and pool boundary."""
    try:
        state = selection(request)
        if request.GET.get("track", "chatter") != "chatter":
            raise ValueError("Unsupported track")
        try:
            cfg = editorial_access(request)
        except Http404:
            cfg = None
        options = pool_options(request, cfg, "chatter", state["locale"]) if cfg else {}
        cursor = request.GET.get("cursor", "")
        if cfg:
            feed = _prepared_chatter_feed(
                cfg,
                locale=state["locale"],
                options=options,
                cursor=cursor,
                stable_locale=True,
                limit=20,
            )
            if feed is None:
                feed = editorial_feed(
                    cfg,
                    track="chatter",
                    cursor=cursor,
                    stable_locale=True,
                    **({"locale": state["locale"]} | options),
                )
        else:
            feed = {"items": [], "next_cursor": ""}
    except (ValueError, TypeError, KeyError, signing.BadSignature):
        return HttpResponseBadRequest("Invalid Chatter selection")
    for item in feed["items"]:
        item["display_published_at"] = (
            datetime.fromisoformat(item["published_at"])
            .astimezone(ZoneInfo("Asia/Tokyo"))
            .strftime("%Y-%m-%d %H:%M JST")
        )
        if item.get("asset"):
            item["asset"]["preload"] = "none"
    next_url = None
    if feed["next_cursor"]:
        params = request.GET.copy()
        params["lang"] = state["locale"]
        if options:
            params["source_lang"] = options["source_locale"]
            params["group"] = options["editorial_group"]
            params["edition_lang"] = options["locale"]
        params["cursor"] = feed["next_cursor"]
        next_url = request.path + "?" + params.urlencode()
    locale = state["locale"]
    now = timezone.now()
    with translation.override("zh-hans" if locale == "zh-cn" else locale):
        context = {
            "state": state,
            "locale": locale,
            "feed": feed,
            "available": cfg is not None,
            "next_url": next_url,
            "pool_controls": pool_controls(request, options),
            "panels": {"chatter": {"title": _("Chatter"), "glyph": "icon-discourse"}},
            "preferences_namespace": _home_preferences_namespace(request),
            "settings_links": _settings_links(state, request, path=request.path),
            "return_path": request.get_full_path(),
            "initial_data": {
                "state": state,
                "feeds": {},
                "as_of": now.isoformat(),
                "closed_weights_notice": (
                    request.GET.get("weights") in {"closed", "both"}
                    or request.GET.get("notice") == "closed-weights"
                ),
            },
        }
        return private_response(render(request, "monitor/chatter.html", context))


@require_GET
@_bounded_general_request
def feed(request):
    try:
        state = selection(request)
        with translation.override(
            "zh-hans" if state["locale"] == "zh-cn" else state["locale"]
        ):
            payload = present_feed(
                _general_panel_read(
                    request.GET.get("section"),
                    {"locale": state["locale"], "brands": state["brands"],
                     "cursor": request.GET.get("cursor"), "limit": int(request.GET.get("limit", GENERAL_PAGE_SIZE))},
                    current_read_budget(),
                )
            )
            payload["html"] = render_to_string(
                "monitor/general/_cards.html", {"feed": payload}
            )
    except (TypeError, ValueError):
        return HttpResponseBadRequest("Invalid feed selection")
    return private_response(JsonResponse(payload))
