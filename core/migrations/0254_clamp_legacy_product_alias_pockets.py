"""Deploy 2 clamp-down: delta-backfill, strip legacy alias pockets, and enforce DB guards.

Lock-safe, retry-idempotent non-atomic migration:
1. Delta-backfills any Deploy 1 rolling-overlap stragglers into ``product_aliases``, aborts
   loudly if any ``purpose='metric'`` row carries ``identifier_metadata['aliases']``, and
   strips all ``'aliases'`` keys from ``source_subject_mappings.identifier_metadata``.
2. Installs ``ck_mapping_no_legacy_aliases`` via ``NOT VALID`` + ``VALIDATE CONSTRAINT``
   with bounded lock/statement timeouts and retry-idempotent signature verification.
3. Installs ``SECURITY INVOKER`` trigger ``pw_retire_pulse_release_alias_v1`` on
   ``event_dossier_claims`` raising ``ERRCODE 23514`` on ``pulse-release-alias-v1`` writes.
"""

from __future__ import annotations

import time
from importlib import import_module
from typing import ClassVar

from django.contrib.postgres.operations import ValidateConstraint
from django.db import OperationalError, migrations, models, transaction

AddCheckIfMissing = import_module("core.migrations.0190_x_staging_receipts").AddCheckIfMissing
backfill_product_aliases_db = import_module(
    "core.migrations.0253_backfill_product_aliases"
).backfill_product_aliases_db

CLAMP_BACKFILL_POLICY_VERSION = "backfill-0254-v1"
LOCK_RETRY_MAX_ATTEMPTS = 24
LOCK_RETRY_DELAY_SECONDS = 0.5


def _is_lock_timeout(exc: BaseException) -> bool:
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        code = getattr(cur, "sqlstate", None) or getattr(cur, "pgcode", None)
        if code == "55P03":
            return True
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return False


def _run_with_lock_retry(
    fn,
    *,
    max_attempts: int = LOCK_RETRY_MAX_ATTEMPTS,
    delay_seconds: float = LOCK_RETRY_DELAY_SECONDS,
):
    """Retry bounded-lock_timeout DDL across brief live-traffic contention without queuing."""
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except OperationalError as exc:
            if not _is_lock_timeout(exc) or attempt >= max_attempts:
                raise
            time.sleep(delay_seconds)


class RetryableAddCheckIfMissing(AddCheckIfMissing):
    """AddCheckIfMissing wrapped in bounded 55P03 retries so short lock_timeout slips past live readers."""

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        return _run_with_lock_retry(
            lambda: super(RetryableAddCheckIfMissing, self).database_forwards(
                app_label, schema_editor, from_state, to_state
            )
        )

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        return _run_with_lock_retry(
            lambda: super(RetryableAddCheckIfMissing, self).database_backwards(
                app_label, schema_editor, from_state, to_state
            )
        )


class RetryableValidateConstraint(ValidateConstraint):
    """ValidateConstraint wrapped in bounded 55P03 retries."""

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        return _run_with_lock_retry(
            lambda: super(RetryableValidateConstraint, self).database_forwards(
                app_label, schema_editor, from_state, to_state
            )
        )

_INSTALL_TRIGGER_SQL = r"""
CREATE OR REPLACE FUNCTION pw_retire_pulse_release_alias_v1()
RETURNS trigger
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog
AS $$
BEGIN
    IF lower(btrim(COALESCE(NEW.extraction_version, ''), E' \t\r\n\f\v\u00a0\u3000')) = 'pulse-release-alias-v1'
       OR lower(btrim(COALESCE(NEW.scope_key, ''), E' \t\r\n\f\v\u00a0\u3000')) LIKE 'pulse-release-alias-v1:%' THEN
        RAISE EXCEPTION
            'extraction_version pulse-release-alias-v1 is retired; write product_aliases instead'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS pw_retire_pulse_release_alias_v1 ON event_dossier_claims;
CREATE TRIGGER pw_retire_pulse_release_alias_v1
    BEFORE INSERT OR UPDATE OF extraction_version, scope_key ON event_dossier_claims
    FOR EACH ROW
    EXECUTE FUNCTION pw_retire_pulse_release_alias_v1();
"""

_DROP_TRIGGER_SQL = """
DROP TRIGGER IF EXISTS pw_retire_pulse_release_alias_v1 ON event_dossier_claims;
DROP FUNCTION IF EXISTS pw_retire_pulse_release_alias_v1();
"""


