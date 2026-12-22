"""
Telling people about events: NetBox's own notifications (the bell), a
NetBox event that Event Rules can turn into an e-mail, Teams message or any
other webhook, and optionally a direct e-mail with a calendar invite.

What is sent about is set per event type (EventType.notify_on): an event
scheduled, changed or cancelled (signals.py, after the database commit),
and reminders, starts and ends (jobs.py, the background job). Skipping,
moving or bringing back one occurrence is a change; the notice names the
occurrence and the reason.

Who hears is also set per event type: the owner, people on the event whose
role is notified, a NetBox group, users subscribed to an object the event
concerns, and contacts assigned to one (e-mail only). Those objects are the
included links and the affected devices and VMs; excluded ones are left out. Whoever made a change
is not told about their own change.
"""
import logging
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.mail import EmailMultiAlternatives
from django.utils import formats, timezone
from django.utils.translation import gettext as _
from rq.timeouts import JobTimeoutException

from core.models import ObjectType
from extras.events import EventContext, flush_events
from extras.models import Notification, Subscription
from tenancy.models import ContactAssignment

from . import ical, message_template, recurrence
from .choices import NoticeChoices
from .event_types import EVENT_TYPES
from .lookup import Targets, affected_devices, affected_vms, describe, linked_objects
from .models import EventObject, display_name
from .plugin_settings import get_setting, on

logger = logging.getLogger('netbox_calendar.notifications')

def person(user):
    """A user as webhook data."""
    if user is None:
        return None
    return {
        'id': user.pk,
        'username': user.username,
        'name': display_name(user),
        'email': user.email or '',
    }


#: At most this many affected devices (and as many VMs) are listed in a notice, or looked up for subscribers and
#: contacts.
DEVICES_LISTED = 50
DEVICES_LOOKED_UP = 500


def _linked_objects(event):
    # Included links; a link to a deleted object comes back as its EventObject: left out.
    objects, _total = linked_objects(event, limit=50)
    return [obj for obj in objects if not isinstance(obj, EventObject)]


def _concerned_objects(event):
    """The included objects and the affected devices and VMs, for subscribers and contacts."""
    objects = _linked_objects(event)
    seen = {(type(obj), obj.pk) for obj in objects}
    for found in (affected_devices(event), affected_vms(event)):
        for obj in found[:DEVICES_LOOKED_UP]:
            if (type(obj), obj.pk) not in seen:
                objects.append(obj)
    return objects


def _object(obj):
    """An object as webhook data."""
    return {
        'type': obj._meta.label_lower, 'id': obj.pk, 'name': str(obj),
        'link': ical.absolute_url(obj.get_absolute_url()) if hasattr(obj, 'get_absolute_url') else '',
    }


def _may_view(user, event):
    """Whether `user` may open `event`."""
    from .models import Event  # Here, as the other models are imported above.

    return user.is_active and Event.objects.restrict(user, 'view').filter(pk=event.pk).exists()


def recipients(event, actor=None):
    """
    (users, contacts) to tell about `event`: active users, and
    (name, e-mail) of contacts and people without a NetBox account.
    `actor` (who made the change) is left out.
    """
    event_type = event.event_type
    users, contacts = [], []
    if event_type.notify_owner and event.event_owner is not None:
        users.append(event.event_owner)
    if event_type.notify_people:
        for row in event.people.select_related('role', 'user', 'group', 'contact'):
            if not row.role.notify:
                continue
            if row.user_id or row.group_id:
                # A group stands for all its members.
                users += row.users
            elif row.contact.email:
                contacts.append((str(row.contact), row.contact.email))
    # The notify group and object subscribers are not on the event: they hear
    # only about events they may view, as a notice carries the event's details.
    outsiders = []
    if event_type.notify_group_id:
        outsiders += list(event_type.notify_group.users.all())
    if event_type.notify_subscribers or event_type.notify_contacts:
        objects = _concerned_objects(event)
        keys = [(ContentType.objects.get_for_model(obj), obj.pk) for obj in objects]
        if event_type.notify_subscribers:
            for content_type, pk in keys:
                outsiders += [row.user for row in Subscription.objects.filter(
                    object_type=content_type, object_id=pk,
                ).select_related('user')]
        if event_type.notify_contacts:
            for content_type, pk in keys:
                for row in ContactAssignment.objects.filter(
                    object_type=content_type, object_id=pk,
                ).select_related('contact'):
                    if row.contact.email:
                        contacts.append((str(row.contact), row.contact.email))

    users += [user for user in outsiders if _may_view(user, event)]

    unique_users, seen = [], set()
    for user in users:
        if user.pk in seen or not user.is_active or (actor is not None and user.pk == actor.pk):
            continue
        seen.add(user.pk)
        unique_users.append(user)
    taken = {user.email.lower() for user in unique_users if user.email}
    unique_contacts = []
    for name, email in contacts:
        if email.lower() not in taken:
            taken.add(email.lower())
            unique_contacts.append((name, email))
    return unique_users, unique_contacts


