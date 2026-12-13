"""
Round stored times to whole minutes, as Event.save() does since 0.1.3.

Done for all rows at once, so a series' start and the occurrence times
recorded against it (skips and moves, task ticks, sent reminders) keep
matching. Left to the next save, only the start would move.
"""
from django.db import migrations
from django.db.models import F
from django.db.models.functions import TruncMinute


def round_times(apps, schema_editor):
    Event = apps.get_model('netbox_calendar', 'Event')
    OccurrenceChange = apps.get_model('netbox_calendar', 'OccurrenceChange')
    TaskCompletion = apps.get_model('netbox_calendar', 'TaskCompletion')
    SentNotice = apps.get_model('netbox_calendar', 'SentNotice')

    # The end first, while the start is unrounded: an end that would not stay
    # after the start keeps its seconds, as in Event.whole_minutes().
    Event.objects.filter(end__isnull=False, start__isnull=False).annotate(
        rounded=TruncMinute('end'), rounded_start=TruncMinute('start'),
    ).filter(rounded__gt=F('rounded_start')).update(end=TruncMinute('end'))
    Event.objects.filter(start__isnull=False).update(start=TruncMinute('start'))

    round_unique(OccurrenceChange, 'original_start', ('event_id',))
    OccurrenceChange.objects.filter(start__isnull=False).update(start=TruncMinute('start'), end=TruncMinute('end'))
    round_unique(TaskCompletion, 'occurrence', ('task_id',))
    round_unique(SentNotice, 'occurrence', ('event_id', 'kind', 'offset'))


def round_unique(model, field, together):
    """
    Round `field` on rows that have seconds. A row whose rounded time is
    already taken (a stale copy from before a start edit) is deleted, and
    the one on whole minutes kept, so the unique constraint can't fail.
    """
    rows = model.objects.exclude(**{field: None}).exclude(**{field: TruncMinute(field)})
    for row in rows.iterator():
        rounded = getattr(row, field).replace(second=0, microsecond=0)
        key = {name: getattr(row, name) for name in together}
        if model.objects.filter(**key, **{field: rounded}).exists():
            row.delete()
        else:
            model.objects.filter(pk=row.pk).update(**{field: rounded})


class Migration(migrations.Migration):

    dependencies = [
        ('netbox_calendar', '0017_task_progress'),
    ]

    operations = [
        migrations.RunPython(round_times, migrations.RunPython.noop),
    ]
