import base64
import hashlib
import secrets
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Count, Q, prefetch_related_objects
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.formats import date_format
from django.utils.html import format_html
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.safestring import mark_safe
from django.utils.text import capfirst
from django.utils.translation import gettext as _
from django.views.generic import View

from dcim.models import Cable, Device, Interface
from virtualization.models import VirtualMachine
from extras.models import JournalEntry
from netbox.views import generic
from utilities.exceptions import AbortRequest
from utilities.forms.utils import restrict_form_fields
from utilities.htmx import htmx_partial
from utilities.query import count_related
from utilities.views import ConditionalLoginRequiredMixin, register_model_view

from . import agenda, compliance, export, filtersets, forms, ical, integrations, notifications, plugin_settings, recurrence, tables
from .lookup import (
    DEVICE_MATCHES, Targets, affected_devices, affected_interfaces, affected_vms, describe, filtered_objects, hidden_links, may_view_type, visible,
)
from .choices import ComplianceStatusChoices, TaskListChoices
from .models import (
    CalendarConnection, ComplianceRule, Event, EventObject, EventPerson, EventRole, EventTask, EventType, FeedToken, PluginSetting,
    TaskCompletion, display_name, end_q, ended_ids, moment_text, occurrence_key, span_text,
)
from .permissions import can_edit, editable


#
# Event types
#

#: For every view that shows EventTypeTable, with its Events column counted.
EVENT_TYPE_QUERYSET = EventType.objects.select_related('notify_group').annotate(
    event_count=count_related(Event, 'event_type'),
)


@register_model_view(EventType, 'list', path='', detail=False)
class EventTypeListView(generic.ObjectListView):
    queryset = EVENT_TYPE_QUERYSET
    filterset = filtersets.EventTypeFilterSet
    filterset_form = forms.EventTypeFilterForm
    table = tables.EventTypeTable


@register_model_view(EventType)
class EventTypeView(generic.ObjectView):
    queryset = EventType.objects.all()

    def get_extra_context(self, request, instance):
        return {'reminders_text': forms.describe_minutes(instance.reminders)}


@register_model_view(EventType, 'add', detail=False)
@register_model_view(EventType, 'edit')
class EventTypeEditView(generic.ObjectEditView):
    queryset = EventType.objects.all()
    form = forms.EventTypeForm


@register_model_view(EventType, 'delete')
class EventTypeDeleteView(generic.ObjectDeleteView):
    queryset = EventType.objects.all()


@register_model_view(EventType, 'bulk_import', path='import', detail=False)
class EventTypeBulkImportView(generic.BulkImportView):
    queryset = EventType.objects.all()
    model_form = forms.EventTypeImportForm


@register_model_view(EventType, 'bulk_edit', path='edit', detail=False)
class EventTypeBulkEditView(generic.BulkEditView):
    queryset = EVENT_TYPE_QUERYSET
    filterset = filtersets.EventTypeFilterSet
    table = tables.EventTypeTable
    form = forms.EventTypeBulkEditForm


@register_model_view(EventType, 'bulk_delete', path='delete', detail=False)
class EventTypeBulkDeleteView(generic.BulkDeleteView):
    queryset = EVENT_TYPE_QUERYSET
    filterset = filtersets.EventTypeFilterSet
    table = tables.EventTypeTable


#
# Event roles
#

@register_model_view(EventRole, 'list', path='', detail=False)
class EventRoleListView(generic.ObjectListView):
    queryset = EventRole.objects.all()
    filterset = filtersets.EventRoleFilterSet
    filterset_form = forms.EventRoleFilterForm
    table = tables.EventRoleTable


@register_model_view(EventRole)
class EventRoleView(generic.ObjectView):
    queryset = EventRole.objects.all()


@register_model_view(EventRole, 'add', detail=False)
@register_model_view(EventRole, 'edit')
class EventRoleEditView(generic.ObjectEditView):
    queryset = EventRole.objects.all()
    form = forms.EventRoleForm


@register_model_view(EventRole, 'delete')
class EventRoleDeleteView(generic.ObjectDeleteView):
    queryset = EventRole.objects.all()


@register_model_view(EventRole, 'bulk_import', path='import', detail=False)
class EventRoleBulkImportView(generic.BulkImportView):
    queryset = EventRole.objects.all()
    model_form = forms.EventRoleImportForm


@register_model_view(EventRole, 'bulk_edit', path='edit', detail=False)
class EventRoleBulkEditView(generic.BulkEditView):
    queryset = EventRole.objects.all()
    filterset = filtersets.EventRoleFilterSet
    table = tables.EventRoleTable
    form = forms.EventRoleBulkEditForm


@register_model_view(EventRole, 'bulk_delete', path='delete', detail=False)
class EventRoleBulkDeleteView(generic.BulkDeleteView):
    queryset = EventRole.objects.all()
    filterset = filtersets.EventRoleFilterSet
    table = tables.EventRoleTable


#
# Events
#

EVENT_QUERYSET = Event.objects.select_related('event_type', 'event_owner').prefetch_related(
    'links', 'tags', 'occurrence_changes', 'regions', 'site_groups', 'sites', 'locations',
)


@register_model_view(Event, 'list', path='', detail=False)
class EventListView(generic.ObjectListView):
    """
    The events list. Without a `past` filter it lists upcoming and running
    events, and past ones load into their own dimmed section below (the
    same list with past=true&embedded=true, fetched by HTMX). Exports
    always cover every event matching the filters.
    """
    queryset = EVENT_QUERYSET
    filterset = filtersets.EventFilterSet
    filterset_form = forms.EventFilterForm
    table = tables.EventTable
    template_name = 'netbox_calendar/event_list.html'

    def get(self, request):
        # Permission-restricted here, but not yet filtered: kept to count the past section.
        self.unfiltered = self.queryset
        self.split_past = 'past' not in request.GET and 'export' not in request.GET
        if self.split_past:
            self.queryset = self.queryset.exclude(pk__in=ended_ids(self.queryset))
        elif request.GET.get('past') == 'true':
            # Past events newest first, unless the user sorts the table.
            self.queryset = self.queryset.order_by('-start', '-pk')
        return super().get(request)

    def get_extra_context(self, request):
        if not self.split_past:
            return {'split_past': False}
        params = request.GET.copy()
        for key in ('page', 'sort'):
            params.pop(key, None)
        params['past'] = 'true'
        past_count = self.filterset(params, self.unfiltered, request=request).qs.count()
        list_query = params.urlencode()
        params['embedded'] = 'true'
        return {
            'split_past': True,
            'past_count': past_count,
            'past_list_query': list_query,
            'past_table_query': params.urlencode(),
        }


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


def link_names(entries, user, limit=5):
    """
    Put on each entry's event the names of its first `limit` links (as
    `link_names`) for the timeline, leaving out those `user` may not view.
    """
    # Several entries share one event: a series, or the days of an ongoing one.
    events = list({id(entry.event): entry.event for entry in entries if entry.event is not None}.values())
    prefetch_related_objects(events, 'links')
    hidden = hidden_links([link for event in events for link in event.links.all()], user)
    for event in events:
        event.link_names = [
            (_('not {name}').format(name=link.object_repr) if link.exclude else link.object_repr)
            for link in event.links.all() if link.pk not in hidden
        ][:limit]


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
    order = sorted(groups, key=lambda key: (key[0], key[1] not in DEVICE_MATCHES, forms._type_order(key[1])))
    for group in groups.values():
        # Objects picked one by one fold into one line (a few names and a
        # count) that opens into the full list; criteria stay one per row.
        group['folded'] = not group['criterion'] and len(group['links']) > 1
        group['preview'] = group['links'][:GROUP_PREVIEW]
        group['more'] = max(len(group['links']) - GROUP_PREVIEW, 0)
    return [groups[key] for key in order]


#: How many names a folded group of picked objects shows on its line.
GROUP_PREVIEW = 3

#: The years the month view shows; the weeks around the very first and last
#: years of the date range can't be computed.
MIN_YEAR, MAX_YEAR = 1900, 2999

#: How many of the newest journal entries the event page lists; the Journal tab has them all.
JOURNAL_SHOWN = 5


