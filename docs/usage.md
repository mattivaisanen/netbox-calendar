# Using the calendar

Everything is under **Calendar** in the NetBox menu.

## Views

- **Month** (Calendar → Month): a month grid of colored events, past ones
  grayed out and cancelled ones struck through. An event lasting several days
  is one bar across them, with its title once per week; a bar going on into
  the next week has a flat end and starts that week's row again. Click a
  day's **+** to add an event on it.
- **Timeline** (Calendar → Timeline): running and upcoming events in date
  order, grouped by day, with impact and linked objects. **Show past**
  looks back instead; **Further ahead** and **Further back** widen the
  range.
- **Events** (Calendar → Events): the standard NetBox list, with filters,
  export, bulk edit, bulk import and bulk delete. It lists upcoming and
  running events; past ones (a series once its last time is over) sit
  grayed out in their own **Past Events** section below, newest first.
  **Open as List** there, or the **Past** filter, gives the full list of
  past events with bulk actions. Exports include past events.
  Rows show the title, owner, start, length (*2d 4h*; ongoing events show
  how long they have run) and a short repeat text (*Monthly 2nd Tue*;
  hover for the whole rule). End, Where and Scope can be added with
  **Configure Table**.
- **Upcoming Events** dashboard widget: the next events, set per widget to
  a number of days ahead, a maximum count, some event types or only your
  own events.

Month and Timeline share the filters above them: type, status, tag, and
*My events (owner or participant)*. Your filters stay when you switch between them.

## Scheduling an event

**Calendar → Events → Add**, **+** on the month view, **Schedule** on an
object's Events card, or **Schedule Event** above an object list.

