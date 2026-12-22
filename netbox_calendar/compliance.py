"""
Compliance rules: "devices with role UPS must have an Upgrade event
every year".

A rule's links pick devices and VMs the way an event's do (lookup.Targets).
For each of them, check() finds the latest occurrence that has started and
the next one planned, among events of the rule's types that concern it
(cancelled events and skipped occurrences don't count), and gives it a
status:

- Compliant: the last one is less than the interval ago, and either the
  due date (last + interval) is more than warn_days away or the next one
  is planned before it.
- Due soon: compliant, but the due date is within warn_days and nothing is
  planned before it.
- Planned: not compliant (never had one, or the due date has passed), but
  one is planned within the next interval.
- Not compliant: nothing recent and nothing planned.

The background job (jobs.ComplianceJob) checks enabled rules every hour,
keeps each object's status on the rule (ComplianceRule.states), and sends
one notice per rule listing the objects that newly became "Due soon" or
"Not compliant" (notify()).
"""
import logging
from dataclasses import dataclass, field
from datetime import datetime

from django.contrib.contenttypes.models import ContentType
from django.utils import formats, timezone
from django.utils.translation import gettext as _
from rq.timeouts import JobTimeoutException

from core.models import ObjectType
from extras.events import EventContext, flush_events
from extras.models import Notification

from . import integrations
from .choices import ComplianceStatusChoices as Status
from .choices import EventStatusChoices
from .event_types import COMPLIANCE
from .lookup import Targets, affected_devices, affected_vms, load_links
from .models import ComplianceRule, Event
from .plugin_settings import get_setting, on

logger = logging.getLogger('netbox_calendar.compliance')

#: Order of the statuses in the rule page's table: worst first.
ORDER = {Status.MISSING: 0, Status.DUE: 1, Status.PLANNED: 2, Status.OK: 3}


@dataclass
class Row:
    """Where one device or VM stands against a rule."""
    obj: object
    last: datetime = None
    last_event: Event = None
    next: datetime = None
    next_event: Event = None
    due: datetime = None
    status: str = Status.MISSING
    # The content type id and pk, as kept in ComplianceRule.states.
    key: str = field(default='')

    @property
    def overdue(self):
        return self.due is not None and self.due <= timezone.now()

    def get_status_color(self):
        return Status.colors.get(self.status)

    def get_status_display(self):
        return dict(Status)[self.status]


def object_key(obj):
    """"<content type id>:<pk>", the key of an object in ComplianceRule.states."""
    return f'{ContentType.objects.get_for_model(obj).pk}:{obj.pk}'


def covered(rule):
    """The devices and VMs a rule covers, as two querysets."""
    targets = Targets(rule)
    return affected_devices(rule, targets), affected_vms(rule, targets)


def status_of(row, rule, now):
    """The status of a row whose last and next are filled in."""
    if row.last is not None:
        row.due = row.last + rule.interval
    if row.due is not None and row.due > now:
        planned_in_time = row.next is not None and row.next <= row.due
        warn = rule.warn_days and (row.due - now).days < rule.warn_days
        return Status.DUE if warn and not planned_in_time else Status.OK
    return Status.PLANNED if row.next is not None else Status.MISSING


def check(rule, now=None):
    """
    Every device and VM the rule covers, as Rows, worst first. Events of
    the rule's types are looked at from two intervals back (so the last one
    of an overdue object still shows) to one interval ahead.
    """
    now = now or timezone.now()
    devices, vms = covered(rule)
    rows = {}
    for obj in list(devices.select_related('role', 'site')) + list(vms.select_related('role', 'site')):
        rows[(type(obj), obj.pk)] = Row(obj=obj, key=object_key(obj))
    if not rows:
        return []

    after = now - rule.interval - rule.interval
    before = now + rule.interval
    device_pks = {pk for model, pk in rows if model is devices.model}
    vm_pks = {pk for model, pk in rows if model is vms.model}
    events = Event.objects.filter(
        event_type__in=rule.event_types.all(), start__lt=before,
    ).exclude(status=EventStatusChoices.CANCELLED).exclude(
        # Not yet approved: it may never happen, so it doesn't count as planned.
        pk__in=integrations.all_awaiting_approval(),
    ).prefetch_related('occurrence_changes')

    for event in load_links(events):
        found = event.occurrences(after, before)
        if not found:
            continue
        last = max((o for o in found if o.start <= now), default=None, key=lambda o: o.start)
        upcoming = min((o for o in found if o.start > now), default=None, key=lambda o: o.start)
        # Which of the rule's objects this event concerns, in two queries.
        targets = Targets(event)
        hit = []
        if device_pks:
            hit += [(devices.model, pk) for pk in
                    affected_devices(event, targets).filter(pk__in=device_pks).values_list('pk', flat=True)]
        if vm_pks:
            hit += [(vms.model, pk) for pk in
                    affected_vms(event, targets).filter(pk__in=vm_pks).values_list('pk', flat=True)]
        for key in hit:
            row = rows[key]
            if last is not None and (row.last is None or last.start > row.last):
                row.last, row.last_event = last.start, event
            if upcoming is not None and (row.next is None or upcoming.start < row.next):
                row.next, row.next_event = upcoming.start, event

    for row in rows.values():
        row.status = status_of(row, rule, now)
    return sorted(rows.values(), key=lambda row: (ORDER[row.status], str(row.obj)))