@register_model_view(Event)
class EventView(generic.ObjectView):
    queryset = EVENT_QUERYSET

    def get_extra_context(self, request, instance):
        targets = Targets(instance)
        devices = affected_devices(instance, targets).restrict(request.user, 'view')
        devices_total = devices.count()
        vms = affected_vms(instance, targets).restrict(request.user, 'view')
        vms_total = vms.count()
        # Interfaces at the far ends of picked cables (Affected Interfaces card).
        interfaces_total = affected_interfaces(instance, targets).restrict(request.user, 'view').count()
        now = timezone.now()
        upcoming = instance.occurrences(now, now + timedelta(days=3660))[:10] if instance.rrule else []
        # The When card shows this occurrence: for a series the running or
        # next one (or the last once it has ended), not when it began.
        shown = instance.shown_occurrence()
        return {
            'shown': shown,
            'shown_last_day': timezone.localtime(shown.end - timedelta(seconds=1)).date(),
            'shown_state': (
                'running' if shown.is_running(now) else 'ended' if shown.end <= now else 'next'
            ) if instance.rrule else '',
            'target_groups': target_groups(instance, request.user),
            # (label, places) for each kind of place set, for the Where card;
            # only places the reader may view.
            'where': [
                (label, places) for label, manager in (
                    (_('Regions'), instance.regions), (_('Site groups'), instance.site_groups),
                    (_('Sites'), instance.sites), (_('Locations'), instance.locations),
                ) if (places := visible(list(manager.all()), request.user))
            ],
            'targets_text': describe(instance, targets, user=request.user),
            # The tables themselves load from EventDevicesView / EventVMsView.
            'devices_total': devices_total,
            'vms_total': vms_total,
            'interfaces_total': interfaces_total,
            'filter_count': filter_count(instance, request.user),
            'people': instance.people.select_related('role', 'user', 'group', 'contact'),
            'upcoming': upcoming,
            'occurrence_changes': [
                (change, recurrence.is_occurrence(instance, change.original_start))
                for change in instance.occurrence_changes.all()
            ],
            'reminders_text': forms.describe_minutes(instance.effective_reminders()),
            'reminders_own': instance.reminders is not None,
            'conflicts': conflicts(instance, request.user),
            'can_edit': (editor := can_edit(request.user, instance)),
            # "End now" by the end time, for a running single event.
            'can_end_now': editor and instance.can_end_now(now),
            **task_context(request, instance, shown),
            **journal_context(request, instance),
            **live_context(instance, shown),
        }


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


class EventLiveView(ConditionalLoginRequiredMixin, View):
    """
    The event page asks here every few seconds whether its Tasks or Journal
    card changed (?occurrence=<ISO time>&v=<token it holds>). Nothing new:
    204, which HTMX leaves alone. Else both cards redrawn (swapped in by
    id) and a new poller with the new token. The journal's entry form is
    not part of it, so text being typed there stays.
    """

    def get(self, request, pk):
        event = get_object_or_404(Event.objects.restrict(request.user, 'view'), pk=pk)
        seconds = live_seconds()
        occurrence = occurrence_from(event, request.GET.get('occurrence'))
        token = live_token(event, occurrence)
        if not seconds or request.GET.get('v') == token:
            return HttpResponse(status=204)
        editor = can_edit(request.user, event)
        return render(request, 'netbox_calendar/inc/live.html', {
            'object': event, 'can_edit': editor, 'live_seconds': seconds, 'live_token': token,
            **task_context(request, event, occurrence, editor),
            **journal_context(request, event),
        })


class EventAffectedView(generic.ObjectListView):
    """
    The devices (or VMs) an event concerns, as a NetBox table that the event
    page embeds with HTMX. Headers sort the rows; `q` keeps the rows where
    any shown column (name, site, role, ...) contains the text.
    """
    #: Returns the event's objects as a queryset: affected_devices or affected_vms.
    affected = None
    #: No add/import/edit buttons: the list only shows what the event covers.
    actions = ()
    #: Fields the filter box searches (case-insensitive "contains").
    search_fields = ('name', 'site__name', 'cluster__name', 'role__name', 'description')

    def dispatch(self, request, *args, **kwargs):
        # Only events the reader may view; the objects are restricted by the
        # parent class like any NetBox list (view permission on the model).
        self.event = get_object_or_404(Event.objects.restrict(request.user, 'view'), pk=kwargs['pk'])
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self, request):
        found = self.affected(self.event).order_by('name')
        # NetBox's own quick search covers fewer fields (a device's matches
        # name, serial and asset tag, not its site or role), so search here.
        if text := request.GET.get('q', '').strip():
            condition = Q()
            for field in self.search_fields:
                condition |= Q(**{f'{field}__icontains': text})
            found = found.filter(condition)
        return found

    def get(self, request, pk):
        return super().get(request)

    def get_table(self, data, request, bulk_actions=True):
        table = super().get_table(data, request, bulk_actions=False)
        # Sort and page links come back here, not to the model's list page.
        table.htmx_url = request.path
        return table


class EventDevicesView(EventAffectedView):
    queryset = Device.objects.select_related('site', 'cluster', 'role')
    table = tables.AffectedDeviceTable
    affected = staticmethod(affected_devices)


class EventInterfacesView(EventAffectedView):
    """
    The interfaces at the ends of the event's picked cables, one row each
    (see tables.AffectedInterfaceTable). Only interfaces the reader may view.
    """
    queryset = Interface.objects.select_related('device')
    table = tables.AffectedInterfaceTable
    search_fields = ('device__name', 'name', 'description')
    #: Unsorted: by device, then interface.
    ordering = ('device__name', 'device_id', '_name')

    @staticmethod
    def affected(event):
        return affected_interfaces(event)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('device', '_path').order_by(*self.ordering)

    def get_table(self, data, request, bulk_actions=True):
        table = super().get_table(data, request, bulk_actions=False)
        # The picked cables the rows name, in one query.
        table.cables = Cable.objects.in_bulk({pk for pk in data.values_list('event_cable', flat=True)})
        return table


class EventVMsView(EventAffectedView):
    queryset = VirtualMachine.objects.select_related('site', 'cluster', 'role')
    table = tables.AffectedVMTable
    affected = staticmethod(affected_vms)


@register_model_view(Event, 'add', detail=False)
@register_model_view(Event, 'edit')
class EventEditView(generic.ObjectEditView):
    queryset = Event.objects.all()
    form = forms.EventForm
    # The objects section is drawn as three boxes (inc/targets.html).
    template_name = 'netbox_calendar/event_edit.html'
    htmx_template_name = 'netbox_calendar/inc/event_form.html'

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        # Only an existing event is subject to who may edit it.
        if getattr(self, '_permission_action', None) == 'change':
            return editable(queryset, request.user)
        return queryset

    def alter_object(self, obj, request, url_args, url_kwargs):
        # The form hides user pickers from those who may not view users.
        obj._calendar_editor = request.user
        if not obj.pk and obj.event_owner_id is None and request.user.is_authenticated:
            obj.event_owner = request.user
        return obj


@register_model_view(Event, 'delete')
class EventDeleteView(generic.ObjectDeleteView):
    queryset = Event.objects.all()

    def get_queryset(self, request):
        return editable(super().get_queryset(request), request.user)


@register_model_view(Event, 'bulk_import', path='import', detail=False)
class EventBulkImportView(generic.BulkImportView):
    queryset = Event.objects.all()
    model_form = forms.EventImportForm

    def save_object(self, object_form, request):
        # A row with an id changes that event: only allowed on events the user may edit, as in the form.
        instance = object_form.instance
        if instance.pk and not editable(Event.objects.filter(pk=instance.pk), request.user).exists():
            raise AbortRequest(_('You may not change event {id}.').format(id=instance.pk))
        return super().save_object(object_form, request)


@register_model_view(Event, 'bulk_edit', path='edit', detail=False)
class EventBulkEditView(generic.BulkEditView):
    queryset = Event.objects.all()
    filterset = filtersets.EventFilterSet
    table = tables.EventTable
    form = forms.EventBulkEditForm

    def get_queryset(self, request):
        return editable(super().get_queryset(request), request.user)


@register_model_view(Event, 'bulk_delete', path='delete', detail=False)
class EventBulkDeleteView(generic.BulkDeleteView):
    queryset = Event.objects.all()
    filterset = filtersets.EventFilterSet
    table = tables.EventTable

    def get_queryset(self, request):
        return editable(super().get_queryset(request), request.user)


class EventChangeMixin(ConditionalLoginRequiredMixin):
    """For the event page's own actions: the event, if the user may change it."""

    def get_event(self, request, pk):
        event = get_object_or_404(Event.objects.restrict(request.user, 'view'), pk=pk)
        if not can_edit(request.user, event):
            raise PermissionDenied(_('You may not change this event.'))
        return event

    def lock_event(self, event):
        """
        `event` read again and locked until the transaction ends, so two
        users acting on it at once go one after the other, each on what the
        other saved, rather than both on the page they loaded.
        """
        return Event.objects.select_for_update().get(pk=event.pk)


