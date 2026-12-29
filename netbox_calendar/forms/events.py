"""Adding, editing, filtering and importing events."""
import re
from datetime import datetime, time, timedelta

from django import forms
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext_lazy as _

from dcim.models import Location, Region, Site, SiteGroup
from netbox.forms import NetBoxModelBulkEditForm, NetBoxModelFilterSetForm, NetBoxModelForm, NetBoxModelImportForm
from utilities.exceptions import AbortRequest
from utilities.forms import add_blank_choice
from utilities.forms.fields import (
    CommentField,
    ContentTypeChoiceField,
    CSVChoiceField,
    CSVModelChoiceField,
    CSVModelMultipleChoiceField,
    DynamicModelChoiceField,
    DynamicModelMultipleChoiceField,
    TagFilterField,
)
from utilities.forms.rendering import FieldSet
from utilities.forms.utils import get_field_value
from utilities.forms.widgets import HTMXSelect

from .. import recurrence
from ..choices import EventStatusChoices, ImpactChoices, TaskListChoices, page_choices
from ..lookup import linkable_types
from ..models import Event, EventType, TaskCompletion, ongoing_end
from .common import (
    REMINDER_SOURCE_CHOICES,
    REMINDERS_FROM_TYPE,
    REMINDERS_NONE,
    REMINDERS_OWN,
    REPEAT_CHOICES,
    WEEKDAY_CHOICES,
    CalendarDatePicker,
    CalendarDateTimePicker,
    InlineCheckboxes,
    LengthInput,
    NextTimesWidget,
    ReminderFieldsMixin,
    ToggleButtons,
    User,
    UserChoiceField,
    UserMultipleChoiceField,
    form_editor,
    format_length,
    initial_minutes,
    parse_length,
    reminder_other_field,
    reminder_preset_field,
    when_text,
)
from .people import PeopleFieldsMixin
from .targets import TargetFieldsMixin, parse_target_field
from .tasks import TASKS_SHOWN, TaskFieldsMixin

