"""Add online concurrent indexes for Pulse detection throughput, lookup views, and fair acquisition."""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import ClassVar

from django.db import OperationalError, migrations, models
from django.db.models.functions import MD5, Upper

INDEX_LOCK = 8_675_311
BUILD_TIMEOUT = "10min"
# Do not enforce a short lock_timeout across CREATE/DROP INDEX CONCURRENTLY Phases 2/3,
# where PostgreSQL waits on VirtualXactLock for pre-existing worker transactions; BUILD_TIMEOUT
# bounds the overall operation while ShareUpdateExclusiveLock never blocks DML reads/writes.
LOCK_TIMEOUT = "0"
LOCK_RETRY_ATTEMPTS = 5
LOCK_RETRY_SLEEP_SECONDS = 2.0

# 8 ORM-mirrored indexes + 3 raw expression indexes matching 0252 product_lookup_identifiers.
INDEX_SPECS: tuple[tuple[str, str, str], ...] = (
    (
        "products",
        "idx_products_norm_display_name",
        r"""((lower(regexp_replace(btrim(display_name::text COLLATE "default", E' \t\r\n\f\v\u00a0\u3000'), E'[[:space:]\u00a0\u3000_-]+', '-', 'g')) COLLATE "C")) WHERE (display_name IS NOT NULL AND btrim(display_name::text COLLATE "default", E' \t\r\n\f\v\u00a0\u3000') <> '')""",
    ),
    (
        "products",
        "idx_products_norm_repo_id",
        r"""((lower(btrim(repo_id::text COLLATE "default", E' \t\r\n\f\v\u00a0\u3000')) COLLATE "C")) WHERE (repo_id IS NOT NULL AND btrim(repo_id::text COLLATE "default", E' \t\r\n\f\v\u00a0\u3000') <> '')""",
    ),
    (
        "source_subject_mappings",
        "idx_ssm_catalog_norm_ident",
        r"""((lower(btrim(normalized_identifier::text COLLATE "default", E' \t\r\n\f\v\u00a0\u3000')) COLLATE "C")) WHERE (purpose = 'catalog')""",
    ),
    (
        "event_dossier_claims",
        "idx_ed_claim_pulse_name_hash",
        """(md5(upper(assertion_text)), id) WHERE (scope_key LIKE 'pulse-finding-v1:%' OR scope_key LIKE 'pulse-name-v1:%')""",
    ),
    (
        "event_dossier_claims",
        "idx_ed_claim_rel_offering_hash",
        """(md5(upper(related_offering_name))) WHERE (reported_relationship_type_id IS NOT NULL)""",
    ),
    (
        "event_dossier_claims",
        "idx_ed_claim_preview_scope",
        """(scope_key) WHERE (extraction_version = 'pulse-publisher-preview-v1')""",
    ),
    (
        "event_dossier_claims",
        "idx_ed_claim_finding_brand_rec",
        """(reported_brand_id, recorded_at, id) INCLUDE (event_dossier_source_id) WHERE (scope_key LIKE 'pulse-finding-v1:%')""",
    ),
    (
        "collection_scope_runs",
        "idx_rel_integration_due",
        """(retry_at, run_id, id) WHERE (scope_kind = 'release_integration' AND outcome = 'pending')""",
    ),
    (
        "collection_scope_runs",
        "idx_rel_numeric_proj_due",
        """(run_id, id) WHERE (scope_kind = 'numeric_projection' AND outcome = 'pending')""",
    ),
    (
        "collection_jobs",
        "idx_rel_acq_ready_uncaptured",
        """(created_at, id) WHERE (operation = 'release_acquisition' AND mode = 'manual' AND state = 'ready' AND last_success_id IS NULL)""",
    ),
    (
        "product_release_detection_states",
        "idx_rel_detect_active_due",
        """(requested_at, post_id) INCLUDE (retry_at) WHERE ((completed_at IS NULL OR completed_at < requested_at) AND attempts < 3)""",
    ),
)