def _names(objects):
    """ "<b>a</b>", "<b>a</b> or <b>b</b>", "<b>a</b>, <b>b</b> or <b>c</b>" (HTML)."""
    names = [format_html('<strong>{}</strong>', obj) for obj in objects]
    if len(names) == 1:
        return names[0]
    return format_html(_('{names} or {last}'), names=mark_safe(', '.join(names[:-1])), last=names[-1])


def _phrase(objects, first=False):
    """ "site <b>Site 1</b> or <b>Site 2</b>" for objects of one type (HTML)."""
    name = objects[0]._meta.verbose_name
    return format_html('{} {}', capfirst(name) if first else name, _names(objects))


def _by_type(objects):
    """[[objects of one type], ...] in the order the types first appear."""
    groups = {}
    for obj in objects:
        groups.setdefault(type(obj), []).append(obj)
    return list(groups.values())


class EventTargetRowView(ConditionalLoginRequiredMixin, View):
    """
    One row of the event form's objects section (HTMX): a new, empty row,
    or a row redrawn after its mode or type changed. Objects already picked
    stay when only the mode changes.

    A list of names pasted into the picker comes as `target_paste`: the
    objects of the row's type with those names are added to the picker, and
    the names that matched nothing are listed under it.
    """
    def get(self, request):
        if not request.user.has_perm('netbox_calendar.view_event'):
            raise PermissionDenied
        exclude = request.GET.get('target_mode') == forms.EXCLUDE
        label = request.GET.get('target_type', '')
        values = []
        for key in request.GET:
            parsed = forms.parse_target_field(key)
            if parsed and parsed[0] == label:
                values += [pk for pk in request.GET.getlist(key) if pk.isdecimal()]

        form = forms.TargetRowForm(exclude=exclude, label=label, values=values)
        pasted = request.GET.get('target_paste', '')
        found, missing = 0, []
        if form.picker and pasted.strip():
            pks, missing = forms.resolve_pasted(form.label, pasted, request.user)
            new = [str(pk) for pk in pks if str(pk) not in values]
            found = len(new)
            # Drawn again with the found objects added to those picked before.
            form = forms.TargetRowForm(exclude=exclude, label=label, values=values + new)

        return render(request, 'netbox_calendar/inc/target_row.html', {
            'exclude': form.exclude, 'label': form.label, 'picker': form.picker, 'type_groups': form.type_groups,
            'pasted': bool(pasted.strip() and form.picker), 'paste_found': found, 'paste_missing': missing,
        })


class EventPersonRowView(ConditionalLoginRequiredMixin, View):
    """
    One row of the event form's people section (HTMX): a new, empty row,
    or a row redrawn after its role changed, keeping the users picked.
    """
    def get(self, request):
        if not (request.user.has_perm('netbox_calendar.view_event') and request.user.has_perm('users.view_user')):
            raise PermissionDenied
        role = request.GET.get('person_role', '')
        values = []
        for key in request.GET:
            if forms.parse_person_field(key):
                values += [pk for pk in request.GET.getlist(key) if pk.isdecimal()]
        form = forms.PersonRowForm(role_pk=int(role) if role.isdecimal() else None, values=values)
        return render(request, 'netbox_calendar/inc/person_row.html', {
            'role_pk': form.role_pk, 'picker': form.picker, 'roles': form.roles,
        })


class EventTaskRowView(ConditionalLoginRequiredMixin, View):
    """
    One new, empty row of the event form's tasks section (HTMX). The
    assignee menu lists the users on the event (?event=<pk>) first.
    """

    def get(self, request):
        if not request.user.has_perm('netbox_calendar.view_event'):
            raise PermissionDenied
        event_pk = request.GET.get('event', '')
        event = Event.objects.restrict(request.user, 'view').filter(pk=event_pk).first() if event_pk.isdecimal() \
            else None
        assignees = forms.assignee_choices(event, request.user) if request.user.has_perm('users.view_user') else None
        # A key no saved task has: "n" and a random number.
        form = forms.TaskRowForm(key=f'n{secrets.randbelow(10 ** 9)}', assignees=assignees)
        return render(request, 'netbox_calendar/inc/task_row.html', {'row': form.row})


def form_targets(request):
    """
    The event form's objects rows and filter as sent in the address (HTMX
    with hx-include="#form_fields"): an unsaved Event with the filter as
    typed, and its Targets, so the rule reads as it would on save.
    """
    types = {forms.type_label(content_type): content_type for content_type in forms.linkable_types()}
    objects = []
    for key in request.GET:
        parsed = forms.parse_target_field(key)
        if not parsed or parsed[0] not in types:
            continue
        label, exclude = parsed
        pks = [pk for pk in request.GET.getlist(key) if pk.isdecimal()]
        model = types[label].model_class()
        objects += [(obj, exclude) for obj in model.objects.restrict(request.user, 'view').filter(pk__in=pks)]
    # Editing: the event's links to deleted objects stay on save, so they
    # count here too (a criterion whose objects are all gone matches nothing).
    # The event form sends ?event=<pk>, the compliance rule form ?rule=<pk>.
    deleted = []
    for param, model in (('event', Event), ('rule', ComplianceRule)):
        pk = request.GET.get(param, '')
        saved = model.objects.restrict(request.user, 'view').filter(pk=pk).first() if pk.isdecimal() else None
        if saved is not None:
            deleted = [link for link in saved.links.select_related('object_type') if link.object is None]
            break
    event = Event()
    filter_type = request.GET.get('filter_object_type')
    if filter_type and filter_type.isdecimal() and ContentType.objects.filter(pk=filter_type).exists():
        event.filter_object_type_id = int(filter_type)
        event.filter_query = request.GET.get('filter_query', '')
    return event, Targets(event, objects, deleted)


class EventTaskObjectRowsView(ConditionalLoginRequiredMixin, View):
    """
    The event form's "Add for each affected object" (HTMX): one new task
    row per object the form's objects rows affect (devices, VMs, other
    objects, then things not in NetBox), titled after it and linked to it.
    Objects that already have a row are skipped, so pressing it again only
    adds what is new. A note in the footer says how many were added.
    """
    LIMIT = 200

    def get(self, request):
        if not request.user.has_perm('netbox_calendar.view_event'):
            raise PermissionDenied
        event, targets = form_targets(request)
        objects = list(affected_devices(event, targets).restrict(request.user, 'view').order_by('name'))
        objects += affected_vms(event, targets).restrict(request.user, 'view').order_by('name')
        objects += [obj for obj in targets.picked if not isinstance(obj, (Device, VirtualMachine))]
        if event.filter_object_type_id and not targets.filter_is_criterion and targets.filtered is not None:
            objects += targets.filtered.restrict(request.user, 'view')
        names = forms.split_names(request.GET.get('other_affected', ''))

        # What the rows sent already cover: linked objects, and titles for names.
        have_objects, have_titles = set(), set()
        for key in request.GET:
            parsed = forms.parse_task_field(key)
            if parsed and parsed[1] == 'object':
                have_objects.add(request.GET[key])
            elif parsed and parsed[1] == 'title':
                have_titles.add(request.GET[key].strip())

        event_pk = request.GET.get('event', '')
        saved = Event.objects.restrict(request.user, 'view').filter(pk=event_pk).first() if event_pk.isdecimal() \
            else None
        assignees = forms.assignee_choices(saved, request.user) if request.user.has_perm('users.view_user') else None
        rows = []
        for obj in objects:
            if forms.task_object_value(obj) not in have_objects:
                have_objects.add(forms.task_object_value(obj))
                rows.append(forms.TaskRowForm(
                    key=f'n{secrets.randbelow(10 ** 9)}', assignees=assignees, obj=obj,
                ).row)
        for name in names:
            if name not in have_titles:
                have_titles.add(name)
                rows.append(forms.TaskRowForm(
                    key=f'n{secrets.randbelow(10 ** 9)}', assignees=assignees, title=name,
                ).row)
        return render(request, 'netbox_calendar/inc/task_object_rows.html', {
            'rows': rows[:self.LIMIT], 'more': max(len(rows) - self.LIMIT, 0),
        })


