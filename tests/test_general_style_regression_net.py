"""Server outputs the General-style homepage port must leave unchanged.

The baseline under ``tests/fixtures/general_style_baseline/`` was captured from
the deployed revision before any product change, with the clock fixed and the
deterministic v22 fixture seeded. Set ``GENERAL_STYLE_BASELINE_CAPTURE=1`` to
rewrite it; a normal run compares every key and value. Values the port changes
on purpose are listed in ``INTENDED_CHANGES`` and checked against their new
strings instead.
"""

from __future__ import annotations

import html
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from monitor.views import _clear_home_pulse_cache, _each_tab_entries
from tests.test_chart_harvest_coverage import record_harvest
from tests.v22_support import fixture_from_oracle, seed_real_home_orm

pytestmark = [pytest.mark.django_db, pytest.mark.requires_postgres]

BASELINE_DIR = Path(__file__).parent / "fixtures" / "general_style_baseline"
FIXED_NOW = datetime(2026, 10, 27, 12, 2, 30, tzinfo=UTC)
LOCALES = ("en", "zh_cn", "ja")
WINDOWS = (1, 7, 30, 365)
EACH_BRAND = "deepseek"
CAPTURE = os.environ.get("GENERAL_STYLE_BASELINE_CAPTURE") == "1"
# Row-relative time text ("16h", "(09:30 local)") is computed against the wall
# clock, not the patched one, so it is excluded with the per-run identifiers.
VOLATILE_KEYS = frozenset(
    {"id", "pk", "post_id", "account_id", "run_id", "meta_text", "ts_abs_text"}
)

# Exact replacements the port makes on purpose: {baseline string: new string}.
INTENDED_CHANGES: dict[str, str] = {}

_DATA_HOME = re.compile(r"data-home='([^']*)'")


def _normalize(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _normalize(_unordered(key, item))
            for key, item in sorted(value.items())
            if key not in VOLATILE_KEYS
        }
    if isinstance(value, list):
        return [_normalize(item) for item in value]
    return value


# Per-brand classification lists the feed reads with queries that have no
# ORDER BY (``monitor.views`` at the protected baseline): their order follows
# table state, not code.
DATABASE_ORDERED_LISTS = frozenset(
    {"post_types", "product_labels", "audience_topics", "geopolitical_modes"}
)


def _unordered(key: str, value: Any) -> Any:
    """Remove order the database chooses; the inspection JSON inherits it."""
    if key in DATABASE_ORDERED_LISTS and isinstance(value, list) and all(
        isinstance(item, dict) and "key" in item for item in value
    ):
        return sorted(value, key=lambda item: item["key"])
    if key == "signal_inspections_json" and isinstance(value, str):
        return json.loads(value)
    return value


def _apply_intended(value: Any) -> Any:
    if isinstance(value, str):
        for old, new in INTENDED_CHANGES.items():
            value = value.replace(old, new)
        return value
    if isinstance(value, dict):
        result = {key: _apply_intended(item) for key, item in value.items()}
        if "harvest_coverage" in value and "colors" in value and "days" in value:
            # This baseline has fresh completed coverage; no tail is partial.
            result["partial_buckets"] = ([False] * len(value["days"]) if value.get("window_days") == 1 else [])
        if value.get("tab") == "lang" and "zh" not in result["series"]:
            # The fixture has detected languages on every post. The new source-only
            # series is empty and sorts next to Simplified Chinese at the same count.
            simplified = next(i for i, entry in enumerate(result["entries"]) if entry["key"] == "zh-hans")
            result["entries"].insert(simplified, {"key": "zh", "label": "中文", "color": "#0ea5e9"})
            result["series"]["zh"] = [0] * len(value["days"])
        # Feed rows now expose whether a reader has requested translation.
        # This fixture contains no translation requests.
        if "row_key" in value and "text_original" in value:
            result["translation_status"] = "not_requested"
            # The feed now exposes its effective source language separately;
            # this fixture's detected languages are already populated.
            result["effective_language"] = value.get("lang_detected")
        return result
    if isinstance(value, list):
        return [_apply_intended(item) for item in value]
    return value


def _chart_payload(client, window: int, locale: str) -> dict:
    _clear_home_pulse_cache()
    response = client.get(
        "/chart.html", {"window": window, "locale": locale, "timezone": "UTC"}
    )
    assert response.status_code == 200
    match = _DATA_HOME.search(response.content.decode())
    assert match, "chart fragment carries no data-home payload"
    return json.loads(html.unescape(match.group(1)))


