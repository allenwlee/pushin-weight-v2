"""Pushin' Weight dashboard views — Django port (U7).

Replaces the Flask routes in x_monitor/dashboard.py and
x_monitor/_home_routes.py with Django ORM-powered views behind
the allauth login wall.

Start simple: multi-brand home, single-brand drill-down, JSON feed
and chart APIs. JS-heavy features (infinite scroll, live charts)
are progressively enhanced.
"""

from __future__ import annotations

import base64
import binascii
import json
import ipaddress
import logging
import re
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from threading import BoundedSemaphore, Lock
from time import monotonic
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from monitor.each_request_budget import (
    EachChartUnavailable, EachRequestBudget, bounded_each_request, current_budget,
)
from monitor.filter_constants import NO_PRODUCT_SIGNAL, UNCLASSIFIED
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.signing import BadSignature, dumps, loads, salted_hmac
from django.db import DatabaseError, connection, connections, transaction
from django.db.models import (
    Case,
    CharField,
    Count,
    Exists,
    F,
    FilteredRelation,
    IntegerField,
    Max,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Lower, NullIf, Trim
from django.db.models.lookups import Exact, In
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    JsonResponse,
)
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone as django_timezone
from django.utils.dateparse import parse_datetime
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext, override
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST

from core.classification_contract import (
    COMPATIBLE_TAXONOMY_VERSIONS,
    CONTRACT_VERSION,
    NATIONALISM_KEYS,
    canonicalize_taxonomy_key,
    taxonomy_crosswalk_rows,
)
from core.classification_labels import CLASSIFICATION_LABELS
from core.classification_readers import (
    read_brand_scalars_many,
)
from core.geolocation_readers import country_places, descendant_places
from core.geolocations import geolocation_label
from core.job_sources.registry import SOURCES as JOB_SOURCES
from core.models import (
    AudienceTopicLabel,
    AudienceTopicScheme,
    Brand,
    BrandAccount,
    Company,
    Geolocation,
    GeolocationPolicy,
    GeopoliticalModeLabel,
    JobListing,
    MaterializationState,
    NationalismLabel,
    NationalStanceLabel,
    Post,
    PostBrand,
    PostBrandAudienceTopic,
    PostBrandClassificationState,
    PostBrandDiscourse,
    PostBrandGeopoliticalMode,
    PostBrandProductLabel,
    PostBrandSignal,
    PostEnrichmentState,
    PostSynthesisRateLimitBucket,
    PostTypeLabel,
    PostUnsanctionedFlag,
    PostUntrackedBrandPromotion,
    ProductLabelLabel,
    ProductVerificationProposal,
    RoleLabel,
    SentimentKey,
    SentimentLabel,
    UntrackedBrandPromotionLabel,
)
from core.product_verification import ProductReviewError, decide_product_proposal
from core.product_vocabulary import product_type_choices
from core.u18a_activation import enabled_audience_topics
from core.u18a_activation import is_enabled as u18a_enabled
from monitor.country_flags import COUNTRY_FLAG_CODES, country_flag_symbol_id
from monitor.prepared_reader_components import (
    HOME_KINDS, LOCALES as PREPARED_LOCALES, ComponentKey, PreparedRecord, reader_store,
)
from x_monitor.translator import SOURCE_SCRIPT_TAGS, TRUSTED_SOURCE_LANGS, normalize_display_language, post_source_language

log = logging.getLogger(__name__)

# ============================================================================
# Constants ported from x_monitor/dashboard.py
# ============================================================================

APP_DISPLAY_NAME_ZH = "走个量"
APP_DISPLAY_NAME_EN = "Pushin' Weight"
APP_TITLE_ZH = "走个量Pushin'Weight"  # browser tab only

SUPPORTED_LOCALES: tuple[str, ...] = (
    "zh_cn",
    "zh-CN",
    "zh_hans",
    "ja",
    "ja-JP",
    "en",
)

_LOCALE_TO_COLUMN: dict[str, str] = {
    "en": "en",
    "zh-CN": "zh_cn",
    "zh_cn": "zh_cn",
    "zh_hans": "zh_cn",
    "ja": "ja",
    "ja-JP": "ja",
    "original": "__source__",
}

# Taxonomy keys — the dashboard exposes the current U18A vocabulary.  The
# readers below retain v1-v3 storage compatibility, but old rows do not grow
# fabricated v4 values merely because these controls exist.
_DASHBOARD_POST_TYPE_KEYS: tuple[str, ...] = (
    "releases_updates",
    "hands_on_usage",
    "results_analysis",
    "questions_requests",
    "advertising_marketing",
    "events",
    "opportunities",
    "job_listings",
    "personnel_changes",
    "opinions_reactions",
    "research_explanations",
    "business_finance",
    *(("news_reporting",) if u18a_enabled("news_reporting") else ()),
    "other",
)
_DASHBOARD_PRODUCT_LABEL_KEYS: tuple[str, ...] = (
    "bug",
    "complaint",
    "testimonial",
    "ideas_requests",
    *(("investigate_claim",) if u18a_enabled("investigate_claim") else ()),
)
_DASHBOARD_AUDIENCE_TOPIC_KEYS: tuple[str, ...] = enabled_audience_topics((
    "local_inference",
    "cost_performance",
    "model_distillation",
    "evals_benchmarks",
    "openness_license",
    "agents_tools",
    "api_developer_surface",
))
_DASHBOARD_GEOPOLITICAL_MODE_KEYS: tuple[str, ...] = (
    "reporting", "framework", "nationalism",
) if u18a_enabled("geopolitical") else ()
_DASHBOARD_NATIONAL_STANCE_KEYS: tuple[str, ...] = (
    NATIONALISM_KEYS if u18a_enabled("geopolitical") else ()
)
_DASHBOARD_UNTRACKED_PROMOTION_KEYS: tuple[str, ...] = (
    "general", "spam", "scam", "crypto", "unauthorized",
) if u18a_enabled("untracked_brand_promotions") else ()

_FILTER_UNCLASSIFIED = UNCLASSIFIED
_FILTER_NO_PRODUCT_SIGNAL = NO_PRODUCT_SIGNAL
_FILTER_NO_AUDIENCE_TOPIC = "__no_audience_topic__"
_HOME_RESIDUAL_KEYS: dict[str, frozenset[str]] = {
    "post_types": frozenset({"other", _FILTER_UNCLASSIFIED}),
    "role": frozenset({"other"}),
    "product_labels": frozenset({_FILTER_NO_PRODUCT_SIGNAL, _FILTER_UNCLASSIFIED}),
    "audience_topics": frozenset({_FILTER_NO_AUDIENCE_TOPIC, _FILTER_UNCLASSIFIED}),
    "sentiment": frozenset({_FILTER_UNCLASSIFIED}),
}
_HOME_FILTER_TAXONOMY_FAMILIES: dict[str, str] = {
    "post_types": "post_type",
    "product_labels": "product_label",
    "audience_topics": "audience_topic",
    "geopolitical_modes": "geopolitical_mode",
    "china_national_stance": "national_stance",
    "us_national_stance": "national_stance",
}
_HOME_TAXONOMY_FILTER_KEYS: dict[str, str] = {
    family: filter_key
    for filter_key, family in _HOME_FILTER_TAXONOMY_FAMILIES.items()
    if filter_key in {"post_types", "product_labels", "audience_topics"}
}
_HOME_RESIDUAL_LABELS: dict[str, tuple[str, str, str]] = {
    _FILTER_UNCLASSIFIED: ("Unclassified", "未分类", "未分類"),
    _FILTER_NO_PRODUCT_SIGNAL: ("No product signal", "无产品信号", "製品シグナルなし"),
    _FILTER_NO_AUDIENCE_TOPIC: ("No assigned topic", "未分配主题", "トピック未割当"),
}

_DASHBOARD_POST_TYPE_ALIASES: dict[str, str] = {
    "buzz_releases": "releases_updates",
    "performance_comparisons": "results_analysis",
    "results_evaluations": "results_analysis",
    "feedback_questions": "questions_requests",
    "event_announcement": "events",
    "events_opportunities": "events",
}

_DASHBOARD_ROLE_FILTER_KEYS: tuple[str, ...] = (
    "official", "staff", "community", "other",
)

_DASHBOARD_NATIONALISM_KEYS: tuple[str, ...] = NATIONALISM_KEYS

_DASHBOARD_LANG_FILTER_KEYS: tuple[str, ...] = (
    "en", "zh-hans", "ja", "es", "tr", "fr", "pt", "ko", "id", "ar", "pl",
    "undetected", "other", "zh",
)
_TRUSTED_SOURCE_LANGS = TRUSTED_SOURCE_LANGS
_post_language = post_source_language


def _post_language_expression(prefix=""):
    source = Lower(Trim(F(f"{prefix}lang")))
    return Coalesce(
        NullIf(F(f"{prefix}lang_detected"), Value("")),
        Case(
            When(In(source, _TRUSTED_SOURCE_LANGS), then=source),
            *(When(Exact(source, Value(tag)), then=Value(script)) for tag, script in SOURCE_SCRIPT_TAGS.items()),
            default=Value(None), output_field=CharField(),
        ),
        output_field=CharField(),
    )

_DASHBOARD_LANG_PERSISTED_VALUES: dict[str, str] = {
    "zh-hans": "zh-Hans",
}
_DASHBOARD_LANG_FILTER_KEYS_BY_PERSISTED_VALUE: dict[str, str] = {
    persisted_value: filter_key
    for filter_key, persisted_value in _DASHBOARD_LANG_PERSISTED_VALUES.items()
}
_DASHBOARD_LANG_KNOWN_PERSISTED_VALUES: tuple[str, ...] = tuple(
    _DASHBOARD_LANG_PERSISTED_VALUES.get(value, value)
    for value in _DASHBOARD_LANG_FILTER_KEYS
)

_DASHBOARD_LANG_DISPLAY_NAMES: dict[str, str] = {
    "en": "English",
    "zh": "中文",
    "zh-hans": "简体中文",
    "ja": "日本語",
    "es": "Español",
    "tr": "Türkçe",
    "fr": "Français",
    "pt": "Português",
    "ko": "한국어",
    "id": "Bahasa Indonesia",
    "ar": "العربية",
    "pl": "Polski",
    "undetected": "Undetected",
    "other": "Other",
}

_DASHBOARD_LANG_DISPLAY_NAMES_ZH_CN: dict[str, str] = {
    "en": "英语",
    "zh": "中文",
    "zh-hans": "简体中文",
    "ja": "日语",
    "es": "西班牙语",
    "tr": "土耳其语",
    "fr": "法语",
    "pt": "葡萄牙语",
    "ko": "韩语",
    "id": "印度尼西亚语",
    "ar": "阿拉伯语",
    "pl": "波兰语",
    "undetected": "未检测",
    "other": "其他",
}

# Presentation-only V22 lens. Brand has no open/closed schema field, and these
# four settled provider nicknames are the authored closed-model tier.
_HOME_CLOSED_BRAND_NICKNAMES: tuple[str, ...] = (
    "gemini", "gpt", "claude", "grok",
)

# Presentation order established by the chart. This is a priority list, not a
# selectable-brand allowlist: remaining eligible brands are appended
# alphabetically. Public homepage eligibility comes from configured tracking.
_HOME_CHART_BRAND_PRIORITY: tuple[str, ...] = (
    "llama",
    "deepseek",
    "qwen",
    "nemo_megatron",
    "minimax",
    "glm",
    "mimo",
    "moonshot_kimi",
    "inclusionai",
    "mistral",
    "stepfun",
    "ernie",
    "hunyuan",
    "doubao",
    "yi",
    "sensechat",
    "exaone",
    "kuaishou",
    "sakana_ai",
    "upstage",
    "chatglm",
    "gemma",
    "kwaiyii",
    "seed",
    "sensenova",
    "wenxin",
    "gemini",
    "gpt",
    "claude",
    "grok",
)
_HOME_CHART_BRAND_RANK = {
    nickname: index for index, nickname in enumerate(_HOME_CHART_BRAND_PRIORITY)
}

_DEFAULT_BRAND_ACCENT = "#9ca3af"


def _brand_projection_fields(
    brand: Brand | dict[str, Any],
    locale: str | None = None,
) -> dict[str, str]:
    """Return the single DB-backed identity projection used by live views."""
    def value(name: str) -> str | None:
        if isinstance(brand, dict):
            return brand.get(name)
        return getattr(brand, name, None)

    nickname = value("nickname") or ""
    fallback_name = value("display_name") or nickname
    display_name_en = value("display_name_en") or fallback_name
    display_name_zh_cn = value("display_name_zh_cn") or fallback_name
    display_name = (
        display_name_zh_cn
        if locale and _is_zh_locale(locale)
        else display_name_en
    )
    return {
        "nickname": nickname,
        "display_name": display_name,
        "display_name_en": display_name_en,
        "display_name_zh_cn": display_name_zh_cn,
        "accent_color": value("accent_color") or _DEFAULT_BRAND_ACCENT,
    }


def _home_chart_brand_sort_key(nickname: str) -> tuple[int, str]:
    return (
        _HOME_CHART_BRAND_RANK.get(nickname, len(_HOME_CHART_BRAND_RANK)),
        nickname,
    )


def _home_visible_brand_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep historical Step data while offering its canonical homepage choice."""
    if any(row["nickname"] == "stepfun" for row in rows):
        return [row for row in rows if row["nickname"] != "step"]
    return rows


def _tracked_home_brand_nicknames() -> tuple[str, ...]:
    from pathlib import Path

    from x_monitor.config import load_config

    config = load_config(Path(settings.BASE_DIR) / "config.yaml")
    return tuple(sorted(set(config.enabled_models)))


def _live_brand_projection(
    locale: str | None = None, *, tracked_only: bool = False,
) -> list[dict[str, str]]:
    """Load selectable homepage brands in the chart's presentation order."""
    queryset = Brand.objects.filter(is_sentinel=False)
    if tracked_only:
        queryset = queryset.filter(nickname__in=_tracked_home_brand_nicknames())
    brands = [
        _brand_projection_fields(brand, locale)
        for brand in queryset
    ]
    brands = _home_visible_brand_rows(brands)
    brands.sort(key=lambda brand: _home_chart_brand_sort_key(brand["nickname"]))
    return brands

ALLOWED_HOME_WINDOWS: tuple[int, ...] = (1, 7, 30, 365)
HOME_WINDOW_DEFAULT: int = 1  # U2 default: 24h window per plan § U2. Was 7; intentional AFTER change.
HOME_WINDOW_DEFAULT_BEFORE: int = 7  # pinned for Net B regression (BEFORE value, not used in code)
HOME_WINDOW_COOKIE: str = "home_window"

FEED_DEFAULT_LIMIT: int = 20
FEED_REQUEST_MAX: int = 100
BRAND_CHART_ROW_LIMIT: int = 500

_HOME_PULSE_CACHE_TTL_SECONDS = 60.0
_HOME_PULSE_CACHE: dict[int | tuple[int, tuple[str, ...]], tuple[float, dict[str, Any]]] = {}
_HOME_CHART_CACHE_MAX_ENTRIES = 64
_HOME_CHART_CACHE: OrderedDict[
    tuple[Any, ...], tuple[float, dict[str, Any]]
] = OrderedDict()
_HOME_PULSE_CACHE_LOCK = Lock()
_HOME_PULSE_WORKER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="home-pulse")
_HOME_PULSE_WORKER_SLOT = BoundedSemaphore(1)
_STAGING_REVIEW_CLOCK_CACHE: tuple[float, datetime] | None = None
_STAGING_REFRESH_RECEIPT_MARKER = "staging-refresh/v1"
_STAGING_REFRESH_POST_HORIZON = "posts.created_at"


def _staging_refresh_review_horizon() -> datetime | None:
    """Read the full-data cutoff recorded by the guarded staging refresh."""
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT shobj_description(oid, 'pg_database') "
                "FROM pg_database WHERE datname = current_database()"
            )
            row = cursor.fetchone()
        raw_comment = row[0] if row else None
        prefix = f"{_STAGING_REFRESH_RECEIPT_MARKER}:"
        if not isinstance(raw_comment, str) or not raw_comment.startswith(prefix):
            return None
        payload = json.loads(raw_comment.removeprefix(prefix))
        if not isinstance(payload, dict) or not (
            payload.get("kind") == "staging-refresh-receipt"
            and payload.get("state") == "active"
        ):
            return None
        receipt = payload.get("receipt")
        if not isinstance(receipt, dict):
            return None
        latest_timestamps = receipt.get("latest_timestamps")
        if not isinstance(latest_timestamps, dict):
            return None
        raw_horizon = latest_timestamps.get(_STAGING_REFRESH_POST_HORIZON)
        if raw_horizon is None:
            return None
        horizon = datetime.fromisoformat(raw_horizon)
        if horizon.tzinfo is None:
            return None
        return horizon + timedelta(microseconds=1)
    except (DatabaseError, json.JSONDecodeError, TypeError, ValueError):
        return None


def _dashboard_now() -> datetime:
    """Return wall time, or the copied-snapshot horizon for staging review."""
    if not settings.OLLIJA_STAGING_MODE:
        return django_timezone.now()

    global _STAGING_REVIEW_CLOCK_CACHE
    cache_now = monotonic()
    with _HOME_PULSE_CACHE_LOCK:
        cached = _STAGING_REVIEW_CLOCK_CACHE
        if cached and cache_now - cached[0] < _HOME_PULSE_CACHE_TTL_SECONDS:
            return cached[1]

    review_now = _staging_refresh_review_horizon()
    if review_now is None:
        latest = Post.objects.aggregate(latest=Max("created_at"))["latest"]
        # Local and pre-refresh staging databases have no durable receipt.
        review_now = (
            latest + timedelta(microseconds=1)
            if latest is not None
            else django_timezone.now()
        )
    with _HOME_PULSE_CACHE_LOCK:
        _STAGING_REVIEW_CLOCK_CACHE = (cache_now, review_now)
    return review_now


def _one_day_chart_end(at: datetime, coverage: dict[str, str] | None) -> datetime:
    """End the 1-day series at the latest closed five-minute boundary.

    Harvest coverage is still attached to the payload for context, but a stale
    or missing completed cycle must not freeze or empty the chart.
    """
    from monitor.harvest_coverage import closed_five_minute_boundary

    del coverage
    return closed_five_minute_boundary(at)


# ============================================================================
# Locale helpers
# ============================================================================


def _normalize_locale(locale: str | None) -> str:
    """Return a supported locale or 'en' (with a warning log) for unsupported."""
    if not locale:
        return "zh_cn"
    if locale.casefold() == "original":
        return "en"
    if locale.casefold() == "zh-hans":
        return "zh_hans"
    if locale.casefold() in {"ja-jp", "ja_jp"}:
        return "ja"
    for sup in SUPPORTED_LOCALES:
        if locale.casefold() == sup.casefold():
            return sup
    log.warning("unsupported display_locale %r; falling back to 'en'", locale)
    return "en"


def _is_zh_locale(locale: str) -> bool:
    """Whether a display-locale alias should render the Chinese v22 chrome."""
    return locale in {"zh_cn", "zh-CN", "zh_hans"}


def _is_ja_locale(locale: str) -> bool:
    return locale in {"ja", "ja-JP"}


def _synthesis_status_label(status: str, locale: str) -> str:
    if status == "ready":
        return ""
    if _is_ja_locale(locale):
        return {
            "failed": "分析を生成できませんでした",
            "cancelled": "分析リクエストは期限切れです",
        }.get(status, "分析を生成中")
    if _is_zh_locale(locale):
        return {
            "failed": "分析生成失败",
            "cancelled": "分析请求已过期",
        }.get(status, "正在生成分析")
    return {
        "failed": "Analysis failed",
        "cancelled": "Analysis request expired",
    }.get(status, "Analysis pending")


def _pretty_followers(count: int | None, locale: str = "en") -> str:
    """Keep English abbreviations; truncate Chinese/Japanese 万 and 亿/億."""
    if count is None:
        return ""
    if _is_zh_locale(locale) or _is_ja_locale(locale):
        if count < 10_000:
            return f"{count:,}"
        divisor, suffix = (100_000_000, "億" if _is_ja_locale(locale) else "亿") if count >= 100_000_000 else (10_000, "万")
        tenths = count * 10 // divisor
        return f"{tenths // 10}.{tenths % 10}{suffix}"
    if count >= 1_000_000:
        v = count / 1_000_000
        return f"{v:.1f}m" if v < 10 else f"{int(v)}m"
    if count >= 1_000:
        v = count / 1_000
        if v >= 100:
            return f"{int(v)}k"
        if v >= 10:
            return f"{v:.1f}k"
        return f"{v:.2f}k"
    return str(count)


def _feed_account_display_name(
    account_name: str | None,
    snapshot_name: str | None,
    handle: str | None,
) -> str:
    """Resolve the public feed identity without changing its handle-based link."""
    return account_name or snapshot_name or handle or "@unknown"


def _pick_translation(post: Any, locale: str) -> tuple[str | None, bool]:
    """Return (display_text, is_translated) for a post in the given locale.

    Returns (None, False) when no locale-appropriate translation exists.
    NO fallback to the source `text` -- the caller renders literal "NULL"
    for missing translations so data gaps are visible at a glance
    (see plan 2026-07-27-003).

    Accepts either a Post ORM instance or a dict with text/text_en/text_zh_cn keys.
    """
    column = _LOCALE_TO_COLUMN.get(locale, "en")
    if column == "__source__":
        # Under "original" the source IS the locale-appropriate translation;
        # no separate fallback to suppress (KTD4 of plan 2026-07-27-003).
        text = getattr(post, "text", None) if hasattr(post, "text") else post.get("text")
        return (text, False) if text else (None, False)
    if column == "zh_cn":
        translated = getattr(post, "text_zh_cn", None) if hasattr(post, "text_zh_cn") else post.get("text_zh_cn")
    elif column == "ja":
        translated = getattr(post, "text_ja", None) if hasattr(post, "text_ja") else post.get("text_ja")
    else:
        translated = getattr(post, "text_en", None) if hasattr(post, "text_en") else post.get("text_en")
    return (translated, True) if translated else (None, False)


# Family -> Django model class for label lookup.
_LABEL_MODEL_BY_FAMILY: dict[str, type] = {
    "post_type": PostTypeLabel,
    "product_label": ProductLabelLabel,
    "audience_topic": AudienceTopicLabel,
    "geopolitical_mode": GeopoliticalModeLabel,
    "national_stance": NationalStanceLabel,
    "sentiment": SentimentLabel,
    "nationalism": NationalismLabel,
    "role": RoleLabel,
    "untracked_brand_promotion": UntrackedBrandPromotionLabel,
}

_LABEL_ROW_KEY_BY_FAMILY: dict[str, str] = {
    "post_type": "post_type_id",
    "product_label": "product_label_id",
    "audience_topic": "concept__key",
    "geopolitical_mode": "geopolitical_mode_id",
    "national_stance": "national_stance_id",
    "sentiment": "sentiment_id",
    "nationalism": "nationalism_id",
    "role": "role_id",
    "untracked_brand_promotion": "untracked_brand_promotion_id",
}

# Lang-code lookup order. zh-cn (current seed) takes precedence over zh_cn
# (legacy seed). See KTD9.
_ZHCN_LANG_CODES: tuple[str, ...] = ("zh-cn", "zh_cn", "zh-hans")
_EN_LANG_CODES: tuple[str, ...] = ("en",)
_JA_LANG_CODES: tuple[str, ...] = ("ja",)

def _locale_to_lang_codes(locale: str) -> tuple[str, ...]:
    """Return the ordered tuple of lang codes to try for a display locale.

    `zh_cn` falls through zh-cn -> zh_cn -> zh-hans; `en` and `original`
    both fall through `en` (the source-text locale uses the original
    English-language label rows).
    """
    if locale in {"zh_cn", "zh-CN", "zh_hans"}:
        return _ZHCN_LANG_CODES
    if locale in {"ja", "ja-JP"}:
        return _JA_LANG_CODES
    return _EN_LANG_CODES


def _localize_classification_value(
    family: str,
    key: str | None,
    locale: str,
    label_cache: "dict[tuple[str, str, str], str]",
) -> "str | None":
    """Look up a localized label for a classification key.

    family: one of the dashboard's versioned label families.
    key: the raw DB taxonomy key (e.g. `hands_on_usage`), or None/empty.
    locale: the display locale (`zh_cn`, `en`, `original`).
    label_cache: a `{(family, key, lang)} -> label` dict built by
        `_build_label_cache`. Pre-fetched for the whole request so the
        loop below stays O(1) per call.

    Returns the resolved label, the canonical fallback label, or a humanized
    English key on an unknown miss. Returns None when `key` is None/empty so
    the caller can skip emission.
    """
    if not key:
        return None
    if family not in _LABEL_MODEL_BY_FAMILY:
        raise ValueError(
            f"Unknown classification family {family!r}; "
            f"expected one of {sorted(_LABEL_MODEL_BY_FAMILY)}"
        )
    for lang in _locale_to_lang_codes(locale):
        cached = label_cache.get((family, key, lang))
        if cached:
            return cached
    display_locale = (
        "zh-cn"
        if locale in {"zh_cn", "zh-CN", "zh_hans"}
        else "ja"
        if locale in {"ja", "ja-JP"}
        else "en"
    )
    canonical = CLASSIFICATION_LABELS.get(family, {}).get(key, {})
    if canonical.get(display_locale):
        return canonical[display_locale]
    if display_locale == "ja":
        log.warning("missing Japanese feed label: family=%s key=%s", family, key)
        return "翻訳未登録"
    if display_locale == "en":
        return key.replace("_", " ").replace("-", " ").title()
    return key


def _build_label_cache(
    keys_by_family: "dict[str, set[str]]",
    locale: str,
) -> "dict[tuple[str, str, str], str]":
    """Bulk-load label rows for the given keys across lang codes for a locale.

    One query per family across the locale's accepted language aliases.
    Returns a dict keyed by
    (family, key, lang) so the helper can iterate langs without re-querying.
    """
    cache: "dict[tuple[str, str, str], str]" = {}
    lang_codes = _locale_to_lang_codes(locale)
    for family, keys in keys_by_family.items():
        if not keys:
            continue
        model = _LABEL_MODEL_BY_FAMILY[family]
        row_key = _LABEL_ROW_KEY_BY_FAMILY[family]
        # AudienceTopicLabel stores its natural key one relation away through
        # the concept table; the other label families use a direct FK key.
        lookup = "concept__key" if family == "audience_topic" else row_key
        qs = model.objects.filter(
            **{f"{lookup}__in": list(keys)},
            lang__in=lang_codes,
        )
        if family == "audience_topic":
            scheme_key = "ai_audience_topics/v1"
            revision = AudienceTopicScheme.objects.filter(
                key=scheme_key
            ).values_list("revision", flat=True).first()
            if revision is None:
                continue
            qs = qs.filter(
                concept__scheme_id=scheme_key,
                revision=revision,
            )
        qs = qs.values(row_key, "lang", "label")
        for row in qs:
            cache[(family, row[row_key], row["lang"])] = row["label"]
    return cache


_DASHBOARD_FILTER_CACHE_TTL_SECONDS = 300
_DASHBOARD_FILTER_CACHE_KEYS: set[str] = set()
_DASHBOARD_FILTER_CACHE_LOCK = Lock()


def _dashboard_filter_entries(
    locale: str,
    sentiment_keys: list[str],
) -> dict[str, list[dict[str, Any]]]:
    """Project stable filter keys to request-localized display labels."""
    cache_key = f"home:dashboard-filter-entries:v1:{locale}:{','.join(sentiment_keys)}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    keys_by_family = {
        "product_label": set(_DASHBOARD_PRODUCT_LABEL_KEYS),
        "post_type": set(_DASHBOARD_POST_TYPE_KEYS),
        "audience_topic": set(_DASHBOARD_AUDIENCE_TOPIC_KEYS),
        "geopolitical_mode": set(_DASHBOARD_GEOPOLITICAL_MODE_KEYS),
        "national_stance": set(_DASHBOARD_NATIONAL_STANCE_KEYS),
        "untracked_brand_promotion": set(_DASHBOARD_UNTRACKED_PROMOTION_KEYS),
        "role": set(_DASHBOARD_ROLE_FILTER_KEYS[:3]),
        "sentiment": set(sentiment_keys),
        "nationalism": set(_DASHBOARD_NATIONALISM_KEYS),
    }
    label_cache = _build_label_cache(keys_by_family, locale)
    use_zh = _is_zh_locale(locale)
    use_ja = _is_ja_locale(locale)

    def localized(family: str, keys: tuple[str, ...] | list[str]) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for key in keys:
            if family == "role" and key == "other":
                label = "其他" if use_zh else "その他" if use_ja else "Other"
            else:
                label = _localize_classification_value(
                    family, key, locale, label_cache
                ) or key
            entries.append({
                "key": key,
                "label": label,
                "residual": key in _HOME_RESIDUAL_KEYS.get(
                    _HOME_TAXONOMY_FILTER_KEYS.get(family, family),
                    frozenset(),
                ),
            })
        return entries

    def residual_entry(key: str) -> dict[str, Any]:
        en, zh, ja = _HOME_RESIDUAL_LABELS[key]
        return {
            "key": key,
            "label": zh if use_zh else ja if use_ja else en,
            "residual": True,
        }

    lang_names = (
        _DASHBOARD_LANG_DISPLAY_NAMES_ZH_CN
        if use_zh
        else _DASHBOARD_LANG_DISPLAY_NAMES
    )
    result = {
        "product_label_entries": [
            {
                **entry,
                "help": (
                    "可能误导；需要审核"
                    if use_zh and entry["key"] == "misinformation"
                    else "Potentially misleading; requires review"
                    if entry["key"] == "misinformation"
                    else ""
                ),
            }
            for entry in localized("product_label", _DASHBOARD_PRODUCT_LABEL_KEYS)
        ] + [
            residual_entry(_FILTER_NO_PRODUCT_SIGNAL),
            residual_entry(_FILTER_UNCLASSIFIED),
        ],
        "post_type_entries": localized("post_type", _DASHBOARD_POST_TYPE_KEYS) + [
            residual_entry(_FILTER_UNCLASSIFIED),
        ],
        "audience_topic_entries": localized(
            "audience_topic", _DASHBOARD_AUDIENCE_TOPIC_KEYS
        ) + [
            residual_entry(_FILTER_NO_AUDIENCE_TOPIC),
            residual_entry(_FILTER_UNCLASSIFIED),
        ],
        "geopolitical_mode_entries": localized(
            "geopolitical_mode", _DASHBOARD_GEOPOLITICAL_MODE_KEYS
        ),
        "national_stance_entries": localized(
            "national_stance", _DASHBOARD_NATIONAL_STANCE_KEYS
        ),
        "untracked_brand_promotion_entries": localized(
            "untracked_brand_promotion", _DASHBOARD_UNTRACKED_PROMOTION_KEYS
        ),
        "role_entries": localized("role", _DASHBOARD_ROLE_FILTER_KEYS),
        "lang_entries": [
            {"key": key, "label": lang_names.get(key, key)}
            for key in _DASHBOARD_LANG_FILTER_KEYS
        ],
        "sentiment_entries": localized("sentiment", sentiment_keys) + [
            residual_entry(_FILTER_UNCLASSIFIED),
        ],
        "nationalism_entries": localized(
            "nationalism", _DASHBOARD_NATIONALISM_KEYS
        ),
    }
    cache.set(cache_key, result, timeout=_DASHBOARD_FILTER_CACHE_TTL_SECONDS)
    with _DASHBOARD_FILTER_CACHE_LOCK:
        _DASHBOARD_FILTER_CACHE_KEYS.add(cache_key)
    return result


def _resolve_locale(request: HttpRequest, *, persist: bool = True) -> str:
    """Read display locale from cookie or Django's active language.

    Priority: ?locale= query param > locale cookie > Django language > 'zh_cn'.
    Also activates Django's translation engine so {% trans %} tags resolve
    correctly for the current request.
    """
    from django.utils import translation

    locale = request.GET.get("locale") or request.COOKIES.get("locale")
    if locale:
        normalized = _normalize_locale(locale)
    else:
        lang = translation.get_language()
        if lang and lang != "en":
            normalized = _normalize_locale(lang)
        else:
            normalized = "zh_cn"
    django_code = {
        "zh_cn": "zh-hans",
        "zh-CN": "zh-hans",
        "zh_hans": "zh-hans",
        "en": "en",
        "ja": "ja",
        "ja-JP": "ja",
    }.get(normalized, "en")
    translation.activate(django_code)
    if persist and hasattr(request, "session"):
        request.session["_language"] = django_code
    return normalized


def _resolve_home_window(request: HttpRequest, *, allow_cookie: bool = True) -> int:
    """Read the home window from filter state, cookie, or default."""
    # Check filters JSON first (JS-driven updates)
    filters_raw = request.GET.get("filters")
    if filters_raw:
        try:
            filters = json.loads(filters_raw)
            if isinstance(filters, dict) and "window" in filters:
                n = int(filters["window"])
                if n in ALLOWED_HOME_WINDOWS:
                    return n
        except (ValueError, TypeError):
            pass
    # Shareable direct-query form. The complete filter payload above remains
    # the normal browser path, but a valid explicit window wins over cookies.
    try:
        direct_window = int(request.GET.get("window", ""))
    except (TypeError, ValueError):
        direct_window = None
    if direct_window in ALLOWED_HOME_WINDOWS:
        return direct_window
    if not allow_cookie:
        return HOME_WINDOW_DEFAULT
    # Fall back to cookie
    raw = request.COOKIES.get(HOME_WINDOW_COOKIE)
    if raw is None:
        return HOME_WINDOW_DEFAULT
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return HOME_WINDOW_DEFAULT
    if n not in ALLOWED_HOME_WINDOWS:
        return HOME_WINDOW_DEFAULT
    return n


# ============================================================================
# Post query helpers
# ============================================================================


def _get_posts_for_brand(
    brand_nickname: str,
    window_days: int | None = None,
    limit: int | None = None,
) -> QuerySet:
    """Return a QuerySet of Posts associated with a brand, ordered by recency.

    Uses the posts_brands junction table. Posts are de-duplicated (one post
    can belong to multiple brands, but we return each post once per brand
    scope).
    """
    cutoff = None
    if window_days:
        cutoff = _dashboard_now() - timedelta(days=window_days)

    qs = Post.objects.filter(
        brands__brand__nickname=brand_nickname,
    ).distinct().order_by("-created_at")

    if cutoff:
        qs = qs.filter(created_at__gte=cutoff)
    if limit:
        qs = qs[:limit]
    return qs


def _get_feed_posts(
    window_days: int | None = None,
    brand_nickname: str | None = None,
    limit: int = FEED_DEFAULT_LIMIT,
    created_at_start: datetime | None = None,
    created_at_end: datetime | None = None,
    now: datetime | None = None,
) -> QuerySet:
    """Return a QuerySet of Posts for the feed view, with brand and account prefetching.

    Args:
        window_days: optional time window filter
        brand_nickname: optional single-brand scope
        limit: max rows to return
        created_at_start: optional inclusive lower bound
        created_at_end: optional exclusive upper bound
    """
    cutoff = None
    if window_days:
        cutoff = (now or _dashboard_now()) - timedelta(days=window_days)

    qs = (
        Post.objects.select_related("author")
        .prefetch_related(
            Prefetch(
                "brands",
                queryset=PostBrand.objects.select_related("brand"),
            ),
        )
    )

    if created_at_start is not None:
        qs = qs.filter(created_at__gte=created_at_start)
    if created_at_end is not None:
        qs = qs.filter(created_at__lt=created_at_end)
    if cutoff and created_at_start is None and created_at_end is None:
        qs = qs.filter(created_at__gte=cutoff)
    if brand_nickname:
        qs = qs.filter(brands__brand__nickname=brand_nickname).distinct()

    return qs.order_by("-created_at")[:limit]


# ============================================================================
# Wire serialization (mirrors _feed_row_to_wire from dashboard.py)
# ============================================================================


