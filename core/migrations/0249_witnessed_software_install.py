from django.db import migrations


class Migration(migrations.Migration):
    dependencies = (("core", "0248_reported_offering_relationship"),)
    operations = (
        migrations.RunSQL(
            "INSERT INTO product_relationship_types (code) VALUES ('installs') ON CONFLICT (code) DO NOTHING",
            reverse_sql=migrations.RunSQL.noop,
        ),
    )
