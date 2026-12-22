"""What the event page shows besides the event itself: scope, conflicts, tasks, journal and live updates."""
import hashlib
from datetime import datetime

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.http import Http404
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext as _

from extras.models import JournalEntry

from .. import forms, plugin_settings, recurrence
from ..choices import TaskListChoices
from ..lookup import DEVICE_MATCHES, affected_devices, affected_vms, filtered_objects, hidden_links, may_view_type
from ..models import Event, TaskCompletion, end_q, occurrence_key
from ..permissions import can_edit


def _same_targets(event, other, devices, vms):
    """Whether two events concern a same object: one picked by both, or a device or VM both affect."""
    keys = set(event.links.filter(exclude=False).values_list('object_type_id', 'object_id'))
    shared = other.links.filter(exclude=False).values_list('object_type_id', 'object_id', 'object_type__app_label',
                                                           'object_type__model')
    for type_id, object_id, app_label, model in shared:
        # A shared site or role alone is no clash: their devices are compared below.
        if (type_id, object_id) in keys and f'{app_label}.{model}' not in DEVICE_MATCHES:
            return True
    return devices.filter(pk__in=affected_devices(other).values('pk')).exists() \
        or vms.filter(pk__in=affected_vms(other).values('pk')).exists()


def conflicts(event, user):
    """
    [(other event, occurrence)] overlapping this event's next occurrence
    on a shared object: one both pick, or a device or VM both affect.
    """
    if not plugin_settings.on('conflict_warnings'):
        return []
    occurrence = event.next_occurrence()
    if occurrence is None:
        return []
    devices, vms = affected_devices(event), affected_vms(event)
    # Candidates: every event that may run at the same time, whatever way it
    # names its objects (picked, by site, role or tag, or by a filter), so
    # two clashing events warn about each other. _same_targets() decides.
    # A series is a candidate once started and not done; its occurrences are
    # checked below (in memory), and only those overlapping in time cost queries.
    at_the_time = Q(rrule='', start__lt=occurrence.end) & end_q('gt', occurrence.start) \
        | (~Q(rrule='') & Q(start__lt=occurrence.end))
    others = Event.objects.restrict(user, 'view').exclude(pk=event.pk).exclude(status__in=('cancelled', 'done')) \
        .filter(at_the_time).filter(Q(links__exclude=False) | Q(filter_object_type__isnull=False))
    found = []
    for other in others.distinct().select_related('event_type').prefetch_related('occurrence_changes'):
        overlapping = other.occurrences(occurrence.start, occurrence.end)
        if overlapping and _same_targets(event, other, devices, vms):
            found.append((other, overlapping[0]))
    return found


def filter_count(event, user):
    """How many objects the event's filter matches that `user` may view, or None without a filter."""
    if not event.filter_object_type_id:
        return None
    matched = filtered_objects(event)
    if matched is None:
        return 0
    if hasattr(matched, 'restrict'):
        return matched.restrict(user, 'view').count()
    return matched.count() if may_view_type(matched.model, user) else 0


def target_groups(event, user):
    """
    The event's links by kind for the Scope card: criteria, picked ones, then
    excluded ones. A link to an object `user` may not view is marked hidden
    (shown without its name).
    """
    groups = {}
    links = list(event.links.select_related('object_type'))
    hidden = hidden_links(links, user)
    for link in links:
        link.hidden = link.pk in hidden
        label = forms.type_label(link.object_type)
        model = link.object_type.model_class()
        name = model._meta.verbose_name_plural if model else link.object_type.name
        group = groups.setdefault((link.exclude, label), {
            'name': _('Except {types}').format(types=name) if link.exclude else name[:1].upper() + name[1:],
            'exclude': link.exclude,
            'criterion': label in DEVICE_MATCHES and not link.exclude,
            'links': [],
        })
        group['links'].append(link)
    order = sorted(groups, key=lambda key: (key[0], key[1] not in DEVICE_MATCHES, forms.type_order(key[1])))
    for group in groups.values():
        # Objects picked one by one fold into one line (a few names and a
        # count) that opens into the full list; criteria stay one per row.
        group['folded'] = not group['criterion'] and len(group['links']) > 1
        group['preview'] = group['links'][:GROUP_PREVIEW]
        group['more'] = max(len(group['links']) - GROUP_PREVIEW, 0)
    return [groups[key] for key in order]


#: How many names a folded group of picked objects shows on its line.
GROUP_PREVIEW = 3


#: How many of the newest journal entries the event page lists; the Journal tab has them all.
JOURNAL_SHOWN = 5


def short_moment(value):
    """A date and a 24-hour time, as "2026-03-02 09:30" in the short date format, in local time."""
    local = timezone.localtime(value)
    return f"{date_format(local, 'SHORT_DATE_FORMAT')} {local.strftime('%H:%M')}"


def task_order_blocked(event, tasks, done, active=None):
    """
    With the event's order forced, which of `tasks` (in listed order) wait
    and which are locked, as two sets of pks. Waiting: after a task not yet
    done, so it can't be started or done yet. Locked: done, with a later
    task already started or done, so it can't be taken back. `done` holds
    the pks of the tasks done for the occurrence, `active` those started
    or done (default: `done`).
    """
    if not event.tasks_in_order:
        return set(), set()
    active = done if active is None else active
    waiting, locked = set(), set()
    open_seen = False
    for task in tasks:
        if open_seen:
            waiting.add(task.pk)
        if task.pk not in done:
            open_seen = True
    later_active = False
    for task in reversed(tasks):
        if task.pk in done and later_active:
            locked.add(task.pk)
        later_active = later_active or task.pk in active
    return waiting, locked


