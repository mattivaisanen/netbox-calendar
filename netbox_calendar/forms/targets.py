"""The objects section of the event and compliance rule forms: rows that include or exclude objects."""
import re
from datetime import datetime

from django import forms
from django.contrib.contenttypes.models import ContentType
from django.db.models import CharField
from django.db.models.functions import Lower
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from utilities.forms.fields import DynamicModelMultipleChoiceField

from .. import plugin_settings
from ..lookup import DEVICE_MATCHES, EXCLUDABLE, linkable_types
from .common import form_editor, viewable

#: Included or excluded objects, in the event form's field names.
INCLUDE, EXCLUDE = 'include', 'exclude'


#: Kinds of object listed first when adding objects to an event, in this order.
COMMON_TYPES = (
    'dcim.device', 'virtualization.virtualmachine', 'dcim.devicerole', 'dcim.devicetype', 'dcim.manufacturer',
    'dcim.platform', 'dcim.site', 'dcim.location', 'dcim.region', 'dcim.sitegroup', 'dcim.rack',
    'virtualization.cluster', 'tenancy.tenant', 'extras.tag', 'ipam.vlan', 'circuits.circuit',
)


def type_label(content_type):
    """"dcim.site" for the content type of sites."""
    return f'{content_type.app_label}.{content_type.model}'


def target_field(label, exclude=False):
    """The event form's field for included or excluded objects of `label` ("dcim.site" -> "include__dcim__site")."""
    app_label, model = label.split('.')
    return f'{EXCLUDE if exclude else INCLUDE}__{app_label}__{model}'


def parse_target_field(name):
    """(label, exclude) of a field name made by target_field(), or None for any other name."""
    parts = name.split('__')
    if len(parts) != 3 or parts[0] not in (INCLUDE, EXCLUDE):
        return None
    return f'{parts[1]}.{parts[2]}', parts[0] == EXCLUDE


def type_order(label):
    return (COMMON_TYPES.index(label) if label in COMMON_TYPES else len(COMMON_TYPES), label)


def _as_list(value):
    if value in (None, ''):
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


#: Sent with the event form when its objects section was shown, so saving
#: knows an empty section means "no objects" (and not "left out").
OBJECTS_SHOWN = 'objects_shown'


def target_type_groups(exclude=False):
    """
    The type menu of one objects row, as [(group, [(label, name)])]: kinds
    that pick devices and VMs by where or what they are, then specific
    objects. An exclude row offers only the kinds that can be excluded.
    """
    types = {type_label(content_type): content_type for content_type in linkable_types()}
    ordered = sorted(types, key=type_order)
    if exclude:
        ordered = [label for label in ordered if label in EXCLUDABLE]
    # Without the scope roll-up a site, role, ... is just one more object.
    matching = DEVICE_MATCHES if plugin_settings.get_setting('scope_rollup', True) else ()
    groups = [
        (_('Devices and virtual machines '
           'by'), [(label, types[label].name.capitalize()) for label in ordered if label in matching]),
        (_('Specific objects'), [
            (label, types[label].name.capitalize()) for label in ordered if label not in matching
        ]),
    ]
    return [(group, options) for group, options in groups if options]


def target_picker(label):
    """The objects picker of one row, for objects of type `label` ("dcim.site")."""
    model = ContentType.objects.get_by_natural_key(*label.split('.')).model_class()
    field = DynamicModelMultipleChoiceField(
        queryset=model.objects.all(), required=False, label=model._meta.verbose_name_plural.capitalize(),
    )
    use_picker_api(field, label)
    return field


def use_picker_api(field, label):
    """
    Point a picker at this plugin's search where NetBox's own falls short:
    NetBox finds cables by label only, so an unlabelled cable ("#121") could
    not be picked. See api.views.CableSearchViewSet.
    """
    if label == 'dcim.cable':
        field.widget.attrs['data-url'] = reverse('plugins-api:netbox_calendar-api:cable-list')


#: The most names one paste resolves; the rest are left out.
PASTE_LIMIT = 500


#: Fields a pasted name is looked up in, first match wins (a circuit's ID, a tag's slug, a cable's label, ...).
PASTE_FIELDS = ('name', 'cid', 'model', 'slug', 'label')


def split_pasted(text):
    """Names pasted as a list: one per line, or separated by commas, semicolons or tabs."""
    names = []
    for name in re.split(r'[,;\t\r\n]', text or ''):
        name = name.strip()
        if name and name.lower() not in {n.lower() for n in names}:
            names.append(name)
    return names[:PASTE_LIMIT]


def resolve_pasted(label, text, user):
    """
    The objects of type `label` named in pasted `text`, as (pks, missing):
    the primary keys found and the names that matched nothing. Names are
    matched without regard to case, in the first of PASTE_FIELDS the model
    has that matches. Only objects `user` may view are found. A name shared
    by several objects (devices of the same name at two sites) finds them all.
    """
    model = ContentType.objects.get_by_natural_key(*label.split('.')).model_class()
    queryset = model.objects.restrict(user, 'view')
    # Only text fields: a "model" or "name" that is something else is skipped.
    field_names = {field.name for field in model._meta.get_fields() if isinstance(field, CharField)}
    wanted = {name.lower(): name for name in split_pasted(text)}

    pks = []
    for field in PASTE_FIELDS:
        if field not in field_names or not wanted:
            continue
        # One query per field: lower-case both sides and match the whole list at once.
        rows = queryset.annotate(_pasted=Lower(field)).filter(_pasted__in=list(wanted)).values_list('pk', '_pasted')
        for pk, found in rows:
            pks.append(pk)
            wanted.pop(found, None)
    return pks, list(wanted.values())


