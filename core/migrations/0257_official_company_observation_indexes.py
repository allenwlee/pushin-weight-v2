"""Add online concurrent composite indexes for official-company observation keyset scans."""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import ClassVar

from django.db import OperationalError, migrations, models

INDEX_LOCK = 8_675_312
BUILD_TIMEOUT = "15min"
# Do not set a short lock_timeout across CREATE/DROP INDEX CONCURRENTLY
# Phases 2/3, where PostgreSQL waits on VirtualXactLock for pre-existing
# transactions; BUILD_TIMEOUT bounds the overall operation while
# ShareUpdateExclusiveLock never blocks concurrent DML reads/writes.
LOCK_TIMEOUT = "0"
LOCK_RETRY_ATTEMPTS = 5
LOCK_RETRY_SLEEP_SECONDS = 2.0

INDEX_SPECS: tuple[tuple[str, str, str], ...] = (
    (
        "account_profile_snapshots",
        "idx_profile_snap_obs_id",
        "(last_observed_at, id)",
    ),
    (
        "posts",
        "idx_posts_fetched_at_tweet_id",
        "(fetched_at, tweet_id)",
    ),
    (
        "accounts",
        "idx_accounts_src_last_seen_key",
        "(data_source_id, last_seen_at, account_key)",
    ),
)

STATE_INDEX_OPERATIONS = [
    migrations.AddIndex(
        model_name="accountprofilesnapshot",
        index=models.Index(
            fields=["last_observed_at", "id"],
            name="idx_profile_snap_obs_id",
        ),
    ),
    migrations.AddIndex(
        model_name="post",
        index=models.Index(
            fields=["fetched_at", "tweet_id"],
            name="idx_posts_fetched_at_tweet_id",
        ),
    ),
    migrations.AddIndex(
        model_name="account",
        index=models.Index(
            fields=["data_source", "last_seen_at", "account_key"],
            name="idx_accounts_src_last_seen_key",
        ),
    ),
]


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
                "WHERE c.oid = 'account_profile_snapshots'::regclass"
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
    dependencies: ClassVar[list] = [("core", "0256_home_counts_dirty_ids_and_cap")]
    operations: ClassVar[list] = [
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunPython(create_indexes, drop_indexes)],
            state_operations=STATE_INDEX_OPERATIONS,
        ),
    ]
