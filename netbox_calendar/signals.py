"""
Notices about edits: an event scheduled, changed or cancelled, sent once
the database transaction commits (so a rolled back save tells nobody).

Saving an event with its links and people is many saves in one
transaction; they become one notice per event. A new event is
"scheduled" even when its links are added after it; an event whose status
becomes cancelled is "cancelled"; any other change to its time, title,
type, status, recurrence, links or people is "changed". A journal entry on the event, and a task assigned to someone
(who is told too), are "changed" as well. A notice about a journal entry
names who wrote it and carries its text; an entry saved with
`_calendar_quiet` set (the event page's "Don't send notification" box)
tells nobody.

Skipping, moving or bringing back one occurrence (OccurrenceChange) is
"changed" too: the notice names the occurrence and the reason, and the
event's journal gets an entry saying the same.

Who hears how: "scheduled" goes to everyone, the person who added the
event included, with e-mail. "Changed" is e-mailed only when the calendar
invite changes (title, time, recurrence, one occurrence, an event marked
ongoing or resolved); other changes go to the bell and Event Rules only.
"Cancelled" is e-mailed.

An ongoing event's end moves on by itself each day (models.ongoing_end());
that is never a change worth telling.

Deleting an event sends nothing: cancel it instead so people hear.

Any change to an event, its links, people or occurrences also queues a
push to connected outside calendars (sync/), once per transaction, after
the commit.

A new event waiting for approval in netbox-change-approval is held back:
no notices and no push until its create request is approved
(integrations.py), when it is told as "scheduled".
"""
import logging
import threading
from functools import partial

from django.db import transaction
from django.db.models import QuerySet
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

from extras.choices import JournalEntryKindChoices
from extras.models import JournalEntry

from . import integrations, notifications
from .choices import EventStatusChoices, NoticeChoices
from .models import Event, EventObject, EventPerson, EventTask, OccurrenceChange

# Changes to these fields are worth telling people about, and what each is called (notifications.CHANGE_LABELS).
WATCHED_FIELDS = {
    'title': 'title', 'event_type_id': 'details', 'status': 'status', 'start': 'time', 'end': 'time',
    'all_day': 'time', 'rrule': 'recurrence', 'impact': 'details', 'ongoing': 'ongoing',
}

# When one transaction makes several notices for an event, the first one in
# this list wins.
STRENGTH = (NoticeChoices.SCHEDULED, NoticeChoices.CANCELLED, NoticeChoices.CHANGED)

logger = logging.getLogger('netbox_calendar.notifications')

_state = threading.local()


def _pending():
    if not hasattr(_state, 'pending'):
        _state.pending = {}
    return _state.pending


def _changes():
    """{event pk: set of change names} waiting to be told in a Changed notice."""
    if not hasattr(_state, 'changes'):
        _state.changes = {}
    return _state.changes


def _also():
    """{event pk: users to tell besides the usual recipients} (new task assignees)."""
    if not hasattr(_state, 'also'):
        _state.also = {}
    return _state.also


def _journals():
    """{event pk: journal_info()} of the newest journal entry waiting to be told."""
    if not hasattr(_state, 'journals'):
        _state.journals = {}
    return _state.journals


def _occurrences():
    """{event pk: occurrence_info()} of the occurrence changes waiting to be told."""
    if not hasattr(_state, 'occurrences'):
        _state.occurrences = {}
    return _state.occurrences


def _invitees():
    """
    {event pk: {'added': {...}, 'removed': {...}}} of people added to or
    removed from the event, keyed by e-mail: (name, e-mail, user or None).
    """
    if not hasattr(_state, 'invitees'):
        _state.invitees = {}
    return _state.invitees


def _actor():
    from netbox.context import current_request

    request = current_request.get()
    user = getattr(request, 'user', None)
    return user if user is not None and user.is_authenticated else None


