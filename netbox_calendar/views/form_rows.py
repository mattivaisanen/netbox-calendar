"""Parts of the event form loaded on their own (HTMX): new rows, and what the picked objects cover."""
import secrets

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.shortcuts import render
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.text import capfirst
from django.utils.translation import gettext as _
from django.views.generic import View

from dcim.models import Device
from utilities.views import ConditionalLoginRequiredMixin
from virtualization.models import VirtualMachine

from .. import forms
from ..lookup import DEVICE_MATCHES, Targets, affected_devices, affected_vms
from ..models import ComplianceRule, Event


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
            criteria.append(format_html(_('that match the filter <code>{}</code>'), event.filter_query))
        if criteria:
            joined = mark_safe(format_html(' <strong>{}</strong> ', _('and')).join(criteria))
            included.append(format_html(_('Devices and VMs with {}'), joined))
        included += [_phrase(objs, first=True) for objs in _by_type(targets.picked)]
        if event.filter_object_type_id and not targets.filter_is_criterion and targets.filter_model:
            included.append(format_html(
                _('{} that match the filter <code>{}</code>'),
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
