"""
The background jobs. The first: reminders, start and end notices, and the automatic
status of events. Runs every five minutes in NetBox's background
worker (the one that sends webhooks and runs scripts).

Each notice is sent once (SentNotice). A reminder the job missed, because
the worker was stopped or the host asleep say, is still sent until the
event starts (due_reminder). A missed start or end notice is sent up to
reminder_grace_minutes late, never later, so a restarted worker doesn't
flood anyone with old news.

The second, hourly: a full push to every connected outside calendar
(sync/engine.py), which catches what the push after each save missed and
moves the window of rules sent as single events.

The third, hourly: compliance rules (compliance.py), notifying about
objects that newly fall out of compliance or become due soon.
"""
import logging
import uuid
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext as _
from rq.timeouts import JobTimeoutException

from core.choices import ObjectChangeActionChoices
from core.events import OBJECT_UPDATED
from extras.events import enqueue_event, flush_events
from netbox.jobs import JobRunner, system_job
from utilities.request import NetBoxFakeRequest

from . import integrations, notifications
from .choices import EventStatusChoices, NoticeChoices
from .models import Event, EventType, SentNotice, end_q
from .overrun import overrun
from .plugin_settings import get_setting, on

logger = logging.getLogger('netbox_calendar.jobs')

# Sent notices are forgotten this long after they were sent and their occurrence started.
KEEP_SENT = timedelta(days=35)


def _grace():
    try:
        return timedelta(minutes=int(get_setting('reminder_grace_minutes', 60)))
    except (TypeError, ValueError):
        return timedelta(minutes=60)


#: The name the change log shows for status changes this job makes.
SYSTEM_NAME = 'netbox-calendar'


def update_statuses(now):
    """
    Single events move to in progress at their start and done at their end.
    A series is in progress while one of its occurrences runs, back to its
    earlier status between them, and done after its last one. An overrun
    event (its end passed with tasks open, overrun.py) is not set done
    until its tasks are.
    Each event is saved on its own, so the change shows in its change log,
    Event Rules and webhooks see it, and connected calendars get it.
    """
    if not on('auto_status'):
        return 0
    events = Event.objects.exclude(pk__in=integrations.all_awaiting_approval())
    single = events.filter(rrule='')
    started = single.filter(
        end_q('gt', now), status__in=(EventStatusChoices.PLANNED, EventStatusChoices.CONFIRMED), start__lte=now,
    )
    # An ongoing event is never done until resolved.
    ended = single.filter(status__in=EventStatusChoices.ACTIVE, end__lte=now, ongoing=False)
    changes = [(event, EventStatusChoices.IN_PROGRESS) for event in started]
    changes += [(event, EventStatusChoices.DONE) for event in ended]
    changes += series_status_changes(events, now)
    if not changes:
        return 0

    return apply_statuses([event.pk for event, _status in changes], now)


def apply_statuses(pks, now=None):
    """
    Set the automatic status on the events `pks`, where it differs from
    the stored one. The status job calls this, and so does the Tasks card
    once the last open task of an overrun event is done, so the event is
    done at once and not up to five minutes later. The number changed.
    """
    if not pks or not on('auto_status'):
        return 0
    now = now or timezone.now()
    request = NetBoxFakeRequest({
        'id': uuid.uuid4(), 'user': None, 'path': '', 'path_info': '', 'method': '', 'GET': {}, 'META': {},
    })
    queue = {}
    count = 0
    for pk in pks:
        try:
            with transaction.atomic():
                # Read the event again, locked: someone may have changed or
                # cancelled it since the query above. Saving the old copy would
                # undo their change, so the decision is taken again on what is
                # stored now.
                event = Event.objects.select_for_update().filter(pk=pk).first()
                status = event and status_change(event, now)
                if not status:
                    continue
                _set_status(event, status, request, queue)
            count += 1
        except JobTimeoutException:
            raise
        except Exception:
            logger.exception('Automatic status of event #%s failed', pk)
    try:
        flush_events(list(queue.values()))
    except JobTimeoutException:
        raise
    except Exception:
        logger.exception('Event rules for automatic status changes failed')
    return count


