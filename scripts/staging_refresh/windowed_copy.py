"""Read-only exported-snapshot windowed streaming copy for staging refresh."""

from __future__ import annotations

import sys
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from psycopg import sql

from .collection_storage import OWNED_TABLES as COLLECTION_OWNED_TABLES
from .policy import PostWindowPolicy, RefreshPolicy

STREAM_STATEMENT_TIMEOUT_MS = 1_800_000

# All 25 post-windowed tables and how each relates to retained_posts(tweet_id).
_DIRECT_POST_ID_TABLES = frozenset(
    {
        "account_query_memberships",
        "post_subject_attributions",
        "post_synthesis_artifacts",
        "post_translation_artifacts",
        "posts_brands",
        "posts_brands_audience_topics",
        "posts_brands_classification_judgments",
        "posts_brands_classification_states",
        "posts_brands_discourse",
        "posts_brands_geopolitical_modes",
        "posts_brands_mentions",
        "posts_brands_product_labels",
        "posts_brands_products",
        "posts_brands_signals",
        "posts_unsanctioned_flags",
        "post_unsanctioned_flag_assignments",
        "posts_untracked_brand_promotions",
        "rare_type_category_assignments",
        "targeted_extraction_states",
    }
)
_DIRECT_TWEET_ID_TABLES = frozenset({"account_post_appearances"})
_TRANSITIVE_POST_PARENT = {
    "post_translation_texts": ("post_translation_artifacts", "artifact_id", "id", "post_id"),
    "post_synthesis_texts": ("post_synthesis_artifacts", "artifact_id", "id", "post_id"),
    "targeted_extraction_attempts": ("targeted_extraction_states", "state_id", "id", "post_id"),
}

# Known archive FK columns on streamed metric-only collection tables.
_STREAMED_ARCHIVE_FK_SOURCES: tuple[tuple[str, str, str], ...] = (
    ("collection_runs", "legacy_archive_id", "run"),
    ("collection_runs", "payload_archive_id", "run"),
    ("collection_runs", "source_metadata_archive_id", "run"),
    ("collection_scope_runs", "legacy_archive_id", "scope"),
    ("collection_observations", "legacy_archive_id", "observation"),
    ("collection_requests", "archive_id", "request"),
)


def _uuid_array_sql(run_ids: Sequence[str]) -> sql.Composable:
    """Render validated UUID strings as a safe SQL uuid[] expression for COPY."""
    if not run_ids:
        return sql.SQL("ARRAY[]::uuid[]")
    normalized = sorted({str(uuid.UUID(str(value))) for value in run_ids})
    return sql.SQL("string_to_array({}, ',')::uuid[]").format(
        sql.Literal(",".join(normalized))
    )


def _table_columns_map(cursor: Any) -> dict[str, list[str]]:
    """Return ordered non-generated column names for every table in public."""
    cursor.execute(
        "SELECT table_name, column_name "
        "FROM information_schema.columns "
        "WHERE table_schema = 'public' AND is_generated = 'NEVER' "
        "ORDER BY table_name, ordinal_position"
    )
    result: dict[str, list[str]] = {}
    for table_name, column_name in cursor.fetchall():
        result.setdefault(str(table_name), []).append(str(column_name))
    return result


def _run_purpose_sql(columns_by_table: Mapping[str, Sequence[str]]) -> str:
    cols = set(columns_by_table.get("collection_runs", ()))
    job_purpose = "(SELECT j.purpose FROM collection_jobs j WHERE j.id = r.job_id)"
    if "purpose" in cols:
        return f"COALESCE({job_purpose}, r.purpose)" if "job_id" in cols else "r.purpose"
    return job_purpose


def _text_array_sql(values: Sequence[str]) -> sql.Composable:
    if not values:
        return sql.SQL("ARRAY[]::text[]")
    return sql.SQL("ARRAY[{}]::text[]").format(
        sql.SQL(", ").join(sql.Literal(v) for v in values)
    )


def compute_pinned_observation_post_ids(
    cursor: Any,
    policy: RefreshPolicy,
    *,
    kept_run_ids: Sequence[str],
    source_tables: frozenset[str],
    columns_by_table: Mapping[str, Sequence[str]],
) -> tuple[str, ...]:
    """Compute distinct post IDs pinned by kept collection_observations once via index scan."""
    if (
        policy.post_window is None
        or policy.collection_subset is None
        or not kept_run_ids
        or "collection_observations" not in source_tables
    ):
        return ()
    cols = policy.post_window.pinned_post_fk_sources.get("collection_observations", ())
    table_cols = set(columns_by_table.get("collection_observations", ()))
    found: set[str] = set()
    kept_list = list(kept_run_ids)
    for col in cols:
        if col not in table_cols:
            continue
        cursor.execute(
            sql.SQL(
                "SELECT DISTINCT {col}::text FROM collection_observations "
                "WHERE run_id = ANY(%s::uuid[]) AND {col} IS NOT NULL"
            ).format(col=sql.Identifier(col)),
            [kept_list],
        )
        found.update(str(row[0]) for row in cursor.fetchall())
    return tuple(sorted(found))


def compute_extra_retained_post_ids(
    cursor: Any,
    policy: RefreshPolicy,
    *,
    cutoff: datetime,
    kept_run_ids: Sequence[str],
    source_tables: frozenset[str],
    columns_by_table: Mapping[str, Sequence[str]],
    pinned_obs_post_ids: Sequence[str] | None = None,
) -> tuple[str, ...]:
    """Compute the small set of retained tweet_ids outside the cutoff window (pinned + quoted parents)."""
    if policy.post_window is None or "posts" not in source_tables:
        return ()
    post_window = policy.post_window
    ts_col = sql.Identifier(post_window.timestamp_column)
    cutoff_lit = sql.SQL("{}::timestamptz").format(sql.Literal(cutoff.isoformat()))
    collection_subset_active = policy.collection_subset is not None

    pinned_raw: set[str] = set()
    obs_added = False
    for table, columns in sorted(post_window.pinned_post_fk_sources.items()):
        if table not in source_tables:
            continue
        table_cols = set(columns_by_table.get(table, ()))
        for col in columns:
            if col not in table_cols:
                continue
            if table == "collection_observations" and collection_subset_active:
                if pinned_obs_post_ids is not None:
                    if not obs_added:
                        pinned_raw.update(pinned_obs_post_ids)
                        obs_added = True
                elif kept_run_ids:
                    cursor.execute(
                        sql.SQL(
                            "SELECT DISTINCT {col}::text FROM collection_observations "
                            "WHERE run_id = ANY(%s::uuid[]) AND {col} IS NOT NULL"
                        ).format(col=sql.Identifier(col)),
                        [list(kept_run_ids)],
                    )
                    pinned_raw.update(str(row[0]) for row in cursor.fetchall())
            else:
                cursor.execute(
                    sql.SQL(
                        "SELECT DISTINCT {col}::text FROM {tbl} WHERE {col} IS NOT NULL"
                    ).format(col=sql.Identifier(col), tbl=sql.Identifier(table))
                )
                pinned_raw.update(str(row[0]) for row in cursor.fetchall())

    candidate_extra: set[str] = set()
    if pinned_raw:
        cursor.execute(
            sql.SQL(
                "SELECT tweet_id::text FROM posts "
                "WHERE tweet_id = ANY(%s::text[]) "
                "AND ({ts} IS NULL OR {ts} < {cutoff})"
            ).format(ts=ts_col, cutoff=cutoff_lit),
            [sorted(pinned_raw)],
        )
        candidate_extra.update(str(row[0]) for row in cursor.fetchall())

    if post_window.include_quoted_parents:
        # Quoted parents of in-window posts whose parent lies outside the cutoff window.
        cursor.execute(
            sql.SQL(
                "WITH w_quoted AS ("
                "SELECT DISTINCT quoted_status_id AS tweet_id FROM posts "
                "WHERE {ts} >= {cutoff} AND quoted_status_id IS NOT NULL"
                ") "
                "SELECT p.tweet_id::text FROM posts p "
                "JOIN w_quoted wq ON wq.tweet_id = p.tweet_id "
                "WHERE p.{ts} IS NULL OR p.{ts} < {cutoff}"
            ).format(ts=ts_col, cutoff=cutoff_lit)
        )
        candidate_extra.update(str(row[0]) for row in cursor.fetchall())

        if pinned_raw:
            cursor.execute(
                sql.SQL(
                    "SELECT DISTINCT q.tweet_id::text "
                    "FROM posts p "
                    "JOIN posts q ON q.tweet_id = p.quoted_status_id "
                    "WHERE p.tweet_id = ANY(%s::text[]) "
                    "AND p.quoted_status_id IS NOT NULL "
                    "AND (q.{ts} IS NULL OR q.{ts} < {cutoff})"
                ).format(ts=ts_col, cutoff=cutoff_lit),
                [sorted(pinned_raw)],
            )
            candidate_extra.update(str(row[0]) for row in cursor.fetchall())

    return tuple(sorted(candidate_extra))


