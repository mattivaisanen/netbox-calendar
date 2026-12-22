# Developer guide

How the plugin is put together, and why. Read this before changing how
events repeat, how notices are sent or who may edit.

## Ground rules

- **NetBox 4.7+ only**, through documented plugin extension points:
  generic views, `register_model_view`, `PluginTemplateExtension`,
  `DashboardWidget`, `system_job`, `netbox.events.EventType`. No
  monkey-patching.
- **No dependency on other plugins.** The netbox-change-approval
  integration reads its model through `apps.get_model()` when it is
  installed, and never imports it.
- **No extra packages** beyond what NetBox already installs:
  `python-dateutil`, and `requests` and `cryptography` for calendar sync.
  The iCal output is written by hand (`ical.py`).

## Module map

| Module | Responsibility |
|---|---|
| `models.py` | `EventType`, `EventRole`, `Event` (NetBox models), `EventObject`, `EventPerson`, `OccurrenceChange`, `EventTask` and `TaskCompletion` (change-logged parts of an event; a completion is per occurrence, keyed by `occurrence_key()`), plus plain `FeedToken`, `SentNotice` and `PluginSetting`. `all_day_bounds()`. |
| `recurrence.py` | Everything about repeating: validating and normalizing an RRULE, the occurrences in a window, the form's simple choices (`build()` / `parse_simple()`), and the rule in words (`describe()`). |
| `agenda.py` | Turns events (and change requests) into `Entry` rows for the month grid, timeline and widget. |
| `lookup.py` | The targeting rule. `Targets` sorts an event's links into criteria, picked and excluded objects; `concerns()` checks one object, `affected_devices()` builds the same rule as one device query, `events_for_object()` and `describe()` build on them. Also the scope roll-up (`scopes()`), events by filter, and where an event happens (`where_q()`, `events_at()`: places around or inside each other match; never adds devices). |
| `permissions.py` | The edit rule: owner, editing role, superuser or the `manage` action. `editable()` narrows a queryset, `can_edit()` checks one event. |
| `signals.py` | Edit notices (scheduled, changed, cancelled), collected per transaction and sent on commit. |
| `jobs.py` | The five-minute system job: automatic status, reminders, start and end notices, each sent once (`SentNotice`). The hourly sync and compliance jobs. |
| `compliance.py` | Compliance rules: `check()` gives each device and VM a rule covers its last and next occurrence and a status; `run_checks()` (hourly job) keeps the statuses on the rule and notifies about objects that got worse. |
| `watchdog.py` | Middleware that queues the system jobs again when Redis lost their schedule. |
| `event_types.py` | The plugin's NetBox event types, registered on import (before NetBox builds the Event Rule form). |
| `notifications.py` | Recipients, the event data, and the three channels: bell, Event Rules, direct e-mail. |
| `message_template.py` | The Jinja2 templates of the webhook message and the e-mail subject and body, rendered in a sandbox. |
| `ical.py` | RFC 5545 output: feed, `.ics` download and e-mail invites, with a generated `VTIMEZONE`. |
| `sync/` | Calendar sync: `engine.py` (which events go where, fingerprints, errors, jobs), `outlook.py` (Graph sign-in, tokens, event and recurrence mapping), `google.py` (Calendar API), `caldav.py` (discovery, MKCALENDAR, `.ics` PUT), `base.py` (the provider interface, shared HTTP and event text), `tokens.py` (token encryption). |
| `plugin_settings.py` | Settings superusers change in NetBox, layered over `configuration.py`. `check_settings()` is a Django check that warns about wrong values there. |
| `integrations.py` | netbox-change-approval's scheduled change requests on the calendar. |
| `template_content.py` | The Events card and running banner on object pages, the change freeze badge, and **Schedule Event** above object lists. |
| `widgets.py` | The Upcoming Events dashboard widget. |
| `views/`, `forms/` | The pages and forms, one module per subject. `forms/__init__.py` lists the names other modules use; importing `views` registers the model views. |
| `filtersets.py`, `tables.py`, `urls.py`, `navigation.py`, `search.py`, `api/` | Standard NetBox UI and REST API. No page sits at the plugin's root address: NetBox's menu highlights every item whose address is part of the open page's, so the root redirects to `month/`. |
| `management/commands/prepare_calendar_uninstall.py` | Removes rows that would break NetBox pages once the plugin is gone. |