def _avatar_initials(handle: str) -> str:
    """Derive 1-2 char avatar initials from an X handle."""
    h = (handle or "").lstrip("@").strip()
    if not h:
        return "?"
    chars = [c for c in h if c.isalnum()]
    if not chars:
        return "?"
    if len(chars) == 1:
        return chars[0].upper()
    return (chars[0] + chars[1]).upper()


def _avatar_color(handle: str) -> str:
    """Stable per-handle avatar background color (HSL hash)."""
    h = (handle or "").lstrip("@").strip().lower()
    if not h:
        return "hsl(0, 0%, 50%)"
    n = 5381
    for ch in h:
        n = ((n << 5) + n) + ord(ch)
        n &= 0xFFFFFFFF
    hue = n % 360
    return f"hsl({hue}, 55%, 45%)"


def _follower_bin(count: int | None) -> str:
    """Return the public-feed follower glyph bucket for a raw count."""
    followers = max(0, int(count or 0))
    if followers < 1_000:
        return "0-1k"
    if followers < 10_000:
        return "1k-10k"
    if followers < 50_000:
        return "10k-50k"
    return "50k-plus"


def _engagement_pretty(followers: int, likes: int, rts: int, replies: int) -> dict[str, str]:
    """Compact pretty-print for engagement counters (128.4k / 1.2k / 340 / 89)."""
    def _fmt(n) -> str:
        if n is None:
            return ""
        n = int(n)
        if n < 1000:
            return str(n)
        for unit, threshold in (("M", 1_000_000), ("k", 1000)):
            if n >= threshold:
                v = n / threshold
                return f"{v:.1f}{unit}"
        return str(n)
    return {
        "followers": _fmt(followers),
        "likes": _fmt(likes),
        "retweets": _fmt(rts),
        "replies": _fmt(replies),
    }


def _feed_relative_age(when, now=None) -> str:
    """Pretty relative age for feed row meta (e.g. "12m" / "2h" / "Mon DD").

    Mirrors the mockup pattern: <24h → "Nm" / "Nh"; <7d → weekday short;
    same year → "Mon DD"; older → "Mon DD YYYY".
    """
    if not when:
        return ""
    from datetime import datetime as _dt
    if isinstance(when, str):
        try:
            when = _dt.fromisoformat(when.replace("Z", "+00:00"))
        except ValueError:
            return ""
    if not isinstance(when, _dt):
        return ""
    n = now or _dt.now(when.tzinfo) if when.tzinfo else _dt.now()
    delta = int((n - when).total_seconds())
    if delta < 0:
        return "just now"
    if delta < 60:
        return "just now"
    if delta < 60 * 60:
        return f"{delta // 60}m"
    if delta < 60 * 60 * 24:
        return f"{delta // 3600}h"
    if delta < 60 * 60 * 24 * 7:
        return when.strftime("%a")
    if n.year == when.year:
        return when.strftime("%b %-d") if hasattr(when, "strftime") else when.strftime("%b %d")
    return when.strftime("%b %-d %Y") if hasattr(when, "strftime") else when.strftime("%b %d %Y")


def _feed_abs_stamp(
    when,
    tz_mode: str = "local",
    now: datetime | None = None,
    locale: str = "en",
) -> str:
    """Locale-aware absolute HH:MM fallback; empty when at least 24h old."""
    if not when:
        return ""
    from datetime import datetime as _dt
    if isinstance(when, str):
        try:
            when = _dt.fromisoformat(when.replace("Z", "+00:00"))
        except ValueError:
            return ""
    if not isinstance(when, _dt):
        return ""
    current = now or (_dt.now(when.tzinfo) if when.tzinfo else _dt.now())
    delta = int((current - when).total_seconds())
    if delta >= 60 * 60 * 24:
        return ""
    if tz_mode == "ca":
        from zoneinfo import ZoneInfo
        try:
            t = when.astimezone(ZoneInfo("America/Los_Angeles"))
            return f"({t.strftime('%H:%M')} CA)"
        except Exception:
            pass
    label = "現地" if _is_ja_locale(locale) else "本地" if _is_zh_locale(locale) else "local"
    return f"({when.strftime('%H:%M')} {label})"


def _feed_signal_keys(
    classifications: dict[str, dict[str, Any]],
) -> tuple[list[str], list[str], list[str], str, str]:
    """Flatten per-brand classifications into feed-row signal keys.

    Returns sentiment, post-type, product-label, and nationalism keys used by
    the JS signal-painter to populate the .sig-* rows. Order is stable
    (SENT_ORDER / TYPE_ORDER).
    """
    sent_order = ["positive", "neutral", "negative", "mixed"]
    type_order = list(_DASHBOARD_POST_TYPE_KEYS)
    product_order = list(_DASHBOARD_PRODUCT_LABEL_KEYS)
    sents: set[str] = set()
    types: set[str] = set()
    products: set[str] = set()
    cn_keys: set[str] = set()
    us_keys: set[str] = set()
    for cls in classifications.values():
        for v in (cls.get("sentiments") or []):
            k = (v.get("key") if isinstance(v, dict) else v) if v else None
            if k:
                sents.add(k)
        for v in (cls.get("post_types") or []):
            k = (v.get("key") if isinstance(v, dict) else v) if v else None
            if k:
                canonical = _dashboard_canonical_key("post_type", str(k))
                if canonical is not None:
                    types.add(canonical)
        for v in (cls.get("product_labels") or []):
            k = (v.get("key") if isinstance(v, dict) else v) if v else None
            if k:
                canonical = _dashboard_canonical_key("product_label", str(k))
                if canonical is not None:
                    products.add(canonical)
        # Current v4 national stance owns the current display slot.  Legacy
        # v1-v3 nationalism remains available to inspection consumers below,
        # but is never mislabeled as a current stance.
        cn = (
            cls.get("china_national_stance")
            if cls.get("china_national_stance_status") == "available"
            else cls.get("cn_nationalism")
        )
        if cn:
            k = (cn.get("key") if isinstance(cn, dict) else cn) if cn else None
            if k and k != "none":
                cn_keys.add(k)
        us = (
            cls.get("us_national_stance")
            if cls.get("us_national_stance_status") == "available"
            else cls.get("us_nationalism")
        )
        if us:
            k = (us.get("key") if isinstance(us, dict) else us) if us else None
            if k and k != "none":
                us_keys.add(k)
    sent_list = [k for k in sent_order if k in sents]
    for k in sorted(sents):
        if k not in sent_list:
            sent_list.append(k)
    type_list = [k for k in type_order if k in types]
    for k in sorted(types):
        if k not in type_list:
            type_list.append(k)
    product_list = [k for k in product_order if k in products]
    for k in sorted(products):
        if k not in product_list:
            product_list.append(k)
    nat_cn = sorted(cn_keys)[0] if cn_keys else ""
    nat_us = sorted(us_keys)[0] if us_keys else ""
    return sent_list, type_list, product_list, nat_cn, nat_us


def _feed_tint_class(sentiment_keys: list[str]) -> str:
    """Map sentiment keys → mockup tint class on .feed-row-shell."""
    s = set(sentiment_keys)
    has_p = "positive" in s
    has_n = "negative" in s
    has_m = "mixed" in s
    if has_p and has_n and has_m:
        return "tint-pos-neg-mixed"
    if has_p and has_n:
        return "tint-pos-neg"
    if has_p and has_m:
        return "tint-pos-mixed"
    if has_n and has_m:
        return "tint-neg-mixed"
    if has_p:
        return "tint-positive"
    if has_n:
        return "tint-negative"
    if has_m:
        return "tint-mixed"
    return "tint-neutral"


def _enrichment_status(
    translation_status: str | None,
    classification_status: str | None,
    translation_requested: bool = True,
) -> str:
    """Collapse the two durable stages into one additive feed state."""
    statuses = {translation_status if translation_requested else "succeeded", classification_status}
    if PostEnrichmentState.Status.FAILED in statuses:
        return PostEnrichmentState.Status.FAILED
    if statuses == {PostEnrichmentState.Status.SUCCEEDED}:
        return PostEnrichmentState.Status.SUCCEEDED
    return PostEnrichmentState.Status.PENDING


def _feed_axes_complete_post_ids(post_ids: list[str], *, brand_pairs=None, state_rows=None) -> set[str]:
    """Identify posts whose selected judgments explicitly saved the feed axes."""
    if not post_ids:
        return set()
    from core.classification_contract import (
        COMPRESSED_CLASSIFIER_PREVIOUS_REVISIONS,
        COMPRESSED_CLASSIFIER_REVISIONS,
        COMPRESSED_CLASSIFIER_IDENTITY_REVISIONS,
        COMPRESSED_CLASSIFIER_PROMOTION_REVISIONS,
    )

    expected: dict[str, set[str]] = defaultdict(set)
    actual: dict[str, set[str]] = defaultdict(set)
    if brand_pairs is None:
        brand_pairs = PostBrand.objects.filter(post_id__in=post_ids).values_list("post_id", "brand_id")
    if state_rows is None:
        state_rows = PostBrandClassificationState.objects.filter(post_id__in=post_ids).values(
            "post_id", "brand_id", "selected_final_judgment__changes_json",
            "selected_final_judgment__prompt_version", "selected_final_judgment__validation_state",
        )
    selected_ids = set(post_ids)
    for post_id, brand_id in brand_pairs:
        if str(post_id) not in selected_ids:
            continue
        expected[str(post_id)].add(str(brand_id))
    # The preceding production release saved feed-only results without a
    # marker; its validated combined final lacks a release output manifest.
    for row in state_rows:
        post_id = str(row["post_id"])
        if post_id not in selected_ids:
            continue
        changes = row["selected_final_judgment__changes_json"]
        if not isinstance(changes, dict):
            continue
        earlier_feed_only = (
            row["selected_final_judgment__prompt_version"] in {
                COMPRESSED_CLASSIFIER_PREVIOUS_REVISIONS[2], COMPRESSED_CLASSIFIER_IDENTITY_REVISIONS[2],
                COMPRESSED_CLASSIFIER_PROMOTION_REVISIONS[2], COMPRESSED_CLASSIFIER_REVISIONS[2],
            }
            and row["selected_final_judgment__validation_state"] == "validated"
            and "release_output" not in changes
        )
        if changes.get("feed_axes_complete") is True or earlier_feed_only:
            actual[post_id].add(str(row["brand_id"]))
    return {post_id for post_id, brands in expected.items() if brands and brands <= actual[post_id]}


def _enrichment_status_label(status: str, locale: str) -> str:
    """Return compact accessible copy without changing the feed layout."""
    if status == PostEnrichmentState.Status.PENDING:
        return "補完処理を待っています" if _is_ja_locale(locale) else "补充处理中" if _is_zh_locale(locale) else "enrichment pending"
    if status == PostEnrichmentState.Status.FAILED:
        return "補完処理に失敗しました" if _is_ja_locale(locale) else "补充失败" if _is_zh_locale(locale) else "enrichment failed"
    return ""


def _classification_status_label(status: str, locale: str) -> str:
    """Name semantic classification state without turning unknown into Other."""
    if status in {"pending", "context_missing"}:
        return ""
    labels = {
        "classified": ("已分类", "Classified", "分類済み"),
        "failed": ("分类失败", "Failed", "分類に失敗"),
        "historical_untyped": ("历史记录", "Historical", "過去の投稿"),
        "stale": ("已过期", "Stale", "期限切れ"),
    }
    zh_label, en_label, ja_label = labels.get(status, (status, status, "翻訳未登録"))
    return ja_label if _is_ja_locale(locale) else zh_label if _is_zh_locale(locale) else en_label


# Frozen 2026-09-28 production 72-hour first-attempt means. See the checked-in
# pending-processing-time-baseline receipt; never query these on a feed request.
_FIRST_ATTEMPT_PROCESSING_MINUTES = {
    "translation": 5,
    "classification": 15,
    "analysis": 1,
}


def _enrichment_stage_states(state: dict[str, Any], now: datetime, *, feed_axes_complete: bool = False) -> dict[str, tuple[str, int]]:
    active = bool(state["claim_owner"] and state["claim_expires_at"] and state["claim_expires_at"] > now)
    return {
        stage: (
            "not_requested" if stage == "translation" and not state.get("translation_requested", True) else "succeeded" if stage == "classification" and feed_axes_complete else "processing" if active and state[f"{stage}_status"] == "pending" else state[f"{stage}_status"],
            state[f"{stage}_attempts"],
        )
        for stage in ("translation", "classification")
    }


def _processing_badges(post: dict[str, Any], locale: str) -> list[dict[str, str]]:
    """Project all queued work into one indicator, preserving terminal failures."""
    names = {
        "en": {"translation": "Translation", "classification": "Classification", "analysis": "Analysis"},
        "zh": {"translation": "翻译", "classification": "分类", "analysis": "分析"},
        "ja": {"translation": "翻訳", "classification": "分類", "analysis": "分析"},
    }
    messages = {
        "en": "{name} failed. No more attempts are scheduled.",
        "zh": "{name}失败。不会再重试。",
        "ja": "{name}に失敗しました。再試行の予定はありません。",
    }
    language = "ja" if _is_ja_locale(locale) else "zh" if _is_zh_locale(locale) else "en"
    pending_names = {
        "en": {"translation": "translation", "classification": "analysis", "analysis": "commentary"},
        "zh": {"translation": "翻译", "classification": "分析", "analysis": "评论"},
        "ja": {"translation": "翻訳", "classification": "分析", "analysis": "解説"},
    }

    badges: list[dict[str, str]] = []
    pending: set[str] = set()
    retry_notes: dict[str, str] = {}
    language_pending = _language_undetected(post.get("effective_language", post.get("lang_detected")))

    def append(process: str, state: str, attempts: int = 0) -> None:
        if state not in {"pending", "processing", "failed"}:
            return
        if state != "failed":
            pending.add(process)
            if attempts > (1 if state == "processing" else 0):
                name = pending_names[language][process]
                if language == "ja":
                    retry_notes[process] = name + ("を再試行しています。" if state == "processing" else "は再試行待ちです。")
                elif language == "zh":
                    retry_notes[process] = f"正在重试{name}。" if state == "processing" else f"{name}等待重试。"
                else:
                    retry_notes[process] = name.capitalize() + (" is being retried." if state == "processing" else " is queued for another attempt.")
            return
        message = messages[language].format(name=names[language][process])
        badges.append({"process": process, "state": "failed", "message": message})

    for process, (state, attempts) in post.get("enrichment_stages", {}).items():
        if process in {"translation", "classification"}:
            append(process, state, attempts)
    synthesis_status = post.get("synthesis_status")
    if not post.get("synthesis_expired") or synthesis_status == "failed":
        append("analysis", synthesis_status, post.get("synthesis_attempts", 0))
    if pending:
        language_marker = language_pending and "translation" in pending
        ordered = [pending_names[language][key] for key in ("translation", "classification", "analysis") if key in pending]
        if language_marker:
            ordered.insert(0, {"en": "language", "zh": "语言", "ja": "言語"}[language])
        estimates = [_FIRST_ATTEMPT_PROCESSING_MINUTES[key] for key in pending]
        low, high = min(estimates), max(estimates)
        range_separator = "〜" if language == "ja" else "-"
        minutes = str(low) if low == high else f"{low}{range_separator}{high}"
        if language == "en":
            joined = ordered[0] if len(ordered) == 1 else " and ".join([", ".join(ordered[:-1]), ordered[-1]])
            message = joined.capitalize() + f" pending ({minutes} min. est.)"
        elif language == "zh":
            joined = ordered[0] if len(ordered) == 1 else "、".join(ordered[:-1]) + "和" + ordered[-1]
            message = joined + f"待处理（预计{minutes}分钟）"
        else:
            message = "・".join(ordered) + f"待ち（目安{minutes}分）"
        notes = [retry_notes[key] for key in ("translation", "classification", "analysis") if key in retry_notes]
        if notes:
            message += (". " + " ".join(notes)) if language == "en" else ("。" + "".join(notes))
        badges.insert(0,
                      {"process": "pending", "state": "pending", "message": message,
                       "position": "language" if language_marker else "meta"})
    return badges


_DISPLAY_ROLE_PRECEDENCE = ("official", "staff", "community")


def _display_role_key(role_keys: Any) -> str | None:
    """Choose one compact badge without changing multi-role filter semantics."""
    if isinstance(role_keys, str):
        candidates = {role_keys}
    else:
        candidates = {key for key in (role_keys or []) if isinstance(key, str)}
    return next((key for key in _DISPLAY_ROLE_PRECEDENCE if key in candidates), None)


def _display_role_label(
    role_key: str | None,
    locale: str,
    label_cache: dict[tuple[str, str, str], str],
) -> str:
    if not role_key:
        return ""
    localized = _localize_classification_value("role", role_key, locale, label_cache)
    if localized and localized != role_key:
        return localized
    fallback = {
        "official": ("官方", "Official", "公式"),
        "staff": ("员工", "Staff", "社員"),
        "community": ("社区", "Community", "コミュニティ"),
    }
    zh_label, en_label, ja_label = fallback[role_key]
    return ja_label if _is_ja_locale(locale) else zh_label if _is_zh_locale(locale) else en_label




def _geography_accessible_label(label: str, locale: str) -> str:
    language = "ja" if _is_ja_locale(locale) else "zh-hans" if _is_zh_locale(locale) else "en"
    with override(language):
        return gettext("X reports this account is based in %(place)s") % {
            "place": label
        }


def _compact_language_display(lang_detected: str | None, locale: str) -> str:
    """Project persisted language metadata without guessing from post text."""

    normalized = normalize_display_language(lang_detected)
    use_zh = _is_zh_locale(locale)
    if not normalized or normalized == "other":
        return "未检测" if use_zh else "undetected"
    return normalized


def _language_undetected(lang_detected: str | None) -> bool:
    return normalize_display_language(lang_detected) in {None, "other"}


def _language_inspection(stages: dict[str, tuple[str, int]], locale: str) -> str:
    translation = stages.get("translation", ("", 0))[0]
    if _is_ja_locale(locale):
        return "言語判定を待っています" if translation in {"pending", "processing"} else "言語を判定できませんでした" if translation == "failed" else "言語は未判定です"
    if _is_zh_locale(locale):
        return "语言检测待处理" if translation in {"pending", "processing"} else "语言检测失败" if translation == "failed" else "语言未检测"
    return "Language detection pending" if translation in {"pending", "processing"} else "Language detection failed" if translation == "failed" else "Language undetected"


_LEADING_REGION_COMPOUND_DIRECTION = re.compile(
    r"^(north(?:ern)?|south(?:ern)?)[ -]?(east(?:ern)?|west(?:ern)?)(?:[ -]+)?",
    re.IGNORECASE,
)
_LEADING_REGION_SINGLE_DIRECTION = re.compile(
    r"^(north(?:ern)?|south(?:ern)?|east(?:ern)?|west(?:ern)?)(?:[ -]+)?",
    re.IGNORECASE,
)


def _compact_region_label(label: str, locale: str) -> str:
    """Abbreviate only the leading direction in English region display text."""

    if _is_zh_locale(locale) or _is_ja_locale(locale):
        return label

    compound = _LEADING_REGION_COMPOUND_DIRECTION.match(label)
    if compound:
        first = "N" if compound.group(1).casefold().startswith("north") else "S"
        second = "E" if compound.group(2).casefold().startswith("east") else "W"
        return f"{first}{second} {label[compound.end():]}".rstrip()

    single = _LEADING_REGION_SINGLE_DIRECTION.match(label)
    if single:
        direction = {
            "north": "N",
            "south": "S",
            "east": "E",
            "west": "W",
        }
        stem = next(
            abbreviation
            for prefix, abbreviation in direction.items()
            if single.group(1).casefold().startswith(prefix)
        )
        return f"{stem} {label[single.end():]}".rstrip()
    return label




def _feed_geography_wire(place: Geolocation | None, locale: str) -> dict[str, Any] | None:
    """Render one selected local place using its current display policy."""
    if not isinstance(place, Geolocation):
        return None
    language = "ja" if _is_ja_locale(locale) else "zh-Hans" if _is_zh_locale(locale) else "en"
    label = geolocation_label(place, language)
    if not label:
        return None
    policy = place.current_policy
    parent = policy.display_parent if policy else None
    relationship = GeolocationPolicy.DisplayRelationship(policy.display_relationship).name.lower() if policy and policy.display_relationship else ""
    result = {
        "geolocation_id": place.pk,
        "kind": "region", "label": label,
        "accessible_label": _geography_accessible_label(label, locale),
        "flags": [], "text": label, "relationship_type": relationship,
    }

    def flag(target):
        if target is None:
            return None
        symbol = country_flag_symbol_id(target.iso2_country_code)
        name = geolocation_label(target, language)
        if not symbol or not name:
            return None
        # The ISO code selects a static flag asset only. Identity is the local ID.
        return {"geolocation_id": target.pk, "code": target.iso2_country_code,
                "symbol_id": symbol, "label": name}

    if policy and policy.flag_mode == GeolocationPolicy.FlagMode.HIDDEN:
        return result
    if policy and policy.flag_mode == GeolocationPolicy.FlagMode.DISPLAY_PARENT:
        parent_flag = flag(parent)
        if parent_flag:
            result.update(kind="labelled_parent", flags=[parent_flag])
        if policy.label_mode == GeolocationPolicy.LabelMode.CODE_AND_NAME and place.iso2_country_code:
            result["text"] = f"{place.iso2_country_code} · {label}"
        return result
    if place.place_kind == Geolocation.Kind.COUNTRY_AREA:
        child_flag = flag(place)
        parent_flag = flag(parent)
        if child_flag:
            result.update(kind="hierarchy" if parent_flag else "country", text="",
                          flags=([parent_flag] if parent_flag else []) + [child_flag])
    elif place.place_kind in {Geolocation.Kind.REGION, Geolocation.Kind.CONTINENT}:
        result["text"] = _compact_region_label(label, locale)
    return result


def _feed_geography_sources(posts: QuerySet | list[Any]) -> dict[str, Geolocation]:
    """Bulk-read current based-in claims and their policy/name records by ID."""
    account_places = {
        post.author_id: post.author.based_in_location_id
        for post in posts
        if getattr(post, "author_id", None) and getattr(post, "author", None)
        and post.author.based_in_location_id
    }
    places = Geolocation.objects.filter(pk__in=set(account_places.values())).select_related(
        "current_policy__display_parent",
    ).prefetch_related("alternate_names", "current_policy__display_parent__alternate_names").in_bulk()
    return {account_id: places[place_id] for account_id, place_id in account_places.items() if place_id in places}


def _feed_signal_inspections(
    classifications: dict[str, dict[str, Any]],
    brands: list[dict[str, Any]],
    locale: str,
    *,
    unsanctioned: bool,
) -> dict[str, dict[str, list[dict[str, str]]]]:
    """Keep every brand contributor behind each deduplicated visual signal."""

    use_zh = _is_zh_locale(locale)
    use_ja = _is_ja_locale(locale)
    family_copy = {
        "sentiment": ("Sentiment", "情感", "感情"),
        "post_type": ("Post Type", "帖子类型", "投稿の種類"),
        "product_label": ("Product signal", "产品信号", "製品シグナル"),
        "nat_cn": ("China national stance", "中国国家立场", "中国に対する立場"),
        "nat_us": ("U.S. national stance", "美国国家立场", "米国に対する立場"),
        "legacy_nat_cn": ("Legacy China nationalism", "旧版中国民族主义", "旧分類の中国ナショナリズム"),
        "legacy_nat_us": ("Legacy U.S. nationalism", "旧版美国民族主义", "旧分類の米国ナショナリズム"),
        "audience_topic": ("Audience Topic", "受众主题", "読者の関心分野"),
        "geopolitical_mode": ("Geopolitical mode", "地缘政治模式", "地政学的な論調"),
        "classification_status": ("Classification status", "分类状态", "分類状態"),
    }
    family_labels = {key: copy[2 if use_ja else 1 if use_zh else 0]
                     for key, copy in family_copy.items()}
    brand_names: dict[str, str] = {}
    for brand in brands:
        nickname = str(brand.get("nickname") or "")
        if not nickname:
            continue
        if use_zh:
            name = brand.get("display_name_zh_cn") or brand.get("display_name")
        else:
            name = brand.get("display_name_en") or brand.get("display_name")
        brand_names[nickname] = str(name or nickname)

    result: dict[str, dict[str, list[dict[str, str]]]] = {
        "sentiment": {},
        "post_type": {},
        "product_label": {},
        "nat_cn": {},
        "nat_us": {},
        "legacy_nat_cn": {},
        "legacy_nat_us": {},
        "audience_topic": {},
        "geopolitical_mode": {},
        "untracked_brand_promotions": {},
        "unsanctioned": {},
        "classification_status": {},
    }

    def append_entry(family: str, key: str, nickname: str, value: str) -> None:
        brand = brand_names.get(nickname, nickname)
        separator = "：" if use_zh or use_ja else ": "
        text = f"{brand} {family_labels[family]}{separator}{value}"
        result[family].setdefault(key, []).append({
            "brand": brand,
            "value": value,
            "text": text,
        })

    for nickname, classification in classifications.items():
        for item in classification.get("sentiments") or []:
            if isinstance(item, dict) and item.get("key"):
                append_entry(
                    "sentiment", str(item["key"]), nickname,
                    str(item.get("label") or item["key"]),
                )
        for item in classification.get("post_types") or []:
            if isinstance(item, dict) and item.get("key"):
                append_entry(
                    "post_type", str(item["key"]), nickname,
                    str(item.get("label") or item["key"]),
                )
        for item in classification.get("product_labels") or []:
            if isinstance(item, dict) and item.get("key"):
                value = str(item.get("label") or item["key"])
                if item["key"] == "misinformation":
                    value += (
                        "（可能误导；需要审核）"
                        if use_zh
                        else "（誤解を招く可能性があり、確認が必要）" if use_ja
                        else " (potentially misleading; requires review)"
                    )
                append_entry(
                    "product_label", str(item["key"]), nickname, value
                )
        for item in classification.get("audience_topics") or []:
            if isinstance(item, dict) and item.get("key"):
                append_entry(
                    "audience_topic", str(item["key"]), nickname,
                    str(item.get("label") or item["key"]),
                )
        for item in classification.get("geopolitical_modes") or []:
            if isinstance(item, dict) and item.get("key"):
                append_entry(
                    "geopolitical_mode", str(item["key"]), nickname,
                    str(item.get("label") or item["key"]),
                )
                stance_parts = []
                for field, status_field, region_copy in (
                    ("china_national_stance", "china_national_stance_status", ("China", "中国", "中国")),
                    ("us_national_stance", "us_national_stance_status", ("U.S.", "美国", "米国")),
                ):
                    stance = classification.get(field)
                    region = region_copy[2 if use_ja else 1 if use_zh else 0]
                    if classification.get(status_field) == "available" and isinstance(stance, dict):
                        value = str(stance.get("label") or stance.get("key") or "")
                    else:
                        value = {"en": "not classified", "zh": "未分类", "ja": "未分類"}[
                            "ja" if use_ja else "zh" if use_zh else "en"
                        ]
                    stance_parts.append(f"{region}: {value}")
                result["geopolitical_mode"][str(item["key"])][-1]["text"] += (
                    " · " + " · ".join(stance_parts)
                )
        for family, field_name, status_field in (
            ("nat_cn", "china_national_stance", "china_national_stance_status"),
            ("nat_us", "us_national_stance", "us_national_stance_status"),
        ):
            item = classification.get(field_name)
            if classification.get(status_field) != "available":
                item = None
            if isinstance(item, dict) and item.get("key") and item["key"] != "none":
                append_entry(
                    family, str(item["key"]), nickname,
                    str(item.get("label") or item["key"]),
                )
        for family, field_name in (
            ("legacy_nat_cn", "cn_nationalism"),
            ("legacy_nat_us", "us_nationalism"),
        ):
            item = classification.get(field_name)
            if isinstance(item, dict) and item.get("key") and item["key"] != "none":
                append_entry(
                    family, str(item["key"]), nickname,
                    str(item.get("label") or item["key"]),
                )
        status = str(
            classification.get("classification_status") or "historical_untyped"
        )
        if status != "classified":
            append_entry(
                "classification_status",
                status,
                nickname,
                _classification_status_label(status, locale),
            )

    if unsanctioned:
        text = "サードパーティのブランドプロモーション" if use_ja else "第三方品牌推广" if use_zh else "3rd Party Brand Promotion"
        entry = [
            {"brand": "", "value": text, "text": text}
        ]
        result["untracked_brand_promotions"]["true"] = entry
        # Compatibility for older JS clients; new readers use the current
        # family above and never reinterpret legacy URL filters.
        result["unsanctioned"]["true"] = entry
    return result