def build_retained_posts_cte(
    post_window: PostWindowPolicy,
    *,
    cutoff: datetime,
    kept_run_ids: Sequence[str],
    source_tables: frozenset[str],
    columns_by_table: Mapping[str, Sequence[str]],
    collection_subset_active: bool = True,
    pinned_obs_post_ids: Sequence[str] | None = None,
    extra_post_ids: Sequence[str] | None = None,
) -> sql.Composable:
    """Build a WITH CTE defining retained_posts(tweet_id) using safe SQL literals."""
    ts_col = sql.Identifier(post_window.timestamp_column)
    cutoff_lit = sql.SQL("{}::timestamptz").format(sql.Literal(cutoff.isoformat()))
    if extra_post_ids is not None:
        if extra_post_ids:
            return sql.SQL(
                "WITH retained_posts AS MATERIALIZED ("
                "SELECT tweet_id FROM posts WHERE {ts} >= {cutoff} "
                "UNION "
                "SELECT unnest({extra}) AS tweet_id"
                ")"
            ).format(ts=ts_col, cutoff=cutoff_lit, extra=_text_array_sql(extra_post_ids))
        return sql.SQL(
            "WITH retained_posts AS MATERIALIZED ("
            "SELECT tweet_id FROM posts WHERE {ts} >= {cutoff}"
            ")"
        ).format(ts=ts_col, cutoff=cutoff_lit)

    base_parts: list[sql.Composable] = [
        sql.SQL("SELECT tweet_id FROM posts WHERE {} >= {}").format(ts_col, cutoff_lit)
    ]
    run_ids_expr = _uuid_array_sql(kept_run_ids)

    obs_precomputed_added = False
    for table, columns in sorted(post_window.pinned_post_fk_sources.items()):
        if table not in source_tables:
            continue
        table_cols = set(columns_by_table.get(table, ()))
        for col in columns:
            if col not in table_cols:
                continue
            if table == "collection_observations" and collection_subset_active:
                if pinned_obs_post_ids is not None:
                    if pinned_obs_post_ids and not obs_precomputed_added:
                        base_parts.append(
                            sql.SQL("SELECT unnest({}) AS tweet_id").format(
                                _text_array_sql(pinned_obs_post_ids)
                            )
                        )
                        obs_precomputed_added = True
                elif kept_run_ids:
                    base_parts.append(
                        sql.SQL(
                            "SELECT o.{col} AS tweet_id FROM {tbl} o "
                            "JOIN (SELECT unnest({runs}) AS id) kr ON kr.id = o.run_id "
                            "WHERE o.{col} IS NOT NULL"
                        ).format(
                            col=sql.Identifier(col),
                            tbl=sql.Identifier(table),
                            runs=run_ids_expr,
                        )
                    )
            else:
                base_parts.append(
                    sql.SQL(
                        "SELECT {} AS tweet_id FROM {} WHERE {} IS NOT NULL"
                    ).format(
                        sql.Identifier(col),
                        sql.Identifier(table),
                        sql.Identifier(col),
                    )
                )

    base_union = sql.SQL(" UNION ").join(base_parts)
    if post_window.include_quoted_parents:
        return sql.SQL(
            "WITH base_posts AS MATERIALIZED ({base}), "
            "retained_posts AS MATERIALIZED ("
            "SELECT tweet_id FROM base_posts "
            "UNION "
            "SELECT p.quoted_status_id AS tweet_id "
            "FROM posts p JOIN base_posts b ON b.tweet_id = p.tweet_id "
            "WHERE p.quoted_status_id IS NOT NULL"
            ")"
        ).format(base=base_union)
    return sql.SQL(
        "WITH retained_posts AS MATERIALIZED ({base})"
    ).format(base=base_union)