## Repeating events

An event stores one `start`/`end` (the first occurrence) and an iCal
`rrule`. Occurrences are computed, never stored:

- `dateutil.rrule` runs on the **local** wall-clock start (NetBox's
  `TIME_ZONE`), so an event at 22:00 stays at 22:00 across daylight saving
  changes. `UNTIL` is stored in UTC (`...Z`), as RFC 5545 requires with a
  zoned start; `normalize()` converts a local one.
- `occurrences(after, before)` starts the rule at `after - duration`, so an
  occurrence that began before the window and is still running is found.
- `OccurrenceChange` rows skip or move one occurrence, keyed by the start
  the rule gives it (`original_start`), always with a reason. Skipped ones
  are left out and moved ones added at their new time. A change whose
  original start the rule no longer produces is ignored
  (`is_occurrence()`). In iCal a skipped one is an `EXDATE`; a moved one is
  a second `VEVENT` with the same `UID` and a `RECURRENCE-ID`, with no
  `EXDATE` (that would hide the override in Outlook and Google).
- Saving or deleting an `OccurrenceChange` writes a journal entry on the
  event and queues a *Changed* notice with `occurrence` data
  (`signals.py`). The reason is also the change log message.
- Searches stop at 5000 occurrences (`MAX_OCCURRENCES`), so an hourly rule
  with no end can't run away.
- `rrule` is a plain string so any rule works; the form's *Repeat* choices
  are a front end that `build()` turns into a rule and `parse_simple()`
  reads back. A rule they can't express shows as *Custom*.

All-day events are stored as local midnight to the midnight after the
last day (`all_day_bounds()`), so overlap checks need no special case. The
form takes the last day and the iCal output writes `VALUE=DATE`.

## Ongoing events

An event with `ongoing` set has no end yet. Rather than a null `end`
(which every time query, overlap check and calendar output would have to
handle), its `end` is always the midnight after today
(`models.ongoing_end()`):

- `Event.from_db()` and `Event.save()` set it, so any loaded event has the
  current end, and the month grid, timeline and iCal output need nothing
  special to show it up to today.
- The stored `end` is only as fresh as the last save, so a database filter
  on the end uses `end_q()` (which adds `ongoing=True`), and the job's
  "ended" status change excludes ongoing events.
- `signals.py` ignores the daily move of the end; marking an event ongoing
  or resolving it is a *Changed* notice (`ongoing` / `resolved`), e-mailed
  as an invite change.
- Resolving (`forms.ResolveForm`) sets a real end, clears `ongoing` and
  records the *Ended* notice as sent, so none follows the resolve notice.
- Ongoing events are left out of feeds and calendar sync, and their
  e-mails carry no invite (`notify()` passes `invite=False`); a day-long
  block that grows each day is not something people want in Outlook.

## Edit notices on commit

Saving an event from the form is several saves in one transaction: the
event, then each link and person. `signals.py` queues one notice per event
and sends it from `transaction.on_commit`, so:

- a rolled-back save tells nobody;
- a new event is *Scheduled*, not *Scheduled* plus a *Changed* per link;
- the strongest notice wins (`STRENGTH`: scheduled, cancelled, changed).

Whether a callback is already waiting is read from
`connection.run_on_commit` (`_registered()`), not from a flag of our own:
a flag would survive a rollback and silence the next save. A `TestCase`
never commits; `tests/utils.commit()` runs the waiting callbacks the way a
commit would.

`_calendar_quiet = True` on an instance saves it without a notice.

## Reminders and status

`CalendarNoticesJob` runs every five minutes on NetBox's worker:

1. `update_statuses()` moves events to *In progress* and *Done*, each
   saved on its own under a row lock, with a change log entry under
   `netbox-calendar` and no *Changed* notice.
2. For each occurrence in the window, `due_notices()` lists what is due:
   the latest reminder whose time has passed while the occurrence has not
   started (`due_reminder()`), and the start and end within the grace
   (`reminder_grace_minutes`) after their time. A reminder whose time was
   already past when the event was created is skipped.