def _registered(pk):
    """Whether a commit callback for event `pk` is waiting in this transaction."""
    connection = transaction.get_connection()
    if not connection.in_atomic_block:
        return False
    return any(getattr(item[1], 'calendar_event', None) == pk for item in connection.run_on_commit)


def queue(pk, kind, occurrence=None, actor=None, changes=(), also=(), journal=None, invitees=None):
    """
    Send notice `kind` about event `pk` when the transaction commits.
    `occurrence` (notifications.occurrence_info()) names one occurrence
    that changed; the last one in a transaction is told. `actor`, who
    made the change, defaults to the signed-in user. `changes` names what
    changed (notifications.CHANGE_LABELS), `also` more users to tell.
    `journal` (notifications.journal_info()) is a new journal entry; the
    last one in a transaction is told. `invitees` is ('added' or
    'removed', _people_of()) for people put on or taken off the event.
    """
    pending = _pending()
    registered = _registered(pk)
    # Without a waiting callback, anything left here is from a rolled back transaction.
    if not registered:
        _occurrences().pop(pk, None)
        _journals().pop(pk, None)
        _changes().pop(pk, None)
        _also().pop(pk, None)
        _invitees().pop(pk, None)
    if invitees is not None:
        side, found = invitees
        _invitees().setdefault(pk, {'added': {}, 'removed': {}})[side].update(found)
    if occurrence is not None:
        _occurrences()[pk] = occurrence
    if journal is not None:
        _journals()[pk] = journal
    _changes().setdefault(pk, set()).update(changes)
    _also().setdefault(pk, {}).update((user.pk, user) for user in also)
    current = pending.get(pk) if registered else None
    if current is not None and STRENGTH.index(current) <= STRENGTH.index(kind):
        return
    pending[pk] = kind
    if not registered:
        callback = partial(_send, pk, actor or _actor())
        callback.calendar_event = pk
        transaction.on_commit(callback)


def _send(pk, actor):
    kind = _pending().pop(pk, None)
    occurrence = _occurrences().pop(pk, None)
    journal = _journals().pop(pk, None)
    changes = _changes().pop(pk, set())
    also = list(_also().pop(pk, {}).values())
    invitees = _invitees().pop(pk, None)
    if kind is None:
        return
    event = Event.objects.filter(pk=pk).select_related('event_type', 'event_owner').first()
    if event is None or integrations.awaiting_approval([pk]):
        # Deleted since, or waiting for approval: told once approved, if ever.
        return
    try:
        changed = kind == NoticeChoices.CHANGED
        notifications.notify(
            event, kind, actor=actor, occurrence=occurrence if changed else None,
            changes=sorted(changes) if changed else (),
            journal=journal if changed else None,
            # E-mail is for a new or cancelled event, and for changes to the calendar invite.
            email=not changed or bool(changes & set(notifications.INVITE_CHANGES)),
            # Whoever adds an event gets the invite too.
            tell_actor=kind == NoticeChoices.SCHEDULED,
            also=also,
        )
        if invitees and kind != NoticeChoices.SCHEDULED:
            # A new event's invite already went to everyone on it.
            _invite(event, invitees, actor)
    except Exception:
        logger.exception('Notice about event #%s failed', pk)


def _invite(event, invitees, actor):
    """E-mail the people added (the invite) and removed (a cancellation) in this transaction."""
    added, removed = invitees['added'], invitees['removed']
    # Removed and added again (a form saving its rows anew): no change for them.
    for email in set(added) & set(removed):
        del added[email], removed[email]

    def split(found):
        users = [user for _name, _email, user in found.values() if user is not None]
        contacts = [(name, email) for name, email, user in found.values() if user is None]
        return users, contacts

    if added or removed:
        notifications.invite_people(event, split(added), split(removed), actor)


def _people_of(person):
    """{e-mail: (name, e-mail, user or None)} of the people an EventPerson row stands for."""
    found = {}
    if not person.role.notify:
        return found  # Their role gets no notices, so no invite either.
    for user in person.users:
        if user.email:
            found[user.email.lower()] = (str(user), user.email, user)
    if person.contact_id and person.contact.email:
        found[person.contact.email.lower()] = (str(person.contact), person.contact.email, None)
    return found


