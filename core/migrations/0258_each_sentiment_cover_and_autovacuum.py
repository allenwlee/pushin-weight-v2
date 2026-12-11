"""Add online covering index on each_brand_post_facts for sentiment and tune autovacuum."""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import ClassVar

from django.db import OperationalError, migrations

INDEX_LOCK = 8_675_313
BUILD_TIMEOUT = "15min"
# Do not set a short lock_timeout across CREATE/DROP INDEX CONCURRENTLY
# Phases 2/3, where PostgreSQL waits on VirtualXactLock for pre-existing
# transactions; BUILD_TIMEOUT bounds the overall operation while
# ShareUpdateExclusiveLock never blocks concurrent DML reads/writes.
LOCK_TIMEOUT = "0"
LOCK_RETRY_ATTEMPTS = 5
LOCK_RETRY_SLEEP_SECONDS = 2.0

COVER_TABLE = "each_brand_post_facts"
COVER_INDEX = "each_brand_post_facts_sentiment_cover"
COVER_CLAUSE = (
    "(brand_id, created_at) "
    "INCLUDE ("
    "post_id, "
    "state_present, "
    "state_brand_id, "
    "state_contract_version, "
    "state_taxonomy_version, "
    "state_outcome, "
    "state_sentiment, "
    "legacy_sentiment_brand_ids, "
    "legacy_sentiment_values"
    ")"
)


def _is_lock_not_available(exc: BaseException) -> bool:
    cause = getattr(exc, "__cause__", None)
    return getattr(cause, "sqlstate", None) == "55P03" or "55P03" in str(exc)


def _acquire_advisory_lock(cursor, lock_id: int, *, wait_seconds: float = 30.0) -> None:
    deadline = time.monotonic() + wait_seconds
    while True:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [lock_id])
        if cursor.fetchone()[0]:
            return
        if time.monotonic() >= deadline:
            raise OperationalError(f"Could not acquire concurrent index advisory lock {lock_id}")
        time.sleep(0.5)


@contextmanager
def online_index_session(db):
    if db.in_atomic_block:
        raise RuntimeError("Concurrent index migration must run outside a transaction")
    with db.cursor() as cursor:
        _acquire_advisory_lock(cursor, INDEX_LOCK)
        previous = None
        try:
            cursor.execute(
                "SELECT current_setting('statement_timeout'), current_setting('lock_timeout')"
            )
            previous = cursor.fetchone()
            cursor.execute(
                "SELECT set_config('statement_timeout', %s, false), "
                "set_config('lock_timeout', %s, false)",
                [BUILD_TIMEOUT, LOCK_TIMEOUT],
            )
            cursor.execute(
                "SELECT n.nspname FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE c.oid = 'posts'::regclass"
            )
            yield cursor, cursor.fetchone()[0]
        finally:
            try:
                if previous is not None:
                    cursor.execute(
                        "SELECT set_config('statement_timeout', %s, false), "
                        "set_config('lock_timeout', %s, false)",
                        list(previous),
                    )
            finally:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [INDEX_LOCK])


def _relation_exists(cursor, *, schema: str, name: str) -> bool:
    cursor.execute(
        """
        SELECT EXISTS(
            SELECT 1
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s AND c.relname = %s
        )
        """,
        [schema, name],
    )
    return bool(cursor.fetchone()[0])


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