STATE_INDEX_OPERATIONS = [
    migrations.AddIndex(
        model_name="eventdossierclaim",
        index=models.Index(
            MD5(Upper("assertion_text")),
            models.F("id"),
            condition=(
                models.Q(scope_key__startswith="pulse-finding-v1:")
                | models.Q(scope_key__startswith="pulse-name-v1:")
            ),
            name="idx_ed_claim_pulse_name_hash",
        ),
    ),
    migrations.AddIndex(
        model_name="eventdossierclaim",
        index=models.Index(
            MD5(Upper("related_offering_name")),
            condition=models.Q(reported_relationship_type__isnull=False),
            name="idx_ed_claim_rel_offering_hash",
        ),
    ),
    migrations.AddIndex(
        model_name="eventdossierclaim",
        index=models.Index(
            fields=["scope_key"],
            condition=models.Q(extraction_version="pulse-publisher-preview-v1"),
            name="idx_ed_claim_preview_scope",
        ),
    ),
    migrations.AddIndex(
        model_name="eventdossierclaim",
        index=models.Index(
            fields=["reported_brand", "recorded_at", "id"],
            include=["event_dossier_source"],
            condition=models.Q(scope_key__startswith="pulse-finding-v1:"),
            name="idx_ed_claim_finding_brand_rec",
        ),
    ),
    migrations.AddIndex(
        model_name="collectionscoperun",
        index=models.Index(
            fields=["retry_at", "run", "id"],
            name="idx_rel_integration_due",
            condition=models.Q(scope_kind="release_integration", outcome="pending"),
        ),
    ),
    migrations.AddIndex(
        model_name="collectionscoperun",
        index=models.Index(
            fields=["run", "id"],
            name="idx_rel_numeric_proj_due",
            condition=models.Q(scope_kind="numeric_projection", outcome="pending"),
        ),
    ),
    migrations.AddIndex(
        model_name="collectionjob",
        index=models.Index(
            fields=["created_at", "id"],
            name="idx_rel_acq_ready_uncaptured",
            condition=models.Q(
                operation="release_acquisition",
                mode="manual",
                state="ready",
                last_success__isnull=True,
            ),
        ),
    ),
    migrations.AddIndex(
        model_name="productreleasedetectionstate",
        index=models.Index(
            fields=["requested_at", "post"],
            include=["retry_at"],
            name="idx_rel_detect_active_due",
            condition=(
                (models.Q(completed_at__isnull=True) | models.Q(completed_at__lt=models.F("requested_at")))
                & models.Q(attempts__lt=3)
            ),
        ),
    ),
]


def _is_lock_not_available(exc: Exception) -> bool:
    current: BaseException | None = exc
    while current is not None:
        if getattr(current, "pgcode", None) == "55P03" or getattr(current, "sqlstate", None) == "55P03":
            return True
        current = current.__cause__ or current.__context__
    return "lock timeout" in str(exc).lower()


def _execute_with_lock_retry(cursor, sql: str) -> None:
    for attempt in range(1, LOCK_RETRY_ATTEMPTS + 1):
        try:
            cursor.execute(sql)
            return
        except OperationalError as exc:
            if not _is_lock_not_available(exc) or attempt >= LOCK_RETRY_ATTEMPTS:
                raise
            time.sleep(LOCK_RETRY_SLEEP_SECONDS)


@contextmanager
def online_index_session(db):
    """Run concurrent DDL in autocommit with non-blocking advisory lock and restored timeouts."""
    if db.in_atomic_block or not db.get_autocommit():
        raise RuntimeError("Pulse stabilization concurrent indexes require an autocommit connection")
    with db.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [INDEX_LOCK])
        if not cursor.fetchone()[0]:
            raise RuntimeError(
                "Pulse stabilization concurrent index operation is already running; retry after it finishes"
            )
        previous = None
        try:
            cursor.execute("SHOW statement_timeout")
            statement = cursor.fetchone()[0]
            cursor.execute("SHOW lock_timeout")
            lock = cursor.fetchone()[0]
            previous = (statement, lock)
            cursor.execute(
                "SELECT set_config('statement_timeout', %s, false), set_config('lock_timeout', %s, false)",
                [BUILD_TIMEOUT, LOCK_TIMEOUT],
            )
            cursor.execute(
                "SELECT n.nspname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE c.oid = 'event_dossier_claims'::regclass"
            )
            yield cursor, cursor.fetchone()[0]
        finally:
            try:
                if previous is not None:
                    cursor.execute(
                        "SELECT set_config('statement_timeout', %s, false), set_config('lock_timeout', %s, false)",
                        list(previous),
                    )
            finally:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [INDEX_LOCK])


