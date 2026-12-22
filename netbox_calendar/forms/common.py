"""What several forms share: pickers, lengths and times as text, and reminders."""
import re

from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from netbox.context import current_request
from utilities.forms.fields import DynamicModelChoiceField, DynamicModelMultipleChoiceField
from utilities.forms.widgets import DatePicker, DateTimePicker

from .. import plugin_settings, recurrence
from ..models import MAX_REMINDER, display_name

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
    moment = date_format(value, 'SHORT_DATE_FORMAT' if all_day else 'SHORT_DATETIME_FORMAT')
    return f"{date_format(value, 'D')} {moment}"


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
            raise ValidationError(_('"{part}" is not a valid time. Use numbers with w, d, h or m, for '
                                    'example 1d, 2h.').format(
                part=part,
            ))
        minutes = int(match.group(1)) * UNITS[match.group(2) or 'm']
        if minutes > MAX_REMINDER:
            raise ValidationError(_('"{part}" is too long before the start. The maximum is 52 '
                                    'weeks.').format(part=part))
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
        raise ValidationError(_('"{text}" is not a valid duration. Use numbers with w, d, h or m, for '
                                'example 1h 30m.').format(
            text=text,
        ))
    minutes = sum(int(count) * UNITS[unit or 'm'] for count, unit in re.findall(r'(\d+)\s*([wdhm]?)', text))
    if minutes < 1:
        raise ValidationError(_('The duration must be at least one minute.'))
    if minutes > MAX_LENGTH:
        raise ValidationError(_('The duration can be at most 5 years.'))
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
    (REMINDERS_FROM_TYPE, _('Same as the event type')),
    (REMINDERS_OWN, _('Select for this event')),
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
        help_text=_('Other times before the start, for example "3d, 45m" (w = weeks, d = days, h = hours, m '
                    '= minutes).'),
    )
