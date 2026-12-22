import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """The label of an event's owner only: nothing changes in the database."""

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('netbox_calendar', '0018_whole_minutes'),
    ]

    operations = [
        migrations.AlterField(
            model_name='event',
            name='event_owner',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+',
                to=settings.AUTH_USER_MODEL, verbose_name='owner',
            ),
        ),
    ]
