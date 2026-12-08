"""Preserve named, source-reported offering relationships on their own claims.

Lock-safe DDL on the live ``event_dossier_claims`` table, following
``0214_dossier_claim_reported_product``: both nullable columns and the foreign key
are added under a short ``lock_timeout`` with the key ``NOT VALID``, then validated
in separate statements that take only a ``SHARE UPDATE EXCLUSIVE`` lock, so the
15-minute harvest keeps writing claims while the migration runs. Reversal refuses
to drop recorded relationship evidence.
"""

from typing import ClassVar

import django.db.models.deletion
from django.contrib.postgres.operations import AddConstraintNotValid, ValidateConstraint
from django.db import migrations, models, transaction

FK = "fk_ed_claim_reported_relationship_type"


def add_columns_and_fk(apps, schema_editor):
    with transaction.atomic(using=schema_editor.connection.alias):
        schema_editor.execute("SET LOCAL lock_timeout = '5s'")
        schema_editor.execute("ALTER TABLE event_dossier_claims ADD COLUMN related_offering_name text NULL")
        schema_editor.execute(
            "ALTER TABLE event_dossier_claims ADD COLUMN reported_relationship_type_id bigint NULL"
        )
        schema_editor.execute(
            f"ALTER TABLE event_dossier_claims ADD CONSTRAINT {FK} "
            "FOREIGN KEY (reported_relationship_type_id) REFERENCES product_relationship_types(id) "
            "DEFERRABLE INITIALLY DEFERRED NOT VALID"
        )


def drop_columns_and_fk(apps, schema_editor):
    with transaction.atomic(using=schema_editor.connection.alias):
        schema_editor.execute("SET LOCAL lock_timeout = '5s'")
        schema_editor.execute("LOCK TABLE event_dossier_claims IN ACCESS EXCLUSIVE MODE NOWAIT")
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM event_dossier_claims "
                "WHERE reported_relationship_type_id IS NOT NULL OR related_offering_name IS NOT NULL)"
            )
            if cursor.fetchone()[0]:
                raise RuntimeError("Preserve reported offering relationships before reversing this migration")
        schema_editor.execute(f"ALTER TABLE event_dossier_claims DROP CONSTRAINT IF EXISTS {FK}")
        schema_editor.execute("ALTER TABLE event_dossier_claims DROP COLUMN reported_relationship_type_id")
        schema_editor.execute("ALTER TABLE event_dossier_claims DROP COLUMN related_offering_name")


def refuse_loss(apps, schema_editor):
    claim = apps.get_model("core", "EventDossierClaim")
    rows = claim.objects.using(schema_editor.connection.alias)
    if rows.filter(reported_relationship_type__isnull=False).exists() or rows.filter(
        related_offering_name__isnull=False
    ).exists():
        raise RuntimeError("Preserve reported offering relationships before reversing this migration")


class Migration(migrations.Migration):
    atomic = False
    dependencies: ClassVar[list] = [("core", "0247_release_access_channels")]

    operations: ClassVar[list] = [
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunPython(add_columns_and_fk, drop_columns_and_fk, atomic=True)],
            state_operations=[
                migrations.AddField(
                    model_name="eventdossierclaim",
                    name="related_offering_name",
                    field=models.TextField(blank=True, null=True),
                ),
                migrations.AddField(
                    model_name="eventdossierclaim",
                    name="reported_relationship_type",
                    field=models.ForeignKey(
                        blank=True, null=True, db_index=False, on_delete=django.db.models.deletion.PROTECT,
                        related_name="reported_dossier_claims", to="core.productrelationshiptype",
                    ),
                ),
            ],
        ),
        migrations.RunSQL(
            "SET lock_timeout = '5s'; "
            f"ALTER TABLE event_dossier_claims VALIDATE CONSTRAINT {FK}; "
            "RESET lock_timeout",
            migrations.RunSQL.noop,
        ),
        migrations.RunSQL(
            """
            INSERT INTO product_relationship_types (code) VALUES
                ('available_on'), ('removed_from'), ('hosts'), ('removes_access_to'),
                ('tier_of'), ('integrates_with'), ('documents'), ('runs')
            ON CONFLICT (code) DO NOTHING
            """,
            migrations.RunSQL.noop,
        ),
        AddConstraintNotValid(
            model_name="eventdossierclaim",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(reported_relationship_type__isnull=True, related_offering_name__isnull=True)
                    | (models.Q(reported_relationship_type__isnull=False, related_offering_name__isnull=False)
                       & models.Q(related_offering_name__regex=r"\S"))
                ),
                name="ck_ed_claim_related_offering",
            ),
        ),
        ValidateConstraint("eventdossierclaim", "ck_ed_claim_related_offering"),
        migrations.RunPython(migrations.RunPython.noop, refuse_loss),
    ]
