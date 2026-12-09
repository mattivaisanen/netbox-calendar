import django.contrib.postgres.fields
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("netbox_calendar", "0014_compliance_rules"),
    ]

    operations = [
        migrations.AddField(
            model_name="event",
            name="other_affected",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.CharField(max_length=100),
                blank=True,
                default=list,
                help_text="Names of things not in NetBox, such as legacy-backup01.",
                size=None,
                verbose_name="other affected",
            ),
        ),
    ]