def series_status_changes(events, now):
    """[(event, new status)] for the series in `events` whose status should change at `now`."""
    changes = []
    series = events.exclude(rrule='').filter(
        status__in=EventStatusChoices.ACTIVE, start__lte=now,
    ).prefetch_related('occurrence_changes')
    for event in series:
        status = _series_status(event, now)
        if status:
            changes.append((event, status))
    return changes


def _series_status(event, now):
    """The status series `event` should move to at `now`, or None to leave it."""
    current = event.next_occurrence(now)
    if current is not None and current.is_running(now):
        if event.status != EventStatusChoices.IN_PROGRESS:
            return EventStatusChoices.IN_PROGRESS
    elif current is None:
        # Over, unless the last occurrence still has open tasks.
        return None if overrun(event, now) else EventStatusChoices.DONE
    elif event.status == EventStatusChoices.IN_PROGRESS:
        return _status_before_start(event)
    return None


def status_change(event, now):
    """
    The status `event` (as stored now) should move to at `now`, or None.
    The same rules as the queries in update_statuses(), for one event.
    """
    if event.status not in EventStatusChoices.ACTIVE or event.start is None or event.start > now:
        return None
    if event.rrule:
        status = _series_status(event, now)
    elif event.ongoing or (event.end is not None and event.end > now):
        # Started and not over (an ongoing event is never done until resolved).
        status = EventStatusChoices.IN_PROGRESS
    elif event.end is not None:
        # Ended: done, unless tasks are still open (overrun).
        status = None if overrun(event, now) else EventStatusChoices.DONE
    else:
        status = None
    return status if status != event.status else None


def _status_before_start(event):
    """
    The status a series had before this job last set it in progress (from
    its change log), for between occurrences. Planned when not known.
    """
    from django.contrib.contenttypes.models import ContentType

    from core.models import ObjectChange

    change = ObjectChange.objects.filter(
        changed_object_type=ContentType.objects.get_for_model(Event), changed_object_id=event.pk,
        user_name=SYSTEM_NAME, postchange_data__status=EventStatusChoices.IN_PROGRESS,
    ).order_by('-time').first()
    before = ((change and change.prechange_data) or {}).get('status')
    if before in (EventStatusChoices.PLANNED, EventStatusChoices.CONFIRMED):
        return before
    return EventStatusChoices.PLANNED


def _set_status(event, status, request, queue):
    """Save `status` on `event` with a change log entry, and queue its "updated" event for Event Rules."""
    event.snapshot()
    event.status = status
    # Tells signals.py the status changed on its own: no "Event changed" notice.
    event._calendar_auto_status = True
    event._changelog_message = _('The status was set automatically')
    event.save()
    # Without a signed-in user NetBox writes no change log itself: write it here, under SYSTEM_NAME.
    change = event.to_objectchange(ObjectChangeActionChoices.ACTION_UPDATE)
    change.user_name = SYSTEM_NAME
    change.request_id = request.id
    change.save()
    enqueue_event(queue, event, request, OBJECT_UPDATED)


def _longest_reminder():
    """The longest reminder of any event type or event, in minutes."""
    longest = 0
    for values in EventType.objects.values_list('reminders', flat=True):
        longest = max([longest, *(values or ())])
    for values in Event.objects.exclude(reminders=None).values_list('reminders', flat=True):
        longest = max([longest, *(values or ())])
    return longest


def _send_once(occurrence, kind, offset=0):
    """Send a notice unless it was sent before. Returns True when sent now."""
    try:
        with transaction.atomic():
            SentNotice.objects.create(
                event=occurrence.event, occurrence=occurrence.start, kind=kind, offset=offset,
            )
    except IntegrityError:
        return False
    notifications.notify(occurrence.event, kind, occurrence.start, occurrence.end, offset=offset or None)
    return True