#: What a Changed notice says changed, by the names signals.py collects.
CHANGE_LABELS = {
    'title': _('title'),
    'time': _('time'),
    'recurrence': _('recurrence'),
    'occurrence': _('one occurrence'),
    'status': _('status'),
    'details': _('type or impact'),
    'objects': _('objects'),
    'people': _('people'),
    'journal': _('journal entry'),
    'task_assigned': _('task assigned'),
    'ongoing': _('marked ongoing'),
    'resolved': _('resolved'),
}

#: Changes that change the calendar invite: only these are e-mailed.
INVITE_CHANGES = ('title', 'time', 'recurrence', 'occurrence', 'ongoing', 'resolved')


#: Django format characters that start the time part of a date-time format.
_TIME_CHARS = set('aABfgGhHiPsu')


def time_part(fmt):
    """
    The time part of a date-time format string: "H:i" from "d.m.Y H:i".

    A same-day end time is shown with this, so it reads like the start
    ("12:00 - 13:00") rather than in Django's TIME_FORMAT ("1 p.m."). Falls
    back to TIME_FORMAT when the format has no time part.
    """
    escaped = False
    for index, char in enumerate(fmt):
        if escaped:
            escaped = False
        elif char == '\\':
            escaped = True
        elif char in _TIME_CHARS:
            return fmt[index:]
    return formats.get_format('TIME_FORMAT')


def when_text(event, start, end):
    """"4 Nov 2026 22:00 - 23:30", dates only for all-day events, "... - ongoing" for an ongoing one."""
    start, end = timezone.localtime(start), timezone.localtime(end)
    if event.ongoing:
        first = formats.date_format(start, 'DATE_FORMAT' if event.all_day else 'DATETIME_FORMAT')
        return _('{start} - ongoing').format(start=first)
    if event.all_day:
        last = timezone.localtime(end - timedelta(seconds=1)).date()
        first = start.date()
        if first == last:
            return formats.date_format(first)
        return f'{formats.date_format(first)} - {formats.date_format(last)}'
    if start.date() == end.date():
        # Same day: the end as just a time, in the same format as the start.
        end_format = time_part(formats.get_format('DATETIME_FORMAT'))
        return f'{formats.date_format(start, "DATETIME_FORMAT")} - {formats.date_format(end, end_format)}'
    return f'{formats.date_format(start, "DATETIME_FORMAT")} - {formats.date_format(end, "DATETIME_FORMAT")}'


#: What can happen to one occurrence (occurrence_info()).
SKIPPED, MOVED, RESTORED = 'skipped', 'moved', 'restored'


def _moment_text(event, value):
    value = timezone.localtime(value)
    return formats.date_format(value, 'DATE_FORMAT' if event.all_day else 'DATETIME_FORMAT')


def occurrence_info(change, action, reason=None):
    """
    What happened to one occurrence, as notice data: `action` is SKIPPED,
    MOVED or RESTORED; `reason` defaults to the change's own reason.
    """
    event = change.event
    original = _moment_text(event, change.original_start)
    if action == MOVED:
        text = _('The occurrence of {original} was moved to {when}').format(
            original=original, when=when_text(event, change.start, change.end),
        )
    elif action == RESTORED:
        text = _('The original time of the occurrence of {original} was restored').format(original=original)
    else:
        text = _('The occurrence of {original} was skipped').format(original=original)
    return {
        'action': action,
        'original_start': change.original_start.isoformat(),
        'start': change.start.isoformat() if action == MOVED else None,
        'end': change.end.isoformat() if action == MOVED else None,
        'reason': change.reason if reason is None else reason,
        'text': str(text),
    }