class EventTargetsPreviewView(ConditionalLoginRequiredMixin, View):
    """
    The event form's Result (HTMX): reads the objects rows and the filter
    from the address, as the form would save them, and says in plain words
    what the event covers and how many devices and VMs that is.
    """
    template_name = 'netbox_calendar/inc/target_summary.html'
    LIMIT = 30

    def get(self, request):
        if not request.user.has_perm('netbox_calendar.view_event'):
            raise PermissionDenied
        event, targets = form_targets(request)

        # The rule as lines (HTML): what is in, then what is left out.
        included = []
        criteria = [_phrase(objs) for objs in targets.criteria.values()]
        if targets.filter_is_criterion:
            criteria.append(format_html(_('matching the filter <code>{}</code>'), event.filter_query))
        if criteria:
            joined = mark_safe(format_html(' <strong>{}</strong> ', _('and')).join(criteria))
            included.append(format_html(_('Devices and VMs with {}'), joined))
        included += [_phrase(objs, first=True) for objs in _by_type(targets.picked)]
        if event.filter_object_type_id and not targets.filter_is_criterion and targets.filter_model:
            included.append(format_html(
                _('{} matching the filter <code>{}</code>'),
                targets.filter_model._meta.verbose_name_plural.capitalize(), event.filter_query,
            ))
        excluded = []
        for objs in _by_type(targets.excluded):
            if objs[0]._meta.label_lower in DEVICE_MATCHES:
                excluded.append(format_html(_('Devices and VMs with {}'), _phrase(objs)))
            else:
                excluded.append(_phrase(objs, first=True))

        devices = affected_devices(event, targets).restrict(request.user, 'view').order_by('name')
        device_count = devices.count()
        vms = affected_vms(event, targets).restrict(request.user, 'view').order_by('name')
        vm_count = vms.count()
        others = [obj for obj in targets.picked if not isinstance(obj, (Device, VirtualMachine))]
        if event.filter_object_type_id and not targets.filter_is_criterion and targets.filtered is not None:
            others_count = len(others) + targets.filtered.restrict(request.user, 'view').count()
        else:
            others_count = len(others)
        return render(request, self.template_name, {
            'included': included,
            'excluded': excluded,
            'device_count': device_count,
            'devices': devices[:self.LIMIT],
            'more_devices': max(device_count - self.LIMIT, 0),
            'vm_count': vm_count,
            'found': (
                (_('Devices'), devices[:self.LIMIT], max(device_count - self.LIMIT, 0)),
                (_('Virtual machines'), vms[:self.LIMIT], max(vm_count - self.LIMIT, 0)),
            ),
            'other_count': others_count,
        })


class EventLinkView(EventChangeMixin, View):
    """Link objects of one type to an event."""
    template_name = 'netbox_calendar/event_link.html'

    def get(self, request, pk):
        event = self.get_event(request, pk)
        form = forms.LinkObjectsForm(initial=request.GET.dict())
        # Only objects the user may view can be picked (NetBox's edit views do the same).
        restrict_form_fields(form, request.user)
        if htmx_partial(request):
            return render(request, 'htmx/form.html', {'form': form})
        return render(request, self.template_name, {'object': event, 'form': form})

    def post(self, request, pk):
        event = self.get_event(request, pk)
        form = forms.LinkObjectsForm(data=request.POST)
        # Only objects the user may view can be picked (NetBox's edit views do the same).
        restrict_form_fields(form, request.user)
        if not form.is_valid():
            return render(request, self.template_name, {'object': event, 'form': form})
        form.save_links(event)
        messages.success(request, _('Linked {count} object(s).').format(count=len(form.cleaned_data['link_objects'])))
        return redirect(event.get_absolute_url())


class EventUnlinkView(EventChangeMixin, View):
    """Remove one link: GET asks to confirm, POST removes it."""
    template_name = 'netbox_calendar/event_unlink.html'

    def get(self, request, pk, link_pk):
        event = self.get_event(request, pk)
        link = get_object_or_404(EventObject, pk=link_pk, event=event)
        return render(request, self.template_name, {'object': event, 'link': link})

    def post(self, request, pk, link_pk):
        event = self.get_event(request, pk)
        link = EventObject.objects.filter(pk=link_pk, event=event).first()
        if link is None:
            # Removed by someone else since this page was loaded.
            messages.info(request, _('Already removed.'))
            return redirect(event.get_absolute_url())
        link.snapshot()
        link.delete()
        messages.success(request, _('Removed {object}.').format(object=link.object_repr))
        return redirect(event.get_absolute_url())


class EventOtherAffectedView(EventChangeMixin, View):
    """
    Add names to, or remove one from, the event's "Other affected" list.
    GET ?remove=<name> asks first, in NetBox's pop-up (the Remove button on
    the event page loads it); POST adds or removes.
    """

    def get(self, request, pk):
        event = self.get_event(request, pk)
        name = request.GET.get('remove', '')
        if not htmx_partial(request) or not name:
            return redirect(event.get_absolute_url())
        return render(request, 'netbox_calendar/inc/confirm_remove.html', {
            'title': _('Remove affected'),
            'question': _('Remove {name} from {event}?').format(name=name, event=event),
            'form_url': request.path,
            'fields': {'remove': name},
        })

    def post(self, request, pk):
        event = self.get_event(request, pk)
        form = None
        if 'remove' not in request.POST:
            form = forms.OtherAffectedForm(request.POST)
            if not form.is_valid():
                for errors in form.errors.values():
                    messages.error(request, ' '.join(errors))
                return redirect(event.get_absolute_url())
        with transaction.atomic():
            # The list as saved now, not as the page showed it: two users adding
            # at once both keep their names.
            event = self.lock_event(event)
            event.snapshot()
            if form is None:
                name = request.POST['remove']
                if name not in event.other_affected:
                    messages.info(request, _('Already removed.'))
                    return redirect(event.get_absolute_url())
                event.other_affected = [other for other in event.other_affected if other != name]
                message = _('Removed {name}.').format(name=name)
            else:
                new = [name for name in form.cleaned_data['names'] if name not in event.other_affected]
                event.other_affected = [*event.other_affected, *new]
                message = _('Added {names}.').format(names=', '.join(new)) if new else _('Already listed.')
            event.save()
        messages.success(request, message)
        return redirect(event.get_absolute_url())


class EventPeopleAddView(EventChangeMixin, View):
    """
    Add people to an event, several at a time in one role. "Add and pick
    another role" saves and opens the form again for the next role.
    """
    template_name = 'netbox_calendar/event_people_add.html'

    def get(self, request, pk):
        event = self.get_event(request, pk)
        form = forms.AddPeopleForm(initial=request.GET.dict(), editor=request.user)
        # Only objects the user may view can be picked (NetBox's edit views do the same).
        restrict_form_fields(form, request.user)
        return render(request, self.template_name, {'object': event, 'form': form})

    def post(self, request, pk):
        event = self.get_event(request, pk)
        form = forms.AddPeopleForm(data=request.POST, editor=request.user)
        # Only objects the user may view can be picked (NetBox's edit views do the same).
        restrict_form_fields(form, request.user)
        if not form.is_valid():
            return render(request, self.template_name, {'object': event, 'form': form})
        # One transaction, so adding several people sends one notice.
        with transaction.atomic():
            added = form.save(event)
        role = form.cleaned_data['role']
        if added:
            messages.success(request, _('Added {count} as {role}.').format(count=added, role=role))
        else:
            messages.info(request, _('Everyone picked is already {role}.').format(role=role))
        if '_addanother' in request.POST:
            return redirect(request.path)
        return redirect(event.get_absolute_url())


class EventPersonView(EventChangeMixin, View):
    """Change the role of one person on an event, or who it is."""
    template_name = 'netbox_calendar/event_person.html'

    def get(self, request, pk, person_pk):
        event = self.get_event(request, pk)
        person = get_object_or_404(EventPerson, pk=person_pk, event=event)
        form = forms.EventPersonForm(instance=person)
        # Only users, groups and contacts the user may view can be picked.
        restrict_form_fields(form, request.user)
        return render(request, self.template_name, {'object': event, 'form': form})

    def post(self, request, pk, person_pk):
        event = self.get_event(request, pk)
        person = EventPerson.objects.filter(pk=person_pk, event=event).first()
        if person is None:
            # Removed by someone else while this form was open.
            messages.info(request, _('This person was removed from the event meanwhile.'))
            return redirect(event.get_absolute_url())
        person.snapshot()
        form = forms.EventPersonForm(data=request.POST, instance=person)
        restrict_form_fields(form, request.user)
        if not form.is_valid():
            return render(request, self.template_name, {'object': event, 'form': form})
        form.save()
        return redirect(event.get_absolute_url())


class EventPersonDeleteView(EventChangeMixin, View):
    """
    Remove a person from an event. GET asks first, in NetBox's pop-up
    (the Remove button on the event page loads it); POST removes.
    """

    def get(self, request, pk, person_pk):
        event = self.get_event(request, pk)
        person = get_object_or_404(EventPerson.objects.select_related('user', 'group', 'contact'), pk=person_pk,
                                   event=event)
        if not htmx_partial(request):
            return redirect(event.get_absolute_url())
        return render(request, 'netbox_calendar/inc/confirm_remove.html', {
            'title': _('Remove person'),
            'question': _('Remove {person} ({role}) from {event}?').format(
                person=person.person_name, role=person.role, event=event,
            ),
            'form_url': request.path,
        })

    def post(self, request, pk, person_pk):
        event = self.get_event(request, pk)
        person = EventPerson.objects.filter(pk=person_pk, event=event).first()
        if person is None:
            messages.info(request, _('Already removed.'))
            return redirect(event.get_absolute_url())
        person.snapshot()
        person.delete()
        return redirect(event.get_absolute_url())