def _v22_feed_display_fields(
    classifications: dict[str, dict[str, Any]],
    *,
    locale: str,
    active_brand_scope: str | list[str] | tuple[str, ...] | set[str] | None = "__all__",
    created_at: Any,
    account: dict[str, Any],
    like_count: int | None = None,
    retweet_count: int | None = None,
    reply_count: int | None = None,
    author_handle: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build the V22 display fields shared by SSR and feed-refresh rows."""
    _, post_type_keys, product_label_keys, nat_cn, nat_us = _feed_signal_keys(classifications)
    if active_brand_scope in (None, "__all__"):
        sentiment_classifications = classifications
    else:
        selected_brands = (
            {active_brand_scope}
            if isinstance(active_brand_scope, str)
            else set(active_brand_scope)
        )
        sentiment_classifications = {
            nickname: classification
            for nickname, classification in classifications.items()
            if nickname in selected_brands
        }
    sentiment_keys, _, _, _, _ = _feed_signal_keys(sentiment_classifications)
    audience_topic_keys = sorted({
        (key.get("key") if isinstance(key, dict) else key)
        for classification in classifications.values()
        if classification.get("audience_topics_status") == "available"
        for key in classification.get("audience_topics") or []
        if (key.get("key") if isinstance(key, dict) else key)
    })
    geopolitical_mode_keys = sorted({
        (key.get("key") if isinstance(key, dict) else key)
        for classification in classifications.values()
        if classification.get("geopolitical_modes_status") == "available"
        for key in classification.get("geopolitical_modes") or []
        if (key.get("key") if isinstance(key, dict) else key)
    })
    audience_topics_status = (
        "available"
        if any(c.get("audience_topics_status") == "available" for c in classifications.values())
        else "unavailable"
    )
    geopolitical_modes_status = (
        "available"
        if any(c.get("geopolitical_modes_status") == "available" for c in classifications.values())
        else "unavailable"
    )
    china_national_stance_status = (
        "available"
        if any(c.get("china_national_stance_status") == "available" for c in classifications.values())
        else "unavailable"
    )
    us_national_stance_status = (
        "available"
        if any(c.get("us_national_stance_status") == "available" for c in classifications.values())
        else "unavailable"
    )
    legacy_nat_cn = sorted({
        str(item.get("key") if isinstance(item, dict) else item)
        for classification in classifications.values()
        for item in [classification.get("cn_nationalism")]
        if not nat_cn and item and (item.get("key") if isinstance(item, dict) else item) not in {None, "none"}
    })
    legacy_nat_us = sorted({
        str(item.get("key") if isinstance(item, dict) else item)
        for classification in classifications.values()
        for item in [classification.get("us_nationalism")]
        if not nat_us and item and (item.get("key") if isinstance(item, dict) else item) not in {None, "none"}
    })
    classification_statuses = list(
        dict.fromkeys(
            str(classification.get("classification_status") or "historical_untyped")
            for classification in classifications.values()
            if classification.get("classification_status") != "classified"
        )
    )
    handle = account.get("handle") or author_handle or ""
    followers_count = account.get("followers_count") or 0
    engagement_pretty = _engagement_pretty(
        followers_count,
        like_count or 0,
        retweet_count or 0,
        reply_count or 0,
    )
    if _is_zh_locale(locale) or _is_ja_locale(locale):
        engagement_pretty["followers"] = _pretty_followers(followers_count, locale)
    followers_suffix = (
        "关注者" if _is_zh_locale(locale) else
        "フォロワー" if _is_ja_locale(locale) else "followers"
    )
    display_now = now or _dashboard_now()
    return {
        "sentiment_keys": sentiment_keys,
        "post_type_keys": post_type_keys,
        "product_label_keys": product_label_keys,
        "audience_topic_keys": audience_topic_keys,
        "audience_topics_status": audience_topics_status,
        "geopolitical_mode_keys": geopolitical_mode_keys,
        "geopolitical_modes_status": geopolitical_modes_status,
        "china_national_stance_status": china_national_stance_status,
        "us_national_stance_status": us_national_stance_status,
        "classification_statuses": classification_statuses,
        "classification_status_labels": [
            _classification_status_label(status, locale)
            for status in classification_statuses
        ],
        "nat_cn": nat_cn,
        "nat_us": nat_us,
        "legacy_nat_cn": legacy_nat_cn,
        "legacy_nat_us": legacy_nat_us,
        "tint_class": _feed_tint_class(sentiment_keys),
        "meta_text": _feed_relative_age(created_at, now=display_now),
        "ts_abs_text": _feed_abs_stamp(created_at, now=display_now, locale=locale),
        "avatar_initials": _avatar_initials(handle),
        "avatar_color": _avatar_color(handle),
        "follower_bin": _follower_bin(followers_count),
        "followers_count": followers_count,
        "followers_suffix": followers_suffix,
        "followers_label": f"{engagement_pretty['followers']} X {followers_suffix}",
        "engagement_pretty": engagement_pretty,
    }


def _post_to_wire(
    post: Post,
    locale: str,
    enriched: dict[str, Any] | None = None,
    *,
    active_brand_scope: str | list[str] | tuple[str, ...] | set[str] | None = "__all__",
    include_geography: bool = False,
) -> dict[str, Any]:
    """Serialize a Post ORM instance to the JSON wire shape for the feed.

    Mirrors x_monitor/dashboard.py:_feed_row_to_wire.
    """
    text_translated, is_translated = _pick_translation(post, locale)
    text_original = post.text

    # Brand data from PostBrand junction
    brand_nicknames: list[str] = []
    brands_wire: list[dict[str, Any]] = []
    classifications: dict[str, dict[str, Any]] = {}
    cls_by_brand = enriched.get("classifications_by_brand", {}) if enriched else {}
    label_cache = (
        enriched.get("label_cache_by_locale", {}).get(locale, {})
        if enriched
        else {}
    )

    def _labelize(family: str, key: str | None) -> dict[str, str] | None:
        if not key:
            return None
        if family in {
            "post_type", "product_label", "audience_topic",
            "geopolitical_mode", "national_stance",
        }:
            key = _dashboard_canonical_key(family, key)
            if key is None:
                return None
        label = _localize_classification_value(family, key, locale, label_cache)
        return {"key": key, "label": label if label is not None else key}

    for pb in post.brands.all():
        if pb.brand.is_sentinel:
            continue
        nick = pb.brand.nickname
        brand_nicknames.append(nick)
        brands_wire.append(_brand_projection_fields(pb.brand, locale))

        # Per-brand classifications - from enrichment when available.
        # Each value is reshaped into {key, label} so the JS / template
        # can render the localized label while preserving the raw DB key
        # for tooling / debug.
        cls = cls_by_brand.get(nick, {})
        status = cls.get("classification_status", "historical_untyped")
        classifications[nick] = {
            "product_labels": [
                v for v in (
                    _labelize("product_label", k)
                    for k in (cls.get("product_labels") or [])
                ) if v is not None
            ],
            "post_types": [
                v for v in (
                    _labelize("post_type", k)
                    for k in (cls.get("post_types") or [])
                ) if v is not None
            ],
            "audience_topics": [
                v for v in (
                    _labelize("audience_topic", k)
                    for k in (cls.get("audience_topics") or [])
                ) if v is not None
            ],
            "geopolitical_modes": [
                v for v in (
                    _labelize("geopolitical_mode", k)
                    for k in (cls.get("geopolitical_modes") or [])
                ) if v is not None
            ],
            "sentiments": [
                v for v in (
                    _labelize("sentiment", k)
                    for k in (cls.get("sentiments") or [])
                ) if v is not None
            ],
            "cn_nationalism": _labelize("nationalism", cls.get("cn_nationalism")),
            "us_nationalism": _labelize("nationalism", cls.get("us_nationalism")),
            "china_national_stance": _labelize(
                "national_stance", cls.get("china_national_stance")
            ),
            "us_national_stance": _labelize(
                "national_stance", cls.get("us_national_stance")
            ),
            "audience_topics_status": cls.get(
                "audience_topics_status", "unavailable"
            ),
            "geopolitical_modes_status": cls.get(
                "geopolitical_modes_status", "unavailable"
            ),
            "china_national_stance_status": cls.get(
                "china_national_stance_status", "unavailable"
            ),
            "us_national_stance_status": cls.get(
                "us_national_stance_status", "unavailable"
            ),
            "role_label": cls.get("role_label"),
            "classification_status": status,
            "classification_status_label": _classification_status_label(status, locale),
            "scalar_source": cls.get("scalar_source", "unknown"),
            "conflicts": list(cls.get("conflicts") or []),
        }

    # Account data — from enrichment when available
    if enriched and enriched.get("account"):
        acc = enriched["account"]
        handle = acc.get("handle") or post.author_handle or "@unknown"
        account_wire = {
            "handle": handle,
            "display_name": _feed_account_display_name(
                acc.get("display_name"), post.author_name, handle
            ),
            "role": acc.get("role_key"),
            "role_label": acc.get("role_label") or "",
            "followers_count": acc.get("followers_count") or 0,
            "followers_pretty": _pretty_followers(acc.get("followers_count") or 0, locale),
        }
        if include_geography:
            account_wire["geography"] = _feed_geography_wire(
                acc.get("_geography_source"), locale
            )
    elif post.author:
        handle = post.author.handle or post.author_handle or "@unknown"
        account_wire = {
            "handle": handle,
            "display_name": _feed_account_display_name(
                post.author.display_name, post.author_name, handle
            ),
            "role": None,
            "role_label": "",
            "followers_count": post.author.followers_count or 0,
            "followers_pretty": _pretty_followers(post.author.followers_count, locale),
        }
        if include_geography:
            account_wire["geography"] = None
    else:
        handle = post.author_handle or "@unknown"
        account_wire = {
            "handle": handle,
            "display_name": _feed_account_display_name(None, post.author_name, handle),
            "role": None, "role_label": "",
            "followers_count": 0, "followers_pretty": "",
        }
        if include_geography:
            account_wire["geography"] = None

    role_candidates = (
        enriched.get("role_keys")
        if enriched and enriched.get("role_keys")
        else [account_wire.get("role")]
    )
    display_role = _display_role_key(role_candidates)
    role_label_cache = (
        enriched.get("label_cache_by_locale", {}).get(locale, {})
        if enriched else {}
    )
    account_wire["role"] = display_role
    account_wire["role_label"] = _display_role_label(
        display_role, locale, role_label_cache
    )

    created_at_raw = post.created_at.isoformat() if post.created_at else None
    created_at_iso = created_at_raw
    unsanctioned = enriched.get("unsanctioned", False) if enriched else False
    enrichment_status = (
        enriched.get("enrichment_status", PostEnrichmentState.Status.SUCCEEDED)
        if enriched
        else PostEnrichmentState.Status.SUCCEEDED
    )

    display_fields = _v22_feed_display_fields(
        classifications,
        locale=locale,
        active_brand_scope=active_brand_scope,
        created_at=post.created_at,
        account=account_wire,
        like_count=post.like_count,
        retweet_count=post.retweet_count,
        reply_count=post.reply_count,
        author_handle=post.author_handle,
    )
    signal_inspections = _feed_signal_inspections(
        classifications,
        brands_wire,
        locale,
        unsanctioned=unsanctioned,
    )

    return {
        "tweet_id": post.tweet_id,
        "created_at": created_at_raw,
        "created_at_iso": created_at_iso,
        "lang_detected": post.lang_detected,
        "effective_language": _post_language(post.lang_detected, post.lang),
        "language_display": _compact_language_display(_post_language(post.lang_detected, post.lang), locale),
        "text": text_original,
        "text_original": text_original,
        "text_translated": text_translated,
        "is_translated": is_translated,
        "text_en": post.text_en,
        "text_zh_cn": post.text_zh_cn,
        "commentary_en": post.commentary_en,
        "commentary_zh_cn": post.commentary_zh_cn,
        "like_count": post.like_count or 0,
        "retweet_count": post.retweet_count or 0,
        "reply_count": post.reply_count or 0,
        "quote_count": post.quote_count or 0,
        "brands": brands_wire,
        "brand_nicknames": brand_nicknames,
        "classifications": classifications,
        "signal_inspections": signal_inspections,
        "signal_inspections_json": json.dumps(
            signal_inspections, ensure_ascii=False, separators=(",", ":")
        ),
        "unsanctioned": unsanctioned,
        "enrichment_status": enrichment_status,
        "enrichment_status_label": _enrichment_status_label(
            enrichment_status, locale
        ),
        "account": account_wire,
        **display_fields,
    }



def _enrich_posts_with_classifications(
    posts: QuerySet,
    brand_nickname: str | None = None,
    *,
    include_geography: bool = False,
    label_locales: tuple[str, ...] = ("zh_cn", "en", "ja"),
) -> list[dict[str, Any]]:
    """Enrich a Post QuerySet with per-brand classifications and unsanctioned flags.

    Does bounded bulk reads for type edges, product-label edges, current/historical
    scalars, unsanctioned flags, and account roles to avoid N+1.

    Returns a list of dicts with the denormalized shape expected by serializers
    (_post_matches_filter, serialize_feed_page, etc.).

    When brand_nickname is provided, classifications are scoped to that brand.
    """
    # Materialize once so every bulk reader and serializer shares the same
    # prefetched page and does not accidentally re-run the feed query.
    posts = list(posts)
    tweet_ids = [post.tweet_id for post in posts]
    if not tweet_ids:
        return []

    from monitor.post_artifacts import read_post_content_many

    content_by_tweet = read_post_content_many(posts)

    # Bulk fetch classifications
    current_classified_pair = PostBrandClassificationState.objects.filter(
        post_id=OuterRef("post_id"),
        brand_id=OuterRef("brand_id"),
        contract_version=CONTRACT_VERSION,
        taxonomy_version__in=COMPATIBLE_TAXONOMY_VERSIONS,
        outcome=PostBrandClassificationState.Outcome.CLASSIFIED,
    )
    signal_qs = PostBrandSignal.objects.filter(
        post_id__in=tweet_ids
    ).filter(Exists(current_classified_pair))
    if brand_nickname:
        signal_qs = signal_qs.filter(brand_id=brand_nickname)
    signals = list(signal_qs.values("post_id", "brand_id", "post_type_id"))

    product_qs = PostBrandProductLabel.objects.filter(
        post_id__in=tweet_ids
    ).filter(Exists(current_classified_pair))
    if brand_nickname:
        product_qs = product_qs.filter(brand_id=brand_nickname)
    products = list(
        product_qs.values("post_id", "brand_id", "product_label_id")
    )

    audience_revision = AudienceTopicScheme.objects.filter(
        key="ai_audience_topics/v1"
    ).values_list("revision", flat=True).first()
    audience_rows = list(
        PostBrandAudienceTopic.objects.filter(
            post_id__in=tweet_ids,
            scheme_id="ai_audience_topics/v1",
            scheme_revision=audience_revision,
        ).values("post_id", "brand_id", "concept__key")
    ) if audience_revision is not None else []
    geo_rows = list(
        PostBrandGeopoliticalMode.objects.filter(
            post_id__in=tweet_ids,
        ).filter(
            Q(taxonomy_version__icontains="v4")
            | Q(taxonomy_version__icontains="u18a")
        ).values("post_id", "brand_id", "geopolitical_mode_id")
    )
    current_state_rows = list(
        PostBrandClassificationState.objects.filter(
            post_id__in=tweet_ids,
        ).values(
            "post_id", "brand_id", "taxonomy_version",
            "china_national_stance_id", "us_national_stance_id",
            "selected_final_judgment__changes_json", "selected_final_judgment__prompt_version",
            "selected_final_judgment__validation_state",
        )
    )

    # Current post-level promotion result. Legacy Unsanctioned rows remain
    # readable by old routes, but are deliberately not presented as the new
    # taxonomy because their old meaning is broader and not equivalent.
    promotion_rows = list(
        PostUntrackedBrandPromotion.objects.filter(
            post_id__in=tweet_ids,
        ).values("post_id", "promotion_keys")
    )
    legacy_flag_rows = list(
        PostUnsanctionedFlag.objects.filter(post_id__in=tweet_ids).values(
            "post_id"
        )
    )
    legacy_flag_by_tweet = {
        item["post_id"]: True
        for item in legacy_flag_rows
    }

    enrichment_rows = list(
        PostEnrichmentState.objects.filter(post_id__in=tweet_ids).values(
            "post_id", "translation_status", "translation_attempts", "translation_requested",
            "classification_status", "classification_attempts",
            "claim_owner", "claim_expires_at",
        )
    )
    feed_axes_complete = _feed_axes_complete_post_ids(
        [str(state["post_id"]) for state in enrichment_rows if state["classification_status"] != "succeeded"],
        brand_pairs=((post.tweet_id, pb.brand_id) for post in posts for pb in post.brands.all()),
        state_rows=current_state_rows,
    )
    enrichment_by_tweet = {
        state["post_id"]: _enrichment_status(
            state["translation_status"], "succeeded" if str(state["post_id"]) in feed_axes_complete else state["classification_status"], state["translation_requested"]
        )
        for state in enrichment_rows
    }
    classification_attempt_by_tweet = {
        state["post_id"]: state["classification_status"]
        for state in enrichment_rows
    }
    enrichment_now = django_timezone.now()
    enrichment_stages_by_tweet = {
        state["post_id"]: _enrichment_stage_states(state, enrichment_now, feed_axes_complete=str(state["post_id"]) in feed_axes_complete)
        for state in enrichment_rows
    }

    # Account roles for the brands represented by this page.  A public feed
    # can contain several brands, so role matching must retain the
    # brand/account pair instead of choosing one arbitrary role per account.
    author_ids = {p.author_id for p in posts if p.author_id}
    post_brand_ids = {
        pb.brand_id
        for post in posts
        for pb in post.brands.all()
    }
    scalar_pairs = [
        (post.tweet_id, pb.brand_id)
        for post in posts
        for pb in post.brands.all()
        if not pb.brand.is_sentinel
        and (brand_nickname is None or pb.brand_id == brand_nickname)
    ]
    scalar_reads = read_brand_scalars_many(scalar_pairs)
    role_map: dict[tuple[str, str], str | None] = {}
    if author_ids and post_brand_ids:
        ba_qs = BrandAccount.objects.filter(account__data_source_id="x").filter(
            account_id__in=author_ids,
            brand_id__in=post_brand_ids,
        ).select_related("role")
        if brand_nickname:
            ba_qs = ba_qs.filter(brand_id=brand_nickname)
        for ba in ba_qs:
            if ba.account_id:
                role_map[(ba.brand_id, ba.account_id)] = ba.role.key if ba.role_id else None
    geography_by_author = (
        _feed_geography_sources(posts) if include_geography else {}
    )

    # Index by tweet_id
    signals_by_tweet: dict[str, dict[str, list[str]]] = {}
    for s in signals:
        tid = s["post_id"]
        bid = s["brand_id"]
        if tid not in signals_by_tweet:
            signals_by_tweet[tid] = {}
        canonical = _dashboard_canonical_key("post_type", s["post_type_id"])
        if canonical is not None:
            signals_by_tweet[tid].setdefault(bid, []).append(canonical)

    products_by_tweet: dict[str, dict[str, list[str]]] = {}
    for item in products:
        canonical = canonicalize_taxonomy_key(
            "product_label", item["product_label_id"]
        )
        if canonical is not None:
            products_by_tweet.setdefault(item["post_id"], {}).setdefault(
                item["brand_id"], []
            ).append(canonical)

    audience_by_tweet: dict[str, dict[str, list[str]]] = {}
    for item in audience_rows:
        key = _dashboard_canonical_key("audience_topic", item["concept__key"])
        if key:
            audience_by_tweet.setdefault(item["post_id"], {}).setdefault(
                item["brand_id"], []
            ).append(key)

    geo_by_tweet: dict[str, dict[str, list[str]]] = {}
    for item in geo_rows:
        key = _dashboard_canonical_key(
            "geopolitical_mode", item["geopolitical_mode_id"]
        )
        if key:
            geo_by_tweet.setdefault(item["post_id"], {}).setdefault(
                item["brand_id"], []
            ).append(key)

    state_by_pair = {
        (item["post_id"], item["brand_id"]): item
        for item in current_state_rows
    }
    promotion_by_tweet: dict[str, list[str]] = {}
    for item in promotion_rows:
        raw_keys = item.get("promotion_keys")
        if not isinstance(raw_keys, list):
            raw_keys = []
        promotion_by_tweet[item["post_id"]] = [
            key for key in raw_keys
            if _dashboard_canonical_key(
                "untracked_brand_promotion", str(key)
            )
        ]

    # Collect all classification keys present in this page so we can
    # batch-load the label rows for zh_cn + en in one go per family.
    keys_by_family: dict[str, set[str]] = {
        "post_type": set(),
        "product_label": set(),
        "audience_topic": set(_DASHBOARD_AUDIENCE_TOPIC_KEYS),
        "geopolitical_mode": set(_DASHBOARD_GEOPOLITICAL_MODE_KEYS),
        "national_stance": set(_DASHBOARD_NATIONAL_STANCE_KEYS),
        "untracked_brand_promotion": set(_DASHBOARD_UNTRACKED_PROMOTION_KEYS),
        "sentiment": set(),
        "nationalism": set(),
        # Keep the query shape constant even when the current page has no
        # named roles; these are the only displayable badge values.
        "role": set(_DISPLAY_ROLE_PRECEDENCE),
    }
    for values in signals_by_tweet.values():
        for keys in values.values():
            keys_by_family["post_type"].update(keys)
    for values in products_by_tweet.values():
        for keys in values.values():
            keys_by_family["product_label"].update(keys)
    for scalar in scalar_reads.values():
        if scalar.sentiment:
            keys_by_family["sentiment"].add(scalar.sentiment)
        if scalar.china_nationalism:
            keys_by_family["nationalism"].add(scalar.china_nationalism)
        if scalar.us_nationalism:
            keys_by_family["nationalism"].add(scalar.us_nationalism)

    # Build only the locale cache needed by the caller. Feed requests emit one
    # locale, so eagerly loading all three locale variants multiplied the new
    # U18A label-family queries without changing the response. Direct callers
    # retain the three-locale default for callers that intentionally serialize
    # the same enriched rows more than once.
    label_cache_by_locale = {
        locale: _build_label_cache(keys_by_family, locale)
        for locale in dict.fromkeys(label_locales)
    }

    # Build enriched dicts
    result: list[dict[str, Any]] = []
    for post in posts:
        tid = post.tweet_id
        content = content_by_tweet[str(tid)]
        account_handle = (
            post.author.handle if post.author else post.author_handle
        ) or "@unknown"
        account_display_name = _feed_account_display_name(
            post.author.display_name if post.author else None,
            post.author_name,
            account_handle,
        )
        row: dict[str, Any] = {
            "tweet_id": tid,
            "created_at": post.created_at.isoformat() if post.created_at else None,
            "text": post.text,
            "text_en": content.literal.get("en"),
            "text_zh_cn": content.literal.get("zh-cn"),
            "text_ja": content.literal.get("ja"),
            "commentary_en": content.synthesis.get("en"),
            "commentary_zh_cn": content.synthesis.get("zh-cn"),
            "commentary_ja": content.synthesis.get("ja"),
            "literal_source": content.literal_source,
            "translation_status": dict(enrichment_stages_by_tweet.get(tid, {})).get("translation", ("not_requested", 0))[0],
            "synthesis_source": content.synthesis_source,
            "synthesis_status": content.synthesis_status,
            "synthesis_attempts": content.synthesis_attempts,
            "synthesis_expired": content.synthesis_expired,
            "like_count": post.like_count or 0,
            "retweet_count": post.retweet_count or 0,
            "reply_count": post.reply_count or 0,
            "lang_detected": post.lang_detected,
            "effective_language": _post_language(post.lang_detected, post.lang),
            "author_handle": post.author_handle,
            "author_name": post.author_name,
            "author_id": post.author_id,
            "headline": post.headline,
            "headline_source": post.headline_source,
            "source_query_id": post.source_query_id,
            "product_labels": [],
            "post_types": [],
            "sentiments": [],
            "cn_nationalism": None,
            "us_nationalism": None,
            "audience_topics": [],
            "audience_topics_status": "unavailable",
            "geopolitical_modes": [],
            "geopolitical_modes_status": "unavailable",
            "china_national_stance": None,
            "china_national_stance_status": "unavailable",
            "us_national_stance": None,
            "us_national_stance_status": "unavailable",
            "role_keys": [],
            "role_key": None,
            "untracked_brand_promotions": (
                promotion_by_tweet.get(tid, [])
                if u18a_enabled("untracked_brand_promotions") else []
            ),
            "unsanctioned": (
                bool(promotion_by_tweet.get(tid))
                if u18a_enabled("untracked_brand_promotions") else False
            ),
            "legacy_unsanctioned": legacy_flag_by_tweet.get(tid, False),
            # Legacy rows predate the durable ledger and were already enriched.
            "enrichment_status": enrichment_by_tweet.get(
                tid, PostEnrichmentState.Status.SUCCEEDED
            ),
            "enrichment_stages": enrichment_stages_by_tweet.get(tid, {}),
            "brand_nicknames": [],
            "brands": [],
            "classifications_by_brand": {},
            "account": {
                "handle": account_handle,
                "display_name": account_display_name,
                "role": None,
                "role_key": None,
                "role_label": "",
                "followers_count": post.author.followers_count if post.author else 0,
                "followers_pretty": _pretty_followers(post.author.followers_count if post.author else 0),
            },
        }
        if include_geography:
            row["account"]["_geography_source"] = geography_by_author.get(
                post.author_id
            )

        # Merge per-brand data from PostBrand junction + classifications
        for pb in post.brands.all():
            if pb.brand.is_sentinel:
                continue
            nick = pb.brand.nickname
            if nick not in row["brand_nicknames"]:
                row["brand_nicknames"].append(nick)
            row["brands"].append(_brand_projection_fields(pb.brand))
            if brand_nickname is not None and nick != brand_nickname:
                continue

            cls_data: dict[str, Any] = {
                "product_labels": [],
                "post_types": [],
                "sentiments": [],
                "cn_nationalism": None,
                "us_nationalism": None,
                "audience_topics": [],
                "audience_topics_status": "unavailable",
                "geopolitical_modes": [],
                "geopolitical_modes_status": "unavailable",
                "china_national_stance": None,
                "china_national_stance_status": "unavailable",
                "us_national_stance": None,
                "us_national_stance_status": "unavailable",
            }
            signal_keys = signals_by_tweet.get(tid, {}).get(nick, [])
            product_keys = products_by_tweet.get(tid, {}).get(nick, [])
            scalar = scalar_reads[(tid, nick)]
            state = state_by_pair.get((tid, nick))
            state_taxonomy = str((state or {}).get("taxonomy_version") or "").lower()
            v4_state = "v4" in state_taxonomy or "u18a" in state_taxonomy
            if signal_keys:
                cls_data["post_types"] = list(dict.fromkeys(
                    canonical
                    for key in signal_keys
                    if (canonical := _dashboard_canonical_key("post_type", key))
                    is not None
                ))
                for pt in cls_data["post_types"]:
                    if pt not in row["post_types"]:
                        row["post_types"].append(pt)
            cls_data["product_labels"] = list(dict.fromkeys(
                canonical
                for key in product_keys
                if (canonical := _dashboard_canonical_key("product_label", key))
                is not None
            ))
            for product_label in cls_data["product_labels"]:
                if product_label not in row["product_labels"]:
                    row["product_labels"].append(product_label)
            if scalar.sentiment:
                cls_data["sentiments"] = [scalar.sentiment]
                if scalar.sentiment not in row["sentiments"]:
                    row["sentiments"].append(scalar.sentiment)
            cls_data["cn_nationalism"] = scalar.china_nationalism
            cls_data["us_nationalism"] = scalar.us_nationalism
            cls_data["audience_topics"] = list(dict.fromkeys(
                key for key in audience_by_tweet.get(tid, {}).get(nick, [])
                if key in _DASHBOARD_AUDIENCE_TOPIC_KEYS
            ))
            cls_data["geopolitical_modes"] = list(dict.fromkeys(
                key for key in geo_by_tweet.get(tid, {}).get(nick, [])
                if key in _DASHBOARD_GEOPOLITICAL_MODE_KEYS
            ))
            cls_data["audience_topics_status"] = (
                "available"
                if v4_state or cls_data["audience_topics"]
                else "unavailable"
            )
            cls_data["geopolitical_modes_status"] = (
                "available"
                if _DASHBOARD_GEOPOLITICAL_MODE_KEYS
                and (v4_state or cls_data["geopolitical_modes"])
                else "unavailable"
            )
            if _DASHBOARD_NATIONAL_STANCE_KEYS and v4_state and state:
                cls_data["china_national_stance"] = _dashboard_canonical_key(
                    "national_stance", state.get("china_national_stance_id")
                )
                cls_data["us_national_stance"] = _dashboard_canonical_key(
                    "national_stance", state.get("us_national_stance_id")
                )
                cls_data["china_national_stance_status"] = "available"
                cls_data["us_national_stance_status"] = "available"
            cls_data["scalar_source"] = scalar.source
            cls_data["conflicts"] = list(scalar.conflicts)
            current_outcome = scalar.outcome
            if current_outcome:
                cls_data["classification_status"] = current_outcome
            elif scalar.source == "unrecognized":
                cls_data["classification_status"] = "stale"
            else:
                attempt = classification_attempt_by_tweet.get(tid)
                cls_data["classification_status"] = (
                    attempt
                    if attempt in {
                        PostEnrichmentState.Status.PENDING,
                        PostEnrichmentState.Status.FAILED,
                    }
                    else "historical_untyped"
                )

            row["classifications_by_brand"][nick] = cls_data

            role_key = role_map.get((pb.brand_id, post.author_id)) if post.author_id else None
            if role_key and role_key not in row["role_keys"]:
                row["role_keys"].append(role_key)

        row["role_key"] = next(iter(row["role_keys"]), None)
        for axis in ("cn_nationalism", "us_nationalism"):
            distinct = {
                classification.get(axis)
                for classification in row["classifications_by_brand"].values()
                if classification.get(axis)
            }
            row[axis] = next(iter(distinct)) if len(distinct) == 1 else None
        for axis in ("audience_topics", "geopolitical_modes"):
            row[axis] = list(dict.fromkeys(
                value
                for classification in row["classifications_by_brand"].values()
                for value in classification.get(axis, [])
            ))
            statuses = {
                classification.get(f"{axis}_status")
                for classification in row["classifications_by_brand"].values()
            }
            row[f"{axis}_status"] = (
                "available" if "available" in statuses else "unavailable"
            )
        for axis in ("china_national_stance", "us_national_stance"):
            values = {
                classification.get(axis)
                for classification in row["classifications_by_brand"].values()
                if classification.get(f"{axis}_status") == "available"
            }
            statuses = {
                classification.get(f"{axis}_status")
                for classification in row["classifications_by_brand"].values()
            }
            row[axis] = next(iter(values)) if len(values) == 1 else None
            row[f"{axis}_status"] = (
                "available" if "available" in statuses else "unavailable"
            )
        row["account"]["role"] = row["role_key"]
        row["account"]["role_key"] = row["role_key"]
        row["account"]["role_label"] = row["role_key"] or ""

        row["label_cache_by_locale"] = label_cache_by_locale
        result.append(row)

    return result



# ============================================================================
# Filter helpers (mirrors _post_matches_filter)
# ============================================================================

_MAX_FILTER_JSON_BYTES = 8_192
_MAX_FILTER_VALUES_PER_AXIS = 100
_MAX_FILTER_VALUE_CHARS = 128


def _bounded_filter_values(values: Any) -> list[str]:
    """Bound public filter fan-out before it reaches ORM ``IN`` clauses."""
    if not isinstance(values, (list, tuple, set)):
        values = [values] if values not in (None, "") else []
    return list(
        dict.fromkeys(
            str(item)
            for item in list(values)[:_MAX_FILTER_VALUES_PER_AXIS]
            if item not in (None, "") and len(str(item)) <= _MAX_FILTER_VALUE_CHARS
        )
    )


def _parse_filters_from_request(request: HttpRequest) -> dict[str, Any]:
    """Read active control-panel filters from query args."""
    raw = request.GET.get("filters")
    if raw and len(raw.encode("utf-8")) <= _MAX_FILTER_JSON_BYTES:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
        except (ValueError, TypeError):
            log.warning("malformed filters JSON; ignoring")
    out: dict[str, Any] = {}
    for key in (
        "brands", "product_labels", "post_types", "audience_topics",
        "geopolitical_modes", "china_national_stance", "us_national_stance",
        "role", "lang", "sentiment", "cn_nationalism", "us_nationalism",
        "country", "region",
    ):
        v = request.GET.get(key)
        if v:
            out[key] = _bounded_filter_values(v.split(","))
    promotion_mode = request.GET.get("untracked_brand_promotions")
    legacy_mode = request.GET.get("unsanctioned")
    if promotion_mode in ("off", "only", "any"):
        out["untracked_brand_promotions"] = promotion_mode
    elif promotion_mode:
        out["untracked_brand_promotions"] = _bounded_filter_values(
            promotion_mode.split(",")
        )
    if legacy_mode in ("off", "only", "any"):
        # Preserve the old filter family.  Its rows have a broader historical
        # meaning and must not be silently interpreted as current promotions.
        out["unsanctioned"] = legacy_mode
    try:
        window = int(request.GET.get("window", ""))
    except (TypeError, ValueError):
        window = None
    if window in ALLOWED_HOME_WINDOWS:
        out["window"] = window
    return out


_HOVER_FREEZE_MAX_DURATION = timedelta(minutes=5)
_HOVER_FREEZE_HORIZON_TOLERANCE = timedelta(minutes=5)


def _parse_hover_freeze_range(
    request: HttpRequest,
    *,
    window_days: int,
    now: datetime | None = None,
) -> tuple[datetime, datetime] | None:
    """Validate the transient one-day chart bucket used by the public feed."""
    raw_start = request.GET.get("freeze_start")
    raw_end = request.GET.get("freeze_end")
    if not raw_start and not raw_end:
        return None
    if not raw_start or not raw_end or window_days != 1:
        raise ValueError("invalid hover-freeze range")

    start = parse_datetime(raw_start)
    end = parse_datetime(raw_end)
    if (
        start is None
        or end is None
        or not django_timezone.is_aware(start)
        or not django_timezone.is_aware(end)
    ):
        raise ValueError("invalid hover-freeze range")
    start = start.astimezone(UTC)
    end = end.astimezone(UTC)
    duration = end - start
    if duration <= timedelta(0) or duration > _HOVER_FREEZE_MAX_DURATION:
        raise ValueError("invalid hover-freeze range")

    current = (now or _dashboard_now()).astimezone(UTC)
    horizon_start = current - timedelta(days=1) - _HOVER_FREEZE_HORIZON_TOLERANCE
    horizon_end = current + _HOVER_FREEZE_HORIZON_TOLERANCE
    if start < horizon_start or end > horizon_end:
        raise ValueError("invalid hover-freeze range")
    return start, end


_HOME_MULTI_VALUE_FILTERS: tuple[str, ...] = (
    "brands", "product_labels", "post_types", "audience_topics",
    "geopolitical_modes", "china_national_stance", "us_national_stance",
    "role", "lang", "sentiment", "cn_nationalism", "us_nationalism",
    "country", "region",
)

_HOME_PROMOTION_FILTER = "untracked_brand_promotions"


def _dashboard_canonical_key(family: str, key: str) -> str | None:
    """Map compatible stored keys into the current reader vocabulary."""
    if family == "post_type":
        if key in _DASHBOARD_POST_TYPE_KEYS:
            return key
        return _DASHBOARD_POST_TYPE_ALIASES.get(key)
    if family == "product_label":
        if key in _DASHBOARD_PRODUCT_LABEL_KEYS:
            return key
        if key == "product_request":
            return "ideas_requests"
        return None
    if family == "audience_topic":
        return key if key in _DASHBOARD_AUDIENCE_TOPIC_KEYS else None
    if family == "geopolitical_mode":
        return key if key in _DASHBOARD_GEOPOLITICAL_MODE_KEYS else None
    if family == "national_stance":
        return key if key in _DASHBOARD_NATIONAL_STANCE_KEYS else None
    if family == "untracked_brand_promotion":
        return key if key in _DASHBOARD_UNTRACKED_PROMOTION_KEYS else None
    return key


def _dashboard_storage_keys(family: str, selected: list[str]) -> list[str]:
    """Return all compatible source keys that satisfy selected display keys."""
    if family == "post_type":
        rows = taxonomy_crosswalk_rows("post_type")
        return [source for source, canonical in rows if _dashboard_canonical_key(family, canonical) in selected]
    if family == "product_label":
        rows = taxonomy_crosswalk_rows("product_label")
        return [source for source, canonical in rows if _dashboard_canonical_key(family, canonical) in selected]
    return list(selected)


def _normalize_home_filters(filters: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize stable machine keys without treating an empty list as all."""
    source = filters if isinstance(filters, dict) else {}
    normalized: dict[str, Any] = {}
    unavailable: list[str] = []
    for key in _HOME_MULTI_VALUE_FILTERS:
        if key not in source:
            continue
        value = source[key]
        if value == "__all__":
            normalized[key] = "__all__"
            continue
        values = _bounded_filter_values(value)
        if key == "brands" and "step" in values and Brand.objects.filter(nickname="stepfun").exists():
            values = ["stepfun" if item == "step" else item for item in values]
        if key in {"country", "region"}:
            # Old ISO/region keys are not an alternate serving identity.
            if any(not item.isascii() or not item.isdecimal() or not 0 < int(item) < 2**63 for item in values):
                normalized[key] = []
                unavailable.append(key)
            else:
                normalized[key] = list(dict.fromkeys(int(item) for item in values))
            continue
        family = _HOME_FILTER_TAXONOMY_FAMILIES.get(key)
        if family is not None:
            canonical_values: list[str] = []
            for item in values:
                if item in _HOME_RESIDUAL_KEYS.get(key, frozenset()):
                    canonical = item
                else:
                    canonical = _dashboard_canonical_key(family, item)
                if canonical is None:
                    unavailable.append(key)
                elif canonical not in canonical_values:
                    canonical_values.append(canonical)
            values = canonical_values
        elif key in {"cn_nationalism", "us_nationalism"}:
            allowed = set(_DASHBOARD_NATIONALISM_KEYS)
            valid_values: list[str] = []
            for item in values:
                if item in allowed:
                    if item not in valid_values:
                        valid_values.append(item)
                else:
                    unavailable.append(key)
            values = valid_values
        normalized[key] = list(dict.fromkeys(values))
        if key in unavailable and not normalized[key]:
            # A retired-only selection is removed rather than becoming an
            # empty positive filter that falsely makes the page look empty.
            normalized[key] = None
    if _HOME_PROMOTION_FILTER in source:
        mode = source[_HOME_PROMOTION_FILTER]
        if not u18a_enabled("untracked_brand_promotions"):
            unavailable.append(_HOME_PROMOTION_FILTER)
            # Shadow data is observational only.  It must never suppress a
            # post merely because the current family is unavailable.
            normalized[_HOME_PROMOTION_FILTER] = "any"
        elif isinstance(mode, (list, tuple, set)):
            promotion_values: list[str] = []
            for item in mode:
                canonical = _dashboard_canonical_key(
                    "untracked_brand_promotion", str(item)
                )
                if canonical is None:
                    unavailable.append(_HOME_PROMOTION_FILTER)
                elif canonical not in promotion_values:
                    promotion_values.append(canonical)
            normalized[_HOME_PROMOTION_FILTER] = promotion_values
        elif mode in {"off", "only", "any"}:
            normalized[_HOME_PROMOTION_FILTER] = mode
        else:
            unavailable.append(_HOME_PROMOTION_FILTER)
            normalized[_HOME_PROMOTION_FILTER] = "off"
    else:
        normalized[_HOME_PROMOTION_FILTER] = _default_home_promotion()
    if "unsanctioned" in source:
        legacy_mode = source["unsanctioned"]
        if legacy_mode in {"off", "only", "any"}:
            normalized["unsanctioned"] = legacy_mode
            if _HOME_PROMOTION_FILTER not in source:
                # Historical URLs inspect only the historical relation.
                normalized[_HOME_PROMOTION_FILTER] = "any"
        else:
            unavailable.append("unsanctioned")
    if "window" in source:
        try:
            window = int(source["window"])
        except (TypeError, ValueError):
            window = HOME_WINDOW_DEFAULT
        normalized["window"] = window if window in ALLOWED_HOME_WINDOWS else HOME_WINDOW_DEFAULT
    normalized["_unavailable_filters"] = sorted(set(unavailable))
    return normalized


def _applied_home_filters(
    source: dict[str, Any], normalized: dict[str, Any]
) -> dict[str, Any]:
    """Return canonical response metadata without inventing absent defaults."""
    ordered_keys = _HOME_MULTI_VALUE_FILTERS + (
        _HOME_PROMOTION_FILTER, "unsanctioned", "window"
    )
    unavailable = set(normalized.get("_unavailable_filters", []))
    return {
        key: normalized[key]
        for key in ordered_keys
        if key in source and key in normalized
        and key not in unavailable
    }


def _home_chart_cache_key(
    window_days: int,
    normalized_filters: dict[str, Any],
    locale: str,
    bucket_timezone: str = "UTC",
) -> tuple[Any, ...]:
    """Return a bounded semantic key for one complete home projection."""
    normalized_locale = _normalize_locale(locale)
    locale_key = "zh_cn" if _is_zh_locale(normalized_locale) else normalized_locale
    filter_key = []
    for key, value in sorted(normalized_filters.items()):
        if key == "window":
            continue
        canonical_value = tuple(sorted(value)) if isinstance(value, list) else value
        filter_key.append((key, canonical_value))
    return (window_days, locale_key, bucket_timezone, tuple(filter_key))


def _resolve_chart_timezone(value: str | None) -> tuple[str, ZoneInfo]:
    """Return one validated IANA timezone for daily chart buckets."""
    candidate = (value or "UTC").strip()
    try:
        return candidate, ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, ValueError):
        return "UTC", ZoneInfo("UTC")


