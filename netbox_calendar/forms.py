import re
from datetime import datetime, time, timedelta

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db.models import CharField, Q
from django.db.models.functions import Lower
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from dcim.models import Location, Region, Site, SiteGroup
from extras.forms import JournalEntryForm
from netbox.context import current_request
from netbox.forms import (
    NetBoxModelBulkEditForm, NetBoxModelFilterSetForm, NetBoxModelForm, NetBoxModelImportForm,
)
from tenancy.models import Contact
from users.models import Group
from utilities.exceptions import AbortRequest
from utilities.forms import add_blank_choice
from utilities.forms.fields import (
    ColorField, CommentField, ContentTypeChoiceField, CSVChoiceField, CSVModelChoiceField, CSVModelMultipleChoiceField,
    DynamicModelChoiceField,
    DynamicModelMultipleChoiceField, SlugField, TagFilterField,
)
from utilities.forms.rendering import FieldSet
from utilities.forms.utils import get_field_value
from utilities.forms.widgets import DatePicker, DateTimePicker, HTMXSelect

from . import plugin_settings, recurrence
from .choices import EventStatusChoices, ImpactChoices, IntervalUnitChoices, NoticeChoices, TaskListChoices
from .lookup import DEVICE_MATCHES, EXCLUDABLE, linkable_types, visible  # noqa: F401 (linkable_types used by others too)
from .models import (
    ComplianceRule, Event, EventObject, EventPerson, EventRole, EventTask, EventType, MAX_REMINDER, OccurrenceChange, SentNotice, TaskCompletion, display_name,
    ongoing_end,
)

User = get_user_model()


def form_editor(form):
    """
    The user saving `form`: the one the edit view put on the instance, else
    the user of the current request. None outside a request (a script).
    """
    editor = getattr(getattr(form, 'instance', None), '_calendar_editor', None)
    if editor is None:
        request = current_request.get()
        editor = getattr(request, 'user', None)
    return editor


def drop_hidden_pickers(form):
    """
    Take the notify pickers out of `form` when the user may not view users or
    groups. The saved values then stay as they are, instead of being emptied.
    """
    user = form_editor(form)
    if user is None:
        return
    for name, permission in (('notify_group', 'users.view_group'), ('notify_users', 'users.view_user')):
        if name in form.fields and not user.has_perm(permission):
            del form.fields[name]


def viewable(user, obj):
    """Whether `user` may view `obj`. Without a user (a script) everything is."""
    if user is None:
        return True
    return type(obj).objects.restrict(user, 'view').filter(pk=obj.pk).exists()


class InlineCheckboxes(forms.CheckboxSelectMultiple):
    """
    Tick boxes side by side, styled like NetBox's own checkboxes. NetBox's
    input template gives every <input> the "form-control" class, so Django's
    default tick boxes show up as empty text fields stacked above their labels.
    """
    template_name = 'netbox_calendar/widgets/inline_checkboxes.html'
    option_template_name = 'netbox_calendar/widgets/inline_checkbox_option.html'


def flatpickr_first_weekday():
    """The calendar's first day of the week as flatpickr counts it (0 = Sunday)."""
    return (plugin_settings.first_weekday() + 1) % 7


class CalendarPickerMixin:
    """
    NetBox's date picker (flatpickr), starting the week on the calendar's
    first weekday and shading weekends. NetBox's own setup always starts on
    Sunday; inc/form_script.html sets the picker up again.
    """
    template_name = 'netbox_calendar/widgets/picker.html'

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context['widget']['attrs']['data-first-weekday'] = flatpickr_first_weekday()
        return context


class CalendarDatePicker(CalendarPickerMixin, DatePicker):
    pass


class CalendarDateTimePicker(CalendarPickerMixin, DateTimePicker):
    pass


class ToggleButtons(forms.RadioSelect):
    """
    A choice shown as a row of buttons (one pressed). Picking another one
    redraws the When section (HTMX), showing only the field that choice uses.
    """
    template_name = 'netbox_calendar/widgets/toggle_buttons.html'


class NextTimesWidget(forms.Widget):
    """
    Read-only line with the next times a repeating event happens. Refreshed
    (HTMX) whenever a field of the When section changes; set `text` before
    rendering.
    """
    template_name = 'netbox_calendar/widgets/next_times.html'
    text = ''

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context['widget']['text'] = self.text
        return context

    def value_from_datadict(self, data, files, name):
        return None


class LengthInput(forms.TextInput):
    """
    The length box, with the end it gives (start + length) beside it in a
    muted, read-only box. Refreshed (HTMX) whenever a field of the When
    section changes; set `end_text` before rendering.
    """
    template_name = 'netbox_calendar/widgets/length_input.html'
    end_text = ''

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context['widget']['end_text'] = self.end_text
        return context


def when_text(value, all_day=False):
    """A start or end in NetBox's short date (and time) format, with the weekday: "Tue 10.11.2026 10:00"."""
    value = timezone.localtime(value)
    return f"{date_format(value, 'D')} {date_format(value, 'SHORT_DATE_FORMAT' if all_day else 'SHORT_DATETIME_FORMAT')}"


class UserLabelMixin:
    """
    Label picked users with their full name, the way NetBox's own user
    search lists them ("jdoe (Jane Doe)"), so a saved choice reads the same
    when the form is opened again.
    """
    def label_from_instance(self, obj):
        name = display_name(obj)
        return f'{obj.username} ({name})' if name != obj.username else obj.username


class UserChoiceField(UserLabelMixin, DynamicModelChoiceField):
    pass


class UserMultipleChoiceField(UserLabelMixin, DynamicModelMultipleChoiceField):
    pass

REPEAT_CHOICES = (
    (recurrence.NONE, _('Does not repeat')),
    (recurrence.DAILY, _('Daily')),
    (recurrence.WEEKLY, _('Weekly')),
    (recurrence.MONTHLY_DATE, _('Monthly on the same date')),
    (recurrence.MONTHLY_WEEKDAY, _('Monthly on the same weekday (such as the 2nd Tuesday)')),
    (recurrence.YEARLY, _('Yearly')),
    (recurrence.CUSTOM, _('Custom rule (iCal RRULE)')),
)

WEEKDAY_CHOICES = (
    ('MO', _('Mon')), ('TU', _('Tue')), ('WE', _('Wed')), ('TH', _('Thu')),
    ('FR', _('Fri')), ('SA', _('Sat')), ('SU', _('Sun')),
)

#: The longest event length the form takes: 5 years, in minutes.
MAX_LENGTH = 5 * 366 * 1440

#: "1d, 2h, 30m" in minutes.
UNITS = {'w': 7 * 1440, 'd': 1440, 'h': 60, 'm': 1}


def parse_minutes(text):
    """
    Reminder times as minutes: "1d, 2h, 30m" -> [1440, 120, 30]. A bare
    number is minutes. Empty: None. "none": [] (no reminders).
    """
    text = (text or '').strip().lower()
    if not text:
        return None
    if text in ('none', '-', '0'):
        return []
    found = []
    for part in re.split(r'[,\s]+', text):
        if not part:
            continue
        match = re.fullmatch(r'(\d+)([wdhm]?)', part)
        if not match:
            raise ValidationError(_('"{part}" is not a time; use numbers with w, d, h or m, such as 1d, 2h.').format(
                part=part,
            ))
        minutes = int(match.group(1)) * UNITS[match.group(2) or 'm']
        if minutes > MAX_REMINDER:
            raise ValidationError(_('"{part}" is too far ahead: at most 52 weeks.').format(part=part))
        found.append(minutes)
    return sorted(set(found), reverse=True)


def parse_length(text):
    """
    An event's length in minutes: "1h 30m", "2d", "1d4h"; a bare number is
    minutes. Empty: None.
    """
    text = (text or '').strip().lower()
    if not text:
        return None
    if not re.fullmatch(r'(\s*\d+\s*[wdhm]?\s*,?)+', text):
        raise ValidationError(_('"{text}" is not a length; use numbers with w, d, h or m, such as 1h 30m.').format(
            text=text,
        ))
    minutes = sum(int(count) * UNITS[unit or 'm'] for count, unit in re.findall(r'(\d+)\s*([wdhm]?)', text))
    if minutes < 1:
        raise ValidationError(_('The length must be at least one minute.'))
    if minutes > MAX_LENGTH:
        raise ValidationError(_('The length can be at most 5 years.'))
    return minutes


def format_length(minutes):
    """90 -> "1h 30m", 1440 -> "1d"."""
    parts = []
    for unit in ('d', 'h', 'm'):
        count, minutes = divmod(minutes, UNITS[unit])
        if count:
            parts.append(f'{count}{unit}')
    return ' '.join(parts) or '0m'


def format_minutes(values):
    """[1440, 90] -> "1d, 1h 30m"."""
    if values is None:
        return ''
    if not values:
        return 'none'
    parts = []
    for value in values:
        for unit in ('w', 'd', 'h', 'm'):
            if value and value % UNITS[unit] == 0:
                parts.append(f'{value // UNITS[unit]}{unit}')
                break
        else:
            parts.append('0m')
    return ', '.join(parts)


def describe_minutes(values):
    """[1440, 90] -> "1 day, 1 hour 30 minutes", for pages and choice labels."""
    names = (
        ('w', lambda n: ngettext('%(n)d week', '%(n)d weeks', n)),
        ('d', lambda n: ngettext('%(n)d day', '%(n)d days', n)),
        ('h', lambda n: ngettext('%(n)d hour', '%(n)d hours', n)),
        ('m', lambda n: ngettext('%(n)d minute', '%(n)d minutes', n)),
    )
    texts = []
    for value in values or ():
        parts = []
        for unit, name in names:
            count, value = divmod(value, UNITS[unit])
            if count:
                parts.append(name(count) % {'n': count})
        texts.append(' '.join(parts) or _('at the start'))
    return ', '.join(texts)


#: Reminder times offered as tick boxes, in minutes before the start.
REMINDER_PRESETS = (15, 30, 60, 120, 1440, 2 * 1440, 10080)

#: Where an event's reminders come from.
REMINDERS_FROM_TYPE = 'type'
REMINDERS_OWN = 'own'
REMINDERS_NONE = 'none'
REMINDER_SOURCE_CHOICES = (
    (REMINDERS_FROM_TYPE, _("Same as the event type")),
    (REMINDERS_OWN, _('Pick for this event')),
    (REMINDERS_NONE, _('No reminders')),
)


def initial_minutes(value):
    """Minutes passed in a URL ("60" or a list of strings) as a list; None when empty or unreadable."""
    if isinstance(value, str):
        value = value.split(',')
    try:
        return [int(v) for v in value if str(v).strip()] or None
    except (TypeError, ValueError):
        return None


