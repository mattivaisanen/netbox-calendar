"""
NetBox plugin for scheduled events: upgrades, planned downtime, planned
maintenance and any other event type, linked to the NetBox objects they
touch. See README.md and docs/.
"""
from netbox.plugins import PluginConfig

from . import event_types, message_template


class NetBoxCalendarConfig(PluginConfig):
    name = 'netbox_calendar'
    verbose_name = 'Calendar'
    description = (
        'Schedule upgrades, downtime, maintenance and other events for NetBox objects. Includes calendar '
        'views, reminders, an iCal feed, and sync with Outlook, Google and CalDAV calendars.'
    )
    version = '0.2.0'
    author = 'Matti'
    base_url = 'calendar'
    # The oldest NetBox release the tests run on.
    min_version = '4.7.0'

    # Every key can also be changed on Calendar -> Settings (superusers),
    # except reminder_grace_minutes and the keys marked "configuration.py
    # only". See plugin_settings.py.
    default_settings = {
        # NetBox's address as users reach it (e.g. 'https://netbox.example.com'),
        # for full links in notifications, e-mails and the iCal feed. Empty:
        # links are paths only.
        'netbox_url': '',
        # NetBox notifications (the bell). Event Rules run either way.
        'notifications': True,
        # Send e-mail directly through NetBox's EMAIL settings, with the event
        # attached as a calendar invite. Each event type also has to allow it.
        'direct_email': False,
        # Personal iCal feed URLs (for Outlook, Google Calendar, phones).
        'ical_feeds': True,
        # Only the owner, people whose role may edit, superusers and users
        # with the extra "manage" action on events may change an event.
        # False: plain NetBox object permissions only.
        'restrict_editing': True,
        # Warn on an event page when another event overlaps on the same object.
        'conflict_warnings': True,
        # Show a banner on every page while a change freeze event is running.
        'freeze_banner': True,
        # Object types (app_label.model) whose pages get the Events card and
        # the running event banner. Sites and locations are in because
        # events can happen at a place without being linked to it.
        'card_models': [
            'dcim.device', 'virtualization.virtualmachine', 'dcim.rack', 'circuits.circuit',
            'dcim.site', 'dcim.location',
        ],
        # Events on a site, location, rack or cluster also show on the
        # devices and virtual machines inside it.
        'scope_rollup': True,
        # Show scheduled change requests of netbox-change-approval on the
        # calendar, when that plugin is installed.
        'change_requests': True,
        # Move events to "in progress" at their start and "done" at their
        # end; a series is "in progress" while one of its occurrences runs.
        'auto_status': True,
        # Seconds between an open event page's checks for task and journal
        # changes by others: 5, 10, 30 or 60; 0 turns it off.
        'live_refresh': 10,
        # First day of the week in the month view: 0 Monday ... 6 Sunday.
        'first_weekday': 0,
        # Template (Jinja2) of the notification text, {{ data.message }} for
        # webhooks. See message_template.py.
        'message': message_template.DEFAULT,
        # Templates (Jinja2) of the subject and body of direct e-mail. Same
        # variables as `message`.
        'email_subject': message_template.EMAIL_SUBJECT,
        'email_body': message_template.EMAIL_BODY,
        # A reminder or start notice the background job missed (worker
        # stopped, say) is still sent this many minutes late, never later.
        'reminder_grace_minutes': 60,

        # Calendar sync (docs/calendar-sync.md): users connect their own
        # Outlook calendar and NetBox pushes their events into it.
        'outlook_sync': False,
        # The Entra app registration: Application (client) ID, and a client
        # secret (configuration.py only, never shown in NetBox).
        'outlook_client_id': '',
        'outlook_client_secret': '',
        # Who may sign in: 'organizations' (any work account), your tenant's
        # ID or domain (only your organization), or 'common' (personal
        # Microsoft accounts too).
        'outlook_tenant': 'organizations',
        # National clouds only; configuration.py only.
        'outlook_login_url': 'https://login.microsoftonline.com',
        'outlook_graph_url': 'https://graph.microsoft.com/v1.0',
        # Google Calendar: users connect their Google account. Client ID and
        # secret of a Google Cloud OAuth client (the secret configuration.py only).
        'google_sync': False,
        'google_client_id': '',
        'google_client_secret': '',
        # CalDAV (Nextcloud, Fastmail, iCloud, ...): users connect with an app
        # password. caldav_server fixes the server address for everyone;
        # empty lets users type one on a host in caldav_allowed_hosts
        # (comma separated, ".example.org" for every host under it).
        'caldav_sync': False,
        'caldav_server': '',
        'caldav_allowed_hosts': '',
        # Name of the calendar NetBox creates in each connected account.
        'sync_calendar_name': 'NetBox',
    }

    template_extensions = 'template_content.template_extensions'
    # Queues the background jobs again if Redis lost their schedule (watchdog.py).
    middleware = ['netbox_calendar.watchdog.ScheduleWatchdogMiddleware']
    menu = 'navigation.menu'

    def ready(self):
        super().ready()

        from . import (  # noqa: F401 (settings check, receivers, the widget)
            jobs,  # noqa: F401 (registers the reminder and sync jobs)
            plugin_settings,
            signals,
            widgets,
        )
        from .integrations import watch_change_requests

        watch_change_requests()


# Before ready(): see event_types.py.
event_types.register()

config = NetBoxCalendarConfig