#: A journal entry's text in a notice is cut to this many characters.
JOURNAL_TEXT_LENGTH = 1000


def journal_info(entry):
    """A new journal entry on an event, as notice data."""
    text = entry.comments or ''
    if len(text) > JOURNAL_TEXT_LENGTH:
        text = text[:JOURNAL_TEXT_LENGTH - 1].rstrip() + '\u2026'
    return {
        'id': entry.pk,
        'kind': entry.kind,
        'text': text,
        'by': person(entry.created_by),
        'link': ical.absolute_url(entry.get_absolute_url()),
    }


def notice_text(kind, changes=(), journal=None):
    """
    What the notice says happened: the event type's text ("Event changed"),
    or "Journal entry added by <name>" when a journal entry is all that changed.
    """
    if journal is not None and set(changes) == {'journal'}:
        name = (journal['by'] or {}).get('name')
        if name:
            return str(_('Journal entry added by {name}').format(name=name))
        return str(_('Journal entry added'))
    return str(EVENT_TYPES[kind][1])


def occurrence_times(event, info):
    """(start, end) a notice about one occurrence is about: the new times of a moved one."""
    if info['action'] == MOVED:
        return datetime.fromisoformat(info['start']), datetime.fromisoformat(info['end'])
    start = datetime.fromisoformat(info['original_start'])
    return start, recurrence.occurrence_end(event, start)


def event_data(event, kind, users, contacts, start, end, actor=None, offset=None, occurrence=None,
               changes=(), journal=None):
    """
    Everything a message about the notice needs, for Event Rules
    (conditions) and webhook body templates ({{ data.<key> }}).
    `occurrence` is occurrence_info() for a notice about one occurrence,
    `journal` journal_info() for one about a new journal entry.
    """
    data, _context = _data_and_context(
        event, kind, users, contacts, start, end, actor, offset, occurrence, changes, journal,
    )
    return data


def _data_and_context(event, kind, users, contacts, start, end, actor, offset, occurrence,
                      changes=(), journal=None):
    """event_data(), and the variables the message templates get (message_template.py)."""
    targets = Targets(event)
    objects = _linked_objects(event)
    objects_text = describe(event, targets)
    devices = list(affected_devices(event, targets).order_by('name')[:DEVICES_LISTED])
    vms = list(affected_vms(event, targets).order_by('name')[:DEVICES_LISTED])
    link = ical.absolute_url(event.get_absolute_url())
    notice = notice_text(kind, changes, journal)
    context = {
        'notice': notice,
        'title': event.title,
        'event_type': event.event_type.name,
        'status': str(event.get_status_display()),
        'impact': str(event.get_impact_display()) if event.impact != 'none' else '',
        # All-day events: dates only, and {end} is the last day, not the midnight after it.
        'start': _moment_text(event, start),
        'end': str(_('ongoing')) if event.ongoing else
        _moment_text(event, end - timedelta(seconds=1) if event.all_day else end),
        'when': when_text(event, start, end),
        'objects': objects_text,
        'owner': (person(event.event_owner) or {}).get('name', ''),
        'by': (person(actor) or {}).get('name', ''),
        'link': link,
        'comment': event.description,
        'occurrence': occurrence['text'] if occurrence else '',
        'reason': occurrence['reason'] if occurrence else '',
        'journal': journal['text'] if journal else '',
    }
    emails = [user.email for user in users if user.email] + [email for _name, email in contacts]
    # One short line on top of the title, like netbox-change-approval's
    # `detail`, so one body template can serve both plugins.
    detail = f"{context['when']}, by {context['by']}" if context['by'] else context['when']
    data = {
        'message': message_template.render(get_setting('message'), context),
        'notice': kind,
        'event': notice,
        'id': event.pk,
        'display': str(event),
        'detail': detail,
        'title': event.title,
        'event_type': event.event_type.name,
        'status': event.status,
        'impact': event.impact,
        'start': start.isoformat(),
        'end': end.isoformat(),
        'when': context['when'],
        'all_day': event.all_day,
        'recurrence': event.recurrence_text(),
        'reminder_minutes': offset,
        # A skipped, moved or brought back occurrence, with the reason; None otherwise.
        'occurrence': occurrence,
        # A new journal entry (text, kind, who wrote it); None otherwise.
        'journal': journal,
        'link': link,
        'url': event.get_absolute_url(),
        # What the event concerns: in words, the included objects, the excluded ones and the affected devices and VMs.
        'objects_text': objects_text,
        'objects': [_object(obj) for obj in objects],
        'excluded': [_object(obj) for obj in targets.excluded],
        'devices': [_object(device) for device in devices],
        'vms': [_object(vm) for vm in vms],
        'owner': person(event.event_owner),
        'people': [
            {'role': row.role.name, 'name': row.person_name, 'email': row.email}
            for row in event.people.select_related('role', 'user', 'group', 'contact')
        ],
        'by': person(actor),
        'recipients': [person(user) for user in users],
        'contacts': [{'name': name, 'email': email} for name, email in contacts],
        'recipient_emails': ';'.join(emails),
    }
    return data, context


