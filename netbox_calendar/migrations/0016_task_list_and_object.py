import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("contenttypes", "0002_remove_content_type_name"),
        ("netbox_calendar", "0015_other_affected"),
    ]

    operations = [
        migrations.AddField(
            model_name="event",
            name="task_list",
            field=models.CharField(default="unordered", max_length=20, verbose_name="task list"),
        ),
        migrations.AddField(
            model_name="event",
            name="tasks_in_order",
            field=models.BooleanField(default=False, verbose_name="force task order"),
        ),
        migrations.AddField(
            model_name="eventtask",
            name="object_type",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="contenttypes.contenttype",
                verbose_name="object type",
            ),
        ),
        migrations.AddField(
            model_name="eventtask",
            name="object_id",
            field=models.PositiveBigIntegerField(blank=True, null=True, verbose_name="object ID"),
        ),
    ]