def _index_status(cursor, *, schema: str, table: str, name: str) -> dict | None:
    cursor.execute(
        """
        SELECT c.oid, c.relkind, t.relname, i.indisvalid, i.indisready, i.indislive
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_index i ON i.indexrelid = c.oid
        LEFT JOIN pg_class t ON t.oid = i.indrelid
        WHERE n.nspname = %s AND c.relname = %s
        """,
        [schema, name],
    )
    row = cursor.fetchone()
    if row is None:
        return None
    status = {
        "oid": row[0],
        "kind": row[1],
        "table": row[2],
        "valid": bool(row[3]),
        "ready": bool(row[4]),
        "live": bool(row[5]),
    }
    if status["kind"] != "i" or status["table"] != table:
        raise RuntimeError(
            f"Refusing to modify existing {schema}.{name}: expected index on {table}, "
            f"found kind={status['kind']!r} table={status['table']!r}"
        )
    return status


def _is_index_build_active(cursor, oid: int) -> bool:
    cursor.execute(
        "SELECT EXISTS(SELECT 1 FROM pg_stat_progress_create_index WHERE index_relid = %s)",
        [oid],
    )
    return bool(cursor.fetchone()[0])


def _create_one_index(db, cursor, *, schema: str, table: str, name: str, clause: str) -> None:
    qualified_index = f"{db.ops.quote_name(schema)}.{db.ops.quote_name(name)}"
    qualified_table = f"{db.ops.quote_name(schema)}.{db.ops.quote_name(table)}"
    for attempt in range(1, LOCK_RETRY_ATTEMPTS + 1):
        status = _index_status(cursor, schema=schema, table=table, name=name)
        if status is not None:
            if status["valid"] and status["ready"] and status["live"]:
                return
            if _is_index_build_active(cursor, status["oid"]):
                raise RuntimeError(f"Refusing to repair {name}: index build is still active")
            try:
                cursor.execute(f"DROP INDEX CONCURRENTLY {qualified_index}")
            except OperationalError as exc:
                if not _is_lock_not_available(exc) or attempt >= LOCK_RETRY_ATTEMPTS:
                    raise
                time.sleep(LOCK_RETRY_SLEEP_SECONDS)
                continue
        try:
            cursor.execute(
                f"CREATE INDEX CONCURRENTLY {db.ops.quote_name(name)} ON {qualified_table} {clause}"
            )
            break
        except OperationalError as exc:
            if not _is_lock_not_available(exc) or attempt >= LOCK_RETRY_ATTEMPTS:
                raise
            # Phase 1 may have already committed an INVALID index; loop re-checks _index_status
            # and cleans up any invalid residue before retrying CREATE INDEX CONCURRENTLY.
            time.sleep(LOCK_RETRY_SLEEP_SECONDS)
    built = _index_status(cursor, schema=schema, table=table, name=name)
    if not built or not (built["valid"] and built["ready"] and built["live"]):
        raise RuntimeError(f"{name} did not finish building cleanly ({built!r})")


def create_indexes(apps, schema_editor) -> None:
    db = schema_editor.connection
    with online_index_session(db) as (cursor, schema):
        for table, name, clause in INDEX_SPECS:
            _create_one_index(db, cursor, schema=schema, table=table, name=name, clause=clause)


def drop_indexes(apps, schema_editor) -> None:
    db = schema_editor.connection
    with online_index_session(db) as (cursor, schema):
        for table, name, _clause in reversed(INDEX_SPECS):
            status = _index_status(cursor, schema=schema, table=table, name=name)
            if status is None:
                continue
            if _is_index_build_active(cursor, status["oid"]):
                raise RuntimeError(f"Refusing to drop actively building index {name}")
            qualified_index = f"{db.ops.quote_name(schema)}.{db.ops.quote_name(name)}"
            _execute_with_lock_retry(cursor, f"DROP INDEX CONCURRENTLY {qualified_index}")


class Migration(migrations.Migration):
    atomic = False
    dependencies: ClassVar[list] = [("core", "0254_clamp_legacy_product_alias_pockets")]
    operations: ClassVar[list] = [
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunPython(create_indexes, drop_indexes)],
            state_operations=STATE_INDEX_OPERATIONS,
        ),
    ]