| Field | Notes |
|---|---|
| Title, Type | The type sets the color, default length, reminders and who is notified. |
| Status | *Planned*, *Confirmed* (the default), *In progress*, *Done* or *Canceled*. |
| Impact | *None*, *Degraded* or *Outage*. Shown on the calendar; outage and degraded events show as busy in calendar apps. |
| Start | When the event begins. |
| All day | Whole days in NetBox's time zone. Ticking it switches the start to a date and hides End by; **Last day** (empty: the start day only) makes it run over several days. |
| End by | **Duration** such as `30m`, `2h` or `1d 4h`, with the end it gives shown beside it, or **End date** as a time; the buttons pick which one is shown. Empty: the type's default length. Types that allow it add **Ongoing**: see [Ongoing events](#ongoing-events). |
| Owner | Leave blank to make yourself the owner of a new event. Notified, and may always edit. |
| Repeat | See [Repeating events](#repeating-events). |
| Where | Regions, site groups, sites and locations where the event happens. Only a place: it adds no devices or other objects. See [Where](#where). |
| Reminders | *Same as the event type*, *No reminders*, or *Select for this event*: tick common times (15 minutes to 1 week before) and type any others in **Other times**, such as `3d, 45m`. |
| Scope | What the event affects: rows of *Include* or *Exclude*, a type and its objects. **Result** says it in words. See [Scope](#scope). |
| Scope by filter | Rarely needed; see [Events by filter](#events-by-filter). |

Times are in NetBox's `TIME_ZONE`.

## Repeating events

Pick how the event repeats:

| Repeat | Example |
|---|---|
| Daily | every 3 days |
| Weekly | every 2 weeks on Tuesday and Friday |
| Monthly on the same date | every month on the 15th |
| Monthly on the same weekday | every 3 months on the 1st Monday, or the last Sunday |
| Yearly | every year on 1 September |
| Custom | any iCal rule (RFC 5545 `RRULE`) |

Repeat sits in the **When** section and follows the start: a weekly event
must repeat on the start's weekday (it is ticked by default, and more days
can be added), and the monthly and yearly kinds take their day from the
start. **Ends** picks how it ends: **No end** (the default), **On a date**
(not before the start) or after a **After a number of occurrences**. **Next occurrences** under the
repeat fields lists the next three times, and follows what is typed.
The monthly weekday follows the start: a start on the 4th Thursday repeats
on the 4th Thursday, a start on the 5th (last) Thursday on the last one.

A custom rule is written as in iCal, without `RRULE:`:

```text
FREQ=MONTHLY;BYDAY=WE;BYSETPOS=-1                  last Wednesday of each month
FREQ=YEARLY;BYMONTH=3,9;BYDAY=1SA                  first Saturday of March and September
FREQ=WEEKLY;INTERVAL=2;BYDAY=SA,SU;UNTIL=20271231  every other weekend until the end of 2027
```

Occurrences keep their local time across daylight saving changes: an event
at 22:00 stays at 22:00.

The event page lists the next occurrences. **Edit** on one of them opens
a form to change only that occurrence:

- **Skip this occurrence**: it does not happen.
- **Move this occurrence**: it happens at the new start and end instead
  (new days for an all-day event).
- **Restore the original time**: undoes a skip or move.

Each needs a reason. The reason shows under **Changed Occurrences** on the
event page, as a journal entry on the event, as the message of its change
log entry, and in the *Changed* notice people get. Calendar feeds and
`.ics` downloads show a skipped occurrence as removed and a moved one at
its new time.

Editing the event changes every occurrence. If its start or recurrence
changes so that a changed occurrence is no longer part of the series, that
change stops applying and is marked on the event page.

## Where

**Where** says where an event happens: any mix of regions, site groups,
sites and locations. It is separate from [Scope](#scope): a power
outage at a site can be placed there without saying that any device in it
is affected. The event's **Affected Devices** stay what its objects say.

Saved from the form with **Where** empty, the event takes the regions,
site groups, sites and locations included in its objects as its places.
Excluded objects don't count, and a **Where** that is filled in is kept.

The event shows on the page of each place, and of what is around or inside
it: an event at a region shows on its sites and their locations, and an
event in a location shows on its site and region. The same goes for the
**Region**, **Site group**, **Site** and **Location** filters of the event
list and the API (`region_id`, `site_group_id`, `site_id`, `location_id`),
and the **Site** filter of the month view and the timeline.

Calendar apps and the feed get the places as the event's location. With no
place set, they get the event's objects, as before.

In the API, `regions`, `site_groups`, `sites` and `locations` are lists of
IDs when written. In CSV import, `sites` takes site names.

## Scope

Link any NetBox object: devices, interfaces, sites, racks, circuits,
virtual machines, IP prefixes, and other plugins' models.

### How objects combine

| Picked | Means |
|---|---|
| Different kinds (a device role and a location) | **AND**: devices of that role in that location. |
| Several of one kind (two device roles) | **OR**: devices of either role. |
| *Exclude* rows (a location, a role, a device) | **NOT**: those devices are left out. |
| Devices, VMs and other objects picked one by one | Always in, unless excluded. |
| A cable | The devices at both far ends of its traced path. |

Example: device roles *Access* and *Core*, location *Floor 2*, except
location *Floor 2 / Lab*, plus the device *edge-1*: every access or core
device on floor 2 outside the lab, and edge-1 wherever it is.

The kinds that match devices are sites, locations, regions, site groups,
racks, clusters, device roles, device types, manufacturers, platforms, tags,
tenants and VLANs. Each covers what is under it, including devices added later: a
region covers the devices of its sites, a location those of its child
locations, a VLAN the devices and VMs with an interface in it (untagged or
tagged). VMs match the same way, except on kinds they don't have
(device type, manufacturer, location, rack). The event page lists the
result under **Affected Devices** and **Affected Virtual Machines**, and
the **Scope** card shows the rule in words. Click a column header in those
tables to sort by it, and type in the **Filter** box to keep the rows where
the name, site, role, cluster or description contains the text.

**Export Affected Objects** in the Scope card's header saves every affected
device, VM and [other thing](#not-in-netbox) in one file: CSV, Excel or
PDF. Each row has the type, name, site, cluster, role, description and a
link to the object (the PDF leaves the link out). Only objects you may
view are included.

### Adding objects

- **On the event form:** **Add** adds a row. Pick *Include* or *Exclude*,
  then a type, then the objects; the bin button removes the row. The type
  menu lists kinds that pick devices and VMs (*Devices and virtual machines by* site,
  role, tag, ...) apart from *Specific objects* (a device, a circuit, ...).
  To pick many objects at once, paste a list of names into a row's picker,
  one per line or separated by commas, semicolons or tabs (a column copied
  from a spreadsheet works). Every object of the row's type with one of
  those names is added, case aside; a circuit is found by its ID. Names
  that match nothing are listed under the row, and **Add to "Not in NetBox"** copies them to [Not in NetBox](#not-in-netbox).
  **Result** says in words what the rows cover and counts the devices;
  **Show devices** lists them. Editing the event shows a row per kind
  linked; removing an object unlinks it on save.
- **On the event page:** **Link Objects** adds objects of any kind, with
  **Exclude** to leave them out. Objects picked one by one show on one line
  per type, with a count and the first names; the arrow opens the full list.
  The cross next to an object removes it, after asking to confirm.
- **From an object list:** tick the rows, then **Schedule Event** above the
  table. The form opens with those objects included.
- **From an object page:** **Schedule** on its Events card.

### Not in NetBox

Things the event affects that are not in NetBox, such as a server another
team runs, can be listed by name. Type them in **Not in NetBox** on the
event form, one per line or separated by commas, or add them in the
**Other Affected Objects** card on the event page (its **Add** button). They are listed only and match
no objects. The events list search finds an event by an exact name.

### On object pages

Device, virtual machine, rack, circuit, site and location pages have an
**Events** card in the left column with the object's running and upcoming events, and a
banner while one runs. A site or location card also lists the events
happening there (see [Where](#where)). The `card_models` setting picks
these object types; add others, such as `dcim.interface` or
`dcim.region`, on **Calendar → Settings → General**. Events can still be
linked to any object type. **All events linked to this object**
opens the event list for the object. A device or VM page shows the events
whose rule takes it in, and not those that exclude it.

A picked cable follows NetBox's cable trace through front and rear ports,
so a trunk between two patch panels affects the devices patched in on
either side; the panels themselves are passed through. A cable on no
traced path yet affects the devices on its own two ends. The path is read
as cabled now: re-cabling after the event was made changes the list.
Needs *Include child objects* (below); without it a cable is only itself.

**Affected Interfaces** lists those far-end interfaces, one row each:
device, the picked cable that reaches it, interface (with a trace button),
peer and description. Click a header to sort. The peer is
the far end of the interface's own cable trace, or *Incomplete* when the
trace stops before reaching one.

The cable picker finds a cable by its label, its number (`#121` or `121`)
or a device on either end. NetBox's own search matches the label only, so
an unlabelled cable could not be found by number before.

With *Include child objects* on (the default), events higher up also show:

| On the page of | Also shows events on |
|---|---|
| Device | its site, the site's region and site group (and their parents), its location (and parents), rack and cluster; its role (and parents), device type, manufacturer, platform, tenant and the VLANs on its interfaces |
| Device (cabling) | cables on any traced path through one of its ports |
| Interface, port, other device component | its device, and everything the device shows |
| Virtual machine | its site (and region, site group), cluster and host device; its role, platform, tenant and the VLANs on its interfaces |
| Rack | its site (and region, site group) and location (and parents) |
| Location | its site (and region, site group) and parent locations |
| Site | its region and site group (and their parents) |
| Region, site group | their parents |

### Events by filter

Picked kinds cover most needs. For anything finer, an event can use a
filter, written as on that type's list URL. A device or VM filter is one
more condition (AND) on top of the picked kinds; a filter of any other type
adds the objects it matches. Pick the object type and write the filter:

```text
platform=ios-xe&status=active
site_id=12&role=access-switch
tag=edge&has_primary_ip=true
```

The filter is checked each time the event is shown, so objects added later
are included. Unknown filter names are refused when saving. The event page
shows the matching objects and links to the full list.

## People

Each event has an **owner** and any number of people in **roles**. A person
is a NetBox user, a user group (Admin → Groups), or a contact
(Organization → Contacts) for someone without an account, such as a vendor
engineer. A group counts as each of its members: they may edit the event
when the role can edit, and are notified when the role notifies, so people
joining or leaving the group are covered without changing the event.

Users are shown by full name, or by username when no name is set.

The owner is always one user.

Roles (Calendar → Event Roles) decide:

- **Can edit:** people in the role may change the event.
- **Notify:** people in the role get the event's notices.

The event form's **People** section has a row per role: pick the role,
then any number of users for it, and **Add** for another row. Saving adds
and removes users to match the rows.

Groups and contacts are added on the event page. **Add People** on the
People card takes a role and any mix of users, groups and contacts for it.
**Add and pick another role** saves them and opens the form again for the
next role. **Change role** and **Remove** change one person; **Remove**
asks for confirmation first. The owner is set in the event form.

### Who can edit an event

NetBox's own permissions always apply first: changing an event needs
`change` on Event, deleting it `delete`. With *Restrict editing* on (the
default), a user also needs to be one of:

- the event's owner
- on the event in a role that can edit
- a superuser
- given the additional action `manage` on Event (Admin → Permissions)

Others can view the event but see no Edit or Delete button, and the API
refuses their changes. Turn *Restrict editing* off to use NetBox
permissions only.

## Tasks

Tasks turn an event into a checklist, agenda or runbook: "Announce the
downtime", "Back up the config", "Upgrade", "Check the monitoring".

The event form's **Tasks** section has a row per task: a title, an
optional time (a date and time picker, opening at the event's start) and
an optional assignee. The assignee menu lists the people on the event
first, then everyone else. **Add** gives another row, the grip on the
left edge drags a row to a new place (or Alt+Up / Alt+Down on it), and the bin
removes it. Tasks are listed in the order of the rows.

**Add for Each Affected Object** adds a row per device, VM and other
object the Scope rows cover, and per name under *Not in NetBox*, as
the form stands. Each row is titled after its object and linked to it
(the link icon in front of the title). Objects that already have a row
are skipped, so pressing it again after adding objects only adds the new
ones.

The buttons in the footer set the list style: **In order** (numbered steps,
in the form and on the event page) or **Any order**. On an
ordered list, **Require this order** makes the tasks a strict sequence: on the
event page a task can't be started or done until the ones before it are
done, and a done task can't be taken back once a later one was started.
Tasks still waiting are grayed out.

Times are kept relative to the start, so they move with the event and fit
every occurrence of a repeating event. A time before the start or after
the end is allowed (preparation, checks afterwards) but flagged in the
form and on the event page. Times are always shown in 24-hour format.
Assigning a task notifies the assignee (see
[Notifications](notifications.md)).

The **Tasks** card on the event page lists the tasks with their time and
assignee, and two buttons for each: the wrench marks it **in progress**
(the row shows who started it and when) and the check marks it **done**
(the title is struck through and the row shows who did it and when).
Pressing a lit button takes that step back. Each step shows in the
event's change log. People who may edit the event can work on any task;
the assignee of a task can work on that task even without edit rights. **Edit Tasks** opens the event form at the tasks.

**Repeating events:** every occurrence has its own ticks. The card shows
the occurrence the **When** card shows (the one running now or next), so
last week's ticks don't carry over to this week. An occurrence that ended
with tasks open is shown instead until they are done (see
[Overrun](#overrun)). A moved occurrence keeps
its ticks. Removing a task removes its ticks too.

## Journal

The **Journal** card on the event page lists the five newest journal
entries and has a form to add one. Use it for notes that build up over
time: what was agreed, what went wrong, what to check next time. Adding an
entry needs NetBox's *add journal entry* permission, not edit rights on the
event. The **Journal** tab lists every entry and is where entries are
edited or deleted.

A new entry sends a *Changed* notice that names who wrote it and carries
the text (see [Notifications](notifications.md)). Tick **Do not send notifications** next to **Add Entry** to add a note without telling
anyone. Entries added on the Journal tab or through the REST API always
notify.

### Live updates

An open event page keeps its **Tasks** and **Journal** cards current:
every ten seconds (the *Automatic refresh* setting) it asks NetBox whether a
task, a task's progress or a journal entry changed, and redraws those two
cards when one did. Everyone with the page open sees a task started or
done, or a new entry, without reloading. Text being typed in the journal
form stays. A tab in the background does not ask; it catches up as soon
as it is shown again.

The event's **Comments** field is a fixed description, set in the edit
form and sent as the event text in calendar feeds. Its panel shows only
when it has text.

## Change freezes

An event type with **Change freeze** marks a period when no changes should
be made. While such an event runs, every NetBox page shows a red **Change
freeze** button in the top bar, linking to it. The plugin does not block
changes itself.

## Overlapping events

The event page warns when another event overlaps its next occurrence on
the same linked object, so two teams don't take down the same device at
once.

## Ongoing events

Some events have no end when they are added, such as a fault noticed this
morning. Tick **Allow ongoing events** on their event type, and the event form's
**End by** gets a third button, **Ongoing**. The start is when the issue
was noticed.

An ongoing event:

- is shown from its start up to and including today: its bar on the month
  view grows by a day each day and ends in a dotted edge, and the timeline
  lists it on every day so far, as *Day 1*, *Day 2* and so on;
- shows **Ongoing** instead of an end in lists, on the event page and on
  object pages;
- is *In progress* once its start has passed, even if saved as *Planned*
  or *Confirmed*;
- cannot repeat, and sends no *Ended* notice.

When the issue is fixed, press **Resolve Now** by the end time to resolve
it at this moment, after a confirmation with room for a note. To give an
earlier time, press **Resolve** at the top of the event page. It asks when
it was fixed (default: now; the last day for an all-day event) and for an
optional note, which goes to the event's journal. The event gets that end,
its status becomes *Done*, and people on it are told, by email too when
the type sends email. Anyone who may edit the event can resolve it.

Ongoing events stay out of calendar apps: they are left out of feeds and
synced calendars, and their emails (the resolve one too) carry no
invite, so nobody gets a block of days in their calendar. Once resolved,
the event is in feeds and synced calendars like any other. The event's own
**Add to Calendar** download still works, ending with today.

## Compliance rules

A compliance rule says that a set of devices and VMs must have an event
of a given type every so often. Calendar → **Compliance Rules** → **Add**:

- **Event types**: which events count. Any of the types picked.
- **Interval** and **Unit**: how often, such as 1 year or 6 months.
- **Warning period (days)**: how long before the due date an object shows as *Due
  soon*. 0 turns the warning off.
- **Objects**: the same rows as on an event (see [Scope](#scope)).
  Rules check devices and VMs; other objects in the rows are ignored.
- **Group to notify** and **Users to notify**: who is told.

An event counts for an object when it concerns that object by the same
rule the Events card uses. Cancelled events and skipped occurrences do not
count. An occurrence counts from its start, so an upgrade in progress
already counts.

Each object gets one status:

| Status | Meaning |
|---|---|
| Compliant | The last event was less than the interval ago, and either the due date is not close or the next event is planned before it. |
| Due soon | The due date is within the warn days and nothing is planned before it. |
| Planned | No recent event (or never one), but one is planned. The due date shows red when it has passed. |
| Not compliant | No recent event and nothing planned. |

The rule's page works the statuses out when it is opened, worst first,
with buttons to show one status. The calendar button on a row opens the
event form filled in for that object; **Schedule for N objects** in the
card header does the same for every object that is *Due soon* or *Not
compliant*.

A background job checks enabled rules every hour. When objects become *Due
soon* or *Not compliant*, the rule's users and group get one bell
notification listing them, and Event Rules get the *Compliance rule not met* event (see [notifications.md](notifications.md#compliance-rules)).
An object is told about once per status, so it is told again only if it
recovers and falls behind again. The counts in the rules list are from
the last check.

## Status

Single events move to *In progress* at their start and *Done* at their end
(the *Automatic status* setting, on by default); an ongoing event stays *In
progress* until resolved. An event saved after its start is *In progress*
at once; otherwise the background job changes the status within five
minutes. A repeating event is *In progress* while one of its occurrences
runs, goes back to its earlier status (*Planned* or *Confirmed*) between
occurrences, and is *Done* after its last one. These automatic changes
send no *Event changed* notice: the start and end notices cover them.

### Overrun

An event with tasks is *Overrun* when its end has passed and some of its
tasks are not done. It shows a red **Overrun** badge next to its status
in the events list and on the event page, with the number of open tasks.
The Upcoming Events widget lists overrun events first. An overrun event
stays in the current events list, not under *Past Events*, and the
*Overrun* filter finds all of them.

An overrun event is not set *Done* automatically. When the last open task
is done, the event is *Done* at once. Setting the status to *Done* or
*Canceled* by hand also ends the overrun. Ongoing events and events
without tasks are never overrun.

For a repeating event only the occurrence that ended last counts. The
event page then shows the tasks of that occurrence, unless another
occurrence is running. The link next to the badge opens them.

A running single event has an **End Now** button by its end time, for
when it finishes earlier than planned. It asks first, showing the
planned end, the new end, how much earlier that is and who will be
notified, with an optional note for the journal. It then ends the event
at that moment (today, for an all-day event) and sets it *Done*. Participants are told of the
new end, like any change of time. To end one occurrence of a series
early, move it instead. An ongoing event, whose end was not known, has
**Resolve Now** there instead (see [Ongoing events](#ongoing-events)).

Cancel an event, rather than deleting it, so people are told; deleting
notifies nobody.

## In Outlook and other calendars

- **Your feed** (Calendar → Calendar Feed): a personal address to subscribe
  to in Outlook, Google Calendar, Apple Calendar or on a phone. It holds
  the events you may view and updates when they change. Each entry names
  only the objects you may view. The address works
  without a NetBox login, so keep it private; **Reset Address** replaces it.
  Add filters to the address to narrow it, as on the event list:
  `?impact=outage`, `?mine=true`, `?event_type=upgrade&status=confirmed`.
- **Outlook sync** (Calendar → Calendar Feed, when an admin has set it
  up): **Connect Outlook Calendar** puts your events in a NetBox calendar
  in your mailbox and keeps it up to date. It works when NetBox is only
  reachable inside your network. See [calendar-sync.md](calendar-sync.md).
- **One event:** **Add to Calendar** on the event page downloads it as an
  `.ics` file.
- **Email invites:** with direct email on, notices arrive with the event
  attached as an invite (a cancellation for cancelled events). See
  [notifications.md](notifications.md#direct-email).

Calendar apps refresh subscriptions on their own schedule, often every few
hours.

### When Outlook says "We can't add the calendar"

Outlook on the web, the new Outlook, Outlook mobile and Google Calendar
download the feed from their own internet servers, not from your computer.
The error (often with an empty calendar name) means those servers could not
download the feed. Check that:

- the feed address opens from outside your network, for example on a phone
  with Wi-Fi off;
- it uses `https://` with a certificate from a public CA, not an internal one;
- no proxy, VPN gateway or single sign-on page sits in front of it;
- the *NetBox address* setting (`netbox_url`) is the public address, so the
  feed page shows that address.

Classic Outlook for Windows and Apple Calendar download the feed from your
computer, so an internal address works there. If NetBox must stay internal,
use one of those, [Outlook sync](calendar-sync.md), or the per-event `.ics`
download.

## Change requests from netbox-change-approval

If netbox-change-approval is installed, its approved change requests with an
**Apply at** time appear on the month view and timeline (the *Change
requests on the calendar* setting). The calendar reads them only; it does
not need the plugin.

netbox-change-approval gates changes to every NetBox model, the calendar's
included. To schedule events without approval, add approval rules there
with the outcome *Skip approval* for **Calendar > Event**, **Event Type**
and **Event Role**, or list them in its `exempt_models` (see
[configuration.md](configuration.md#with-netbox-change-approval)).

## REST API

Under `/api/plugins/calendar/`:

| Endpoint | |
|---|---|
| `events/` | Events. Filters as on the event list, plus `after`, `before` (ISO times) and `object_type` + `object_id` (`?object_type=dcim.device&object_id=7`). A new event's owner is the API user unless `event_owner` is given. |
| `event-objects/` | Links between events and objects (`event`, `object_type`, `object_id`). |
| `event-people/` | People on events (`event`, `role`, and one of `user`, `group` or `contact`). |
| `event-tasks/` | Tasks (`event`, `position`, `title`, `offset` in minutes from the start, negative for before it, `assignee`, optional `object_type` and `object_id`). An event's `task_list` is `unordered` or `ordered`; `tasks_in_order` forces ticking in order. |
| `task-completions/` | Ticked tasks (`task`, `occurrence`: the original start of the occurrence for a repeating event, empty for a one-off). `done_by` is the API user. Deleting unticks. |
| `occurrence-changes/` | Skipped or moved occurrences (`event`, `original_start`, `start`, `end`, `reason`). No `start` and `end`: skipped. Deleting brings the occurrence back and needs a `changelog_message` as the reason. |
| `event-types/`, `event-roles/` | Types and roles. |
| `compliance-rules/` | Compliance rules. `states` (each object's status at the last check, by `<content type id>:<id>`) and `checked` are read only. |
| `compliance-rule-objects/` | The objects of a compliance rule (`rule`, `object_type`, `object_id`, `exclude`), as on events. |

Event responses include the recurrence in words, the linked objects and
the changed occurrences.
Changing an event, its links, people or tasks follows the same edit rule
as the web pages; an assignee may also tick their own task. The links, people and occurrence change endpoints also need
NetBox permissions on Event Object, Event Person and Occurrence Change.
