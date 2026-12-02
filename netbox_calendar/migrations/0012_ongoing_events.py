from django.db import migrations, models


class Migration(migrations.Migration):
    """Ongoing events: event types that allow them, and events with no end yet."""

    dependencies = [
        ('netbox_calendar', '0011_event_tasks'),
    ]

    operations = [
        migrations.AddField(
            model_name='event',
            name='ongoing',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='eventtype',
            name='allows_ongoing',
            field=models.BooleanField(default=False),
        ),
    ]