def _expand_kept_run_ids(
    cursor: Any,
    seed_ids: set[str],
    *,
    source_tables: frozenset[str],
    columns_by_table: Mapping[str, Sequence[str]],
) -> set[str]:
    """Iteratively close kept collection_runs UUIDs over all collection FK edges."""
    kept = set(seed_ids)
    frontier = set(seed_ids)
    if not frontier or "collection_runs" not in source_tables:
        return kept

    run_cols = set(columns_by_table.get("collection_runs", ()))
    scope_cols = set(columns_by_table.get("collection_scope_runs", ()))
    obs_cols = set(columns_by_table.get("collection_observations", ()))
    inp_cols = set(columns_by_table.get("collection_observation_inputs", ()))
    gap_cols = set(columns_by_table.get("collection_metric_gaps", ()))
    snap_cols = set(columns_by_table.get("collection_resource_snapshots", ()))
    req_cols = set(columns_by_table.get("collection_requests", ()))
    has_scopes = "collection_scope_runs" in source_tables
    has_obs = "collection_observations" in source_tables
    has_attempts = "collection_attempts" in source_tables
    has_requests = "collection_requests" in source_tables and has_attempts

    while frontier:
        frontier_list = sorted(frontier)
        kept_list = sorted(kept)
        ctes: list[str] = [
            "frontier AS MATERIALIZED (SELECT unnest(%s::uuid[]) AS id)",
        ]
        cte_params: list[Any] = [frontier_list]
        if len(kept_list) != len(frontier_list):
            ctes.append("kept_runs AS MATERIALIZED (SELECT unnest(%s::uuid[]) AS id)")
            cte_params.append(kept_list)
        else:
            ctes.append("kept_runs AS (SELECT id FROM frontier)")
        parts: list[str] = []

        if has_scopes:
            s_cols = ["s.id"]
            for c in ("result_run_id", "parent_scope_id", "prerequisite_scope_id", "resource_observation_id"):
                if c in scope_cols:
                    s_cols.append(f"s.{c}")
            ctes.append(
                f"kept_scopes AS MATERIALIZED ("
                f"SELECT {', '.join(s_cols)} FROM collection_scope_runs s "
                f"JOIN frontier f ON f.id = s.run_id)"
            )

        if has_obs:
            o_cols = ["o.id"]
            for c in ("supersedes_observation_id", "scope_run_id", "request_id"):
                if c in obs_cols:
                    o_cols.append(f"o.{c}")
            ctes.append(
                f"kept_obs AS MATERIALIZED ("
                f"SELECT {', '.join(o_cols)} FROM collection_observations o "
                f"JOIN frontier f ON f.id = o.run_id)"
            )

        if has_requests:
            r_cols = ["req.id"]
            if "scope_run_id" in req_cols:
                r_cols.append("req.scope_run_id")
            ctes.append(
                f"kept_reqs AS MATERIALIZED ("
                f"SELECT {', '.join(r_cols)} FROM collection_requests req "
                f"JOIN collection_attempts a ON a.id = req.attempt_id "
                f"JOIN frontier f ON f.id = a.run_id)"
            )

        if "continuation_of_id" in run_cols:
            parts.append(
                "SELECT r.continuation_of_id AS referenced "
                "FROM collection_runs r "
                "JOIN frontier f ON f.id = r.id "
                "WHERE r.continuation_of_id IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM kept_runs kr WHERE kr.id = r.continuation_of_id)"
            )

        if has_scopes:
            if "result_run_id" in scope_cols:
                parts.append(
                    "SELECT s.result_run_id AS referenced "
                    "FROM kept_scopes s "
                    "WHERE s.result_run_id IS NOT NULL "
                    "AND NOT EXISTS (SELECT 1 FROM kept_runs kr WHERE kr.id = s.result_run_id)"
                )
            for c in ("parent_scope_id", "prerequisite_scope_id"):
                if c in scope_cols:
                    parts.append(
                        f"SELECT prior.run_id AS referenced "
                        f"FROM (SELECT DISTINCT {c} AS id FROM kept_scopes WHERE {c} IS NOT NULL) d "
                        f"JOIN collection_scope_runs prior ON prior.id = d.id "
                        f"WHERE NOT EXISTS (SELECT 1 FROM kept_runs kr WHERE kr.id = prior.run_id)"
                    )
            if "resource_observation_id" in scope_cols and has_obs:
                parts.append(
                    "SELECT prior.run_id AS referenced "
                    "FROM (SELECT DISTINCT resource_observation_id AS id FROM kept_scopes "
                    "WHERE resource_observation_id IS NOT NULL) d "
                    "JOIN collection_observations prior ON prior.id = d.id "
                    "WHERE NOT EXISTS (SELECT 1 FROM kept_runs kr WHERE kr.id = prior.run_id)"
                )

        if has_obs:
            if "supersedes_observation_id" in obs_cols:
                parts.append(
                    "SELECT prior.run_id AS referenced "
                    "FROM (SELECT DISTINCT supersedes_observation_id AS id FROM kept_obs "
                    "WHERE supersedes_observation_id IS NOT NULL) d "
                    "JOIN collection_observations prior ON prior.id = d.id "
                    "WHERE NOT EXISTS (SELECT 1 FROM kept_runs kr WHERE kr.id = prior.run_id)"
                )
            if "scope_run_id" in obs_cols and has_scopes:
                parts.append(
                    "SELECT s.run_id AS referenced "
                    "FROM (SELECT DISTINCT scope_run_id AS id FROM kept_obs "
                    "WHERE scope_run_id IS NOT NULL) d "
                    "JOIN collection_scope_runs s ON s.id = d.id "
                    "WHERE NOT EXISTS (SELECT 1 FROM kept_runs kr WHERE kr.id = s.run_id)"
                )
            if "request_id" in obs_cols and has_requests:
                parts.append(
                    "SELECT a.run_id AS referenced "
                    "FROM (SELECT DISTINCT request_id AS id FROM kept_obs "
                    "WHERE request_id IS NOT NULL) d "
                    "JOIN collection_requests req ON req.id = d.id "
                    "JOIN collection_attempts a ON a.id = req.attempt_id "
                    "WHERE NOT EXISTS (SELECT 1 FROM kept_runs kr WHERE kr.id = a.run_id)"
                )

        if "collection_observation_inputs" in source_tables and has_obs:
            if "input_observation_id" in inp_cols:
                parts.append(
                    "SELECT prior.run_id AS referenced "
                    "FROM (SELECT DISTINCT i.input_observation_id AS id "
                    "FROM collection_observation_inputs i "
                    "JOIN kept_obs o ON o.id = i.observation_id "
                    "WHERE i.input_observation_id IS NOT NULL) d "
                    "JOIN collection_observations prior ON prior.id = d.id "
                    "WHERE NOT EXISTS (SELECT 1 FROM kept_runs kr WHERE kr.id = prior.run_id)"
                )
            if "input_request_id" in inp_cols and has_requests:
                parts.append(
                    "SELECT a.run_id AS referenced "
                    "FROM (SELECT DISTINCT i.input_request_id AS id "
                    "FROM collection_observation_inputs i "
                    "JOIN kept_obs o ON o.id = i.observation_id "
                    "WHERE i.input_request_id IS NOT NULL) d "
                    "JOIN collection_requests req ON req.id = d.id "
                    "JOIN collection_attempts a ON a.id = req.attempt_id "
                    "WHERE NOT EXISTS (SELECT 1 FROM kept_runs kr WHERE kr.id = a.run_id)"
                )

        if (
            "collection_metric_gaps" in source_tables
            and has_obs
            and "evidence_request_id" in gap_cols
            and has_requests
        ):
            parts.append(
                "SELECT a.run_id AS referenced "
                "FROM (SELECT DISTINCT g.evidence_request_id AS id "
                "FROM collection_metric_gaps g "
                "JOIN kept_obs o ON o.id = g.observation_id "
                "WHERE g.evidence_request_id IS NOT NULL) d "
                "JOIN collection_requests req ON req.id = d.id "
                "JOIN collection_attempts a ON a.id = req.attempt_id "
                "WHERE NOT EXISTS (SELECT 1 FROM kept_runs kr WHERE kr.id = a.run_id)"
            )

        if (
            "collection_resource_snapshots" in source_tables
            and has_obs
            and "prior_snapshot_id" in snap_cols
        ):
            parts.append(
                "SELECT prior.run_id AS referenced "
                "FROM (SELECT DISTINCT rs.prior_snapshot_id AS id "
                "FROM collection_resource_snapshots rs "
                "JOIN kept_obs o ON o.id = rs.observation_id "
                "WHERE rs.prior_snapshot_id IS NOT NULL) d "
                "JOIN collection_observations prior ON prior.id = d.id "
                "WHERE NOT EXISTS (SELECT 1 FROM kept_runs kr WHERE kr.id = prior.run_id)"
            )

        if (
            "collection_scope_request_uses" in source_tables
            and has_scopes
            and has_requests
        ):
            parts.append(
                "SELECT a.run_id AS referenced "
                "FROM (SELECT DISTINCT u.request_id AS id "
                "FROM collection_scope_request_uses u "
                "JOIN kept_scopes s ON s.id = u.scope_run_id) d "
                "JOIN collection_requests req ON req.id = d.id "
                "JOIN collection_attempts a ON a.id = req.attempt_id "
                "WHERE NOT EXISTS (SELECT 1 FROM kept_runs kr WHERE kr.id = a.run_id)"
            )

        if has_requests and "scope_run_id" in req_cols and has_scopes:
            parts.append(
                "SELECT s.run_id AS referenced "
                "FROM (SELECT DISTINCT scope_run_id AS id FROM kept_reqs "
                "WHERE scope_run_id IS NOT NULL) d "
                "JOIN collection_scope_runs s ON s.id = d.id "
                "WHERE NOT EXISTS (SELECT 1 FROM kept_runs kr WHERE kr.id = s.run_id)"
            )

        if not parts:
            break

        with_clause = f"WITH {', '.join(ctes)} "
        query = (
            with_clause
            + "SELECT DISTINCT referenced::text FROM ("
            + " UNION ".join(parts)
            + ") refs WHERE referenced IS NOT NULL"
        )
        cursor.execute(query, cte_params)
        discovered = {str(row[0]) for row in cursor.fetchall()}
        if not discovered:
            break
        kept.update(discovered)
        frontier = discovered

    return kept