def due_reminder(occurrence, now, grace):
    """
    The reminder (minutes before the start) due for `occurrence` right now, or None.

    A reminder stays due until the occurrence starts, so one missed while
    the worker was down or the host asleep still goes out late. Of several
    due at once only the latest (the fewest minutes) is sent: nobody needs
    "in a day" and "in an hour" together. A reminder whose time had passed
    before the event was even created is skipped, past the grace, so a
    new event doesn't send one right away; its "Event scheduled" notice
    already says when it starts.
    """
    if now >= occurrence.start:
        return None
    created = occurrence.event.created
    due = [
        offset for offset in occurrence.event.effective_reminders()
        if occurrence.start - timedelta(minutes=offset) <= now
        and (now < occurrence.start - timedelta(minutes=offset) + grace
             or created is None or occurrence.start - timedelta(minutes=offset) >= created)
    ]
    return min(due) if due else None


def due_notices(occurrence, now, grace):
    """[(kind, offset)] due for `occurrence` right now."""
    due = []
    offset = due_reminder(occurrence, now, grace)
    if offset is not None:
        due.append((NoticeChoices.REMINDER, offset))
    if occurrence.start <= now < occurrence.start + grace and now < occurrence.end:
        due.append((NoticeChoices.STARTED, 0))
    # An ongoing event's end only moves on with the days; it ends when resolved, never here.
    if occurrence.end <= now < occurrence.end + grace and not occurrence.event.ongoing:
        due.append((NoticeChoices.ENDED, 0))
    return due


def send_notices(now=None):
    """Send every reminder, start and end notice that is due. Returns how many were sent."""
    now = now or timezone.now()
    grace = _grace()
    update_statuses(now)
    ahead = timedelta(minutes=_longest_reminder())
    # Events waiting for approval in netbox-change-approval send nothing yet.
    events = Event.objects.exclude(status=EventStatusChoices.CANCELLED).exclude(
        pk__in=integrations.all_awaiting_approval(),
    ).filter(
        Q(rrule__gt='') | Q(end_q('gte', now - grace), start__lte=now + ahead),
    ).select_related('event_type', 'event_owner').prefetch_related('occurrence_changes')
    sent = 0
    for event in events:
        for occurrence in event.occurrences(now - grace, now + ahead + timedelta(minutes=1)):
            for kind, offset in due_notices(occurrence, now, grace):
                try:
                    sent += _send_once(occurrence, kind, offset)
                except JobTimeoutException:
                    raise
                except Exception:
                    logger.exception('Notice %s about event #%s failed', kind, event.pk)
    # Forgotten only when both sent and its occurrence are long past: a long
    # reminder is still due until the start, so it must be remembered till then.
    SentNotice.objects.filter(sent__lt=now - KEEP_SENT, occurrence__lt=now - KEEP_SENT).delete()
    return sent


@system_job(interval=5)
class CalendarNoticesJob(JobRunner):
    class Meta:
        name = 'Calendar reminders and notifications'

    def run(self, *args, **kwargs):
        count = send_notices()
        self.logger.info(f'Sent calendar notifications: {count}.')


@system_job(interval=60)
class CalendarSyncJob(JobRunner):
    class Meta:
        name = 'Calendar sync'

    def run(self, *args, **kwargs):
        from .sync import any_enabled, engine

        if not any_enabled():
            return
        count = engine.sync_all()
        self.logger.info(f'Synced calendar connections: {count}.')


@system_job(interval=60)
class ComplianceJob(JobRunner):
    class Meta:
        name = 'Calendar compliance rules'

    def run(self, *args, **kwargs):
        from .compliance import run_checks

        count = run_checks()
        self.logger.info(f'Objects that became non-compliant or are due soon: {count}.')


#: The registered system jobs, for watchdog.py.
SYSTEM_JOBS = [CalendarNoticesJob, CalendarSyncJob, ComplianceJob]
