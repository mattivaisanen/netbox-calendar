"""Compliance rules."""
from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from netbox.forms import NetBoxModelBulkEditForm, NetBoxModelFilterSetForm, NetBoxModelForm
from users.models import Group
from utilities.forms import add_blank_choice
from utilities.forms.fields import (
    CommentField,
    DynamicModelChoiceField,
    DynamicModelMultipleChoiceField,
    TagFilterField,
)
from utilities.forms.rendering import FieldSet

from ..choices import IntervalUnitChoices
from ..models import ComplianceRule, EventType
from .common import User, UserMultipleChoiceField, drop_hidden_pickers
from .targets import TargetFieldsMixin


class ComplianceRuleForm(TargetFieldsMixin, NetBoxModelForm):
    """
    Add or edit a compliance rule. The objects section is the event form's
    (TargetFieldsMixin): the same rows pick the devices and VMs the rule
    covers, and the Result card shows them.
    """
    target_source = 'rule'

    event_types = DynamicModelMultipleChoiceField(
        queryset=EventType.objects.all(), label=_('Event types'),
        help_text=_('An event of any of these types meets the rule, for example Upgrade.'),
    )
    notify_group = DynamicModelChoiceField(queryset=Group.objects.all(), required=False, label=_('Group to notify'))
    notify_users = UserMultipleChoiceField(queryset=User.objects.all(), required=False, label=_('Users to notify'))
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
            'every': _('Enter a number and a unit, for example 1 year, 6 months or 90 days.'),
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
            raise ValidationError(_('The value must be at least 1.'))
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
    every = forms.IntegerField(required=False, min_value=1, label=_('Interval'))
    unit = forms.ChoiceField(choices=add_blank_choice(IntervalUnitChoices), required=False, label=_('Unit'))
    warn_days = forms.IntegerField(required=False, min_value=0, label=_('Warning period (days)'))
    notify_group = DynamicModelChoiceField(queryset=Group.objects.all(), required=False, label=_('Group to notify'))
    description = forms.CharField(required=False, max_length=200, label=_('Description'))

    fieldsets = (FieldSet('enabled', 'every', 'unit', 'warn_days', 'notify_group', 'description'),)
    nullable_fields = ('notify_group', 'description')