class TargetRowForm(forms.Form):
    """
    One row of the event form's objects section on its own: include or
    exclude, a type, and a picker of that type. Drawn by the row view when a
    row is added or its mode or type changes (inc/target_row.html).
    """
    def __init__(self, exclude=False, label='', values=(), *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.exclude = exclude
        self.type_groups = target_type_groups(exclude)
        offered = {value for _group, options in self.type_groups for value, _name in options}
        # A type this mode does not offer (a circuit switched to Exclude) starts the row over.
        self.label = label if label in offered else ''
        self.picker = None
        if self.label:
            name = target_field(self.label, exclude)
            self.fields[name] = target_picker(self.label)
            self.initial[name] = list(values)
            self.picker = self[name]


class LoadedAtMixin:
    """
    When the edit form was opened, sent back with it (the hidden `loaded_at`
    field of forms that have one). Saving a form is then told apart from
    what others did on the object in the meantime.
    """
    #: The hidden field holding the moment the form was opened.
    LOADED_AT = 'loaded_at'

    @property
    def loaded_at(self):
        """When the form was opened (an aware datetime), or None when not known."""
        try:
            value = datetime.fromisoformat(self.data.get(self.LOADED_AT) or '')
        except (TypeError, ValueError):
            return None
        return timezone.make_aware(value) if timezone.is_naive(value) else value

    def added_since_loaded(self, row):
        """Whether `row` (a link, person or task) was added after the form was opened."""
        loaded_at = self.loaded_at
        return loaded_at is not None and row.created is not None and row.created > loaded_at


class TargetFieldsMixin(LoadedAtMixin):
    """
    The event form's objects: a list of rows, each "include or exclude, one
    type of object, the objects". One picker field per type and mode in use
    (named by target_field()); rows are added, changed and removed in the
    page without redrawing the form (EventTargetRowView). Opening the form
    shows a row per kind the event links now. See lookup.py for how the rows
    combine.
    """
    # Heading of the rows section; the event form calls it Scope.
    target_heading = _('Objects')
    # How the Result preview names the saved object being edited (views.form_targets).
    target_source = 'event'

    def setup_target_fields(self):
        types = {type_label(content_type): content_type for content_type in linkable_types()}

        # What each picker shows: the values sent with the form (or in the
        # address), and the event's links when the form is first opened.
        source = self.data if self.is_bound else self.initial
        values = {}
        if self.instance.pk and not self.is_bound and OBJECTS_SHOWN not in source:
            for link in self.instance.links.select_related('object_type'):
                values.setdefault(target_field(type_label(link.object_type), link.exclude), []).append(link.object_id)
        for key in source:
            if parse_target_field(key):
                values[key] = source.getlist(key) if hasattr(source, 'getlist') else _as_list(source[key])

        self.target_names = []
        for name in sorted(values, key=lambda n: (parse_target_field(n)[1], type_order(parse_target_field(n)[0]))):
            label, exclude = parse_target_field(name)
            if label not in types or (exclude and label not in EXCLUDABLE):
                continue
            self.fields[name] = target_picker(label)
            if not self.is_bound:
                self.initial[name] = values[name]
            self.target_names.append(name)

    @property
    def target_rows(self):
        """The rows for the template: exclude, type and picker (a bound field) of each."""
        rows = []
        for name in self.target_names:
            label, exclude = parse_target_field(name)
            rows.append({
                'exclude': exclude, 'label': label, 'picker': self[name],
                'type_groups': target_type_groups(exclude),
            })
        return rows

    def clean_targets(self):
        """An object can't be both included and excluded."""
        for name in self.target_names:
            label, exclude = parse_target_field(name)
            if exclude:
                both = set(self.cleaned_data.get(name) or ()) & set(self.cleaned_data.get(target_field(label)) or ())
                if both:
                    self.add_error(name, _('These objects are both included and excluded: {objects}.').format(
                        objects=', '.join(str(obj) for obj in both),
                    ))

    def save_targets(self, event):
        """
        Make the event's (or compliance rule's) links match the pickers: link what was added, unlink
        what was taken out, switch what moved between included and excluded.
        Links to objects deleted since are kept (the event page shows them),
        and so are links to objects the editor may not view: the pickers
        never showed them, so leaving them out does not mean "unlink".
        """
        if OBJECTS_SHOWN not in self.data and not self.target_names:
            # Sent without the objects section (by a script, say): leave the links be.
            return
        editor = form_editor(self)
        wanted = {}
        for name in self.target_names:
            _label, exclude = parse_target_field(name)
            for obj in self.cleaned_data.get(name) or ():
                wanted[(ContentType.objects.get_for_model(obj).pk, obj.pk)] = (obj, exclude)
        for link in event.links.select_related('object_type'):
            key = (link.object_type_id, link.object_id)
            if key in wanted:
                _obj, exclude = wanted.pop(key)
                if link.exclude != exclude:
                    link.snapshot()
                    link.exclude = exclude
                    link.save()
            elif link.object is not None and viewable(editor, link.object) and not self.added_since_loaded(link):
                # Only what the editor could see in the pickers can be taken out; a
                # link added by someone else after the form was opened stays.
                link.snapshot()
                link.delete()
        for (type_id, object_id), (obj, exclude) in wanted.items():
            # An event's EventObject, or a compliance rule's ComplianceRuleObject.
            event.links.create(
                object_type_id=type_id, object_id=object_id, object_repr=str(obj)[:200], exclude=exclude,
            )
