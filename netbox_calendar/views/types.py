"""Event types and event roles."""
from netbox.views import generic
from utilities.query import count_related
from utilities.views import register_model_view

from .. import filtersets, forms, tables
from ..models import Event, EventRole, EventType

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