def _post_matches_filter(post: dict[str, Any], filters: dict[str, Any]) -> bool:
    """Return True when a single post satisfies the active control-panel filters.

    Ported from x_monitor/dashboard.py:_post_matches_filter.
    """
    filters = _normalize_home_filters(filters)

    # Brands
    brands = filters.get("brands")
    if brands is not None and brands != "__all__":
        if not brands:
            return False
        post_brands = post.get("brand_nicknames") or []
        if not any(b in brands for b in post_brands):
            return False

    classifications_by_brand = post.get("classifications_by_brand") or {}
    scoped_classifications = list(classifications_by_brand.values())
    if brands not in (None, "__all__") and classifications_by_brand:
        scoped_classifications = [
            classification
            for nickname, classification in classifications_by_brand.items()
            if nickname in brands
        ]
    classified = [
        classification
        for classification in scoped_classifications
        if classification.get("classification_status") == "classified"
    ]
    has_unclassified = not scoped_classifications or any(
        classification.get("classification_status") != "classified"
        for classification in scoped_classifications
    )

    # Independent product labels retain their post-brand provenance. Empty
    # product sets stay discoverable whenever the product control is at all.
    product_labels = filters.get("product_labels")
    if product_labels is not None and product_labels != "__all__":
        if not product_labels:
            return False
        selected_products = set(product_labels) - _HOME_RESIDUAL_KEYS["product_labels"]
        scoped_products = {
            value
            for classification in scoped_classifications
            for value in classification.get("product_labels", [])
        }
        if not classifications_by_brand:
            scoped_products = set(post.get("product_labels") or [])
        product_match = bool(scoped_products.intersection(selected_products))
        if _FILTER_NO_PRODUCT_SIGNAL in product_labels:
            product_match = product_match or any(
                not classification.get("product_labels")
                for classification in classified
            )
        if _FILTER_UNCLASSIFIED in product_labels:
            product_match = product_match or has_unclassified
        if not product_match:
            return False

    # Post types
    post_types = filters.get("post_types")
    if post_types is not None and post_types != "__all__":
        if not post_types:
            return False
        post_pts = [
            value
            for classification in scoped_classifications
            for value in classification.get("post_types", [])
        ]
        if not classifications_by_brand:
            post_pts = post.get("post_types") or []
        type_match = any(p in post_types for p in post_pts)
        if _FILTER_UNCLASSIFIED in post_types:
            type_match = type_match or has_unclassified
        if not type_match:
            return False

    # Sentiment
    sentiment = filters.get("sentiment")
    if sentiment is not None and sentiment != "__all__":
        if not sentiment:
            return False
        post_sentiments = [
            value
            for classification in scoped_classifications
            for value in classification.get("sentiments", [])
        ]
        if not classifications_by_brand:
            post_sentiments = (
                post.get("sentiments") or post.get("sentiment_keys") or []
            )
        sentiment_match = any(value in sentiment for value in post_sentiments)
        if _FILTER_UNCLASSIFIED in sentiment:
            sentiment_match = sentiment_match or has_unclassified
        if not sentiment_match:
            return False

    # Role
    role = filters.get("role")
    if role is not None and role != "__all__":
        if not role:
            return False
        else:
            post_roles = post.get("role_keys")
            if post_roles is None:
                post_roles = [post.get("role_key")] if post.get("role_key") else []
            known_post_roles = {
                value for value in post_roles
                if value in _DASHBOARD_ROLE_FILTER_KEYS[:3]
            }
            if not known_post_roles:
                if "other" not in role:
                    return False
            elif not any(value in role for value in known_post_roles):
                return False

    # Nationalism axes
    for axis in ("cn_nationalism", "us_nationalism"):
        active = filters.get(axis)
        if active is not None and active != "__all__":
            if not active:
                return False
            else:
                post_keys = {
                    classification.get(axis)
                    for classification in scoped_classifications
                    if classification.get(axis)
                }
                if not classifications_by_brand and post.get(axis):
                    post_keys = {post.get(axis)}
                if not post_keys.intersection(active):
                    return False

    # U18A Audience Topics and Geopolitical modes are current-only.  Rows
    # without the current assignment set remain explicitly unavailable and do
    # not match a selected positive key.
    for filter_key, classification_key in (
        ("audience_topics", "audience_topics"),
        ("geopolitical_modes", "geopolitical_modes"),
        ("china_national_stance", "china_national_stance"),
        ("us_national_stance", "us_national_stance"),
    ):
        active = filters.get(filter_key)
        if active is None or active == "__all__":
            continue
        if not active:
            return False
        selected_active = set(active) - _HOME_RESIDUAL_KEYS.get(
            filter_key, frozenset()
        )
        if filter_key.endswith("_stance"):
            values = {
                classification.get(classification_key)
                for classification in scoped_classifications
                if classification.get(f"{classification_key}_status") == "available"
            }
        else:
            values = {
                value
                for classification in scoped_classifications
                if classification.get(f"{classification_key}_status") == "available"
                for value in classification.get(classification_key, [])
            }
        if not classifications_by_brand:
            if filter_key.endswith("_stance"):
                values = {
                    post.get(classification_key)
                } if post.get(f"{classification_key}_status") == "available" else set()
            else:
                values = set(post.get(classification_key) or []) if post.get(
                    f"{classification_key}_status"
                ) == "available" else set()
        value_match = bool(values.intersection(selected_active))
        if filter_key == "audience_topics":
            if _FILTER_NO_AUDIENCE_TOPIC in active:
                value_match = value_match or any(
                    classification.get("classification_status") == "classified"
                    and classification.get("audience_topics_status") == "available"
                    and not classification.get("audience_topics")
                    for classification in scoped_classifications
                )
            if _FILTER_UNCLASSIFIED in active:
                value_match = value_match or has_unclassified
        if not value_match:
            return False

    # Lang
    lang = filters.get("lang")
    if lang is not None and lang != "__all__":
        if not lang:
            return False
        else:
            post_lang = post.get("effective_language", post.get("lang_detected"))
            post_lang = _DASHBOARD_LANG_FILTER_KEYS_BY_PERSISTED_VALUE.get(
                post_lang, post_lang
            )
            if not post_lang:
                if "undetected" not in lang:
                    return False
            elif post_lang in _DASHBOARD_LANG_FILTER_KEYS:
                if post_lang not in lang:
                    return False
            else:
                if "other" not in lang:
                    return False

    # Legacy unsanctioned links remain a separate compatibility path.  They
    # inspect the old post-level flag, while the visible current control
    # inspects only the current Untracked Brand Promotions result.
    legacy_mode = filters.get("unsanctioned")
    legacy_flagged = bool(
        post.get("legacy_unsanctioned", post.get("unsanctioned", False))
    )
    if legacy_mode == "off" and legacy_flagged:
        return False
    if legacy_mode == "only" and not legacy_flagged:
        return False

    mode = filters.get(_HOME_PROMOTION_FILTER) or _default_home_promotion()
    promotion_keys = set(post.get("untracked_brand_promotions") or [])
    if isinstance(mode, list):
        if not promotion_keys.intersection(mode):
            return False
    else:
        is_flagged = bool(promotion_keys)
        if mode == "off" and is_flagged:
            return False
        if mode == "only" and not is_flagged:
            return False

    return True


def _scoped_classification_pairs(brand_scope: Any, *, bounded_feed: bool = False) -> QuerySet:
    """Return post-brand pairs annotated with current classification state."""
    pairs = PostBrand.objects.filter(post_id=OuterRef("tweet_id"))
    if brand_scope not in (None, "__all__"):
        pairs = pairs.filter(brand_id__in=brand_scope)
    classified_state = PostBrandClassificationState.objects.filter(
        post_id=OuterRef("post_id"),
        brand_id=OuterRef("brand_id"),
        contract_version=CONTRACT_VERSION,
        taxonomy_version__in=COMPATIBLE_TAXONOMY_VERSIONS,
        outcome=PostBrandClassificationState.Outcome.CLASSIFIED,
    )
    existence = _PostCorrelatedExists if bounded_feed else Exists
    return pairs.annotate(_is_classified=existence(classified_state))


class _PostCorrelatedExists(Exists):
    """Keep a bounded post predicate tied to its post instead of hashing all history."""

    template = "EXISTS(%(subquery)s OFFSET 0)"


def _filter_home_posts_queryset(
    window_days: int,
    normalized_filters: dict[str, Any],
    *,
    now: datetime,
    queryset: QuerySet | None = None,
    created_at_start: datetime | None = None,
    created_at_end: datetime | None = None,
    deduplicate: bool = True,
    bounded_feed: bool = False,
) -> QuerySet:
    """Return the bounded, set-based Post queryset shared by chart aggregation."""
    queryset = queryset if queryset is not None else Post.objects.all()
    if created_at_start is not None or created_at_end is not None:
        if created_at_start is not None:
            queryset = queryset.filter(created_at__gte=created_at_start)
        if created_at_end is not None:
            queryset = queryset.filter(created_at__lt=created_at_end)
    else:
        queryset = queryset.filter(
            created_at__gte=now - timedelta(days=window_days),
            created_at__lt=now,
        )

    post_exists = _PostCorrelatedExists if bounded_feed else Exists
    for axis in ("brands", "lang"):
        active = normalized_filters.get(axis)
        if active is None or active == "__all__":
            continue
        if not active:
            return queryset.none()
        if axis == "lang":
            queryset = queryset.annotate(_effective_post_language=_post_language_expression())
            known = [
                _DASHBOARD_LANG_PERSISTED_VALUES.get(value, value)
                for value in active
                if value not in {"other", "undetected"}
            ]
            condition = Q(_effective_post_language__in=known)
            if "undetected" in active:
                condition |= Q(_effective_post_language__isnull=True)
            if "other" in active:
                condition |= (
                    ~Q(_effective_post_language__in=_DASHBOARD_LANG_KNOWN_PERSISTED_VALUES)
                    & Q(_effective_post_language__isnull=False)
                )
            queryset = queryset.filter(condition)
        else:
            queryset = queryset.filter(Exists(PostBrand.objects.filter(
                post_id=OuterRef("tweet_id"), brand_id__in=active,
            )))

    brand_scope = normalized_filters.get("brands")
    scoped_classification_pairs = _scoped_classification_pairs(brand_scope, bounded_feed=bounded_feed)

    active_types = normalized_filters.get("post_types")
    if active_types is not None and active_types != "__all__":
        if not active_types:
            return queryset.none()
        current_classified_edge = PostBrandClassificationState.objects.filter(
            post_id=OuterRef("post_id"),
            brand_id=OuterRef("brand_id"),
            contract_version=CONTRACT_VERSION,
            taxonomy_version__in=COMPATIBLE_TAXONOMY_VERSIONS,
            outcome=PostBrandClassificationState.Outcome.CLASSIFIED,
        )
        selected_types = [
            value for value in active_types if value != _FILTER_UNCLASSIFIED
        ]
        type_condition = Q()
        if selected_types:
            stored_types = _dashboard_storage_keys("post_type", selected_types)
            matching_types = PostBrandSignal.objects.filter(
                post_id=OuterRef("tweet_id"), post_type_id__in=stored_types
            ).filter(post_exists(current_classified_edge))
            if brand_scope not in (None, "__all__"):
                matching_types = matching_types.filter(brand_id__in=brand_scope)
            type_condition |= Q(post_exists(matching_types))
        if _FILTER_UNCLASSIFIED in active_types:
            type_condition |= Q(post_exists(
                scoped_classification_pairs.filter(
                    _is_classified=False
                )
            ))
        queryset = queryset.filter(type_condition)

    active_products = normalized_filters.get("product_labels")
    if active_products is not None and active_products != "__all__":
        if not active_products:
            return queryset.none()
        current_classified_edge = PostBrandClassificationState.objects.filter(
            post_id=OuterRef("post_id"),
            brand_id=OuterRef("brand_id"),
            contract_version=CONTRACT_VERSION,
            taxonomy_version__in=COMPATIBLE_TAXONOMY_VERSIONS,
            outcome=PostBrandClassificationState.Outcome.CLASSIFIED,
        )
        selected_products = [
            value for value in active_products
            if value not in _HOME_RESIDUAL_KEYS["product_labels"]
        ]
        product_condition = Q()
        if selected_products:
            stored_products = _dashboard_storage_keys(
                "product_label", selected_products
            )
            matching_products = PostBrandProductLabel.objects.filter(
                post_id=OuterRef("tweet_id"), product_label_id__in=stored_products
            ).filter(post_exists(current_classified_edge))
            if brand_scope not in (None, "__all__"):
                matching_products = matching_products.filter(brand_id__in=brand_scope)
            product_condition |= Q(post_exists(matching_products))
        if _FILTER_NO_PRODUCT_SIGNAL in active_products:
            no_product_pairs = scoped_classification_pairs.filter(
                _is_classified=True
            ).annotate(
                _has_product=post_exists(PostBrandProductLabel.objects.filter(
                    post_id=OuterRef("post_id"), brand_id=OuterRef("brand_id")
                ))
            ).filter(_has_product=False)
            product_condition |= Q(post_exists(no_product_pairs))
        if _FILTER_UNCLASSIFIED in active_products:
            product_condition |= Q(post_exists(
                scoped_classification_pairs.filter(
                    _is_classified=False
                )
            ))
        queryset = queryset.filter(product_condition)

    active_topics = normalized_filters.get("audience_topics")
    if active_topics is not None and active_topics != "__all__":
        if not active_topics:
            return queryset.none()
        audience_revision = AudienceTopicScheme.objects.filter(
            key="ai_audience_topics/v1"
        ).values_list("revision", flat=True).first()
        selected_topics = [
            value for value in active_topics
            if value not in _HOME_RESIDUAL_KEYS["audience_topics"]
        ]
        topic_condition = Q()
        if selected_topics and audience_revision is not None:
            matching_topics = PostBrandAudienceTopic.objects.filter(
                post_id=OuterRef("tweet_id"),
                concept__key__in=selected_topics,
                scheme_id="ai_audience_topics/v1",
                scheme_revision=audience_revision,
            )
            if brand_scope not in (None, "__all__"):
                matching_topics = matching_topics.filter(brand_id__in=brand_scope)
            topic_condition |= Q(Exists(matching_topics))
        if _FILTER_NO_AUDIENCE_TOPIC in active_topics:
            topic_edges = PostBrandAudienceTopic.objects.filter(
                post_id=OuterRef("post_id"),
                brand_id=OuterRef("brand_id"),
                scheme_id="ai_audience_topics/v1",
            )
            if audience_revision is not None:
                topic_edges = topic_edges.filter(scheme_revision=audience_revision)
            no_topic_pairs = scoped_classification_pairs.filter(
                _is_classified=True
            ).annotate(_has_topic=Exists(topic_edges)).filter(_has_topic=False)
            topic_condition |= Q(Exists(no_topic_pairs))
        if _FILTER_UNCLASSIFIED in active_topics:
            topic_condition |= Q(Exists(
                scoped_classification_pairs.filter(
                    _is_classified=False
                )
            ))
        queryset = queryset.filter(topic_condition)

    active_geo = normalized_filters.get("geopolitical_modes")
    if active_geo is not None and active_geo != "__all__":
        if not active_geo:
            return queryset.none()
        matching_geo = PostBrandGeopoliticalMode.objects.filter(
            post_id=OuterRef("tweet_id"), geopolitical_mode_id__in=active_geo,
        ).filter(
            Q(taxonomy_version__icontains="v4")
            | Q(taxonomy_version__icontains="u18a")
        )
        if brand_scope not in (None, "__all__"):
            matching_geo = matching_geo.filter(brand_id__in=brand_scope)
        queryset = queryset.filter(Exists(matching_geo))

    for filter_key, db_field in (
        ("china_national_stance", "china_national_stance_id"),
        ("us_national_stance", "us_national_stance_id"),
    ):
        active = normalized_filters.get(filter_key)
        if active is None or active == "__all__":
            continue
        if not active:
            return queryset.none()
        current_stances = PostBrandClassificationState.objects.filter(
            post_id=OuterRef("tweet_id"),
            **{f"{db_field}__in": active},
        ).filter(
            Q(taxonomy_version__icontains="v4")
            | Q(taxonomy_version__icontains="u18a")
        )
        if brand_scope not in (None, "__all__"):
            current_stances = current_stances.filter(brand_id__in=brand_scope)
        queryset = queryset.filter(Exists(current_stances))

    active_countries = normalized_filters.get("country")
    if active_countries is not None and active_countries != "__all__":
        if not active_countries:
            return queryset.none()
        queryset = queryset.filter(author__based_in_location_id__in=country_places(active_countries))

    active_regions = normalized_filters.get("region")
    if active_regions is not None and active_regions != "__all__":
        if not active_regions:
            return queryset.none()
        queryset = queryset.filter(
            author__based_in_location_id__in=descendant_places(active_regions)
        )

    for axis, current_field, legacy_model, legacy_field in (
        ("sentiment", "sentiment_id", PostBrandSignal, "sentiment_id"),
        (
            "cn_nationalism",
            "china_nationalism_id",
            PostBrandDiscourse,
            "china_nationalism_id",
        ),
        (
            "us_nationalism",
            "us_nationalism_id",
            PostBrandDiscourse,
            "us_nationalism_id",
        ),
    ):
        active = normalized_filters.get(axis)
        if active is None or active == "__all__":
            continue
        if not active:
            return queryset.none()
        selected_values = [
            value for value in active if value != _FILTER_UNCLASSIFIED
        ]
        axis_condition = Q()
        existence = (
            _PostCorrelatedExists
            if not deduplicate and axis == "sentiment" and (bounded_feed or brand_scope not in (None, "__all__"))
            else Exists
        )
        if selected_values:
            current_rows = PostBrandClassificationState.objects.filter(
                post_id=OuterRef("tweet_id"),
                contract_version=CONTRACT_VERSION,
                taxonomy_version__in=COMPATIBLE_TAXONOMY_VERSIONS,
                **{f"{current_field}__in": selected_values},
            )
            if brand_scope not in (None, "__all__"):
                current_rows = current_rows.filter(brand_id__in=brand_scope)

            current_pair = PostBrandClassificationState.objects.filter(
                post_id=OuterRef("post_id"),
                brand_id=OuterRef("brand_id"),
            )
            historical_rows = (
                legacy_model.objects.filter(post_id=OuterRef("tweet_id"))
                .exclude(**{f"{legacy_field}__isnull": True})
                .annotate(_has_current=Exists(current_pair))
                .filter(_has_current=False)
            )
            if brand_scope not in (None, "__all__"):
                historical_rows = historical_rows.filter(brand_id__in=brand_scope)
            historical_rows = (
                historical_rows.values("post_id", "brand_id")
                .annotate(
                    _distinct_values=Count(legacy_field, distinct=True),
                    _selected_values=Count(
                        legacy_field,
                        distinct=True,
                        filter=Q(**{f"{legacy_field}__in": selected_values}),
                    ),
                )
                .filter(_distinct_values=1, _selected_values=1)
            )
            axis_condition |= Q(existence(current_rows)) | Q(existence(historical_rows))
        if axis == "sentiment" and _FILTER_UNCLASSIFIED in active:
            axis_condition |= Q(existence(
                scoped_classification_pairs.filter(
                    _is_classified=False
                )
            ))
        if not deduplicate and axis == "sentiment" and brand_scope not in (None, "__all__"):
            # Reject posts outside the selected brands before checking
            # classification in the bounded feed or chart source query.
            brand_match = _PostCorrelatedExists(PostBrand.objects.filter(
                post_id=OuterRef("tweet_id"), brand_id__in=brand_scope,
            ))
            axis_condition = Case(
                When(brand_match, then=Case(
                    When(axis_condition, then=Value(True)), default=Value(False),
                )),
                default=Value(False),
            )
        queryset = queryset.filter(axis_condition)

    active_roles = normalized_filters.get("role")
    if active_roles is not None and active_roles != "__all__":
        if not active_roles:
            return queryset.none()
        known_roles = _DASHBOARD_ROLE_FILTER_KEYS[:3]
        selected_known = [role for role in active_roles if role in known_roles]
        role_scope = normalized_filters.get("brands")
        role_scope_filter = {}
        if role_scope not in (None, "__all__"):
            role_scope_filter["brand_id__in"] = role_scope
        role_post_filter = {"brand__posts__post__tweet_id": OuterRef("tweet_id")}
        has_known_role = BrandAccount.objects.filter(account__data_source_id="x").filter(
            account_id=OuterRef("author_id"),
            role_id__in=known_roles,
            **role_scope_filter,
            **role_post_filter,
        )
        has_selected_role = BrandAccount.objects.filter(account__data_source_id="x").filter(
            account_id=OuterRef("author_id"),
            role_id__in=selected_known,
            **role_scope_filter,
            **role_post_filter,
        )
        queryset = queryset.annotate(
            _has_known_role=Exists(has_known_role),
            _has_selected_role=Exists(has_selected_role),
        )
        role_condition = Q(_has_selected_role=True)
        if "other" in active_roles:
            role_condition |= Q(_has_known_role=False)
        queryset = queryset.filter(role_condition)

    legacy_mode = normalized_filters.get("unsanctioned")
    if legacy_mode == "off":
        queryset = queryset.filter(unsanctioned_flags__isnull=True)
    elif legacy_mode == "only":
        queryset = queryset.filter(unsanctioned_flags__isnull=False)

    promotion_mode = normalized_filters.get(
        _HOME_PROMOTION_FILTER,
        "off" if u18a_enabled("untracked_brand_promotions") else "any",
    )
    if isinstance(promotion_mode, list):
        if not promotion_mode:
            return queryset.none()
        promotion_match = Q()
        for key in promotion_mode:
            promotion_match |= Q(
                untracked_brand_promotion__promotion_keys__contains=[key]
            )
        queryset = queryset.filter(promotion_match)
    elif promotion_mode == "off":
        queryset = queryset.filter(untracked_brand_promotion__isnull=True)
        if legacy_mode is None:
            queryset = queryset.filter(unsanctioned_flags__isnull=True)
    elif promotion_mode == "only":
        queryset = queryset.filter(untracked_brand_promotion__isnull=False)
    return queryset.distinct() if deduplicate else queryset


# ============================================================================
# Chart serialization (simplified — stub for progressive enhancement)
# ============================================================================