def compute_kept_run_ids(
    cursor: Any,
    policy: RefreshPolicy,
    *,
    cutoff: datetime | None,
    source_tables: frozenset[str],
    columns_by_table: Mapping[str, Sequence[str]],
) -> tuple[str, ...]:
    """Compute the full FK-closed set of collection_runs UUIDs to stream (read-only)."""
    if "collection_runs" not in source_tables:
        return ()

    cursor.execute("SET LOCAL work_mem = '64MB'")

    purpose_expr = _run_purpose_sql(columns_by_table)
    cursor.execute(
        f"SELECT r.id::text FROM collection_runs r WHERE {purpose_expr} = 'metric'"
    )
    kept = {str(row[0]) for row in cursor.fetchall()}

    if "collection_observations" in source_tables:
        if "collection_job_targets" in source_tables:
            cursor.execute(
                "SELECT DISTINCT o.run_id::text "
                "FROM collection_observations o "
                "JOIN collection_job_targets t ON t.evidence_observation_id = o.id"
            )
            kept.update(str(row[0]) for row in cursor.fetchall())
        if "collection_corrections" in source_tables:
            cursor.execute(
                "SELECT DISTINCT o.run_id::text "
                "FROM collection_observations o "
                "JOIN collection_corrections c ON c.observation_id = o.id"
            )
            kept.update(str(row[0]) for row in cursor.fetchall())

        # Dynamically include every copied, non-owned, non-windowed external table
        # that holds an FK to collection_runs or collection_observations.
        windowed = policy.post_window.windowed_tables if policy.post_window else frozenset()
        skip_tables = set(COLLECTION_OWNED_TABLES) | set(windowed) | set(policy.relations.excluded_tables)
        cursor.execute(
            """
            SELECT t.relname, a.attname, d.relname
            FROM pg_constraint c
            JOIN pg_class t ON t.oid = c.conrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            JOIN pg_class d ON d.oid = c.confrelid
            JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = c.conkey[1]
            WHERE c.contype = 'f' AND n.nspname = 'public' AND cardinality(c.conkey) = 1
              AND d.relname IN ('collection_runs', 'collection_observations')
              AND NOT (t.relname = ANY(%s))
            """,
            [sorted(skip_tables)],
        )
        for table, column, destination in cursor.fetchall():
            table_name = str(table)
            if table_name not in source_tables:
                continue
            if destination == "collection_runs":
                cursor.execute(
                    sql.SQL(
                        "SELECT DISTINCT {}::text FROM {} WHERE {} IS NOT NULL"
                    ).format(
                        sql.Identifier(str(column)),
                        sql.Identifier(table_name),
                        sql.Identifier(str(column)),
                    )
                )
            else:
                cursor.execute(
                    sql.SQL(
                        "SELECT DISTINCT o.run_id::text "
                        "FROM collection_observations o "
                        "JOIN {} t ON t.{} = o.id"
                    ).format(
                        sql.Identifier(table_name),
                        sql.Identifier(str(column)),
                    )
                )
            kept.update(str(row[0]) for row in cursor.fetchall())

    kept = _expand_kept_run_ids(
        cursor,
        kept,
        source_tables=source_tables,
        columns_by_table=columns_by_table,
    )

    # Close mutual references with account_query_memberships for retained posts.
    if (
        policy.post_window is not None
        and cutoff is not None
        and "account_query_memberships" in source_tables
        and "collection_observations" in source_tables
    ):
        cursor.execute("SELECT EXISTS (SELECT 1 FROM account_query_memberships)")
        has_aqm = bool(cursor.fetchone()[0])
        while has_aqm:
            pinned_obs = compute_pinned_observation_post_ids(
                cursor,
                policy,
                kept_run_ids=sorted(kept),
                source_tables=source_tables,
                columns_by_table=columns_by_table,
            )
            cte = build_retained_posts_cte(
                policy.post_window,
                cutoff=cutoff,
                kept_run_ids=sorted(kept),
                source_tables=source_tables,
                columns_by_table=columns_by_table,
                collection_subset_active=policy.collection_subset is not None,
                pinned_obs_post_ids=pinned_obs,
            )
            query = sql.SQL(
                "{cte} "
                "SELECT DISTINCT o.run_id::text "
                "FROM account_query_memberships m "
                "JOIN retained_posts rp ON rp.tweet_id = m.post_id "
                "JOIN collection_observations o ON o.id = m.observation_id "
                "WHERE NOT (o.run_id = ANY({kept_runs}))"
            ).format(cte=cte, kept_runs=_uuid_array_sql(sorted(kept)))
            cursor.execute(query)
            extra = {str(row[0]) for row in cursor.fetchall()}
            if not extra:
                break
            kept.update(extra)
            kept = _expand_kept_run_ids(
                cursor,
                kept,
                source_tables=source_tables,
                columns_by_table=columns_by_table,
            )

    return tuple(sorted(kept))