@receiver(pre_save, sender=Event)
def remember_before(sender, instance, **kwargs):
    """Keep the stored values, to see after the save what changed."""
    if instance.pk:
        instance._calendar_before = Event.objects.filter(pk=instance.pk).values(*WATCHED_FIELDS).first()


@receiver(post_save, sender=Event)
def event_saved(sender, instance, created, raw=False, **kwargs):
    if raw or getattr(instance, '_calendar_quiet', False):
        return
    if created:
        queue(instance.pk, NoticeChoices.SCHEDULED)
        return
    before = getattr(instance, '_calendar_before', None) or {}
    changed = [name for name in WATCHED_FIELDS if before.get(name) != getattr(instance, name)]
    if 'ongoing' in changed or (instance.ongoing and before.get('ongoing')):
        # The end of an ongoing event moves by itself; marking one ongoing or resolving it says enough.
        changed = [name for name in changed if name != 'end']
    if not changed:
        return
    if 'status' in changed and instance.status == EventStatusChoices.CANCELLED:
        queue(instance.pk, NoticeChoices.CANCELLED)
    elif changed == ['status'] and getattr(instance, '_calendar_auto_status', False):
        # Set by the status job: the start and end notices tell people what happened.
        return
    elif changed != ['status'] or instance.status not in (EventStatusChoices.IN_PROGRESS, EventStatusChoices.DONE):
        # Moving to in progress or done is what the start and end notices are for.
        changes = {WATCHED_FIELDS[name] for name in changed}
        if 'ongoing' in changes and not instance.ongoing:
            changes = (changes - {'ongoing'}) | {'resolved'}
        queue(instance.pk, NoticeChoices.CHANGED, changes=changes)


def _deleting_event(origin):
    """
    Whether a delete was started on an event (or a queryset of events).

    Django deletes an event's links, people and occurrence changes before
    the event row itself, so their post_delete handlers still find the
    event in the database. The delete's `origin` tells the two apart.
    """
    if isinstance(origin, QuerySet):
        return origin.model is Event
    return isinstance(origin, Event)


@receiver(post_save, sender=EventObject)
@receiver(post_save, sender=EventPerson)
@receiver(post_delete, sender=EventObject)
@receiver(post_delete, sender=EventPerson)
def part_changed(sender, instance, raw=False, origin=None, **kwargs):
    if raw:
        return
    # A link removed because its event is being deleted: nothing to say.
    if _deleting_event(origin):
        return
    if Event.objects.filter(pk=instance.event_id).exists():
        invitees = None
        if sender is EventPerson and (kwargs.get('created') or kwargs.get('signal') is post_delete):
            invitees = ('added' if kwargs.get('created') else 'removed', _people_of(instance))
        queue(instance.event_id, NoticeChoices.CHANGED, changes={'objects' if sender is EventObject else 'people'},
              invitees=invitees)


@receiver(pre_save, sender=EventTask)
def remember_assignee(sender, instance, **kwargs):
    """Keep the stored assignee, to see after the save whether it changed."""
    instance._calendar_assignee = (
        EventTask.objects.filter(pk=instance.pk).values_list('assignee_id', flat=True).first() if instance.pk else None
    )


@receiver(post_save, sender=EventTask)
def task_saved(sender, instance, raw=False, **kwargs):
    """A task given to someone (new, or another assignee): tell them, and those notified about the event."""
    if raw or instance.assignee_id is None or instance.assignee_id == getattr(instance, '_calendar_assignee', None):
        return
    queue(instance.event_id, NoticeChoices.CHANGED, changes={'task_assigned'}, also=[instance.assignee])


