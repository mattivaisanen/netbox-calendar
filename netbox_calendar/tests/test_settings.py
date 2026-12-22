"""Wrong values in configuration.py: a warning, and the plugin keeps working."""
from django.conf import settings
from django.test import TestCase, override_settings

from .. import plugin_settings


def configured(**values):
    current = settings.PLUGINS_CONFIG
    return override_settings(PLUGINS_CONFIG={
        **current, 'netbox_calendar': {**current.get('netbox_calendar', {}), **values},
    })


class SettingsCheckTests(TestCase):
    def test_wrong_values_warn(self):
        self.assertEqual(plugin_settings.check_settings(None), [])
        with configured(card_models=['dcim.devise'], first_weekday='monday', notifications='no', netbox_url=5):
            text = ' '.join(warning.msg for warning in plugin_settings.check_settings(None))
            for key in ('card_models', 'first_weekday', 'notifications', 'netbox_url'):
                self.assertIn(key, text)
            self.assertEqual(plugin_settings.first_weekday(), 0)
            self.assertEqual(plugin_settings.get_setting('netbox_url'), '')
