"""Index non-null Post.in_reply_to_id lookups without blocking active writers."""

from typing import ClassVar

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False
    dependencies: ClassVar[list] = [("core", "0250_merge_20261208_0840")]
    operations: ClassVar[list] = [
        AddIndexConcurrently(
            model_name="post",
            index=models.Index(
                fields=["in_reply_to_id"],
                name="idx_posts_in_reply_to_id",
                condition=models.Q(in_reply_to_id__isnull=False),
            ),
        ),
    ]