#
# The background check and its notice
#

def recipients(rule):
    """Active users to tell: the rule's users and its group's members."""
    users = {user.pk: user for user in rule.notify_users.all()}
    if rule.notify_group_id:
        users.update({user.pk: user for user in rule.notify_group.users.all()})
    return [user for user in users.values() if user.is_active]


def _date(value):
    return formats.date_format(timezone.localtime(value), 'SHORT_DATE_FORMAT') if value else None


def notice_data(rule, rows):
    """The data Event Rules get (and the text the bell links to)."""
    base = (get_setting('netbox_url', '') or '').rstrip('/')
    missing = [row for row in rows if row.status == Status.MISSING]
    due = [row for row in rows if row.status == Status.DUE]
    parts = []
    if missing:
        parts.append(_('{count} not compliant').format(count=len(missing)))
    if due:
        parts.append(_('{count} due soon').format(count=len(due)))
    message = _('{rule}: {parts}. The rule requires {types} {interval}.').format(
        rule=rule.name, parts=', '.join(parts),
        types=' / '.join(str(event_type) for event_type in rule.event_types.all()), interval=rule.interval_text,
    )
    return {
        'message': message,
        'rule': {'id': rule.pk, 'name': rule.name, 'url': base + rule.get_absolute_url()},
        'objects': [{
            'name': str(row.obj),
            'type': row.obj._meta.label_lower,
            'id': row.obj.pk,
            'url': base + row.obj.get_absolute_url(),
            'status': row.status,
            'last': _date(row.last),
            'due': _date(row.due),
        } for row in rows],
    }


def notify(rule, rows):
    """One bell notification per user (replacing their earlier one about the rule) and Event Rules."""
    data = notice_data(rule, rows)
    content_type = ContentType.objects.get_for_model(rule)
    if on('notifications'):
        for user in recipients(rule):
            Notification.objects.filter(object_type=content_type, object_id=rule.pk, user=user).delete()
            Notification.objects.create(
                user=user, object_type=content_type, object_id=rule.pk, event_type=COMPLIANCE,
            )
    try:
        flush_events([EventContext(
            object_type=ObjectType.objects.get_for_model(rule), object_id=rule.pk, object=rule,
            event_type=COMPLIANCE, snapshots=None, user=None, data=data,
        )])
    except JobTimeoutException:
        raise
    except Exception:
        logger.exception('Event rules for compliance rule #%s failed', rule.pk)
    return data


def run_checks(now=None):
    """
    Check every enabled rule, keep each object's status, and notify about
    objects whose status became "Due soon" or "Not compliant" since the last
    check. Returns how many objects were notified about.
    """
    now = now or timezone.now()
    told = 0
    for rule in ComplianceRule.objects.filter(enabled=True).prefetch_related('event_types', 'notify_users'):
        try:
            rows = check(rule, now)
        except JobTimeoutException:
            raise
        except Exception:
            logger.exception('Compliance rule #%s could not be checked', rule.pk)
            continue
        before = rule.states or {}
        worse = [row for row in rows if row.status in Status.NOTIFY and before.get(row.key) != row.status]
        if worse:
            notify(rule, worse)
            told += len(worse)
        # update(): bookkeeping, not a change to log or send to Event Rules.
        ComplianceRule.objects.filter(pk=rule.pk).update(states={row.key: row.status for row in rows}, checked=now)
    return told

