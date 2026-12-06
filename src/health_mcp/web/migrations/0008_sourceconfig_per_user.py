import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """One source configuration per account, replacing the name-unique row.

    The table is re-created rather than migrated: its rows are encrypted upstream tokens
    and this repository has no deployed installation, so there is no row whose owner
    would have to be guessed here. A token is re-entered on `/sources`.
    """

    dependencies = [
        ("web", "0007_settingsrow_per_user"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.DeleteModel(
            name="SourceConfig",
        ),
        migrations.CreateModel(
            name="SourceConfig",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "name",
                    models.CharField(
                        choices=[
                            ("omron", "omron"),
                            ("openwearables", "openwearables"),
                            ("strong", "strong"),
                            ("records", "records"),
                        ],
                        max_length=32,
                    ),
                ),
                ("_encrypted_token", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="source_configs",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "verbose_name": "Source Configuration",
                "verbose_name_plural": "Source Configurations",
                "unique_together": {("user", "name")},
            },
        ),
    ]