def _windowed_table_select(
    table: str,
    columns: Sequence[str],
    cte: sql.Composable,
    *,
    columns_by_table: Mapping[str, Sequence[str]],
) -> sql.Composable:
    """Build the SELECT query for one post-windowed table."""
    col_list = [sql.SQL("t.{}").format(sql.Identifier(c)) for c in columns]

    if table == "posts":
        projected = [
            sql.SQL(
                "CASE WHEN rq.tweet_id IS NOT NULL THEN t.quoted_status_id ELSE NULL END AS quoted_status_id"
            )
            if c == "quoted_status_id"
            else sql.SQL("t.{}").format(sql.Identifier(c))
            for c in columns
        ]
        return sql.SQL(
            "{cte} SELECT {cols} FROM posts t "
            "JOIN retained_posts rp ON rp.tweet_id = t.tweet_id "
            "LEFT JOIN retained_posts rq ON rq.tweet_id = t.quoted_status_id"
        ).format(cte=cte, cols=sql.SQL(", ").join(projected))

    if table in _DIRECT_POST_ID_TABLES:
        return sql.SQL(
            "{cte} SELECT {cols} FROM {tbl} t "
            "JOIN retained_posts rp ON rp.tweet_id = t.post_id"
        ).format(cte=cte, cols=sql.SQL(", ").join(col_list), tbl=sql.Identifier(table))

    if table in _DIRECT_TWEET_ID_TABLES:
        return sql.SQL(
            "{cte} SELECT {cols} FROM {tbl} t "
            "JOIN retained_posts rp ON rp.tweet_id = t.tweet_id"
        ).format(cte=cte, cols=sql.SQL(", ").join(col_list), tbl=sql.Identifier(table))

    if table == "untracked_brand_promotion_evidence":
        table_cols = set(columns_by_table.get(table, ()))
        if "source_post_id" in table_cols and "promotion_post_id" in table_cols:
            return sql.SQL(
                "{cte} SELECT {cols} FROM {tbl} t "
                "JOIN retained_posts rp_promo ON rp_promo.tweet_id = t.promotion_post_id "
                "WHERE t.source_post_id IS NULL "
                "OR EXISTS (SELECT 1 FROM retained_posts rp_src WHERE rp_src.tweet_id = t.source_post_id)"
            ).format(
                cte=cte, cols=sql.SQL(", ").join(col_list), tbl=sql.Identifier(table)
            )
        return sql.SQL(
            "{cte} SELECT {cols} FROM {tbl} t "
            "JOIN retained_posts rp ON rp.tweet_id = t.source_post_id"
        ).format(cte=cte, cols=sql.SQL(", ").join(col_list), tbl=sql.Identifier(table))

    if table in _TRANSITIVE_POST_PARENT:
        parent_table, child_fk, parent_pk, parent_post_col = _TRANSITIVE_POST_PARENT[table]
        return sql.SQL(
            "{cte} SELECT {cols} FROM {tbl} t "
            "JOIN {parent} p ON p.{ppk} = t.{cfk} "
            "JOIN retained_posts rp ON rp.tweet_id = p.{ppost}"
        ).format(
            cte=cte,
            cols=sql.SQL(", ").join(col_list),
            tbl=sql.Identifier(table),
            parent=sql.Identifier(parent_table),
            ppk=sql.Identifier(parent_pk),
            cfk=sql.Identifier(child_fk),
            ppost=sql.Identifier(parent_post_col),
        )

    raise ValueError(f"unsupported_windowed_table:{table}")


def _metric_collection_table_select(
    table: str,
    columns: Sequence[str],
    kept_run_ids: Sequence[str],
) -> sql.Composable:
    """Build the SELECT query for one metric-only collection table."""
    run_ids_expr = _uuid_array_sql(kept_run_ids)

    null_columns: frozenset[str] = frozenset()
    if table == "collection_runs":
        null_columns = frozenset({"content_run_id"})
    elif table == "collection_scope_runs":
        null_columns = frozenset({"content_call_id"})

    projected = [
        sql.SQL("CASE WHEN FALSE THEN t.{col} ELSE NULL END AS {col}").format(
            col=sql.Identifier(c)
        )
        if c in null_columns
        else sql.SQL("t.{}").format(sql.Identifier(c))
        for c in columns
    ]
    cols_sql = sql.SQL(", ").join(projected)

    if table == "collection_runs":
        return sql.SQL(
            "WITH kept_runs AS MATERIALIZED (SELECT unnest({runs}) AS id) "
            "SELECT {cols} FROM collection_runs t JOIN kept_runs kr ON kr.id = t.id"
        ).format(cols=cols_sql, runs=run_ids_expr)

    if table in {"collection_scope_runs", "collection_attempts", "collection_observations"}:
        return sql.SQL(
            "WITH kept_runs AS MATERIALIZED (SELECT unnest({runs}) AS id) "
            "SELECT {cols} FROM {tbl} t JOIN kept_runs kr ON kr.id = t.run_id"
        ).format(cols=cols_sql, tbl=sql.Identifier(table), runs=run_ids_expr)

    if table == "collection_requests":
        return sql.SQL(
            "WITH kept_runs AS MATERIALIZED (SELECT unnest({runs}) AS id) "
            "SELECT {cols} FROM collection_requests t "
            "JOIN collection_attempts a ON a.id = t.attempt_id "
            "JOIN kept_runs kr ON kr.id = a.run_id"
        ).format(cols=cols_sql, runs=run_ids_expr)

    if table in {
        "collection_observation_inputs",
        "collection_resource_snapshots",
        "collection_metric_gaps",
        "collection_observation_metric_selections",
    }:
        return sql.SQL(
            "WITH kept_runs AS MATERIALIZED (SELECT unnest({runs}) AS id) "
            "SELECT {cols} FROM {tbl} t "
            "JOIN collection_observations o ON o.id = t.observation_id "
            "JOIN kept_runs kr ON kr.id = o.run_id"
        ).format(cols=cols_sql, tbl=sql.Identifier(table), runs=run_ids_expr)

    if table in {"collection_scope_cursor_receipts", "collection_scope_request_uses"}:
        return sql.SQL(
            "WITH kept_runs AS MATERIALIZED (SELECT unnest({runs}) AS id) "
            "SELECT {cols} FROM {tbl} t "
            "JOIN collection_scope_runs s ON s.id = t.scope_run_id "
            "JOIN kept_runs kr ON kr.id = s.run_id"
        ).format(cols=cols_sql, tbl=sql.Identifier(table), runs=run_ids_expr)

    raise ValueError(f"unsupported_collection_subset_table:{table}")


