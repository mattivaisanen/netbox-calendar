"""
Plugin settings superusers can change in NetBox (Calendar -> Settings).

configuration.py (PLUGINS_CONFIG['netbox_calendar']) gives every setting
its value. A value saved on the Settings page overrides it until someone
presses "Use configuration.py" next to it. Saving a value equal to the
configuration.py value removes the override, so the page only stores what
differs.

Saved values are PluginSetting rows, read at most once per web request and
never cached at startup, so a change applies at once in every NetBox
process and in the background worker, without a restart.
"""
from dataclasses import dataclass, field

from django.apps import apps
from django.core.checks import Warning, register
from django.db import connection
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _

from netbox.context import current_request
from netbox.plugins.utils import get_plugin_config

from . import message_template
from .message_template import clean
from .models import PluginSetting

APP = 'netbox_calendar'

#: Attribute on the current request that holds this request's saved values.
_MEMO_ATTR = '_netbox_calendar_settings'

KIND_BOOL = 'bool'
KIND_CHOICE = 'choice'
KIND_TEXT = 'text'
KIND_TEMPLATE = 'template'
#: A list of model labels (app_label.model): a list in configuration.py,
#: comma separated text on the Settings page.
KIND_MODELS = 'models'


def model_labels(value):
    """['dcim.device', ...] from a list or comma separated text, lower case,
    without blanks or repeats, in the given order."""
    if isinstance(value, str):
        value = value.split(',')
    labels = []
    for item in value or ():
        label = str(item).strip().lower()
        if label and label not in labels:
            labels.append(label)
    return labels


def unknown_models(value):
    """The entries of `value` that don't name an installed model as app_label.model."""
    unknown = []
    for label in model_labels(value):
        try:
            apps.get_model(label)
        except (LookupError, ValueError):
            unknown.append(label)
    return unknown


@dataclass(frozen=True)
class Setting:
    key: str
    label: str
    help_text: str
    kind: str
    choices: tuple = field(default=())
    #: For a template: the text used when it is left empty.
    default: str = message_template.DEFAULT

    def normalize(self, value):
        """The value as the plugin uses it, so equal meanings compare equal."""
        if self.kind == KIND_BOOL:
            return value is not False
        if self.kind == KIND_CHOICE:
            keys = [key for key, _label in self.choices]
            value = str(value) if value is not None else None
            return value if value in keys else keys[0]
        if self.kind == KIND_TEMPLATE:
            return clean(value).strip() or self.default
        if self.kind == KIND_MODELS:
            return ', '.join(model_labels(value))
        return (value or '').strip()


WEEKDAY_CHOICES = (
    ('0', _('Monday')), ('1', _('Tuesday')), ('2', _('Wednesday')), ('3', _('Thursday')),
    ('4', _('Friday')), ('5', _('Saturday')), ('6', _('Sunday')),
)

#: Live refresh of the event page, in seconds ('0': off). The first is the default.
LIVE_REFRESH_CHOICES = (
    ('10', _('Every 10 seconds')), ('5', _('Every 5 seconds')), ('30', _('Every 30 seconds')),
    ('60', _('Every minute')), ('0', _('Off')),
)

#: The variables every message template can use (message_template.py).
VARIABLES = ('notice, title, event_type, status, impact, start, end, when, objects, owner, by, link, comment, '
             'occurrence, reason, journal')

