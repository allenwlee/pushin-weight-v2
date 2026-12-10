"""Add bounded dirty_post_ids tracking to home.brand_time_counts.v1 and raise tracker cap to 4096."""

from __future__ import annotations

from importlib import import_module
from typing import ClassVar

from django.db import migrations

_CAP = 4096
_OLD_CAP = 512

_PREVIOUS_HOME_FUNCTIONS = import_module(
    "core.migrations.0240_materialization_refresh_tracking"
)._TRACKING_FUNCTIONS

_FORWARD_HELPERS = f"""
CREATE OR REPLACE FUNCTION each_dirty_append(ids text[], item text) RETURNS text[]
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $fn$
    SELECT CASE WHEN ids IS NULL OR item IS NULL THEN ids
        WHEN octet_length(item) > 256 THEN NULL
        WHEN item COLLATE "C" = ANY(ids COLLATE "C") THEN ids
        WHEN cardinality(ids) >= {_CAP} THEN NULL
        ELSE array_append(ids, item) END
$fn$;

CREATE OR REPLACE FUNCTION each_dirty_append_many(ids text[], items text[]) RETURNS text[]
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $fn$
    SELECT CASE
        WHEN ids IS NULL THEN NULL
        WHEN items IS NULL OR cardinality(items) = 0 THEN ids
        WHEN EXISTS (
            SELECT 1 FROM unnest(items) AS item
            WHERE item IS NULL OR octet_length(item) > 256
        ) THEN NULL
        ELSE (
            WITH merged AS (
                SELECT DISTINCT item COLLATE "C" AS item
                FROM unnest(ids || items) AS item
            )
            SELECT CASE
                WHEN count(*) > {_CAP} THEN NULL
                ELSE array_agg(item ORDER BY item COLLATE "C")
            END
            FROM merged
        )
    END
$fn$;

CREATE OR REPLACE FUNCTION each_dirty_ids_valid(ids text[]) RETURNS boolean
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $fn$
    SELECT cardinality(ids) <= {_CAP} AND coalesce(array_ndims(ids), 1) = 1
        AND NOT EXISTS (SELECT 1 FROM unnest(ids) item
                        WHERE item IS NULL OR octet_length(item) > 256)
$fn$;

CREATE OR REPLACE FUNCTION home_counts_dirty_post_ids_v1() RETURNS boolean
LANGUAGE sql IMMUTABLE AS 'SELECT TRUE';
"""

_REVERSE_HELPERS = f"""
DROP FUNCTION IF EXISTS home_counts_dirty_post_ids_v1();
DROP FUNCTION IF EXISTS each_dirty_append_many(text[], text[]);
CREATE OR REPLACE FUNCTION each_dirty_append(ids text[], item text) RETURNS text[]
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $fn$
    SELECT CASE WHEN ids IS NULL OR item IS NULL THEN ids
        WHEN octet_length(item) > 256 THEN NULL
        WHEN item COLLATE "C" = ANY(ids COLLATE "C") THEN ids
        WHEN cardinality(ids) >= {_OLD_CAP} THEN NULL
        ELSE array_append(ids, item) END
$fn$;
CREATE OR REPLACE FUNCTION each_dirty_ids_valid(ids text[]) RETURNS boolean
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $fn$
    SELECT cardinality(ids) <= {_OLD_CAP} AND coalesce(array_ndims(ids), 1) = 1
        AND NOT EXISTS (SELECT 1 FROM unnest(ids) item
                        WHERE item IS NULL OR octet_length(item) > 256)
$fn$;
"""

