"""Forms on the event page: link objects, add people, change one occurrence, resolve, journal."""
from datetime import datetime, time, timedelta

from django import forms
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from extras.forms import JournalEntryForm
from tenancy.models import Contact
from users.models import Group
from utilities.forms.fields import ContentTypeChoiceField, DynamicModelChoiceField, DynamicModelMultipleChoiceField
from utilities.forms.rendering import FieldSet
from utilities.forms.utils import get_field_value
from utilities.forms.widgets import HTMXSelect

from .. import recurrence
from ..choices import EventStatusChoices, NoticeChoices
from ..lookup import EXCLUDABLE, linkable_types
from ..models import EventObject, EventPerson, EventRole, OccurrenceChange, SentNotice
from .common import CalendarDatePicker, CalendarDateTimePicker, User, UserChoiceField, UserMultipleChoiceField
from .targets import type_label, use_picker_api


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


class LinkObjectsForm(LinkFieldsMixin, forms.Form):
    link_type = ContentTypeChoiceField(
        queryset=ContentType.objects.none(), label=_('Object type'), widget=HTMXSelect(),
    )
    link_objects = DynamicModelMultipleChoiceField(queryset=ContentType.objects.none(), label=_('Objects'))
    exclude = forms.BooleanField(
        required=False, label=_('Exclude'),
        help_text=_('These objects are not part of the event, and neither are the devices and virtual '
                    'machines they contain. You can exclude devices, virtual machines, and objects that '
                    'group them, such as sites and roles.'),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['link_type'].queryset = linkable_types()
        self.setup_link_fields()

    def clean(self):
        super().clean()
        content_type = self.cleaned_data.get('link_type')
        if self.cleaned_data.get('exclude') and content_type and type_label(content_type) not in EXCLUDABLE:
            self.add_error('exclude', _('Objects of this type cannot be excluded.'))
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
        help_text=_('All members of the group take part in the event.'),
    )
    contacts = DynamicModelMultipleChoiceField(
        queryset=Contact.objects.all(), required=False, label=_('Contacts'),
        help_text=_('People without a NetBox account. They are notified by email.'),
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
            raise ValidationError(_('Select at least one user, group or contact.'))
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
        help_text=_('The reason is shown on the event, in its journal and in the notifications.'),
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
            choices.append((self.RESTORE, _('Restore the original time')))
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
            moved = change is not None and change.is_moved
            end = change.end if moved else recurrence.occurrence_end(event, original_start)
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
                    self.add_error(name, _('Required when you move the occurrence.'))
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
        help_text=_('The time when the problem was resolved. This becomes the end of the event.'),
    )
    note = forms.CharField(
        label=_('Note'), required=False, widget=forms.Textarea(attrs={'rows': 3}),
        help_text=_('How the problem was resolved (optional). The text is added to the journal of the event.'),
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
            raise ValidationError(_('The time must be after the start.'))
        if value > timezone.now() + self.SLACK:
            raise ValidationError(_('The time cannot be in the future.'))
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
        label=_('Do not send notifications'),
        required=False,
        help_text=_('Add the entry without sending NetBox notifications, event rule actions or emails.'),
    )
