"""Equivalence regression tests proving batched _timeline_page matches _timeline_page_full_scan."""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, timedelta

import pytest
from django.utils import timezone

from core.event_dossiers import add_claim, attach_source, create_dossier, identity_key
from core.models import Brand, EventDossier, Post, Product
from core.product_release_dossiers import persist_classified_release_findings
from core.pulse_readers import _timeline_page, _timeline_page_full_scan

pytestmark = [pytest.mark.django_db, pytest.mark.requires_postgres]


def _make_product_identified_undated_dossier(idx: int, *, created_at: datetime, novelty: str = "new_release"):
    brand, _ = Brand.objects.get_or_create(nickname="equiv-brand", defaults={"display_name": "EquivBrand"})
    prod = Product.objects.create(display_name=f"EquivModel {idx}", brand=brand)
    post = Post.objects.create(
        tweet_id=f"99002{idx:04d}",
        text=f"Launching EquivModel {idx}",
        created_at=created_at,
    )
    # Post.fetched_at has auto_now_add=True; set explicit fixture timestamp via UPDATE.
    Post.objects.filter(pk=post.pk).update(fetched_at=created_at)
    post.refresh_from_db()
    fkey = hashlib.sha256(f"equiv-fkey-{idx}".encode()).hexdigest()
    rev = hashlib.sha256(f"equiv-rev-{idx}".encode()).hexdigest()
    fp = hashlib.sha256(f"equiv-fp-{idx}".encode()).hexdigest()
    res = persist_classified_release_findings(
        source={"kind": "post", "id": post.pk},
        revision_id=rev,
        content_fingerprint=fp,
        extraction_version="equiv-v1",
        findings=[
            {
                "finding_key": fkey,
                "observed_name": prod.display_name,
                "version": None,
                "variant": None,
                "category": "model-llm",
                "novelty": novelty,
                "brand_id": brand.pk,
                "brand_candidate_id": None,
                "candidate_repo_id": None,
                "assertions": [
                    {
                        "claim_kind": "announcement",
                        "assertion_text": f"Launching {prod.display_name}",
                        "source_excerpt": f"Launching {prod.display_name}",
                        "source_locator": None,
                        "access_channel": None,
                        "effective_precision": "unknown",
                        "event_timezone": None,
                        "effective_at": None,
                        "effective_date": None,
                        "effective_year": None,
                        "effective_month": None,
                        "not_before": None,
                        "not_after": None,
                    }
                ],
            }
        ],
    )["findings"][0]
    src_id = res["source_id"]
    archive_id = res["archive_id"]
    ver_hash = hashlib.sha256(f"ver-{idx}".encode()).hexdigest()
    add_claim(
        src_id,
        claim_kind="release_context",
        scope_key=f"pulse-self-identity-v1:{fkey}",
        assertion_text="Smart-Matcher identified product",
        source_excerpt=f"Launching {prod.display_name}",
        extraction_version="pulse-product-identity-v1",
        source_archive_id=archive_id,
        reported_product_id=prod.pk,
        reported_brand_id=brand.pk,
    )
    add_claim(
        src_id,
        claim_kind="release_context",
        scope_key=f"pulse-event-member-v1:{fkey}:{ver_hash}",
        assertion_text="Exact P2 member",
        source_excerpt=f"Launching {prod.display_name}",
        extraction_version="pulse-event-identity-v1",
        source_archive_id=archive_id,
        reported_product_id=prod.pk,
    )
    return EventDossier.objects.get(pk=res["dossier_id"])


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
    """Verify 100% row-for-row identity between upper-bound batching (batch_size=2) and full scan
    across dated Tier 1, undated product-identified Tier 1, and Tier 0 pending dossiers."""
    base = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    # Mix of dated Tier 1 dossiers, undated product-identified Tier 1 dossiers, Tier 0 pending dossiers, and novelties
    _make_dated_dossier(1, effective_day=date(2026, 12, 10), created_at=base - timedelta(hours=1), novelty="new_release")
    _make_dated_dossier(2, effective_day=date(2026, 12, 10), created_at=base - timedelta(hours=2), novelty="availability_update")
    _make_dated_dossier(3, effective_day=date(2026, 12, 9), created_at=base - timedelta(hours=3), novelty="new_release")
    _make_dated_dossier(4, effective_day=date(2026, 12, 8), created_at=base - timedelta(hours=4), novelty="availability_update")
    _make_dated_dossier(5, effective_day=date(2026, 12, 7), created_at=base - timedelta(hours=5), novelty="new_release")
    # Undated product-identified launches discovered Dec 11 (must sort ABOVE Dec 10 dated!) and Dec 9 12:00 (between Dec 10 and Dec 9 00:00)
    newest_undated = _make_product_identified_undated_dossier(10, created_at=datetime(2026, 12, 11, 3, 0, tzinfo=UTC), novelty="new_release")
    mid_undated = _make_product_identified_undated_dossier(11, created_at=datetime(2026, 12, 9, 12, 0, tzinfo=UTC), novelty="availability_update")
    # Tier 0 pending dossiers without date or product identity (must sort after all Tier 1 rows)
    _make_dated_dossier(6, effective_day=None, created_at=base - timedelta(hours=1), novelty="new_release")
    _make_dated_dossier(7, effective_day=None, created_at=base - timedelta(hours=2), novelty="availability_update")
    _make_dated_dossier(8, effective_day=None, created_at=base - timedelta(hours=3), novelty=None)

    ceiling = timezone.now() + timedelta(minutes=5)

    for feed_kind in ("all", "new", "update"):
        # Walk every page of size 3 until exhausted, asserting exact equality with full scan
        after = None
        dated_flag = None
        pages_checked = 0
        seen_all = []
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
            seen_all.extend(row[0] for row in batched)
            pages_checked += 1
            if len(full) < 3:
                break
            last = full[-1]
            after = (last[3], last[0])
            dated_flag = bool(last[5])
        assert len(seen_all) == len(set(seen_all)), f"Duplicate rows paginated for feed_kind={feed_kind}"
        if feed_kind == "all":
            assert seen_all[0] == newest_undated.pk
            assert mid_undated.pk in seen_all[:5]