#: What "Every" counts, by kind of repeat.
INTERVAL_HELP = {
    recurrence.DAILY: _('Number of days. For example, 1 for every day or 2 for every second day.'),
    recurrence.WEEKLY: _('Number of weeks. For example, 1 for every week or 2 for every second week.'),
    recurrence.MONTHLY_DATE: _('Number of months. For example, 1 for every month or 3 for every quarter.'),
    recurrence.MONTHLY_WEEKDAY: _('Number of months. For example, 1 for every month or 3 for every quarter.'),
    recurrence.YEARLY: _('Number of years. For example, 1 for every year or 2 for every second year.'),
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
    names = NamesField(label=_('Other affected items'))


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
        help_text=_('Leave blank to make yourself the owner of a new event.'),
    )
    start = forms.DateTimeField(label=_('Start'), widget=CalendarDateTimePicker())
    # The end is given either as a length or as an end time (End by); all-day events give the last day.
    length = forms.CharField(
        label=_('Duration'), required=False, widget=LengthInput(),
        help_text=_('For example, 30m, 2h or 1d 4h. Leave blank to use the default duration of the event type.'),
    )
    end = forms.DateTimeField(
        label=_('End'), required=False, widget=CalendarDateTimePicker(),
        help_text=_('Leave blank to use the default duration of the event type. For all-day events, enter '
                    'the last day.'),
    )
    end_by = forms.ChoiceField(
        choices=((LENGTH, _('Duration')), (END, _('End date')), (ONGOING, _('Ongoing'))), required=False,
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
        min_value=1, required=False, initial=1, label=_('Interval'),
        help_text=_('For example, 1 for every time or 2 for every second time.'),
    )
    repeat_weekdays = forms.MultipleChoiceField(
        choices=WEEKDAY_CHOICES, required=False, label=_('On'), widget=InlineCheckboxes,
        help_text=_('The weekday of the start must be selected.'),
    )
    repeat_until = forms.DateField(
        required=False, label=_('Until'), widget=CalendarDatePicker(),
        help_text=_('The event repeats up to and including this day.'),
    )
    repeat_count = forms.IntegerField(
        min_value=1, required=False, label=_('Occurrences'), help_text=_('The total number of occurrences.'),
    )
    # Repeating goes on, or stops on a day or after a number of times.
    repeat_end_by = forms.ChoiceField(
        choices=((NEVER, _('No end')), (UNTIL, _('On a date')), (COUNT, _('After a number of occurrences'))),
        required=False, label=_('Ends'), widget=ToggleButtons(),
    )
    repeat_next = forms.CharField(required=False, label=_('Next occurrences'), widget=NextTimesWidget())

    # Where the event happens. Only a place: unlike Objects, adds no devices to the event.
    regions = DynamicModelMultipleChoiceField(queryset=Region.objects.all(), required=False, label=_('Regions'))
    site_groups = DynamicModelMultipleChoiceField(
        queryset=SiteGroup.objects.all(), required=False, label=_('Site groups'),
    )
    sites = DynamicModelMultipleChoiceField(
        queryset=Site.objects.all(), required=False, label=_('Sites'),
        help_text=_('Where the event takes place. This does not add devices or other objects to the event.'),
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
        help_text=_('For advanced use. Enter the filter from the address of an object list, after the "?". '
                    'For example, status=active&tag=core. Objects that you add later are included if they '
                    'match.'),
    )

    # Drawn in the tasks section's footer (inc/tasks.html), not in a fieldset.
    task_list = forms.ChoiceField(
        choices=TaskListChoices, required=False, label=_('Task list'),
        widget=forms.RadioSelect,
    )
    # A toggle button in the same footer.
    tasks_in_order = forms.BooleanField(required=False, label=_('Require this order'))
    other_affected = NamesField(
        label=_('Other affected items'), required=False,
        help_text=_('Items that are not in NetBox. Enter one item per line, or separate items with commas.'),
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
            'regions', 'site_groups', 'sites', 'locations', 'filter_object_type', 'filter_query',
            'other_affected', 'task_list', 'tasks_in_order', 'comments', 'tags',
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['filter_object_type'].queryset = linkable_types()
        self.fields['status'].choices = page_choices(EventStatusChoices)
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
            self.fields['end'].help_text = _('For events that last several days. Leave blank if the event '
                                             'ends on the start day.')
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
            self.fields['end_by'].help_text = _('The end is not known yet. The event is shown up to today '
                                                'until it is resolved.')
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
        """The next `count` times of the repeat as typed ("Tue 10.11.2026 10:00, ...")."""
        start = self.start_value()
        if start is None:
            return _('Enter the start to see the next occurrences.')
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
            return _('Enter the rule to see the next occurrences.')
        event = Event(start=start, end=start + timedelta(minutes=1), rrule=rule)
        now = timezone.now()
        found = recurrence.occurrences(event, now, now + timedelta(days=3660), limit=count)
        if not found:
            return _('There are no more occurrences because the repetition has ended.')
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
                self.add_error('rrule', _('Enter the rule, or select another type of repetition.'))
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
                self.add_error('repeat_count', _('Enter an end date or a number of occurrences, not both.'))
            local = timezone.localtime(start)
            if until and until < local.date():
                self.add_error('repeat_until', _('The repetition cannot end before the start.'))
                until = None  # Keeps the model from failing on the same rule.
            weekdays = data.get('repeat_weekdays')
            if repeat == recurrence.WEEKLY and weekdays and recurrence.WEEKDAYS[local.weekday()] not in weekdays:
                self.add_error('repeat_weekdays', _('The event starts on a {day}. Select this weekday too, or '
                                                    'change the start.').format(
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
                self.add_error('reminder_presets', _('Select or enter at least one time, or select "No reminders".'))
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
                'Another user changed this event after you opened the form. Reload the page and make your '
                'changes again.'
            ))


class EventFilterForm(NetBoxModelFilterSetForm):
    model = Event
    fieldsets = (
        FieldSet('q', 'filter_id', 'tag'),
        FieldSet('event_type_id', 'status', 'impact', 'recurring', name=_('Event')),
        FieldSet('past', 'overrun', 'after', 'before', name=_('When')),
        FieldSet('region_id', 'site_group_id', 'site_id', 'location_id', name=_('Where')),
        FieldSet('owner_id', 'person_id', 'mine', name=_('People')),
    )
    event_type_id = DynamicModelMultipleChoiceField(
        queryset=EventType.objects.all(), required=False, label=_('Type'),
    )
    status = forms.MultipleChoiceField(choices=page_choices(EventStatusChoices), required=False, label=_('Status'))
    impact = forms.MultipleChoiceField(choices=ImpactChoices, required=False, label=_('Impact'))
    recurring = forms.NullBooleanField(required=False, label=_('Repeating'), widget=forms.Select(
        choices=(('', '---------'), ('true', _('Yes')), ('false', _('No'))),
    ))
    # Empty: the list shows upcoming and running events, and past ones in their own section.
    past = forms.NullBooleanField(required=False, label=_('Past'), widget=forms.Select(
        choices=(('', '---------'), ('true', _('Only past events')), ('false', _('Only current and upcoming events'))),
    ))
    # Ended with tasks still open (overrun.py).
    overrun = forms.NullBooleanField(required=False, label=_('Overrun'), widget=forms.Select(
        choices=(('', '---------'), ('true', _('Yes')), ('false', _('No'))),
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
    mine = forms.NullBooleanField(required=False, label=_('My events'), widget=forms.Select(
        choices=(('', '---------'), ('true', _('My events (owner or participant)'))),
    ))
    tag = TagFilterField(model)


class EventBulkEditForm(NetBoxModelBulkEditForm):
    model = Event
    event_type = DynamicModelChoiceField(queryset=EventType.objects.all(), required=False, label=_('Type'))
    status = forms.ChoiceField(
        choices=add_blank_choice(page_choices(EventStatusChoices)), required=False, label=_('Status'),
    )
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
        help_text=_('Where the event takes place. Enter site names separated by commas.'),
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
            raise forms.ValidationError(_('You do not have permission to select another user as the owner.'))
        return form_editor(self)


class CalendarFilterForm(forms.Form):
    """The filters above the month view and the timeline."""
    event_type_id = DynamicModelMultipleChoiceField(
        queryset=EventType.objects.all(), required=False, label=_('Type'),
    )
    status = forms.MultipleChoiceField(choices=page_choices(EventStatusChoices), required=False, label=_('Status'))
    site_id = DynamicModelMultipleChoiceField(queryset=Site.objects.all(), required=False, label=_('Site'))
    tag = TagFilterField(Event)
    mine = forms.NullBooleanField(required=False, label=_('Show events of'), widget=forms.Select(
        choices=(('', _('Everyone')), ('true', _('My events (owner or participant)'))),
    ))