def task_context(request, event, occurrence, editor=None):
    """
    The event's checklist for `occurrence` (the one the event page shows):
    each task with when it is due, whether that is outside the event,
    whether it is done and by whom, and whether the user may tick it.
    Times are 24-hour, whatever NetBox's TIME_FORMAT says.
    """
    editor = can_edit(request.user, event) if editor is None else editor
    tasks = list(event.tasks.select_related('assignee').prefetch_related('object'))
    progress = {
        completion.task_id: completion
        for completion in TaskCompletion.objects.filter(
            task__event=event, occurrence=occurrence_key(event, occurrence),
        ).select_related('started_by', 'done_by')
    }
    done = {pk for pk, completion in progress.items() if completion.is_done}
    first_day = timezone.localtime(occurrence.start).date()
    waiting, locked = task_order_blocked(event, tasks, done, set(progress))
    hidden = hidden_links(tasks, request.user)
    rows = []
    for task in tasks:
        due = task.time_for(occurrence)
        completion = progress.get(task.pk)
        is_done = completion is not None and completion.is_done
        rows.append({
            'task': task,
            # The object the task is about, for a link; not for those who may not view it.
            'object': None if task.pk in hidden else task.object,
            'due': due,
            'due_text': short_moment(due) if due else '',
            # How much of the due time to show: the time alone on the first day,
            # the date alone for whole days of an all-day event, else both.
            'due_shown': None if due is None else (
                'date' if event.all_day and task.offset % 1440 == 0
                else 'time' if timezone.localtime(due).date() == first_day else 'datetime'
            ),
            'outside': due is not None and not (occurrence.start <= due <= occurrence.end),
            # Done: the completion; in progress: the completion, started but not done.
            'done': completion if is_done else None,
            'started': completion if completion is not None and not is_done else None,
            'done_text': short_moment(completion.done_at) if is_done else '',
            'started_text': short_moment(completion.started_at) if completion and completion.started_at else '',
            'can_tick': editor or (task.assignee_id is not None and task.assignee_id == request.user.pk),
            # With the order forced: waits for an earlier task / can't be taken back (a later one moved on).
            'waiting': task.pk in waiting,
            'locked': task.pk in locked,
        })
    return {
        'tasks': rows,
        'tasks_numbered': event.task_list == TaskListChoices.ORDERED,
        'tasks_timed': any(task.offset is not None for task in tasks),
        'tasks_done': len(done),
        'tasks_started': len(progress) - len(done),
        'tasks_outside': sum(1 for row in rows if row['outside']),
        'task_occurrence': occurrence,
        'task_occurrence_text': (
            date_format(timezone.localtime(occurrence.start), 'SHORT_DATE_FORMAT') if event.all_day
            else short_moment(occurrence.start)
        ),
    }


def journal_context(request, event):
    """The event's newest journal entries, and a form to add one, as the user may see and add them."""
    context = {}
    if request.user.has_perm('extras.view_journalentry'):
        entries = JournalEntry.objects.restrict(request.user, 'view').filter(
            assigned_object_type=ContentType.objects.get_for_model(Event),
            assigned_object_id=event.pk,
        )
        context['journal'] = entries.select_related('created_by').order_by('-created')[:JOURNAL_SHOWN]
        context['journal_total'] = entries.count()
    if request.user.has_perm('extras.add_journalentry'):
        form = forms.EventJournalForm()
        # A short box; the user can drag it taller.
        form.fields['comments'].widget.attrs.update(rows=3, placeholder=_('Add a journal entry'))
        context['journal_form'] = form
    return context


def live_seconds():
    """Seconds between an event page's checks for changes (the live_refresh setting); 0 is off."""
    try:
        return max(int(plugin_settings.get_setting('live_refresh', 10) or 0), 0)
    except (TypeError, ValueError):
        return 10


def live_token(event, occurrence):
    """
    A short fingerprint of what the event page's Tasks and Journal cards
    show for `occurrence`. It changes when a task, a task's progress or a
    journal entry is added, changed or deleted, so a page that holds the
    same token has nothing to redraw.
    """
    entries = JournalEntry.objects.filter(
        assigned_object_type=ContentType.objects.get_for_model(Event), assigned_object_id=event.pk,
    )
    parts = (
        event.last_updated,
        list(event.tasks.values_list('pk', 'last_updated')),
        list(TaskCompletion.objects.filter(
            task__event=event, occurrence=occurrence_key(event, occurrence),
        ).values_list('pk', 'last_updated')),
        list(entries.values_list('pk', 'last_updated')),
    )
    return hashlib.sha256(repr(parts).encode()).hexdigest()[:16]


def live_context(event, occurrence):
    """What the event page needs to keep its Tasks and Journal cards current."""
    seconds = live_seconds()
    if not seconds:
        return {}
    return {'live_seconds': seconds, 'live_token': live_token(event, occurrence)}


def occurrence_from(event, value):
    """
    The occurrence of `event` named by `value`, its original start in ISO
    format (as the Tasks card posts it); a one-off event's only occurrence.
    Http404 when `value` names no occurrence of a series.
    """
    if not event.rrule:
        return recurrence.Occurrence(event, event.start, event.end)
    try:
        moment = datetime.fromisoformat(value or '')
    except ValueError:
        raise Http404
    if timezone.is_naive(moment):
        moment = timezone.make_aware(moment)
    if not recurrence.is_occurrence(event, moment):
        raise Http404
    # A moved occurrence is due at its new time; its ticks stay under the original start.
    change = event.occurrence_changes.filter(original_start=moment, start__isnull=False).first()
    if change is not None:
        return recurrence.Occurrence(event, change.start, change.end, moment, change)
    return recurrence.Occurrence(event, moment, recurrence.occurrence_end(event, moment))