3. `_send_once()` inserts a `SentNotice` row first; the unique constraint
   makes a second run (or a second worker) skip it. Rows older than 35 days
   are deleted.

Each run queues the next one. If Redis loses a queued run, NetBox's Job
row stays *Scheduled* and the chain stops; a worker restart doesn't help,
since `enqueue_once()` trusts that row. `watchdog.ensure_scheduled()`
deletes rows whose Redis entry is gone (older than a minute, so a row
still being queued is left alone) and calls `enqueue_once()` again. The
middleware runs it after a web request, at most every ten minutes across
all processes (`cache.add()`).

## Notices

`notify()` checks the type's `notify_on`, works out the recipients, builds
the data once and sends it to:

- the **bell**: one `extras.Notification` per user, replacing their earlier
  one about the same event so the list doesn't fill up;
- **Event Rules**: an `EventContext` with the plugin's own event type
  (`netbox_calendar.reminder`, ...) and the data, through `flush_events()`.
  Runs even with no recipients, for channel webhooks;
- **direct e-mail**: `EmailMultiAlternatives` with an `event.ics`
  attachment, `METHOD:REQUEST` or `CANCEL`. `SEQUENCE` is the seconds since
  the event was created at its last save, so calendars take each update as
  newer.

The six event types are registered in `ready()` with a `__str__` that
makes the lazy translation plain text; NetBox's notification menu fails
otherwise.

## The edit rule

NetBox's object permissions decide whether a user may change events at
all. `permissions.editable()` narrows that to events the user owns or is on
with an editing role, unless they are a superuser, have the `manage`
action, or *Restrict editing* is off. Every write path uses it: the edit and
delete views (through `get_queryset()`), bulk views, the event page's own
actions (`EventChangeMixin`), and the API viewsets.

`Event.event_owner` is not called `owner`: NetBox 4.7's form template
renders any `owner` field in its own *Ownership* section.

## The feed

`FeedView` needs no login: the 40-character token in the address stands
for its user, and the events are `restrict()`ed to what that user may
view. The event list's filterset runs on the query string, so any list
filter works on a feed. `ical_feeds` off makes every feed a 404.

## Calendar sync

`CalendarConnection` is one user's link to an outside calendar;
`SyncedEvent` is one event as pushed there, with the provider's id and a
fingerprint of what was sent. `SyncedEvent.event_id` is a plain number so
the row outlives a deleted event until its outside copy is removed.

- **Providers** (`sync/base.Provider`) sign the user in (authorization
  code with PKCE), keep tokens fresh, and `push()` / `remove()` one event.
  `sync.PROVIDERS` lists them. `uses_oauth = False` providers (CalDAV)
  take a server, user name and password through `connect_password()`
  instead; the app password is kept in `refresh_token`, encrypted.
- **The engine** (`sync/engine.py`) builds the wanted set per connection
  (`events_for()`, only the changed events after a save), compares each `fingerprint()` with the stored one, and
  pushes or removes the difference. A cache lock keeps two workers off one
  connection. `AuthExpired` marks the connection expired and sends one
  bell notification (`netbox_calendar.sync_failed`); other errors are kept
  in `last_error` and tried again.
- **Triggers:** `signals.queue_sync()` collects the events saved in a
  transaction and enqueues one `sync_events` RQ job on commit;
  `CalendarSyncJob` (hourly) runs `sync_all()`.
- **Outlook** (`sync/outlook.py`): `payload()` turns an event into plain
  data; `graph_recurrence()` maps the RRULE to a Graph
  `patternedRecurrence`, or returns None and the occurrences are sent as
  single events. A change to the time, the rule or a skipped or moved
  occurrence recreates the series (Graph's exception handling on a changed series is
  not reliable enough to patch); a change to the text patches it.
  `transactionId` stops duplicate creates when a job is retried.
- **Google** (`sync/google.py`): the RRULE goes over as it is, skipped
  occurrences as `EXDATE`s, moved ones as `PATCH`es of the instance
  `<id>_<original start>`. NetBox picks the event id from the event and
  its schedule, so a retry can't duplicate and a new schedule is a new id.