def _referenced_archives_select(
    cursor: Any,
    archive_table: str,
    columns: Sequence[str],
    policy: RefreshPolicy,
    *,
    kept_run_ids: Sequence[str],
    source_tables: frozenset[str],
    columns_by_table: Mapping[str, Sequence[str]],
) -> sql.Composable:
    """Build the SELECT query for archive rows referenced by kept/full-copied rows."""
    run_ids_expr = _uuid_array_sql(kept_run_ids)
    streamed = policy.streamed_tables
    excluded = policy.relations.excluded_tables

    # Discover every copied, non-streamed table referencing archive_table so new
    # full-copied archive FKs are automatically preserved.
    cursor.execute(
        """
        SELECT t.relname, a.attname
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        JOIN pg_class d ON d.oid = c.confrelid
        JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = c.conkey[1]
        WHERE c.contype = 'f' AND n.nspname = 'public' AND cardinality(c.conkey) = 1
          AND d.relname = %s
        ORDER BY t.relname, a.attname
        """,
        [archive_table],
    )
    parts: list[sql.Composable] = []
    seen: set[tuple[str, str]] = set()
    for table, column in cursor.fetchall():
        table_name, col_name = str(table), str(column)
        if table_name not in source_tables or table_name in excluded or table_name in streamed:
            continue
        if col_name not in columns_by_table.get(table_name, ()):
            continue
        seen.add((table_name, col_name))
        parts.append(
            sql.SQL("SELECT {col} AS id FROM {tbl} WHERE {col} IS NOT NULL").format(
                col=sql.Identifier(col_name), tbl=sql.Identifier(table_name)
            )
        )

    if kept_run_ids:
        for table_name, col_name, kind in _STREAMED_ARCHIVE_FK_SOURCES:
            if table_name not in source_tables:
                continue
            if col_name not in columns_by_table.get(table_name, ()):
                continue
            if kind == "run":
                parts.append(
                    sql.SQL(
                        "SELECT r.{col} AS id FROM {tbl} r "
                        "JOIN kept_runs kr ON kr.id = r.id WHERE r.{col} IS NOT NULL"
                    ).format(
                        col=sql.Identifier(col_name),
                        tbl=sql.Identifier(table_name),
                    )
                )
            elif kind in {"scope", "observation"}:
                parts.append(
                    sql.SQL(
                        "SELECT s.{col} AS id FROM {tbl} s "
                        "JOIN kept_runs kr ON kr.id = s.run_id WHERE s.{col} IS NOT NULL"
                    ).format(
                        col=sql.Identifier(col_name),
                        tbl=sql.Identifier(table_name),
                    )
                )
            elif kind == "request" and "collection_attempts" in source_tables:
                parts.append(
                    sql.SQL(
                        "SELECT req.{col} AS id FROM collection_requests req "
                        "JOIN collection_attempts a ON a.id = req.attempt_id "
                        "JOIN kept_runs kr ON kr.id = a.run_id "
                        "WHERE req.{col} IS NOT NULL"
                    ).format(col=sql.Identifier(col_name))
                )

    col_list = sql.SQL(", ").join(sql.SQL("t.{}").format(sql.Identifier(c)) for c in columns)
    if not parts:
        return sql.SQL("SELECT {cols} FROM {tbl} t WHERE FALSE").format(
            cols=col_list, tbl=sql.Identifier(archive_table)
        )

    union_sql = sql.SQL(" UNION ").join(parts)
    if kept_run_ids:
        return sql.SQL(
            "WITH kept_runs AS MATERIALIZED (SELECT unnest({runs}) AS id), "
            "kept_archives AS MATERIALIZED ({union}) "
            "SELECT {cols} FROM {tbl} t JOIN kept_archives ka ON ka.id = t.id"
        ).format(runs=run_ids_expr, union=union_sql, cols=col_list, tbl=sql.Identifier(archive_table))
    return sql.SQL(
        "WITH kept_archives AS MATERIALIZED ({union}) "
        "SELECT {cols} FROM {tbl} t JOIN kept_archives ka ON ka.id = t.id"
    ).format(union=union_sql, cols=col_list, tbl=sql.Identifier(archive_table))


def windowed_table_count(
    cursor: Any,
    table: str,
    policy: RefreshPolicy,
    *,
    cutoff: datetime,
    kept_run_ids: Sequence[str],
    source_tables: frozenset[str],
    columns_by_table: Mapping[str, Sequence[str]],
    pinned_obs_post_ids: Sequence[str] | None = None,
    extra_post_ids: Sequence[str] | None = None,
) -> int:
    """Count exact rows that will be streamed for one post-windowed table."""
    assert policy.post_window is not None
    if table == "posts" and extra_post_ids is not None:
        ts_col = sql.Identifier(policy.post_window.timestamp_column)
        cutoff_lit = sql.SQL("{}::timestamptz").format(sql.Literal(cutoff.isoformat()))
        if extra_post_ids:
            cursor.execute(
                sql.SQL(
                    "SELECT count(*) FROM posts "
                    "WHERE {ts} >= {cutoff} OR tweet_id = ANY(%s::text[])"
                ).format(ts=ts_col, cutoff=cutoff_lit),
                [list(extra_post_ids)],
            )
        else:
            cursor.execute(
                sql.SQL("SELECT count(*) FROM posts WHERE {ts} >= {cutoff}").format(
                    ts=ts_col, cutoff=cutoff_lit
                )
            )
        return int(cursor.fetchone()[0])

    cte = build_retained_posts_cte(
        policy.post_window,
        cutoff=cutoff,
        kept_run_ids=kept_run_ids,
        source_tables=source_tables,
        columns_by_table=columns_by_table,
        collection_subset_active=policy.collection_subset is not None,
        pinned_obs_post_ids=pinned_obs_post_ids,
        extra_post_ids=extra_post_ids,
    )
    if table == "posts":
        query = sql.SQL(
            "{cte} SELECT count(*) FROM posts t "
            "JOIN retained_posts rp ON rp.tweet_id = t.tweet_id"
        ).format(cte=cte)
    elif table in _DIRECT_POST_ID_TABLES:
        query = sql.SQL(
            "{cte} SELECT count(*) FROM {tbl} t "
            "JOIN retained_posts rp ON rp.tweet_id = t.post_id"
        ).format(cte=cte, tbl=sql.Identifier(table))
    elif table in _DIRECT_TWEET_ID_TABLES:
        query = sql.SQL(
            "{cte} SELECT count(*) FROM {tbl} t "
            "JOIN retained_posts rp ON rp.tweet_id = t.tweet_id"
        ).format(cte=cte, tbl=sql.Identifier(table))
    elif table == "untracked_brand_promotion_evidence":
        table_cols = set(columns_by_table.get(table, ()))
        if "source_post_id" in table_cols and "promotion_post_id" in table_cols:
            query = sql.SQL(
                "{cte} SELECT count(*) FROM {tbl} t "
                "JOIN retained_posts rp_promo ON rp_promo.tweet_id = t.promotion_post_id "
                "WHERE t.source_post_id IS NULL "
                "OR EXISTS (SELECT 1 FROM retained_posts rp_src WHERE rp_src.tweet_id = t.source_post_id)"
            ).format(cte=cte, tbl=sql.Identifier(table))
        else:
            query = sql.SQL(
                "{cte} SELECT count(*) FROM {tbl} t "
                "JOIN retained_posts rp ON rp.tweet_id = t.source_post_id"
            ).format(cte=cte, tbl=sql.Identifier(table))
    elif table in _TRANSITIVE_POST_PARENT:
        parent_table, child_fk, parent_pk, parent_post_col = _TRANSITIVE_POST_PARENT[table]
        query = sql.SQL(
            "{cte} SELECT count(*) FROM {tbl} t "
            "JOIN {parent} p ON p.{ppk} = t.{cfk} "
            "JOIN retained_posts rp ON rp.tweet_id = p.{ppost}"
        ).format(
            cte=cte,
            tbl=sql.Identifier(table),
            parent=sql.Identifier(parent_table),
            ppk=sql.Identifier(parent_pk),
            cfk=sql.Identifier(child_fk),
            ppost=sql.Identifier(parent_post_col),
        )
    else:
        raise ValueError(f"unsupported_windowed_table:{table}")
    cursor.execute(query)
    return int(cursor.fetchone()[0])