SETTINGS = (
    Setting(
        'notifications', _('Notifications'),
        _('NetBox notifications (the bell) about events. Off: none; Event Rules still run.'),
        KIND_BOOL,
    ),
    Setting(
        'direct_email', _('Direct e-mail'),
        _("E-mail the people notified through NetBox's EMAIL settings, with a calendar invite attached. "
          'Each event type must also have "Send e-mail" on (Calendar -> Event types).'),
        KIND_BOOL,
    ),
    Setting(
        'ical_feeds', _('iCal feeds'),
        _('Personal calendar feed addresses for Outlook, Google Calendar and phones. Off: the feeds stop working.'),
        KIND_BOOL,
    ),
    Setting(
        'restrict_editing', _('Restrict editing'),
        _('Only the owner, people whose role can edit, superusers and users with the "manage" action may change '
          'an event. Off: NetBox permissions only.'),
        KIND_BOOL,
    ),
    Setting(
        'conflict_warnings', _('Conflict warnings'),
        _('Warn on an event page when another event overlaps on the same object.'),
        KIND_BOOL,
    ),
    Setting(
        'freeze_banner', _('Change freeze banner'),
        _('Show a banner on every page while an event of a change freeze type runs.'),
        KIND_BOOL,
    ),
    Setting(
        'card_models', _('Events card on'),
        _('Object types whose pages show the Events card and the running event banner, as app_label.model '
          'separated by commas, such as dcim.device, virtualization.virtualmachine. Empty: no object pages.'),
        KIND_MODELS,
    ),
    Setting(
        'scope_rollup', _('Scope roll-up'),
        _('Events on a site, region, location, rack, cluster, device role, device type, platform or tenant also '
          'concern its devices and virtual machines.'),
        KIND_BOOL,
    ),
    Setting(
        'change_requests', _('Change requests on the calendar'),
        _('Show scheduled change requests of netbox-change-approval, when it is installed.'),
        KIND_BOOL,
    ),
    Setting(
        'auto_status', _('Automatic status'),
        _(
            'Events move to "In progress" at their start and "Done" at their end; '
            'a series is "In progress" while an occurrence runs.'
        ),
        KIND_BOOL,
    ),
    Setting(
        'live_refresh', _('Live refresh'),
        _("How often an open event page checks for task and journal changes made by others, and shows them. "
          'A check with nothing new costs one small query.'),
        KIND_CHOICE, choices=LIVE_REFRESH_CHOICES,
    ),
    Setting(
        'first_weekday', _('First day of the week'),
        _('The first column of the month view and the first day in date pickers.'),
        KIND_CHOICE, choices=WEEKDAY_CHOICES,
    ),
    Setting(
        'netbox_url', _('NetBox address'),
        _("NetBox's address as users reach it, such as https://netbox.example.com, for full links in "
          'notifications, e-mails and the iCal feed. Empty: links are paths only.'),
        KIND_TEXT,
    ),
    Setting(
        'outlook_sync', _('Outlook sync'),
        _('Users can connect their Outlook calendar on the Calendar Feed page, and their events are pushed '
          'to it. Needs an Entra app registration; see docs/calendar-sync.md.'),
        KIND_BOOL,
    ),
    Setting(
        'outlook_client_id', _('Outlook client ID'),
        _('The Application (client) ID of the Entra app registration. Its client secret goes in '
          "configuration.py as outlook_client_secret."),
        KIND_TEXT,
    ),
    Setting(
        'outlook_tenant', _('Outlook tenant'),
        _("Who may connect: your tenant's ID or domain (your organization only), \"organizations\" (any work "
          'or school account) or "common" (personal Microsoft accounts too). Empty: organizations.'),
        KIND_TEXT,
    ),
    Setting(
        'google_sync', _('Google Calendar sync'),
        _('Users can connect their Google Calendar on the Calendar Feed page. Needs a Google Cloud OAuth '
          'client; see docs/calendar-sync.md.'),
        KIND_BOOL,
    ),
    Setting(
        'google_client_id', _('Google client ID'),
        _('The client ID of the Google OAuth client. Its secret goes in configuration.py as '
          'google_client_secret.'),
        KIND_TEXT,
    ),
    Setting(
        'caldav_sync', _('CalDAV sync'),
        _('Users can connect a CalDAV calendar (Nextcloud, Fastmail, iCloud and others) with an app password.'),
        KIND_BOOL,
    ),
    Setting(
        'caldav_server', _('CalDAV server'),
        _('The one server users connect to, such as https://dav.example.net/remote.php/dav. Empty: users '
          'type the address of a server on one of the allowed hosts.'),
        KIND_TEXT,
    ),
    Setting(
        'caldav_allowed_hosts', _('CalDAV allowed hosts'),
        _('Host names users may connect to when no server is set, separated by commas, such as '
          'dav.example.net, .example.org (every host under example.org). Only https:// is allowed. Empty with '
          'no server set: CalDAV cannot be used.'),
        KIND_TEXT,
    ),
    Setting(
        'sync_calendar_name', _('Synced calendar name'),
        _('The name of the calendar NetBox creates in each connected account. Empty: NetBox.'),
        KIND_TEXT,
    ),
    Setting(
        'message', _('Notification message'),
        # format_lazy() fills in the names after translation; doubled braces stay single.
        format_lazy(_('The text webhooks get as {{{{ data.message }}}}, in Jinja2. Variables: {variables}. '
                      'Empty: the default text.'), variables=VARIABLES),
        KIND_TEMPLATE,
    ),
    Setting(
        'email_subject', _('E-mail subject'),
        _('The subject of direct e-mail, in Jinja2, on one line. Same variables as the notification message. '
          'Empty: the default subject.'),
        KIND_TEMPLATE, default=message_template.EMAIL_SUBJECT,
    ),
    Setting(
        'email_body', _('E-mail body'),
        _('The plain text body of direct e-mail, in Jinja2. Same variables as the notification message. '
          'Empty: the default text.'),
        KIND_TEMPLATE, default=message_template.EMAIL_BODY,
    ),
)

