"""Compliance rules."""
from urllib.parse import urlencode

from django.urls import reverse

from dcim.models import Device
from netbox.object_actions import AddObject, BulkDelete, BulkEdit, BulkExport
from netbox.views import generic
from utilities.views import register_model_view
from virtualization.models import VirtualMachine

from .. import compliance, filtersets, forms, tables
from ..choices import ComplianceStatusChoices
from ..lookup import hidden_links
from ..models import ComplianceRule


@register_model_view(ComplianceRule, 'list', path='', detail=False)
class ComplianceRuleListView(generic.ObjectListView):
    queryset = ComplianceRule.objects.prefetch_related('event_types')
    filterset = filtersets.ComplianceRuleFilterSet
    filterset_form = forms.ComplianceRuleFilterForm
    table = tables.ComplianceRuleTable
    # Only the actions that have a page here.
    actions = (AddObject, BulkExport, BulkEdit, BulkDelete)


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