def notify(event, kind, start=None, end=None, actor=None, offset=None, occurrence=None,
           changes=(), email=True, tell_actor=False, also=(), journal=None):
    """
    Send notice `kind` (a NoticeChoices value) about `event`, or about one
    occurrence of it (`start`, `end`), if its event type asks for it.
    `occurrence` is occurrence_info() when one occurrence was skipped,
    moved or brought back. Returns the number of people told.

    `changes` names what changed for a Changed notice (CHANGE_LABELS).
    `email` False leaves the e-mail out (the bell and Event Rules still
    run): e-mail is for what changes the calendar invite. `tell_actor`
    tells whoever made the change too, and `also` are more users to tell,
    such as a task's new assignee. `journal` is journal_info() of a new
    journal entry.
    """
    if kind not in (event.event_type.notify_on or ()):
        return 0
    if occurrence and start is None:
        start, end = occurrence_times(event, occurrence)
    start = start or event.start
    end = end or event.end
    users, contacts = recipients(event, None if tell_actor else actor)
    known = {user.pk for user in users}
    for user in also:
        if user.pk not in known and user.is_active and (tell_actor or actor is None or user.pk != actor.pk):
            known.add(user.pk)
            users.append(user)
    data, context = _data_and_context(
        event, kind, users, contacts, start, end, actor, offset, occurrence, changes, journal,
    )
    data['changes'] = [str(CHANGE_LABELS.get(name, name)) for name in changes]
    if users and on('notifications'):
        _bell(event, kind, users)
    # Event Rules run even when nobody is told directly, such as for a
    # webhook that posts every event to a team channel.
    _fire_event(event, kind, data, actor)
    if email and (users or contacts) and on('direct_email') and event.event_type.send_email:
        # An ongoing event has no end to put in a calendar: its e-mails (the resolve one too) carry no invite.
        invite = not event.ongoing and 'resolved' not in changes
        send_email(event, data, context, users, contacts, invite=invite)
    return len(users) + len(contacts)


def invite_people(event, added, removed, actor=None):
    """
    Tell people added to or removed from an event after it was scheduled:
    the added get the invite (as a new event would), the removed a
    cancellation of it, so their calendar doesn't keep a meeting that no
    longer updates. Only they are e-mailed; the others get the usual
    Changed bell. `added` and `removed` are (users, contacts) as
    recipients() gives them. Someone still on the event another way (the
    owner, another role or group) gets no cancellation.
    """
    event_type = event.event_type
    if not (on('direct_email') and event_type.send_email and event_type.notify_people):
        return
    notify_on = event_type.notify_on or ()
    users, contacts = recipients(event)
    staying = {user.email.lower() for user in users if user.email} | {email.lower() for _name, email in contacts}

    def addressed(pair, keep):
        users, contacts = pair
        return ([user for user in users if user.is_active and user.email and keep(user.email.lower())],
                [(name, email) for name, email in contacts if keep(email.lower())])

    # The ongoing have no end to put in a calendar: their e-mail carries no invite.
    invite = not event.ongoing
    new_users, new_contacts = addressed(added, lambda email: email in staying)
    if (new_users or new_contacts) and NoticeChoices.SCHEDULED in notify_on:
        data, context = _data_and_context(
            event, NoticeChoices.SCHEDULED, new_users, new_contacts, event.start, event.end, actor, None, None,
        )
        send_email(event, data, context, new_users, new_contacts, invite=invite)

    gone_users, gone_contacts = addressed(removed, lambda email: email not in staying)
    if gone_users or gone_contacts:
        data, context = _data_and_context(
            event, NoticeChoices.CHANGED, gone_users, gone_contacts, event.start, event.end, actor, None, None,
            changes=('people',),
        )
        context['notice'] = data['event'] = str(_('Removed from event'))
        send_email(event, data, context, gone_users, gone_contacts, invite=invite, method='CANCEL',
                   sequence=ical.sequence_now(event))


