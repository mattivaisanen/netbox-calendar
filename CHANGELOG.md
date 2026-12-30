# Changelog

## Unreleased

Changed:

- The events list shows fewer, roomier columns: title, owner, start,
  length, repeats, type, status and impact. Length replaces the end time
  (*2d 4h*); repeats are shortened (*Weekly Mon, Thu*), with the whole
  rule as a tooltip. End, Where and Scope stay available in
  **Configure Table**. Saved table settings are kept.
- New events start as *Confirmed* instead of *Planned*. Existing events
  keep their status.
- **Calendar → Events** is the one menu item for events. **List**, **Month**
  and **Timeline** at the top right of each view switch between them. The
  month view and the timeline moved under `/plugins/calendar/events/`; their
  old addresses redirect there, and `/plugins/calendar/` opens the list.
- The month view has a gray line under its title, as the timeline has, so
  their header rows line up.
- The Upcoming Events widget badges have tooltips: the type badge names the
  event type, and *Now*, *Ongoing* and *Overdue* say what they mean.
- *Overrun* is now called *Overdue*, as in the other plugins. In the widget
  it is a red icon on the left, beside the type badge. The `overrun` filter
  keeps its name, so saved links still work.

Removed:

- **Schedule Event** above NetBox's object lists. Schedule from an object's
  Events card or with **Add** on the events list.

Fixed:

- Moving a task in the event form and saving put it back in its old place.
- Deleting an event failed with "'NoneType' object has no attribute 'user'".

## 0.2.0 (2026-12-22)

New:

- `manage.py` commands warn about wrong values in `configuration.py`.
  Where the plugin can't use a value, it uses the default.
- An event whose end passed with tasks still open is marked *Overrun*: a
  red badge by its status in the events list, on the event page and in the
  Upcoming Events widget, where these events are listed first. It stays in
  the current events list, and its status stays *In progress* until the
  last task is done. The events list has an *Overrun* filter.

Changed:

- Python 3.12 or later is required, as in NetBox 4.7.
- The API leaves out an event's regions, site groups, sites and locations
  that the caller may not view, as the event page does.
- Choosing the notify group or users of an event type or compliance rule
  needs permission to view groups or users. Without it the saved choice
  stays as it is.
- An event task can only be linked to an object the user may view.
- The month view moved to `/plugins/calendar/month/`. The old address
  redirects there.
- Status colors are the same on every page and match NetBox's: *In progress*
  and running events are blue, *Degraded* is orange. The timeline shows
  each status in its own color.
- The month view, timeline and Events card show times in 24-hour format.
- Pages spell *Canceled* as NetBox does. Message templates, exports and the
  API still get *Cancelled*.
- Disconnecting a calendar and resetting the feed address ask first in a
  NetBox dialog.
- Colors come from NetBox's theme, apart from those set on event types.
- All texts are reviewed and use clear, standard English. *Length* is now
  *Duration*, *Force order* is *Require this order*, *Scope roll-up* is
  *Include child objects*, *Live refresh* is *Automatic refresh* and *Re-sync*
  is *Sync Again*. Stored values, settings and API fields keep their names;
  column headings in exports and label texts in the API follow the new texts.

Fixed:

- Calendar sync recovers by itself after an error. A connection that shows
  *Error* is tried again on the next sync. An expired sign-in still needs
  **Connect Again**.
- `migrate netbox_calendar zero` no longer fails when a user has a calendar
  feed. Going back past migration 0009 deletes the feed addresses.
- The compliance rule list no longer has an Import button that leads nowhere.
- Event type labels on a compliance rule's page are readable.
- The menu highlights only the page that is open.
- **Schedule Event** shows above object lists. It was always missing.
- Tasks, compliance rule objects and the filter count follow the user's
  view permissions.
- Object pages, the event list, the timeline and the API no longer get
  slower with every event.
- After a save, calendar sync reads only the changed events.
- A CalDAV server that keeps redirecting gives an error instead of counting
  as sent.