def _home_chart_sidecars(
    window_days: int,
    normalized_filters: dict[str, Any],
    brand_nicknames: list[str],
    locale: str,
    now: datetime,
    computed_at: str,
    *,
    hourly: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read the saved headline separately from cached chart series."""
    from monitor.trend_narrative_projection import project_trend_narrative

    selected_narrative_brands = normalized_filters.get("brands")
    if selected_narrative_brands in (None, "__all__"):
        selected_narrative_brands = None
    projection_scope = {"hourly_roster": brand_nicknames} if hourly else {}
    trend_narrative = project_trend_narrative(
        window_days,
        locale=locale,
        selected_brand_keys=selected_narrative_brands,
        now=now,
        computed_at=computed_at,
        **projection_scope,
    )
    top_voices = {
        "window_days": window_days,
        "computed_at": computed_at,
        "entries": [],
    }
    return trend_narrative, top_voices


def _background_home_pulse(window_days, requested_at, tracked_brands, deadline=None):
    try:
        if deadline is None:
            return _build_home_pulse_payload(
                window_days, now=requested_at, brand_nicknames=tracked_brands,
            )
        with EachRequestBudget(seconds=deadline - monotonic()) as budget, budget.query_scope():
            return _build_home_pulse_payload(
                window_days, now=requested_at, brand_nicknames=tracked_brands,
            )
    finally:
        try:
            connections.close_all()
        finally:
            _HOME_PULSE_WORKER_SLOT.release()


def _add_home_chart_jobs(
    series, totals, *, window_days, normalized, start, end, days, bucket_tzinfo,
):
    """Overlay source-live direct jobs at the chart's actual window."""
    if not days or not _direct_jobs_enabled(normalized):
        return

    from django.db.models.functions import TruncDate, TruncMinute

    jobs = _direct_jobs_queryset(
        window_days=window_days, normalized=normalized, now=end,
        created_at_start=start, created_at_end=end,
    )
    if window_days == 1:
        expression = TruncMinute("_feed_created_at")
    else:
        expression = TruncDate("_feed_created_at", tzinfo=bucket_tzinfo)
    positions = {day: index for index, day in enumerate(days)}
    rows = jobs.annotate(bucket=expression).values("brand_id", "bucket").annotate(count=Count("pk"))
    for row in rows:
        brand, bucket = row["brand_id"], row["bucket"]
        if brand not in series or bucket is None:
            continue
        if window_days == 1:
            index = max(0, int((bucket - start).total_seconds() // 300))
        else:
            index = positions.get(bucket.isoformat(), -1)
        if 0 <= index < len(days):
            series[brand][index] = (series[brand][index] or 0) + row["count"]
            totals[brand] += row["count"]


def _build_home_chart_payload(
    window_days: int,
    filters: dict[str, Any],
    *,
    now: datetime | None = None,
    locale: str = "en",
    brand_projection: list[dict[str, Any]] | None = None,
    bucket_timezone: str = "UTC",
    tracked_only: bool = False,
    prepare: bool = False,
    fresh: bool = False,
) -> dict[str, Any]:
    """Build multi-brand chart payload dict — shared by chart_json and chart_html.

    Both granularities aggregate a bounded, normalized Post subquery. The pulse
    projection shares the same timestamp so a client can commit both atomically.
    """
    from django.db.models.functions import TruncDate, TruncMinute

    if window_days not in ALLOWED_HOME_WINDOWS:
        window_days = HOME_WINDOW_DEFAULT
    bucket_timezone, bucket_tzinfo = _resolve_chart_timezone(
        bucket_timezone if window_days > 1 else "UTC"
    )
    requested_at = now or _dashboard_now()
    from monitor.harvest_coverage import (
        closed_five_minute_boundary,
        latest_scheduled_coverage,
    )

    coverage = latest_scheduled_coverage(requested_at) if window_days == 1 else None
    chart_start = closed_five_minute_boundary(requested_at) - timedelta(days=1)
    chart_end = (
        _one_day_chart_end(requested_at, coverage)
        if window_days == 1 else requested_at
    )
    normalized_filters = _normalize_home_filters(filters)
    tracked_brands = _tracked_home_brand_nicknames() if tracked_only else None
    from monitor.home_count_summary import home_count_cache_token, read_home_counts

    count_token = home_count_cache_token() if window_days > 1 else None
    cache_key = None
    cached_payload = None
    if now is None:
        cache_key = _home_chart_cache_key(
            window_days, normalized_filters, locale, bucket_timezone
        )
        cache_key += (requested_at.date(), count_token)
        if window_days == 1:
            cache_key += (chart_start, chart_end, coverage["run_id"] if coverage else None)
        if tracked_brands is not None:
            cache_key += (tracked_brands,)
        cache_now = monotonic()
        with _HOME_PULSE_CACHE_LOCK:
            cached = _HOME_CHART_CACHE.get(cache_key)
            if cached and cache_now - cached[0] < _HOME_PULSE_CACHE_TTL_SECONDS:
                _HOME_CHART_CACHE.move_to_end(cache_key)
                cached_payload = cached[1]
            elif cached:
                del _HOME_CHART_CACHE[cache_key]
        if cached_payload is not None:
            result = deepcopy(cached_payload)
            stamp = requested_at.isoformat()
            result["computed_at"] = result["fetched_at"] = stamp
            for name in ("pulse", "trend_narrative", "top_voices"):
                if name in result:
                    result[name]["computed_at"] = stamp
            return result

    pulse_future = None
    budget = current_budget()
    if (
        window_days in (7, 30, 365) and connection.vendor == "postgresql"
        and not connection.in_atomic_block and _HOME_PULSE_WORKER_SLOT.acquire(blocking=False)
    ):
        try:
            pulse_future = _HOME_PULSE_WORKER.submit(
                _background_home_pulse, window_days, requested_at, tracked_brands,
                budget.deadline if budget is not None else None,
            )
        except BaseException:
            _HOME_PULSE_WORKER_SLOT.release()
            raise
    else:
        pulse = _build_home_pulse_payload(
            window_days, now=requested_at, brand_nicknames=tracked_brands,
            **({"fresh": True} if prepare or fresh else {}),
        )
    now = chart_end
    local_today = now.astimezone(bucket_tzinfo).date()
    if window_days == 1:
        window_start = chart_start
    else:
        first_day = local_today - timedelta(days=window_days - 1)
        window_start = datetime(
            first_day.year,
            first_day.month,
            first_day.day,
            tzinfo=bucket_tzinfo,
        ).astimezone(UTC)

    if brand_projection is None:
        brand_projection = _live_brand_projection(tracked_only=tracked_only)
    if tracked_brands is not None:
        brand_projection = [
            brand for brand in brand_projection if brand["nickname"] in tracked_brands
        ]
    brand_nicknames = [brand["nickname"] for brand in brand_projection]
    projection_by_nickname = {
        brand["nickname"]: brand for brand in brand_projection
    }

    # Brand narrowing from filter
    brands_filter = normalized_filters.get("brands")
    if brands_filter is not None and brands_filter != "__all__":
        brand_nicknames = [b for b in brand_nicknames if b in brands_filter]

    colors: dict[str, str] = {
        brand: projection_by_nickname[brand]["accent_color"]
        for brand in brand_nicknames
    }
    totals: dict[str, int] = {brand: 0 for brand in brand_nicknames}
    stacked: dict[str, dict[str, list[int]]] = {
        brand: {} for brand in brand_nicknames
    }

    has_post_filters = any(
        axis != "brands"
        and normalized_filters.get(axis) not in (None, "__all__")
        for axis in _HOME_MULTI_VALUE_FILTERS
    )
    if has_post_filters:
        eligible_posts = _filter_home_posts_queryset(
            window_days,
            normalized_filters,
            now=now,
            created_at_start=window_start,
            created_at_end=now,
            queryset=Post.objects.all(),
            deduplicate=False,
        ).order_by().values("tweet_id")
        links = PostBrand.objects.filter(
            brand_id__in=brand_nicknames,
            post_id__in=Subquery(eligible_posts),
        )
    else:
        links = PostBrand.objects.filter(
            brand_id__in=brand_nicknames,
            post__created_at__gte=window_start,
            post__created_at__lt=now,
        )
        legacy_mode = normalized_filters.get("unsanctioned")
        if legacy_mode == "off":
            links = links.filter(post__unsanctioned_flags__isnull=True)
        elif legacy_mode == "only":
            links = links.filter(post__unsanctioned_flags__isnull=False)
        promotion_mode = normalized_filters.get(
            _HOME_PROMOTION_FILTER,
            "off" if u18a_enabled("untracked_brand_promotions") else "any",
        )
        if isinstance(promotion_mode, list):
            if not promotion_mode:
                links = links.none()
            else:
                promotion_match = Q()
                for key in promotion_mode:
                    promotion_match |= Q(
                        post__untracked_brand_promotion__promotion_keys__contains=[key]
                    )
                links = links.filter(promotion_match)
        elif promotion_mode == "off":
            links = links.filter(post__untracked_brand_promotion__isnull=True)
            if legacy_mode is None:
                links = links.filter(post__unsanctioned_flags__isnull=True)
        elif promotion_mode == "only":
            links = links.filter(post__untracked_brand_promotion__isnull=False)

    # Keep the Brand join explicit: a plain brand__nickname projection is
    # optimized to the raw FK, whose ICU-equivalent spelling may differ.
    links = links.annotate(_home_brand=FilteredRelation(
        "brand", condition=Q(brand__is_sentinel=False),
    ))
    if window_days == 1:
        # Complete five-minute buckets only; unsearched tail is absent.
        granularity = "minute"
        bucket_count = max(0, int((chart_end - chart_start).total_seconds() // 300))
        cutoff = chart_start
        days: list[str] = [
            (cutoff + timedelta(minutes=5 * i)).isoformat()
            for i in range(bucket_count)
        ]
        series: dict[str, list[int]] = {
            brand: [0] * bucket_count for brand in brand_nicknames
        }
        aggregate_rows = (
            links.annotate(bucket=TruncMinute("post__created_at"))
            .values("_home_brand__nickname", "bucket")
            .annotate(count=Count("pk"))
        )
        for row in aggregate_rows:
            bucket = row["bucket"]
            if bucket is None:
                continue
            # The queryset applies the exact cutoff before TruncMinute.  A
            # post in the first partial minute truncates just before cutoff,
            # so map that one eligible bucket to the first chart bucket.
            index = max(0, int((bucket - cutoff).total_seconds() // 300))
            brand = row["_home_brand__nickname"]
            if brand in series and 0 <= index < bucket_count:
                series[brand][index] += row["count"]
                totals[brand] += row["count"]
    else:
        # Day granularity (oldest-first labels)
        granularity = "day"
        days = [
            (local_today - timedelta(days=i)).isoformat()
            for i in range(window_days - 1, -1, -1)
        ]
        day_index: dict[str, int] = {d: i for i, d in enumerate(days)}
        series = {
            brand: [0] * window_days for brand in brand_nicknames
        }

        agg_rows = None
        promotion_mode = normalized_filters.get(_HOME_PROMOTION_FILTER)
        legacy_mode = normalized_filters.get("unsanctioned")
        sentiment = normalized_filters.get("sentiment")
        post_types = normalized_filters.get("post_types")
        product_labels = normalized_filters.get("product_labels")
        if (
            isinstance(brands_filter, list) and len(brands_filter) == 1
            and len(brand_nicknames) == 1 and isinstance(sentiment, list)
            and all(
                normalized_filters.get(axis) in (None, "__all__")
                for axis in _HOME_MULTI_VALUE_FILTERS
                if axis not in {"brands", "sentiment"}
            )
        ):
            from monitor.home_sentiment_counts import read_home_sentiment_counts

            agg_rows = read_home_sentiment_counts(
                brand=brand_nicknames[0], sentiments=sentiment,
                start=window_start, end=now, at=requested_at,
                timezone_name=bucket_timezone, promotion_mode=promotion_mode,
                legacy_mode=legacy_mode,
            )
        elif (
            (brands_filter in (None, "__all__") or isinstance(brands_filter, list))
            and any(isinstance(value, list) for value in (sentiment, post_types, product_labels))
            and all(
                normalized_filters.get(axis) in (None, "__all__")
                for axis in _HOME_MULTI_VALUE_FILTERS
                if axis not in {"brands", "sentiment", "post_types", "product_labels"}
            )
        ):
            from monitor.home_sentiment_counts import (
                read_home_multibrand_sentiment_counts,
            )

            agg_rows = read_home_multibrand_sentiment_counts(
                brands=None if brands_filter in (None, "__all__") else brands_filter,
                output_brands=brand_nicknames,
                sentiments=sentiment if isinstance(sentiment, list) else None,
                post_types=(
                    _dashboard_storage_keys("post_type", post_types)
                    + [key for key in post_types if key == _FILTER_UNCLASSIFIED]
                    if isinstance(post_types, list) else None
                ),
                product_labels=(
                    _dashboard_storage_keys("product_label", product_labels)
                    + [key for key in product_labels if key in _HOME_RESIDUAL_KEYS["product_labels"]]
                    if isinstance(product_labels, list) else None
                ),
                start=window_start, end=now, at=requested_at,
                timezone_name=bucket_timezone, promotion_mode=promotion_mode,
                legacy_mode=legacy_mode,
            )
        aligned_midnights = all(
            datetime.combine(
                local_today - timedelta(days=i), datetime.min.time(), tzinfo=bucket_tzinfo
            ).timestamp() % 900 == 0
            for i in range(window_days)
        )
        if not has_post_filters and not isinstance(promotion_mode, list) and aligned_midnights:
            legacy_flag = {"off": False, "only": True}.get(legacy_mode)
            if promotion_mode == "off" and legacy_mode is None:
                legacy_flag = False
            saved = read_home_counts(
                start=window_start, end=now, brand_ids=brand_nicknames,
                timezone_name=bucket_timezone, legacy_flag=legacy_flag,
                promotion_flag={"off": False, "only": True}.get(promotion_mode),
            )
            if saved is not None:
                agg_rows = [{**row, "day": row["bucket"]} for row in saved]
        if agg_rows is None:
            # Canonical identity is important with the case-insensitive FK.
            agg_rows = (
                links.annotate(day=TruncDate("post__created_at", tzinfo=bucket_tzinfo))
                .values("_home_brand__nickname", "day").annotate(count=Count("pk"))
            )
            agg_rows = [{**row, "brand_id": row["_home_brand__nickname"]} for row in agg_rows]

        for row in agg_rows:
            brand = row["brand_id"]
            day_str = row["day"].isoformat() if row["day"] else None
            count = row["count"]
            if brand in series and day_str in day_index:
                idx = day_index[day_str]
                series[brand][idx] += count
                totals[brand] += count

    if not prepare:
        _add_home_chart_jobs(
            series, totals, window_days=window_days, normalized=normalized_filters,
            start=window_start, end=now, days=days, bucket_tzinfo=bucket_tzinfo,
        )

    partial_buckets = []
    if window_days == 1:
        covered_until = datetime.fromisoformat(coverage["chart_end_at"]) if coverage else chart_start
        partial_buckets = [datetime.fromisoformat(day) >= covered_until for day in days]
        for values in series.values():
            for index, partial in enumerate(partial_buckets):
                if partial and values[index] == 0:
                    values[index] = None

    if pulse_future is not None:
        pulse = pulse_future.result()
    computed_at = pulse["computed_at"]
    payload = {
        "days": days,
        "series": series,
        "colors": colors,
        "totals": totals,
        "granularity": granularity,
        "stacked": stacked,
        "window_days": window_days,
        "bucket_timezone": bucket_timezone,
        "computed_at": computed_at,
        "fetched_at": computed_at,
        "harvest_coverage": coverage,
        "partial_buckets": partial_buckets,
        "pulse": pulse,
    }
    if not prepare and not tracked_only:
        payload["trend_narrative"], payload["top_voices"] = _home_chart_sidecars(
            window_days, normalized_filters, brand_nicknames, locale, requested_at, computed_at,
        )
    if cache_key is not None:
        with _HOME_PULSE_CACHE_LOCK:
            cache_timestamp = monotonic()
            _HOME_CHART_CACHE[cache_key] = (cache_timestamp, deepcopy(payload))
            _HOME_CHART_CACHE.move_to_end(cache_key)
            while len(_HOME_CHART_CACHE) > _HOME_CHART_CACHE_MAX_ENTRIES:
                _HOME_CHART_CACHE.popitem(last=False)
    return payload


# ============================================================================
# Views — Multi-brand home
# ============================================================================


def _round_pulse_percent(current: int, prior: int) -> int | None:
    """Return a signed whole percent using decimal half-away-from-zero."""
    if prior == 0:
        return None
    value = (Decimal(current - prior) * Decimal(100)) / Decimal(prior)
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _clear_home_pulse_cache() -> None:
    """Clear bounded shared home projections (used by deterministic tests)."""
    global _STAGING_REVIEW_CLOCK_CACHE
    with _HOME_PULSE_CACHE_LOCK:
        _HOME_CHART_CACHE.clear()
        _HOME_PULSE_CACHE.clear()
        _STAGING_REVIEW_CLOCK_CACHE = None
    cache.delete_many([
        f"home:prepared-fallback:{locale}{suffix}"
        for locale in PREPARED_LOCALES for suffix in ("", ":cooldown")
    ])
    with _DASHBOARD_FILTER_CACHE_LOCK:
        if _DASHBOARD_FILTER_CACHE_KEYS:
            cache.delete_many(list(_DASHBOARD_FILTER_CACHE_KEYS))
            _DASHBOARD_FILTER_CACHE_KEYS.clear()


def _build_home_pulse_payload(
    window_days: int,
    *,
    now: datetime | None = None,
    brand_nicknames: tuple[str, ...] | None = None,
    fresh: bool = False,
) -> dict[str, Any]:
    """Count both equal windows together, retaining brands with no posts."""
    if window_days not in ALLOWED_HOME_WINDOWS:
        window_days = HOME_WINDOW_DEFAULT
    now = now or _dashboard_now()
    from monitor.home_count_summary import (
        home_count_cache_token,
        pulse_count_deadline,
        read_home_counts,
        utc_day,
    )

    comparison_end = utc_day(now) if window_days in (30, 365) else now
    cache_now = monotonic()
    deadline = cache_now + 10.0
    cache_key = window_days if brand_nicknames is None else (window_days, brand_nicknames)
    if window_days in (30, 365):
        with pulse_count_deadline(deadline):
            token = home_count_cache_token()
    else:
        token = None
    with _HOME_PULSE_CACHE_LOCK:
        cached = None if fresh else _HOME_PULSE_CACHE.get(cache_key)
        if (cached and cache_now - cached[0] < _HOME_PULSE_CACHE_TTL_SECONDS
                and cached[1].get("_count_token") == token
                and (window_days in (1, 7) or cached[1].get("comparison_as_of") == comparison_end.isoformat())):
            payload = deepcopy(cached[1])
            payload.pop("_count_token", None)
            payload["computed_at"] = now.isoformat()
            if window_days in (1, 7):
                payload["comparison_as_of"] = now.isoformat()
            return payload

    # All SQL runs outside the process-wide cache lock.
    midpoint = comparison_end - timedelta(days=window_days)
    start = comparison_end - timedelta(days=window_days * 2)
    brands = Brand.objects.filter(is_sentinel=False)
    if brand_nicknames is not None:
        brands = brands.filter(nickname__in=brand_nicknames)
    with pulse_count_deadline(deadline):
        rows = list(brands.values(
            "nickname", "display_name", "display_name_en", "display_name_zh_cn", "accent_color",
        ))
    # Keep a shared allowance for the saved attempt and any exact fallback;
    # otherwise a timed-out saved read can trigger a second full timeout.
    with pulse_count_deadline(deadline):
        saved = read_home_counts(
            start=start, end=comparison_end, midpoint=midpoint,
            brand_ids=[row["nickname"] for row in rows],
        )
    if saved is None:
        with pulse_count_deadline(deadline):
            counts = {
                row["nickname"]: row for row in brands.filter(
                    posts__post__created_at__gte=start,
                    posts__post__created_at__lt=comparison_end,
                ).order_by().values("nickname").annotate(
                    current_count=Count("posts__post_id", filter=Q(posts__post__created_at__gte=midpoint)),
                    prior_count=Count("posts__post_id", filter=Q(posts__post__created_at__lt=midpoint)),
                )
            }
    else:
        counts = {}
        for row in saved:
            counts.setdefault(row["brand_id"], {})[
                "current_count" if row["bucket"] else "prior_count"
            ] = row["count"]
    rows = _home_visible_brand_rows(rows)
    rows.sort(key=lambda row: _home_chart_brand_sort_key(row["nickname"]))
    entries = []
    for row in rows:
        brand_counts = counts.get(row["nickname"], {})
        current = brand_counts.get("current_count", 0)
        prior = brand_counts.get("prior_count", 0)
        delta = _round_pulse_percent(current, prior)
        is_new = prior == 0 and current > 0
        if current == 0 and prior == 0:
            delta = 0
        direction = None if is_new else "up" if delta > 0 else "down" if delta < 0 else "flat"
        entries.append({
            **_brand_projection_fields(row), "current_count": current, "prior_count": prior,
            "delta_percent": delta, "delta_magnitude": abs(delta) if delta is not None else None,
            "status": "new" if is_new else "numeric", "direction": direction,
        })
    payload = {
        "window_days": window_days, "computed_at": now.isoformat(),
        "comparison_as_of": comparison_end.isoformat(), "entries": entries,
    }
    if not fresh:
        with _HOME_PULSE_CACHE_LOCK:
            _HOME_PULSE_CACHE[cache_key] = (cache_now, {**deepcopy(payload), "_count_token": token})
    return payload


def _build_brands_context(
    locale: str | None = None, *, tracked_only: bool = False,
) -> list[dict[str, Any]]:
    """Return pre-merged brand data list for templates.

    Each dict has nickname, display_name, accent_color — so templates
    can iterate without needing dict-lookup filters.

    Brands are ordered by the chart's established presentation order, with
    newly onboarded brands appended alphabetically.

    Pulse values are intentionally absent here; they live in the chart payload
    so initial and refreshed chart/pulse projections share one timestamp.
    """
    return _live_brand_projection(locale, tracked_only=tracked_only)


def _partition_home_brands(
    brands: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split the V22 brand lens without inventing a persistence field."""
    by_nickname = {brand["nickname"]: brand for brand in brands}
    closed = [
        by_nickname[nickname]
        for nickname in _HOME_CLOSED_BRAND_NICKNAMES
        if nickname in by_nickname
    ]
    open_ = [brand for brand in brands if brand["nickname"] not in _HOME_CLOSED_BRAND_NICKNAMES]
    return open_, closed


def _home_preferences_namespace(request: HttpRequest) -> str:
    """Return an opaque stable browser-preference namespace for this viewer."""
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        return "anonymous"
    return "user-" + salted_hmac(
        "pushinweight.home.preferences",
        str(user.pk),
    ).hexdigest()[:16]


def _classification_unavailable_notice(locale: str) -> str:
    """Return the single localized notice used for retired/invalid filters."""
    if _is_zh_locale(locale):
        return "此页面的部分分类筛选不可用，已移除。"
    if _is_ja_locale(locale):
        return "このページでは利用できない分類フィルターを削除しました。"
    return "Some classification filters are unavailable for this page and were removed."


def _home_canonical_url(
    request: HttpRequest,
    requested: dict[str, Any],
    normalized: dict[str, Any],
) -> str:
    """Build a shareable URL after dropping invalid classification values."""
    if not normalized.get("_unavailable_filters"):
        return ""
    params = request.GET.copy()
    raw = params.get("filters")
    if raw:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = {}
        if isinstance(parsed, dict):
            for key in _HOME_MULTI_VALUE_FILTERS + (
                _HOME_PROMOTION_FILTER, "unsanctioned"
            ):
                if key not in parsed or key not in normalized:
                    continue
                if key in normalized.get("_unavailable_filters", []):
                    parsed.pop(key, None)
                    continue
                value = normalized[key]
                if value is None:
                    parsed.pop(key, None)
                elif value == "off" and key == _HOME_PROMOTION_FILTER:
                    parsed.pop(key, None)
                elif value == "any" and key == "unsanctioned":
                    parsed[key] = value
                elif isinstance(value, list):
                    if value:
                        parsed[key] = value
                    else:
                        parsed.pop(key, None)
            params["filters"] = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
    else:
        for key in _HOME_MULTI_VALUE_FILTERS:
            if key not in params:
                continue
            value = normalized.get(key)
            if value is None or not value or value == "__all__":
                params.pop(key, None)
            elif isinstance(value, list):
                params[key] = ",".join(value)
        for key in (_HOME_PROMOTION_FILTER, "unsanctioned"):
            if key in params and key in normalized:
                value = normalized[key]
                if value in {"off", "any"}:
                    params.pop(key, None)
                elif isinstance(value, list):
                    params[key] = ",".join(value)
    split = urlsplit(request.get_full_path())
    return urlunsplit((split.scheme, split.netloc, split.path, urlencode(params, doseq=True), split.fragment))


_HOME_MISS_SECONDS = 1.0
_HOME_CHART_LIVE_MISS_SECONDS = 7.0
_HOME_CHART_MISS_SLOT = BoundedSemaphore()
_HOME_FEED_MISS_SLOT = BoundedSemaphore()


def _open_home_brand_keys(brands):
    open_brands, _ = _partition_home_brands(brands)
    return [brand["nickname"] for brand in open_brands]


def _default_home_promotion():
    return "off" if u18a_enabled("untracked_brand_promotions") else "any"


def _prepared_home_scope(filters, window_days, locale, *, brands=None, normalized=None):
    """Match the open lens and only inputs with the same data semantics."""
    if not settings.PREPARED_READER_HOME_ENABLED or window_days != HOME_WINDOW_DEFAULT:
        return None
    chosen = filters.get("brands")
    if not isinstance(chosen, (list, tuple)):
        return None
    if normalized is None:
        normalized = _normalize_home_filters(filters)
    promotion = _default_home_promotion()
    if (
        normalized["_unavailable_filters"]
        or normalized[_HOME_PROMOTION_FILTER] != promotion
        or normalized.get("unsanctioned") not in (None, promotion)
        or any(
            normalized.get(axis) not in (None, "__all__")
            for axis in _HOME_MULTI_VALUE_FILTERS if axis != "brands"
        )
    ):
        return None
    if brands is None:
        brands = _build_brands_context(locale, tracked_only=True)
    if set(normalized["brands"]) != set(_open_home_brand_keys(brands)):
        return None
    return tuple(normalized["brands"]), brands, normalized


def _home_chart_generation():
    from monitor.home_count_summary import HOME_COUNTS

    return MaterializationState.objects.filter(pk=HOME_COUNTS.dataset_key).values_list(
        "source_generation", flat=True,
    ).first()



def _build_home_chart_data(filters, locale, brands, now, generation):
    if generation is None:
        raise EachChartUnavailable("Homepage chart source generation is unavailable")
    chart = _build_home_chart_payload(
        HOME_WINDOW_DEFAULT, filters, now=now, locale=locale,
        brand_projection=brands, tracked_only=True, prepare=True,
    )
    return {
        "chart": chart,
        "generation": generation,
        "brands": brands,
        "promotion": _default_home_promotion(),
    }


def build_prepared_home(kind, locale, now):
    """Build one open-lens component without recording visitor demand."""
    brands = _build_brands_context(locale, tracked_only=True)
    open_keys = _open_home_brand_keys(brands)
    filters = {"brands": open_keys, "window": HOME_WINDOW_DEFAULT}
    key = ComponentKey(kind, locale, tuple(open_keys))
    if kind == "home-chart":
        data = _live_home_chart_data(filters, locale, brands, now)
        if data is None:
            raise EachChartUnavailable("Homepage chart source generation is unavailable")
    elif kind == "home-feed":
        rows, _, has_more, _ = _feed_page_wire(
            locale=locale, window_days=HOME_WINDOW_DEFAULT, filters=filters,
            now=now, include_geography=True,
        )
        data = _pack_prepared_feed_payload(
            key, now, rows, has_more=has_more, promotion=_default_home_promotion(),
        )
    else:
        raise ValueError(f"Unsupported prepared homepage component {kind}")
    return key, data, None


def build_prepared_home_locales(kind, locales, now):
    """Build home-chart once across locales (series/pulse are locale-independent)."""
    if kind != "home-chart":
        return [(locale, *build_prepared_home(kind, locale, now)) for locale in locales]
    first_locale = locales[0]
    first_brands = _build_brands_context(first_locale, tracked_only=True)
    open_keys = _open_home_brand_keys(first_brands)
    filters = {"brands": open_keys, "window": HOME_WINDOW_DEFAULT}
    base_data = _live_home_chart_data(filters, first_locale, first_brands, now)
    if base_data is None:
        raise EachChartUnavailable("Homepage chart source generation is unavailable")
    entries = []
    for locale in locales:
        brands = first_brands if locale == first_locale else _build_brands_context(locale, tracked_only=True)
        locale_keys = _open_home_brand_keys(brands)
        data = base_data if locale == first_locale else {**base_data, "brands": brands}
        entries.append((locale, ComponentKey(kind, locale, tuple(locale_keys)), data, None))
    return entries


def build_prepared_each_locales(kind, locales, now):
    """Build default Each chart or feed (brand_keys[0], 1d, sentiment) across locales."""
    base_brands = _build_brands_context("en", tracked_only=True)
    brand_keys = [item["nickname"] for item in base_brands]
    if not brand_keys:
        return []
    selected = brand_keys[0]
    tab = "sentiment"
    entries = []
    for locale in locales:
        key = ComponentKey(kind, locale, tuple(brand_keys))
        if kind == "each-chart":
            chart = _each_chart_payload(
                selected, tab, HOME_WINDOW_DEFAULT, locale, bucket_timezone="UTC",
            )
            data = {"brand": selected, "tab": tab, "chart": chart}
        elif kind == "each-feed":
            filters = {
                "brands": [selected],
                "window": HOME_WINDOW_DEFAULT,
                "unsanctioned": "any",
            }
            rows, _, has_more, _ = _feed_page_wire(
                locale=locale,
                window_days=HOME_WINDOW_DEFAULT,
                filters=filters,
                now=now,
                brand_nickname=selected,
                include_geography=True,
            )
            packed = _pack_prepared_feed_payload(
                key, now, rows, has_more=has_more, promotion="any",
            )
            data = {**packed, "brand": selected}
        else:
            raise ValueError(f"Unsupported prepared Each component {kind}")
        entries.append((locale, key, data, None))
    return entries


def build_prepared_each(kind, locale, now):
    entries = build_prepared_each_locales(kind, (locale,), now)
    if not entries:
        return None
    _, key, data, expiry = entries[0]
    return key, data, expiry


def _restore_prepared_each_chart(record, brand, tab, now):
    from copy import deepcopy

    if record is None or not record.cutoff <= now < record.valid_until:
        return None
    data = record.data
    if (
        not isinstance(data, dict)
        or data.get("brand") != brand
        or data.get("tab") != tab
        or not isinstance(data.get("chart"), dict)
    ):
        return None
    return deepcopy(data["chart"])


def _restore_prepared_each_feed(record, brand, filters, locale, now):
    if record is None or not isinstance(record.data, dict):
        return None
    if record.data.get("brand") != brand:
        return None
    normalized = _normalize_home_filters(filters)
    return _restore_prepared_home_feed(record, normalized, locale, now, brand_scope=brand)


def _restore_prepared_home_chart(
    record, brands, normalized, locale, now, generation=None, *, check_generation=True,
):
    if record is None or not record.cutoff <= now < record.valid_until:
        return None
    data = record.data
    chart = data.get("chart")
    if (
        not isinstance(chart, dict)
        or data.get("brands") != brands
        or data.get("promotion") != normalized[_HOME_PROMOTION_FILTER]
        or (
            check_generation
            and (data.get("generation") is None or data["generation"] != generation)
        )
    ):
        return None
    days, series, totals = chart.get("days"), chart.get("series"), chart.get("totals")
    pulse = chart.get("pulse")
    computed_at = chart.get("computed_at")
    if (
        chart.get("window_days") != HOME_WINDOW_DEFAULT
        or chart.get("granularity") != "minute"
        or computed_at != record.cutoff.isoformat()
        or not isinstance(days, list) or len(days) < 2
        or not isinstance(series, dict) or not isinstance(totals, dict)
        or series.keys() != totals.keys()
        or any(not isinstance(values, list) or len(values) != len(days) for values in series.values())
        or not isinstance(pulse, dict) or not isinstance(pulse.get("entries"), list)
    ):
        return None
    try:
        start = datetime.fromisoformat(days[0])
        end = datetime.fromisoformat(days[-1]) + timedelta(minutes=5)
    except (TypeError, ValueError, OverflowError):
        return None
    if start.tzinfo is None or end.tzinfo is None or start >= end:
        return None
    series = {brand: values.copy() for brand, values in series.items()}
    totals = totals.copy()
    payload = {**chart, "series": series, "totals": totals}
    _add_home_chart_jobs(
        series, totals, window_days=HOME_WINDOW_DEFAULT, normalized=normalized,
        start=start, end=end, days=days, bucket_tzinfo=UTC,
    )
    return payload



def _live_home_chart_data(filters, locale, brands, now):
    # Chart series and Pulse read the same source snapshot. Saved summaries
    # are read independently of the chart materialization.
    owns_snapshot = (
        connection.vendor == "postgresql"
        and not connection.in_atomic_block
        and connection.get_autocommit()
    )
    with transaction.atomic():
        if owns_snapshot:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        generation = _home_chart_generation()
        return (
            _build_home_chart_data(filters, locale, brands, now, generation)
            if generation is not None else None
        )


def _home_chart_component(window_days, filters, locale, *, scope=None, record=None,
                          now=None, brands=None, bucket_timezone="UTC",
                          fallback_seconds=_HOME_MISS_SECONDS):
    if scope is None:
        return _build_home_chart_payload(
            window_days, filters, locale=locale, brand_projection=brands,
            bucket_timezone=bucket_timezone, tracked_only=True,
        )
    scope_brands, brands, normalized = scope
    cache_locale = ComponentKey("home-chart", locale, scope_brands).locale
    fallback_key = f"home:prepared-fallback:{cache_locale}"
    cooldown_key = f"{fallback_key}:cooldown"
    with EachRequestBudget(seconds=fallback_seconds) as budget, budget.query_scope():
        cached = _restore_prepared_home_chart(
            record, brands, normalized, locale, now, check_generation=False,
        )
        if cached is not None:
            return cached
        local_record = cache.get(fallback_key)
        if local_record is not None:
            with transaction.atomic():
                generation = _home_chart_generation()
                cached = _restore_prepared_home_chart(
                    local_record, brands, normalized, locale, now, generation,
                )
                if cached is not None:
                    return cached
        if cache.get(cooldown_key) or not _HOME_CHART_MISS_SLOT.acquire(blocking=False):
            raise EachChartUnavailable("Homepage chart live reader is busy")
        try:
            data = _live_home_chart_data(filters, locale, brands, now)
            with transaction.atomic():
                if data is None:
                    return _build_home_chart_payload(
                        window_days, filters, now=now, locale=locale, brand_projection=brands,
                        tracked_only=True, fresh=True,
                    )
                from monitor.harvest_coverage import closed_five_minute_boundary

                expires = min(
                    now + timedelta(seconds=_HOME_PULSE_CACHE_TTL_SECONDS),
                    closed_five_minute_boundary(now) + timedelta(minutes=5),
                )
                fallback = PreparedRecord(now, expires, now, data)
                generation = data["generation"]
                payload = _restore_prepared_home_chart(fallback, brands, normalized, locale, now, generation)
                if payload is None:
                    raise EachChartUnavailable("Homepage chart fallback is unavailable")
                if _home_chart_generation() == generation:
                    cache.set(fallback_key, fallback, timeout=_HOME_PULSE_CACHE_TTL_SECONDS)
                return payload
        except EachChartUnavailable:
            if fallback_seconds > _HOME_MISS_SECONDS:
                cache.set(cooldown_key, True, timeout=3)
            raise
        finally:
            _HOME_CHART_MISS_SLOT.release()


def _home_chart_endpoint(window_days, filters, requested_filters, locale, *, bucket_timezone="UTC",
                         default_summary=False):
    brands = _build_brands_context(locale, tracked_only=True)
    scope = _prepared_home_scope(requested_filters, window_days, locale, brands=brands, normalized=filters)
    store = reader_store() if scope is not None else None
    now = _dashboard_now()
    if store is None:
        payload = _home_chart_component(
            window_days, filters, locale, brands=brands, bucket_timezone=bucket_timezone,
        )
    else:
        key = ComponentKey("home-chart", locale, scope[0])
        record = store.read_many([key], now).get(key)
        payload = _home_chart_component(
            window_days, filters, locale, scope=scope, record=record, now=now,
            fallback_seconds=_HOME_CHART_LIVE_MISS_SECONDS,
        )
    payload["trend_narrative"], payload["top_voices"] = _home_chart_sidecars(
        window_days, {} if default_summary else filters, [brand["nickname"] for brand in brands],
        locale, now, payload["computed_at"], hourly=True,
    )
    return payload


@ensure_csrf_cookie
@bounded_each_request(seconds=10, html=True)
def home(request: HttpRequest) -> HttpResponse:
    """GET / — multi-brand Pushin' Weight home page.

    Shows all enabled brands with accent colors and a time-windowed post feed.
    """
    locale = _resolve_locale(request)
    window_days = _resolve_home_window(request, allow_cookie=False)

    # Pre-merged brand data for template iteration
    brands_data = _build_brands_context(locale, tracked_only=True)
    brand_nicknames = [b["nickname"] for b in brands_data]
    open_brands, closed_brands = _partition_home_brands(brands_data)
    initial_filters = {
        "brands": [brand["nickname"] for brand in open_brands],
        "window": window_days,
    }
    requested_filters = _parse_filters_from_request(request)
    normalized_requested_filters = _normalize_home_filters(requested_filters)
    if requested_filters:
        initial_filters.update({
            key: value
            for key, value in normalized_requested_filters.items()
            if not key.startswith("_")
        })
        # Keep all server projections on the same already-resolved window.
        initial_filters["window"] = window_days

    scope = _prepared_home_scope(initial_filters, window_days, locale, brands=brands_data)
    store = reader_store() if scope is not None else None
    feed_failed = False
    if store is None:
        feed_rows, feed_cursor, feed_has_more, _ = _feed_page_wire(
            locale=locale, window_days=window_days, filters=initial_filters, include_geography=True,
        )
        initial_chart_payload = _home_chart_component(
            window_days, initial_filters, locale, brands=brands_data,
        )
        feed_now = initial_chart_payload["computed_at"]
    else:
        now = _dashboard_now()
        chart_key, feed_key = (
            ComponentKey(kind, locale, scope[0]) for kind in HOME_KINDS
        )
        records = store.read_many([chart_key, feed_key], now)
        try:
            initial_chart_payload = _home_chart_component(
                window_days, initial_filters, locale, scope=scope, record=records.get(chart_key), now=now,
            )
        except EachChartUnavailable:
            log.warning("Homepage chart did not complete within its serving allowance")
            initial_chart_payload = None
        try:
            feed_rows, feed_cursor, feed_has_more, _ = _home_feed_component(
                window_days, initial_filters, locale, scope, records.get(feed_key), now,
            )
        except EachChartUnavailable:
            log.warning("Homepage feed did not complete within its serving allowance")
            feed_rows, feed_cursor, feed_has_more = [], None, False
            feed_failed = True
        feed_now = now.isoformat()

    summary_now = _dashboard_now()
    trend_narrative, top_voices = _home_chart_sidecars(
        window_days, normalized_requested_filters, brand_nicknames, locale, summary_now,
        initial_chart_payload["computed_at"] if initial_chart_payload is not None else summary_now.isoformat(),
        hourly=True,
    )
    if initial_chart_payload is not None:
        initial_chart_payload["applied_filters"] = initial_filters
        initial_chart_payload["trend_narrative"] = trend_narrative
        initial_chart_payload["top_voices"] = top_voices
    chart_context = initial_chart_payload or {}
    sentiment_keys = list(
        SentimentKey.objects.order_by("key").values_list("key", flat=True)
    )
    filter_entries = _dashboard_filter_entries(locale, sentiment_keys)

    context = {
        "brands": brands_data,
        "open_brands": open_brands,
        "closed_brands": closed_brands,
        "top_voices": top_voices["entries"],
        "trend_narrative": trend_narrative,
        "brand_count": len(brands_data),
        "brand_nicknames_json": json.dumps(brand_nicknames),
        "applied_filters_json": json.dumps(initial_filters),
        "feed": {
            "rows": feed_rows,
            "next_cursor": feed_cursor,
            "has_more": feed_has_more,
            "unavailable": feed_failed,
        },
        "chart_unavailable": initial_chart_payload is None,
        "prepared_default_policy": (
            store is not None and "unsanctioned" not in requested_filters
            and "unsanctioned" not in initial_filters
        ),
        "active_locale": locale,
        "is_zh_chrome": _is_zh_locale(locale),
        "is_ja_chrome": _is_ja_locale(locale),
        "home_window_days": window_days,
        "feed_now_iso": feed_now,
        "allowed_home_windows": list(ALLOWED_HOME_WINDOWS),
        "app_name_zh": APP_DISPLAY_NAME_ZH,
        "app_name_en": APP_DISPLAY_NAME_EN,
        "app_title_zh": APP_TITLE_ZH,
        "home_preferences_namespace": _home_preferences_namespace(request),
        "classification_unavailable_notice": (
            _classification_unavailable_notice(locale)
            if normalized_requested_filters.get("_unavailable_filters") else ""
        ),
        "canonical_home_url": _home_canonical_url(
            request, requested_filters, normalized_requested_filters
        ),
        "country_flag_codes_json": json.dumps(sorted(COUNTRY_FLAG_CODES)),
        **filter_entries,
        "pulse": chart_context.get("pulse", {}),
        "payload": json.dumps(initial_chart_payload),
    }
    return render(request, "monitor/home.html", context)


_EACH_TABS = (
    ("sentiment", "sentiment_entries"),
    ("post_types", "post_type_entries"),
    ("lang", "lang_entries"),
    ("role", "role_entries"),
    ("audience_topics", "audience_topic_entries"),
    ("geopolitical_modes", "geopolitical_mode_entries"),
    ("product_labels", "product_label_entries"),
    ("untracked_brand_promotions", "untracked_brand_promotion_entries"),
)
_EACH_FIXED_BOTTOM = {
    "sentiment": (_FILTER_UNCLASSIFIED, "neutral", "mixed", "negative", "positive"),
    "post_types": (_FILTER_UNCLASSIFIED, "other"),
    "lang": ("undetected", "other", "en"),
    "role": ("other", "official", "staff", "community"),
    "audience_topics": (_FILTER_UNCLASSIFIED, _FILTER_NO_AUDIENCE_TOPIC),
    "product_labels": (_FILTER_UNCLASSIFIED, _FILTER_NO_PRODUCT_SIGNAL),
}
_EACH_FIXED_COLORS = {
    _FILTER_UNCLASSIFIED: "#cbd5e1",
    "undetected": "#cbd5e1",
    "neutral": "#000000",
    "other": "#000000",
    _FILTER_NO_AUDIENCE_TOPIC: "#000000",
    _FILTER_NO_PRODUCT_SIGNAL: "#000000",
    "mixed": "#8b5cf6",
    "negative": "#ef4444",
    "positive": "#3b82f6",
}


def _each_reference_counts(tab: str, at: datetime, *, cache_result: bool) -> dict[str, int]:
    """Rank variable categories from DeepSeek's latest three UTC calendar days."""
    slot = int(at.timestamp() // 300)
    cache_key = f"each:deepseek-rank:{tab}:{slot}"
    if cache_result:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
    reference = _each_chart_payload(
        "deepseek", tab, 3, "en", now=at, bucket_timezone="UTC", _rank=False
    )
    counts = {key: sum(values) for key, values in reference["series"].items()}
    if cache_result:
        cache.set(cache_key, counts, timeout=300)
    return counts


def _each_ordered_entries(
    tab: str, entries: list[dict[str, Any]], at: datetime, *, cache_result: bool,
) -> list[dict[str, Any]]:
    fixed = _EACH_FIXED_BOTTOM.get(tab, ())
    reference = {} if all(entry["key"] in fixed for entry in entries) else _each_reference_counts(
        tab, at, cache_result=cache_result
    )
    fixed_position = {key: index for index, key in enumerate(fixed)}
    return sorted(entries, key=lambda entry: (
        0 if entry["key"] in fixed_position else 1,
        fixed_position.get(entry["key"], 0) if entry["key"] in fixed_position
        else -reference.get(entry["key"], 0),
        entry["key"],
    ))


def _each_tab_entries(locale: str) -> dict[str, list[dict[str, Any]]]:
    entries = _dashboard_filter_entries(
        locale, list(SentimentKey.objects.order_by("key").values_list("key", flat=True))
    )
    enabled = {
        "audience_topics": bool(_DASHBOARD_AUDIENCE_TOPIC_KEYS),
        "geopolitical_modes": bool(_DASHBOARD_GEOPOLITICAL_MODE_KEYS),
        "untracked_brand_promotions": bool(_DASHBOARD_UNTRACKED_PROMOTION_KEYS),
    }
    return {
        tab: entries[source]
        for tab, source in _EACH_TABS
        if entries[source] and enabled.get(tab, True)
    }


def _each_assign_keys(tab, fact, keys, brand):
    """Apply existing category semantics once per distinct raw-fact signature."""
    recognized = (
        fact.get("state_contract_version") == CONTRACT_VERSION
        and fact.get("state_taxonomy_version") in COMPATIBLE_TAXONOMY_VERSIONS
    )
    classified = recognized and fact.get("state_outcome") == "classified"
    if tab == "sentiment":
        if fact.get("state_present") and fact.get("state_brand_id") == brand:
            value = fact.get("state_sentiment") if recognized else None
        else:
            legacy = dict(zip(fact["legacy_sentiment_brand_ids"], fact["legacy_sentiment_values"], strict=True))
            value = legacy.get(brand)
        return {value or _FILTER_UNCLASSIFIED}
    if tab == "post_types":
        assigned = {
            _dashboard_canonical_key("post_type", raw)
            for raw in fact["post_type_keys"]
            if classified and raw != "events_opportunities"
        } & keys
        return assigned or {_FILTER_UNCLASSIFIED}
    if tab == "product_labels":
        assigned = {
            canonicalize_taxonomy_key("product_label", raw)
            for raw in fact["product_label_keys"] if classified
        } & keys
        return assigned or {_FILTER_NO_PRODUCT_SIGNAL if classified else _FILTER_UNCLASSIFIED}
    if tab == "audience_topics":
        if fact["audience_revision"] is None:
            return {_FILTER_UNCLASSIFIED}
        assigned = {_dashboard_canonical_key("audience_topic", raw) for raw in fact["audience_topic_keys"]} & keys
        version = (fact.get("state_taxonomy_version") or "").lower()
        return assigned or {_FILTER_NO_AUDIENCE_TOPIC if "v4" in version or "u18a" in version else _FILTER_UNCLASSIFIED}
    if tab == "geopolitical_modes":
        return {
            _dashboard_canonical_key("geopolitical_mode", raw)
            for version, raw in zip(fact["geopolitical_mode_versions"], fact["geopolitical_mode_keys"], strict=True)
            if "v4" in version.lower() or "u18a" in version.lower()
        } & keys
    if tab == "untracked_brand_promotions":
        return {_dashboard_canonical_key("untracked_brand_promotion", raw) for raw in fact["promotion_keys"]} & keys
    if tab == "role":
        role = fact.get("role_key")
        return {role if role in keys and role != "other" else "other"}
    detected = fact["effective_language"]
    normalized = normalize_display_language(detected)
    key = _DASHBOARD_LANG_FILTER_KEYS_BY_PERSISTED_VALUE.get(normalized, normalized)
    return {key if key in keys else "other" if key else "undetected"}



def _each_chart_payload(
    brand: str, tab: str, window_days: int, locale: str,
    *, now: datetime | None = None, bucket_timezone: str = "UTC", _rank: bool = True,
) -> dict[str, Any]:
    """Count one brand's current classification assignments without a feed row cap."""
    from monitor.each_chart_facts import read_each_fact_groups

    at = now or _dashboard_now()
    from monitor.harvest_coverage import (
        closed_five_minute_boundary,
        latest_scheduled_coverage,
    )

    coverage = latest_scheduled_coverage(at) if window_days == 1 else None
    requested_at = at
    timezone_name, tzinfo = _resolve_chart_timezone(
        bucket_timezone if window_days > 1 else "UTC"
    )
    local_today = at.astimezone(tzinfo).date()
    if window_days == 1:
        start = closed_five_minute_boundary(at) - timedelta(days=1)
        at = _one_day_chart_end(at, coverage)
        buckets = max(0, int((at - start).total_seconds() // 300))
        labels = [(start + timedelta(minutes=5 * i)).isoformat() for i in range(buckets)]
    else:
        first = local_today - timedelta(days=window_days - 1)
        start = datetime(first.year, first.month, first.day, tzinfo=tzinfo).astimezone(UTC)
        labels = [(first + timedelta(days=i)).isoformat() for i in range(window_days)]
    entries = _each_tab_entries(locale)[tab]
    keys = [entry["key"] for entry in entries]
    # Use the same ordered accent palette that colors the homepage model lines.
    palette = [item["accent_color"] for item in _build_brands_context()] or [_DEFAULT_BRAND_ACCENT]
    series = {key: [0] * len(labels) for key in keys}
    totals = [0] * len(labels)
    day_index = {day: index for index, day in enumerate(labels)} if window_days > 1 else {}

    groups = read_each_fact_groups(
        brand, tab, start, at, "day" if window_days > 1 else "minute",
        timezone_name, requested_at,
    )
    budget = current_budget()
    key_set = set(keys)
    for ordinal, fact in enumerate(groups):
        if budget is not None and ordinal % 256 == 0:
            budget.remaining_ms()
        bucket = fact["bucket"]
        index = day_index.get(bucket.isoformat()) if window_days > 1 else bucket
        if index is None or not 0 <= index < len(labels):
            continue
        count = fact["count"]
        totals[index] += count
        for key in _each_assign_keys(tab, fact, key_set, brand):
            if key in series:
                series[key][index] += count

    original_colors = {entry["key"]: palette[i % len(palette)] for i, entry in enumerate(entries)}
    if _rank:
        entries = _each_ordered_entries(tab, entries, at, cache_result=now is None)
    return {
        "brand": brand, "tab": tab, "window_days": window_days,
        "bucket_timezone": timezone_name, "granularity": "minute" if window_days == 1 else "day",
        "days": labels, "series": series, "totals": totals,
        "entries": [{"key": entry["key"], "label": entry["label"],
                     "color": _EACH_FIXED_COLORS.get(entry["key"], original_colors[entry["key"]])}
                    for entry in entries],
        "counting_unit": "posts" if tab in {"sentiment", "lang", "role"} else "label_assignments",
        "computed_at": requested_at.isoformat(), "harvest_coverage": coverage,
    }


@ensure_csrf_cookie
@bounded_each_request(html=True, error_locale=lambda request: _resolve_locale(request, persist=False))
def dashboard_each(request: HttpRequest) -> HttpResponse:
    locale = _resolve_locale(request)
    window_days = _resolve_home_window(request)
    brands = _build_brands_context(locale, tracked_only=True)
    brand_keys = [item["nickname"] for item in brands]
    selected = request.GET.get("brand")
    if selected not in brand_keys:
        selected = brand_keys[0] if brand_keys else None
    tabs = _each_tab_entries(locale)
    selected_tab = request.GET.get("tab", "sentiment")
    if selected_tab not in tabs:
        selected_tab = next(iter(tabs), "sentiment")
    filters = {"brands": [selected] if selected else [], "window": window_days, "unsanctioned": "any"}
    summary_now = _dashboard_now()
    feed_rows = cursor = has_more = None
    pulse = None
    initial_each_chart = None

    default_prepared_eligible = (
        settings.PREPARED_READER_EACH_ENABLED
        and selected is not None
        and window_days == HOME_WINDOW_DEFAULT
        and brand_keys
        and selected == brand_keys[0]
        and selected_tab == "sentiment"
    )
    if default_prepared_eligible:
        store = reader_store()
        if store is not None:
            open_keys = tuple(_open_home_brand_keys(brands))
            home_chart_key = ComponentKey("home-chart", locale, open_keys)
            each_chart_key = ComponentKey("each-chart", locale, tuple(brand_keys))
            each_feed_key = ComponentKey("each-feed", locale, tuple(brand_keys))
            records = store.read_many([home_chart_key, each_chart_key, each_feed_key], summary_now)
            home_chart_rec = records.get(home_chart_key)
            if (
                home_chart_rec is not None
                and isinstance(home_chart_rec.data, dict)
                and isinstance(home_chart_rec.data.get("chart"), dict)
                and isinstance(home_chart_rec.data["chart"].get("pulse"), dict)
                and home_chart_rec.data.get("brands") == brands
            ):
                pulse = home_chart_rec.data["chart"]["pulse"]
            initial_each_chart = _restore_prepared_each_chart(
                records.get(each_chart_key), selected, selected_tab, summary_now,
            )
            restored_feed = _restore_prepared_each_feed(
                records.get(each_feed_key), selected, filters, locale, summary_now,
            )
            if restored_feed is not None:
                feed_rows, cursor, has_more, _ = restored_feed

    if feed_rows is None:
        feed_rows, cursor, has_more, _ = _feed_page_wire(
            locale=locale, window_days=window_days, filters=filters,
            brand_nickname=selected, include_geography=True,
        )
    if pulse is None:
        pulse = _build_home_pulse_payload(
            window_days, now=summary_now, brand_nicknames=tuple(brand_keys),
        )
    from monitor.each_headline import headline_context

    headline = headline_context(
        brand=selected, window_days=window_days, locale=locale, now=summary_now,
    )
    context = {
        "active_locale": locale, "is_zh_chrome": _is_zh_locale(locale),
        "is_ja_chrome": _is_ja_locale(locale), "app_name_zh": APP_DISPLAY_NAME_ZH,
        "app_name_en": APP_DISPLAY_NAME_EN, "app_title_zh": APP_TITLE_ZH,
        "home_window_days": window_days, "allowed_home_windows": list(ALLOWED_HOME_WINDOWS),
        "home_preferences_namespace": _home_preferences_namespace(request),
        "brand_nicknames_json": json.dumps(brand_keys), "applied_filters_json": json.dumps(filters),
        "country_flag_codes_json": json.dumps(sorted(COUNTRY_FLAG_CODES)),
        "feed_now_iso": pulse["computed_at"],
        "feed": {"rows": feed_rows, "next_cursor": cursor, "has_more": has_more},
        "pulse": pulse, "top_voices": headline["top_voices"],
        "trend_narrative": headline["trend_narrative"],
        "selected_brand": selected, "selected_tab": selected_tab,
        "each_tabs": tabs,
        "initial_each_chart": initial_each_chart,
    }
    return render(request, "monitor/dashboard_each.html", context)


@bounded_each_request()
def dashboard_each_chart_json(request: HttpRequest) -> JsonResponse:
    locale = _resolve_locale(request)
    brand = request.GET.get("brand", "")
    tab = request.GET.get("tab", "sentiment")
    brands = _build_brands_context(locale, tracked_only=True)
    brand_keys = [item["nickname"] for item in brands]
    if brand not in set(brand_keys):
        return JsonResponse({"error": "invalid brand"}, status=400)
    if tab not in _each_tab_entries(locale):
        return JsonResponse({"error": "invalid tab"}, status=400)
    window_days = _resolve_home_window(request)
    bucket_timezone = request.GET.get("tz", "UTC")
    if (
        settings.PREPARED_READER_EACH_ENABLED
        and window_days == HOME_WINDOW_DEFAULT
        and tab == "sentiment"
        and bucket_timezone == "UTC"
        and brand_keys
        and brand == brand_keys[0]
    ):
        store = reader_store()
        if store is not None:
            now = _dashboard_now()
            key = ComponentKey("each-chart", locale, tuple(brand_keys))
            cached = _restore_prepared_each_chart(
                store.read_many([key], now).get(key), brand, tab, now,
            )
            if cached is not None:
                return JsonResponse(cached)
    return JsonResponse(_each_chart_payload(
        brand, tab, window_days, locale,
        bucket_timezone=bucket_timezone,
    ))


@require_GET
@bounded_each_request(seconds=3, error='headline_timeout')
def dashboard_each_headline_json(request: HttpRequest) -> JsonResponse:
    from django.template.loader import render_to_string

    from monitor.each_headline import headline_context

    locale = _resolve_locale(request)
    brand = request.GET.get('brand', '')
    if brand not in {row['nickname'] for row in _build_brands_context(locale, tracked_only=True)}:
        return JsonResponse({'error': 'invalid brand'}, status=400)
    raw_window = request.GET.get('window')
    if raw_window is not None and raw_window not in map(str, ALLOWED_HOME_WINDOWS):
        return JsonResponse({'error': 'invalid window'}, status=400)
    window_days = _resolve_home_window(request)
    context = headline_context(brand=brand, window_days=window_days, locale=locale, now=_dashboard_now())
    response = JsonResponse({
        'brand': brand, 'window_days': window_days, 'locale': locale,
        'computed_at': context['trend_narrative']['computed_at'],
        'html': render_to_string('monitor/_each_headline.html', context, request=request),
    })
    response['Cache-Control'] = 'no-store'
    return response


# ============================================================================
# Views — Single-brand home
# ============================================================================


@login_required
def home_internal(request: HttpRequest) -> HttpResponse:
    """GET /internal/ — legacy multi-brand Pushin' Weight home (pre-v22 chrome).

    U1 (route split): legacy home moved here when v22 chrome replaced /.
    Renders the pre-v22 home.html template (now saved as home_internal.html).
    Same data layer as the v22 home (sharing _resolve_locale, _resolve_home_window,
    _build_brands_context, _get_feed_posts, _post_to_wire, _build_home_chart_payload)
    so behavior is identical except for the visual chrome.
    """
    locale = _resolve_locale(request)
    window_days = _resolve_home_window(request)

    brands_data = _build_brands_context(locale)
    brand_nicknames = [b["nickname"] for b in brands_data]

    feed_rows, feed_cursor, feed_has_more, _normalized_feed_filters = _feed_page_wire(
        locale=locale,
        window_days=window_days,
        filters={"unsanctioned": "any"},
    )

    initial_chart_payload = _build_home_chart_payload(
        window_days,
        {},
        brand_projection=brands_data,
    )
    initial_chart_payload["applied_filters"] = {}
    filter_entries = _dashboard_filter_entries(
        locale,
        list(SentimentKey.objects.order_by("key").values_list("key", flat=True)),
    )

    context = {
        "brands": brands_data,
        "brand_count": len(brands_data),
        "brand_nicknames_json": json.dumps(brand_nicknames),
        "applied_filters_json": json.dumps({}),
        "feed": {
            "rows": feed_rows,
            "next_cursor": feed_cursor,
            "has_more": feed_has_more,
        },
        "active_locale": locale,
        "is_zh_chrome": _is_zh_locale(locale),
        "is_ja_chrome": _is_ja_locale(locale),
        "home_window_days": window_days,
        "feed_now_iso": initial_chart_payload["computed_at"],
        "allowed_home_windows": list(ALLOWED_HOME_WINDOWS),
        "app_name_zh": APP_DISPLAY_NAME_ZH,
        "app_name_en": APP_DISPLAY_NAME_EN,
        "app_title_zh": APP_TITLE_ZH,
        **filter_entries,
        "role_keys": _DASHBOARD_ROLE_FILTER_KEYS,
        "lang_entries": [{"key": k, "label": _DASHBOARD_LANG_DISPLAY_NAMES.get(k, k)} for k in _DASHBOARD_LANG_FILTER_KEYS],
        "nationalism_keys": _DASHBOARD_NATIONALISM_KEYS,
        "pulse": initial_chart_payload["pulse"],
        "payload": json.dumps(initial_chart_payload),
    }
    return render(request, "monitor/home_internal.html", context)


@login_required
def brand_home(
    request: HttpRequest,
    brand: str,
) -> HttpResponse:
    """GET /brands/<brand>/ — single-brand drill-down page."""
    locale = _resolve_locale(request)
    window_days = _resolve_home_window(request)

    # Validate brand exists
    try:
        brand_obj = Brand.objects.get(nickname=brand, is_sentinel=False)
    except Brand.DoesNotExist:
        raise Http404("Brand not found")

    feed_rows, feed_cursor, feed_has_more, _normalized_feed_filters = _feed_page_wire(
        locale=locale,
        window_days=window_days,
        filters={"unsanctioned": "any"},
        brand_nickname=brand,
    )

    brand_projection = _brand_projection_fields(brand_obj, locale)
    display_name = brand_projection["display_name"]
    accent_color = brand_projection["accent_color"]

    # Initial chart payload so the canvas renders on first load (no placeholder flash)
    initial_brand_chart_payload = _build_brand_chart_payload(
        brand, window_days, {}, "post_type", locale=locale
    )
    initial_brand_chart_payload["applied_filters"] = {}
    filter_entries = _dashboard_filter_entries(
        locale,
        list(SentimentKey.objects.order_by("key").values_list("key", flat=True)),
    )

    context = {
        "applied_filters_json": json.dumps({}),
        "brand_obj": {
            "nickname": brand,
            "display_name": display_name,
            "accent_color": accent_color,
        },
        "brand_id": brand,
        "feed": {
            "rows": feed_rows,
            "next_cursor": feed_cursor,
            "has_more": feed_has_more,
        },
        "active_locale": locale,
        "is_zh_chrome": _is_zh_locale(locale),
        "is_ja_chrome": _is_ja_locale(locale),
        "home_window_days": window_days,
        "feed_now_iso": initial_brand_chart_payload["fetched_at"],
        "allowed_home_windows": list(ALLOWED_HOME_WINDOWS),
        "app_name_zh": APP_DISPLAY_NAME_ZH,
        "app_name_en": APP_DISPLAY_NAME_EN,
        "app_title_zh": APP_TITLE_ZH,
        **filter_entries,
        "role_keys": _DASHBOARD_ROLE_FILTER_KEYS,
        "lang_entries": [{"key": k, "label": _DASHBOARD_LANG_DISPLAY_NAMES.get(k, k)} for k in _DASHBOARD_LANG_FILTER_KEYS],
        "nationalism_keys": _DASHBOARD_NATIONALISM_KEYS,
        "payload": json.dumps(initial_brand_chart_payload),
    }
    return render(request, "monitor/brand_home.html", context)


# ============================================================================
# Cursor pagination helpers (U2 — cursor-based feed pagination)
# ============================================================================

# Supported sort columns (mirrors _FEED_SORT_COLUMNS in x_monitor/dashboard.py)
_FEED_SORT_COLUMNS: dict[str, str] = {
    "created_at": "created_at",
    "like_count": "like_count",
}
_FEED_DEFAULT_SORT = "created_at"
_FEED_DEFAULT_ORDER = "desc"


def _decode_cursor(cursor: str | None) -> tuple[str, str] | None:
    """Decode a cursor token. Returns (created_at_iso, tweet_id) or None.

    Format: "<iso>|<tweet_id>". Uses pipe as separator because pipe is
    not legal in ISO 8601 timestamps or Twitter tweet IDs.
    """
    if not cursor or "|" not in cursor:
        return None
    iso, _, tweet_id = cursor.partition("|")
    if not iso or not tweet_id:
        return None
    return iso.strip(), tweet_id.strip()


def _serialize_feed_row(
    post: dict[str, Any],
    locale: str,
    *,
    active_brand_scope: str | list[str] | tuple[str, ...] | set[str] | None = "__all__",
    include_geography: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    '''Serialize one enriched post dict to the feed wire shape.

    The enriched dict comes from _enrich_posts_with_classifications and
    already carries classifications_by_brand, brands, brand_nicknames,
    account, label_cache_by_locale, etc.
    '''
    text_translated, is_translated = _pick_translation(post, locale)
    text_original = post.get("text")
    label_cache = post.get("label_cache_by_locale", {}).get(locale, {})

    def _labelize(family: str, key: str | None) -> dict[str, str] | None:
        label = _localize_classification_value(family, key, locale, label_cache)
        if not key:
            return None
        return {"key": key, "label": label if label is not None else key}

    classifications: dict[str, dict[str, Any]] = {}
    for nick, cls in (post.get("classifications_by_brand") or {}).items():
        status = cls.get("classification_status", "historical_untyped")
        audience_status = cls.get("audience_topics_status", "unavailable")
        geo_status = cls.get("geopolitical_modes_status", "unavailable")
        cn_stance_status = cls.get(
            "china_national_stance_status", "unavailable"
        )
        us_stance_status = cls.get("us_national_stance_status", "unavailable")
        classifications[nick] = {
            "product_labels": [
                v for v in (
                    _labelize("product_label", k)
                    for k in (cls.get("product_labels") or [])
                ) if v is not None
            ],
            "post_types": [
                v for v in (
                    _labelize("post_type", k)
                    for k in (cls.get("post_types") or [])
                ) if v is not None
            ],
            "sentiments": [
                v for v in (
                    _labelize("sentiment", k)
                    for k in (cls.get("sentiments") or [])
                ) if v is not None
            ],
            "cn_nationalism": _labelize("nationalism", cls.get("cn_nationalism")),
            "us_nationalism": _labelize("nationalism", cls.get("us_nationalism")),
            "audience_topics": [
                v for v in (
                    _labelize("audience_topic", k)
                    for k in (cls.get("audience_topics") or [])
                ) if v is not None
            ] if audience_status == "available" else [],
            "audience_topics_status": audience_status,
            "geopolitical_modes": [
                v for v in (
                    _labelize("geopolitical_mode", k)
                    for k in (cls.get("geopolitical_modes") or [])
                ) if v is not None
            ] if geo_status == "available" else [],
            "geopolitical_modes_status": geo_status,
            "china_national_stance": (
                _labelize("national_stance", cls.get("china_national_stance"))
                if cn_stance_status == "available" else None
            ),
            "china_national_stance_status": cn_stance_status,
            "us_national_stance": (
                _labelize("national_stance", cls.get("us_national_stance"))
                if us_stance_status == "available" else None
            ),
            "us_national_stance_status": us_stance_status,
            "role_label": cls.get("role_label"),
            "classification_status": status,
            "classification_status_label": _classification_status_label(status, locale),
            "scalar_source": cls.get("scalar_source", "unknown"),
            "conflicts": list(cls.get("conflicts") or []),
        }

    brands = [
        _brand_projection_fields(brand, locale)
        for brand in (post.get("brands") or [])
    ]

    account_wire = dict(post.get("account") or {})
    if _is_zh_locale(locale) or _is_ja_locale(locale):
        account_wire["followers_pretty"] = _pretty_followers(account_wire.get("followers_count") or 0, locale)
    geography_source = account_wire.pop("_geography_source", None)
    account_handle = account_wire.get("handle") or post.get("author_handle") or "@unknown"
    account_wire["handle"] = account_handle
    account_wire["display_name"] = _feed_account_display_name(
        account_wire.get("display_name"), post.get("author_name"), account_handle
    )
    display_role = _display_role_key(
        post.get("role_keys") or [account_wire.get("role_key") or account_wire.get("role")]
    )
    account_wire["role"] = display_role
    account_wire["role_label"] = _display_role_label(
        display_role, locale, label_cache
    )
    if include_geography:
        account_wire["geography"] = _feed_geography_wire(
            geography_source, locale
        )

    display_fields = _v22_feed_display_fields(
        classifications,
        locale=locale,
        active_brand_scope=active_brand_scope,
        created_at=post.get("created_at"),
        account=account_wire,
        like_count=post.get("like_count"),
        retweet_count=post.get("retweet_count"),
        reply_count=post.get("reply_count"),
        author_handle=post.get("author_handle"),
        now=now,
    )
    unsanctioned = post.get("unsanctioned", False)
    signal_inspections = _feed_signal_inspections(
        classifications,
        brands,
        locale,
        unsanctioned=unsanctioned,
    )

    processing_badges = _processing_badges(post, locale)
    return {
        "tweet_id": post["tweet_id"],
        "created_at": post.get("created_at"),
        "created_at_iso": post.get("created_at"),
        "lang_detected": post.get("lang_detected"),
        "effective_language": post.get("effective_language", post.get("lang_detected")),
        "language_display": _compact_language_display(
            post.get("effective_language", post.get("lang_detected")), locale
        ),
        "language_undetected": _language_undetected(
            post.get("effective_language", post.get("lang_detected"))
        ),
        "language_inspection": _language_inspection(post.get("enrichment_stages", {}), locale),
        "text": text_original,
        "text_original": text_original,
        "text_translated": text_translated,
        "is_translated": is_translated,
        "text_en": post.get("text_en"),
        "text_zh_cn": post.get("text_zh_cn"),
        "text_ja": post.get("text_ja"),
        "commentary_en": post.get("commentary_en"),
        "commentary_zh_cn": post.get("commentary_zh_cn"),
        "commentary_ja": post.get("commentary_ja"),
        "literal_source": post.get("literal_source", "legacy"),
        "translation_status": post.get("translation_status", "not_requested"),
        "synthesis_source": post.get("synthesis_source", "legacy"),
        "synthesis_status": post.get("synthesis_status", "not_requested"),
        "synthesis_status_label": _synthesis_status_label(
            post.get("synthesis_status", "not_requested"), locale
        ),
        "processing_badges": processing_badges,
        "language_pending_badge": next((badge for badge in processing_badges if badge.get("position") == "language"), None),
        "like_count": post.get("like_count", 0),
        "retweet_count": post.get("retweet_count", 0),
        "reply_count": post.get("reply_count", 0),
        "brands": brands,
        "brand_nicknames": post.get("brand_nicknames", []),
        "untracked_brand_promotions": (
            post.get("untracked_brand_promotions", [])
            if u18a_enabled("untracked_brand_promotions") else []
        ),
        "classifications": classifications,
        "signal_inspections": signal_inspections,
        "signal_inspections_json": json.dumps(
            signal_inspections, ensure_ascii=False, separators=(",", ":")
        ),
        "unsanctioned": unsanctioned,
        "legacy_unsanctioned": bool(post.get("legacy_unsanctioned", False)),
        "enrichment_status": post.get(
            "enrichment_status", PostEnrichmentState.Status.SUCCEEDED
        ),
        "enrichment_status_label": _enrichment_status_label(
            post.get("enrichment_status", PostEnrichmentState.Status.SUCCEEDED),
            locale,
        ),
        "account": account_wire,
        **display_fields,
    }


# ============================================================================
# JSON API — Feed
# ============================================================================


_FEED_CURSOR_VERSION = 3


def _feed_row_key(kind: str, identifier: str | int) -> str:
    if kind == "official_job":
        return f"j:{int(identifier):020d}"
    return f"p:{identifier}"


def _encode_feed_cursor_values(
    value: str | int,
    row_key: str,
    *,
    sort: str,
    order: str,
) -> str:
    payload = json.dumps(
        {
            "v": _FEED_CURSOR_VERSION,
            "sort": sort,
            "order": order,
            "value": value,
            "row_key": row_key,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _encode_feed_cursor(post: Post, *, sort: str, order: str) -> str:
    """Return an opaque cursor bound to the active sort contract."""
    if sort == "like_count":
        value: str | int = int(post.like_count or 0)
    else:
        value = post.created_at.isoformat() if post.created_at else ""
    return _encode_feed_cursor_values(
        value, _feed_row_key("x_post", post.tweet_id), sort=sort, order=order
    )


def _decode_feed_cursor(
    cursor: str | None,
    *,
    sort: str,
    order: str,
) -> tuple[Any, str] | None:
    """Decode a current cursor, accepting legacy created-at cursors safely."""
    if not cursor:
        return None
    try:
        padding = "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode((cursor + padding).encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
    except (
        ValueError,
        TypeError,
        UnicodeDecodeError,
        UnicodeEncodeError,
        binascii.Error,
    ):
        payload = None
    if isinstance(payload, dict) and payload.get("v") == _FEED_CURSOR_VERSION:
        if (
            payload.get("sort") != sort
            or payload.get("order") != order
            or not isinstance(payload.get("row_key"), str)
            or not re.fullmatch(r"(?:p:.+|j:\d{20})", payload["row_key"])
        ):
            return None
        raw_value = payload.get("value")
        if sort == "like_count":
            if isinstance(raw_value, bool) or not isinstance(raw_value, int):
                return None
            return raw_value, payload["row_key"]
        if not isinstance(raw_value, str):
            return None
        parsed = parse_datetime(raw_value)
        if parsed is None or not django_timezone.is_aware(parsed):
            return None
        return parsed, payload["row_key"]

    # V2 cursors were post-only; retaining them makes in-flight browsers safe
    # across a deploy while moving the tie-breaker into the shared namespace.
    if isinstance(payload, dict) and payload.get("v") == 2:
        if (
            payload.get("sort") != sort
            or payload.get("order") != order
            or not isinstance(payload.get("tweet_id"), str)
            or not payload["tweet_id"]
        ):
            return None
        raw_value = payload.get("value")
        if sort == "like_count":
            if isinstance(raw_value, bool) or not isinstance(raw_value, int):
                return None
            return raw_value, _feed_row_key("x_post", payload["tweet_id"])
        if not isinstance(raw_value, str):
            return None
        parsed = parse_datetime(raw_value)
        if parsed is None or not django_timezone.is_aware(parsed):
            return None
        return parsed, _feed_row_key("x_post", payload["tweet_id"])

    if sort != "created_at":
        return None
    legacy = _decode_cursor(cursor)
    if legacy is None:
        return None
    parsed = parse_datetime(legacy[0])
    if parsed is None or not django_timezone.is_aware(parsed):
        return None
    return parsed, _feed_row_key("x_post", legacy[1])


def _cursor_tie_condition(
    *,
    prefix: str,
    row_field: str,
    cursor_row_key: str,
    comparison: str,
) -> Q:
    current_prefix = f"{prefix}:"
    if cursor_row_key.startswith(current_prefix):
        identifier = cursor_row_key[len(current_prefix) :]
        if prefix == "j":
            try:
                identifier = str(int(identifier))
            except ValueError:
                return Q(pk__isnull=True)
        return Q(**{f"{row_field}__{comparison}": identifier})
    prefix_matches = (
        current_prefix < cursor_row_key
        if comparison == "lt"
        else current_prefix > cursor_row_key
    )
    return Q() if prefix_matches else Q(pk__isnull=True)


def _feed_posts_for_serving(queryset):
    return queryset.select_related("author").prefetch_related(
        Prefetch("brands", queryset=PostBrand.objects.select_related("brand"))
    )


def _feed_page_posts(
    *,
    window_days: int,
    filters: dict[str, Any],
    sort: str,
    order: str,
    cursor: str | None,
    limit: int,
    brand_nickname: str | None = None,
    created_at_start: datetime | None = None,
    created_at_end: datetime | None = None,
    now: datetime | None = None,
) -> tuple[list[Post], str | None, bool, dict[str, Any]]:
    """Return one filtered database page plus a server-owned continuation."""
    normalized = _normalize_home_filters(filters)
    if brand_nickname:
        normalized["brands"] = [brand_nickname]
    current = now or _dashboard_now()
    # Cursor pagination requires one row per post. This base queryset has
    # only single-valued joins; multi-valued filters use EXISTS.
    queryset = _filter_home_posts_queryset(
        window_days,
        normalized,
        now=current,
        queryset=Post.objects.all(),
        created_at_start=created_at_start,
        created_at_end=created_at_end,
        deduplicate=False,
        bounded_feed=(sort == "created_at" and any(
            isinstance(normalized.get(axis), list)
            for axis in ("post_types", "product_labels", "sentiment")
        )),
    )

    sort_field = "created_at"
    if sort == "like_count":
        queryset = queryset.annotate(_feed_sort_value=Coalesce("like_count", 0))
        sort_field = "_feed_sort_value"

    decoded = _decode_feed_cursor(cursor, sort=sort, order=order)
    if decoded is not None:
        value, row_key = decoded
        comparison = "lt" if order == "desc" else "gt"
        queryset = queryset.filter(
            Q(**{f"{sort_field}__{comparison}": value})
            | (
                Q(**{sort_field: value})
                & _cursor_tie_condition(
                    prefix="p",
                    row_field="tweet_id",
                    cursor_row_key=row_key,
                    comparison=comparison,
                )
            )
        )

    prefix = "-" if order == "desc" else ""
    bounded = max(1, min(int(limit), FEED_REQUEST_MAX))
    page_with_lookahead = list(
        _feed_posts_for_serving(queryset).order_by(
            f"{prefix}{sort_field}", f"{prefix}tweet_id",
        )[: bounded + 1]
    )
    has_more = len(page_with_lookahead) > bounded
    page = page_with_lookahead[:bounded]
    next_cursor = (
        _encode_feed_cursor(page[-1], sort=sort, order=order)
        if page and has_more
        else None
    )
    return page, next_cursor, has_more, normalized


def _direct_jobs_enabled(normalized: dict[str, Any]) -> bool:
    post_types = normalized.get("post_types")
    if post_types not in (None, "__all__") and "job_listings" not in post_types:
        return False
    if normalized.get("unsanctioned", "off") == "only":
        return False
    roles = normalized.get("role")
    if roles not in (None, "__all__") and "official" not in roles:
        return False
    languages = normalized.get("lang")
    if languages not in (None, "__all__") and "zh-hans" not in languages:
        return False
    for axis in (
        "audience_topics",
        "product_labels",
        "sentiment",
        "cn_nationalism",
        "us_nationalism",
        "country",
        "region",
    ):
        if normalized.get(axis) not in (None, "__all__"):
            return False
    return True


def _direct_jobs_queryset(
    *,
    window_days: int,
    normalized: dict[str, Any],
    now: datetime,
    created_at_start: datetime | None = None,
    created_at_end: datetime | None = None,
) -> QuerySet:
    from core.job_locations import location_prefetch
    from core.job_vocabulary import classification_prefetches

    registered_sources = Q(pk__isnull=True)
    for source in JOB_SOURCES.values():
        registered_sources |= Q(source_key=source.key, brand_id=source.brand_nickname)
    queryset = (
        JobListing.objects.filter(
            source_key__isnull=False, status="open", brand__isnull=False
        )
        .filter(registered_sources)
        .prefetch_related(location_prefetch(), *classification_prefetches(dimensions=("job_function", "employment_type")))
        .annotate(
            _feed_created_at=Coalesce("posted_at", "updated_source_at", "first_seen_at")
        )
    )
    start = created_at_start or now - timedelta(days=window_days)
    end = created_at_end or now
    queryset = queryset.filter(_feed_created_at__gte=start, _feed_created_at__lt=end)
    brands = normalized.get("brands")
    if brands not in (None, "__all__"):
        queryset = queryset.filter(brand_id__in=brands)
    return queryset


def _serialize_direct_job(
    job: JobListing,
    locale: str,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    from core.job_vocabulary import classification_text

    job_function = classification_text(job, "job_function")
    employment_type = classification_text(job, "employment_type")
    created_at = job._feed_created_at
    created_at_iso = created_at.isoformat() if created_at else None
    brand = _brand_projection_fields(job.brand, locale)
    label = (
        _localize_classification_value("post_type", "job_listings", locale, {})
        or "job listings"
    )
    classifications = {
        job.brand_id: {
            "product_labels": [],
            "post_types": [{"key": "job_listings", "label": label}],
            "sentiments": [],
            "cn_nationalism": None,
            "us_nationalism": None,
            "role_label": "official",
            "classification_status": "classified",
            "classification_status_label": "",
            "scalar_source": "official_site",
            "conflicts": [],
        }
    }
    account = {
        "handle": "",
        "display_name": job.source_name or job.hiring_organization,
        "role": "official",
        "role_label": _display_role_label("official", locale, {}),
        "followers_count": 0,
        "followers_pretty": "",
    }
    display_fields = _v22_feed_display_fields(
        classifications,
        locale=locale,
        active_brand_scope=[job.brand_id],
        created_at=created_at,
        account=account,
        now=now,
    )
    signal_inspections = _feed_signal_inspections(
        classifications, [brand], locale, unsanctioned=False
    )
    from core.job_locations import canonical_job_locations

    location_text = " · ".join(place["label"] for place in canonical_job_locations(job, locale=locale) if place["label"])
    job_meta_text = " · ".join(
        value
        for value in (
            location_text,
            job.department,
            job_function,
            employment_type,
        )
        if value
    )
    source = JOB_SOURCES[job.source_key]
    source_url = job.application_url or job.canonical_url
    if not source_url or not url_has_allowed_host_and_scheme(
        source_url,
        allowed_hosts=source.allowed_hosts,
        require_https=True,
    ):
        source_url = source.careers_url
    description = job.description_text or ""
    if len(description) > 800:
        description = f"{description[:799].rstrip()}…"
    return {
        "row_key": _feed_row_key("official_job", job.pk),
        "source_kind": "official_job",
        "source_url": source_url,
        "application_url": source_url,
        "source_name": job.source_name or job.hiring_organization,
        "tweet_id": "",
        "title": job.title,
        "created_at": created_at_iso,
        "created_at_iso": created_at_iso,
        "lang_detected": "zh-Hans",
        "language_display": _compact_language_display("zh-Hans", locale),
        "text": description or job.title,
        "text_original": description or job.title,
        "text_translated": None,
        "is_translated": False,
        "text_en": None,
        "text_zh_cn": description,
        "text_ja": None,
        "commentary_en": None,
        "commentary_zh_cn": None,
        "commentary_ja": None,
        "literal_source": "official_site",
        "synthesis_source": "not_applicable",
        "synthesis_status": "ready",
        "synthesis_status_label": "",
        "like_count": 0,
        "retweet_count": 0,
        "reply_count": 0,
        "brands": [brand],
        "brand_nicknames": [job.brand_id],
        "classifications": classifications,
        "signal_inspections": signal_inspections,
        "signal_inspections_json": json.dumps(
            signal_inspections,
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        "unsanctioned": False,
        "enrichment_status": PostEnrichmentState.Status.SUCCEEDED,
        "enrichment_status_label": "",
        "account": account,
        "location_text": location_text,
        "job_meta_text": job_meta_text,
        "department": job.department,
        "job_function": job_function,
        "employment_type": employment_type,
        "job_listing_label": label,
        **display_fields,
    }


_PREPARED_FEED_CURSOR_SALT = "homepage.prepared-feed.v4"


def _prepared_feed_cursor_scope(normalized, locale):
    brands = normalized.get("brands")
    promotion = normalized.get(_HOME_PROMOTION_FILTER)
    if (
        not isinstance(brands, list)
        or not isinstance(promotion, str)
        or normalized.get("unsanctioned") not in (None, promotion)
        or any(
            normalized.get(axis) not in (None, "__all__")
            for axis in _HOME_MULTI_VALUE_FILTERS if axis != "brands"
        )
    ):
        return None
    key = ComponentKey("home-feed", locale, tuple(brands))
    return [*key.identity, promotion]


def _prepared_feed_cursor(cutoff, value, row_key, scope):
    return dumps({
        "cutoff": cutoff.isoformat(), "scope": scope,
        "next": _encode_feed_cursor_values(
            value, row_key, sort=_FEED_DEFAULT_SORT, order=_FEED_DEFAULT_ORDER,
        ),
    }, salt=_PREPARED_FEED_CURSOR_SALT)


def _decode_prepared_feed_cursor(cursor, normalized, locale, now):
    if not cursor or ":" not in cursor:
        return None
    try:
        payload = loads(cursor, salt=_PREPARED_FEED_CURSOR_SALT, max_age=timedelta(days=2))
        cutoff = parse_datetime(payload["cutoff"])
        boundary = _decode_feed_cursor(payload["next"], sort=_FEED_DEFAULT_SORT, order=_FEED_DEFAULT_ORDER)
    except (BadSignature, KeyError, TypeError, ValueError):
        return None
    scope = _prepared_feed_cursor_scope(normalized, locale)
    if (
        scope is None or payload.get("scope") != scope or boundary is None
        or cutoff is None or not django_timezone.is_aware(cutoff) or cutoff > now
    ):
        return None
    return cutoff, payload["next"], scope


def _feed_post_rows(posts, locale, normalized, sort, *, now, brand_nickname=None, include_geography=False):
    enriched = _enrich_posts_with_classifications(
        posts,
        brand_nickname=brand_nickname,
        include_geography=include_geography,
        label_locales=(locale,),
    )
    rows: list[dict[str, Any]] = []
    for post, enriched_post in zip(posts, enriched, strict=True):
        row = _serialize_feed_row(
            enriched_post,
            locale,
            active_brand_scope=normalized.get("brands", "__all__"),
            include_geography=include_geography,
            now=now,
        )
        row["row_key"] = _feed_row_key("x_post", post.tweet_id)
        row["source_kind"] = "x_post"
        row["source_url"] = f"https://x.com/i/web/status/{post.tweet_id}"
        row["_sort_value"] = (
            int(post.like_count or 0) if sort == "like_count" else post.created_at
        )
        rows.append(row)

    return rows


def _feed_page_wire(
    *,
    locale: str,
    window_days: int,
    filters: dict[str, Any],
    sort: str = _FEED_DEFAULT_SORT,
    order: str = _FEED_DEFAULT_ORDER,
    cursor: str | None = None,
    limit: int = FEED_DEFAULT_LIMIT,
    brand_nickname: str | None = None,
    include_geography: bool = False,
    created_at_start: datetime | None = None,
    created_at_end: datetime | None = None,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], str | None, bool, dict[str, Any]]:
    bounded = max(1, min(int(limit), FEED_REQUEST_MAX))
    current = now or _dashboard_now()
    anchor = None
    if (
        cursor and ":" in cursor and window_days == HOME_WINDOW_DEFAULT
        and sort == _FEED_DEFAULT_SORT and order == _FEED_DEFAULT_ORDER
        and brand_nickname is None and created_at_start is None and created_at_end is None
    ):
        normalized = _normalize_home_filters(filters)
        anchor = _decode_prepared_feed_cursor(cursor, normalized, locale, current)
        if anchor is not None:
            cutoff, cursor, _ = anchor
            created_at_start, created_at_end = cutoff - timedelta(days=window_days), cutoff
    posts, _post_cursor, post_has_more, normalized = _feed_page_posts(
        window_days=window_days,
        filters=filters,
        sort=sort,
        order=order,
        cursor=cursor,
        limit=bounded + 1,
        brand_nickname=brand_nickname,
        created_at_start=created_at_start,
        created_at_end=created_at_end,
        now=current,
    )
    rows = _feed_post_rows(
        posts, locale, normalized, sort, now=current, brand_nickname=brand_nickname,
        include_geography=include_geography,
    )

    if _direct_jobs_enabled(normalized):
        job_queryset = _direct_jobs_queryset(
            window_days=window_days,
            normalized=normalized,
            now=current,
            created_at_start=created_at_start,
            created_at_end=created_at_end,
        )
        if sort == "like_count":
            job_queryset = job_queryset.annotate(
                _feed_sort_value=Value(0, output_field=IntegerField())
            )
            sort_field = "_feed_sort_value"
        else:
            sort_field = "_feed_created_at"
        decoded = _decode_feed_cursor(cursor, sort=sort, order=order)
        if decoded is not None:
            value, row_key = decoded
            comparison = "lt" if order == "desc" else "gt"
            job_queryset = job_queryset.filter(
                Q(**{f"{sort_field}__{comparison}": value})
                | (
                    Q(**{sort_field: value})
                    & _cursor_tie_condition(
                        prefix="j",
                        row_field="pk",
                        cursor_row_key=row_key,
                        comparison=comparison,
                    )
                )
            )
        prefix = "-" if order == "desc" else ""
        jobs = list(
            job_queryset.select_related("brand").order_by(
                f"{prefix}{sort_field}", f"{prefix}pk"
            )[: bounded + 1]
        )
        for job in jobs:
            row = _serialize_direct_job(job, locale, now=current)
            row["_sort_value"] = 0 if sort == "like_count" else job._feed_created_at
            rows.append(row)

    rows.sort(
        key=lambda row: (row["_sort_value"], row["row_key"]),
        reverse=order == "desc",
    )
    has_more = len(rows) > bounded or post_has_more
    rows = rows[:bounded]
    next_cursor = None
    if rows and has_more:
        last = rows[-1]
        cursor_value: str | int = (
            int(last["_sort_value"])
            if sort == "like_count"
            else last["_sort_value"].isoformat()
        )
        if anchor is not None:
            cutoff, _, cursor_scope = anchor
            next_cursor = _prepared_feed_cursor(cutoff, cursor_value, last["row_key"], cursor_scope)
        else:
            next_cursor = _encode_feed_cursor_values(
                cursor_value, last["row_key"], sort=sort, order=order,
            )
    for row in rows:
        row.pop("_sort_value", None)
    return rows, next_cursor, has_more, normalized


def _compact_prepared_feed_row(row: dict[str, Any]) -> dict[str, Any]:
    compact = dict(row)
    compact.pop("signal_inspections_json", None)
    if compact.get("text") == compact.get("text_original"):
        compact.pop("text", None)
    return compact


def _pack_prepared_feed_payload(
    key: ComponentKey, now: datetime, rows: list[dict[str, Any]], *, has_more: bool, promotion: str,
) -> dict[str, Any]:
    from monitor.prepared_reader_components import MAX_AGE, ReaderStore

    refs = [[row["row_key"], row["created_at"]] for row in rows]
    base = {
        "refs": refs,
        "has_more": has_more,
        "promotion": promotion,
    }
    hydrated = {
        **base,
        "rows": [_compact_prepared_feed_row(row) for row in rows],
    }
    try:
        ReaderStore.encode(key, now, now + MAX_AGE, hydrated, published_at=now)
    except ValueError:
        # Exceeded MAX_BYTES (512 KiB) on unusually long threads; degrade cleanly to refs-only.
        return base
    return hydrated


def _hydrate_prepared_feed_row(row: dict[str, Any], locale: str, now: datetime) -> dict[str, Any]:
    from copy import deepcopy

    hydrated = deepcopy(row)
    if "text" not in hydrated:
        hydrated["text"] = hydrated.get("text_original", "")
    if "signal_inspections_json" not in hydrated:
        hydrated["signal_inspections_json"] = json.dumps(
            hydrated.get("signal_inspections") or {},
            ensure_ascii=False,
            separators=(",", ":"),
        )
    created_raw = hydrated.get("created_at")
    if isinstance(created_raw, str) and created_raw:
        try:
            created_at = datetime.fromisoformat(created_raw)
        except ValueError:
            created_at = None
        if created_at is not None:
            hydrated["meta_text"] = _feed_relative_age(created_at, now=now)
            hydrated["ts_abs_text"] = _feed_abs_stamp(created_at, now=now, locale=locale)
    return hydrated


def _prepared_row_needs_live_overlay(row: dict[str, Any]) -> bool:
    if row.get("source_kind") == "official_job" or not row.get("tweet_id"):
        return False
    stages = row.get("enrichment_stages") or {}
    return (
        row.get("synthesis_status") != "ready"
        or row.get("enrichment_status") != PostEnrichmentState.Status.SUCCEEDED
        or stages.get("translation") == "pending"
    )


def _overlay_incomplete_prepared_posts(
    rows: list[dict[str, Any]], locale: str, now: datetime,
) -> None:
    from monitor.post_artifacts import read_post_content_many

    incomplete_rows = [row for row in rows if _prepared_row_needs_live_overlay(row)]
    if not incomplete_rows:
        return
    incomplete_ids = [str(row["tweet_id"]) for row in incomplete_rows]
    posts = list(Post.objects.filter(pk__in=incomplete_ids))
    posts_by_id = {str(post.pk): post for post in posts}
    if not posts_by_id:
        return
    projections = read_post_content_many(posts)
    enrichment_states = list(
        PostEnrichmentState.objects.filter(post_id__in=incomplete_ids).values(
            "post_id", "translation_status", "translation_attempts", "translation_requested",
            "classification_status", "classification_attempts", "claim_owner", "claim_expires_at",
        )
    )
    feed_axes_complete = _feed_axes_complete_post_ids([
        str(state["post_id"])
        for state in enrichment_states
        if state["classification_status"] != "succeeded"
    ])
    states_by_id = {
        str(state["post_id"]): _enrichment_stage_states(
            state, now, feed_axes_complete=str(state["post_id"]) in feed_axes_complete,
        )
        for state in enrichment_states
    }
    raw_states_by_id = {str(state["post_id"]): state for state in enrichment_states}
    for row in incomplete_rows:
        post_id = str(row["tweet_id"])
        post = posts_by_id.get(post_id)
        projection = projections.get(post_id)
        if post is None or projection is None:
            continue
        literal = projection.literal
        synthesis = projection.synthesis
        text_en = literal.get("en")
        text_zh = literal.get("zh_cn")
        text_ja = literal.get("ja")
        translated = (
            text_zh if _is_zh_locale(locale)
            else text_ja if _is_ja_locale(locale)
            else text_en
        )
        stages = states_by_id.get(post_id, row.get("enrichment_stages") or {})
        lang = _post_language(post.lang_detected, post.lang)
        row["lang_detected"] = lang
        row["language_display"] = _compact_language_display(lang, locale)
        row["text_en"] = text_en
        row["text_zh_cn"] = text_zh
        row["text_ja"] = text_ja
        row["text_translated"] = translated
        row["is_translated"] = bool(translated)
        row["text"] = translated or row.get("text_original", "")
        row["commentary_en"] = synthesis.get("en")
        row["commentary_zh_cn"] = synthesis.get("zh_cn")
        row["commentary_ja"] = synthesis.get("ja")
        row["synthesis_status"] = projection.synthesis_status
        row["synthesis_attempts"] = projection.synthesis_attempts
        row["synthesis_expired"] = projection.synthesis_expired
        raw_state = raw_states_by_id.get(post_id)
        if raw_state is not None:
            row["enrichment_status"] = raw_state["classification_status"]
        row["enrichment_stages"] = stages
        badges = _processing_badges({
            "lang_detected": lang,
            "enrichment_stages": stages,
            "synthesis_status": projection.synthesis_status,
            "synthesis_attempts": projection.synthesis_attempts,
            "synthesis_expired": projection.synthesis_expired,
        }, locale)
        row["processing_badges"] = badges
        row["language_pending_badge"] = next(
            (badge for badge in badges if badge.get("position") == "language"),
            None,
        )


def _restore_prepared_home_feed(record, normalized, locale, now, *, brand_scope: str | None = None):
    if record is None:
        return None
    data = record.data
    refs = data.get("refs")
    has_more = data.get("has_more")
    if (
        data.get("promotion") != normalized[_HOME_PROMOTION_FILTER]
        or not isinstance(has_more, bool)
        or not isinstance(refs, list) or len(refs) > FEED_DEFAULT_LIMIT
        or (has_more and not refs)
    ):
        return None

    post_ids, job_ids = [], []
    for ref in refs:
        if (
            not isinstance(ref, list) or len(ref) != 2
            or not isinstance(ref[0], str) or not isinstance(ref[1], str)
        ):
            return None
        kind, _, pk = ref[0].partition(":")
        if kind == "p" and pk:
            post_ids.append(pk)
        elif kind == "j" and re.fullmatch(r"[0-9]{20}", pk) and 0 < int(pk) < 2**63:
            job_ids.append(int(pk))
        else:
            return None
    if len(set(post_ids)) + len(set(job_ids)) != len(refs):
        return None

    cutoff = record.cutoff
    start = cutoff - timedelta(days=HOME_WINDOW_DEFAULT)
    cached_rows = data.get("rows")
    if isinstance(cached_rows, list) and len(cached_rows) == len(refs):
        eligible_posts = (
            dict(
                _filter_home_posts_queryset(
                    HOME_WINDOW_DEFAULT, normalized, now=now,
                    queryset=Post.objects.filter(pk__in=post_ids),
                    created_at_start=start, created_at_end=cutoff, deduplicate=False,
                ).values_list("pk", "created_at")
            )
            if post_ids
            else {}
        )
        eligible_jobs = (
            dict(
                _direct_jobs_queryset(
                    window_days=HOME_WINDOW_DEFAULT, normalized=normalized, now=now,
                    created_at_start=start, created_at_end=cutoff,
                ).filter(pk__in=job_ids).values_list("pk", "_feed_created_at")
            )
            if job_ids
            else {}
        )
        for key, stamp in refs:
            kind, _, pk = key.partition(":")
            if kind == "p":
                actual = eligible_posts.get(pk)
            else:
                actual = eligible_jobs.get(int(pk))
            if actual is None or actual.isoformat() != stamp:
                return None
        ordered = [_hydrate_prepared_feed_row(row, locale, now) for row in cached_rows]
        if any(row.get("row_key") != key for row, (key, _) in zip(ordered, refs, strict=True)):
            return None
        _overlay_incomplete_prepared_posts(ordered, locale, now)
    else:
        posts = _feed_posts_for_serving(_filter_home_posts_queryset(
            HOME_WINDOW_DEFAULT, normalized, now=now, queryset=Post.objects.filter(pk__in=post_ids),
            created_at_start=start, created_at_end=cutoff, deduplicate=False,
        ))
        rows = _feed_post_rows(
            posts, locale, normalized, _FEED_DEFAULT_SORT, now=now,
            brand_nickname=brand_scope, include_geography=True,
        )
        for row in rows:
            row.pop("_sort_value")
        if job_ids:
            jobs = _direct_jobs_queryset(
                window_days=HOME_WINDOW_DEFAULT, normalized=normalized, now=now,
                created_at_start=start, created_at_end=cutoff,
            ).filter(pk__in=job_ids).select_related("brand")
            rows.extend(_serialize_direct_job(job, locale, now=now) for job in jobs)

        by_key = {row["row_key"]: row for row in rows}
        if any(key not in by_key or by_key[key]["created_at"] != stamp for key, stamp in refs):
            return None
        ordered = [by_key[key] for key, _ in refs]

    next_cursor = None
    if has_more:
        key, stamp = refs[-1]
        if brand_scope is not None:
            next_cursor = _encode_feed_cursor_values(
                stamp, key, sort=_FEED_DEFAULT_SORT, order=_FEED_DEFAULT_ORDER,
            )
        else:
            scope = _prepared_feed_cursor_scope(normalized, locale)
            next_cursor = _prepared_feed_cursor(cutoff, stamp, key, scope)
    return ordered, next_cursor, has_more, normalized


def _home_feed_component(window_days, filters, locale, scope, record, now):
    with transaction.atomic(), EachRequestBudget(seconds=_HOME_MISS_SECONDS) as budget, budget.query_scope():
        prepared = _restore_prepared_home_feed(record, scope[2], locale, now)
        if prepared is not None:
            return prepared
        if not _HOME_FEED_MISS_SLOT.acquire(blocking=False):
            raise EachChartUnavailable("Homepage feed live reader is busy")
        try:
            return _feed_page_wire(
                locale=locale, window_days=window_days, filters=filters, now=now, include_geography=True,
            )
        finally:
            _HOME_FEED_MISS_SLOT.release()


def home_feed_json(request: HttpRequest) -> JsonResponse:
    """GET /feed/ — cursor-paginated feed for multi-brand home.

    Query params: cursor, sort, order, limit, filters, brand, offset.
    """
    locale = _resolve_locale(request)
    window_days = _resolve_home_window(request)
    filters = _parse_filters_from_request(request)
    try:
        freeze_range = _parse_hover_freeze_range(
            request,
            window_days=window_days,
        )
    except ValueError:
        return JsonResponse({"error": "invalid hover-freeze range"}, status=400)
    if freeze_range is not None:
        normalized = _normalize_home_filters(filters)
        filters = {
            "brands": normalized.get("brands", "__all__"),
            "unsanctioned": "any",
            "window": 1,
        }

    # Parse pagination params
    cursor = request.GET.get("cursor") or None
    sort = request.GET.get("sort", _FEED_DEFAULT_SORT)
    order = request.GET.get("order", _FEED_DEFAULT_ORDER)
    brand_nickname = request.GET.get("brand") or None

    try:
        limit = int(request.GET.get("limit", FEED_DEFAULT_LIMIT))
    except ValueError:
        limit = FEED_DEFAULT_LIMIT
    limit = max(1, min(limit, FEED_REQUEST_MAX))

    # Validate sort / order
    if sort not in _FEED_SORT_COLUMNS:
        sort = _FEED_DEFAULT_SORT
    if order not in ("asc", "desc"):
        order = _FEED_DEFAULT_ORDER

    scope = None
    if (
        not cursor and not brand_nickname and freeze_range is None
        and sort == _FEED_DEFAULT_SORT and order == _FEED_DEFAULT_ORDER
        and limit == FEED_DEFAULT_LIMIT
    ):
        scope = _prepared_home_scope(filters, window_days, locale)
    store = reader_store() if scope is not None else None
    if store is None:
        rows, next_cursor, has_more, normalized = _feed_page_wire(
            locale=locale,
            window_days=window_days,
            filters=filters,
            brand_nickname=brand_nickname,
            cursor=cursor,
            sort=sort,
            order=order,
            limit=limit,
            include_geography=True,
            created_at_start=freeze_range[0] if freeze_range is not None else None,
            created_at_end=freeze_range[1] if freeze_range is not None else None,
        )
    else:
        now = _dashboard_now()
        key = ComponentKey("home-feed", locale, scope[0])
        record = store.read_many([key], now).get(key)
        try:
            rows, next_cursor, has_more, normalized = _home_feed_component(
                window_days, filters, locale, scope, record, now,
            )
        except EachChartUnavailable:
            return JsonResponse({"error": "feed_timeout"}, status=503)

    return JsonResponse({
        "rows": rows,
        "next_cursor": next_cursor,
        "has_more": has_more,
        "applied_filters": _applied_home_filters(filters, normalized),
        "classification_unavailable": {
            "fields": normalized.get("_unavailable_filters", []),
            "notice": (
                _classification_unavailable_notice(locale)
                if normalized.get("_unavailable_filters") else ""
            ),
        },
        "locale": locale,
    })


@login_required
def brand_feed_json(request: HttpRequest, brand: str) -> JsonResponse:
    """GET /feed/?brand=<nickname> — cursor-paginated feed for single-brand page.

    Query params: cursor, sort, order, limit, filters, brand, offset.
    """
    locale = _resolve_locale(request)
    window_days = _resolve_home_window(request)
    filters = _parse_filters_from_request(request)

    # Brand from URL kwarg or query param
    brand_nickname = brand or request.GET.get("brand")
    if not brand_nickname:
        return JsonResponse({"error": "missing brand"}, status=400)

    # Parse pagination params
    cursor = request.GET.get("cursor") or None
    sort = request.GET.get("sort", _FEED_DEFAULT_SORT)
    order = request.GET.get("order", _FEED_DEFAULT_ORDER)

    try:
        limit = int(request.GET.get("limit", FEED_DEFAULT_LIMIT))
    except ValueError:
        limit = FEED_DEFAULT_LIMIT
    limit = max(1, min(limit, FEED_REQUEST_MAX))

    # Validate sort / order
    if sort not in _FEED_SORT_COLUMNS:
        sort = _FEED_DEFAULT_SORT
    if order not in ("asc", "desc"):
        order = _FEED_DEFAULT_ORDER

    rows, next_cursor, has_more, normalized = _feed_page_wire(
        locale=locale,
        window_days=window_days,
        filters=filters,
        brand_nickname=brand_nickname,
        cursor=cursor,
        sort=sort,
        order=order,
        limit=limit,
    )

    return JsonResponse({
        "rows": rows,
        "next_cursor": next_cursor,
        "has_more": has_more,
        "applied_filters": _applied_home_filters(filters, normalized),
        "classification_unavailable": {
            "fields": normalized.get("_unavailable_filters", []),
            "notice": (
                _classification_unavailable_notice(locale)
                if normalized.get("_unavailable_filters") else ""
            ),
        },
        "locale": locale,
    })


class _TranslationCapacityExceeded(Exception):
    pass


@require_POST
def post_translation_demands(request: HttpRequest) -> JsonResponse:
    """Request one shared literal translation, or inspect it without enqueueing."""
    from monitor.enrichment_queue import request_post_translation
    from monitor.post_artifacts import (
        read_post_content_many,
    )
    from pathlib import Path
    from x_monitor.config import load_config

    if len(request.body) > 4096:
        return JsonResponse({"error": "request too large"}, status=413)
    try:
        body = json.loads(request.body or b"{}")
    except (TypeError, ValueError):
        return JsonResponse({"error": "invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return JsonResponse({"error": "invalid request"}, status=400)
    post_ids, poll_only = body.get("post_ids"), body.get("poll_only", False)
    if (not isinstance(post_ids, list) or len(post_ids) != 1
            or not isinstance(post_ids[0], str) or not post_ids[0]
            or not isinstance(poll_only, bool)):
        return JsonResponse({"error": "one post ID and a boolean poll_only are required"}, status=400)
    locale = _normalize_locale(body.get("locale") if isinstance(body.get("locale"), str) else "en")
    target_locale = "zh-cn" if _is_zh_locale(locale) else "ja" if _is_ja_locale(locale) else "en"
    if not _accept_scoped_rate(request, cost=1, salt="post-translation-rate-limit", limit=120):
        return JsonResponse({"error": "rate limit exceeded"}, status=429)
    post = Post.objects.filter(pk=post_ids[0]).first()
    if post is None:
        return JsonResponse({"error": "post not visible"}, status=404)
    content = read_post_content_many([post])[str(post.pk)]
    # A normalized artifact belongs to a specific source fingerprint; never
    # serve its old translation after the underlying post has changed.
    literal = dict(content.literal)
    state = PostEnrichmentState.objects.filter(post=post).first()
    if (target_locale == "ja" and not literal.get(target_locale)
            and not load_config(Path("config.yaml")).llm.literal_translation_v2_enabled):
        return JsonResponse({"results": [{"post_id": str(post.pk), "status": "unsupported", "literal": literal}]})
    try:
        if not poll_only and not literal.get(target_locale):
            with transaction.atomic():
                state, _ = PostEnrichmentState.objects.get_or_create(post=post)
                state = PostEnrichmentState.objects.select_for_update().get(pk=post.pk)
                # Publication locks the state and then the post. Recheck after
                # acquiring both locks so a just-completed translation is not
                # charged or returned as an empty "succeeded" result.
                post = Post.objects.select_for_update().get(pk=post.pk)
                locked_content = read_post_content_many([post])[str(post.pk)]
                literal = dict(locked_content.literal)
                is_new = not literal.get(target_locale) and not (
                    state.translation_requested and state.translation_status == "pending"
                )
                if is_new:
                    now = django_timezone.now()
                    day = django_timezone.localtime(now, ZoneInfo("Asia/Tokyo")).replace(hour=0, minute=0, second=0, microsecond=0)
                    bucket, _ = PostSynthesisRateLimitBucket.objects.get_or_create(
                        bucket_start=day,
                        scope_hash=salted_hmac("post-translation-capacity", "all", algorithm="sha256").hexdigest(),
                    )
                    bucket = PostSynthesisRateLimitBucket.objects.select_for_update().get(pk=bucket.pk)
                    if bucket.count >= max(0, settings.POST_TRANSLATION_DAILY_REQUEST_LIMIT):
                        raise _TranslationCapacityExceeded
                    bucket.count += 1
                    bucket.save(update_fields=["count", "updated_at"])
                if not literal.get(target_locale):
                    state = request_post_translation(str(post.pk))
    except _TranslationCapacityExceeded:
        return JsonResponse({"error": "translation capacity reached; please try later", "status": "deferred"}, status=429)
    post.refresh_from_db()
    content = read_post_content_many([post])[str(post.pk)]
    literal = dict(content.literal)
    state = PostEnrichmentState.objects.filter(post=post).first()
    status = ("ready" if literal.get(target_locale) else
              state.translation_status if state and state.translation_requested else "not_requested")
    if status == "pending" and state.translation_error_code == "incomplete_saved_translation":
        status = "unavailable"
    elif status == "pending" and state.translation_error_code == "historical_translation_unresolved":
        status = "deferred"
    if status == "succeeded":
        # Legacy translators may finish without producing every supported
        # locale. Never tell the browser an absent translation is ready.
        status = "failed"
    return JsonResponse({"results": [{"post_id": str(post.pk), "status": status, "literal": literal}]})


@require_POST
def post_synthesis_demands(request: HttpRequest) -> JsonResponse:
    """Create/read shared synthesis demand for feed-visible post IDs."""
    if len(request.body) > 32_768:
        return JsonResponse({"error": "request too large"}, status=413)
    try:
        body = json.loads(request.body or b"{}")
    except (TypeError, ValueError):
        return JsonResponse({"error": "invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return JsonResponse({"error": "invalid JSON"}, status=400)
    poll_only = body.get("poll_only", False)
    requested_locale = body.get("locale")
    locale = _normalize_locale(requested_locale if isinstance(requested_locale, str) else "en")
    if not isinstance(poll_only, bool):
        return JsonResponse({"error": "poll_only must be a boolean"}, status=400)

    from pathlib import Path

    from monitor.post_artifacts import read_post_content_many
    from monitor.post_synthesis import REASON_PRIORITY, request_post_synthesis
    from x_monitor.config import load_config

    allowed_reasons = {"visible", "expanded", "lookahead"}
    config = load_config(Path("config.yaml")).synthesis
    reason_by_id: dict[str, str] = {}
    unique_ids: list[str] = []

    if "demands" in body:
        demands = body.get("demands")
        if not isinstance(demands, list):
            return JsonResponse({"error": "demands must be an array"}, status=400)
        for item in demands:
            if not isinstance(item, dict):
                return JsonResponse({"error": "each demand must be an object"}, status=400)
            post_id = item.get("post_id")
            item_reason = item.get("reason")
            if not isinstance(post_id, str) or not post_id:
                return JsonResponse({"error": "demand post_id must be a non-empty string"}, status=400)
            if item_reason not in allowed_reasons:
                return JsonResponse({"error": "unsupported reason"}, status=400)
            if post_id not in reason_by_id:
                unique_ids.append(post_id)
                reason_by_id[post_id] = item_reason
            elif REASON_PRIORITY[item_reason] > REASON_PRIORITY[reason_by_id[post_id]]:
                reason_by_id[post_id] = item_reason
    else:
        post_ids = body.get("post_ids")
        reason = body.get("reason", "visible")
        if (
            not isinstance(post_ids, list)
            or any(not isinstance(post_id, str) or not post_id for post_id in post_ids)
        ):
            return JsonResponse({"error": "post_ids must be a string array"}, status=400)
        if reason not in allowed_reasons:
            return JsonResponse({"error": "unsupported reason"}, status=400)
        unique_ids = list(dict.fromkeys(post_ids))
        reason_by_id = {post_id: reason for post_id in unique_ids}

    if len(unique_ids) > config.demand_batch_limit:
        return JsonResponse({"error": "post_ids limit exceeded"}, status=400)
    # Charge the content-bearing request by row count. Status polls cost one
    # unit so the browser's bounded backoff can complete without exhausting
    # the same minute bucket merely by observing already-requested work.
    rate_cost = 1 if poll_only else max(1, len(unique_ids))
    if not _accept_synthesis_rate(request, cost=rate_cost):
        return JsonResponse({"error": "rate limit exceeded"}, status=429)

    # The public feed has one visibility scope today. Keep this query as the
    # explicit boundary so a future scoped feed cannot accidentally expose
    # demand or content for an unseen row.
    posts = list(Post.objects.filter(pk__in=unique_ids).order_by("pk"))
    posts_by_id = {str(post.pk): post for post in posts}
    allowed = set(posts_by_id)
    if allowed != set(unique_ids):
        return JsonResponse({"error": "post not visible"}, status=404)
    if not poll_only:
        for group_reason in ("expanded", "visible", "lookahead"):
            group_ids = [pid for pid in unique_ids if reason_by_id[pid] == group_reason]
            if group_ids:
                request_post_synthesis(
                    post_ids=group_ids,
                    reason=group_reason,
                    config=config,
                )
    projections = read_post_content_many(posts)
    inspected_at = django_timezone.now()
    enrichment_states = list(PostEnrichmentState.objects.filter(post_id__in=unique_ids).values(
            "post_id", "translation_status", "translation_attempts", "translation_requested",
            "classification_status", "classification_attempts", "claim_owner", "claim_expires_at",
        ))
    feed_axes_complete = _feed_axes_complete_post_ids([
        str(state["post_id"]) for state in enrichment_states if state["classification_status"] != "succeeded"
    ])
    states = {
        state["post_id"]: _enrichment_stage_states(state, inspected_at, feed_axes_complete=str(state["post_id"]) in feed_axes_complete)
        for state in enrichment_states
    }
    return JsonResponse(
        {
            "results": [
                {
                    "post_id": post_id,
                    "status": projections[post_id].synthesis_status,
                    "language_display": _compact_language_display(_post_language(posts_by_id[post_id].lang_detected, posts_by_id[post_id].lang), locale),
                    "language_undetected": _language_undetected(_post_language(posts_by_id[post_id].lang_detected, posts_by_id[post_id].lang)),
                    "language_inspection": _language_inspection(states.get(post_id, {}), locale),
                    "processing_badges": _processing_badges({
                        "lang_detected": _post_language(posts_by_id[post_id].lang_detected, posts_by_id[post_id].lang),
                        "enrichment_stages": states.get(post_id, {}),
                        "synthesis_status": projections[post_id].synthesis_status,
                        "synthesis_attempts": projections[post_id].synthesis_attempts,
                        "synthesis_expired": projections[post_id].synthesis_expired,
                    }, locale),
                    "synthesis": dict(projections[post_id].synthesis),
                    "literal": dict(projections[post_id].literal),
                }
                for post_id in unique_ids
            ]
        }
    )


def _accept_synthesis_rate(request: HttpRequest, *, cost: int) -> bool:
    return _accept_scoped_rate(request, cost=cost, salt="post-synthesis-rate-limit", limit=120)


def _accept_scoped_rate(request: HttpRequest, *, cost: int, salt: str, limit: int) -> bool:
    now = django_timezone.now()
    bucket_start = now.replace(second=0, microsecond=0)
    address = str(request.META.get("REMOTE_ADDR") or "-")
    # Render's public edge overwrites CF-Connecting-IP; never trust the
    # client-supplied X-Forwarded-For chain. Other deployments use the socket.
    if getattr(settings, "TRUST_RENDER_CLIENT_IP", False):
        try:
            address = str(ipaddress.ip_address(request.META.get("HTTP_CF_CONNECTING_IP", "")))
        except ValueError:
            pass
    identities = [f"ip:{address}"]
    if request.user.is_authenticated:
        identities.insert(0, f"user:{request.user.pk}")
    scope_hashes = [
        salted_hmac(
            salt, identity, algorithm="sha256"
        ).hexdigest()
        for identity in identities
    ]
    with transaction.atomic():
        buckets = []
        for scope_hash in scope_hashes:
            bucket, _created = PostSynthesisRateLimitBucket.objects.get_or_create(
                bucket_start=bucket_start,
                scope_hash=scope_hash,
            )
            buckets.append(
                PostSynthesisRateLimitBucket.objects.select_for_update().get(
                    pk=bucket.pk
                )
            )
        if any(bucket.count + cost > limit for bucket in buckets):
            return False
        for bucket in buckets:
            bucket.count += cost
            bucket.save(update_fields=["count", "updated_at"])
    return True


# ============================================================================
# JSON API — Charts
# ============================================================================


@bounded_each_request(seconds=10)
def chart_json(request: HttpRequest) -> JsonResponse:
    """GET /chart/ — multi-brand chart data (JSON).

    Returns per-day (or per-5min for 1d window) per-brand post counts.
    Query params: window, filters.
    """
    window_days = _resolve_home_window(request)
    requested_filters = _parse_filters_from_request(request)
    filters = _normalize_home_filters(requested_filters)
    locale = _resolve_locale(request)
    payload = _home_chart_endpoint(
        window_days, filters, requested_filters, locale,
        bucket_timezone=request.GET.get("timezone", "UTC"),
        default_summary=request.GET.get("summary") == "all",
    )
    payload["applied_filters"] = _applied_home_filters(requested_filters, filters)
    payload["classification_unavailable"] = {
        "fields": filters.get("_unavailable_filters", []),
        "notice": (
            _classification_unavailable_notice(locale)
            if filters.get("_unavailable_filters") else ""
        ),
    }
    return JsonResponse(payload)


@bounded_each_request(seconds=10)
def chart_html(request: HttpRequest) -> HttpResponse:
    """GET /chart.html — multi-brand chart HTML partial for htmx swap.

    Renders the same canvas contract used by both public and legacy home.
    """
    window_days = _resolve_home_window(request)
    locale = _resolve_locale(request)
    requested_filters = _parse_filters_from_request(request)
    filters = _normalize_home_filters(requested_filters)
    payload = _home_chart_endpoint(
        window_days, filters, requested_filters, locale,
        bucket_timezone=request.GET.get("timezone", "UTC"),
        default_summary=request.GET.get("summary") == "all",
    )
    payload["applied_filters"] = _applied_home_filters(requested_filters, filters)
    payload["classification_unavailable"] = {
        "fields": filters.get("_unavailable_filters", []),
        "notice": (
            _classification_unavailable_notice(locale)
            if filters.get("_unavailable_filters") else ""
        ),
    }
    if request.GET.get("summary_coverage") != "1":
        # Tabs with the prior script still require the original v3 item shape.
        # Keep the disclosure as secondary text in those tabs.
        for item in payload["trend_narrative"].get("items", ()):
            if item["state"] == "observed_count":
                item["state"] = "data_quality_unavailable"
            note = item.get("coverage_note", "")
            item["secondary"] = " ".join(filter(None, (note, item["secondary"]))) or item["state_label"]
    return render(
        request,
        "monitor/_home_chart.html",
        {
            "payload": json.dumps(payload),
        },
    )


def _build_brand_chart_payload(
    brand_nickname: str,
    window_days: int,
    filters: dict[str, Any],
    tab: str = "post_type",
    *,
    locale: str | None = None,
) -> dict[str, Any]:
    """Build single-brand chart payload dict — shared by brand_chart_json and brand_chart_html.

    Returns the full payload dict (not rendered HTML).
    """
    now = _dashboard_now()

    brand_obj = Brand.objects.filter(nickname=brand_nickname).first()
    if brand_obj is not None and brand_obj.is_sentinel:
        raise Http404("Brand not found")

    posts = _get_feed_posts(
        window_days=window_days,
        brand_nickname=brand_nickname,
        limit=BRAND_CHART_ROW_LIMIT,
        now=now,
    )
    enriched = _enrich_posts_with_classifications(posts, brand_nickname=brand_nickname)
    filtered = [p for p in enriched if _post_matches_filter(p, filters)]

    if window_days == 1:
        granularity = "minute"
        bucket_count = 288
        # Oldest-first labels
        days: list[str] = [
            (now - timedelta(minutes=i)).isoformat()
            for i in range(bucket_count - 1, -1, -1)
        ]
    else:
        granularity = "day"
        bucket_count = window_days
        days = [
            (now.date() - timedelta(days=i)).isoformat()
            for i in range(window_days - 1, -1, -1)
        ]

    tab_categories = {
        "post_type": _DASHBOARD_POST_TYPE_KEYS,
        "product_labels": _DASHBOARD_PRODUCT_LABEL_KEYS,
        "account_roles": _DASHBOARD_ROLE_FILTER_KEYS,
        "us_nationalism": _DASHBOARD_NATIONALISM_KEYS,
        "cn_nationalism": _DASHBOARD_NATIONALISM_KEYS,
        "unsanctioned": ("flagged", "unflagged"),
    }
    if tab not in tab_categories:
        tab = "post_type"
    tab_datasets = {
        tab_name: {key: [0] * bucket_count for key in categories}
        for tab_name, categories in tab_categories.items()
    }

    for p in filtered:
        created_at = p.get("created_at")
        if not created_at:
            continue
        try:
            dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        except ValueError:
            continue
        if window_days == 1:
            minutes_ago = int((now - dt.replace(tzinfo=timezone.utc)).total_seconds() // 60)
            if minutes_ago < 0 or minutes_ago >= 1440:
                continue
            # With oldest-first days array, idx maps directly
            idx = bucket_count - 1 - (minutes_ago // 5)
        else:
            days_ago = (now.date() - dt.date()).days
            if days_ago < 0 or days_ago >= window_days:
                continue
            idx = window_days - 1 - days_ago
        # Increment each category at most once per post. Type and product
        # relations remain independent, so their combinations never fan out
        # one post into multiple chart observations.
        observed = {
            "post_type": set(p.get("post_types") or []),
            "product_labels": set(p.get("product_labels") or []),
            "account_roles": set(p.get("role_keys") or []),
            "us_nationalism": (
                {p["us_nationalism"]} if p.get("us_nationalism") else set()
            ),
            "cn_nationalism": (
                {p["cn_nationalism"]} if p.get("cn_nationalism") else set()
            ),
            "unsanctioned": {"flagged" if p.get("unsanctioned") else "unflagged"},
        }
        for tab_name, keys in observed.items():
            for key in keys:
                series = tab_datasets[tab_name].get(key)
                if series is not None:
                    series[idx] += 1

    normalized_filters = _normalize_home_filters(filters)
    normalized_filters["brands"] = [brand_nickname]
    if _direct_jobs_enabled(normalized_filters):
        direct_jobs = _direct_jobs_queryset(
            window_days=window_days,
            normalized=normalized_filters,
            now=now,
        )
        for job in direct_jobs:
            dt = job._feed_created_at
            if window_days == 1:
                minutes_ago = int((now - dt).total_seconds() // 60)
                if minutes_ago < 0 or minutes_ago >= 1440:
                    continue
                idx = bucket_count - 1 - (minutes_ago // 5)
            else:
                days_ago = (now.date() - dt.date()).days
                if days_ago < 0 or days_ago >= window_days:
                    continue
                idx = window_days - 1 - days_ago
            tab_datasets["post_type"]["job_listings"][idx] += 1
            tab_datasets["account_roles"]["official"][idx] += 1
            tab_datasets["unsanctioned"]["unflagged"][idx] += 1

    brand_obj = (
        brand_obj
        if brand_obj is not None and not brand_obj.is_sentinel
        else None
    )
    brand_projection = (
        _brand_projection_fields(brand_obj, locale)
        if brand_obj is not None
        else _brand_projection_fields({"nickname": brand_nickname}, locale)
    )
    return {
        "brand_id": brand_nickname,
        "display_name": brand_projection["display_name"],
        "accent_color": brand_projection["accent_color"],
        "days": days,
        "granularity": granularity,
        "tab": tab,
        "tab_datasets": tab_datasets,
        "window_days": window_days,
        "fetched_at": now.isoformat(),
    }


@login_required
def brand_chart_json(request: HttpRequest, brand: str) -> JsonResponse:
    """GET /brand-chart/<brand>/ — single-brand chart data (JSON).

    Query params: window, filters, tab.
    """
    brand_nickname = brand or request.GET.get("brand")
    if not brand_nickname:
        return JsonResponse({"error": "missing brand"}, status=400)

    window_days = _resolve_home_window(request)
    requested_filters = _parse_filters_from_request(request)
    filters = _normalize_home_filters(requested_filters)
    tab = request.GET.get("tab", "post_type")
    payload = _build_brand_chart_payload(
        brand_nickname, window_days, filters, tab, locale=_resolve_locale(request)
    )
    payload["applied_filters"] = _applied_home_filters(requested_filters, filters)
    payload["classification_unavailable"] = {
        "fields": filters.get("_unavailable_filters", []),
        "notice": (
            _classification_unavailable_notice(_resolve_locale(request))
            if filters.get("_unavailable_filters") else ""
        ),
    }
    return JsonResponse(payload)


@login_required
def brand_chart_html(request: HttpRequest, brand: str) -> HttpResponse:
    """GET /brand-chart/<brand>.html — single-brand chart HTML partial for htmx swap.

    Renders _brand_chart.html with the data-brand-chart JSON payload so
    pw-brand-chart.js can read it from the canvas attribute.
    """
    brand_nickname = brand or request.GET.get("brand")
    if not brand_nickname:
        raise Http404("Brand not found")

    window_days = _resolve_home_window(request)
    requested_filters = _parse_filters_from_request(request)
    filters = _normalize_home_filters(requested_filters)
    tab = request.GET.get("tab", "post_type")
    payload = _build_brand_chart_payload(
        brand_nickname, window_days, filters, tab, locale=_resolve_locale(request)
    )
    payload["applied_filters"] = _applied_home_filters(requested_filters, filters)
    payload["classification_unavailable"] = {
        "fields": filters.get("_unavailable_filters", []),
        "notice": (
            _classification_unavailable_notice(_resolve_locale(request))
            if filters.get("_unavailable_filters") else ""
        ),
    }
    return render(
        request,
        "monitor/_brand_chart.html",
        {"payload": json.dumps(payload)},
    )


# ============================================================================
# Product proposal review
# ============================================================================


_PRODUCT_REVIEW_COPY = {
    "en": {
        "title": "Product review", "queue": "Pending proposals",
        "empty": "No pending product proposals.", "source": "Source evidence",
        "decision": "Owner decision", "reason": "Decision reason",
        "brand": "Brand", "type": "Product type", "mode": "Catalog identity",
        "x_only": "X-only product (no Hugging Face repository)",
        "hf": "Matched Hugging Face repository", "approve": "Approve",
        "reject": "Reject", "back": "Back to queue",
    },
    "zh_hans": {
        "title": "产品审核", "queue": "待审核提案", "empty": "没有待审核的产品提案。",
        "source": "来源证据", "decision": "所有者决定", "reason": "决定理由",
        "brand": "品牌", "type": "产品类型", "mode": "目录身份",
        "x_only": "仅 X 产品 (无 Hugging Face 仓库)",
        "hf": "已匹配的 Hugging Face 仓库", "approve": "批准",
        "reject": "拒绝", "back": "返回队列",
    },
    "ja": {
        "title": "製品レビュー", "queue": "保留中の提案",
        "empty": "保留中の製品提案はありません。", "source": "出典エビデンス",
        "decision": "オーナーの判断", "reason": "判断理由", "brand": "ブランド",
        "type": "製品タイプ", "mode": "カタログ識別子",
        "x_only": "X のみの製品 (Hugging Face リポジトリなし)",
        "hf": "一致した Hugging Face リポジトリ", "approve": "承認",
        "reject": "却下", "back": "一覧に戻る",
    },
}


_ADMIN_COPY = {
    "en": {
        "title": "Admin", "accounts": "Official AI accounts", "empty": "No official accounts have been found yet.",
        "review_tab": "Review needed", "queue_tab": "Scan queue", "history_tab": "List history",
        "failed_tab": "Failed evaluations", "failed_note": "These evaluations failed or could not run. See the recorded error; this is not a company qualification decision.",
        "tracked_tab": "Already tracked", "tracked_note": "These accounts already have official tracked brand or company links. Their existing links are shown below.",
        "history_empty": "No list synchronization history yet.",
        "review_note": "These candidates need review before registration or list addition. Verified HF model developers appear under Official accounts found.",
        "found": "Official accounts found", "registered": "Registered", "added": "Call A adds acknowledged",
        "pending": "Awaiting evaluation", "review": "Needs review", "confirmed": "Membership confirmed",
        "coverage": "Initial scan coverage", "not_started": "Initial scan has not started.",
        "enumerated": "Enumerated", "population": "Population", "complete": "Enumeration complete",
        "incomplete": "Enumeration in progress", "coverage_note": "Enumeration counts stored authors; it does not mean every account has been evaluated.",
        "account": "Account", "organization": "Organization", "decision": "Discovery decision",
        "list": "Call A list", "evidence": "Decision evidence", "updated": "Last updated", "previous": "Previous", "next": "Next",
        "page": "Page", "of": "of", "add_note": "Add acknowledgements, membership confirmations, and pre-existing members are separate outcomes.",
        "outcomes": {"not_queued": "Not queued", "added": "Add acknowledged", "confirmed_after_request": "Membership confirmed after add request", "already_present": "Already present; no add requested", "request_unconfirmed": "Add requested; outcome unconfirmed", "queued": "Queued"},
        "requested": "First add request", "acknowledged": "First add acknowledgement", "observed": "Membership confirmed at",
        "attempts": "Attempts", "error": "Last error", "models": "Model types", "policy": "Policy", "model": "Evaluator model",
    },
    "zh_hans": {
        "title": "管理", "accounts": "官方 AI 账号", "empty": "尚未发现官方账号。",
        "review_tab": "需审核", "queue_tab": "扫描队列", "history_tab": "列表记录",
        "failed_tab": "评估失败", "failed_note": "这些评估失败或无法运行。请查看记录的错误；这不代表公司资格判定。",
        "tracked_tab": "已追踪", "tracked_note": "这些账号已有官方品牌或公司关联，现有关联显示在下方。",
        "history_empty": "暂无列表同步记录。",
        "review_note": "这些候选账号在登记或添加到列表前需要审核。经验证的 HF 模型开发者显示在“已发现官方账号”中。",
        "found": "已发现官方账号", "registered": "已登记", "added": "Call A 添加已确认",
        "pending": "等待评估", "review": "需审核", "confirmed": "成员身份已确认",
        "coverage": "初始扫描覆盖", "not_started": "初始扫描尚未开始。",
        "enumerated": "已枚举", "population": "总数", "complete": "枚举完成",
        "incomplete": "枚举进行中", "coverage_note": "枚举统计已存储的作者，不代表所有账号都已完成评估。",
        "account": "账号", "organization": "组织", "decision": "发现判定", "list": "Call A 列表",
        "evidence": "判定依据", "updated": "最后更新", "previous": "上一页", "next": "下一页",
        "page": "页", "of": "/", "add_note": "添加确认、成员身份确认和原有成员是不同的结果。",
        "outcomes": {"not_queued": "未排队", "added": "添加已确认", "confirmed_after_request": "添加请求后确认成员身份", "already_present": "原有成员；未请求添加", "request_unconfirmed": "已请求添加；结果未确认", "queued": "已排队"},
        "requested": "首次添加请求", "acknowledged": "首次添加确认", "observed": "成员身份确认时间",
        "attempts": "尝试次数", "error": "最近错误", "models": "模型类型", "policy": "策略", "model": "评估模型",
    },
    "ja": {
        "title": "管理", "accounts": "公式 AI アカウント", "empty": "まだ公式アカウントは見つかっていません。",
        "review_tab": "要確認", "queue_tab": "スキャン待機列", "history_tab": "リスト履歴",
        "failed_tab": "評価失敗", "failed_note": "評価が失敗したか実行できませんでした。記録されたエラーを確認してください。企業の適格性の判断ではありません。",
        "tracked_tab": "追跡済み", "tracked_note": "これらのアカウントには追跡中の公式ブランドまたは企業との関連があります。既存の関連を下に表示します。",
        "history_empty": "リスト同期の履歴はまだありません。",
        "review_note": "これらの候補は登録やリスト追加の前に確認が必要です。HF で検証済みのモデル開発者は「発見した公式アカウント」に表示されます。",
        "found": "発見した公式アカウント", "registered": "登録済み", "added": "Call A 追加確認済み",
        "pending": "評価待ち", "review": "要確認", "confirmed": "メンバー確認済み",
        "coverage": "初回スキャンの対象範囲", "not_started": "初回スキャンは未開始です。",
        "enumerated": "列挙済み", "population": "対象数", "complete": "列挙完了",
        "incomplete": "列挙中", "coverage_note": "列挙数は保存済み投稿者の数です。全アカウントの評価完了を意味しません。",
        "account": "アカウント", "organization": "組織", "decision": "発見判定", "list": "Call A リスト",
        "evidence": "判定の根拠", "updated": "最終更新", "previous": "前へ", "next": "次へ",
        "page": "ページ", "of": "/", "add_note": "追加の確認、メンバー確認、既存メンバーは別の結果です。",
        "outcomes": {"not_queued": "未登録", "added": "追加確認済み", "confirmed_after_request": "追加要求後にメンバー確認", "already_present": "既存メンバー；追加要求なし", "request_unconfirmed": "追加要求済み；結果未確認", "queued": "待機中"},
        "requested": "初回追加要求", "acknowledged": "初回追加確認", "observed": "メンバー確認時刻",
        "attempts": "試行回数", "error": "直近のエラー", "models": "モデル種別", "policy": "ポリシー", "model": "評価モデル",
    },
}


_CANDIDATE_COPY = {
    "en": {
        "hf_verified": "HF verified",
        "failed_evaluations": "Failed evaluations",
        "already_tracked": "Already tracked", "tracked_brands": "Tracked brands", "tracked_companies": "Tracked companies",
        "title": "Candidate queue", "note": "Screening selects candidates; completed LLM decisions count actual evaluations. Verified HF model publishers can be approved automatically; other positive decisions require human review. Gold accounts go first.",
        "screened": "Authors screened", "selected": "Candidates selected", "llm_evaluated": "Accounts evaluated by LLM",
        "owner_settled": "Owner settled", "waiting": "Waiting", "evaluating": "Evaluating", "retry_due": "Retry pending",
        "review_needed": "Needs human review", "rejected": "Rejected", "registered": "Registered", "no_evidence": "No evidence",
        "all": "All candidates", "status": "Candidate status", "search": "Search candidates", "apply": "Apply filters",
        "empty": "No candidates match these filters.", "entrance": "Candidate entrance", "gold": "Gold / business badge",
        "bio": "Development bio and website", "release": "Organization and release evidence",
    },
    "zh_hans": {
        "hf_verified": "HF 已验证",
        "failed_evaluations": "评估失败",
        "already_tracked": "已追踪", "tracked_brands": "已追踪品牌", "tracked_companies": "已追踪公司",
        "title": "候选账号队列", "note": "筛选仅选出候选账号；LLM 判定完成数统计实际评估。HF 模型发布者经验证后可自动确认；其他正面判定需要人工审核。金标账号优先。",
        "screened": "已筛选作者", "selected": "已选候选账号", "llm_evaluated": "LLM 已评估账号",
        "owner_settled": "所有者已确认", "waiting": "等待中", "evaluating": "评估中", "retry_due": "等待重试",
        "review_needed": "需人工审核", "rejected": "已排除", "registered": "已登记", "no_evidence": "无证据",
        "all": "全部候选账号", "status": "候选状态", "search": "搜索候选账号", "apply": "应用筛选",
        "empty": "没有符合筛选条件的候选账号。", "entrance": "入选依据", "gold": "金标／企业认证",
        "bio": "模型开发简介和网站", "release": "组织和发布证据",
    },
    "ja": {
        "hf_verified": "HF 検証済み",
        "failed_evaluations": "評価失敗",
        "already_tracked": "追跡済み", "tracked_brands": "追跡中のブランド", "tracked_companies": "追跡中の企業",
        "title": "候補アカウントの待機列", "note": "スクリーニングは候補の選定です。LLM の判定完了数は実際の評価を数えます。HF のモデル公開者は検証後に自動確認でき、その他の肯定判定は人の確認が必要です。金バッジを優先します。",
        "screened": "確認した投稿者", "selected": "選定した候補", "llm_evaluated": "LLM 評価済みアカウント",
        "owner_settled": "所有者確認済み", "waiting": "待機中", "evaluating": "評価中", "retry_due": "再試行待ち",
        "review_needed": "人による確認待ち", "rejected": "対象外", "registered": "登録済み", "no_evidence": "根拠なし",
        "all": "すべての候補", "status": "候補の状態", "search": "候補を検索", "apply": "絞り込む",
        "empty": "条件に一致する候補はありません。", "entrance": "選定根拠", "gold": "金／企業認証バッジ",
        "bio": "モデル開発の紹介とウェブサイト", "release": "組織とリリースの根拠",
    },
}


_REQUALIFICATION_COPY = {
    "en": {
        "title": "Qualification rerun", "population": "Frozen accounts",
        "note": "Qualifying results need human review unless independently verified. Newly qualifying counts exclude earlier positive results.",
        "completed": "Processed", "qualified": "Qualifying", "newly_qualified": "Newly qualifying",
        "model": "Model developers", "agent": "Agent developers", "harness": "Harness developers",
        "uncertain": "Uncertain", "rejected": "Rejected", "failed": "Failed", "pending": "Pending",
        "retry_pending": "Retry pending", "excluded": "Excluded from rerun", "hf_verified": "HF verified and registered",
    },
    "zh_hans": {
        "title": "资格重新评估", "population": "固定账号数",
        "note": "符合条件的结果需人工审核，除非已独立验证。新符合条件数不包含之前的正面判定。",
        "completed": "已处理", "qualified": "符合条件", "newly_qualified": "新符合条件",
        "model": "模型开发者", "agent": "智能体开发者", "harness": "运行框架开发者",
        "uncertain": "不确定", "rejected": "已排除", "failed": "失败", "pending": "待处理",
        "retry_pending": "等待重试", "excluded": "不参与重评", "hf_verified": "HF 已验证并登记",
    },
    "ja": {
        "title": "適格性の再評価", "population": "固定したアカウント数",
        "note": "独立した検証がない適格判定には人の確認が必要です。新規適格数には以前の肯定判定を含みません。",
        "completed": "処理済み", "qualified": "適格", "newly_qualified": "新規適格",
        "model": "モデル開発者", "agent": "エージェント開発者", "harness": "実行基盤開発者",
        "uncertain": "不確定", "rejected": "対象外", "failed": "失敗", "pending": "未処理",
        "retry_pending": "再試行待ち", "excluded": "再評価対象外", "hf_verified": "HF 検証・登録済み",
    },
}


_FROZEN_RUN_COPY = {
    "en": {
        "previous_category": 'Previously qualifying',
        "uncertain_category": 'Uncertain',
        "rejected_category": 'Rejected',
        "failed_category": 'Failed evaluations',
        "excluded_category": 'Excluded',
        "previous_note": 'Companies that passed before the frozen run and qualify again under the new rule.',
        "uncertain_note": 'Completed evaluations without enough evidence to settle qualification.',
        "rejected_note": 'Completed evaluations that do not meet the qualification rule.',
        "failed_note": 'Evaluations with a terminal error and no valid new-rule decision.',
        "excluded_note": 'Frozen accounts excluded from rerun evaluation, for example because evidence changed or an account was already settled.',
        "title": "Frozen account run", "admin": "Admin", "scope": "Only accounts in this frozen cohort.",
        "frozen_at": "Frozen at", "updated": "Updated", "progress": "Run progress",
        "newly": "Newly qualifying", "awaiting": "Awaiting", "pending": "Pending",
        "newly_note": "New positive results under the broader model, agent or harness rule. Earlier positives are excluded. Human review is still needed unless independently verified.",
        "awaiting_note": "Evaluations waiting for another attempt after a temporary error. These are not qualification decisions.",
        "pending_note": "Frozen accounts waiting for their first new-rule result, including requests in flight.",
        "search": "Search account or company", "apply": "Search", "account": "Account", "company": "Company",
        "development": "Development", "detail": "Decision or queue detail", "evidence": "Evidence and earlier result",
        "baseline": "Earlier result", "accepted": "Previously qualifying", "review_needed": "Previously uncertain",
        "no_decision": "No earlier valid decision", "rejected": "Rejected", "model_label": "Model", "agent_label": "Agent", "harness_label": "Harness",
        "next_retry": "Next retry", "in_flight": "Evaluation in flight", "waiting": "Waiting for evaluation",
        "hf_verified": "HF verified and registered", "empty": "No accounts in this view.",
        "not_started": "The frozen run has not been initialized.", "pages": "Account pages", "page": "Page",
        "previous": "Previous", "next": "Next", "other": "Other results", "refresh": "Refresh",
    },
    "zh_hans": {
        "previous_category": '之前已符合条件',
        "uncertain_category": '不确定',
        "rejected_category": '未通过',
        "failed_category": '评估失败',
        "excluded_category": '不参与重评',
        "previous_note": '在固定扫描前已通过，并再次符合新规则的公司。',
        "uncertain_note": '评估已完成，但证据不足以确定是否符合条件。',
        "rejected_note": '评估已完成，不符合资格规则。',
        "failed_note": '评估出现终止错误，尚无有效的新规则判定。',
        "excluded_note": '未参与本次重评的固定账号，例如证据已更改或身份已经确认。',
        "title": "固定账号扫描", "admin": "管理", "scope": "仅显示此固定批次内的账号。",
        "frozen_at": "固定时间", "updated": "更新时间", "progress": "扫描进度",
        "newly": "新符合条件", "awaiting": "等待中", "pending": "待处理",
        "newly_note": "按照模型、智能体或运行框架新规则首次通过的账号，不包含之前的正面判定。未经独立验证的结果仍需人工审核。",
        "awaiting_note": "因暂时错误而等待再次评估的账号，不代表资格判定。",
        "pending_note": "等待新规则首次结果的固定账号，包括正在评估的账号。",
        "search": "搜索账号或公司", "apply": "搜索", "account": "账号", "company": "公司",
        "development": "开发类型", "detail": "判定或队列详情", "evidence": "证据和之前的结果",
        "baseline": "之前的结果", "accepted": "之前符合条件", "review_needed": "之前不确定",
        "no_decision": "之前无有效判定", "rejected": "已排除", "model_label": "模型", "agent_label": "智能体", "harness_label": "运行框架",
        "next_retry": "下次重试", "in_flight": "正在评估", "waiting": "等待评估",
        "hf_verified": "HF 已验证并登记", "empty": "此视图没有账号。",
        "not_started": "固定扫描尚未初始化。", "pages": "账号分页", "page": "页",
        "previous": "上一页", "next": "下一页", "other": "其他结果", "refresh": "刷新",
    },
    "ja": {
        "previous_category": '以前から適格',
        "uncertain_category": '不確定',
        "rejected_category": '不適格',
        "failed_category": '評価失敗',
        "excluded_category": '再評価対象外',
        "previous_note": '固定前に適格で、新基準でも再び適格と判定された会社です。',
        "uncertain_note": '評価は完了しましたが、適格性を確定する根拠が不足しています。',
        "rejected_note": '評価が完了し、適格基準を満たさないと判定された対象です。',
        "failed_note": '終端エラーで有効な新基準の判定が得られなかった評価です。',
        "excluded_note": '根拠の変更や確定済みの状態などにより再評価から除外された固定対象です。',
        "title": "固定アカウントの再評価", "admin": "管理", "scope": "固定した対象内のアカウントのみを表示します。",
        "frozen_at": "固定日時", "updated": "更新日時", "progress": "再評価の進捗",
        "newly": "新規適格", "awaiting": "待機中", "pending": "未処理",
        "newly_note": "モデル・エージェント・実行基盤の新基準で新たに適格になったアカウントです。以前の肯定判定は含みません。独立した検証がなければ人の確認が必要です。",
        "awaiting_note": "一時的なエラー後の再試行待ちです。適格性の判定ではありません。",
        "pending_note": "新基準による最初の結果を待つ固定対象です。評価中のリクエストも含みます。",
        "search": "アカウント・会社を検索", "apply": "検索", "account": "アカウント", "company": "会社",
        "development": "開発区分", "detail": "判定・待機の詳細", "evidence": "根拠と以前の結果",
        "baseline": "以前の結果", "accepted": "以前から適格", "review_needed": "以前は不確定",
        "no_decision": "以前の有効な判定なし", "rejected": "対象外", "model_label": "モデル", "agent_label": "エージェント", "harness_label": "実行基盤",
        "next_retry": "次の再試行", "in_flight": "評価中", "waiting": "評価待ち",
        "hf_verified": "HF 検証・登録済み", "empty": "この表示にアカウントはありません。",
        "not_started": "固定対象の再評価はまだ初期化されていません。", "pages": "アカウントのページ", "page": "ページ",
        "previous": "前へ", "next": "次へ", "other": "その他の結果", "refresh": "更新",
    },
}


def _can_review_products(request: HttpRequest) -> bool:
    if not request.user.is_authenticated:
        return False
    from project.middleware import is_verified_allowed_owner

    return bool(
        request.user.is_staff
        or is_verified_allowed_owner(request.user, settings.PRODUCT_REVIEW_OWNER_EMAILS)
    )


def _product_review_context(
    request: HttpRequest, proposal: ProductVerificationProposal | None = None
) -> dict[str, Any]:
    locale = _resolve_locale(request)
    from monitor.pulse_views import admin_context
    copy_locale = "zh_hans" if locale in {"zh_cn", "zh-CN"} else locale
    from pathlib import Path

    from core.official_company_admin import (
        CANDIDATE_STATUSES,
        account_report,
        candidate_report,
    )
    from x_monitor.config import load_config

    # Older bookmarked candidate filters keep opening their queue. The normal
    # admin entry point opens settled accounts, with review and audit separate.
    default_tab = "queue" if any(key in request.GET for key in ("candidate_status", "candidate_q", "candidate_page")) else "found"
    accounts_tab = request.GET.get("accounts_tab", default_tab)
    if accounts_tab not in {"found", "review", "failed", "tracked", "queue", "history"}:
        accounts_tab = "found"
    report = account_report(
        list_id=load_config(Path("config.yaml")).official_company.list_id,
        page=request.GET.get("accounts_page", 1),
        section="history" if accounts_tab == "history" else "found",
    )
    admin_copy = _ADMIN_COPY.get(copy_locale, _ADMIN_COPY["en"])
    for row in report["rows"]:
        row["list_label"] = admin_copy["outcomes"][row["list_outcome"]]
    from core.official_company_requalification import cohort_report

    rerun = cohort_report()
    rerun_copy = _REQUALIFICATION_COPY.get(copy_locale, _REQUALIFICATION_COPY["en"])
    fixed_status = {"review": "review_needed", "failed": "failed_evaluations", "tracked": "already_tracked"}.get(accounts_tab)
    candidates = candidate_report(
        page=request.GET.get("candidate_page", 1),
        status=fixed_status or request.GET.get("candidate_status", "all"),
        query=request.GET.get("candidate_q", ""),
    )
    candidate_copy = _CANDIDATE_COPY.get(copy_locale, _CANDIDATE_COPY["en"])
    for row in candidates["rows"]:
        state = row["state"]
        row["entrance_label"] = candidate_copy[{1: "gold", 2: "bio", 3: "release"}[state.candidate_priority]]
        status_key = {"pending": "waiting", "claimed": "evaluating", "accepted": "review_needed"}.get(state.status, state.status)
        if state.status == "accepted" and state.decision.get("hf_verification", {}).get("outcome") == "passed":
            status_key = "hf_verified"
        if row["attention_category"]:
            status_key = row["attention_category"]
        row["status_label"] = candidate_copy["owner_settled"] if state.model == "owner-attestation" else candidate_copy.get(status_key, state.status)
    for paginated, key in [(report, "accounts_page"), (candidates, "candidate_page")]:
        for direction in ["previous", "next"]:
            paginated[direction + "_url"] = ""
            if getattr(paginated["page"], "has_" + direction)():
                params = request.GET.copy()
                params[key] = getattr(paginated["page"], direction + "_page_number")()
                params["locale"] = locale
                params["accounts_tab"] = accounts_tab
                paginated[direction + "_url"] = "?" + params.urlencode()
    tabs = []
    for key, label, count in [
        ("found", admin_copy["found"], report["summary"]["found"]),
        ("review", admin_copy["review_tab"], candidates["summary"]["review_needed"]),
        ("failed", admin_copy["failed_tab"], candidates["summary"]["failed_evaluations"]),
        ("tracked", admin_copy["tracked_tab"], candidates["summary"]["already_tracked"]),
        ("queue", admin_copy["queue_tab"], candidates["summary"]["selected"]),
        ("history", admin_copy["history_tab"], None),
    ]:
        params = request.GET.copy()
        for param in ("candidate_page", "accounts_page", "candidate_status"):
            params.pop(param, None)
        params["locale"] = locale
        params["accounts_tab"] = key
        tabs.append({"key": key, "label": label, "count": count, "url": "?" + params.urlencode()})
    from core.pulse_admin_audit import (
        ADMIN_MENU_SECTIONS,
        canary_admin_context,
        pulse_audit_page,
    )

    raw_section = (request.GET.get("section") or "").strip()
    valid_sections = {k for k, _ in ADMIN_MENU_SECTIONS}
    if raw_section in valid_sections:
        admin_section = raw_section
    elif any(k in request.GET for k in ("accounts_tab", "candidate_status", "candidate_page", "accounts_page")):
        admin_section = "official-accounts"
    else:
        admin_section = "product-release"

    admin_menu = [
        {
            "key": key,
            "label": label,
            "url": reverse("product_review") + "?" + urlencode({"section": key, "locale": locale}),
        }
        for key, label in ADMIN_MENU_SECTIONS
    ]

    try:
        pulse_page_num = max(1, int(request.GET.get("pulse_page", "1")))
    except (TypeError, ValueError):
        pulse_page_num = 1
    pulse_audit = (
        pulse_audit_page(
            filter_key=request.GET.get("pulse_filter", "all"),
            query=request.GET.get("pulse_q", ""),
            page=pulse_page_num,
        )
        if admin_section == "product-release"
        else None
    )
    canary_admin = canary_admin_context() if admin_section == "canary" else None

    def _pulse_audit_url(*, filter_key: str | None = None, page_num: int = 1) -> str:
        params = request.GET.copy()
        params["section"] = "product-release"
        params["locale"] = locale
        params["pulse_filter"] = filter_key if filter_key is not None else (pulse_audit["active_filter"] if pulse_audit else "all")
        if page_num > 1:
            params["pulse_page"] = str(page_num)
        else:
            params.pop("pulse_page", None)
        return "?" + params.urlencode()

    pulse_audit_filter_links = (
        [
            {"key": key, "label": label, "url": _pulse_audit_url(filter_key=key, page_num=1)}
            for key, label in pulse_audit["filters"]
        ]
        if pulse_audit
        else []
    )
    pulse_audit_prev_url = (
        _pulse_audit_url(page_num=pulse_audit["page"] - 1) if pulse_audit and pulse_audit["has_prev"] else ""
    )
    pulse_audit_next_url = (
        _pulse_audit_url(page_num=pulse_audit["page"] + 1) if pulse_audit and pulse_audit["has_next"] else ""
    )

    return {
        "active_locale": locale,
        "copy": _PRODUCT_REVIEW_COPY.get(copy_locale, _PRODUCT_REVIEW_COPY["en"]),
        **admin_context(),
        "admin_copy": admin_copy,
        "admin_section": admin_section,
        "admin_menu": admin_menu,
        "canary_admin": canary_admin,
        "accounts_tab": accounts_tab,
        "account_tabs": tabs,
        "account_section_title": admin_copy["history_tab"] if accounts_tab == "history" else admin_copy["accounts"],
        "account_section_empty": admin_copy["history_empty"] if accounts_tab == "history" else admin_copy["empty"],
        "candidate_section_title": admin_copy[accounts_tab + "_tab"] if fixed_status else candidate_copy["title"],
        "candidate_section_note": admin_copy[accounts_tab + "_note"] if fixed_status else candidate_copy["note"],
        "official_accounts": report,
        "official_candidates": candidates,
        "candidate_copy": candidate_copy,
        "candidate_fixed_status": bool(fixed_status),
        "qualification_rerun": rerun,
        "frozen_run_label": _FROZEN_RUN_COPY.get(copy_locale, _FROZEN_RUN_COPY["en"])["title"],
        "rerun_copy": rerun_copy,
        "rerun_metrics": [
            {"key": key, "label": rerun_copy[key], "value": rerun[key]}
            for key in ("completed", "qualified", "newly_qualified", "model", "agent", "harness",
                        "uncertain", "rejected", "failed", "pending", "retry_pending", "excluded", "hf_verified")
        ] if rerun else [],
        "candidate_metrics": [
            {"key": key, "label": candidate_copy[key], "value": value}
            for key, value in candidates["summary"].items()
            if not fixed_status or key == fixed_status
        ],
        "candidate_status_options": [
            {"value": key, "label": candidate_copy[key]} for key in CANDIDATE_STATUSES
        ],
        "candidate_refreshed_at": django_timezone.now(),
        "pulse_audit": pulse_audit,
        "pulse_audit_filter_links": pulse_audit_filter_links,
        "pulse_audit_prev_url": pulse_audit_prev_url,
        "pulse_audit_next_url": pulse_audit_next_url,
        "proposal": proposal,
        "brands": Brand.objects.filter(is_sentinel=False).order_by("nickname") if proposal else (),
        "companies": Company.objects.prefetch_related("labels").order_by("nickname") if proposal else (),
        "product_types": product_type_choices() if proposal else (),
    }


@login_required
def frozen_account_run(request: HttpRequest) -> HttpResponse:
    if not _can_review_products(request):
        return HttpResponseForbidden("Admin requires owner or staff access.")
    from core.official_company_requalification_admin import (
        OTHER_CATEGORIES,
        TABS,
        frozen_run_report,
    )

    locale = _resolve_locale(request)
    copy_locale = "zh_hans" if locale in {"zh_cn", "zh-CN"} else locale
    copy = {**_REQUALIFICATION_COPY.get(copy_locale, _REQUALIFICATION_COPY["en"]),
            **_FROZEN_RUN_COPY.get(copy_locale, _FROZEN_RUN_COPY["en"])}
    report = frozen_run_report(tab=request.GET.get("tab", "newly"),
                               page=request.GET.get("page", 1), query=request.GET.get("q", ""))

    def page_url(tab, page=1):
        params = request.GET.copy()
        for key, value in {"locale": locale, "tab": tab, "page": page}.items():
            params[key] = value
        return reverse("frozen_account_run") + "?" + params.urlencode()

    for row in report["rows"]:
        kind = row["development_type"]
        row["development_label"] = copy.get(str(kind) + "_label", "—")
        row["baseline_label"] = copy.get(row["baseline_outcome"], copy["no_decision"])
        row["pending_label"] = copy["in_flight"] if row["attempt_id"] else copy["waiting"]
    current = report["page"]
    summary = report["summary"]
    return render(request, "monitor/frozen_account_run.html", {
        "active_locale": locale, "frozen_copy": copy, "frozen_run": report,
        "admin_url": reverse("product_review") + "?" + urlencode({"locale": locale}),
        "refresh_url": page_url(report["tab"], current.number if current else 1),
        "frozen_tabs": [{"key": key, "label": copy[key], "count": summary[bucket],
                         "url": page_url(key)} for key, bucket in TABS.items()] if summary else [],
        "frozen_categories": [{"key": key, "label": copy[key + "_category"],
                               "count": summary[bucket] - (summary["newly_qualified"] if key == "previous" else 0),
                               "url": page_url(key)} for key, bucket in OTHER_CATEGORIES.items()] if summary else [],
        "frozen_metrics": [{"key": key, "label": copy[key], "value": summary[key]}
                           for key in ("population", "completed", "qualified")] if summary else [],
        "section_title": copy.get(report["tab"] + "_category", copy[report["tab"]]),
        "section_note": copy[report["tab"] + "_note"],
        "previous_url": page_url(report["tab"], current.previous_page_number()) if current and current.has_previous() else "",
        "next_url": page_url(report["tab"], current.next_page_number()) if current and current.has_next() else "",
        "refreshed_at": django_timezone.now(),
    })


@login_required
def product_review(request: HttpRequest) -> HttpResponse:
    if not _can_review_products(request):
        return HttpResponseForbidden("Product review requires owner or staff access.")
    return render(request, "monitor/product_review.html", _product_review_context(request))


@login_required
def product_review_legacy(request: HttpRequest, proposal_id: int | None = None) -> HttpResponse:
    if not _can_review_products(request):
        return HttpResponseForbidden("Admin requires owner or staff access.")
    if proposal_id is not None and request.method == "POST":
        return product_review_detail(request, proposal_id)
    target = reverse("product_review_detail", args=[proposal_id]) if proposal_id is not None else reverse("product_review")
    if request.GET:
        target += "?" + request.GET.urlencode()
    return redirect(target, permanent=True)


@login_required
def product_review_detail(request: HttpRequest, proposal_id: int) -> HttpResponse:
    if not _can_review_products(request):
        return HttpResponseForbidden("Product review requires owner or staff access.")
    proposal = ProductVerificationProposal.objects.select_related(
        "source_post", "account", "proposed_brand", "proposed_candidate",
        "resolved_product",
    ).filter(pk=proposal_id).first()
    if proposal is None:
        raise Http404("Product proposal not found")
    if request.method == "POST":
        reviewer = (request.user.email or request.user.get_username()).strip()
        try:
            decide_product_proposal(
                proposal_id=proposal.pk,
                action=request.POST.get("action", ""),
                reviewer=reviewer,
                reason=request.POST.get("reason", ""),
                brand_id=request.POST.get("brand_id", ""),
                product_type=request.POST.get("product_type", ""),
                catalog_mode=request.POST.get("catalog_mode", "x_only"),
                new_brand_id=request.POST.get("new_brand_id", ""),
                company_id=request.POST.get("company_id", ""),
            )
        except ProductReviewError as exc:
            return HttpResponseBadRequest(str(exc))
        target = reverse("product_review_detail", args=[proposal.pk])
        return redirect(target + "?" + urlencode({"locale": _resolve_locale(request)}))
    return render(request, "monitor/product_review.html", _product_review_context(request, proposal))


# ============================================================================
# Stub views
# ============================================================================


@login_required
def spend_stub(request: HttpRequest) -> HttpResponse:
    """GET /spend.html — spend panel stub."""
    return render(
        request,
        "monitor/_spend.html",
        {},
    )



def _safe_home_redirect(
    request: HttpRequest,
    *,
    drop_query_keys: tuple[str, ...] = (),
) -> str:
    """Keep cookie-setting endpoints on the dashboard origin."""
    referrer = request.META.get("HTTP_REFERER", "")
    if url_has_allowed_host_and_scheme(
        referrer,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        if not drop_query_keys:
            return referrer
        parsed = urlsplit(referrer)
        query = urlencode([
            (key, value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
            if key not in drop_query_keys
        ])
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, parsed.fragment))
    return "/"


@require_POST
def set_locale(request: HttpRequest, locale: str) -> HttpResponse:
    """POST /locale/<locale>/ — set locale cookie and redirect back."""
    normalized = _normalize_locale(locale)
    from django.utils import translation
    django_code = {
        "zh_cn": "zh-hans",
        "zh-CN": "zh-hans",
        "zh_hans": "zh-hans",
        "en": "en",
        "ja": "ja",
        "ja-JP": "ja",
    }.get(normalized, "en")
    translation.activate(django_code)
    response = redirect(_safe_home_redirect(request, drop_query_keys=("locale",)))
    response.set_cookie("locale", normalized, max_age=365 * 24 * 3600)
    request.session["_language"] = django_code
    return response


@require_POST
def set_window(request: HttpRequest, days: int) -> HttpResponse:
    """POST /window/<days>/ — set window cookie and redirect back."""
    response = redirect(_safe_home_redirect(request))
    response.set_cookie("home_window", str(days), max_age=365 * 24 * 3600)
    return response