@receiver(post_save, sender=JournalEntry)
def journal_saved(sender, instance, created, raw=False, **kwargs):
    """
    A new journal entry on an event: a Changed notice, to the bell only,
    naming who wrote it. Not for a quiet one (`_calendar_quiet`).
    """
    if raw or not created or getattr(instance, '_calendar_quiet', False):
        return
    if instance.assigned_object_type.model_class() is not Event:
        return
    if Event.objects.filter(pk=instance.assigned_object_id).exists():
        queue(
            instance.assigned_object_id, NoticeChoices.CHANGED, changes={'journal'},
            journal=notifications.journal_info(instance),
        )


def _journal(event, info, actor):
    """
    A journal entry on the event saying what happened to the occurrence,
    and why. Quiet: the occurrence notice says the same.
    """
    entry = JournalEntry(
        assigned_object=event, created_by=actor,
        kind=JournalEntryKindChoices.KIND_INFO if info['action'] == notifications.RESTORED
        else JournalEntryKindChoices.KIND_WARNING,
        comments=f"{info['text']}. Reason: {info['reason']}",
    )
    entry._calendar_quiet = True
    entry.save()


@receiver(post_save, sender=OccurrenceChange)
def occurrence_saved(sender, instance, raw=False, **kwargs):
    if raw:
        return
    action = notifications.SKIPPED if instance.is_skipped else notifications.MOVED
    info = notifications.occurrence_info(instance, action)
    _journal(instance.event, info, _actor())
    queue(instance.event_id, NoticeChoices.CHANGED, info, changes={'occurrence'})


@receiver(post_delete, sender=OccurrenceChange)
def occurrence_restored(sender, instance, origin=None, **kwargs):
    # Deleted along with its event: nothing to say. Writing a journal entry
    # here would leave it pointing at the deleted event, which breaks its page.
    if _deleting_event(origin):
        return
    event = Event.objects.filter(pk=instance.event_id).first()
    if event is None:
        return
    instance.event = event
    # The reason for bringing it back is the change log message (set by the page and the API).
    info = notifications.occurrence_info(instance, notifications.RESTORED, instance._changelog_message or '')
    _journal(event, info, _actor())
    queue(event.pk, NoticeChoices.CHANGED, info, changes={'occurrence'})


#
# Calendar sync
#

def _sync_pending():
    if not hasattr(_state, 'sync'):
        _state.sync = set()
    return _state.sync


def _sync_registered():
    connection = transaction.get_connection()
    return connection.in_atomic_block and any(
        getattr(item[1], 'calendar_sync', False) for item in connection.run_on_commit
    )


def queue_sync(pk):
    """Push event `pk` to connected calendars once the transaction commits."""
    from .sync import any_enabled

    if not any_enabled():
        return
    pending = _sync_pending()
    if not _sync_registered():
        # Anything left over is from a rolled back transaction.
        pending.clear()
        callback = partial(_send_sync)
        callback.calendar_sync = True
        transaction.on_commit(callback)
    pending.add(pk)


def _send_sync():
    pending = _sync_pending()
    # Events waiting for approval are pushed once approved.
    event_ids = sorted(set(pending) - integrations.awaiting_approval(pending))
    pending.clear()
    if not event_ids:
        return
    from .models import CalendarConnection
    from .sync import engine

    if not CalendarConnection.objects.exists():
        return
    try:
        engine.enqueue('sync_events', event_ids)
    except Exception:
        logger.exception('Queueing the calendar sync of events %s failed', event_ids)


@receiver(post_save, sender=Event)
@receiver(post_delete, sender=Event)
def event_sync(sender, instance, raw=False, **kwargs):
    if not raw:
        queue_sync(instance.pk)


@receiver(post_save, sender=EventObject)
@receiver(post_save, sender=EventPerson)
@receiver(post_save, sender=OccurrenceChange)
@receiver(post_delete, sender=EventObject)
@receiver(post_delete, sender=EventPerson)
@receiver(post_delete, sender=OccurrenceChange)
def part_sync(sender, instance, raw=False, **kwargs):
    if not raw:
        queue_sync(instance.event_id)