BY_KEY = {setting.key: setting for setting in SETTINGS}


@dataclass(frozen=True)
class Tab:
    """One tab of the Settings page and the settings it shows."""
    slug: str
    label: str
    keys: tuple
    #: A line shown above the settings, or empty.
    intro: str = ''


#: The Settings page tabs, in order. Each tab saves only its own settings.
#: A setting may sit on more than one tab (the synced calendar name is the
#: same for every sync provider).
TABS = (
    Tab('general', _('General'), (
        'netbox_url', 'first_weekday', 'restrict_editing', 'conflict_warnings', 'freeze_banner',
        'card_models', 'scope_rollup', 'auto_status', 'change_requests', 'live_refresh',
    )),
    Tab('notifications', _('Notifications'), (
        'notifications', 'direct_email', 'message', 'email_subject', 'email_body',
    ), _('Who is notified is set per event type and event role.')),
    Tab('feed', _('iCal Feed'), ('ical_feeds',)),
    Tab('outlook', _('Outlook'), ('outlook_sync', 'outlook_client_id', 'outlook_tenant', 'sync_calendar_name'),
        _('Calendar → Calendar Sync lists what is still missing and who is connected.')),
    Tab('google', _('Google'), ('google_sync', 'google_client_id', 'sync_calendar_name'),
        _('Calendar → Calendar Sync lists what is still missing and who is connected.')),
    Tab('caldav', _('CalDAV'), ('caldav_sync', 'caldav_server', 'caldav_allowed_hosts', 'sync_calendar_name'),
        _('Calendar → Calendar Sync lists who is connected.')),
)

TAB_BY_SLUG = {tab.slug: tab for tab in TABS}

#: Whether the PluginSetting table exists yet (code can run before `migrate`).
_table_ready = False


def config_value(key, default=None):
    """
    The configuration.py value, or the plugin default when it has none or
    one the plugin can't use (check_settings() warns about those).
    """
    value = get_plugin_config(APP, key, default)
    return value if _usable(key, value) else plugin_default(key)


#: Settings outside SETTINGS that hold text (configuration.py only).
TEXT_KEYS = ('outlook_client_secret', 'google_client_secret', 'outlook_login_url', 'outlook_graph_url')


def _is_number(value):
    try:
        int(value)
    except (TypeError, ValueError):
        return False
    return True


def _usable(key, value):
    """Whether code reading the setting can work with `value`, if not always as meant."""
    kind = BY_KEY[key].kind if key in BY_KEY else KIND_TEXT if key in TEXT_KEYS else None
    if value is None or kind in (None, KIND_BOOL):
        return True
    if kind == KIND_CHOICE:
        return _is_number(value)
    if kind == KIND_MODELS:
        return isinstance(value, (str, list, tuple, set))
    return isinstance(value, str)


