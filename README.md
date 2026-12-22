# netbox-calendar

A calendar for planned work on your network, inside NetBox. You add an
upgrade, a planned outage or any other event, link it to the devices and
sites it affects, and NetBox shows it on their pages and tells the right
people before it starts. It is for teams who want everyone to see what is
planned, when, and what it touches.

![The month view](docs/images/month.png)

## Features

- **Month view, timeline and list**, and an Upcoming Events dashboard widget.
- **Events on object pages:** each device, VM, rack, circuit, site and
  location shows what is planned for it.
- **Any object:** link devices one by one, or by rule, such as "role *core*
  at site *north*, except rack *R4*". Devices added later are included.
- **Repeating events** on any iCal rule. Single occurrences can be skipped
  or moved, with a reason.
- **People and roles** decide who may edit an event and who is notified.
- **Tasks:** a checklist or runbook per event, with times and assignees.
- **Notices** before, at the start and at the end of an event, and when it
  changes: NetBox's bell, Event Rules (webhooks, scripts) and e-mail.
- **Outlook, Google Calendar and CalDAV sync**, an iCal feed per user and
  an `.ics` download per event. Sync is off by default.
- **Compliance rules:** require an event of a type every so often for a set
  of devices and VMs, and see which ones are late.
- **Ongoing events** for unplanned issues, open until someone resolves them.
- **Change freezes**, shown in the top bar to everyone while they run.
- **Overlap warnings** when two events affect the same object.
- **Change requests** of netbox-change-approval on the calendar, if that
  plugin is installed.
- **REST API**, and settings that superusers change in NetBox.

## Requirements

- NetBox 4.7 or later (tested on 4.7.0 and 4.7.7). On an older NetBox the
  plugin is skipped with a warning and NetBox starts without it.
- NetBox's background worker (`rqworker`) running, for notices, automatic
  status and calendar sync.

## Installation

Install into NetBox's Python environment:

```bash
pip install git+https://github.com/mattivaisanen/netbox-calendar.git@v0.2.0
```

Enable it in `configuration.py`:

```python
PLUGINS = ['netbox_calendar']
```

Apply the database changes and restart NetBox and its worker:

```bash
cd /opt/netbox/netbox && python manage.py migrate netbox_calendar
```

The plugin starts with four event types and three roles. Change them under
**Calendar → Event Types** and **Calendar → Event Roles**. Give users the
`netbox_calendar` permissions they need under **Admin → Permissions**.

## Upgrading

```bash
pip install --upgrade git+https://github.com/mattivaisanen/netbox-calendar.git@v0.2.0
cd /opt/netbox/netbox && python manage.py migrate
```

Then restart NetBox and its worker. The [changelog](CHANGELOG.md) lists what
each version needs.

## Uninstalling

1. While the plugin is still installed, remove what would break NetBox
   pages once it is gone (notifications, bookmarks, changelog entries and
   the like about events), then optionally its tables:

   ```bash
   cd /opt/netbox/netbox
   python manage.py prepare_calendar_uninstall
   python manage.py migrate netbox_calendar zero
   ```

2. Remove `netbox_calendar` from `PLUGINS` (and `PLUGINS_CONFIG`), restart
   NetBox and its worker, then `pip uninstall netbox-calendar`.

See [docs/installation.md](docs/installation.md#uninstalling) for details.

## Documentation

- [Installation, upgrading and uninstalling](docs/installation.md)
- [Using the calendar](docs/usage.md)
- [Configuration](docs/configuration.md)
- [Notifications, webhooks and e-mail](docs/notifications.md)
- [Calendar sync: Outlook, Google Calendar, CalDAV](docs/calendar-sync.md)
- [Developer notes](DEVELOPER.md)
- [Changelog](CHANGELOG.md)

## License

Apache License 2.0, see [LICENSE](LICENSE).
