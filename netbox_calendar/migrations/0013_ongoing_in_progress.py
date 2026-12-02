from django.db import migrations
from django.utils import timezone


def started_ongoing_in_progress(apps, schema_editor):
    """Ongoing events saved as Planned or Confirmed before this fix: In progress once started."""
    Event = apps.get_model('netbox_calendar', 'Event')
    Event.objects.filter(
        ongoing=True, status__in=('planned', 'confirmed'), start__lte=timezone.now(),
    ).update(status='in_progress')


class Migration(migrations.Migration):

    dependencies = [
        ('netbox_calendar', '0012_ongoing_events'),
    ]

    operations = [
        migrations.RunPython(started_ongoing_in_progress, migrations.RunPython.noop),
    ]