def _problem(key, value):
    """What is wrong with the configuration.py value of a setting, or None."""
    if key == 'reminder_grace_minutes':
        return None if _is_number(value) and int(value) >= 0 else 'must be a whole number of minutes'
    setting = BY_KEY.get(key)
    if setting is None or setting.kind in (KIND_TEXT, KIND_TEMPLATE):
        if not _usable(key, value):
            return 'must be text'
        if setting is not None and setting.kind == KIND_TEMPLATE:
            try:
                message_template.check(value)
            except ValueError as error:
                return f'has an error ({error}); the default text is used'
    elif setting.kind == KIND_BOOL and not isinstance(value, bool):
        return 'must be True or False'
    elif setting.kind == KIND_CHOICE and str(value) not in dict(setting.choices):
        return f'must be one of {", ".join(name for name, _label in setting.choices)}'
    elif setting.kind == KIND_MODELS:
        if not _usable(key, value):
            return 'must be a list such as ["dcim.device"]'
        if unknown := unknown_models(value):
            return f'names unknown object types: {", ".join(unknown)}'
    return None


@register()
def check_settings(app_configs, **kwargs):
    """
    Warn about wrong values in configuration.py. Runs with manage.py commands
    such as migrate. No database queries: the Settings page checks its own.
    """
    problems = []
    for key in (*BY_KEY, *TEXT_KEYS, 'reminder_grace_minutes'):
        value = get_plugin_config(APP, key)
        if value is not None and (problem := _problem(key, value)):
            problems.append(Warning(
                f"PLUGINS_CONFIG['{APP}']['{key}'] {problem}.", id=f'{APP}.W001',
            ))
    return problems


def _load():
    global _table_ready
    if not _table_ready:
        if PluginSetting._meta.db_table not in connection.introspection.table_names():
            return {}
        _table_ready = True
    return dict(PluginSetting.objects.filter(key__in=BY_KEY).values_list('key', 'value'))


def saved_values():
    """{key: value} saved on the Settings page, read once per request."""
    request = current_request.get()
    memo = getattr(request, _MEMO_ATTR, None) if request is not None else None
    if memo is not None:
        return memo
    values = _load()
    if request is not None:
        try:
            setattr(request, _MEMO_ATTR, values)
        except AttributeError:
            pass
    return values


def forget_request_values():
    request = current_request.get()
    if request is not None and hasattr(request, _MEMO_ATTR):
        delattr(request, _MEMO_ATTR)


def get_setting(key, default=None):
    """The value in effect: saved on the Settings page, else configuration.py,
    else the plugin default."""
    if key in BY_KEY:
        saved = saved_values()
        if key in saved:
            return saved[key]
    return config_value(key, default)


def on(key):
    """Whether the on/off setting `key` is on."""
    return get_setting(key, True) is not False


def first_weekday():
    """The first day of the week: 0 Monday ... 6 Sunday."""
    return int(get_setting('first_weekday', 0) or 0) % 7


def plugin_default(key):
    """The plugin's own default (default_settings in __init__.py)."""
    return apps.get_app_config(APP).default_settings.get(key)


def source(key):
    """Where the value in effect comes from: 'saved', 'config' or 'default'."""
    if key in saved_values():
        return 'saved'
    setting = BY_KEY[key]
    if setting.normalize(config_value(key)) == setting.normalize(plugin_default(key)):
        return 'default'
    return 'config'


def save(key, value, user=None):
    """Store `value`, or drop the saved value when it means the same as
    configuration.py's. Returns True if a value is now saved."""
    setting = BY_KEY[key]
    if setting.normalize(value) == setting.normalize(config_value(key)):
        reset(key)
        return False
    PluginSetting.objects.update_or_create(key=key, defaults={'value': value, 'updated_by': user})
    forget_request_values()
    return True


def reset(key):
    """Go back to the configuration.py value."""
    deleted, _rows = PluginSetting.objects.filter(key=key).delete()
    forget_request_values()
    return bool(deleted)
