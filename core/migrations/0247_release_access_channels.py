"""Register the release extractor's supported ways to obtain a product."""

from typing import ClassVar

from django.db import migrations


class Migration(migrations.Migration):
    dependencies: ClassVar[list] = [("core", "0242_human_interest_event_kind")]
    operations: ClassVar[list] = [
        migrations.RunSQL(
            """
            INSERT INTO release_access_channels (code) VALUES
                ('api'), ('weights'), ('hosted_app'), ('software_download'),
                ('source_code'), ('data_download'), ('physical_product')
            ON CONFLICT (code) DO NOTHING;
            """,
            # Claims can reference these rows, including ones registered before this migration.
            migrations.RunSQL.noop,
        ),
    ]
