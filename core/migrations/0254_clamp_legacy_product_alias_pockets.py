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

from importlib import import_module
from typing import ClassVar

from django.contrib.postgres.operations import ValidateConstraint
from django.db import migrations, models

AddCheckIfMissing = import_module("core.migrations.0190_x_staging_receipts").AddCheckIfMissing
backfill_product_aliases_db = import_module(
    "core.migrations.0253_backfill_product_aliases"
).backfill_product_aliases_db

CLAMP_BACKFILL_POLICY_VERSION = "backfill-0254-v1"

_INSTALL_TRIGGER_SQL = """
CREATE OR REPLACE FUNCTION pw_retire_pulse_release_alias_v1()
RETURNS trigger
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public
AS $$
BEGIN
    IF NEW.extraction_version = 'pulse-release-alias-v1' THEN
        RAISE EXCEPTION
            'extraction_version pulse-release-alias-v1 is retired; write product_aliases instead'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS pw_retire_pulse_release_alias_v1 ON event_dossier_claims;
CREATE TRIGGER pw_retire_pulse_release_alias_v1
    BEFORE INSERT OR UPDATE ON event_dossier_claims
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
            SELECT count(*)
            FROM source_subject_mappings ssm
            WHERE ssm.purpose = 'metric'
              AND ssm.identifier_metadata ? 'aliases'
            """
        )
        metric_alias_rows = cursor.fetchone()[0]
        if metric_alias_rows:
            raise RuntimeError(
                f"Refusing to clamp source_subject_mappings: found {metric_alias_rows} "
                "purpose='metric' row(s) with identifier_metadata['aliases']"
            )
        cursor.execute(
            """
            UPDATE source_subject_mappings ssm
            SET identifier_metadata = ssm.identifier_metadata - 'aliases'
            WHERE ssm.identifier_metadata ? 'aliases'
            """
        )


def _install_retire_release_alias_trigger(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '5s'")
        cursor.execute(_INSTALL_TRIGGER_SQL)


def _remove_retire_release_alias_trigger(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SET LOCAL lock_timeout = '5s'")
        cursor.execute(_DROP_TRIGGER_SQL)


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
        AddCheckIfMissing(
            model_name="sourcesubjectmapping",
            constraint=models.CheckConstraint(
                condition=~models.Q(identifier_metadata__has_key="aliases"),
                name="ck_mapping_no_legacy_aliases",
            ),
        ),
        ValidateConstraint(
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
            atomic=True,
        ),
    ]