- **CalDAV** (`sync/caldav.py`): `ical.calendar()` without `METHOD`, name
  or attendees, `PUT` as `netbox-<pk>.ics`. Discovery follows RFC 6764
  and RFC 4791 (`current-user-principal`, `calendar-home-set`,
  `MKCALENDAR`); redirects are followed by hand so a `PROPFIND` stays a
  `PROPFIND`. `own_calendar` says whether NetBox made the calendar (and
  may delete it).
- `_http()` (`_dav()` for CalDAV) is the only method that touches the
  network; tests replace it (`tests/test_sync.py`).

## The targeting rule

Links of criteria types (`DEVICE_MATCHES`: site, location, role, VLAN, ...)
AND across types and OR within one; other included links (devices, VMs,
circuits, ...) are added on top; excluded links (`EventObject.exclude`)
are taken out of both. A device or VM filter is one more criterion.

`concerns()` walks `scopes()` of one object; `affected_devices()` writes
the same rule as a `Q` with `DEVICE_MATCHES`. Change both together:
`tests/test_targets.py` checks they agree. `events_for_object()` picks
candidates by link in SQL, reads all their links at once
(`load_links()`), then checks each with `concerns()`. The object's own
surroundings are read once, so the cost does not grow with the events.
`tests/test_queries.py` guards this.

The form's objects section (`TargetFieldsMixin`) is a list of rows:
include or exclude, a type, and a picker. Each picker is a field named
`include__<app>__<model>` or `exclude__<app>__<model>`; two rows of one
type and mode post under the same name and merge. `inc/targets.html` draws
the rows (`event_edit.html` and `inc/event_form.html` draw the rest of the
form as NetBox does). **Add** appends a row from `EventTargetRowView`, and
changing a row's mode or type redraws only that row, so the form does not
move. The hidden `objects_shown` field tells saving that an empty list
means "no objects".

**Result**, under the rows, is loaded from `EventTargetsPreviewView` when a
field changes. It builds `Targets(event, objects)` for an unsaved event, so
it reads the same rule as `concerns()` and `affected_devices()`.

## Compliance rules

`ComplianceRule` has links (`ComplianceRuleObject`) shaped like an
event's, and `filter_object_type_id = None`, so `Targets(rule)`,
`affected_devices()` and `affected_vms()` read it as they read an event.
The form reuses `TargetFieldsMixin` and `inc/event_form.html`;
`save_targets()` writes through `<owner>.links`, so it serves both.

`check()` loads the events of the rule's types (not cancelled) that start
before one interval from now, takes their occurrences from two intervals
back to one ahead, and asks `affected_devices()` / `affected_vms()` of each
event which of the rule's objects it covers (two queries per event). The
status rules are in the module docstring.

`run_checks()` compares each object's status with `ComplianceRule.states`
(`"<content type id>:<pk>": status`, written with `update()` so no change
log) and notifies only about objects whose status became `due` or
`missing` since. The rule page calls `check()` live and never touches
`states`.

## What users may not view

An event can point at objects, places and rules its reader may not view.
Pages, tables and the API leave out their names: `lookup.hidden_links()`
for links and tasks, `lookup.visible()` for anything else. Both check a
whole page of rows in one query per type. In the API, `HiddenObjectMixin`
does it for rows that point at one object. Picking users or groups needs
permission to view them (`PickerPermissionMixin`, `drop_hidden_pickers()`).

## Migrations

```bash
python manage.py makemigrations netbox_calendar --check --dry-run
```

0001 is the schema; 0002 creates the starting event types and roles with
`get_or_create`, so it is safe to run on a database that has them.

## Running tests

From a NetBox checkout with the plugin installed in editable mode:

```bash
python manage.py test netbox_calendar --keepdb
```

`tests/utils.py` has the helpers: `commit()` (see above), `make_event()`
(saves quietly), `make_device()`, `make_user()` and `grant()`.

## CI

`.github/workflows/test.yml` runs on pull requests that touch code: ruff,
the check for missing migrations and the tests, on the newest supported
NetBox. Started by hand (before a release) it also tests NetBox 4.7.0.
Run `ruff check .` before pushing.