- A job that runs too long is stopped as NetBox expects.
- The Events column of the event type list shows the number of events.
- Labels: the owner field is called *Owner*, and the message template help
  lists `journal`.

## 0.1.3 (2026-12-11)

- Event page: every card's columns size to their content instead of fixed
  widths. Names, labels and buttons stay on one line; free text takes the
  rest and wraps. Removes the gap between the task buttons and titles.

- Removing an Affected Other name asks first, like the other removals.

- A cable in an event's scope affects the devices at both far ends of its
  traced path (cable trace through front and rear ports; patch panels are
  passed through). Shown in Affected Devices, the Events card on device
  pages, compliance, exports and notices, and read as cabled now. A new
  **Affected Interfaces** card lists the far-end interfaces, one row each
  with device, cable, trace button, peer (or *Incomplete*) and description.

- Event form: the cable picker finds unlabelled cables by number (`#121`)
  and cables by a device on either end. NetBox's own search matches only
  the label, so such cables showed "No results found". Pasted cable lists
  match labels too.

- Event page: the **Tasks** and **Journal** cards update live. An open
  page checks every ten seconds for task progress and journal entries
  added by others and redraws those cards, so everyone sees the same
  state without reloading. Text being typed in the journal form stays.
  Background tabs pause and catch up when shown. The *Live refresh*
  setting (General tab) sets the interval or turns it off.

- Tasks card: a Start, Done or undo press made on a page that is out of
  date changes nothing and says why ("already started by ..., at ...")
  instead of acting on a state the user never saw, such as taking back
  someone else's Done. Two users pressing at the same moment are handled
  one after the other.

- End now, Resolve and the Affected Other list act on the event as it is
  saved, not as the page showed it: an event is ended or resolved once,
  and names added by two users at once are both kept. Removing a link,
  a person or a name someone else already removed says *Already removed*
  instead of an error page.

