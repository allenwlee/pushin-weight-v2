from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connections, transaction

from tests.test_pulse_product_handoff_replay import (
    catalog as handoff_catalog,  # noqa: F401 (pytest fixture)
)


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
def test_repo_writer_retries_only_the_same_offering_while_announcement_is_uncommitted():
    from core.product_identity_locks import ProductNameBusy, lock_hf_offering_name

    def try_writer(name):
        try:
            with transaction.atomic():
                lock_hf_offering_name(name)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            lock_hf_offering_name("ERNIE 5.5 Flash Preview")
            with pytest.raises(ProductNameBusy):
                pool.submit(try_writer, "ernie-5.5_FLASH-preview").result(timeout=5)
            pool.submit(try_writer, "ERNIE-5.5-Flash-Base").result(timeout=5)
            pool.submit(try_writer, "ERNIE-55-Flash-Preview").result(timeout=5)
        pool.submit(try_writer, "ernie-5.5_FLASH-preview").result(timeout=5)


@pytest.mark.requires_postgres
@pytest.mark.django_db
def test_offering_lookup_preserves_the_full_version_and_variant():
    from django.db import connection

    from core.product_identity_locks import hf_offering_name_pattern

    with connection.cursor() as cursor:
        pattern = hf_offering_name_pattern("Qwen 2.5 (Preview)+")
        for value, expected in (
            ("QWEN_2.5-(Preview)+", True),
            ("Qwen-2x5-(Preview)+", False),
            ("Qwen-2.5-(Preview)+-Base", False),
            ("Qwen-2.5-(Preview)", False),
        ):
            cursor.execute("SELECT %s::text ~* %s", [value, pattern])
            assert cursor.fetchone()[0] is expected


@pytest.mark.requires_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("handoff_catalog")
def test_busy_catalog_writer_leaves_publication_due_for_next_drain():
    from core import models
    from core.product_identity_locks import lock_hf_offering_name
    from core.product_release_detection_queue import drain_posts, enqueue_posts
    from tests.test_pulse_product_handoff_replay import ANNOUNCEMENT, DATA, publish

    post = publish(DATA["sources"][ANNOUNCEMENT])
    enqueue_posts([post.pk])

    def drain():
        try:
            return drain_posts(post_ids=[post.pk], classified_only=True)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
        lock_hf_offering_name("ERNIE-5.5-Flash-Preview")
        result = pool.submit(drain).result(timeout=10)
    assert result["busy"] == 1 and result["failed"] == 0
    state = models.ProductReleaseDetectionState.objects.get(post=post)
    assert state.attempts == 0 and state.retry_at is None
    result = drain_posts(post_ids=[post.pk], classified_only=True)
    assert result["processed"] == 1 and result["failed"] == 0