def windowed_nonblank_count(
    cursor: Any,
    table: str,
    column: str,
    policy: RefreshPolicy,
    *,
    cutoff: datetime,
    kept_run_ids: Sequence[str],
    source_tables: frozenset[str],
    columns_by_table: Mapping[str, Sequence[str]],
    pinned_obs_post_ids: Sequence[str] | None = None,
    extra_post_ids: Sequence[str] | None = None,
) -> int:
    """Count nonblank values in a column on a post-windowed table."""
    assert policy.post_window is not None
    if table == "posts" and extra_post_ids is not None:
        ts_col = sql.Identifier(policy.post_window.timestamp_column)
        cutoff_lit = sql.SQL("{}::timestamptz").format(sql.Literal(cutoff.isoformat()))
        if extra_post_ids:
            cursor.execute(
                sql.SQL(
                    "SELECT count(*) FROM posts t "
                    "WHERE (t.{ts} >= {cutoff} OR t.tweet_id = ANY(%s::text[])) "
                    "AND NULLIF(BTRIM(t.{col}), '') IS NOT NULL"
                ).format(ts=ts_col, cutoff=cutoff_lit, col=sql.Identifier(column)),
                [list(extra_post_ids)],
            )
        else:
            cursor.execute(
                sql.SQL(
                    "SELECT count(*) FROM posts t "
                    "WHERE t.{ts} >= {cutoff} AND NULLIF(BTRIM(t.{col}), '') IS NOT NULL"
                ).format(ts=ts_col, cutoff=cutoff_lit, col=sql.Identifier(column))
            )
        return int(cursor.fetchone()[0])

    cte = build_retained_posts_cte(
        policy.post_window,
        cutoff=cutoff,
        kept_run_ids=kept_run_ids,
        source_tables=source_tables,
        columns_by_table=columns_by_table,
        collection_subset_active=policy.collection_subset is not None,
        pinned_obs_post_ids=pinned_obs_post_ids,
        extra_post_ids=extra_post_ids,
    )
    if table == "posts":
        query = sql.SQL(
            "{cte} SELECT count(*) FROM posts t "
            "JOIN retained_posts rp ON rp.tweet_id = t.tweet_id "
            "WHERE NULLIF(BTRIM(t.{col}), '') IS NOT NULL"
        ).format(cte=cte, col=sql.Identifier(column))
    elif table in _DIRECT_POST_ID_TABLES:
        query = sql.SQL(
            "{cte} SELECT count(*) FROM {tbl} t "
            "JOIN retained_posts rp ON rp.tweet_id = t.post_id "
            "WHERE NULLIF(BTRIM(t.{col}), '') IS NOT NULL"
        ).format(cte=cte, tbl=sql.Identifier(table), col=sql.Identifier(column))
    else:
        raise ValueError(f"unsupported_windowed_translation_table:{table}")
    cursor.execute(query)
    return int(cursor.fetchone()[0])


def estimate_copied_bytes(
    cursor: Any,
    policy: RefreshPolicy,
    *,
    retained_posts_count: int,
    kept_run_ids: Sequence[str],
    source_tables: frozenset[str],
) -> tuple[int, int]:
    """Return (estimated_dump_bytes, estimated_copied_bytes) on the source snapshot."""
    cursor.execute(
        "SELECT c.relname, pg_total_relation_size(c.oid), GREATEST(c.reltuples, 0)::bigint "
        "FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')"
    )
    sizes: dict[str, int] = {}
    est_rows: dict[str, int] = {}
    for name, size, row_est in cursor.fetchall():
        sizes[str(name)] = int(size)
        est_rows[str(name)] = int(row_est)

    streamed = policy.streamed_tables
    full_copied = (policy.relations.copied_tables - streamed) & source_tables
    full_copied_bytes = sum(sizes.get(t, 0) for t in full_copied)

    windowed_bytes = 0
    if policy.post_window is not None and "posts" in source_tables:
        total_posts = max(est_rows.get("posts", 0), retained_posts_count)
        post_ratio = (retained_posts_count / total_posts) if total_posts > 0 else 1.0
        post_ratio = min(max(post_ratio, 0.0), 1.0)
        windowed_raw = sum(
            sizes.get(t, 0) for t in (policy.post_window.windowed_tables & source_tables)
        )
        windowed_bytes = int(windowed_raw * post_ratio)

    collection_bytes = 0
    archive_bytes = 0
    if policy.collection_subset is not None:
        total_runs = 0
        if "collection_runs" in source_tables:
            total_runs = max(est_rows.get("collection_runs", 0), len(kept_run_ids))
            run_ratio = (len(kept_run_ids) / total_runs) if total_runs > 0 else 1.0
            run_ratio = min(max(run_ratio, 0.0), 1.0)
            metric_raw = sum(
                sizes.get(t, 0)
                for t in (policy.collection_subset.metric_only_tables & source_tables)
            )
            collection_bytes = int(metric_raw * run_ratio)
        archive_table = policy.collection_subset.referenced_archive_table
        if archive_table and archive_table in source_tables:
            # Estimate archive retention conservatively using run ratio (capped at >=10%).
            archive_raw = sizes.get(archive_table, 0)
            archive_ratio = min(
                max((len(kept_run_ids) / max(1, total_runs)) if total_runs > 0 else 1.0, 0.10),
                1.0,
            )
            archive_bytes = int(archive_raw * archive_ratio)

    estimated_dump_bytes = max(full_copied_bytes, 1)
    estimated_copied_bytes = max(
        int((full_copied_bytes + windowed_bytes + collection_bytes + archive_bytes) * 1.25),
        1,
    )
    return estimated_dump_bytes, estimated_copied_bytes


def read_streamed_sequence_states(
    source_cursor: Any,
    streamed_tables: frozenset[str],
) -> dict[str, tuple[int, bool]]:
    """Read (last_value, is_called) on the prod snapshot for sequences owned by streamed tables."""
    if not streamed_tables:
        return {}
    source_cursor.execute(
        """
        SELECT DISTINCT s.relname
        FROM pg_class s
        JOIN pg_namespace ns ON ns.oid = s.relnamespace
        JOIN pg_depend d ON d.objid = s.oid AND d.deptype IN ('a', 'i')
        JOIN pg_class t ON t.oid = d.refobjid
        WHERE ns.nspname = 'public'
          AND s.relkind = 'S'
          AND t.relname = ANY(%s)
        ORDER BY s.relname
        """,
        [sorted(streamed_tables)],
    )
    sequence_names = [str(row[0]) for row in source_cursor.fetchall()]
    states: dict[str, tuple[int, bool]] = {}
    for seq_name in sequence_names:
        source_cursor.execute(
            sql.SQL("SELECT last_value, is_called FROM public.{}").format(
                sql.Identifier(seq_name)
            )
        )
        last_value, is_called = source_cursor.fetchone()
        states[seq_name] = (int(last_value), bool(is_called))
    return states


def apply_sequence_states(
    target_cursor: Any,
    sequence_states: Mapping[str, tuple[int, bool]],
) -> None:
    """Advance shadow sequences via pg_catalog.setval() after data restore."""
    for seq_name, (last_value, is_called) in sorted(sequence_states.items()):
        target_cursor.execute(
            "SELECT pg_catalog.setval(format('%%I.%%I', 'public', %s::text)::regclass, %s, %s)",
            [seq_name, int(last_value), bool(is_called)],
        )