_FORWARD_HOME_FUNCTIONS = """
CREATE OR REPLACE FUNCTION home_counts_invalidate() RETURNS trigger LANGUAGE plpgsql AS $fn$
DECLARE
    projection text;
    changed text;
    changed_since timestamptz;
    missing_parent boolean := FALSE;
    hist_ids text[];
    history_cutoff timestamptz := date_trunc('day', transaction_timestamp(), 'UTC');
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        UPDATE materialization_state SET source_generation = source_generation + 1,
            dirty_since = '0001-01-01 00:00:00+00'::timestamptz,
            refresh_dirty_since = CASE WHEN refresh_generation IS NOT NULL
                THEN '0001-01-01 00:00:00+00'::timestamptz ELSE refresh_dirty_since END,
            dirty_post_ids = NULL,
            refresh_dirty_post_ids = CASE WHEN refresh_generation IS NOT NULL
                THEN NULL ELSE refresh_dirty_post_ids END
            WHERE dataset_key = 'home.brand_time_counts.v1';
        RETURN NULL;
    END IF;
    IF TG_TABLE_NAME = 'posts' THEN
        projection := 'tweet_id, created_at';
    ELSIF TG_TABLE_NAME = 'posts_brands' THEN
        projection := 'post_id, brand_id';
    ELSE
        projection := 'post_id';
    END IF;
    IF TG_OP = 'INSERT' THEN
        changed := 'SELECT ' || projection || ' FROM new_rows';
    ELSIF TG_OP = 'DELETE' THEN
        changed := 'SELECT ' || projection || ' FROM old_rows';
    ELSE
        changed := '(SELECT ' || projection || ' FROM old_rows EXCEPT SELECT ' || projection || ' FROM new_rows)'
                || ' UNION ALL (SELECT ' || projection || ' FROM new_rows EXCEPT SELECT ' || projection || ' FROM old_rows)';
    END IF;
    IF TG_TABLE_NAME = 'posts' THEN
        EXECUTE 'SELECT min(c.created_at) FROM (' || changed || ') c'
        INTO changed_since;
        IF changed_since IS NOT NULL THEN
            UPDATE materialization_state SET source_generation = source_generation + 1,
                dirty_since = least(dirty_since, changed_since),
                refresh_dirty_since = CASE WHEN refresh_generation IS NOT NULL
                    THEN least(refresh_dirty_since, changed_since) ELSE refresh_dirty_since END,
                dirty_post_ids = CASE WHEN changed_since < history_cutoff THEN NULL ELSE dirty_post_ids END,
                refresh_dirty_post_ids = CASE WHEN refresh_generation IS NULL THEN refresh_dirty_post_ids
                    WHEN changed_since < history_cutoff THEN NULL ELSE refresh_dirty_post_ids END
                WHERE dataset_key = 'home.brand_time_counts.v1';
        END IF;
    ELSE
        -- Parent deletion cascades can hide its timestamp; invalidate safely.
        EXECUTE 'SELECT min(CASE WHEN p.tweet_id IS NULL THEN ''0001-01-01 00:00:00+00''::timestamptz ELSE p.created_at END), '
                || 'COALESCE(bool_or(p.tweet_id IS NULL), FALSE), '
                || 'array_agg(DISTINCT (c.post_id::text COLLATE "C")) '
                || 'FILTER (WHERE p.tweet_id IS NOT NULL AND p.created_at < $1) '
                || 'FROM (' || changed || ') c LEFT JOIN posts p ON p.tweet_id = c.post_id'
        INTO changed_since, missing_parent, hist_ids
        USING history_cutoff;
        IF changed_since IS NOT NULL THEN
            UPDATE materialization_state SET source_generation = source_generation + 1,
                dirty_since = least(dirty_since, changed_since),
                refresh_dirty_since = CASE WHEN refresh_generation IS NOT NULL
                    THEN least(refresh_dirty_since, changed_since) ELSE refresh_dirty_since END,
                dirty_post_ids = CASE
                    WHEN missing_parent THEN NULL
                    WHEN hist_ids IS NOT NULL THEN each_dirty_append_many(dirty_post_ids, hist_ids)
                    ELSE dirty_post_ids END,
                refresh_dirty_post_ids = CASE
                    WHEN refresh_generation IS NULL THEN refresh_dirty_post_ids
                    WHEN missing_parent THEN NULL
                    WHEN hist_ids IS NOT NULL THEN each_dirty_append_many(refresh_dirty_post_ids, hist_ids)
                    ELSE refresh_dirty_post_ids END
                WHERE dataset_key = 'home.brand_time_counts.v1';
        END IF;
    END IF;
    RETURN NULL;
END
$fn$;

CREATE OR REPLACE FUNCTION home_counts_brand_identity() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
    IF EXISTS (
        SELECT 1 FROM old_rows o JOIN new_rows n ON o.nickname = n.nickname
        WHERE o.nickname COLLATE "C" IS DISTINCT FROM n.nickname COLLATE "C"
    ) THEN
        UPDATE materialization_state SET source_generation = source_generation + 1,
            dirty_since = '0001-01-01 00:00:00+00'::timestamptz,
            refresh_dirty_since = CASE WHEN refresh_generation IS NOT NULL
                THEN '0001-01-01 00:00:00+00'::timestamptz ELSE refresh_dirty_since END,
            dirty_post_ids = NULL,
            refresh_dirty_post_ids = CASE WHEN refresh_generation IS NOT NULL
                THEN NULL ELSE refresh_dirty_post_ids END
            WHERE dataset_key = 'home.brand_time_counts.v1';
    END IF;
    RETURN NULL;
END
$fn$;

CREATE OR REPLACE FUNCTION home_counts_post_update() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    changed_since timestamptz;
    history_cutoff timestamptz := date_trunc('day', transaction_timestamp(), 'UTC');
BEGIN
    changed_since := least(OLD.created_at, NEW.created_at);
    IF changed_since IS NOT NULL THEN
        UPDATE materialization_state SET source_generation = source_generation + 1,
            dirty_since = least(dirty_since, changed_since),
            refresh_dirty_since = CASE WHEN refresh_generation IS NOT NULL
                THEN least(refresh_dirty_since, changed_since) ELSE refresh_dirty_since END,
            dirty_post_ids = CASE WHEN changed_since < history_cutoff THEN NULL ELSE dirty_post_ids END,
            refresh_dirty_post_ids = CASE WHEN refresh_generation IS NULL THEN refresh_dirty_post_ids
                WHEN changed_since < history_cutoff THEN NULL ELSE refresh_dirty_post_ids END
            WHERE dataset_key = 'home.brand_time_counts.v1';
    END IF;
    RETURN NULL;
END $$;
"""

_REVERSE_GUARD = """
SET LOCAL lock_timeout = '2s';
UPDATE materialization_state
SET dirty_post_ids = NULL
WHERE dirty_post_ids IS NOT NULL AND cardinality(dirty_post_ids) > 512;
UPDATE materialization_state
SET refresh_dirty_post_ids = NULL
WHERE refresh_dirty_post_ids IS NOT NULL AND cardinality(refresh_dirty_post_ids) > 512;
"""


class Migration(migrations.Migration):
    dependencies: ClassVar[list] = [("core", "0255_pulse_detection_stabilization_indexes")]
    operations: ClassVar[list] = [
        migrations.RunSQL("SET LOCAL lock_timeout = '2s'", reverse_sql=_REVERSE_GUARD),
        migrations.RunSQL(_FORWARD_HELPERS, reverse_sql=_REVERSE_HELPERS),
        migrations.RunSQL(_FORWARD_HOME_FUNCTIONS, reverse_sql=_PREVIOUS_HOME_FUNCTIONS),
    ]
