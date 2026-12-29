"""
Overrun events: an occurrence whose end has passed while some of its
tasks are still open.

An event without tasks never overruns, and neither does an ongoing one
(it has no end yet) or one that is done or canceled. For a series only
the occurrence that ended last counts: once the next one has ended too,
the older checklist is history.

Nothing is stored: the state follows from the end time and the task
progress (TaskCompletion), so ticking the last task clears it at once.
The status job leaves an overrun event in progress instead of setting it
done (jobs.py).
"""
from dataclasses import dataclass

from django.db.models import Count, Q
from django.utils import timezone

from . import recurrence
from .choices import EventStatusChoices
from .models import Event, TaskCompletion, occurrence_key

#: How many rule steps back to look for the last ended occurrence of a
#: series, past skipped and still running ones.
LOOK_BACK_STEPS = 10


@dataclass(frozen=True)
class Overrun:
    """An occurrence that ended with tasks open: `open` of `total` tasks."""
    occurrence: object
    open: int
    total: int

    @property
    def done(self):
        return self.total - self.open


def last_ended(event, now):
    """The occurrence of `event` that ended last at or before `now`, or None."""
    if not event.rrule:
        return recurrence.Occurrence(event, event.start, event.end) if event.end <= now else None
    try:
        rule = recurrence._rule(event.rrule, event.start)
    except (ValueError, TypeError):
        return None
    changed = recurrence.changes(event)
    found = None
    # Occurrences the rule gives, newest first. One still running is
    # passed over; skipped and moved ones are handled below.
    moment = timezone.localtime(now)
    for _step in range(LOOK_BACK_STEPS):
        start = rule.before(moment)
        if start is None:
            break
        moment = start
        if start in changed:
            continue
        end = recurrence.occurrence_end(event, start)
        if end <= now:
            found = recurrence.Occurrence(event, start, end)
            break
    # A moved occurrence may have ended later than the last one in place.
    for change in changed.values():
        if change.is_moved and change.end <= now and (found is None or change.end > found.end) \
                and recurrence.is_occurrence(event, change.original_start):
            found = recurrence.Occurrence(event, change.start, change.end, change.original_start, change)
    return found


def candidates(queryset, now=None):
    """
    The events in `queryset` that can be overrun at `now`, with their task
    count as `overrun_tasks`: not done or canceled, not ongoing, with
    tasks, and with a first occurrence that has ended.
    """
    now = now or timezone.now()
    return queryset.filter(
        status__in=EventStatusChoices.ACTIVE, ongoing=False, end__lte=now,
    ).annotate(overrun_tasks=Count('tasks', distinct=True)).filter(overrun_tasks__gt=0)


def overruns(queryset, now=None):
    """
    {event pk: Overrun} for the events in `queryset` that are overrun at
    `now`. Three queries, whatever the number of events.
    """
    now = now or timezone.now()
    ended = {}
    for event in candidates(queryset, now).prefetch_related('occurrence_changes'):
        occurrence = last_ended(event, now)
        if occurrence is not None:
            ended[event.pk] = (event, occurrence)
    if not ended:
        return {}
    # Done tasks of each event's last ended occurrence, in one query.
    condition = Q()
    for event, occurrence in ended.values():
        condition |= Q(task__event_id=event.pk, occurrence=occurrence_key(event, occurrence))
    done = dict(
        TaskCompletion.objects.filter(condition, done_at__isnull=False).order_by()
        .values('task__event_id').annotate(count=Count('pk')).values_list('task__event_id', 'count')
    )
    found = {}
    for pk, (event, occurrence) in ended.items():
        open_count = event.overrun_tasks - done.get(pk, 0)
        if open_count > 0:
            found[pk] = Overrun(occurrence, open_count, event.overrun_tasks)
    return found


def overrun(event, now=None):
    """The Overrun of `event` at `now`, or None."""
    return overruns(Event.objects.filter(pk=event.pk), now).get(event.pk)