def _bell(event, kind, users):
    """A NetBox notification for each user, replacing their earlier one about the event."""
    content_type = ContentType.objects.get_for_model(event)
    for user in users:
        Notification.objects.filter(object_type=content_type, object_id=event.pk, user=user).delete()
        Notification.objects.create(
            user=user, object_type=content_type, object_id=event.pk, event_type=EVENT_TYPES[kind][0],
        )


def _fire_event(event, kind, data, actor):
    """Run NetBox Event Rules for this notice (webhooks, scripts, ...)."""
    try:
        context = EventContext(
            object_type=ObjectType.objects.get_for_model(event),
            object_id=event.pk,
            object=event,
            event_type=EVENT_TYPES[kind][0],
            snapshots=None,
            user=actor or event.event_owner,
            data=data,
        )
        flush_events([context])
    except JobTimeoutException:
        raise
    except Exception:
        logger.exception('Event rules for event #%s failed', event.pk)


def send_email(event, data, context, users, contacts, invite=True, method=None, sequence=None):
    """
    E-mail the notice through NetBox's EMAIL settings, with the event as a
    calendar invite (a cancelled event as a cancellation), so it lands in
    Outlook as a meeting; `invite` False leaves the invite out. Subject and
    body come from their own templates (email_subject, email_body), not
    the webhook message.

    What the event concerns and where it happens are written per reader: a
    NetBox user's e-mail names only objects and places they may view
    (lookup.describe(), Event.where_text()). Readers who see the same texts
    share one message. Contacts have no NetBox account; they
    get the text as it is in the webhook data, as they were put on the event
    or on one of its objects on purpose.
    """
    addresses = [(display_name(user), user.email) for user in users if user.email]
    addresses += list(contacts)
    if not addresses:
        return
    method = method or ('CANCEL' if event.status == 'cancelled' else 'REQUEST')
    organizer = None
    if event.event_owner is not None and event.event_owner.email:
        organizer = (display_name(event.event_owner), event.event_owner.email)

    # {(objects text, places text): [(name, e-mail)]}, in the order of `addresses`.
    groups = {}
    targets = Targets(event)
    for user in users:
        if user.email:
            texts = (describe(event, targets, user=user), event.where_text(user))
            groups.setdefault(texts, []).append((display_name(user), user.email))
    for name, email in contacts:
        groups.setdefault((data['objects_text'], event.where_text()), []).append((name, email))

    for (objects_text, where_text), to in groups.items():
        reader_context = {**context, 'objects': objects_text}
        subject = message_template.render(get_setting('email_subject'), reader_context, message_template.EMAIL_SUBJECT)
        # A header must be one line.
        subject = ' '.join(subject.split())[:250]
        body = message_template.render(get_setting('email_body'), reader_context, message_template.EMAIL_BODY)
        message = EmailMultiAlternatives(
            subject=subject, body=body, from_email=settings.SERVER_EMAIL, to=[email for _name, email in to],
        )
        if invite:
            text = ical.calendar(
                [event], name=event.title, method=method, attendees=addresses, organizer=organizer,
                describe=lambda _event, text=objects_text: text, where=lambda _event, text=where_text: text,
                sequence=sequence,
            )
            message.attach('event.ics', text, f'text/calendar; method={method}; charset=UTF-8')
        try:
            message.send()
        except JobTimeoutException:
            raise
        except Exception:
            logger.exception('The email about event #%s could not be sent', event.pk)