def _create_covering_index(db, cursor, *, schema: str) -> None:
    if not _relation_exists(cursor, schema=schema, name=COVER_TABLE):
        return
    qualified_index = f"{db.ops.quote_name(schema)}.{db.ops.quote_name(COVER_INDEX)}"
    qualified_table = f"{db.ops.quote_name(schema)}.{db.ops.quote_name(COVER_TABLE)}"
    for attempt in range(1, LOCK_RETRY_ATTEMPTS + 1):
        status = _index_status(cursor, schema=schema, table=COVER_TABLE, name=COVER_INDEX)
        if status is not None:
            if status["valid"] and status["ready"] and status["live"]:
                return
            if _is_index_build_active(cursor, status["oid"]):
                raise RuntimeError(f"Refusing to repair {COVER_INDEX}: index build is still active")
            try:
                cursor.execute(f"DROP INDEX CONCURRENTLY {qualified_index}")
            except OperationalError as exc:
                if not _is_lock_not_available(exc) or attempt >= LOCK_RETRY_ATTEMPTS:
                    raise
                time.sleep(LOCK_RETRY_SLEEP_SECONDS)
                continue
        try:
            cursor.execute(
                f"CREATE INDEX CONCURRENTLY {db.ops.quote_name(COVER_INDEX)} "
                f"ON {qualified_table} {COVER_CLAUSE}"
            )
            break
        except OperationalError as exc:
            if not _is_lock_not_available(exc) or attempt >= LOCK_RETRY_ATTEMPTS:
                raise
            time.sleep(LOCK_RETRY_SLEEP_SECONDS)
    built = _index_status(cursor, schema=schema, table=COVER_TABLE, name=COVER_INDEX)
    if not built or not (built["valid"] and built["ready"] and built["live"]):
        raise RuntimeError(f"{COVER_INDEX} did not finish building cleanly ({built!r})")


def _set_autovacuum(db, cursor, *, schema: str) -> None:
    posts_table = f"{db.ops.quote_name(schema)}.{db.ops.quote_name('posts')}"
    cursor.execute(
        f"ALTER TABLE {posts_table} SET ("
        "autovacuum_vacuum_scale_factor = 0.01, "
        "autovacuum_vacuum_threshold = 2000, "
        "autovacuum_analyze_scale_factor = 0.01"
        ")"
    )
    if _relation_exists(cursor, schema=schema, name=COVER_TABLE):
        mv_table = f"{db.ops.quote_name(schema)}.{db.ops.quote_name(COVER_TABLE)}"
        cursor.execute(
            f"ALTER MATERIALIZED VIEW {mv_table} SET ("
            "autovacuum_vacuum_scale_factor = 0.02, "
            "autovacuum_analyze_scale_factor = 0.02"
            ")"
        )


def apply_forward(apps, schema_editor) -> None:
    db = schema_editor.connection
    with online_index_session(db) as (cursor, schema):
        _create_covering_index(db, cursor, schema=schema)
        _set_autovacuum(db, cursor, schema=schema)


def apply_reverse(apps, schema_editor) -> None:
    db = schema_editor.connection
    with online_index_session(db) as (cursor, schema):
        posts_table = f"{db.ops.quote_name(schema)}.{db.ops.quote_name('posts')}"
        cursor.execute(
            f"ALTER TABLE {posts_table} RESET ("
            "autovacuum_vacuum_scale_factor, "
            "autovacuum_vacuum_threshold, "
            "autovacuum_analyze_scale_factor"
            ")"
        )
        if _relation_exists(cursor, schema=schema, name=COVER_TABLE):
            mv_table = f"{db.ops.quote_name(schema)}.{db.ops.quote_name(COVER_TABLE)}"
            cursor.execute(
                f"ALTER MATERIALIZED VIEW {mv_table} RESET ("
                "autovacuum_vacuum_scale_factor, "
                "autovacuum_analyze_scale_factor"
                ")"
            )
            status = _index_status(cursor, schema=schema, table=COVER_TABLE, name=COVER_INDEX)
            if status is not None:
                if _is_index_build_active(cursor, status["oid"]):
                    raise RuntimeError(f"Refusing to drop actively building index {COVER_INDEX}")
                qualified_index = f"{db.ops.quote_name(schema)}.{db.ops.quote_name(COVER_INDEX)}"
                for attempt in range(1, LOCK_RETRY_ATTEMPTS + 1):
                    try:
                        cursor.execute(f"DROP INDEX CONCURRENTLY {qualified_index}")
                        break
                    except OperationalError as exc:
                        if not _is_lock_not_available(exc) or attempt >= LOCK_RETRY_ATTEMPTS:
                            raise
                        time.sleep(LOCK_RETRY_SLEEP_SECONDS)


class Migration(migrations.Migration):
    atomic = False
    dependencies: ClassVar[list] = [("core", "0257_official_company_observation_indexes")]
    operations: ClassVar[list] = [
        migrations.RunPython(apply_forward, apply_reverse),
    ]
