"""Event types and event roles."""
from django import forms
from django.utils.translation import gettext_lazy as _

from netbox.forms import NetBoxModelBulkEditForm, NetBoxModelFilterSetForm, NetBoxModelForm, NetBoxModelImportForm
from users.models import Group
from utilities.forms.fields import ColorField, DynamicModelChoiceField, SlugField, TagFilterField
from utilities.forms.rendering import FieldSet

from ..choices import NoticeChoices, page_choices
from ..models import EventRole, EventType
from .common import (
    MAX_LENGTH,
    InlineCheckboxes,
    ReminderFieldsMixin,
    drop_hidden_pickers,
    reminder_other_field,
    reminder_preset_field,
)


class EventTypeForm(ReminderFieldsMixin, NetBoxModelForm):
    slug = SlugField()
    color = ColorField(label=_('Color'))
    notify_on = forms.MultipleChoiceField(
        choices=page_choices(NoticeChoices), required=False, label=_('Notify about'), widget=InlineCheckboxes,
        help_text=_('Select the changes that send notifications. If nothing is selected, no notifications '
                    'are sent.'),
    )
    reminder_presets = reminder_preset_field()
    reminder_other = reminder_other_field()
    notify_group = DynamicModelChoiceField(queryset=Group.objects.all(), required=False, label=_('Group to notify'))

    fieldsets = (
        FieldSet('name', 'slug', 'color', 'icon', 'description', 'default_duration', 'change_freeze',
                 'allows_ongoing', 'tags', name=_('Event type')),
        FieldSet('notify_on', name=_('When')),
        FieldSet('reminder_presets', 'reminder_other', name=_('Reminders')),
        FieldSet('notify_owner', 'notify_people', 'notify_group', 'notify_subscribers', 'notify_contacts',
                 'send_email', name=_('Recipients')),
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
    allows_ongoing = forms.NullBooleanField(required=False, label=_('Allow ongoing events'), widget=forms.Select(
        choices=(('', '---------'), ('true', _('Yes')), ('false', _('No'))),
    ))
    tag = TagFilterField(model)


class EventTypeBulkEditForm(NetBoxModelBulkEditForm):
    model = EventType
    color = ColorField(required=False, label=_('Color'))
    default_duration = forms.IntegerField(
        required=False, min_value=1, max_value=MAX_LENGTH, label=_('Default duration'),
    )
    change_freeze = forms.NullBooleanField(required=False, label=_('Change freeze'))
    allows_ongoing = forms.NullBooleanField(required=False, label=_('Allow ongoing events'))
    send_email = forms.NullBooleanField(required=False, label=_('Send email'))
    notify_group = DynamicModelChoiceField(queryset=Group.objects.all(), required=False, label=_('Group to notify'))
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
    notify = forms.NullBooleanField(required=False, label=_('Receives notifications'))
    weight = forms.IntegerField(required=False, min_value=0, label=_('Weight'))
    description = forms.CharField(required=False, max_length=200, label=_('Description'))

    fieldsets = (FieldSet('can_edit', 'notify', 'weight', 'description'),)
    nullable_fields = ('description',)


class EventRoleImportForm(NetBoxModelImportForm):
    slug = SlugField()

    class Meta:
        model = EventRole
        fields = ('name', 'slug', 'can_edit', 'notify', 'weight', 'description', 'tags')