- Event form: saving is refused when someone changed the event after the
  form was opened (End now, Resolve, status, another editor). Tasks,
  people and links added on the event page meanwhile are never deleted by
  an older form, nor links to objects the editor may not view (#54, #55).

- Automatic status reads each event again, locked, before saving it, so it
  no longer undoes a cancel or edit made at the same moment (#56).

- Repeating events keep the clock times of the first occurrence across
  daylight saving changes; all-day series no longer gain or lose a day (#57).

- A rule with an end may have at most 10,000 occurrences, and lists no
  longer expand a whole series per row (#58).

- API: links, people, tasks and occurrence changes are listed only for
  events the caller may view (#59). Task completions keep Force order (#60).

- Export Affected: CSV cells that would run as a formula open as text, and
  the Excel file stays valid with & or < in the title or control
  characters in a cell (#62, #63).

- iCal: all-day series write UNTIL as a date, as RFC 5545 requires (#64).

- Bulk import with an id column changes only events the user may edit (#65).

- Calendar sync: the lock outlives the job and only its owner releases it,
  so a slow sync can't be joined by a second one that duplicates events. A
  connection removed during a sync no longer stops the hourly job (#66).

- Tasks can't be ticked for an occurrence that was skipped (#67).

- An ongoing event set to Done or Cancelled (bulk edit, API) is resolved,
  instead of staying ongoing with no way to resolve it (#68).

- Notices: the notify group and object subscribers hear only about events
  they may view; people on the event are always told (#69).

- Change freeze badge: a freeze waiting for approval shows no badge, and
  users who may not view the freeze see the badge without its title or
  link (#70).

- Result preview counts only filtered objects the user may view (#71).

- Month view: years outside 1900-2999 open the current month instead of
  an error page (#72).

- Migrating back past 0017 removes tasks that were only started, instead
  of turning them into done ones (#73).

- Reminders longer than 35 days are sent once, not again a month later (#74).

- Reminders can be at most 52 weeks and event lengths at most 5 years; a
  larger value is a form error instead of an error page (#75).

- "Monthly on the same date" from day 29, 30 or 31 runs on the last day of
  shorter months instead of skipping them. Older rules of this kind say
  that they skip those months (#76).

- Conflict warnings go both ways: an event naming a device now also warns
  about a clashing event that reaches it by site, role, tag or filter (#77).

- A picked interface or port takes in its device everywhere (device page
  card and banner too), with the scope roll-up on; with it off, only the
  interface itself (#78).

- Link objects and Add people on the event page offer only objects,
  groups and contacts the user may view. The Scope card, timeline,
  compliance rule page and API show "Object you may not view" (no name)
  for linked objects the reader may not view (#79).

- Editing one person on an event offers only users, groups and contacts
  the user may view (#80).

- Task times keep their clock time across daylight saving changes; day
  tasks of all-day events no longer show on the day before (#82).

- Events list: the Scope column and its export leave out linked objects
  the reader may not view (#84).

- Outlook sync: an event created again (moved back to an earlier time,
  say) gets a new transactionId, so Outlook doesn't take it for a retry of
  the deleted copy (#86).

- CalDAV: connecting again (a new app password) keeps the calendar in use
  instead of making a new one and leaving the old one behind. When a new
  calendar is needed, events are pushed into it afresh (#88).

- An occurrence can't be moved to before the series starts, where lists
  and the status job would not find it (#90).

- A series start can't be moved past an occurrence that was moved earlier;
  the error names the occurrence to bring back or move first (#92).

- Bulk edit, CSV import and the API follow the event form's rule for
  picking users and groups: without permission to view them, only your
  own user can be set. Import no longer tells whether a username exists (#94).

- A custom or API rule must put an occurrence at the event start. Feeds and
  synced calendars count the start as an occurrence, so they showed one more
  than NetBox. The error names the first time to move the start to (#96).

- Event start and end are stored in whole minutes, also from the API. A
  start with seconds was not seen as the first occurrence of its series.

- Migration 0018 rounds stored event times, and the occurrence times kept
  for skips, moves, task ticks and sent reminders, to whole minutes at once,
  so they keep matching (#98).

- Compliance rules no longer count an event still awaiting approval as
  planned (#101).

- When every object of one criterion kind (a tenant, a location, ...) is
  deleted, the event no longer widens to all devices of its other criteria:
  the criteria match nothing until the event is edited (#103). The event
  form's Result and "Add for each affected object" count it the same way,
  for compliance rules too (#106).

- The events list filtered to one object (the Events card's "View all")
  lists the same events as the card, including those that reach the object
  through criteria, a filter or a picked component (#108).

- The schedule watchdog also re-queues a calendar job whose queue entry was
  left behind by a worker that died, or that failed or was stopped (#110).

- People added to an event after it was scheduled get its invite by e-mail,
  and people taken off get a cancellation, so their calendar doesn't keep
  a meeting that no longer updates. Only they are e-mailed; a group counts
  as its members. Others still get only the bell for people changes (#112).

## 0.1.2 (2026-12-11)

- Event page: **Export Affected** in the Scope card saves every affected
  device, VM and other thing in one CSV, Excel or PDF file.

- Event page: the Affected Devices and Affected Virtual Machines tables
  have the same columns (a device's cluster too) at the same widths, so
  they line up; their Name column ends where the label column of the
  cards above does. The Scope card shows each kind's count next to its
  name. Affected Other is laid out like the tables above it, with its add
  box behind an **Add** button in the header.

- Tasks card: Start and Done are smaller. On a narrow card they show only
  their icons, and who did a task and when shows as an icon whose tooltip
  has the details, so the task title keeps the room.

- **End now** / **Resolve now** asks with the facts: planned end, new end,
  how much earlier, and who will be notified. Shorter, plainer wording
  for tooltips and notes on the event page.

- Event form: paste a list of names into an objects row's picker, one
  per line or separated by commas, semicolons or tabs, and every object
  of that type with one of those names is picked. Names not found are
  listed under the row, with **Add to Not in NetBox** to copy them there.

- Tasks: **Add for each affected object** in the event form adds a task
  per affected object, titled after it and linked to it. A task list is
  **Ordered** (numbered steps) or **Any order**. An ordered list can
  **Force order**: tasks are ticked off only in their listed order, and
  those waiting are grayed out.

- Event page Tasks card: the tick box is replaced by two buttons,
  **Start** (in progress, shown with who started it and when) and
  **Done**. Who did a task and when now shows on the same line as the
  title.

- Event page: an ongoing event's button by its end time is **Resolve
  now** (its end was not known), not **End now**, which is for events
  that finish before their planned end. The button no longer pushes the
  End row out of line.

- **End now**: a running or ongoing event has an **End now** button by
  its end time on the event page. It asks first, with an optional note
  for the journal, then ends the event at that moment (today, for an
  all-day event) and sets it *Done*. People on it are told.

- Automatic status: a single event saved after its start is *In
  progress* at once. Repeating events now follow the clock too: *In
  progress* while an occurrence runs, back to their earlier status
  between occurrences, and *Done* after the last one.

- Event page: journal entries, task titles, occurrence reasons and
  object descriptions wrap inside their cards instead of running past the
  edge. Descriptions show in full on more lines rather than cut to one.
  Event form: a task's assignee stays on one line, so the row's fields
  are the same height. Plainer placeholder in the Affected Other card.

- **Compliance rules** (Calendar → Compliance Rules): devices and VMs
  picked like an event's objects must have an event of a type every so
  often, such as an Upgrade every year for every IP camera. The rule's
  page lists each object as *Compliant*, *Due soon*, *Planned* or *Not
  compliant*, with its last, due and next dates and a button to schedule
  the missing events. An hourly job notifies the rule's users and group
  (bell and the new *Compliance rule not met* Event Rule trigger) when
  objects fall behind. REST API: `compliance-rules/`,
  `compliance-rule-objects/`. Run `migrate`.

- The Events card on object pages moved to the left column and uses
  NetBox's own card style: header buttons (**View all**, **Schedule**),
  a table of events, *None* when empty.

- Journal entries: a notice about a new entry says *Journal entry added
  by &lt;name&gt;* instead of *Event changed*, and carries the entry's
  text (`journal` in Event Rule data and message templates). The event
  page's journal form has a **Don't send notification** box. Journal
  entries the plugin writes for skipped or moved occurrences no longer
  add a second change to the occurrence notice.

- Ongoing events that have started are saved as *In progress*, not
  *Planned* or *Confirmed*. `migrate` fixes ones saved before.

- **Ongoing events:** event types have a new **Allows ongoing** setting.
  Events of those types can pick **End by → Ongoing**: no end, shown from
  the start up to today (the month bar grows each day, the timeline lists
  every day as *Day N*), never repeating, no *Ended* notice. **Resolve**
  on the event page sets the end (now or when it was fixed), adds an
  optional note to the journal and tells people like an invite change.
  Ongoing events stay out of feeds, synced calendars and e-mail invites
  until resolved.
  REST API: `ongoing` on events, `allows_ongoing` on event types. Run
  `migrate`.

- Tasks: the time is picked with a date and time picker and shown in
  24-hour format; times outside the event are flagged in the form and on
  the event page. The assignee menu lists the event's people first
  ("Assign to user...").
- Notifications: whoever adds an event gets the *Scheduled* notice too.
  *Changed* is e-mailed only when the calendar invite changes (title,
  time, recurrence, one occurrence); other changes go to the bell and
  Event Rules only. New journal entries and task assignments send a
  *Changed* notice, and the assignee is told. Event Rule data has a new
  `changes` field.
- **Tasks:** an event can have a checklist, agenda or runbook. The event
  form's **Tasks** section has rows of title, optional time (`09:30`, or
  from the start such as `-30m` or `1d 2h`) and optional assignee, in the
  order listed. The event page's **Tasks** card ticks them off, keeping
  who and when. Repeating events have their own ticks per occurrence.
  REST API: `event-tasks/` and `task-completions/`. Run `migrate`.
- The Events card and running event banner show only on the pages of the
  object types in the new `card_models` setting (also on **Calendar →
  Settings → General**). Default: devices, virtual machines, racks,
  circuits, sites and locations. Before, every object page had the card.
- Repeating events show the occurrence that matters now instead of when the
  series began: the events list's **Start** and **End** and the event
  page's **When** card show the occurrence running now or next (the last
  one once a series has ended). A repeat icon marks these times, and a
  series with no end gets a **No end** badge.
- Fixed: an event's places (regions, site groups, sites, locations) were
  named in full in the iCal feed, the .ics download, synced calendars,
  e-mail invites, the event page and the **Where** column. Each reader now
  sees only the places they may view, like the event's objects.
- Fixed: reminders missed while the worker was down or NetBox's host was
  asleep were dropped after an hour. A missed reminder is now sent when the
  worker runs again, as long as the event has not started; only the latest
  one if several were missed. `reminder_grace_minutes` now applies only to
  *Started* and *Ended*.
- Fixed: reminders stopped for good when Redis lost the background job's
  schedule; NetBox kept showing it as Scheduled and a worker restart
  didn't help. The plugin now checks every ten minutes and queues the job
  again (`watchdog.py`).
- The event form has a **People** section, drawn like the objects rows:
  each row is a role and the users in it, with **Add** for another row.
  Groups and contacts are still added on the event page.
- **Where:** an event can be placed at regions, site groups, sites and
  locations, apart from its objects. A place adds no affected devices or
  objects. It shows on the event page and in a **Where** column, the event
  shows on the place's page (and on what is around or inside it), and the
  event list, month view, timeline, feed and API filter by it
  (`region_id`, `site_group_id`, `site_id`, `location_id`). Calendar apps
  get the places as the event's location. Run `migrate`.
- Fixed: all-day events showed a midnight time (00:00:00) in the events
  table, the event page (next and upcoming occurrences, changed
  occurrences, overlap warnings), the occurrence page and the `{start}`
  and `{end}` message variables. They now show the date only, and the end
  is the last day.
- Fixed: a VLAN on an event was a separate object instead of narrowing
  the devices. A VLAN is now a criterion like a site or role: it picks
  devices and VMs with an interface in that VLAN, untagged or tagged, and
  can be excluded.
- Fixed: deleting an event with a skipped or moved occurrence left a
  journal entry pointing at the deleted event, and opening that entry
  (for example from the event's change log) failed. Run `migrate` to
  remove the entries already left behind.
- Month view: an event lasting several days is one connected bar across
  them, with its title once per week row. A bar going on into the next
  week continues there with its title again.
- With netbox-change-approval, a new event waiting for approval sends no
  notices or reminders, stays out of iCal feeds and is not pushed to
  connected calendars. People hear it was scheduled once it is approved.
- iCal feeds, synced calendars, the event page and e-mail name only the
  linked objects the reader may view; the rest are counted. The REST API
  accepts the same object types as the event form, and only objects the
  caller may view.
- Automatic status changes (in progress, done) are saved one by one: they
  show in the change log as `netbox-calendar`, run Event Rules and
  webhooks, and reach connected calendars.
- CalDAV connects only to `caldav_server` or a host in the new
  `caldav_allowed_hosts` setting, over https, redirects included. Answers
  are parsed with `defusedxml` only.
- Calendar sync tokens stay readable after a `SECRET_KEY` rotation when
  the old key is in `SECRET_KEY_FALLBACKS`.
- Errors reading netbox-change-approval's change requests are logged
  instead of ignored.
- iCal feed tokens are no longer stored in clear text: a feed is found by
  the token's hash, and the token is kept encrypted to show the address.
  Existing feed addresses keep working. Run `migrate`.
- Dates and times on the calendar pages use NetBox's named formats
  (`SHORT_DATETIME_FORMAT`, `SHORT_DATE_FORMAT`, `TIME_FORMAT`), so
  per-user date formats apply.
- The change freeze badge loads only freeze events that can be running.
- `pyproject.toml` declares no dependencies: NetBox brings them all.
- **Calendar → Settings** has tabs: General, Notifications, iCal Feed,
  Outlook, Google and CalDAV. Each tab saves only its own settings, and
  shows how many of them are saved here.
- **Calendar sync.** Users connect their own Outlook, Google Calendar or
  CalDAV calendar (Nextcloud, Fastmail, iCloud and others) on **Calendar →
  Calendar Feed**, and NetBox pushes their events into a NetBox calendar
  there: series with skipped and moved occurrences, kept up to date after
  every save and every hour. It needs only outbound connections from
  NetBox, so it works when NetBox is internal. Each service is off by
  default (`outlook_sync`, `google_sync`, `caldav_sync`); Outlook needs an
  Entra app registration and Google an OAuth client. See
  [docs/calendar-sync.md](docs/calendar-sync.md). **Calendar → Calendar
  Sync** lists connected users for superusers. Run `migrate`.
- The events list shows upcoming and running events. Past events have
  their own grayed-out **Past events** section below, newest first, with
  **Open as list** for bulk actions. New **Past** filter (`past=true` /
  `past=false`), also in the API.
- Month view: past events are grayed out instead of slightly faded.
- The event form's objects are rows: *Include* or *Exclude*, a type and
  its objects, with a button to remove each row and **Add** for another.
  Adding or changing a row no longer redraws the form. **Result** under
  the rows says in plain words what the event covers and counts the
  devices. The rule itself is unchanged.
- On the event page, each linked object has its own row in the Objects
  card with an unlink button on the right.
- Fixed: rules didn't list VMs. Result, the event page (**Affected Virtual
  Machines**), conflict warnings and notices (`vms`) now include the VMs a
  rule covers.
- Tags can be a condition: an event on a tag covers the devices and VMs
  carrying it.
- Event form: after the start, give the end as a **Length** (such as
  `1h 30m`) or an **End date**, picked with the **End by** buttons. Repeat
  is part of the same **When** section and follows the start: weekly must
  include the start's weekday, and the repeat **Ends**: **No end** (the
  default), **Until a day** (not before the start) or after a **Number of
  times**.
- Fixed: date pickers started the week on Sunday whatever the **First day
  of the week** setting. They now follow it, and shade weekends.
- **All day** sits under the start. Ticking it switches the start to a
  date and hides End by; an optional **Last day** makes it run over several
  days.
- Beside **Length**, a read-only box shows the end it gives, such as
  *ends Tue 10.11.2026 12:00*.
- A repeating event lists its **Next** three times under the repeat fields,
  in NetBox's date format, updated as the form is filled in.
- People are added on the event page only. The event form's *Add people*
  section is gone; **Add People** on the People card adds users, groups
  and contacts in one role, and **Add and pick another role** goes on to
  the next. The owner stays in the event form.
- The event page shows the event's journal where the empty Comments panel
  was: the five newest entries and a form to add one without leaving the
  page. The Journal tab still lists them all. Comments (set in the edit
  form) show only when there are some. The add form fills the card.
- Fixed: tick boxes (reminder times, *Notify on*, repeat weekdays) showed
  as empty text fields stacked above their labels. They now sit side by
  side as NetBox checkboxes.
- Direct e-mail has its own **E-mail subject** and **E-mail body**
  templates (Calendar → Settings, `email_subject` and `email_body`),
  separate from the webhook message. **The e-mail body no longer uses the
  Notification message**; copy it to E-mail body to keep the old text.
- Docs and help texts say plainly that each event type needs **Send
  e-mail** on, as well as Direct e-mail.
- Fixed: skipping, moving or bringing back an occurrence failed with
  `NameError: name '_' is not defined`.
- **Edit** on an occurrence replaces **Skip**: skip it, move it to another
  time, or bring it back. Each needs a reason, shown on the event page,
  in the event's journal and change log, and in the *Changed* notice
  (`occurrence` in the Event Rule data; `occurrence` and `reason` in the
  message template).
- Calendar feeds and `.ics` files show moved occurrences at their new time
  (`RECURRENCE-ID`).
- REST API: `occurrence-changes/` endpoint. **The event's `skipped` field
  is replaced by `occurrence_changes`**; existing skipped occurrences are
  kept with the reason "Skipped before reasons were recorded."
- Fixed: the Event Rules list failed to load (TypeError) when a rule
  used a calendar notice as a trigger.
- The calendar's notices (Event scheduled, Event reminder, ...) are now
  listed as Event Rule triggers. They were registered too late for
  NetBox's form to see them.
- Event Rule data has `display` and `detail`, so webhook body templates
  written for netbox-change-approval also work for calendar notices.
- Docs: Event Rules should use the calendar's notice types, not Object
  created/updated/deleted.
- Objects on an event combine as a rule: different kinds AND together
  (a device role and a location: that role's devices in that location),
  several of one kind OR together. Devices and VMs picked one by one are
  always included. **Existing events with several kinds linked now cover
  fewer devices**; check their Affected Devices.
- Objects can be excluded: an excluded location, role or device leaves
  those devices out (`exclude` on event objects in the API).
- The event form's objects section shows only the kinds in use, with an
  **Add objects...** menu to match, include or exclude another kind.
- Affected devices, object pages, conflict warnings, notifications
  (subscribers, contacts, `objects_text`, `excluded`, `devices`) and the
  iCal feed follow the rule.
- Upcoming Events widget: the start time now sits on the same line as the event title.
- The event form has one picker per kind of object (devices, sites, device
  roles, ...) and shows what is already linked when editing. Removing an
  object from a picker unlinks it.
- Linking a device role, device type, manufacturer, platform or tenant
  covers its devices, like sites and locations already did.
- The event page lists every affected device.
- Unlinking an object from the event page asks to confirm first.
- Reminders are set with tick boxes for common times (15 minutes to
  1 week before) plus a box for any other time. On an event, pick whether
  it uses the event type's reminders, its own, or none. Event and event
  type pages show reminder times in words.
- User groups can be added to an event as people. Each member counts as
  on the event, for notices and for editing.
- Users are shown by full name (username when no name is set) on event
  pages, the event list, user pickers and the iCal feed.
- Removing a person from an event asks for confirmation.
- Fixed: timeline titles didn't line up when events had event types with
  names of different lengths. The type column now takes the width of the
  widest type badge on the page; type names are never cut off.

## 0.1.1 (2026-11-03)

- iCal feed: time zone rules start in 1970 so they cover events of every
  year, a standard `NAME` next to `X-WR-CALNAME`, a one-hour refresh hint,
  and the feed is served inline and not cached by proxies.
- Calendar Feed page and usage docs explain why Outlook on the web can fail
  to subscribe to a NetBox that is only reachable internally.

## 0.1.0 (2026-11-03)

First release.

- Events with a type, status, impact, owner and people in roles, linked to
  any NetBox objects or to every object matching a filter.
- Repeating events on any iCal rule, with simple choices on the form,
  daylight-saving-safe times and skipped occurrences.
- Month view, timeline, event list and an Upcoming Events dashboard widget.
- An Events card and running banner on linked objects' pages, with events
  on sites, locations, racks and clusters rolled up to what is in them.
- Schedule one event for many objects from any object list.
- Notices when an event is scheduled, changed, cancelled, before it starts,
  at its start and at its end: NetBox notifications, NetBox Event Rules
  with ready message text and recipients, and optional direct e-mail with
  a calendar invite.
- Personal iCal feed and per-event `.ics` download.
- Change freeze windows, overlap warnings, and automatic status.
- Scheduled change requests from netbox-change-approval on the calendar,
  when that plugin is installed.
- Settings superusers change in NetBox, the REST API, and
  `prepare_calendar_uninstall` for a clean removal.