class EventTaskDoneView(ConditionalLoginRequiredMixin, View):
    """
    Tick a task off, or untick it, for one occurrence (the event page's
    Tasks card posts here). Those who may edit the event can tick any
    task; others only the tasks assigned to them. Answers HTMX with the
    card redrawn, anything else by going back to the event.
    """

    def post(self, request, pk, task_pk):
        event = get_object_or_404(Event.objects.restrict(request.user, 'view'), pk=pk)
        task = get_object_or_404(EventTask, pk=task_pk, event=event)
        editor = can_edit(request.user, event)
        if not (editor or (task.assignee_id and task.assignee_id == request.user.pk)):
            raise PermissionDenied(_('You may not tick off this task.'))

        # The occurrence, by its original start; for a one-off event the event itself.
        occurrence = occurrence_from(event, request.POST.get('occurrence'))

        # What to do: start, done or undo (take back the last step). Older
        # forms send only `done` (ticked) or nothing (unticked).
        action = request.POST.get('action') or ('done' if request.POST.get('done') else 'undo')
        if action not in ('start', 'done', 'undo'):
            raise Http404
        if action != 'undo' and event.rrule and recurrence.is_skipped(event, occurrence.original_start):
            # Skipped after the page was opened: nothing happens then, so nothing to tick.
            raise PermissionDenied(_('This occurrence was skipped.'))
        key = occurrence_key(event, occurrence)
        notice = ''
        now = timezone.now()
        with transaction.atomic():
            # Lock the event's tasks: two presses on this event run one after the
            # other, so each sees what the other saved (and the order check holds).
            list(EventTask.objects.select_for_update().filter(event=event).order_by('pk'))
            completion = TaskCompletion.objects.filter(task=task, occurrence=key).first()
            if event.tasks_in_order:
                progress = TaskCompletion.objects.filter(task__event=event, occurrence=key)
                done_pks = {c.task_id for c in progress if c.is_done}
                waiting, locked = task_order_blocked(
                    event, list(event.tasks.all()), done_pks, {c.task_id for c in progress},
                )
                if (action != 'undo' and task.pk in waiting) or (action == 'undo' and task.pk in locked):
                    raise PermissionDenied(_('Tasks of this event are done in order.'))
            # The page sends the state it showed. If someone changed the task
            # since (the page is up to one live refresh behind), the press would
            # act on a state the user never saw: change nothing and say why.
            shown = request.POST.get('shown')
            if shown and shown != task_state(completion):
                notice = task_changed_text(task, completion)
            elif action == 'start' and completion is None:
                TaskCompletion.objects.create(task=task, occurrence=key, started_by=request.user, started_at=now)
            elif action == 'done' and completion is None:
                TaskCompletion.objects.create(task=task, occurrence=key, done_by=request.user, done_at=now)
            elif action == 'done' and not completion.is_done:
                completion.snapshot()
                completion.done_by, completion.done_at = request.user, now
                completion.save()
            elif action == 'undo' and completion is not None:
                completion.snapshot()
                if completion.is_done and completion.started_at:
                    # Back to in progress.
                    completion.done_by = completion.done_at = None
                    completion.save()
                else:
                    completion.delete()

        if htmx_partial(request):
            return render(request, 'netbox_calendar/inc/tasks_card.html', {
                'object': event, 'can_edit': editor, 'task_notice': notice,
                **task_context(request, event, occurrence, editor),
            })
        if notice:
            messages.warning(request, notice)
        return redirect(event.get_absolute_url())


def task_state(completion):
    """A task's progress as the Tasks card sends it back: none, started or done."""
    if completion is None:
        return 'none'
    return 'done' if completion.is_done else 'started'


def task_changed_text(task, completion):
    """Why a press on a task changed nothing: its state now, by whom and when."""
    if completion is None:
        return _('{task}: changed by another user, now not started. Nothing saved.').format(task=task.title)
    if completion.is_done:
        who, when = completion.done_by, completion.done_at
        text = _('{task}: already done by {who}, {when}. Nothing saved.')
    else:
        who, when = completion.started_by, completion.started_at
        text = _('{task}: already started by {who}, {when}. Nothing saved.')
    return text.format(task=task.title, who=display_name(who) or _('another user'), when=short_moment(when))


class EventOccurrenceView(EventChangeMixin, View):
    """
    Skip, move or bring back one occurrence of a repeating event, always
    with a reason. The occurrence is named by its original start
    (?occurrence=<ISO time>).
    """
    template_name = 'netbox_calendar/event_occurrence.html'

    def get_original_start(self, event, data):
        try:
            moment = datetime.fromisoformat(data.get('occurrence', ''))
        except ValueError:
            raise Http404
        if timezone.is_naive(moment):
            moment = timezone.make_aware(moment)
        # A change left behind by an edited rule can still be brought back.
        if not recurrence.is_occurrence(event, moment) and \
                not event.occurrence_changes.filter(original_start=moment).exists():
            raise Http404
        return moment

    def get(self, request, pk):
        event = self.get_event(request, pk)
        original_start = self.get_original_start(event, request.GET)
        form = forms.OccurrenceForm(event, original_start, initial=request.GET.dict())
        if htmx_partial(request):
            # The action picker re-renders the form with the fields that action needs.
            return render(request, 'htmx/form.html', {'form': form})
        return render(request, self.template_name, {'object': event, 'form': form, 'original_start': original_start})

    def post(self, request, pk):
        event = self.get_event(request, pk)
        original_start = self.get_original_start(event, request.POST)
        form = forms.OccurrenceForm(event, original_start, data=request.POST)
        if not form.is_valid():
            return render(request, self.template_name, {
                'object': event, 'form': form, 'original_start': original_start,
            })
        action = form.save()
        message = {
            form.SKIP: _('Skipped the occurrence of {when}.'),
            form.MOVE: _('Moved the occurrence of {when}.'),
            form.RESTORE: _('Brought back the occurrence of {when}.'),
        }[action]
        messages.success(request, message.format(when=moment_text(original_start, event.all_day)))
        return redirect(event.get_absolute_url())


class EventResolveView(EventChangeMixin, View):
    """
    Resolve an ongoing event: give it its end (now, or when it was really
    fixed), with an optional note for its journal. People hear about it
    as a change of the calendar invite (signals.py).
    """
    template_name = 'netbox_calendar/event_resolve.html'

    def get(self, request, pk):
        event = self.get_event(request, pk)
        if not event.ongoing:
            messages.info(request, _('This event is not ongoing.'))
            return redirect(event.get_absolute_url())
        return render(request, self.template_name, {'object': event, 'form': forms.ResolveForm(event)})

    def post(self, request, pk):
        event = self.get_event(request, pk)
        if not event.ongoing:
            messages.info(request, _('This event is not ongoing.'))
            return redirect(event.get_absolute_url())
        form = forms.ResolveForm(event, data=request.POST)
        if not form.is_valid():
            return render(request, self.template_name, {'object': event, 'form': form})
        with transaction.atomic():
            # Someone else may have resolved or ended it since the form was opened.
            if not self.lock_event(event).ongoing:
                messages.info(request, _('Already resolved.'))
                return redirect(event.get_absolute_url())
            form.save(request.user)
        messages.success(request, _('Resolved {event}.').format(event=event))
        return redirect(event.get_absolute_url())


class EventEndNowView(EventChangeMixin, View):
    """
    End a running event now, before its planned end ("End now"), or
    resolve an ongoing one, whose end was not known ("Resolve now"). The
    button sits by the end time. GET asks first, in NetBox's pop-up, with
    room for a note; POST ends it. An all-day event gets today as its last day.
    """

    def get(self, request, pk):
        event = self.get_event(request, pk)
        if not htmx_partial(request):
            return redirect(event.get_absolute_url())
        now = timezone.now()
        users, contacts = notifications.recipients(event, actor=request.user)
        context = {
            'object': event, 'form_url': request.path, 'now': now,
            # Who hears of the new end (as a change notice), as names.
            'notified': [display_name(user) for user in users] + [name for name, _email in contacts],
        }
        if event.ongoing:
            context['running_text'] = span_text(now - event.start)
        elif event.all_day:
            # Today becomes the last day: the days dropped from the plan.
            context['early_days'] = (event.last_day - timezone.localdate()).days
        else:
            context['early_text'] = span_text(event.end - now)
        return render(request, 'netbox_calendar/inc/confirm_end.html', context)

    def post(self, request, pk):
        event = self.get_event(request, pk)
        now = timezone.now()
        if not event.can_end_now(now):
            messages.info(request, _('This event is not running.'))
            return redirect(event.get_absolute_url())
        # Any time within today; an all-day event is rounded to the midnight after it.
        end = timezone.localtime(now).replace(hour=12, minute=0, second=0, microsecond=0) if event.all_day else now
        done = _('Resolved {event}.') if event.ongoing else _('Ended {event}.')
        with transaction.atomic():
            # Checked again under the lock: two users pressing at once end it once.
            event = self.lock_event(event)
            if not event.can_end_now(now):
                messages.info(request, _('Already ended.'))
                return redirect(event.get_absolute_url())
            forms.end_event(event, end, request.user, request.POST.get('note', ''))
        messages.success(request, done.format(event=event))
        return redirect(event.get_absolute_url())