def _each_payload(client, tab: str, window: int, locale: str) -> dict:
    _clear_home_pulse_cache()
    response = client.get(
        "/dashboard/each/chart/",
        {"brand": EACH_BRAND, "tab": tab, "window": window, "locale": locale},
    )
    assert response.status_code == 200, response.content
    return response.json()


def _feed_pages(client, locale: str) -> list[dict]:
    pages = []
    cursor = None
    for _ in range(2):
        params = {"locale": locale, "limit": 25}
        if cursor:
            params["cursor"] = cursor
        response = client.get("/feed/", params)
        assert response.status_code == 200
        payload = response.json()
        pages.append(payload)
        cursor = payload.get("next_cursor")
        if not cursor:
            break
    return pages


@pytest.fixture
def frozen_home(db, settings):
    from core.models import AudienceTopicScheme, SentimentKey

    settings.SECURE_SSL_REDIRECT = False
    # Recreate the current migration seeds after transaction-based tests flush
    # them, so this fixed-input oracle sees the same vocabulary on every run.
    SentimentKey.objects.get_or_create(key="neutral")
    AudienceTopicScheme.objects.get_or_create(
        key="ai_audience_topics/v1", defaults={"revision": 1, "manifest_hash": "0" * 64}
    )
    with patch("django.utils.timezone.now", return_value=FIXED_NOW):
        seed_real_home_orm(fixture_from_oracle())
        record_harvest(FIXED_NOW, finished_at=FIXED_NOW, staggered=False)
        _clear_home_pulse_cache()
        yield


def _captures(client) -> dict[str, Any]:
    captures: dict[str, Any] = {}
    for locale in LOCALES:
        for window in WINDOWS:
            captures[f"chart-{window}d-{locale}"] = _chart_payload(client, window, locale)
            for tab in _each_tab_entries(locale):
                captures[f"each-{tab}-{window}d-{locale}"] = _each_payload(
                    client, tab, window, locale
                )
        captures[f"feed-{locale}"] = _feed_pages(client, locale)
    return captures


def test_server_outputs_match_the_pre_port_baseline(client, frozen_home):
    from x_monitor.config import HeadlineNarrativeConfig

    with (
        patch("django.utils.timezone.now", return_value=FIXED_NOW),
        patch(
            "monitor.trend_narrative_projection._load_config",
            return_value=HeadlineNarrativeConfig(
                serving_enabled=True, activation_state="owner_override",
            ),
        ),
    ):
        captures = {name: _normalize(value) for name, value in _captures(client).items()}

    if CAPTURE:
        BASELINE_DIR.mkdir(parents=True, exist_ok=True)
        for name, value in captures.items():
            (BASELINE_DIR / f"{name}.json").write_text(
                json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n",
                encoding="utf-8",
            )
        return

    stored = sorted(path.stem for path in BASELINE_DIR.glob("*.json"))
    assert stored == sorted(captures), "baseline set differs from the captured surfaces"
    for name, value in captures.items():
        baseline = _normalize(
            json.loads((BASELINE_DIR / f"{name}.json").read_text(encoding="utf-8"))
        )
        if name.startswith("chart-"):
            # This fixture has no hourly publication. The new summary reader
            # must show an unavailable card for each tracked pill in its order.
            summary = value.pop("trend_narrative")
            baseline.pop("trend_narrative")
            expected_brands = [entry["nickname"] for entry in baseline["pulse"]["entries"]]
            assert summary["schema_version"] == 3
            assert summary["state"] == "unavailable"
            assert summary["window_days"] == baseline["window_days"]
            assert summary["computed_at"] == baseline["computed_at"]
            assert summary["facts_as_of"] is None
            assert summary["selection"] == {
                "mode": "all", "requested_count": len(expected_brands),
                "returned_count": len(expected_brands), "truncated": False, "summary": "",
            }
            assert [item["brand"]["key"] for item in summary["items"]] == expected_brands
            unavailable_phrase = {
                "en": "trend summary is unavailable",
                "zh_cn": "的趋势摘要暂不可用",
                "ja": "のトレンド分析は現在利用できません",
            }[name.rsplit("-", 1)[1]]
            assert all(
                item["state"] == "unavailable"
                and item["attempted_at"] is None
                and item["verified_at"] is None
                and unavailable_phrase in item["headline"]
                and not item["sources"]
                for item in summary["items"]
            )
        assert value == _apply_intended(baseline), f"{name} changed outside the intended edits"
