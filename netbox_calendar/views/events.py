"""The event list, the event page, its tables, and adding, editing and deleting events."""
from datetime import timedelta

from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.generic import View

from dcim.models import Cable, Device, Interface
from netbox.views import generic
from utilities.exceptions import AbortRequest
from utilities.views import ConditionalLoginRequiredMixin, register_model_view
from virtualization.models import VirtualMachine

from .. import filtersets, forms, recurrence, tables
from ..lookup import Targets, affected_devices, affected_interfaces, affected_vms, describe, visible
from ..models import Event, ended_ids
from ..overrun import overrun
from ..permissions import can_edit, editable
from .event_context import (
    conflicts,
    filter_count,
    journal_context,
    live_context,
    live_seconds,
    live_token,
    occurrence_from,
    target_groups,
    task_context,
)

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
        # The list's filters, for the Month and Timeline links. Paging, sorting
        # and the past split belong to this list only.
        calendar = request.GET.copy()
        for key in ('page', 'per_page', 'sort', 'past', 'embedded', 'export'):
            calendar.pop(key, None)
        if not self.split_past:
            return {'split_past': False, 'calendar_query': calendar.urlencode()}
        params = request.GET.copy()
        for key in ('page', 'sort'):
            params.pop(key, None)
        params['past'] = 'true'
        past_count = self.filterset(params, self.unfiltered, request=request).qs.count()
        list_query = params.urlencode()
        params['embedded'] = 'true'
        return {
            'split_past': True,
            'calendar_query': calendar.urlencode(),
            'past_count': past_count,
            'past_list_query': list_query,
            'past_table_query': params.urlencode(),
        }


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
        over = overrun(instance, now)
        # Which occurrence the Tasks card shows: the one asked for (the link by
        # the Overrun badge), else an overrun one while no other is running,
        # else the shown one.
        if instance.rrule and request.GET.get('occurrence'):
            tasks_for = occurrence_from(instance, request.GET['occurrence'])
        elif over and not shown.is_running(now):
            tasks_for = over.occurrence
        else:
            tasks_for = shown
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
            # Ended with tasks still open: a badge by the status.
            'overrun': over,
            **task_context(request, instance, tasks_for),
            **journal_context(request, instance),
            **live_context(instance, tasks_for),
        }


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
            raise AbortRequest(_('You do not have permission to change event {id}.').format(id=instance.pk))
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