class ReminderFieldsMixin:
    """
    Reminders as tick boxes for common times, plus a text box for any
    other time ("3d, 45m"). Both together make the stored list of minutes.
    """
    def setup_reminder_fields(self, values):
        """Fill the two fields from stored `values` (minutes), unless the form is bound."""
        if self.is_bound or values is None:
            return
        self.initial.setdefault('reminder_presets', [str(v) for v in values if v in REMINDER_PRESETS])
        other = [v for v in values if v not in REMINDER_PRESETS]
        self.initial.setdefault('reminder_other', format_minutes(other) if other else '')

    def clean_reminder_other(self):
        return parse_minutes(self.cleaned_data.get('reminder_other')) or []

    def picked_reminders(self):
        """The ticked and typed times as one list of minutes, longest first."""
        picked = {int(v) for v in self.cleaned_data.get('reminder_presets') or ()}
        picked.update(self.cleaned_data.get('reminder_other') or ())
        return sorted(picked, reverse=True)


def reminder_preset_field():
    """Tick boxes for the common reminder times."""
    return forms.MultipleChoiceField(
        # A callable, so the labels are translated per request.
        choices=lambda: [(str(v), describe_minutes([v])) for v in REMINDER_PRESETS], required=False,
        label=_('Before the start'), widget=InlineCheckboxes,
    )


def reminder_other_field():
    """A text box for any reminder time not among the tick boxes."""
    return forms.CharField(
        required=False, label=_('Other times'),
        help_text=_('Any other times before the start, such as "3d, 45m" (w, d, h, m).'),
    )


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


