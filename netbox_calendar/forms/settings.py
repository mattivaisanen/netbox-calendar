"""The Settings page."""
from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from .. import plugin_settings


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
            _('Unknown object types: %(labels)s. Use the format app_label.model, for example dcim.device.'),
            params={'labels': ', '.join(unknown)},
        )


def _valid_template(value):
    from ..message_template import check

    try:
        check(value)
    except ValueError as error:
        raise ValidationError(_('This template has an error: {error}').format(error=error))