class EventJournalView(ConditionalLoginRequiredMixin, View):
    """
    Add a journal entry from the event page and come back to it.

    NetBox's own add view always returns to the Journal tab, so the event page
    posts here instead. The rule is NetBox's: anyone who may view the event and
    add journal entries, not only those who may edit the event.
    """

    def post(self, request, pk):
        event = get_object_or_404(Event.objects.restrict(request.user, 'view'), pk=pk)
        if not request.user.has_perm('extras.add_journalentry'):
            raise PermissionDenied(_('You may not add journal entries.'))

        # The entry always belongs to this event, whatever the browser sends.
        data = request.POST.copy()
        data['assigned_object_type'] = ContentType.objects.get_for_model(Event).pk
        data['assigned_object_id'] = event.pk
        form = forms.EventJournalForm(data)
        if not form.is_valid():
            for field, errors in form.errors.items():
                label = form.fields[field].label if field in form.fields else ''
                messages.error(request, f"{label}: {' '.join(errors)}" if label else ' '.join(errors))
            return redirect(event.get_absolute_url())

        with transaction.atomic():
            entry = form.save(commit=False)
            entry.created_by = request.user
            # "Don't send notification": signals.journal_saved() leaves it alone.
            entry._calendar_quiet = form.cleaned_data['quiet']
            entry.save()
            form.save_m2m()
            # As in NetBox's edit views: undo the save if a permission constraint does not allow it.
            if not JournalEntry.objects.restrict(request.user, 'add').filter(pk=entry.pk).exists():
                raise PermissionDenied(_('You may not add this journal entry.'))

        if form.cleaned_data['quiet']:
            messages.success(request, _('Added a journal entry without a notification.'))
        else:
            messages.success(request, _('Added a journal entry.'))
        return redirect(event.get_absolute_url())


