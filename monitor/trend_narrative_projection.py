"""Provider-free public DTO for persisted per-brand trend narratives."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from django.db.models import Prefetch
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext, override

from core.models import (
    Brand,
    BrandTrendNarrative,
    OriginalContentSource,
    TrendNarrative,
    TrendNarrativeSubject,
    TrendNarrativeRun,
    TrendNarrativeVisibleRun,
)
from monitor.trend_narrative_constants import HOURLY_WORKFLOW
from monitor.trend_narrative_coverage import selected_coverage
from x_monitor.config import HeadlineNarrativeConfig, load_config

_ZH_LOCALES = frozenset({"zh_cn", "zh-cn", "zh_hans", "zh-hans"})
_JA_LOCALES = frozenset({"ja", "ja-jp"})
_PACIFIC = ZoneInfo("America/Los_Angeles")


def project_trend_narrative(
    window_days: int,
    *,
    locale: str,
    selected_brand_keys: Sequence[str] | None = None,
    hourly_roster: Sequence[str] | None = None,
    now=None,
    computed_at: str | None = None,
    config: HeadlineNarrativeConfig | None = None,
) -> dict[str, Any]:
    """Map one visible cutoff to a safe, filter-aware browser projection."""
    if window_days not in {1, 7, 30, 365}:
        raise ValueError("unsupported trend narrative window")
    active_config = config or _load_config()
    requested_at = now or timezone.now()
    response_timestamp = computed_at or requested_at.isoformat()
    is_zh = str(locale).casefold() in _ZH_LOCALES
    is_ja = str(locale).casefold() in _JA_LOCALES
    selected = _normalize_selected_brands(selected_brand_keys)

    hourly = hourly_roster is not None
    if hourly:
        selected_set = set(selected) if selected is not None else None
        hourly_keys = [
            key for key in _unique_strings(hourly_roster)
            if selected_set is None or key in selected_set
        ]
    else:
        hourly_keys = None

    if not active_config.serving_active:
        return _disabled_projection(
            window_days=window_days,
            computed_at=response_timestamp,
            is_zh=is_zh,
            is_ja=is_ja,
        )

    if active_config.publication_source == "legacy_only" and not hourly:
        if is_ja:
            return _empty_v3_projection(
                window_days=window_days,
                selected_brand_keys=selected,
                is_zh=False,
                is_ja=True,
                now=requested_at,
                computed_at=response_timestamp,
            )
        return _project_legacy_trend_narrative(
            window_days,
            selected_brand_keys=selected,
            is_zh=is_zh,
            now=requested_at,
            computed_at=response_timestamp,
            config=active_config,
        )

    visible_runs = TrendNarrativeVisibleRun.objects.filter(window_days=window_days)
    outcomes = BrandTrendNarrative.objects.all()
    sources = OriginalContentSource.objects.select_related("post").only(
        "id", "text_id", "position", "url_snapshot", "author_label_snapshot", "post_id", "post__created_at",
    )
    if hourly:
        visible_runs = visible_runs.filter(run__workflow_key=HOURLY_WORKFLOW)
        outcomes = outcomes.filter(brand_key_snapshot__in=hourly_keys)
    visible = (
        visible_runs
        .select_related("run")
        .defer("run__snapshot", "run__config_snapshot", "run__decisions", "run__outcome")
        .prefetch_related(
            Prefetch(
                "run__brand_narratives",
                queryset=outcomes.select_related(
                    "brand", "last_good__brand"
                ).prefetch_related(
                    Prefetch("localized_texts__sources", queryset=sources),
                    Prefetch("last_good__localized_texts__sources", queryset=sources),
                    "localized_subject_labels",
                    "last_good__localized_subject_labels",
                ).defer(
                    "propositions",
                    "events",
                    "cited_fact_ids",
                    "cited_evidence_ids",
                    "selected_evidence_packet",
                    "final_critic_payload",
                    "last_good__propositions",
                    "last_good__events",
                    "last_good__cited_fact_ids",
                    "last_good__cited_evidence_ids",
                    "last_good__selected_evidence_packet",
                    "last_good__final_critic_payload",
                ),
            )
        )
        .first()
        if not hourly or hourly_keys
        else None
    )
    if visible is not None:
        return _project_visible_run(
            visible,
            selected_brand_keys=selected,
            hourly_keys=hourly_keys,
            is_zh=is_zh,
            is_ja=is_ja,
            now=requested_at,
            computed_at=response_timestamp,
            config=active_config,
        )

    if active_config.legacy_fallback_enabled and not is_ja and not hourly:
        legacy = _project_legacy_trend_narrative(
            window_days,
            selected_brand_keys=selected,
            is_zh=is_zh,
            now=requested_at,
            computed_at=response_timestamp,
            config=active_config,
            require_selected_subject=selected is not None,
        )
        if legacy is not None:
            return legacy

    return _empty_v3_projection(
        window_days=window_days,
        selected_brand_keys=selected,
        hourly_keys=hourly_keys,
        is_zh=is_zh,
        is_ja=is_ja,
        now=requested_at,
        computed_at=response_timestamp,
    )


def _project_legacy_trend_narrative(
    window_days: int,
    *,
    selected_brand_keys: list[str] | None,
    is_zh: bool,
    now,
    computed_at: str,
    config: HeadlineNarrativeConfig,
    require_selected_subject: bool = False,
) -> dict[str, Any] | None:
    """Return the bounded legacy DTO for migration fallback or rollback."""
    fallback_body = _fallback_body(is_zh=is_zh, disabled=False)
    base = {
        "schema_version": 2,
        "window_days": window_days,
        "computed_at": computed_at,
        "state": "unavailable",
        "state_label": _state_label("unavailable", is_zh=is_zh),
        "body": fallback_body,
        "body_prefix": "",
        "body_remainder": fallback_body,
        "observations": [],
        "subjects": [],
        "primary_brand": None,
        "generated_at": None,
        "checked_at": None,
        "facts_as_of": None,
        "coverage_state": "unknown",
    }
    current = (
        TrendNarrative.objects.filter(
            window_days=window_days,
            is_current=True,
            status=TrendNarrative.Status.PUBLISHED,
        )
        .select_related("primary_brand")
        .prefetch_related(
            Prefetch(
                "subjects",
                queryset=TrendNarrativeSubject.objects.prefetch_related(
                    "localized_labels"
                ),
            )
        )
        .first()
    )
    no_story = (
        TrendNarrative.objects.filter(
            window_days=window_days,
            status=TrendNarrative.Status.CHECKED,
            error_code="insufficient_data",
        )
        .order_by("-facts_as_of", "-latest_checked_at", "-created_at", "-pk")
        .first()
    )
    if no_story is not None and (
        current is None or _freshness_key(no_story) > _freshness_key(current)
    ):
        if selected_brand_keys is not None:
            return None if require_selected_subject else base
        return _no_story_projection(
            base,
            no_story=no_story,
            is_zh=is_zh,
            window_days=window_days,
            config=config,
            now=now,
        )
    if current is None:
        return None if require_selected_subject else base
    subjects = _subject_projection(current, is_zh=is_zh)
    if selected_brand_keys is not None:
        selected_set = set(selected_brand_keys)
        subjects = [subject for subject in subjects if subject["key"] in selected_set]
        if not subjects:
            return None if require_selected_subject else base
        # The legacy row is one shared narrative. Keep one eligible identity
        # rather than duplicating the same copy into multiple pseudo-brand cards.
        subjects = subjects[:1]
    state, checked_at = trend_narrative_state(
        current,
        window_days=window_days,
        config=config,
        now=now,
    )
    body = current.resolved_body_zh_cn if is_zh else current.body_en
    observations = _public_observations(
        current.observations_zh_cn if is_zh else current.observations_en
    )
    if current.coverage_state == "limited":
        body = f"{body} {_coverage_context(current, is_zh=is_zh)}"
    primary_brand = subjects[0] if subjects else None
    body_prefix, body_remainder = _body_parts(
        body,
        primary_brand["display_name"] if primary_brand else "",
    )
    return {
        **base,
        "state": state,
        "state_label": _state_label(state, is_zh=is_zh),
        "body": body,
        "body_prefix": body_prefix,
        "body_remainder": body_remainder,
        "observations": observations,
        "subjects": subjects,
        "primary_brand": primary_brand,
        "generated_at": _iso(current.generated_at),
        "checked_at": _iso(checked_at),
        "facts_as_of": _iso(current.facts_as_of),
        "coverage_state": current.coverage_state or "unknown",
    }


def _project_visible_run(
    visible: TrendNarrativeVisibleRun,
    *,
    selected_brand_keys: list[str] | None,
    is_zh: bool,
    is_ja: bool = False,
    now,
    computed_at: str,
    config: HeadlineNarrativeConfig,
    hourly_keys: list[str] | None = None,
) -> dict[str, Any]:
    """Project rows from exactly the run captured by the visible pointer."""
    run = visible.run
    outcomes = {row.brand_key_snapshot: row for row in run.brand_narratives.all()}
    explicit = selected_brand_keys is not None
    if hourly_keys is not None:
        candidates = chosen = hourly_keys
    else:
        manifest = _unique_strings(run.brand_manifest)
        manifest_set = set(manifest)
        ranked = [key for key in _unique_strings(run.internal_order) if key in manifest_set]
        ranked_set = set(ranked)
        ranked.extend(key for key in manifest if key not in ranked_set)
        if explicit:
            selected_set = set(selected_brand_keys)
            candidates = [key for key in ranked if key in selected_set]
            candidate_set = set(candidates)
            candidates.extend(key for key in selected_brand_keys if key not in candidate_set)
        else:
            candidates = ranked
        # Legacy ranked readers keep at most two cards and demote empty rows.
        if not explicit or len(candidates) > 2:
            candidates.sort(key=lambda key: _non_narrative_sort_key(outcomes.get(key)))
        chosen = candidates[:2]
    missing = [key for key in chosen if key not in outcomes]
    current_brands = {
        brand.nickname: brand for brand in Brand.objects.filter(nickname__in=missing)
    }
    day_dossiers = {}
    if hourly_keys is not None and run.window_days == 1 and not (is_zh or is_ja):
        run_ids = set()
        for row in outcomes.values():
            if row.status == BrandTrendNarrative.Status.APPROVED:
                run_ids.add(row.run_id)
            elif row.last_good_id:
                run_ids.add(row.last_good.run_id)
        day_dossiers = {
            (run_id, dossier["brand_key"]): dossier
            for run_id, snapshot in TrendNarrativeRun.objects.filter(pk__in=run_ids)
            .values_list("pk", "snapshot")
            for dossier in snapshot.get("dossiers", [])
        }
    items = [
        _per_brand_item(
            outcomes.get(key),
            fallback_brand=current_brands.get(key),
            brand_key=key,
            window_days=run.window_days,
            is_zh=is_zh,
            is_ja=is_ja,
            now=now,
            config=config,
            day_dossiers=day_dossiers,
            hourly_facts_as_of=run.facts_as_of if hourly_keys is not None else None,
        )
        for key in chosen
    ]
    requested_count = len(candidates)
    selection = _selection_projection(
        explicit=explicit,
        requested_count=requested_count,
        returned_count=len(items),
        is_zh=is_zh,
        is_ja=is_ja,
    )
    return _v3_projection(
        window_days=run.window_days,
        computed_at=computed_at,
        facts_as_of=_iso(run.facts_as_of),
        items=items,
        selection=selection,
        is_zh=is_zh,
        is_ja=is_ja,
    )


def _empty_v3_projection(
    *,
    window_days: int,
    selected_brand_keys: list[str] | None,
    is_zh: bool,
    is_ja: bool = False,
    now,
    computed_at: str,
    hourly_keys: list[str] | None = None,
) -> dict[str, Any]:
    selected = hourly_keys if hourly_keys is not None else selected_brand_keys or []
    shown = selected if hourly_keys is not None else selected[:2]
    brands = {
        brand.nickname: brand
        for brand in Brand.objects.filter(nickname__in=shown)
    }
    items = [
        _per_brand_item(
            None,
            fallback_brand=brands.get(key),
            brand_key=key,
            window_days=window_days,
            is_zh=is_zh,
            is_ja=is_ja,
            now=now,
            config=None,
        )
        for key in shown
    ]
    return _v3_projection(
        window_days=window_days,
        computed_at=computed_at,
        facts_as_of=None,
        items=items,
        selection=_selection_projection(
            explicit=selected_brand_keys is not None,
            requested_count=len(selected),
            returned_count=len(items),
            is_zh=is_zh,
            is_ja=is_ja,
        ),
        is_zh=is_zh,
        is_ja=is_ja,
    )


def _disabled_projection(
    *, window_days: int, computed_at: str, is_zh: bool, is_ja: bool = False
) -> dict[str, Any]:
    body = _fallback_body(is_zh=is_zh, is_ja=is_ja, disabled=True)
    return {
        "schema_version": 3,
        "window_days": window_days,
        "computed_at": computed_at,
        "facts_as_of": None,
        "state": "disabled",
        "state_label": _state_label("disabled", is_zh=is_zh, is_ja=is_ja),
        "items": [],
        "selection": {
            "mode": "all",
            "requested_count": 0,
            "returned_count": 0,
            "truncated": False,
            "summary": "",
        },
        **_v2_compatibility(body=body, items=[]),
    }


def _v3_projection(
    *,
    window_days: int,
    computed_at: str,
    facts_as_of: str | None,
    items: list[dict[str, Any]],
    selection: dict[str, Any],
    is_zh: bool,
    is_ja: bool = False,
) -> dict[str, Any]:
    states = {item["state"] for item in items}
    if not items:
        state = "unavailable"
    elif len(states) == 1:
        state = next(iter(states))
    else:
        state = "mixed"
    body = (
        items[0]["headline"]
        if items
        else _fallback_body(is_zh=is_zh, is_ja=is_ja, disabled=False)
    )
    return {
        "schema_version": 3,
        "window_days": window_days,
        "computed_at": computed_at,
        "facts_as_of": facts_as_of,
        "facts_as_of_label": (
            _absolute_time(datetime.fromisoformat(facts_as_of), is_zh=is_zh, is_ja=is_ja)
            if facts_as_of else ""
        ),
        "state": state,
        "state_label": _v3_state_label(state, is_zh=is_zh, is_ja=is_ja),
        "items": items,
        "selection": selection,
        **_v2_compatibility(body=body, items=items),
    }


def _v2_compatibility(*, body: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    """Keep the server-rendered strip safe until U6 switches to ``items``."""
    first = items[0] if items else None
    brand = first["brand"] if first else None
    prefix, remainder = _body_parts(body, brand["display_name"] if brand else "")
    subjects = []
    if brand is not None:
        subjects.append(
            {
                "position": 0,
                "support_type": "measured_candidate",
                "entity_type": "brand",
                "identity_type": "brand",
                **brand,
            }
        )
    return {
        "body": body,
        "body_prefix": prefix,
        "body_remainder": remainder,
        "observations": [first["secondary"]] if first and first["secondary"] else [],
        "subjects": subjects,
        "primary_brand": brand,
        "generated_at": first["verified_at"] if first else None,
        "checked_at": (
            first["verified_at"] or first["attempted_at"] if first else None
        ),
        "coverage_state": "unknown",
    }


def _collection_coverage(outcome: BrandTrendNarrative | None) -> tuple[int, int]:
    coverage = outcome.provenance.get("collection_coverage") if outcome is not None else None
    if isinstance(coverage, dict):
        missing = coverage.get("missing_microseconds")
        expected = coverage.get("expected_microseconds")
        if type(missing) is int and type(expected) is int and expected > 0 and 0 <= missing <= expected:
            return missing, expected
    return 0, 0


def _collection_coverage_note(missing: int, expected: int, *, is_zh: bool, is_ja: bool) -> str:
    if not missing:
        return ""
    tenths = 1000 * missing // expected
    with override("zh-hans" if is_zh else "ja" if is_ja else "en"):
        if not tenths:
            return gettext("Less than 0.1% of expected collection time is missing.")
        return gettext("%(share)s of expected collection time is missing.") % {"share": f"{tenths / 10:g}%"}


def _observed_count_copy(observed_count: Any, *, display_name: str, is_zh: bool, is_ja: bool) -> str:
    if not isinstance(observed_count, dict):
        return ""
    count = observed_count.get("post_count")
    if type(count) is not int or count < 0:
        return ""
    try:
        lower, upper = (datetime.fromisoformat(observed_count[key]) for key in ("start_at", "end_at"))
    except (KeyError, TypeError, ValueError):
        return ""
    if lower.tzinfo is None or upper.tzinfo is None or lower >= upper:
        return ""
    start, end = (point.astimezone(_PACIFIC) for point in (lower, upper))
    if is_zh:
        return f"从{start:%m月%d日 %H:%M %Z}到{end:%m月%d日 %H:%M %Z}，共采集到{count}条关于{display_name}的帖子。"
    if is_ja:
        return f"{start:%m月%d日 %H:%M %Z}から{end:%m月%d日 %H:%M %Z}までに、{display_name}に関する投稿を{count}件収集しました。"
    noun = "post" if count == 1 else "posts"
    return f"Collected {count} {noun} about {display_name} from {start:%b %-d, %-I:%M %p %Z} to {end:%b %-d, %-I:%M %p %Z}."


def _per_brand_item(
    outcome: BrandTrendNarrative | None,
    *,
    fallback_brand: Brand | None,
    brand_key: str,
    window_days: int,
    is_zh: bool,
    is_ja: bool = False,
    now,
    config: HeadlineNarrativeConfig | None,
    day_dossiers: dict | None = None,
    hourly_facts_as_of: datetime | None = None,
) -> dict[str, Any]:
    served = outcome
    state = "unavailable"
    missing, expected = _collection_coverage(outcome)
    mostly_missing = missing * 2 > expected
    if mostly_missing:
        state = "data_quality_unavailable"
    elif outcome is not None:
        if outcome.status == BrandTrendNarrative.Status.HELD and outcome.last_good:
            served = outcome.last_good
            state = "stale"
        elif outcome.status == BrandTrendNarrative.Status.APPROVED:
            verified_at = outcome.verified_at
            if hourly_facts_as_of is not None:
                fresh_at = min(hourly_facts_as_of, verified_at) if verified_at else None
                stale_after = timedelta(hours=2)
            else:
                fresh_at = verified_at
                stale_after = timedelta(minutes=config.stale_minutes[window_days] if config else 0)
            stale = fresh_at is None or now >= fresh_at + stale_after
            state = "stale" if stale else "available"
        elif outcome.status == BrandTrendNarrative.Status.NO_CONTENT:
            state = "no_content"
        elif outcome.status == BrandTrendNarrative.Status.DATA_QUALITY_UNAVAILABLE:
            state = "data_quality_unavailable"
        else:
            state = "unavailable"

    resolved_brand = fallback_brand or (
        outcome.brand if outcome is not None and outcome.brand_id is not None else None
    )
    fallback_name = (
        (resolved_brand.display_name or resolved_brand.nickname)
        if resolved_brand is not None
        else brand_key
    )
    outcome_labels = {}
    if served is not None:
        rows = getattr(served, "_prefetched_objects_cache", {}).get(
            "localized_subject_labels"
        )
        if rows is None:
            rows = served.localized_subject_labels.all()
        outcome_labels = {row.locale_id: row.label_snapshot for row in rows}
    name_en = (
        outcome_labels.get("en")
        or (resolved_brand.display_name_en if resolved_brand is not None else None)
        or fallback_name
    )
    name_zh = (
        outcome_labels.get("zh-Hans")
        or (resolved_brand.display_name_zh_cn if resolved_brand is not None else None)
        or name_en
    )
    display_name = name_zh if is_zh else name_en
    brand_exists = (
        outcome.brand_id is not None
        if outcome is not None
        else fallback_brand is not None
    )
    verified_at = served.verified_at if served is not None and not mostly_missing else None
    source_links = []
    attempted_at = outcome.attempted_at if outcome is not None else None
    if mostly_missing:
        with override("zh-hans" if is_zh else "ja" if is_ja else "en"):
            headline = gettext("More than 50% of expected data is missing")
        secondary = ""
        identifier = f"brand-trend:{outcome.pk}"
    elif state in {"available", "stale"} and served is not None:
        locale_code = "zh-cn" if is_zh else "ja" if is_ja else "en"
        localized = {
            row.locale: row for row in served.localized_texts.all()
        }
        locale_row = localized.get(locale_code)
        if locale_row is not None:
            headline = locale_row.headline
            secondary = locale_row.secondary
            from monitor.original_content import source_payload

            source_links = []
            for source, citation in zip(source_payload(locale_row), locale_row.sources.all(), strict=True):
                if urlsplit(source["url"]).scheme != "https":
                    continue
                if citation.post_id and citation.post.created_at:
                    published = citation.post.created_at.astimezone(_PACIFIC)
                    source["published_pt"] = (
                        f"{published.year}年{published.month}月{published.day}日 {published:%H:%M %Z}"
                        if is_zh or is_ja else f"{published:%b %-d at %-I:%M %p %Z}"
                    )
                source_links.append(source)
        elif is_ja:
            state = "unavailable"
            headline, secondary = _terminal_copy(
                state, display_name=display_name, is_zh=False, is_ja=True
            )
        else:
            headline = served.headline_zh_cn if is_zh else served.headline_en
            secondary = served.secondary_zh_cn if is_zh else served.secondary_en
        served_coverage = served.provenance.get("collection_coverage")
        if isinstance(served_coverage, dict) and served_coverage.get("omit_secondary") is True:
            secondary = ""
        day_dossier = (day_dossiers or {}).get((served.run_id, brand_key))
        if day_dossier is not None:
            headline = _relative_day_headline(headline, day_dossier, now)
        identifier = f"brand-trend:{served.pk}"
    else:
        observed_count = outcome.provenance.get("observed_count") if outcome is not None else None
        headline = _observed_count_copy(observed_count, display_name=display_name, is_zh=is_zh, is_ja=is_ja)
        if headline:
            state, secondary = "observed_count", ""
        else:
            headline, secondary = _terminal_copy(
                state,
                display_name=display_name,
                is_zh=is_zh,
                is_ja=is_ja,
                attempted=outcome is not None,
            )
        identifier = f"brand-trend:{outcome.pk}" if outcome is not None else None
    coverage_note = "" if mostly_missing else _collection_coverage_note(missing, expected, is_zh=is_zh, is_ja=is_ja)
    if served is not outcome:
        saved_note = _collection_coverage_note(*_collection_coverage(served), is_zh=is_zh, is_ja=is_ja)
        with override("zh-hans" if is_zh else "ja" if is_ja else "en"):
            current_label = gettext("Current window")
            saved_label = gettext("Saved recap")
        coverage_note = " ".join(f"{label}: {note}" for label, note in (
            (saved_label, saved_note), (current_label, coverage_note),
        ) if note)
    freshness = _freshness_projection(
        verified_at=verified_at,
        attempted_at=attempted_at,
        is_zh=is_zh,
        is_ja=is_ja,
        now=now,
    )
    return {
        "id": identifier,
        "brand": {
            "key": brand_key,
            "display_name": display_name,
            "url": reverse("brand_home", args=[brand_key]) if brand_exists else None,
        },
        "state": state,
        "state_label": _item_state_label(
            state, freshness=freshness, is_zh=is_zh, is_ja=is_ja
        ),
        "headline": headline,
        "secondary": secondary,
        **({"coverage_note": coverage_note} if coverage_note else {}),
        "source_count": len(source_links),
        "sources": source_links,
        "verified_at": _iso(verified_at),
        "attempted_at": _iso(attempted_at),
        "freshness": freshness,
    }


def _hours_ago(timestamp: datetime, now: datetime) -> str:
    hours = (now - timestamp).total_seconds() / 3600
    if hours < 0:
        return ""
    if hours < 1:
        minutes = int(hours * 60 + 0.5)
        if not minutes:
            return "just now"
        return f"about {minutes} minute{'s' if minutes != 1 else ''} ago"
    rounded = int(hours + 0.5)
    return f"about {rounded} hour{'s' if rounded != 1 else ''} ago"


def _relative_day_headline(headline: str, dossier: dict, now: datetime) -> str:
    """Adapt only exact English date strings bound by the saved writer packet."""
    from monitor.trend_narrative_packet import project_dossier

    raw = dossier.get("finance_context") or {}
    windows = raw.get("peak_windows") or ([raw["focus_window"]] if raw.get("focus_window") else [])
    if not windows:
        return headline
    projected = project_dossier(dossier, window_days=1)["finance_context"]
    projected_windows = projected.get("peak_windows") or [projected["focus_window"]]
    sources = {row["evidence_id"]: row for row in dossier.get("evidence", [])}
    for window, projected_window in zip(windows, projected_windows, strict=True):
        end = datetime.fromisoformat(window["end_at"])
        elapsed = _hours_ago(end, now)
        period = projected_window["period_pt"]
        if elapsed:
            headline = headline.replace(period, f"in the interval ending {elapsed} ({period})", 1)
        announcement = projected_window.get("announcement")
        if not announcement:
            continue
        source = sources[announcement["evidence_id"]]
        published = datetime.fromisoformat(source["created_at"]).astimezone(_PACIFIC)
        elapsed = _hours_ago(published, now)
        if elapsed:
            date_text = announcement["posted_pt"]
            relative = f"{elapsed} ({published:%-I:%M %p %Z})"
            headline = headline.replace(f"On {date_text},", relative[:1].upper() + relative[1:] + ",", 1)
            headline = headline.replace(f"on {date_text}", relative, 1)
            headline = headline.replace(f"at {date_text}", relative, 1)
            headline = headline.replace(date_text, relative, 1)
    return headline


def _terminal_copy(
    state: str,
    *,
    display_name: str,
    is_zh: bool,
    is_ja: bool = False,
    attempted: bool = True,
) -> tuple[str, str]:
    if state == "no_content":
        if is_ja:
            return (
                f"{display_name}にはこの期間の投稿がありません。",
                "この期間のソース収集は完了しています。",
            )
        return (
            (
                f"{display_name}在这一时间段内没有帖子。"
                if is_zh
                else f"{display_name} had no posts in this window."
            ),
            (
                "这一时间段的来源覆盖完整。"
                if is_zh
                else "Source coverage was complete for this period."
            ),
        )
    if state == "data_quality_unavailable":
        if is_ja:
            return (
                f"{display_name}のトレンド分析は現在利用できません。",
                "この期間のソースデータが不完全なため、会話量を評価していません。",
            )
        return (
            (
                f"{display_name}的趋势摘要暂不可用。"
                if is_zh
                else f"{display_name}'s trend summary is unavailable."
            ),
            (
                "这一时间段的来源数据不完整，因此未对讨论量作出判断。"
                if is_zh
                else "Source data for this window is incomplete; no claim about conversation volume was made."
            ),
        )
    if not attempted:
        if is_ja:
            return (
                f"{display_name}のトレンド分析は現在利用できません。",
                "この期間の定期トレンド分析はまだ公開されていません。",
            )
        return (
            (
                f"{display_name}的趋势摘要暂不可用。"
                if is_zh
                else f"{display_name}'s trend summary is unavailable."
            ),
            (
                "该时段尚未发布定时趋势摘要。"
                if is_zh
                else "No scheduled summary has been published for this window yet."
            ),
        )
    if is_ja:
        return (
            f"{display_name}のトレンド分析は現在利用できません。",
            "最新の確認では公開可能な分析を生成できませんでした。",
        )
    return (
        (
            f"{display_name}的趋势摘要暂不可用。"
            if is_zh
            else f"{display_name}'s trend summary is unavailable."
        ),
        (
            "最近一次审核未生成可发布的趋势摘要。"
            if is_zh
            else "The latest review attempt did not produce a publishable narrative."
        ),
    )


def _freshness_projection(
    *, verified_at, attempted_at, is_zh: bool, is_ja: bool = False, now
) -> dict[str, str | None]:
    timestamp = verified_at or attempted_at
    kind = "verified" if verified_at is not None else "attempted"
    if timestamp is None:
        return {
            "kind": None,
            "relative": "",
            "absolute": "",
            "absolute_iso": None,
        }
    relative = _relative_time(timestamp, now=now, is_zh=is_zh, is_ja=is_ja)
    if is_zh:
        relative_label = (
            f"上次验证于{relative}" if kind == "verified" else f"上次尝试于{relative}"
        )
    elif is_ja:
        relative_label = (
            f"最終確認 {relative}" if kind == "verified" else f"最終試行 {relative}"
        )
    else:
        relative_label = (
            f"last verified {relative}"
            if kind == "verified"
            else f"last attempt {relative}"
        )
    return {
        "kind": kind,
        "relative": relative_label,
        "absolute": _absolute_time(timestamp, is_zh=is_zh, is_ja=is_ja),
        "absolute_iso": _iso(timestamp),
    }


def _relative_time(value, *, now, is_zh: bool, is_ja: bool = False) -> str:
    seconds = max(0, int((now - value).total_seconds()))
    if seconds < 60:
        return "刚刚" if is_zh else "たった今" if is_ja else "just now"
    if seconds < 3600:
        amount = max(1, seconds // 60)
        return f"{amount}分钟前" if is_zh else f"{amount}分前" if is_ja else f"{amount} min ago"
    if seconds < 86400:
        amount = max(1, seconds // 3600)
        return f"{amount}小时前" if is_zh else f"{amount}時間前" if is_ja else f"{amount} hr ago"
    amount = max(1, seconds // 86400)
    return f"{amount}天前" if is_zh else f"{amount}日前" if is_ja else f"{amount} days ago"


def _absolute_time(value, *, is_zh: bool, is_ja: bool = False) -> str:
    utc = value.astimezone(UTC)
    if is_zh or is_ja:
        return f"{utc.year}年{utc.month}月{utc.day}日 {utc:%H:%M} UTC"
    month = (
        "Jan",
        "Feb",
        "Mar",
        "Apr",
        "May",
        "Jun",
        "Jul",
        "Aug",
        "Sep",
        "Oct",
        "Nov",
        "Dec",
    )[utc.month - 1]
    return f"{month} {utc.day}, {utc.year}, {utc:%H:%M} UTC"


def _item_state_label(
    state: str, *, freshness: dict[str, Any], is_zh: bool, is_ja: bool = False
) -> str:
    relative = str(freshness.get("relative") or "")
    if state == "stale":
        return f"过期 · {relative}" if is_zh else f"期限切れ · {relative}" if is_ja else f"Stale · {relative}"
    labels = {
        "available": ("可用", "Available"),
        "unavailable": ("暂不可用", "Unavailable"),
        "no_content": ("无内容", "No content"),
        "observed_count": ("已采集数量", "Observed count"),
        "data_quality_unavailable": ("数据不完整", "Data unavailable"),
    }
    if is_ja:
        return {
            "available": "利用可能",
            "unavailable": "利用不可",
            "no_content": "投稿なし",
            "observed_count": "収集件数",
            "data_quality_unavailable": "データ不足",
        }[state]
    zh, en = labels[state]
    return zh if is_zh else en


def _v3_state_label(state: str, *, is_zh: bool, is_ja: bool = False) -> str:
    labels = {
        "available": ("可用", "Available"),
        "stale": ("过期", "Stale"),
        "unavailable": ("暂不可用", "Unavailable"),
        "no_content": ("无内容", "No content"),
        "observed_count": ("已采集数量", "Observed count"),
        "data_quality_unavailable": ("数据不完整", "Data unavailable"),
        "mixed": ("混合状态", "Mixed"),
    }
    if is_ja:
        return {
            "available": "利用可能",
            "stale": "期限切れ",
            "unavailable": "利用不可",
            "no_content": "投稿なし",
            "observed_count": "収集件数",
            "data_quality_unavailable": "データ不足",
            "mixed": "混在",
        }[state]
    zh, en = labels[state]
    return zh if is_zh else en


def _selection_projection(
    *,
    explicit: bool,
    requested_count: int,
    returned_count: int,
    is_zh: bool,
    is_ja: bool = False,
) -> dict[str, Any]:
    truncated = explicit and requested_count > returned_count
    summary = ""
    if truncated:
        summary = (
            f"已选择{requested_count}个，显示{returned_count}个"
            if is_zh
            else f"{requested_count}件中{returned_count}件を表示"
            if is_ja
            else f"{returned_count} of {requested_count} selected"
        )
    return {
        "mode": "explicit" if explicit else "all",
        "requested_count": requested_count,
        "returned_count": returned_count,
        "truncated": truncated,
        "summary": summary,
    }


def _non_narrative_sort_key(outcome: BrandTrendNarrative | None) -> int:
    if outcome is None:
        return 1
    return (
        0
        if outcome.status
        in {
            BrandTrendNarrative.Status.APPROVED,
            BrandTrendNarrative.Status.HELD,
        }
        else 1
    )


def _normalize_selected_brands(
    value: Sequence[str] | None,
) -> list[str] | None:
    if value is None:
        return None
    return _unique_strings(value)


def _unique_strings(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple, set)):
        return []
    return list(
        dict.fromkeys(
            str(item).strip()
            for item in value
            if item not in (None, "") and str(item).strip()
        )
    )


def _freshness_key(row: TrendNarrative) -> tuple[Any, Any, int]:
    return (
        row.latest_checked_as_of or row.facts_as_of,
        row.latest_checked_at or row.generated_at or row.created_at,
        int(row.pk),
    )


def _no_story_projection(
    base: dict[str, Any],
    *,
    no_story: TrendNarrative,
    is_zh: bool,
    window_days: int,
    config: HeadlineNarrativeConfig,
    now,
) -> dict[str, Any]:
    state, checked_at = trend_narrative_state(
        no_story,
        window_days=window_days,
        config=config,
        now=now,
    )
    body = _localized(
        "No clear conversation story emerged in this window.",
        is_zh=is_zh,
    )
    return {
        **base,
        "state": state,
        "state_label": _state_label(state, is_zh=is_zh),
        "body": body,
        "body_remainder": body,
        "checked_at": _iso(checked_at),
        "facts_as_of": _iso(no_story.facts_as_of),
        "coverage_state": no_story.coverage_state or "unknown",
    }


def trend_narrative_state(
    current: TrendNarrative | None,
    *,
    window_days: int,
    config: HeadlineNarrativeConfig,
    now,
) -> tuple[str, Any]:
    """Return the shared public/operator state and its freshness timestamp."""
    checked_at = (
        current.latest_checked_at or current.generated_at
        if current is not None
        else None
    )
    if not config.serving_active:
        return "disabled", checked_at
    if current is None:
        return "unavailable", None
    stale = checked_at is None or now >= checked_at + timedelta(
        minutes=config.stale_minutes[window_days]
    )
    return ("stale" if stale else "available"), checked_at


@lru_cache(maxsize=1)
def _load_config() -> HeadlineNarrativeConfig:
    return load_config(Path("config.yaml")).headline_narrative


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


def _fallback_body(*, is_zh: bool, disabled: bool, is_ja: bool = False) -> str:
    if disabled:
        return (
            "趋势摘要暂不可用。"
            if is_zh
            else "トレンド分析は現在利用できません。"
            if is_ja
            else "Trend summary is unavailable."
        )
    return (
        "该时段的趋势摘要正在准备中。"
        if is_zh
        else "この期間のトレンド分析を準備しています。"
        if is_ja
        else "Trend summary is warming up for this window."
    )


def _coverage_context(current: TrendNarrative, *, is_zh: bool) -> str:
    coverage = selected_coverage(current.generation_facts)
    raw_earliest = coverage.get("earliest_at")
    try:
        earliest = datetime.fromisoformat(str(raw_earliest))
        date = earliest.date().isoformat()
    except (TypeError, ValueError):
        date = "the available-data start" if not is_zh else "可用数据起点"
    return (
        f"Based on available data since {date}."
        if not is_zh
        else f"以上摘要基于自 {date} 起的可用数据。"
    )


def _state_label(state: str, *, is_zh: bool, is_ja: bool = False) -> str:
    labels = {
        "available": "Available",
        "stale": "Stale",
        "unavailable": "Warming up",
        "disabled": "Disabled",
    }
    if is_ja:
        return {
            "available": "利用可能",
            "stale": "期限切れ",
            "unavailable": "準備中",
            "disabled": "無効",
        }[state]
    return _localized(labels[state], is_zh=is_zh)


def _localized(message: str, *, is_zh: bool) -> str:
    with override("zh-hans" if is_zh else "en"):
        return gettext(message)


def _subject_projection(
    current: TrendNarrative,
    *,
    is_zh: bool,
) -> list[dict[str, Any]]:
    subjects = list(current.subjects.all())
    if not subjects:
        legacy = [
            (
                current.primary_brand_id,
                current.primary_brand_key,
                current.primary_brand_name_en,
                current.primary_brand_name_zh_hans,
            ),
            (
                current.secondary_brand_id,
                current.secondary_brand_key,
                current.secondary_brand_name_en,
                current.secondary_brand_name_zh_hans,
            ),
        ]
        return [
            {
                "position": position,
                "support_type": "measured_candidate",
                "entity_type": "brand",
                "identity_type": "brand",
                "key": key,
                "display_name": name_zh_cn if is_zh else name_en,
                "url": (
                    reverse("brand_home", args=[key]) if brand_id is not None else None
                ),
            }
            for position, (brand_id, key, name_en, name_zh_cn) in enumerate(legacy)
            if key and name_en and name_zh_cn
        ]
    return [
        {
            "position": subject.position,
            "support_type": subject.support_type,
            "entity_type": subject.entity_type,
            "identity_type": subject.identity_type,
            "key": (subject.canonical_key_snapshot or subject.observed_name),
            "display_name": _localized_subject_label(
                subject, "zh-Hans" if is_zh else "en"
            ),
            "url": (
                reverse("brand_home", args=[subject.canonical_key_snapshot])
                if subject.brand_id is not None
                else None
            ),
        }
        for subject in subjects
    ]


def _localized_subject_label(subject: TrendNarrativeSubject, locale: str) -> str:
    rows = getattr(subject, "_prefetched_objects_cache", {}).get("localized_labels")
    if rows is None:
        rows = subject.localized_labels.all()
    labels = {row.locale_id: row.label_snapshot for row in rows}
    return labels.get(locale) or labels.get("en") or ""


def _body_parts(body: str, primary_name: str) -> tuple[str, str]:
    """Split around the first subject occurrence so its link stays in place."""
    if not primary_name:
        return "", body
    for match in re.finditer(re.escape(primary_name), body, flags=re.IGNORECASE):
        preceding = body[match.start() - 1 : match.start()]
        following = body[match.end() : match.end() + 1]
        if (preceding and preceding.isalnum()) or (following and following.isalnum()):
            continue
        return body[: match.start()], body[match.end() :]
    return "", body


def _public_observations(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()][
        :2
    ]
