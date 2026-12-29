"""The tasks section of the event form."""
import re
from datetime import datetime, time, timedelta

from django import forms
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .. import recurrence
from ..lookup import linkable_types, visible
from ..models import EventTask, display_name
from .common import UNITS, CalendarDateTimePicker, User, form_editor
from .targets import LoadedAtMixin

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
            raise ValidationError(_('"{text}" is not a valid date and time.').format(text=text))
        if start is None:
            return None
        due = timezone.make_aware(due, timezone.get_current_timezone())
        return recurrence.wall_minutes(start, due)
    clock = re.fullmatch(r'(?:([+-]?\d+)\s*d\s+)?(\d{1,2})[:.](\d{2})', text)
    if clock:
        days, hours, minutes = int(clock.group(1) or 0), int(clock.group(2)), int(clock.group(3))
        if hours > 23 or minutes > 59:
            raise ValidationError(_('"{text}" is not a valid time.').format(text=text))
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
            _('"{text}" is not a valid time. Select a date and time, or enter a time such as 09:30 or -30m.').format(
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
    choices = [('', _('Assign to user…'))]
    if first:
        choices.append((_('In this event'), [(user.pk, label(user)) for user in first]))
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
            widget=forms.Select(attrs={'placeholder': _('Assign to user…')}),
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
            # The rows sent, in the order they were listed. Each row's title input
            # sits in the row itself, so its place in the data is the row's place;
            # other parts only add rows that came without a title.
            for wanted in ('title', None):
                for name in self.data:
                    parsed = parse_task_field(name)
                    if parsed and parsed[0] not in self.task_keys and wanted in (None, parsed[1]):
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

    @property
    def hidden_fields_outside_tasks(self):
        """
        The form's hidden fields, less the task rows' own (inc/task_row.html
        draws those in each row). Drawn once more at the top of the form,
        they would put the rows back in their saved order when sent.
        """
        return [field for field in self.hidden_fields() if not parse_task_field(field.name)]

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
                    self.add_error(task_field(key, 'title'), _('Enter a title for the task, or remove the row.'))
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
                self.add_error(task_field(key, 'title'), _('The object of this task was not found.'))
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