class EventICSView(ConditionalLoginRequiredMixin, View):
    """One event as an .ics file, to add it to a calendar by hand."""

    def get(self, request, pk):
        event = get_object_or_404(Event.objects.restrict(request.user, 'view'), pk=pk)
        text = ical.calendar([event], name=event.title, describe=_describer(request.user),
                             where=_placer(request.user))
        response = HttpResponse(text, content_type='text/calendar; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="event-{event.pk}.ics"'
        return response


class EventAffectedExportView(ConditionalLoginRequiredMixin, View):
    """
    Every affected device, VM and other thing of an event as one file:
    ?format=csv (default), xlsx or pdf. Only objects the user may view.
    """

    def get(self, request, pk):
        event = get_object_or_404(Event.objects.restrict(request.user, 'view'), pk=pk)
        kind = request.GET.get('format', 'csv')
        if kind not in export.FORMATS:
            raise Http404
        targets = Targets(event)
        devices = affected_devices(event, targets).restrict(request.user, 'view').select_related('site', 'cluster', 'role')
        vms = affected_vms(event, targets).restrict(request.user, 'view').select_related('site', 'cluster', 'role')
        head = export.headers()
        # Links with the NetBox address: the netbox_url setting, else the address this request came to.
        def link(path):
            url = ical.absolute_url(path)
            return url if url != path else request.build_absolute_uri(path)

        body = export.rows(devices.order_by('name'), vms.order_by('name'), event.other_affected, link)
        if kind == 'csv':
            data = export.to_csv(head, body)
        elif kind == 'xlsx':
            data = export.to_xlsx(head, body, event.title)
        else:
            subtitle = _('Affected objects: {count}. Exported {when}.').format(
                count=len(body), when=date_format(timezone.localtime(), 'SHORT_DATETIME_FORMAT'))
            data = export.to_pdf(head, body, event.title, subtitle)
        extension, content_type = export.FORMATS[kind]
        response = HttpResponse(data, content_type=content_type)
        response['Content-Disposition'] = f'attachment; filename="event-{event.pk}-affected.{extension}"'
        return response


def _describer(user):
    """What an event concerns, in words (the iCal LOCATION), naming only objects `user` may view."""
    return lambda event: describe(event, user=user)


def _placer(user):
    """Where an event happens, in words (the iCal LOCATION), naming only places `user` may view."""
    return lambda event: event.where_text(user)


#
# Calendar pages
#

def filtered_events(request, drop=()):
    """The events the user may view, narrowed by the page's filters (without `drop`)."""
    queryset = Event.objects.restrict(request.user, 'view')
    data = request.GET.copy()
    for key in drop:
        data.pop(key, None)
    return filtersets.EventFilterSet(data, queryset, request=request).qs


def filter_query(request, drop=()):
    """The page's filters as a query string, without `drop`, for links that keep them."""
    query = request.GET.copy()
    for key in ('year', 'month', 'start', 'days', *drop):
        query.pop(key, None)
    return query.urlencode()


class MonthView(ConditionalLoginRequiredMixin, View):
    """The month calendar: whole weeks, each day with its events."""

    def get(self, request):
        if not request.user.has_perm('netbox_calendar.view_event'):
            raise PermissionDenied
        today = timezone.localdate()
        try:
            year = int(request.GET.get('year', today.year))
            month = int(request.GET.get('month', today.month))
            shown = date(year, month, 1)
            if not MIN_YEAR <= year <= MAX_YEAR:
                # The weeks around the first and last years overflow the date range.
                raise ValueError
        except ValueError:
            shown = today.replace(day=1)
        first_weekday = plugin_settings.first_weekday()
        first, last = agenda.month_bounds(shown.year, shown.month, first_weekday)
        after = agenda.local_midnight(first)
        before = agenda.local_midnight(last + timedelta(days=1))
        entries = agenda.entries(filtered_events(request), after, before, request.user)
        previous = (shown - timedelta(days=1)).replace(day=1)
        following = (shown + timedelta(days=32)).replace(day=1)
        return render(request, 'netbox_calendar/month.html', {
            'shown': shown,
            'weeks': agenda.month_grid(shown.year, shown.month, entries, first_weekday),
            'weekday_names': agenda.weekday_names(first_weekday),
            'previous': previous,
            'following': following,
            'today': today,
            'query': filter_query(request),
            'filter_form': forms.CalendarFilterForm(request.GET),
            'keep_month': {'year': shown.year, 'month': shown.month},
            'active_tab': 'month',
        })


class TimelineView(ConditionalLoginRequiredMixin, View):
    """Every event in date order, grouped by day: from today on, or past ones."""
    STEP = 30

    def get(self, request):
        if not request.user.has_perm('netbox_calendar.view_event'):
            raise PermissionDenied
        today = timezone.localdate()
        past = request.GET.get('past') == 'true'
        try:
            days = max(1, min(int(request.GET.get('days', self.STEP)), 3660))
        except ValueError:
            days = self.STEP
        if past:
            after = agenda.local_midnight(today - timedelta(days=days))
            before = timezone.now()
        else:
            after = timezone.now()
            before = agenda.local_midnight(today + timedelta(days=days + 1))
        events = filtered_events(request)
        if past:
            # Ongoing events are never past, but the days they have been going on are: list them too.
            ongoing = filtered_events(request, drop=('past',)).filter(ongoing=True)
            events = Event.objects.filter(Q(pk__in=events.values('pk')) | Q(pk__in=ongoing.values('pk')))
        entries = agenda.entries(events, after, before, request.user)
        link_names(entries, request.user)
        groups = agenda.by_day(
            entries, first_day=None if past else today, days=(timezone.localtime(after).date(), today),
        )
        if past:
            groups.reverse()
        return render(request, 'netbox_calendar/timeline.html', {
            'groups': groups,
            'past': past,
            'days': days,
            'more_days': days + self.STEP,
            'today': today,
            'query': filter_query(request, drop=('past',)),
            'filter_form': forms.CalendarFilterForm(request.GET),
            'keep_timeline': {'past': 'true'} if past else {},
            'active_tab': 'timeline',
        })


#
# iCal feed
#

def feed_token(user, reset=False):
    """
    The user's feed token (a FeedToken), made on first use, when reset, or
    when the stored one can't be read any more (SECRET_KEY changed).
    """
    token = FeedToken.objects.filter(user=user).first()
    if token is None or reset or not token.token:
        token = token or FeedToken(user=user)
        token.set_token(secrets.token_urlsafe(32))
        token.save()
    return token


class MyFeedView(ConditionalLoginRequiredMixin, View):
    """The user's personal feed address, with optional filters, and a reset button."""

    def get(self, request):
        if not request.user.is_authenticated:
            return redirect(f"{reverse('login')}?next={request.path}")
        token = feed_token(request.user)
        path = reverse('plugins:netbox_calendar:feed', args=[token.token])
        return render(request, 'netbox_calendar/feed.html', {
            'enabled': plugin_settings.on('ical_feeds'),
            # The netbox_url setting when set, else the address this page was opened at.
            'feed_url': ical.absolute_url(path) if plugin_settings.get_setting('netbox_url') else
            request.build_absolute_uri(path),
            'base_url': plugin_settings.get_setting('netbox_url') or '',
            'event_types': EventType.objects.restrict(request.user, 'view'),
            'sync_providers': sync_cards(request),
            'scope_choices': CalendarConnection.SCOPE_CHOICES,
            'active_tab': 'feed',
        })

    def post(self, request):
        if not request.user.is_authenticated:
            raise PermissionDenied
        feed_token(request.user, reset=True)
        messages.success(request, _('Your feed has a new address. The old one no longer works.'))
        return redirect('plugins:netbox_calendar:my_feed')


# NetBox may require a login on every page (LOGIN_REQUIRED); calendar apps can't sign in.
@method_decorator(login_not_required, name='dispatch')
class FeedView(View):
    """
    A user's events as an iCal feed, for Outlook and other calendars. No
    login: the secret token in the address stands for the user, and the
    feed holds only events that user may view. Filters as on the event list
    (event_type, status, mine, tag, ...) narrow it.
    """

    def get(self, request, token):
        if not plugin_settings.on('ical_feeds'):
            raise Http404
        found = FeedToken.find(token)
        if found is None or not found.user.is_active:
            raise Http404
        user = found.user
        request.user = user
        # Events waiting for approval in netbox-change-approval are left out until approved.
        queryset = Event.objects.restrict(user, 'view').exclude(pk__in=integrations.all_awaiting_approval())
        queryset = filtersets.EventFilterSet(request.GET, queryset, request=request).qs
        # Single events from the last 90 days on; repeating series whole. Ongoing
        # events have no end to show in a calendar: left out until resolved.
        since = timezone.now() - timedelta(days=90)
        queryset = queryset.filter(ongoing=False).filter(Q(end__gte=since) | ~Q(rrule='')).select_related(
            'event_type', 'event_owner',
        ).prefetch_related('occurrence_changes')
        text = ical.calendar(queryset, name=_('NetBox events'), describe=_describer(user), where=_placer(user),
                             refresh='PT1H')
        response = HttpResponse(text, content_type='text/calendar; charset=utf-8')
        # Shown inline, never cached by proxies: the feed is personal.
        response['Content-Disposition'] = 'inline; filename="netbox-events.ics"'
        response['Cache-Control'] = 'private, no-cache'
        return response


#
# Calendar sync (sync/)
#

#: Where the sign-in state waits in the session between connect and callback.
_SESSION_KEY = 'netbox_calendar_sync'


def sync_redirect_uri(request, provider):
    """The callback address registered with the provider (the Entra app's redirect URI)."""
    path = reverse('plugins:netbox_calendar:sync_callback', args=[provider.name])
    if plugin_settings.get_setting('netbox_url'):
        return ical.absolute_url(path)
    return request.build_absolute_uri(path)


def sync_cards(request):
    """One entry per enabled provider for the Calendar Feed page, with the user's connection."""
    from . import sync

    connections = {
        row.provider: row for row in CalendarConnection.objects.filter(user=request.user)
    }
    return [
        {'provider': provider, 'ready': provider.is_ready(), 'connection': connections.get(provider.name)}
        for provider in sync.enabled_providers()
    ]


def _provider_or_404(name):
    from . import sync

    provider = sync.get_provider(name)
    if provider is None or not provider.is_enabled():
        raise Http404
    return provider


def _back(request, default='plugins:netbox_calendar:my_feed'):
    """The page to return to: a local `return_url`, else `default`."""
    url = request.POST.get('return_url') or request.GET.get('return_url') or ''
    if url and url_has_allowed_host_and_scheme(url, allowed_hosts={request.get_host()}):
        return redirect(url)
    return redirect(default)


class SyncConnectView(ConditionalLoginRequiredMixin, View):
    """
    Connecting a calendar. GET (OAuth providers): send the browser to the
    provider's sign-in, with a one-time state and a PKCE challenge. POST
    (CalDAV): check the server, user name and password.
    """

    def get(self, request, provider):
        if not request.user.is_authenticated:
            return redirect(f"{reverse('login')}?next={request.path}")
        provider = _provider_or_404(provider)
        if not provider.is_ready() or not provider.uses_oauth:
            messages.error(request, _('{provider} sync is not set up yet. Ask an admin.').format(
                provider=provider.label,
            ))
            return redirect('plugins:netbox_calendar:my_feed')
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
        request.session[_SESSION_KEY] = {'provider': provider.name, 'state': state, 'verifier': verifier}
        return redirect(provider.authorize_url(
            sync_redirect_uri(request, provider), state, challenge, login_hint=request.user.email or '',
        ))


    def post(self, request, provider):
        """Providers that take a server, user name and password (CalDAV): check them and connect."""
        from .sync import engine
        from .sync.base import SyncError

        if not request.user.is_authenticated:
            raise PermissionDenied
        provider = _provider_or_404(provider)
        if provider.uses_oauth or not provider.is_ready():
            raise Http404
        connection = CalendarConnection.objects.filter(user=request.user, provider=provider.name).first() or \
            CalendarConnection(user=request.user, provider=provider.name)
        try:
            provider.connect_password(
                connection, request.POST.get('server', ''), request.POST.get('username', '').strip(),
                request.POST.get('password', ''),
            )
        except SyncError as error:
            messages.error(request, _('{provider} did not connect: {reason}').format(
                provider=provider.label, reason=error,
            ))
            return redirect('plugins:netbox_calendar:my_feed')
        connection.status = CalendarConnection.STATUS_ACTIVE
        connection.last_error = ''
        connection.save()
        engine.enqueue('sync_one', connection.pk)
        messages.success(request, _('{provider} is connected. Your events will appear there in a minute or two.').format(
            provider=provider.label,
        ))
        return redirect('plugins:netbox_calendar:my_feed')


class SyncCallbackView(ConditionalLoginRequiredMixin, View):
    """Where the provider sends the browser back after sign-in: store the tokens and start the first sync."""

    def get(self, request, provider):
        from .sync import engine
        from .sync.base import SyncError

        if not request.user.is_authenticated:
            return redirect(f"{reverse('login')}?next={request.path}")
        provider = _provider_or_404(provider)
        if not provider.uses_oauth:
            raise Http404
        waiting = request.session.pop(_SESSION_KEY, None) or {}
        back = redirect('plugins:netbox_calendar:my_feed')
        if request.GET.get('error'):
            # Declined, or the organization doesn't allow the app yet.
            messages.error(request, _('{provider} did not connect: {reason}').format(
                provider=provider.label,
                reason=request.GET.get('error_description') or request.GET.get('error'),
            ))
            return back
        state = request.GET.get('state', '')
        if waiting.get('provider') != provider.name or not state or \
                not secrets.compare_digest(waiting.get('state', ''), state):
            messages.error(request, _('The sign-in could not be matched to this browser. Try connecting again.'))
            return back
        connection = CalendarConnection.objects.filter(user=request.user, provider=provider.name).first() or \
            CalendarConnection(user=request.user, provider=provider.name)
        try:
            provider.finish(connection, request.GET.get('code', ''), sync_redirect_uri(request, provider),
                            waiting['verifier'])
        except SyncError as error:
            messages.error(request, _('{provider} did not connect: {reason}').format(
                provider=provider.label, reason=error,
            ))
            return back
        connection.status = CalendarConnection.STATUS_ACTIVE
        connection.last_error = ''
        connection.save()
        engine.enqueue('sync_one', connection.pk)
        messages.success(request, _('{provider} is connected. Your events will appear there in a minute or two.').format(
            provider=provider.label,
        ))
        return back


class SyncConnectionView(ConditionalLoginRequiredMixin, View):
    """
    Buttons on a connection: Sync now, which events, Disconnect. Users act
    on their own connections; superusers on anyone's (the admin page).
    """

    def post(self, request, pk):
        from .sync import engine

        if not request.user.is_authenticated:
            raise PermissionDenied
        connection = get_object_or_404(CalendarConnection, pk=pk)
        if connection.user_id != request.user.pk and not request.user.is_superuser:
            raise PermissionDenied
        action = request.POST.get('action')
        if action == 'disconnect':
            remove = request.POST.get('remove_calendar') == 'on'
            label = connection.provider_label
            engine.disconnect(connection, remove_calendar=remove)
            messages.success(request, _('{provider} is disconnected.').format(provider=label))
        elif action == 'scope' and request.POST.get('scope') in dict(CalendarConnection.SCOPE_CHOICES):
            connection.scope = request.POST['scope']
            connection.save(update_fields=('scope',))
            engine.enqueue('sync_one', connection.pk)
            messages.success(request, _('Saved. The calendar is being updated.'))
        elif action == 'sync':
            if connection.status != CalendarConnection.STATUS_EXPIRED:
                connection.status = CalendarConnection.STATUS_ACTIVE
                connection.save(update_fields=('status',))
            engine.enqueue('sync_one', connection.pk)
            messages.success(request, _('Sync started. It runs in the background.'))
        return _back(request)


class SyncAdminView(ConditionalLoginRequiredMixin, View):
    """Calendar -> Calendar Sync, superusers only: setup state and every connected user."""

    def get(self, request):
        from . import sync

        if not request.user.is_authenticated:
            return redirect(f"{reverse('login')}?next={request.path}")
        if not request.user.is_superuser:
            raise PermissionDenied(_('Only superusers can see calendar sync connections.'))
        providers = [
            {
                'provider': provider,
                'enabled': provider.is_enabled(),
                'missing': provider.missing_settings(),
                'redirect_uri': sync_redirect_uri(request, provider) if provider.uses_oauth else '',
            }
            for provider in sync.PROVIDERS.values()
        ]
        connections = CalendarConnection.objects.select_related('user').annotate(
            synced_count=Count('synced'),
        )
        return render(request, 'netbox_calendar/sync_admin.html', {
            'providers': providers, 'connections': connections,
        })


#
# Settings
#

class SettingsView(ConditionalLoginRequiredMixin, View):
    """Calendar -> Settings, superusers only. See plugin_settings.py."""

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect(f"{reverse('login')}?next={request.path}")
        if not request.user.is_superuser:
            raise PermissionDenied(_('Only superusers can change Calendar settings.'))
        return super().dispatch(request, *args, **kwargs)

    @staticmethod
    def _tab(request):
        """The tab in ?tab=, else the first one."""
        return plugin_settings.TAB_BY_SLUG.get(request.GET.get('tab'), plugin_settings.TABS[0])

    @staticmethod
    def _tab_url(tab):
        return f"{reverse('plugins:netbox_calendar:settings')}?tab={tab.slug}"

    def _render(self, request, tab, form):
        saved = {row.key: row for row in PluginSetting.objects.select_related('updated_by')}
        rows = [
            {'field': form[setting.key], 'source': plugin_settings.source(setting.key), 'saved': saved.get(setting.key)}
            for setting in form.settings
        ]
        # Each tab shows how many of its settings are saved here, like the
        # counts on NetBox's object tabs.
        tabs = [
            {'tab': other, 'saved': sum(key in saved for key in other.keys)}
            for other in plugin_settings.TABS
        ]
        return render(request, 'netbox_calendar/settings.html', {
            'form': form, 'rows': rows, 'tab': tab, 'tabs': tabs,
        })

    def get(self, request):
        tab = self._tab(request)
        return self._render(request, tab, forms.SettingsForm(keys=tab.keys))

    def post(self, request):
        tab = self._tab(request)
        reset_key = request.POST.get('reset')
        if reset_key in plugin_settings.BY_KEY:
            plugin_settings.reset(reset_key)
            messages.success(request, _('{setting} now follows configuration.py.').format(
                setting=plugin_settings.BY_KEY[reset_key].label,
            ))
            return redirect(self._tab_url(tab))
        form = forms.SettingsForm(request.POST, keys=tab.keys)
        if not form.is_valid():
            return self._render(request, tab, form)
        for key, value in form.stored_values().items():
            plugin_settings.save(key, value, user=request.user)
        messages.success(request, _('{tab} settings saved.').format(tab=tab.label))
        return redirect(self._tab_url(tab))


#
# Compliance rules
#

@register_model_view(ComplianceRule, 'list', path='', detail=False)
class ComplianceRuleListView(generic.ObjectListView):
    queryset = ComplianceRule.objects.prefetch_related('event_types')
    filterset = filtersets.ComplianceRuleFilterSet
    filterset_form = forms.ComplianceRuleFilterForm
    table = tables.ComplianceRuleTable


def schedule_url(rule, rows, limit=200):
    """
    The event form, filled in to schedule an event of the rule's first type
    for these devices and VMs (at most `limit`, so the address stays short).
    """
    event_type = rule.event_types.first()
    params = []
    if event_type:
        params += [('event_type', event_type.pk), ('title', str(event_type))]
    for row in rows[:limit]:
        params.append((forms.target_field(row.obj._meta.label_lower), row.obj.pk))
    params.append(('return_url', rule.get_absolute_url()))
    return reverse('plugins:netbox_calendar:event_add') + '?' + urlencode(params)


@register_model_view(ComplianceRule)
class ComplianceRuleView(generic.ObjectView):
    """
    A rule and where each device and VM it covers stands, worked out now
    (compliance.check()), worst first. ?status= shows one status only.
    """
    queryset = ComplianceRule.objects.prefetch_related('event_types', 'notify_users')

    def get_extra_context(self, request, instance):
        rows = compliance.check(instance)
        # Only the devices and VMs this user may see.
        may_view = {
            Device: set(Device.objects.restrict(request.user, 'view').values_list('pk', flat=True)),
            VirtualMachine: set(VirtualMachine.objects.restrict(request.user, 'view').values_list('pk', flat=True)),
        }
        rows = [row for row in rows if row.obj.pk in may_view[type(row.obj)]]
        counts = {value: 0 for value in ComplianceStatusChoices.values()}
        for row in rows:
            counts[row.status] += 1
        status = request.GET.get('status', '')
        shown = [row for row in rows if row.status == status] if status in counts else rows
        attention = [row for row in rows if row.status in ComplianceStatusChoices.NOTIFY]
        # The rule's objects; those the user may not view without their names.
        links = list(instance.links.select_related('object_type'))
        hidden = hidden_links(links, request.user)
        for link in links:
            link.hidden = link.pk in hidden
        return {
            'rule_links': links,
            'rows': shown,
            'total': len(rows),
            'status': status if status in counts else '',
            'statuses': [
                (value, label, ComplianceStatusChoices.colors[value], counts[value])
                for value, label in ComplianceStatusChoices
            ],
            'can_schedule': request.user.has_perm('netbox_calendar.add_event'),
            'schedule_all_url': schedule_url(instance, attention) if attention else None,
            'schedule_all_count': len(attention),
            'schedule_urls': {row.key: schedule_url(instance, [row]) for row in shown},
        }


@register_model_view(ComplianceRule, 'add', detail=False)
@register_model_view(ComplianceRule, 'edit')
class ComplianceRuleEditView(generic.ObjectEditView):
    queryset = ComplianceRule.objects.all()
    form = forms.ComplianceRuleForm
    # The objects section is the event form's rows (inc/targets.html).
    template_name = 'netbox_calendar/compliancerule_edit.html'
    htmx_template_name = 'netbox_calendar/inc/event_form.html'


@register_model_view(ComplianceRule, 'delete')
class ComplianceRuleDeleteView(generic.ObjectDeleteView):
    queryset = ComplianceRule.objects.all()


@register_model_view(ComplianceRule, 'bulk_edit', path='edit', detail=False)
class ComplianceRuleBulkEditView(generic.BulkEditView):
    queryset = ComplianceRule.objects.all()
    filterset = filtersets.ComplianceRuleFilterSet
    table = tables.ComplianceRuleTable
    form = forms.ComplianceRuleBulkEditForm


@register_model_view(ComplianceRule, 'bulk_delete', path='delete', detail=False)
class ComplianceRuleBulkDeleteView(generic.BulkDeleteView):
    queryset = ComplianceRule.objects.all()
    filterset = filtersets.ComplianceRuleFilterSet
    table = tables.ComplianceRuleTable
