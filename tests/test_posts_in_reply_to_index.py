"""Regression tests for the concurrent partial index on posts.in_reply_to_id."""

from datetime import timedelta

import pytest
from django.db import connection, transaction
from django.utils import timezone

from core import models
from core.product_release_detection_queue import drain_posts, enqueue_posts

pytestmark = pytest.mark.django_db


def test_posts_in_reply_to_partial_index_is_valid_and_used_by_dependent_query():
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT i.indisvalid, i.indisready
            FROM pg_index i
            JOIN pg_class c ON c.oid = i.indexrelid
            WHERE c.relname = %s
            """,
            ["idx_posts_in_reply_to_id"],
        )
        row = cursor.fetchone()
    assert row == (True, True), f"Expected valid ready idx_posts_in_reply_to_id, got {row!r}"

    models.Post.objects.bulk_create([
        models.Post(
            tweet_id=f"idx-parent-{i:04d}",
            text=f"Post {i}",
            in_reply_to_id=f"idx-root-{i % 50:04d}" if i % 3 == 0 else None,
        )
        for i in range(300)
    ])
    models.TargetedExtractionState.objects.bulk_create([
        models.TargetedExtractionState(
            post_id=f"idx-parent-{i:04d}",
            role="model_release_extraction",
            prompt_version="model-release-extraction-v2",
            status="succeeded",
        )
        for i in range(150)
    ])
    now = timezone.now()
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE posts")
        cursor.execute("ANALYZE targeted_extraction_states")

    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL enable_seqscan = off")
        dependent_query = (
            models.TargetedExtractionState.objects.filter(
                post__in_reply_to_id="2130202563173900385",
                role="model_release_extraction",
                prompt_version="model-release-extraction-v2",
                status="succeeded",
                updated_at__lte=now,
            )
            .select_for_update(skip_locked=True)
            .order_by("post_id")[:50]
        )
        plan = dependent_query.explain()
        assert "idx_posts_in_reply_to_id" in plan, f"dependent_query plan missed index:\n{plan}"

        reply_lookup_plan = models.Post.objects.filter(
            in_reply_to_id="2130202563173900385"
        ).explain()
        assert "idx_posts_in_reply_to_id" in reply_lookup_plan, (
            f"reply lookup plan missed index:\n{reply_lookup_plan}"
        )


def test_drain_posts_wakes_stale_reply_dependent_end_to_end():
    parent = models.Post.objects.create(
        tweet_id="reply-idx-parent-1",
        text="We released Model-X weights today.",
    )
    models.PostEnrichmentState.objects.create(post=parent)
    reply = models.Post.objects.create(
        tweet_id="reply-idx-child-1",
        text="Link to weights below.",
        in_reply_to_id=parent.pk,
    )
    models.PostEnrichmentState.objects.create(post=reply)
    stale_at = timezone.now() - timedelta(minutes=10)
    dep = models.TargetedExtractionState.objects.create(
        post=reply,
        role="model_release_extraction",
        prompt_version="model-release-extraction-v2",
        status="succeeded",
    )
    models.TargetedExtractionState.objects.filter(pk=dep.pk).update(updated_at=stale_at)

    enqueue_posts([parent.pk])
    parent_state = models.ProductReleaseDetectionState.objects.get(post=parent)
    summary = drain_posts(post_ids=[parent.pk], classified_only=True)

    dep.refresh_from_db()
    assert summary["failed"] == 0
    assert dep.updated_at > parent_state.requested_at
    assert models.ProductReleaseDetectionState.objects.filter(post=reply).exists()