def _type_order(label):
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
    ordered = sorted(types, key=_type_order)
    if exclude:
        ordered = [label for label in ordered if label in EXCLUDABLE]
    # Without the scope roll-up a site, role, ... is just one more object.
    matching = DEVICE_MATCHES if plugin_settings.get_setting('scope_rollup', True) else ()
    groups = [
        (_('Devices and VMs by'), [(label, types[label].name.capitalize()) for label in ordered if label in matching]),
        (_('Specific objects'), [(label, types[label].name.capitalize()) for label in ordered if label not in matching]),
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
        for name in sorted(values, key=lambda n: (parse_target_field(n)[1], _type_order(parse_target_field(n)[0]))):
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
                    self.add_error(name, _('Included and excluded at once: {objects}.').format(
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


#: Sent with the event form when its people section was shown, so saving
#: knows an empty section means "no users" (and not "left out").
PEOPLE_SHOWN = 'people_shown'
PERSON_PREFIX = 'people'


def person_field(role_pk):
    """The event form's user picker for role `role_pk` (5 -> "people__5")."""
    return f'{PERSON_PREFIX}__{role_pk}'


def parse_person_field(name):
    """The role pk of a field name made by person_field(), or None for any other name."""
    prefix, _sep, pk = name.partition('__')
    return int(pk) if prefix == PERSON_PREFIX and pk.isdecimal() else None


def person_picker():
    """The users picker of one people row."""
    return UserMultipleChoiceField(queryset=User.objects.all(), required=False, label=_('Users'))


class PersonRowForm(forms.Form):
    """
    One row of the event form's people section on its own: a role and the
    users in it. Drawn by the row view when a row is added or its role
    changes (inc/person_row.html).
    """
    def __init__(self, role_pk=None, values=(), *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.roles = EventRole.objects.all()
        self.role_pk = role_pk if role_pk and self.roles.filter(pk=role_pk).exists() else None
        self.picker = None
        if self.role_pk:
            name = person_field(self.role_pk)
            self.fields[name] = person_picker()
            self.initial[name] = list(values)
            self.picker = self[name]


class PeopleFieldsMixin(LoadedAtMixin):
    """
    The event form's people: rows of "role, users in it", drawn like the
    objects rows. One users picker per role in use (named by
    person_field()); rows are added and changed without redrawing the form
    (EventPersonRowView). Only users are set here: groups and contacts on
    the event are left as they are (they are added on the event page).
    """
    def setup_people_fields(self):
        self.people_names = []
        editor = getattr(self.instance, '_calendar_editor', None)
        if editor is not None and not editor.has_perm('users.view_user'):
            # Picking users needs permission to view them: no section, and saving leaves people be.
            self.fields.pop(PEOPLE_SHOWN, None)
            self.people_shown = False
            return
        self.people_shown = True

        # What each picker shows: the values sent with the form, or the
        # event's users when the form is first opened.
        source = self.data if self.is_bound else self.initial
        values = {}
        if self.instance.pk and not self.is_bound and PEOPLE_SHOWN not in source:
            for person in self.instance.people.filter(user__isnull=False):
                values.setdefault(person_field(person.role_id), []).append(person.user_id)
        for key in source:
            if parse_person_field(key):
                values[key] = source.getlist(key) if hasattr(source, 'getlist') else _as_list(source[key])

        # One row per role, in the roles' own order.
        for role in EventRole.objects.filter(pk__in=[parse_person_field(name) for name in values]):
            name = person_field(role.pk)
            self.fields[name] = person_picker()
            if not self.is_bound:
                self.initial[name] = values[name]
            self.people_names.append(name)

    @property
    def people_rows(self):
        """The rows for the template: role pk and picker (a bound field) of each."""
        roles = EventRole.objects.all()
        return [
            {'role_pk': parse_person_field(name), 'picker': self[name], 'roles': roles}
            for name in self.people_names
        ]

    def save_people(self, event):
        """
        Make the event's users match the rows: add who was picked, remove
        users taken out. Groups and contacts are not touched.
        """
        if not self.people_shown or PEOPLE_SHOWN not in self.data:
            # Sent without the people section (by a script, say): leave the people be.
            return
        wanted = {
            (parse_person_field(name), user.pk)
            for name in self.people_names
            for user in self.cleaned_data.get(name) or ()
        }
        for person in event.people.filter(user__isnull=False):
            key = (person.role_id, person.user_id)
            if key in wanted:
                wanted.discard(key)
            elif not self.added_since_loaded(person):
                person.snapshot()
                person.delete()
        for role_pk, user_pk in wanted:
            EventPerson.objects.create(event=event, role_id=role_pk, user_id=user_pk)


#: Sent with the event form when its tasks section was shown, so saving
#: knows an empty section means "no tasks" (and not "left out").
TASKS_SHOWN = 'tasks_shown'
TASK_PREFIX = 'task'
#: The parts of one task row, each its own form field.
TASK_PARTS = ('title', 'at', 'assignee', 'object')


def task_field(key, part):
    """
    The event form's field for one part of a task row: ("12", "title") ->
    "task__12__title". `key` is the task's pk, or "n" and a number for a
    row added in the form.
    """
    return f'{TASK_PREFIX}__{key}__{part}'


def parse_task_field(name):
    """(key, part) of a field name made by task_field(), or None for any other name."""
    pieces = name.split('__')
    if len(pieces) == 3 and pieces[0] == TASK_PREFIX and pieces[2] in TASK_PARTS \
            and re.fullmatch(r'n?\d+', pieces[1]):
        return pieces[1], pieces[2]
    return None


def parse_task_time(text, start):
    """
    A task's time as minutes from the event start (`start`, a datetime),
    or None when empty. Takes a date and time from the picker
    ("2026-03-02 09:30:00"), a clock time on the start day ("09:30"), on a
    later or earlier day ("1d 08:00", "-1d 16:00"), or a time from the
    start ("30m", "+1h 30m", "-15m"; a bare number is minutes).
    """
    text = (text or '').strip().lower()
    if not text:
        return None
    moment = re.fullmatch(r'(\d{4}-\d{2}-\d{2})[ t](\d{1,2}:\d{2}(?::\d{2})?)', text)
    if moment:
        try:
            due = datetime.fromisoformat(f'{moment.group(1)} {moment.group(2)}')
        except ValueError:
            raise ValidationError(_('"{text}" is not a date and time.').format(text=text))
        if start is None:
            return None
        due = timezone.make_aware(due, timezone.get_current_timezone())
        return recurrence.wall_minutes(start, due)
    clock = re.fullmatch(r'(?:([+-]?\d+)\s*d\s+)?(\d{1,2})[:.](\d{2})', text)
    if clock:
        days, hours, minutes = int(clock.group(1) or 0), int(clock.group(2)), int(clock.group(3))
        if hours > 23 or minutes > 59:
            raise ValidationError(_('"{text}" is not a time of day.').format(text=text))
        if start is None:
            return None
        local = timezone.localtime(start)
        due = timezone.make_aware(
            datetime.combine(local.date() + timedelta(days=days), time(hours, minutes)),
            timezone.get_current_timezone(),
        )
        return recurrence.wall_minutes(start, due)
    relative = re.fullmatch(r'([+-])?\s*((?:\d+\s*[wdhm]?\s*)+)', text)
    if not relative:
        raise ValidationError(
            _('"{text}" is not a time; pick a date and time, or type one such as 09:30 or -30m.').format(
                text=text,
            )
        )
    parts = re.findall(r'(\d+)\s*([wdhm]?)', relative.group(2))
    minutes = sum(int(count) * UNITS[unit or 'm'] for count, unit in parts)
    return -minutes if relative.group(1) == '-' else minutes


def task_object_value(obj):
    """The hidden "object" part of a task row: "<content type pk>.<object pk>"."""
    return f'{ContentType.objects.get_for_model(obj).pk}.{obj.pk}'


def parse_task_object(value):
    """(content type, object pk) of a value made by task_object_value(), or (None, None)."""
    match = re.fullmatch(r'(\d+)\.(\d+)', value or '')
    if not match:
        return None, None
    content_type = ContentType.objects.filter(pk=int(match.group(1))).first()
    return (content_type, int(match.group(2))) if content_type else (None, None)


def task_moment_text(start, offset):
    """A task's time as the picker shows it ("2026-03-02 09:30:00"), in local time."""
    return timezone.localtime(recurrence.wall_add(start, offset)).strftime('%Y-%m-%d %H:%M:%S')


def event_users(event, editor=None):
    """
    The users on `event`: its owner and the users in its roles (a group's
    members too). For an event not saved yet, the user adding it.
    """
    users = {}
    if event is not None and event.pk:
        if event.event_owner_id:
            users[event.event_owner_id] = event.event_owner
        for person in event.people.filter(Q(user__isnull=False) | Q(group__isnull=False)).select_related(
            'user', 'group',
        ):
            users.update((user.pk, user) for user in person.users)
    elif editor is not None and editor.is_authenticated:
        users[editor.pk] = editor
    return [user for user in users.values() if user.is_active]


def assignee_choices(event, editor=None, keep=()):
    """
    The assignee menu: the users on the event first, then everyone else.
    `keep` holds user pks to offer even when inactive (a task's current
    assignee).
    """
    def label(user):
        name = display_name(user)
        return f'{name} ({user.username})' if name != user.username else name

    first = sorted(event_users(event, editor), key=lambda user: label(user).lower())
    first_pks = {user.pk for user in first}
    others = User.objects.filter(Q(is_active=True) | Q(pk__in=keep)).exclude(pk__in=first_pks)
    others = sorted(others, key=lambda user: label(user).lower())
    choices = [('', _('Assign to user...'))]
    if first:
        choices.append((_('On this event'), [(user.pk, label(user)) for user in first]))
    if others:
        choices.append((_('Other users') if first else _('Users'), [(user.pk, label(user)) for user in others]))
    return choices


def task_fields(key, assignees=None):
    """
    The form fields of one task row, by name. `assignees` are the choices
    of the assignee menu (assignee_choices()); None leaves the menu out.
    """
    picker = CalendarDateTimePicker()
    # Empty means "no time"; the picker opens on the event's start (inc/form_script.html).
    picker.attrs.update({'placeholder': _('Time (optional)'), 'data-nbcal-open-at': '#id_start'})
    fields = {
        task_field(key, 'title'): forms.CharField(
            required=False, max_length=200, label=_('Task'),
            widget=forms.TextInput(attrs={'placeholder': _('Task')}),
        ),
        task_field(key, 'at'): forms.CharField(required=False, max_length=30, label=_('Time'), widget=picker),
        # The object the task was made for, if any (task_object_value()); kept as sent.
        task_field(key, 'object'): forms.CharField(required=False, max_length=50, widget=forms.HiddenInput),
    }
    if assignees is not None:
        fields[task_field(key, 'assignee')] = forms.TypedChoiceField(
            choices=assignees, coerce=int, empty_value=None, required=False, label=_('Assignee'),
            widget=forms.Select(attrs={'placeholder': _('Assign to user...')}),
        )
    return fields


class TaskRowForm(forms.Form):
    """
    One new row of the event form's tasks section on its own, drawn by the
    row views when rows are added (inc/task_row.html): empty, titled
    (`title`), or made for an affected object (`obj`).
    """
    def __init__(self, key, assignees=None, obj=None, title=None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields.update(task_fields(key, assignees))
        if title:
            self.initial[task_field(key, 'title')] = title
        if obj is not None:
            # A row made for an affected object: titled after it and linked to it.
            self.initial[task_field(key, 'title')] = str(obj)
            self.initial[task_field(key, 'object')] = task_object_value(obj)
        self.row = {
            'key': key,
            'linked': obj,
            **{part: self[name] for name in self.fields if (part := parse_task_field(name)[1])},
        }


class TaskFieldsMixin(LoadedAtMixin):
    """
    The event form's tasks: a checklist, agenda or runbook for the event.
    Each row is a title, an optional time and an optional assignee; rows
    are kept in the order they are listed, and can be moved up and down.
    Rows are added without redrawing the form (EventTaskRowView). Whether a
    task is done is not set here but ticked on the event page.

    A time is picked as a date and time, and stored as minutes from the
    start, so the task moves with the event and fits every occurrence.
    """
    def setup_task_fields(self):
        editor = getattr(self.instance, '_calendar_editor', None)
        # Picking an assignee needs permission to view users; without it, assignees stay as they are.
        self.task_assignees = editor is None or editor.has_perm('users.view_user')
        self.task_keys = []
        tasks = list(self.instance.tasks.all()) if self.instance.pk else []
        if self.is_bound:
            # The rows sent, in the order they were listed.
            for name in self.data:
                parsed = parse_task_field(name)
                if parsed and parsed[0] not in self.task_keys:
                    self.task_keys.append(parsed[0])
        else:
            for task in tasks:
                key = str(task.pk)
                self.task_keys.append(key)
                self.initial[task_field(key, 'title')] = task.title
                if task.offset is not None:
                    self.initial[task_field(key, 'at')] = task_moment_text(self.instance.start, task.offset)
                self.initial[task_field(key, 'assignee')] = task.assignee_id
                if task.object_type_id and task.object_id:
                    self.initial[task_field(key, 'object')] = f'{task.object_type_id}.{task.object_id}'
        choices = None
        if self.task_assignees:
            keep = [task.assignee_id for task in tasks if task.assignee_id]
            choices = assignee_choices(self.instance, editor, keep)
        for key in self.task_keys:
            self.fields.update(task_fields(key, choices))

    def task_window(self):
        """(start, end) of the event as entered in the form, or as saved, for checking task times."""
        data = getattr(self, 'cleaned_data', None) or {}
        if data.get('start') and data.get('end'):
            return data['start'], data['end']
        if self.instance.pk:
            return self.instance.start, self.instance.end
        return self.start_value(), None

    @property
    def task_rows(self):
        """The rows for the template: key and bound fields of each, and whether it falls outside the event."""
        start, end = self.task_window()
        rows = []
        for key in self.task_keys:
            row = {'key': key, **{part: self[task_field(key, part)] for part in TASK_PARTS
                                  if task_field(key, part) in self.fields}}
            # The linked object, for the link in front of the title (None when gone or not the user's to see).
            row['linked'] = self.task_object(*parse_task_object(row['object'].value()))
            try:
                offset = parse_task_time(row['at'].value(), start)
            except ValidationError:
                offset = None
            if offset is not None and start is not None and end is not None:
                row['outside'] = offset < 0 or recurrence.wall_add(start, offset) > end
            rows.append(row)
        return rows

    def task_object(self, content_type, object_pk):
        """The object a task row is linked to, or None when it is gone or the user may not view it."""
        model = content_type.model_class() if content_type else None
        found = visible(list(model.objects.filter(pk=object_pk)), form_editor(self)) if model else None
        return found[0] if found else None

    def clean_tasks(self, start):
        """Check each row and work out its time; the tasks to save go in self.tasks_wanted."""
        self.tasks_wanted = []
        saved = {
            (str(pk), object_type, object_id) for pk, object_type, object_id in
            self.instance.tasks.values_list('pk', 'object_type', 'object_id')
        } if self.instance.pk else set()
        for key in self.task_keys:
            title = (self.cleaned_data.get(task_field(key, 'title')) or '').strip()
            at = self.cleaned_data.get(task_field(key, 'at'))
            assignee_pk = self.cleaned_data.get(task_field(key, 'assignee'))
            assignee = User.objects.filter(pk=assignee_pk).first() if assignee_pk else None
            if not title:
                if at or assignee:
                    self.add_error(task_field(key, 'title'), _('Give the task a title, or remove the row.'))
                continue  # An empty row is left out.
            try:
                offset = parse_task_time(at, start)
            except ValidationError as error:
                self.add_error(task_field(key, 'at'), error)
                continue
            object_type, object_id = parse_task_object(self.cleaned_data.get(task_field(key, 'object')))
            # The object a task has already stays; a new one must be of a type events link to, and viewable.
            if object_type is not None and (key, object_type.pk, object_id) not in saved and not (
                linkable_types().filter(pk=object_type.pk).exists() and self.task_object(object_type, object_id)
            ):
                self.add_error(task_field(key, 'title'), _('The object this task is about was not found.'))
                continue
            self.tasks_wanted.append({
                'key': key, 'title': title, 'offset': offset, 'assignee': assignee,
                'object_type': object_type, 'object_id': object_id,
            })

    def save_tasks(self, event):
        """
        Make the event's tasks match the rows: change those kept, add new
        ones, delete those taken out (with whatever was ticked on them).
        """
        if TASKS_SHOWN not in self.data:
            # Sent without the tasks section (by a script, say): leave the tasks be.
            return
        existing = {str(task.pk): task for task in event.tasks.all()}
        for position, wanted in enumerate(getattr(self, 'tasks_wanted', ()), start=1):
            values = {
                'position': position, 'title': wanted['title'], 'offset': wanted['offset'],
                'object_type': wanted['object_type'], 'object_id': wanted['object_id'],
            }
            if self.task_assignees:
                values['assignee'] = wanted['assignee']
            task = existing.pop(wanted['key'], None)
            if task is None:
                EventTask.objects.create(event=event, **values)
            elif any(getattr(task, name) != value for name, value in values.items()):
                task.snapshot()
                for name, value in values.items():
                    setattr(task, name, value)
                task.save()
        for task in existing.values():
            if self.added_since_loaded(task):
                # Added on the event page after the form was opened: not this form's to delete.
                continue
            task.snapshot()
            task.delete()


class LinkFieldsMixin:
    """
    Two fields to link objects of any other type: the type, and the
    objects. A new type re-renders the form (HTMX), so the object list
    searches that type.
    """
    def setup_link_fields(self):
        content_type = None
        value = get_field_value(self, 'link_type')
        if value:
            content_type = linkable_types().filter(pk=value).first()
        model = content_type.model_class() if content_type else None
        if model is None:
            # Nothing to search until a type is picked.
            del self.fields['link_objects']
            return
        field = self.fields['link_objects']
        field.queryset = model.objects.all()
        field.label = _('{type} to link').format(type=model._meta.verbose_name_plural.capitalize())
        field.widget.attrs['selector'] = model._meta.label_lower
        use_picker_api(field, model._meta.label_lower)

    def save_links(self, event):
        """Link the picked objects to `event` (already saved), included or excluded. Adds only."""
        content_type = self.cleaned_data.get('link_type')
        exclude = bool(self.cleaned_data.get('exclude'))
        for obj in self.cleaned_data.get('link_objects') or ():
            link, created = EventObject.objects.get_or_create(
                event=event, object_type=content_type, object_id=obj.pk,
                defaults={'object_repr': str(obj)[:200], 'exclude': exclude},
            )
            if not created and link.exclude != exclude:
                link.snapshot()
                link.exclude = exclude
                link.save()


#
# Event types and roles
#

class EventTypeForm(ReminderFieldsMixin, NetBoxModelForm):
    slug = SlugField()
    color = ColorField(label=_('Color'))
    notify_on = forms.MultipleChoiceField(
        choices=NoticeChoices, required=False, label=_('Notify on'), widget=InlineCheckboxes,
        help_text=_('What people are told about. None ticked: nothing.'),
    )
    reminder_presets = reminder_preset_field()
    reminder_other = reminder_other_field()
    notify_group = DynamicModelChoiceField(queryset=Group.objects.all(), required=False, label=_('Notify group'))

    fieldsets = (
        FieldSet('name', 'slug', 'color', 'icon', 'description', 'default_duration', 'change_freeze',
                 'allows_ongoing', 'tags', name=_('Event type')),
        FieldSet('notify_on', name=_('When')),
        FieldSet('reminder_presets', 'reminder_other', name=_('Reminders')),
        FieldSet('notify_owner', 'notify_people', 'notify_group', 'notify_subscribers', 'notify_contacts',
                 'send_email', name=_('Who')),
    )

    class Meta:
        model = EventType
        fields = (
            'name', 'slug', 'color', 'icon', 'description', 'default_duration', 'change_freeze', 'allows_ongoing',
            'notify_on', 'notify_owner', 'notify_people', 'notify_group', 'notify_subscribers', 'notify_contacts',
            'send_email', 'tags',
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setup_reminder_fields(self.instance.reminders if self.instance.pk else None)
        drop_hidden_pickers(self)

    def clean(self):
        super().clean()
        # Nothing ticked or typed: no reminders for events of this type.
        self.instance.reminders = self.picked_reminders()
        return self.cleaned_data


class EventTypeFilterForm(NetBoxModelFilterSetForm):
    model = EventType
    fieldsets = (FieldSet('q', 'filter_id', 'tag', 'change_freeze', 'allows_ongoing'),)
    change_freeze = forms.NullBooleanField(required=False, label=_('Change freeze'), widget=forms.Select(
        choices=(('', '---------'), ('true', _('Yes')), ('false', _('No'))),
    ))
    allows_ongoing = forms.NullBooleanField(required=False, label=_('Allows ongoing'), widget=forms.Select(
        choices=(('', '---------'), ('true', _('Yes')), ('false', _('No'))),
    ))
    tag = TagFilterField(model)


class EventTypeBulkEditForm(NetBoxModelBulkEditForm):
    model = EventType
    color = ColorField(required=False, label=_('Color'))
    default_duration = forms.IntegerField(required=False, min_value=1, max_value=MAX_LENGTH, label=_('Default duration'))
    change_freeze = forms.NullBooleanField(required=False, label=_('Change freeze'))
    allows_ongoing = forms.NullBooleanField(required=False, label=_('Allows ongoing'))
    send_email = forms.NullBooleanField(required=False, label=_('Send e-mail'))
    notify_group = DynamicModelChoiceField(queryset=Group.objects.all(), required=False, label=_('Notify group'))
    description = forms.CharField(required=False, max_length=200, label=_('Description'))

    fieldsets = (FieldSet(
        'color', 'default_duration', 'change_freeze', 'allows_ongoing', 'send_email', 'notify_group', 'description',
    ),)
    nullable_fields = ('notify_group', 'description')


class EventTypeImportForm(NetBoxModelImportForm):
    slug = SlugField()

    class Meta:
        model = EventType
        fields = ('name', 'slug', 'color', 'icon', 'description', 'default_duration', 'change_freeze',
                  'allows_ongoing', 'send_email', 'tags')


class EventRoleForm(NetBoxModelForm):
    slug = SlugField()

    fieldsets = (FieldSet('name', 'slug', 'can_edit', 'notify', 'weight', 'description', 'tags', name=_('Role')),)

    class Meta:
        model = EventRole
        fields = ('name', 'slug', 'can_edit', 'notify', 'weight', 'description', 'tags')


class EventRoleFilterForm(NetBoxModelFilterSetForm):
    model = EventRole
    fieldsets = (FieldSet('q', 'filter_id', 'tag'),)
    tag = TagFilterField(model)


class EventRoleBulkEditForm(NetBoxModelBulkEditForm):
    model = EventRole
    can_edit = forms.NullBooleanField(required=False, label=_('Can edit'))
    notify = forms.NullBooleanField(required=False, label=_('Notified'))
    weight = forms.IntegerField(required=False, min_value=0, label=_('Weight'))
    description = forms.CharField(required=False, max_length=200, label=_('Description'))

    fieldsets = (FieldSet('can_edit', 'notify', 'weight', 'description'),)
    nullable_fields = ('description',)


class EventRoleImportForm(NetBoxModelImportForm):
    slug = SlugField()

    class Meta:
        model = EventRole
        fields = ('name', 'slug', 'can_edit', 'notify', 'weight', 'description', 'tags')


#
# Events
#

#: What "Every" counts, by kind of repeat.
INTERVAL_HELP = {
    recurrence.DAILY: _('In days: 1 every day, 2 every other day.'),
    recurrence.WEEKLY: _('In weeks: 1 every week, 2 every other week.'),
    recurrence.MONTHLY_DATE: _('In months: 1 every month, 3 every quarter.'),
    recurrence.MONTHLY_WEEKDAY: _('In months: 1 every month, 3 every quarter.'),
    recurrence.YEARLY: _('In years: 1 every year, 2 every other year.'),
}

#: Values of EventForm's hidden tab fields: which tab of "When" and "Repeat" is open.
LENGTH, END, ONGOING = 'length', 'end', 'ongoing'
NEVER, UNTIL, COUNT = 'never', 'until', 'count'


def split_names(text):
    """Names typed one per line or separated by commas, blanks and repeats dropped."""
    names = []
    for name in re.split(r'[,\n]', text or ''):
        name = name.strip()
        if name and name not in names:
            names.append(name)
    return names


class NamesField(forms.CharField):
    """A list of names, typed one per line or separated by commas."""
    widget = forms.Textarea(attrs={'rows': 2})

    def prepare_value(self, value):
        return '\n'.join(value) if isinstance(value, (list, tuple)) else value

    def to_python(self, value):
        names = split_names(super().to_python(value))
        for name in names:
            if len(name) > 100:
                raise ValidationError(_('{name} is longer than 100 characters.').format(name=name[:20] + '...'))
        return names


class OtherAffectedForm(forms.Form):
    """Add names of things not in NetBox from the event page."""
    names = NamesField(label=_('Other affected'))


class EventForm(ReminderFieldsMixin, TargetFieldsMixin, PeopleFieldsMixin, TaskFieldsMixin, NetBoxModelForm):
    """
    Add or edit an event. Besides the event's own fields it has the objects
    section (TargetFieldsMixin): saving links what was added and unlinks
    what was taken out. The people section (PeopleFieldsMixin) sets the
    users in each role, and the tasks section (TaskFieldsMixin) the event's
    checklist. Repeat fields build the iCal rule (recurrence.build()).

    For event types that allow it, End by has a third choice, Ongoing: no
    end and no repeat; the event is shown up to today until resolved.
    """
    event_type = DynamicModelChoiceField(queryset=EventType.objects.all(), label=_('Type'))
    event_owner = UserChoiceField(
        queryset=User.objects.all(), required=False, label=_('Owner'),
        help_text=_('Empty on a new event: you.'),
    )
    start = forms.DateTimeField(label=_('Start'), widget=CalendarDateTimePicker())
    # The end is given either as a length or as an end time (End by); all-day events give the last day.
    length = forms.CharField(
        label=_('Length'), required=False, widget=LengthInput(),
        help_text=_("Such as 30m, 2h or 1d 4h. Empty: the type's default duration."),
    )
    end = forms.DateTimeField(
        label=_('End'), required=False, widget=CalendarDateTimePicker(),
        help_text=_("Empty: the type's default duration. All-day events: the last day."),
    )
    end_by = forms.ChoiceField(
        choices=((LENGTH, _('Length')), (END, _('End date')), (ONGOING, _('Ongoing'))), required=False,
        label=_('End by'), widget=ToggleButtons(),
    )
    # Ticking All day redraws the When section, with dates instead of dates and times.
    all_day = forms.BooleanField(
        required=False, label=_('All day'),
        widget=forms.CheckboxInput(attrs={
            'hx-get': '.', 'hx-include': '#form_fields', 'hx-target': '#when_fields', 'hx-select': '#when_fields',
            'hx-swap': 'outerHTML',
        }),
    )

    repeat = forms.ChoiceField(
        choices=REPEAT_CHOICES, required=False, label=_('Repeat'),
        widget=HTMXSelect(hx_target_id='when_fields'),
    )
    repeat_interval = forms.IntegerField(
        min_value=1, required=False, initial=1, label=_('Every'),
        help_text=_('1 every time, 2 every other time, and so on.'),
    )
    repeat_weekdays = forms.MultipleChoiceField(
        choices=WEEKDAY_CHOICES, required=False, label=_('On'), widget=InlineCheckboxes,
        help_text=_("Must include the start's weekday."),
    )
    repeat_until = forms.DateField(
        required=False, label=_('Until'), widget=CalendarDatePicker(),
        help_text=_('Repeats up to and including this day.'),
    )
    repeat_count = forms.IntegerField(
        min_value=1, required=False, label=_('Times'), help_text=_('How many times in all.'),
    )
    # Repeating goes on, or stops on a day or after a number of times.
    repeat_end_by = forms.ChoiceField(
        choices=((NEVER, _('No end')), (UNTIL, _('Until a day')), (COUNT, _('Number of times'))), required=False,
        label=_('Ends'), widget=ToggleButtons(),
    )
    repeat_next = forms.CharField(required=False, label=_('Next'), widget=NextTimesWidget())

    # Where the event happens. Only a place: unlike Objects, adds no devices to the event.
    regions = DynamicModelMultipleChoiceField(queryset=Region.objects.all(), required=False, label=_('Regions'))
    site_groups = DynamicModelMultipleChoiceField(
        queryset=SiteGroup.objects.all(), required=False, label=_('Site groups'),
    )
    sites = DynamicModelMultipleChoiceField(
        queryset=Site.objects.all(), required=False, label=_('Sites'),
        help_text=_('Where the event happens. Adds no devices or other objects to it.'),
    )
    locations = DynamicModelMultipleChoiceField(
        queryset=Location.objects.all(), required=False, label=_('Locations'),
        query_params={'site_id': '$sites'},
    )
    reminder_source = forms.ChoiceField(
        choices=REMINDER_SOURCE_CHOICES, required=False, initial=REMINDERS_FROM_TYPE, label=_('Reminders'),
        widget=HTMXSelect(hx_target_id='reminder_fields'),
    )
    reminder_presets = reminder_preset_field()
    reminder_other = reminder_other_field()

    # Marks that the objects section was sent; its rows' pickers are added in __init__().
    objects_shown = forms.CharField(required=False, initial='1', widget=forms.HiddenInput)
    # When the form was opened: saving refuses if someone changed the event since (save()).
    loaded_at = forms.CharField(required=False, widget=forms.HiddenInput)
    # Marks that the people section was sent; its rows' pickers are added in __init__().
    people_shown = forms.CharField(required=False, initial='1', widget=forms.HiddenInput)
    # Marks that the tasks section was sent; its rows' fields are added in __init__().
    tasks_shown = forms.CharField(required=False, initial='1', widget=forms.HiddenInput)
    filter_object_type = ContentTypeChoiceField(
        queryset=ContentType.objects.none(), required=False, label=_('Object type'),
    )
    filter_query = forms.CharField(
        required=False, max_length=1000, label=_('Filter'),
        help_text=_('Rarely needed. A filter as in an object list\'s address after "?", such as '
                    'status=active&tag=core. Objects added later match too.'),
    )

    # Drawn in the tasks section's footer (inc/tasks.html), not in a fieldset.
    task_list = forms.ChoiceField(
        choices=TaskListChoices, required=False, label=_('Task list'),
        widget=forms.RadioSelect,
    )
    # A toggle button in the same footer.
    tasks_in_order = forms.BooleanField(required=False, label=_('Force order'))
    other_affected = NamesField(
        label=_('Other affected'), required=False,
        help_text=_('Things not in NetBox, one per line or separated by commas.'),
    )
    comments = CommentField()

    target_heading = _('Scope')

    fieldsets = (
        FieldSet('title', 'event_type', 'status', 'impact', 'event_owner', 'description', 'tags', name=_('Event')),
        # Start, end and repeat in one section; the repeat fields in use are set in __init__().
        FieldSet('start', name=_('When'), html_id='when_fields'),
        FieldSet('regions', 'site_groups', 'sites', 'locations', name=_('Where')),
        # The pickers in use are added to this section in __init__().
        # The template draws this section as rows (TargetFieldsMixin.target_rows).
        FieldSet(name=_('Scope'), html_id='target_fields'),
        FieldSet('filter_object_type', 'filter_query', name=_('Scope by filter')),
        FieldSet('other_affected', name=_('Not in NetBox')),
        # Drawn as rows of role and users (PeopleFieldsMixin.people_rows).
        FieldSet(name=_('People'), html_id='people_fields'),
        # Drawn as rows of task, time and assignee (TaskFieldsMixin.task_rows).
        FieldSet(name=_('Tasks'), html_id='task_fields'),
        FieldSet('reminder_source', 'reminder_presets', 'reminder_other', name=_('Notifications'),
                 html_id='reminder_fields'),
    )

    class Meta:
        model = Event
        fields = (
            'title', 'event_type', 'status', 'impact', 'event_owner', 'description', 'start', 'end', 'all_day', 'rrule',
            'regions', 'site_groups', 'sites', 'locations', 'filter_object_type', 'filter_query', 'other_affected', 'task_list', 'tasks_in_order', 'comments', 'tags',
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['filter_object_type'].queryset = linkable_types()
        instance = self.instance
        self.setup_target_fields()
        self.fieldsets = tuple(
            FieldSet(*self.target_names, name=self.target_heading, html_id='target_fields')
            if getattr(fieldset, 'html_id', None) == 'target_fields' else fieldset
            for fieldset in self.fieldsets
        )
        self.setup_people_fields()
        self.fieldsets = tuple(
            FieldSet(*self.people_names, name=_('People'), html_id='people_fields')
            if getattr(fieldset, 'html_id', None) == 'people_fields' else fieldset
            for fieldset in self.fieldsets
            # No people section for those who may not view users.
            if self.people_shown or getattr(fieldset, 'html_id', None) != 'people_fields'
        )
        self.setup_task_fields()
        # Another type may allow or not allow ongoing events: redraw the When section.
        self.fields['event_type'].widget.attrs.update({
            'hx-get': '.', 'hx-include': '#form_fields', 'hx-target': '#when_fields', 'hx-select': '#when_fields',
            'hx-swap': 'outerHTML', 'hx-trigger': 'change',
        })

        if instance.pk and not self.is_bound:
            self.initial.setdefault('loaded_at', timezone.now().isoformat())
            # Show the repeat fields for the stored rule, unless the form is re-rendered with new values.
            if 'repeat' not in self.initial:
                simple = recurrence.parse_simple(instance.rrule, instance.start)
                self.initial['repeat'] = simple['kind']
                if simple['kind'] not in (recurrence.NONE, recurrence.CUSTOM):
                    self.initial.update({
                        'repeat_interval': simple['interval'],
                        'repeat_weekdays': simple['weekdays'],
                        'repeat_until': simple['until'],
                        'repeat_count': simple['count'],
                    })
            # An all-day event is stored up to the midnight after its last day; show the last day.
            if instance.all_day and 'end' not in self.initial:
                self.initial['end'] = timezone.localtime(instance.end) - timedelta(days=1)
            if 'length' not in self.initial:
                self.initial['length'] = format_length(int((instance.end - instance.start).total_seconds() // 60))

        # NetBox draws a hidden empty "all_day" before the tick box, so a ticked box
        # sends both values, which come in as a list.
        if isinstance(self.initial.get('all_day'), (list, tuple)):
            self.initial['all_day'] = any(self.initial['all_day'])
        # Redrawn by HTMX (the When section's End by is sent along): an unticked
        # All day sends nothing, so it is off rather than the stored value.
        if not self.is_bound and 'end_by' in self.initial and 'all_day' not in self.initial:
            self.initial['all_day'] = False
        # A stored ongoing event opens on Ongoing.
        if not self.is_bound and instance.ongoing:
            self.initial.setdefault('end_by', ONGOING)
        # An end given in the address (and no length) is used as it is.
        if not self.is_bound and self.initial.get('end') and not self.initial.get('length'):
            self.initial.setdefault('end_by', END)
        if not self.is_bound:
            self.initial.setdefault('end_by', LENGTH)

        # Ongoing is a choice only for types that allow it (or an event that is ongoing already).
        allows_ongoing = self.allows_ongoing()
        ongoing = allows_ongoing and self.end_by_value() == ONGOING
        all_day = self.all_day_value()
        if all_day:
            # All day: dates; the end is the last day (empty: the start day only).
            for name in ('start', 'end'):
                self.fields[name].widget = CalendarDatePicker()
                value = self.initial.get(name)
                if isinstance(value, str) and len(value) > 10:
                    self.initial[name] = value[:10]
            self.fields['end'].label = _('Last day')
            self.fields['end'].help_text = _('For events over several days. Empty: the start day only.')
            self.fields.pop('length')
            if allows_ongoing:
                # End by: a last day, or ongoing.
                self.fields['end_by'].choices = ((END, _('Last day')), (ONGOING, _('Ongoing')))
                if not self.is_bound and not ongoing:
                    self.initial['end_by'] = END
            else:
                self.fields.pop('end_by')
        elif not allows_ongoing:
            self.fields['end_by'].choices = [choice for choice in self.fields['end_by'].choices if choice[0] != ONGOING]

        if ongoing:
            # No end to give: shown up to today until resolved.
            self.fields.pop('end')
            self.fields.pop('length', None)
            self.fields['end_by'].help_text = _('No end yet. Shown up to today, until someone resolves it.')
        elif not all_day:
            # Only the field End by uses: a length (with the end it gives beside it) or an end date.
            if self.end_by_value() == LENGTH:
                self.fields.pop('end')
                self.fields['length'].widget.end_text = self.length_end_text()
            else:
                self.fields.pop('length')

        # Reminders: from the event type, picked for this event, or none.
        reminders = instance.reminders
        if not instance.pk and 'reminders' in self.initial:
            # A cloned event brings its own reminders along in the URL.
            reminders = initial_minutes(self.initial.pop('reminders'))
        if not self.is_bound and 'reminder_source' not in self.initial:
            self.initial['reminder_source'] = (
                REMINDERS_FROM_TYPE if reminders is None else REMINDERS_OWN if reminders else REMINDERS_NONE
            )
        self.setup_reminder_fields(reminders)
        if get_field_value(self, 'reminder_source') != REMINDERS_OWN:
            # The tick boxes only matter when picking reminders for this event.
            self.fields.pop('reminder_presets')
            self.fields.pop('reminder_other')

        # Only the fields the chosen kind of repeat uses.
        repeat = get_field_value(self, 'repeat') or recurrence.NONE
        unused = {
            recurrence.NONE: ('repeat_interval', 'repeat_weekdays', 'repeat_until', 'repeat_count', 'rrule'),
            recurrence.CUSTOM: ('repeat_interval', 'repeat_weekdays', 'repeat_until', 'repeat_count'),
        }.get(repeat, ('rrule',) if repeat == recurrence.WEEKLY else ('rrule', 'repeat_weekdays'))
        for name in unused:
            self.fields.pop(name, None)
        # Ends: no end, until a day or after a number of times; only the field in use.
        if 'repeat_until' in self.fields:
            if not self.is_bound and 'repeat_end_by' not in self.initial:
                self.initial['repeat_end_by'] = (
                    COUNT if self.initial.get('repeat_count') else UNTIL if self.initial.get('repeat_until') else NEVER
                )
            ends = self.repeat_end_value()
            for name, used_by in (('repeat_until', UNTIL), ('repeat_count', COUNT)):
                if ends != used_by:
                    self.fields.pop(name)
        else:
            self.fields.pop('repeat_end_by')
        if ongoing:
            # An ongoing event happens once.
            for name in ('repeat', 'repeat_interval', 'repeat_weekdays', 'rrule', 'repeat_end_by', 'repeat_until',
                         'repeat_count', 'repeat_next'):
                self.fields.pop(name, None)
        elif repeat == recurrence.NONE:
            self.fields.pop('repeat_next')
        else:
            self.fields['repeat_next'].widget.text = self.next_times_text(repeat)
        if 'repeat_interval' in self.fields:
            self.fields['repeat_interval'].help_text = INTERVAL_HELP.get(repeat, '')
        if 'repeat_weekdays' in self.fields and not get_field_value(self, 'repeat_weekdays'):
            # Weekly starts out on the start's weekday.
            start = self.start_value()
            if start is not None:
                self.initial['repeat_weekdays'] = [recurrence.WEEKDAYS[start.weekday()]]
        self.fieldsets = tuple(
            self.when_fieldset() if getattr(fieldset, 'html_id', None) == 'when_fields' else fieldset
            for fieldset in self.fieldsets
        )

        # Picking the owner needs permission to view users; without it the
        # owner stays as it is (yourself on a new event).
        editor = getattr(instance, '_calendar_editor', None)
        if editor is not None and not editor.has_perm('users.view_user'):
            self.fields.pop('event_owner', None)

    def when_fieldset(self):
        """
        The When section: the start, all day, its end as a length or an end
        date (End by), then how it repeats with the fields that kind of repeat
        uses, ending on a day or after a number of times (Ends), and the next
        times. Changing All day, End by, Repeat or Ends redraws the section
        (HTMX).
        """
        names = (
            'start', 'all_day', 'end_by', 'length', 'end', 'repeat', 'repeat_interval', 'repeat_weekdays', 'rrule',
            'repeat_end_by', 'repeat_until', 'repeat_count', 'repeat_next',
        )
        return FieldSet(*(name for name in names if name in self.fields), name=_('When'), html_id='when_fields')

    def end_by_value(self):
        if self.is_bound:
            return self.data.get('end_by') or (LENGTH if self.data.get('length') else END)
        return get_field_value(self, 'end_by') or LENGTH

    def allows_ongoing(self):
        """Whether End by offers Ongoing: the chosen type allows it, or the event is ongoing already."""
        if self.instance.ongoing:
            return True
        try:
            return EventType.objects.filter(pk=get_field_value(self, 'event_type'), allows_ongoing=True).exists()
        except (ValueError, TypeError):
            return False

    def repeat_end_value(self):
        """How the repeat ends: NEVER, UNTIL or COUNT. Without a choice (API-like posts), the value given."""
        if self.is_bound:
            data = self.data
            return data.get('repeat_end_by') or (
                COUNT if data.get('repeat_count') else UNTIL if data.get('repeat_until') else NEVER
            )
        return get_field_value(self, 'repeat_end_by') or NEVER

    def all_day_value(self):
        if self.is_bound:
            values = self.data.getlist('all_day') if hasattr(self.data, 'getlist') else [self.data.get('all_day')]
        else:
            values = [get_field_value(self, 'all_day')]
        return any(value is True or str(value).lower() in ('on', 'true', '1') for value in values)

    def length_end_text(self):
        """The end the typed length gives, as in "ends Tue 10.11.2026 12:00"; empty when it can't be worked out."""
        start = self.start_value()
        if start is None:
            return ''
        try:
            minutes = parse_length(get_field_value(self, 'length'))
        except ValidationError:
            return ''
        if minutes is None:
            try:
                minutes = EventType.objects.get(pk=get_field_value(self, 'event_type')).default_duration
            except (EventType.DoesNotExist, ValueError, TypeError):
                return ''
        return _('ends {when}').format(when=when_text(start + timedelta(minutes=minutes)))

    def next_times_text(self, repeat, count=3):
        """The next `count` times of the repeat as typed ("Tue 10.11.2026 10:00, ..."); never more, so no end is fine."""
        start = self.start_value()
        if start is None:
            return _('Set the start to see the next times.')
        all_day = self.all_day_value()
        if all_day:
            start = timezone.make_aware(datetime.combine(start.date(), time()), timezone.get_current_timezone())

        def value(name):
            if name not in self.fields:
                return None
            try:
                return self.fields[name].clean(get_field_value(self, name))
            except ValidationError:
                return None

        until, times = value('repeat_until'), value('repeat_count')
        # Only the field in use is in the form, so the other one is None already.
        if repeat == recurrence.CUSTOM:
            try:
                rule = recurrence.normalize(get_field_value(self, 'rrule') or '', start)
            except ValueError:
                rule = ''
        else:
            rule = recurrence.build(
                repeat, start, value('repeat_interval') or 1, value('repeat_weekdays') or (), until, times,
            )
        if not rule:
            return _('Give the rule to see the next times.')
        event = Event(start=start, end=start + timedelta(minutes=1), rrule=rule)
        now = timezone.now()
        found = recurrence.occurrences(event, now, now + timedelta(days=3660), limit=count)
        if not found:
            return _('No more times: the repeat has ended.')
        return ', '.join(when_text(occurrence.start, all_day) for occurrence in found)

    def start_value(self):
        """The start as typed or given, as a local time; None when missing or not a time."""
        try:
            start = self.fields['start'].clean(get_field_value(self, 'start'))
        except ValidationError:
            return None
        return timezone.localtime(start) if start is not None else None

    def clean_length(self):
        return parse_length(self.cleaned_data.get('length'))

    def clean_task_list(self):
        # Left out (by a script, say): keep what the event has.
        return self.cleaned_data.get('task_list') or self.instance.task_list

    def clean_tasks_in_order(self):
        # Left out with the whole tasks section (by a script, say): keep what the event has.
        if TASKS_SHOWN not in self.data:
            return self.instance.tasks_in_order
        # Only an ordered list has an order to force.
        task_list = self.data.get('task_list') or self.instance.task_list
        return bool(self.cleaned_data.get('tasks_in_order')) and task_list == TaskListChoices.ORDERED

    def clean(self):
        super().clean()
        data = self.cleaned_data
        start, end, all_day = data.get('start'), data.get('end'), data.get('all_day')
        event_type = data.get('event_type')
        length = data.get('length')
        # End by decides; without it (API-like posts) a length wins over an end. All day: the last day.
        end_by = data.get('end_by')
        self.instance.ongoing = end_by == ONGOING
        if end_by != ONGOING:
            end_by = END if all_day else end_by or (LENGTH if length else END)
        if end_by == ONGOING:
            # The model works out the end (models.ongoing_end()); an ongoing event never repeats.
            end = ongoing_end(start) if start else None
            data['repeat'] = recurrence.NONE
        elif end_by == LENGTH:
            end = None
            if start and length:
                end = start + timedelta(minutes=length)
        if start and not end:
            end = start + timedelta(minutes=event_type.default_duration if event_type else 60)
            if all_day:
                end = start
        if start and end and all_day and end_by != ONGOING:
            # Any time within the last day; the model rounds to the midnight after it.
            local = timezone.localtime(end)
            end = timezone.make_aware(datetime.combine(local.date(), time(12)), timezone.get_current_timezone())
        if start and end:
            data['end'] = end
            self.instance.end = end

        # A new event left without an owner belongs to whoever adds it.
        editor = getattr(self.instance, '_calendar_editor', None)
        if 'event_owner' in self.fields and not data.get('event_owner') and not self.instance.pk and editor is not None:
            data['event_owner'] = editor

        repeat = data.get('repeat') or recurrence.NONE
        if self.instance.ongoing:
            data['rrule'] = self.instance.rrule = ''
        elif repeat == recurrence.CUSTOM:
            if not data.get('rrule'):
                self.add_error('rrule', _('Type the rule, or pick another kind of repeat.'))
        elif start:
            # Only the end Ends picks counts; without a pick, both given is an error.
            until, count = data.get('repeat_until'), data.get('repeat_count')
            repeat_end_by = data.get('repeat_end_by')
            if repeat_end_by == NEVER:
                until = count = None
            elif repeat_end_by == UNTIL:
                count = None
            elif repeat_end_by == COUNT:
                until = None
            elif until and count:
                self.add_error('repeat_count', _('Give an end date or a number of times, not both.'))
            local = timezone.localtime(start)
            if until and until < local.date():
                self.add_error('repeat_until', _('The repeat cannot end before the start.'))
                until = None  # Keeps the model from failing on the same rule.
            weekdays = data.get('repeat_weekdays')
            if repeat == recurrence.WEEKLY and weekdays and recurrence.WEEKDAYS[local.weekday()] not in weekdays:
                self.add_error('repeat_weekdays', _('The start is on a {day}; tick it too, or move the start.').format(
                    day=date_format(local, 'l'),
                ))
            data['rrule'] = recurrence.build(
                repeat, start, data.get('repeat_interval') or 1, data.get('repeat_weekdays') or (), until, count,
            )
            self.instance.rrule = data['rrule']

        source = data.get('reminder_source') or REMINDERS_FROM_TYPE
        if source == REMINDERS_OWN:
            self.instance.reminders = self.picked_reminders()
            if not self.instance.reminders and 'reminder_presets' in self.fields:
                self.add_error('reminder_presets', _('Tick or type at least one time, or choose "No reminders".'))
        else:
            self.instance.reminders = None if source == REMINDERS_FROM_TYPE else []

        self.clean_targets()
        self.fill_where_from_targets()
        self.clean_tasks(start)
        return data

    #: Where field filled from the included objects of each place type.
    WHERE_FROM_TARGETS = {
        'dcim.region': 'regions',
        'dcim.sitegroup': 'site_groups',
        'dcim.site': 'sites',
        'dcim.location': 'locations',
    }

    def fill_where_from_targets(self):
        """
        Left without a Where, the event happens at the regions, site groups,
        sites and locations picked in its objects section. Only included
        objects count, and a Where the user set is never changed.
        """
        data = self.cleaned_data
        if any(data.get(field) for field in self.WHERE_FROM_TARGETS.values()):
            return
        for name in self.target_names:
            label, exclude = parse_target_field(name)
            field = self.WHERE_FROM_TARGETS.get(label)
            if field and not exclude and data.get(name):
                # Saved with the form's other many-to-many fields (NetBoxModelForm._save_m2m).
                data[field] = list(data[name])

    def save(self, *args, **kwargs):
        if self.instance.pk:
            self.refuse_if_changed()
        event = super().save(*args, **kwargs)
        self.save_targets(event)
        self.save_people(event)
        self.save_tasks(event)
        return event

    def refuse_if_changed(self):
        """
        Stop the save (AbortRequest: the view shows the message on the form)
        when the event, its links, people, tasks or occurrences changed
        after the form was opened: End now, Resolve, the status job or
        another editor. Saving the old copy would quietly undo their work.
        Runs in the view's save transaction, with the event row locked so
        nothing changes it between this check and the save.
        """
        loaded_at = self.loaded_at
        if loaded_at is None:
            # Opened before this check existed, or sent by a script: nothing to compare.
            return
        from core.models import ObjectChange

        event = Event.objects.select_for_update().filter(pk=self.instance.pk).first()
        changed = event is not None and event.last_updated is not None and event.last_updated > loaded_at
        if not changed:
            # Links, people, tasks and occurrence changes log under the event; ticked tasks don't conflict.
            event_type = ContentType.objects.get_for_model(Event)
            changed = ObjectChange.objects.filter(
                Q(changed_object_type=event_type, changed_object_id=self.instance.pk)
                | Q(related_object_type=event_type, related_object_id=self.instance.pk),
                time__gt=loaded_at,
            ).exclude(changed_object_type=ContentType.objects.get_for_model(TaskCompletion)).exists()
        if changed:
            raise AbortRequest(_(
                'Someone changed this event after you opened the form. Reload the page and make your changes again.'
            ))


class EventFilterForm(NetBoxModelFilterSetForm):
    model = Event
    fieldsets = (
        FieldSet('q', 'filter_id', 'tag'),
        FieldSet('event_type_id', 'status', 'impact', 'recurring', name=_('Event')),
        FieldSet('past', 'after', 'before', name=_('When')),
        FieldSet('region_id', 'site_group_id', 'site_id', 'location_id', name=_('Where')),
        FieldSet('owner_id', 'person_id', 'mine', name=_('People')),
    )
    event_type_id = DynamicModelMultipleChoiceField(
        queryset=EventType.objects.all(), required=False, label=_('Type'),
    )
    status = forms.MultipleChoiceField(choices=EventStatusChoices, required=False, label=_('Status'))
    impact = forms.MultipleChoiceField(choices=ImpactChoices, required=False, label=_('Impact'))
    recurring = forms.NullBooleanField(required=False, label=_('Repeating'), widget=forms.Select(
        choices=(('', '---------'), ('true', _('Yes')), ('false', _('No'))),
    ))
    # Empty: the list shows upcoming and running events, and past ones in their own section.
    past = forms.NullBooleanField(required=False, label=_('Past'), widget=forms.Select(
        choices=(('', '---------'), ('true', _('Only past events')), ('false', _('Only upcoming and running'))),
    ))
    after = forms.DateTimeField(required=False, label=_('Ends after'), widget=CalendarDateTimePicker())
    before = forms.DateTimeField(required=False, label=_('Starts before'), widget=CalendarDateTimePicker())
    # Events at these places, or around or inside them (an event at a region counts for its sites).
    region_id = DynamicModelMultipleChoiceField(queryset=Region.objects.all(), required=False, label=_('Region'))
    site_group_id = DynamicModelMultipleChoiceField(
        queryset=SiteGroup.objects.all(), required=False, label=_('Site group'),
    )
    site_id = DynamicModelMultipleChoiceField(queryset=Site.objects.all(), required=False, label=_('Site'))
    location_id = DynamicModelMultipleChoiceField(
        queryset=Location.objects.all(), required=False, label=_('Location'), query_params={'site_id': '$site_id'},
    )
    owner_id = UserMultipleChoiceField(queryset=User.objects.all(), required=False, label=_('Owner'))
    person_id = UserMultipleChoiceField(queryset=User.objects.all(), required=False, label=_('Person'))
    mine = forms.NullBooleanField(required=False, label=_('Mine'), widget=forms.Select(
        choices=(('', '---------'), ('true', _('Owned by or including me'))),
    ))
    tag = TagFilterField(model)


class EventBulkEditForm(NetBoxModelBulkEditForm):
    model = Event
    event_type = DynamicModelChoiceField(queryset=EventType.objects.all(), required=False, label=_('Type'))
    status = forms.ChoiceField(choices=add_blank_choice(EventStatusChoices), required=False, label=_('Status'))
    impact = forms.ChoiceField(choices=add_blank_choice(ImpactChoices), required=False, label=_('Impact'))
    event_owner = UserChoiceField(queryset=User.objects.all(), required=False, label=_('Owner'))
    description = forms.CharField(required=False, max_length=200, label=_('Description'))
    comments = CommentField()

    fieldsets = (FieldSet('event_type', 'status', 'impact', 'event_owner', 'description'),)
    nullable_fields = ('event_owner', 'description', 'comments')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # As in the event form: setting the owner needs permission to view users.
        editor = form_editor(self)
        if editor is not None and not editor.has_perm('users.view_user'):
            self.fields.pop('event_owner')


class EventImportForm(NetBoxModelImportForm):
    event_type = CSVModelChoiceField(
        queryset=EventType.objects.all(), to_field_name='name', label=_('Type'), help_text=_('Event type name'),
    )
    status = CSVChoiceField(choices=EventStatusChoices, required=False, label=_('Status'))
    impact = CSVChoiceField(choices=ImpactChoices, required=False, label=_('Impact'))
    event_owner = CSVModelChoiceField(
        queryset=User.objects.all(), to_field_name='username', required=False, label=_('Owner'),
        help_text=_('Username'),
    )
    sites = CSVModelMultipleChoiceField(
        queryset=Site.objects.all(), to_field_name='name', required=False, label=_('Sites'),
        help_text=_('Where the event happens: site names, comma-separated'),
    )

    class Meta:
        model = Event
        fields = (
            'title', 'event_type', 'status', 'impact', 'start', 'end', 'all_day', 'event_owner', 'description', 'rrule',
            'sites', 'comments', 'tags',
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # As in the event form: setting the owner needs permission to view
        # users. Any other username gets the same error, found or not.
        editor = form_editor(self)
        if editor is not None and not editor.has_perm('users.view_user'):
            self.fields['event_owner'] = forms.CharField(
                required=False, label=_('Owner'), help_text=_('Your own username'),
            )
            self.own_username = editor.get_username()

    def clean_event_owner(self):
        value = self.cleaned_data.get('event_owner')
        if not hasattr(self, 'own_username'):
            return value
        if not value:
            return None
        if value != self.own_username:
            raise forms.ValidationError(_('You may not pick other users as the owner.'))
        return form_editor(self)


#
# The event page: link objects, add people
#

class LinkObjectsForm(LinkFieldsMixin, forms.Form):
    link_type = ContentTypeChoiceField(
        queryset=ContentType.objects.none(), label=_('Object type'), widget=HTMXSelect(),
    )
    link_objects = DynamicModelMultipleChoiceField(queryset=ContentType.objects.none(), label=_('Objects'))
    exclude = forms.BooleanField(
        required=False, label=_('Exclude'),
        help_text=_('Leave these out of the event, with the devices and VMs they cover. For devices, VMs and '
                    'what groups them (sites, roles, ...).'),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['link_type'].queryset = linkable_types()
        self.setup_link_fields()

    def clean(self):
        super().clean()
        content_type = self.cleaned_data.get('link_type')
        if self.cleaned_data.get('exclude') and content_type and type_label(content_type) not in EXCLUDABLE:
            self.add_error('exclude', _('Objects of this kind cannot be excluded.'))
        return self.cleaned_data


class AddPeopleForm(forms.Form):
    """
    Add people to an event in one role: any mix of users, groups and
    contacts. Add more people in another role with the same form again.
    """
    role = DynamicModelChoiceField(queryset=EventRole.objects.all(), label=_('Role'))
    users = UserMultipleChoiceField(queryset=User.objects.all(), required=False, label=_('Users'))
    groups = DynamicModelMultipleChoiceField(
        queryset=Group.objects.all(), required=False, label=_('Groups'),
        help_text=_('Everyone in the group is on the event.'),
    )
    contacts = DynamicModelMultipleChoiceField(
        queryset=Contact.objects.all(), required=False, label=_('Contacts'),
        help_text=_('People without a NetBox account; notified by e-mail.'),
    )

    fieldsets = (FieldSet('role', 'users', 'groups', 'contacts'),)

    def __init__(self, *args, editor=None, **kwargs):
        super().__init__(*args, **kwargs)
        # Picking users or groups needs permission to view them.
        if editor is not None and not editor.has_perm('users.view_user'):
            self.fields.pop('users')
        if editor is not None and not editor.has_perm('users.view_group'):
            self.fields.pop('groups')

    def clean(self):
        super().clean()
        if not any(self.cleaned_data.get(name) for name in ('users', 'groups', 'contacts')):
            raise ValidationError(_('Pick at least one user, group or contact.'))
        return self.cleaned_data

    def save(self, event):
        """Add the picked people; anyone already in the role is left as is. Returns how many were added."""
        role = self.cleaned_data['role']
        added = 0
        for field, kind in (('users', 'user'), ('groups', 'group'), ('contacts', 'contact')):
            for value in self.cleaned_data.get(field) or ():
                added += EventPerson.objects.get_or_create(event=event, role=role, **{kind: value})[1]
        return added


class EventPersonForm(forms.ModelForm):
    """Change one person on an event: their role, or who it is."""
    role = DynamicModelChoiceField(queryset=EventRole.objects.all(), label=_('Role'))
    user = UserChoiceField(queryset=User.objects.all(), required=False, label=_('User'))
    group = DynamicModelChoiceField(queryset=Group.objects.all(), required=False, label=_('Group'))
    contact = DynamicModelChoiceField(queryset=Contact.objects.all(), required=False, label=_('Contact'))

    fieldsets = (FieldSet('role', 'user', 'group', 'contact'),)

    class Meta:
        model = EventPerson
        fields = ('role', 'user', 'group', 'contact')


class OccurrenceForm(forms.Form):
    """
    Skip, move or bring back one occurrence of a repeating event. Every
    choice needs a reason; it is kept on the change, in the event's journal
    and in the notice. For an all-day event the times are days.
    """
    SKIP, MOVE, RESTORE = 'skip', 'move', 'restore'

    occurrence = forms.CharField(widget=forms.HiddenInput)
    action = forms.ChoiceField(label=_('Action'), widget=HTMXSelect())
    start = forms.DateTimeField(label=_('New start'), required=False, widget=CalendarDateTimePicker())
    end = forms.DateTimeField(label=_('New end'), required=False, widget=CalendarDateTimePicker())
    reason = forms.CharField(
        label=_('Reason'), max_length=200,
        help_text=_('Why. Shown on the event, in its journal and in the notice people get.'),
    )

    def __init__(self, event, original_start, *args, **kwargs):
        self.event = event
        self.original_start = original_start
        self.change = OccurrenceChange.objects.filter(event=event, original_start=original_start).first()
        if self.change is not None:
            # For the change log: the change as it was before this form.
            self.change.snapshot()
        super().__init__(*args, **kwargs)

        choices = [(self.SKIP, _('Skip this occurrence')), (self.MOVE, _('Move this occurrence'))]
        if self.change is not None:
            choices.append((self.RESTORE, _('Bring back to the original time')))
        self.fields['action'].choices = choices
        if event.all_day:
            self.fields['start'] = forms.DateField(
                label=_('New first day'), required=False, widget=CalendarDatePicker(),
            )
            self.fields['end'] = forms.DateField(
                label=_('New last day'), required=False, widget=CalendarDatePicker(),
            )

        if not self.is_bound:
            # Open with the occurrence as it is now.
            change = self.change
            start = change.start if change is not None and change.is_moved else original_start
            end = change.end if change is not None and change.is_moved else recurrence.occurrence_end(event, original_start)
            if event.all_day:
                start, end = timezone.localtime(start).date(), timezone.localtime(end - timedelta(seconds=1)).date()
            else:
                start, end = timezone.localtime(start), timezone.localtime(end)
            self.initial.setdefault('action', self.MOVE if change is not None and change.is_moved else self.SKIP)
            self.initial.setdefault('start', start)
            self.initial.setdefault('end', end)
            self.initial.setdefault('reason', change.reason if change is not None else '')

        # New times only matter when moving.
        if get_field_value(self, 'action') != self.MOVE:
            self.fields.pop('start')
            self.fields.pop('end')

    def _as_time(self, value):
        if isinstance(value, datetime) or value is None:
            return value
        # A day of an all-day event; OccurrenceChange.clean() rounds it to midnights.
        return timezone.make_aware(datetime.combine(value, time(12)), timezone.get_current_timezone())

    def clean(self):
        data = super().clean()
        if data.get('action') == self.MOVE:
            for name in ('start', 'end'):
                if not data.get(name):
                    self.add_error(name, _('Required to move the occurrence.'))
        if self.errors or data.get('action') == self.RESTORE:
            return data
        change = self.change or OccurrenceChange(event=self.event, original_start=self.original_start)
        change.reason = data['reason'].strip()
        if data['action'] == self.MOVE:
            change.start, change.end = self._as_time(data['start']), self._as_time(data['end'])
        else:
            change.start = change.end = None
        try:
            change.full_clean()
        except ValidationError as error:
            fields = {'start', 'end', 'reason'}
            for field, messages in error.message_dict.items():
                self.add_error(field if field in fields else None, messages)
        self.cleaned_change = change
        return data

    def save(self):
        """Store the choice. Returns the action taken."""
        reason = self.cleaned_data['reason'].strip()
        action = self.cleaned_data['action']
        if action == self.RESTORE:
            self.change._changelog_message = reason
            self.change.delete()
            return action
        change = self.cleaned_change
        change._changelog_message = reason
        change.save()
        return action


class ResolveForm(forms.Form):
    """
    Resolve an ongoing event: it gets a real end (now, or when the issue
    was really fixed) and stops being ongoing. The note, if any, goes to
    the event's journal. For an all-day event the end is a last day.
    """
    resolved = forms.DateTimeField(
        label=_('Resolved'), widget=CalendarDateTimePicker(),
        help_text=_('When it was fixed. Becomes the end of the event.'),
    )
    note = forms.CharField(
        label=_('Note'), required=False, widget=forms.Textarea(attrs={'rows': 3}),
        help_text=_("Resolution (optional). Added to the event's journal."),
    )

    #: A resolve time a few minutes ahead (a slow clock, a slow form) is still taken as now.
    SLACK = timedelta(minutes=5)

    def __init__(self, event, *args, **kwargs):
        self.event = event
        super().__init__(*args, **kwargs)
        if event.all_day:
            self.fields['resolved'] = forms.DateField(
                label=_('Last day'), widget=CalendarDatePicker(), help_text=_('The last day of the event.'),
            )
        if not self.is_bound:
            now = timezone.localtime()
            self.initial.setdefault('resolved', now.date() if event.all_day else now.replace(second=0, microsecond=0))

    def clean_resolved(self):
        value = self.cleaned_data['resolved']
        event = self.event
        if event.all_day:
            if value < timezone.localtime(event.start).date():
                raise ValidationError(_('The last day cannot be before the first day.'))
            if value > timezone.localdate():
                raise ValidationError(_('The last day cannot be in the future.'))
            # Any time within the last day; the model rounds to the midnight after it.
            return timezone.make_aware(datetime.combine(value, time(12)), timezone.get_current_timezone())
        if value <= event.start:
            raise ValidationError(_('Must be after the start.'))
        if value > timezone.now() + self.SLACK:
            raise ValidationError(_('Cannot be in the future.'))
        return value

    def save(self, user):
        """End the event at the resolve time, and journal the note. Call in a transaction."""
        return end_event(self.event, self.cleaned_data['resolved'], user, self.cleaned_data['note'])


def end_event(event, end, user, note=''):
    """
    End `event` at `end`: an ongoing one is resolved, a running one ends
    early. Its status becomes Done and the note, if any, goes to its
    journal. People hear of the new end as a change (signals.py), so no
    "Event ended" notice follows. Call in a transaction.
    """
    from extras.choices import JournalEntryKindChoices
    from extras.models import JournalEntry

    resolved = event.ongoing
    # For the change log: the event as it was.
    event.snapshot()
    event.ongoing = False
    event.end = end
    if event.status in EventStatusChoices.ACTIVE:
        event.status = EventStatusChoices.DONE
    event.full_clean()
    event._changelog_message = _('Resolved') if resolved else _('Ended early')
    event.save()
    note = (note or '').strip()
    if note:
        text = _('Resolved: {note}') if resolved else _('Ended early: {note}')
        JournalEntry.objects.create(
            assigned_object=event, created_by=user, kind=JournalEntryKindChoices.KIND_SUCCESS,
            comments=text.format(note=note),
        )
    SentNotice.objects.get_or_create(
        event=event, occurrence=event.start, kind=NoticeChoices.ENDED, offset=0,
    )
    return event


class EventJournalForm(JournalEntryForm):
    """
    NetBox's journal entry form, as the event page shows it, with a box to
    add the entry without telling anyone (signals.journal_saved()).
    """
    quiet = forms.BooleanField(
        label=_("Don't send notification"),
        required=False,
        help_text=_('Add the entry without a notice to the bell, Event Rules or e-mail.'),
    )


class CalendarFilterForm(forms.Form):
    """The filters above the month view and the timeline."""
    event_type_id = DynamicModelMultipleChoiceField(
        queryset=EventType.objects.all(), required=False, label=_('Type'),
    )
    status = forms.MultipleChoiceField(choices=EventStatusChoices, required=False, label=_('Status'))
    site_id = DynamicModelMultipleChoiceField(queryset=Site.objects.all(), required=False, label=_('Site'))
    tag = TagFilterField(Event)
    mine = forms.NullBooleanField(required=False, label=_('Whose'), widget=forms.Select(
        choices=(('', _('Everyone')), ('true', _('Owned by or including me'))),
    ))


#
# Settings page
#

class SettingsForm(forms.Form):
    """One field per setting of a Settings page tab (all settings without
    `keys`). Only these fields are saved, so a tab never touches the
    settings of another: an unchecked box missing from the POST would
    otherwise read as "off"."""

    def __init__(self, *args, keys=None, **kwargs):
        super().__init__(*args, **kwargs)
        # In the tab's order, so related settings sit together.
        self.settings = (
            list(plugin_settings.SETTINGS) if keys is None else [plugin_settings.BY_KEY[key] for key in keys]
        )
        for setting in self.settings:
            if setting.kind == plugin_settings.KIND_BOOL:
                field = forms.BooleanField(required=False)
            elif setting.kind == plugin_settings.KIND_CHOICE:
                field = forms.ChoiceField(choices=setting.choices)
            elif setting.kind == plugin_settings.KIND_TEMPLATE:
                field = forms.CharField(
                    required=False, strip=False, validators=[_valid_template],
                    # A subject is one line; a message gets room.
                    widget=forms.Textarea(attrs={
                        'rows': 2 if setting.key == 'email_subject' else 8, 'class': 'font-monospace',
                    }),
                )
            elif setting.kind == plugin_settings.KIND_MODELS:
                field = forms.CharField(required=False, validators=[_valid_models])
            else:
                field = forms.CharField(required=False)
            field.label, field.help_text = setting.label, setting.help_text
            self.fields[setting.key] = field
            if not self.is_bound:
                self.initial[setting.key] = setting.normalize(plugin_settings.get_setting(setting.key))

    def stored_values(self):
        return {
            setting.key: setting.normalize(self.cleaned_data.get(setting.key))
            for setting in self.settings
        }


def _valid_models(value):
    """Every entry names an installed model, as app_label.model."""
    unknown = plugin_settings.unknown_models(value)
    if unknown:
        raise forms.ValidationError(
            _('Unknown object type: %(labels)s. Use app_label.model, such as dcim.device.'),
            params={'labels': ', '.join(unknown)},
        )


def _valid_template(value):
    from .message_template import check

    try:
        check(value)
    except ValueError as error:
        raise ValidationError(_('This template has an error: {error}').format(error=error))


#
# Compliance rules
#

class ComplianceRuleForm(TargetFieldsMixin, NetBoxModelForm):
    """
    Add or edit a compliance rule. The objects section is the event form's
    (TargetFieldsMixin): the same rows pick the devices and VMs the rule
    covers, and the Result card shows them.
    """
    target_source = 'rule'

    event_types = DynamicModelMultipleChoiceField(
        queryset=EventType.objects.all(), label=_('Event types'),
        help_text=_('An event of any of these types counts, such as Upgrade.'),
    )
    notify_group = DynamicModelChoiceField(queryset=Group.objects.all(), required=False, label=_('Notify group'))
    notify_users = UserMultipleChoiceField(queryset=User.objects.all(), required=False, label=_('Notify users'))
    # Marks that the objects section was sent; its rows' pickers are added in __init__().
    objects_shown = forms.CharField(required=False, initial='1', widget=forms.HiddenInput)
    comments = CommentField()

    fieldsets = (
        FieldSet('name', 'description', 'enabled', 'tags', name=_('Rule')),
        FieldSet('event_types', 'every', 'unit', 'warn_days', name=_('Required event')),
        # Drawn as rows by inc/targets.html; the pickers in use are added in __init__().
        FieldSet(name=_('Objects'), html_id='target_fields'),
        FieldSet('notify_group', 'notify_users', name=_('Notifications')),
    )

    class Meta:
        model = ComplianceRule
        fields = (
            'name', 'description', 'enabled', 'event_types', 'every', 'unit', 'warn_days', 'notify_group',
            'notify_users', 'comments', 'tags',
        )
        help_texts = {
            'every': _('With the unit: 1 year, 6 months, 90 days.'),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        drop_hidden_pickers(self)
        self.setup_target_fields()
        self.fieldsets = tuple(
            FieldSet(*self.target_names, name=self.target_heading, html_id='target_fields')
            if getattr(fieldset, 'html_id', None) == 'target_fields' else fieldset
            for fieldset in self.fieldsets
        )

    def clean_every(self):
        every = self.cleaned_data['every']
        if not every:
            raise ValidationError(_('At least 1.'))
        return every

    def clean(self):
        super().clean()
        self.clean_targets()
        return self.cleaned_data

    def save(self, *args, **kwargs):
        rule = super().save(*args, **kwargs)
        self.save_targets(rule)
        return rule


class ComplianceRuleFilterForm(NetBoxModelFilterSetForm):
    model = ComplianceRule
    fieldsets = (FieldSet('q', 'filter_id', 'tag', 'enabled', 'event_type_id'),)
    enabled = forms.NullBooleanField(required=False, label=_('Enabled'), widget=forms.Select(
        choices=(('', '---------'), ('true', _('Yes')), ('false', _('No'))),
    ))
    event_type_id = DynamicModelMultipleChoiceField(
        queryset=EventType.objects.all(), required=False, label=_('Event types'),
    )
    tag = TagFilterField(model)


class ComplianceRuleBulkEditForm(NetBoxModelBulkEditForm):
    model = ComplianceRule
    enabled = forms.NullBooleanField(required=False, label=_('Enabled'))
    every = forms.IntegerField(required=False, min_value=1, label=_('Every'))
    unit = forms.ChoiceField(choices=add_blank_choice(IntervalUnitChoices), required=False, label=_('Unit'))
    warn_days = forms.IntegerField(required=False, min_value=0, label=_('Warn days'))
    notify_group = DynamicModelChoiceField(queryset=Group.objects.all(), required=False, label=_('Notify group'))
    description = forms.CharField(required=False, max_length=200, label=_('Description'))

    fieldsets = (FieldSet('enabled', 'every', 'unit', 'warn_days', 'notify_group', 'description'),)
    nullable_fields = ('notify_group', 'description')