def _delta_backfill_and_strip_legacy_aliases(apps, schema_editor):
    """Delta-backfill stragglers, assert zero metric-purpose aliases, then strip legacy keys."""
    backfill_product_aliases_db(
        schema_editor.connection,
        policy_version=CLAMP_BACKFILL_POLICY_VERSION,
    )
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '5s'")
        cursor.execute(
            """
            SELECT
                count(*) FILTER (WHERE ssm.purpose = 'metric'),
                count(*) FILTER (
                    WHERE ssm.purpose <> 'metric'
                      AND ms.subject_kind <> 'product'
                      AND ssm.identifier_metadata->'aliases' NOT IN ('[]'::jsonb, 'null'::jsonb)
                ),
                count(*) FILTER (
                    WHERE ssm.purpose <> 'metric'
                      AND ms.subject_kind = 'product'
                      AND jsonb_typeof(ssm.identifier_metadata->'aliases') NOT IN ('array', 'null')
                )
            FROM source_subject_mappings ssm
            JOIN measurement_subjects ms ON ms.id = ssm.subject_id
            WHERE ssm.identifier_metadata ? 'aliases'
            """
        )
        metric_alias_rows, non_product_alias_rows, malformed_product_alias_rows = cursor.fetchone()
        if metric_alias_rows:
            raise RuntimeError(
                f"Refusing to clamp source_subject_mappings: found {metric_alias_rows} "
                "purpose='metric' row(s) with identifier_metadata['aliases']"
            )
        if non_product_alias_rows:
            raise RuntimeError(
                f"Refusing to clamp source_subject_mappings: found {non_product_alias_rows} "
                "non-product row(s) with non-empty identifier_metadata['aliases']"
            )
        if malformed_product_alias_rows:
            raise RuntimeError(
                f"Refusing to clamp source_subject_mappings: found {malformed_product_alias_rows} "
                "product row(s) with non-array identifier_metadata['aliases']"
            )
        cursor.execute(
            """
            UPDATE source_subject_mappings ssm
            SET identifier_metadata = ssm.identifier_metadata - 'aliases'
            WHERE ssm.identifier_metadata ? 'aliases'
            """
        )


def _install_retire_release_alias_trigger(apps, schema_editor):
    def _apply():
        with (
            transaction.atomic(using=schema_editor.connection.alias),
            schema_editor.connection.cursor() as cursor,
        ):
            cursor.execute("SET LOCAL lock_timeout = '5s'")
            cursor.execute(_INSTALL_TRIGGER_SQL)

    _run_with_lock_retry(_apply)


def _remove_retire_release_alias_trigger(apps, schema_editor):
    def _drop():
        with (
            transaction.atomic(using=schema_editor.connection.alias),
            schema_editor.connection.cursor() as cursor,
        ):
            cursor.execute("SET LOCAL lock_timeout = '5s'")
            cursor.execute(_DROP_TRIGGER_SQL)

    _run_with_lock_retry(_drop)


class Migration(migrations.Migration):
    atomic = False

    dependencies: ClassVar[list] = [
        ("core", "0253_backfill_product_aliases"),
    ]

    operations: ClassVar[list] = [
        migrations.RunPython(
            _delta_backfill_and_strip_legacy_aliases,
            migrations.RunPython.noop,
            atomic=True,
        ),
        migrations.RunSQL(
            "SET lock_timeout = '5s'; SET statement_timeout = '5min'",
            "RESET lock_timeout; RESET statement_timeout",
        ),
        RetryableAddCheckIfMissing(
            model_name="sourcesubjectmapping",
            constraint=models.CheckConstraint(
                condition=~models.Q(identifier_metadata__has_key="aliases"),
                name="ck_mapping_no_legacy_aliases",
            ),
        ),
        RetryableValidateConstraint(
            model_name="sourcesubjectmapping",
            name="ck_mapping_no_legacy_aliases",
        ),
        migrations.RunSQL(
            "RESET lock_timeout; RESET statement_timeout",
            "SET lock_timeout = '5s'; SET statement_timeout = '5min'",
        ),
        migrations.RunPython(
            _install_retire_release_alias_trigger,
            _remove_retire_release_alias_trigger,
            atomic=False,
        ),
    ]
