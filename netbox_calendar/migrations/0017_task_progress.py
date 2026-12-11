import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.models import F


def done_when_created(apps, schema_editor):
    """Rows from before tasks could be started were all ticked done, at `created`."""
    TaskCompletion = apps.get_model('netbox_calendar', 'TaskCompletion')
    TaskCompletion.objects.update(done_at=F('created'))


def drop_unfinished(apps, schema_editor):
    """Going back: before 0017 a row meant "done", so tasks only started have no row."""
    TaskCompletion = apps.get_model('netbox_calendar', 'TaskCompletion')
    TaskCompletion.objects.filter(done_at__isnull=True).delete()


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("netbox_calendar", "0016_task_list_and_object"),
    ]

    operations = [
        migrations.AddField(
            model_name="taskcompletion",
            name="started_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
                verbose_name="started by",
            ),
        ),
        migrations.AddField(
            model_name="taskcompletion",
            name="started_at",
            field=models.DateTimeField(blank=True, null=True, verbose_name="started at"),
        ),
        migrations.AddField(
            model_name="taskcompletion",
            name="done_at",
            field=models.DateTimeField(blank=True, null=True, verbose_name="done at"),
        ),
        migrations.RunPython(done_when_created, drop_unfinished),
    ]