def discover_copied_to_excluded_nullable_fks(
    source_cursor: Any,
    policy: RefreshPolicy,
) -> tuple[tuple[str, str], ...]:
    """Discover nullable FKs on copied non-streamed tables referencing excluded tables."""
    copied_full = sorted(policy.relations.copied_tables - policy.streamed_tables)
    excluded = sorted(policy.relations.excluded_tables)
    if not copied_full or not excluded:
        return ()
    source_cursor.execute(
        """
        SELECT DISTINCT t.relname, a.attname
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        JOIN pg_class d ON d.oid = c.confrelid
        JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = c.conkey[1]
        WHERE c.contype = 'f' AND n.nspname = 'public' AND cardinality(c.conkey) = 1
          AND NOT a.attnotnull
          AND t.relname = ANY(%s)
          AND d.relname = ANY(%s)
        ORDER BY t.relname, a.attname
        """,
        [copied_full, excluded],
    )
    return tuple((str(tbl), str(col)) for tbl, col in source_cursor.fetchall())


def stream_windowed_tables(
    source_cursor: Any,
    target_cursor: Any,
    policy: RefreshPolicy,
    *,
    cutoff: datetime | None,
    kept_run_ids: Sequence[str],
) -> dict[str, tuple[int, bool]]:
    """Stream all windowed, metric-only collection, and referenced archive tables via COPY BINARY."""
    source_cursor.execute("SET LOCAL work_mem = '64MB'")
    columns_by_table = _table_columns_map(source_cursor)
    source_tables = frozenset(columns_by_table)

    def _copy_one(table: str, select_sql: sql.Composable, columns: Sequence[str]) -> None:
        t0 = time.monotonic()
        total_bytes = 0
        copy_out = sql.SQL("COPY ({query}) TO STDOUT (FORMAT BINARY)").format(
            query=select_sql
        )
        copy_in = sql.SQL(
            "COPY public.{tbl} ({cols}) FROM STDIN (FORMAT BINARY)"
        ).format(
            tbl=sql.Identifier(table),
            cols=sql.SQL(", ").join(sql.Identifier(c) for c in columns),
        )
        with source_cursor.copy(copy_out) as src_copy, target_cursor.copy(copy_in) as dst_copy:
            for chunk in src_copy:
                total_bytes += len(chunk)
                dst_copy.write(chunk)
        print(
            f"[staging_refresh] copy_done table={table} bytes={total_bytes} elapsed_s={time.monotonic() - t0:.1f}",
            file=sys.stderr,
            flush=True,
        )

    if policy.post_window is not None and cutoff is not None:
        pinned_obs = compute_pinned_observation_post_ids(
            source_cursor,
            policy,
            kept_run_ids=kept_run_ids,
            source_tables=source_tables,
            columns_by_table=columns_by_table,
        )
        extra_post_ids = compute_extra_retained_post_ids(
            source_cursor,
            policy,
            cutoff=cutoff,
            kept_run_ids=kept_run_ids,
            source_tables=source_tables,
            columns_by_table=columns_by_table,
            pinned_obs_post_ids=pinned_obs,
        )
        cte = build_retained_posts_cte(
            policy.post_window,
            cutoff=cutoff,
            kept_run_ids=kept_run_ids,
            source_tables=source_tables,
            columns_by_table=columns_by_table,
            collection_subset_active=policy.collection_subset is not None,
            pinned_obs_post_ids=pinned_obs,
            extra_post_ids=extra_post_ids,
        )
        for table in sorted(policy.post_window.windowed_tables):
            if table not in source_tables:
                continue
            columns = columns_by_table[table]
            select_sql = _windowed_table_select(
                table, columns, cte, columns_by_table=columns_by_table
            )
            _copy_one(table, select_sql, columns)

    if policy.collection_subset is not None:
        for table in sorted(policy.collection_subset.metric_only_tables):
            if table not in source_tables:
                continue
            columns = columns_by_table[table]
            select_sql = _metric_collection_table_select(table, columns, kept_run_ids)
            _copy_one(table, select_sql, columns)

        archive_table = policy.collection_subset.referenced_archive_table
        if archive_table and archive_table in source_tables:
            columns = columns_by_table[archive_table]
            select_sql = _referenced_archives_select(
                source_cursor,
                archive_table,
                columns,
                policy,
                kept_run_ids=kept_run_ids,
                source_tables=source_tables,
                columns_by_table=columns_by_table,
            )
            _copy_one(archive_table, select_sql, columns)

    return read_streamed_sequence_states(source_cursor, policy.streamed_tables & source_tables)


def cleanup_shadow_pre_post_data(
    target_cursor: Any,
    policy: RefreshPolicy,
    *,
    excluded_ref_columns: Sequence[tuple[str, str]] = (),
) -> None:
    """Clear out-of-window nullable post FKs and dangling collection_jobs pointers before post-data."""
    columns_by_table = _table_columns_map(target_cursor)
    target_tables = frozenset(columns_by_table)

    if policy.post_window is not None and "posts" in target_tables:
        for table, columns in sorted(policy.post_window.nullable_post_fks.items()):
            if table not in target_tables:
                continue
            table_cols = set(columns_by_table[table])
            for column in columns:
                if column not in table_cols:
                    continue
                target_cursor.execute(
                    sql.SQL(
                        "UPDATE {tbl} SET {col} = NULL "
                        "WHERE {col} IS NOT NULL "
                        "AND NOT EXISTS (SELECT 1 FROM posts p WHERE p.tweet_id = {tbl}.{col})"
                    ).format(tbl=sql.Identifier(table), col=sql.Identifier(column))
                )

    if "collection_jobs" in target_tables:
        job_cols = set(columns_by_table["collection_jobs"])
        if "collection_runs" in target_tables:
            for col in ("active_run_id", "last_attempt_id", "last_success_id"):
                if col in job_cols:
                    target_cursor.execute(
                        sql.SQL(
                            "UPDATE collection_jobs SET {col} = NULL "
                            "WHERE {col} IS NOT NULL "
                            "AND NOT EXISTS (SELECT 1 FROM collection_runs r WHERE r.id = collection_jobs.{col})"
                        ).format(col=sql.Identifier(col))
                    )
        if "last_attempt_attempt_id" in job_cols and "collection_attempts" in target_tables:
            target_cursor.execute(
                "UPDATE collection_jobs SET last_attempt_attempt_id = NULL "
                "WHERE last_attempt_attempt_id IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM collection_attempts a WHERE a.id = collection_jobs.last_attempt_attempt_id)"
            )

    # Clear nullable FKs on full-copied tables that point into excluded tables.
    excluded_refs = set(excluded_ref_columns) | {
        ("search_queries", "development_id"),
        ("event_dossier_reviews", "run_id"),
    }
    for table, column in sorted(excluded_refs):
        if table in target_tables and column in columns_by_table.get(table, ()):
            target_cursor.execute(
                sql.SQL("UPDATE {tbl} SET {col} = NULL WHERE {col} IS NOT NULL").format(
                    tbl=sql.Identifier(table), col=sql.Identifier(column)
                )
            )
