"""Online concurrent partial indexes for Pulse timeline, SmartMatcher, and AA reads.

Follows AGENTS.md / M16 online DDL rules:
- atomic = False (required for CREATE/DROP INDEX CONCURRENTLY)
- Advisory lock 8_675_319 guards against overlapping migration runs
- LOCK_TIMEOUT = '0' and BUILD_TIMEOUT = '15min' match 0255/0258 conventions
- Zero new tables, zero new columns, zero schema locks blocking reads/writes
"""

from __future__ import annotations

from django.db import migrations

ADVISORY_LOCK_KEY = 8_675_319
BUILD_TIMEOUT = "15min"

INDEX_SPECS = (
    (
        "idx_edc_pulse_identity_rec_src",
        """
        CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_edc_pulse_identity_rec_src
        ON event_dossier_claims (recorded_at, event_dossier_source_id)
        WHERE extraction_version = 'pulse-event-identity-v1'
        """,
    ),
    (
        "idx_edc_dated_claims_rec_src",
        """
        CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_edc_dated_claims_rec_src
        ON event_dossier_claims (recorded_at, event_dossier_source_id)
        WHERE effective_precision IN ('day', 'datetime')
          AND NOT starts_with(scope_key, 'pulse-finding-v1:')
          AND NOT starts_with(scope_key, 'pulse-assertion-v1:')
        """,
    ),
    (
        "idx_edc_pulse_novelty_src_rec",
        """
        CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_edc_pulse_novelty_src_rec
        ON event_dossier_claims (event_dossier_source_id, recorded_at DESC, id DESC)
        WHERE starts_with(scope_key, 'pulse-novelty-v1:')
        """,
    ),
    (
        "idx_ed_unmerged_created_id_desc",
        """
        CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_ed_unmerged_created_id_desc
        ON event_dossiers (created_at DESC, id DESC)
        WHERE merged_into_id IS NULL
        """,
    ),
    (
        "idx_ed_unmerged_first_seen_at",
        """
        CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_ed_unmerged_first_seen_at
        ON event_dossiers (first_seen_at DESC)
        WHERE merged_into_id IS NULL
        """,
    ),
    (
        "idx_obs_product_observed_at",
        """
        CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_obs_product_observed_at
        ON collection_observations (product_id, observed_at DESC)
        WHERE product_id IS NOT NULL
        """,
    ),
)


def apply_forward(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [ADVISORY_LOCK_KEY])
        if not cursor.fetchone()[0]:
            raise RuntimeError("Could not acquire advisory lock for migration 0259.")
        try:
            cursor.execute("SET lock_timeout = '0'")
            cursor.execute(f"SET statement_timeout = '{BUILD_TIMEOUT}'")
            for _, sql in INDEX_SPECS:
                cursor.execute(sql)
        finally:
            cursor.execute("RESET statement_timeout")
            cursor.execute("RESET lock_timeout")
            cursor.execute("SELECT pg_advisory_unlock(%s)", [ADVISORY_LOCK_KEY])


def apply_reverse(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [ADVISORY_LOCK_KEY])
        if not cursor.fetchone()[0]:
            raise RuntimeError("Could not acquire advisory lock for reverse migration 0259.")
        try:
            cursor.execute("SET lock_timeout = '0'")
            cursor.execute(f"SET statement_timeout = '{BUILD_TIMEOUT}'")
            for name, _ in reversed(INDEX_SPECS):
                cursor.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        finally:
            cursor.execute("RESET statement_timeout")
            cursor.execute("RESET lock_timeout")
            cursor.execute("SELECT pg_advisory_unlock(%s)", [ADVISORY_LOCK_KEY])


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("core", "0258_each_sentiment_cover_and_autovacuum"),
    ]

    operations = [
        migrations.RunPython(apply_forward, apply_reverse),
    ]
