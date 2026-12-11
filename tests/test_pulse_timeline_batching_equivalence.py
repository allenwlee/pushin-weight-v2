"""Equivalence regression tests proving batched _timeline_page matches _timeline_page_full_scan."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from django.utils import timezone

from core.event_dossiers import add_claim, attach_source, create_dossier, identity_key
from core.models import EventDossier, Post
from core.pulse_readers import _timeline_page, _timeline_page_full_scan

pytestmark = [pytest.mark.django_db, pytest.mark.requires_postgres]


def _make_dated_dossier(idx: int, *, effective_day: date | None, created_at: datetime, novelty: str | None = None):
    post = Post.objects.create(
        tweet_id=f"99001{idx:04d}",
        text=f"Release announcement {idx}",
        created_at=created_at,
        fetched_at=created_at,
    )
    dossier = create_dossier(
        event_kind="product_release",
        identity_key=identity_key("test-batch-equiv", f"d-{idx}"),
        first_seen_at=created_at,
    )
    src = attach_source(dossier.pk, post_id=post.pk)
    if effective_day is not None:
        add_claim(
            src.pk,
            claim_kind="announcement",
            scope_key=f"legacy-report:{idx}",
            assertion_text=f"Model {idx} released",
            source_excerpt=f"Release announcement {idx}",
            extraction_version="legacy-v1",
            effective_precision="day",
            effective_date=effective_day,
        )
    if novelty is not None:
        add_claim(
            src.pk,
            claim_kind="release_context",
            scope_key=f"pulse-novelty-v1:{'a' * 64}",
            assertion_text=novelty,
            source_excerpt=f"Release announcement {idx}",
            extraction_version="pulse-novelty-v1",
        )
    return dossier


def test_batched_timeline_page_matches_full_scan_across_pages_and_filters():
    """Verify 100% row-for-row identity between upper-bound batching (batch_size=2) and full scan."""
    base = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    # Mix of dated dossiers (spanning multiple days + tie days), undated dossiers, and novelties
    _make_dated_dossier(1, effective_day=date(2026, 12, 10), created_at=base - timedelta(hours=1), novelty="new_release")
    _make_dated_dossier(2, effective_day=date(2026, 12, 10), created_at=base - timedelta(hours=2), novelty="availability_update")
    _make_dated_dossier(3, effective_day=date(2026, 12, 9), created_at=base - timedelta(hours=3), novelty="new_release")
    _make_dated_dossier(4, effective_day=date(2026, 12, 8), created_at=base - timedelta(hours=4), novelty="availability_update")
    _make_dated_dossier(5, effective_day=date(2026, 12, 7), created_at=base - timedelta(hours=5), novelty="new_release")
    _make_dated_dossier(6, effective_day=None, created_at=base - timedelta(hours=1), novelty="new_release")
    _make_dated_dossier(7, effective_day=None, created_at=base - timedelta(hours=2), novelty="availability_update")
    _make_dated_dossier(8, effective_day=None, created_at=base - timedelta(hours=3), novelty=None)

    ceiling = timezone.now() + timedelta(minutes=5)

    for feed_kind in ("all", "new", "update"):
        # Walk every page of size 3 until exhausted, asserting exact equality with full scan
        after = None
        dated_flag = None
        pages_checked = 0
        while pages_checked < 10:
            full = _timeline_page_full_scan(
                ceiling=ceiling, after=after, limit=3, dated=dated_flag, feed_kind=feed_kind
            )
            batched = _timeline_page(
                ceiling=ceiling,
                after=after,
                limit=3,
                dated=dated_flag,
                feed_kind=feed_kind,
                batch_size=2,
            )
            assert batched == full, (
                f"Mismatch on feed_kind={feed_kind}, page={pages_checked}, "
                f"after={after}, dated={dated_flag}: batched={batched} != full={full}"
            )
            pages_checked += 1
            if len(full) < 3:
                break
            last = full[-1]
            after = (last[3], last[0])
            dated_flag = last[1] is not None
