import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """One settings document per account, replacing the pinned single row.

    The table is re-created rather than migrated: it holds a page's settings (categories,
    priority, writes, source urls) and this repository has no deployed installation, so
    there is no document whose owner would have to be guessed here.
    """

    dependencies = [
        ("web", "0006_remove_sourceconfig_owner_id_remove_sourceconfig_url_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.DeleteModel(
            name="SettingsRow",
        ),
        migrations.CreateModel(
            name="SettingsRow",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("document", models.JSONField(default=dict)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "user",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="settings_row",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "verbose_name": "Settings",
                "verbose_name_plural": "Settings",
            },
        ),
    ]
