from django.db import migrations, models


class Migration(migrations.Migration):
    """New events start as Confirmed. Existing events keep their status."""

    dependencies = [
        ('netbox_calendar', '0019_event_owner_label'),
    ]

    operations = [
        migrations.AlterField(
            model_name='event',
            name='status',
            field=models.CharField(default='confirmed', max_length=20),
        ),
    ]
