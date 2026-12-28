"""
What the month view, the timeline, the widget and the object card show:
occurrences of events in a time range as Entry rows, laid out as a month
grid (month_grid()) or grouped by day (by_day()).

In the month grid an entry lasting several days is one bar across those
days. A bar never crosses a week row: it ends at the week's last day and
continues as a new bar (with its title again) on the next row.

An ongoing event (no end yet) is an entry up to and including today, so
its bar grows by a day each day; the timeline lists it on every day it
has been going on (by_day()).

Scheduled change requests of netbox-change-approval are shown too, when
that plugin is installed (integrations.py), as read-only entries.
"""
import calendar
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta

from django.db.models import Q
from django.utils import timezone
from django.utils.dates import WEEKDAYS_ABBR

from . import integrations
from .choices import EventStatusChoices
from .models import end_q
from .plugin_settings import get_setting


@dataclass
class Entry:
    """One thing on the calendar: an event occurrence or a scheduled change request."""
    title: str
    start: datetime
    end: datetime
    url: str
    color: str  # hex, from the event type; empty is shown in NetBox's gray
    all_day: bool = False
    event: object = None
    occurrence: object = None
    kind: str = 'event'
    icon: str = ''
    status: str = ''
    status_label: str = ''
    status_color: str = ''
    impact: str = ''
    type_name: str = ''
    ongoing: bool = False
    # An overrun.Overrun when the occurrence ended with tasks open (the widget lists those first).
    overrun: object = None
    # The timeline day this copy of an ongoing entry is listed on (by_day()).
    shown_day: date = None

    @property
    def ongoing_day(self):
        """Which day of an ongoing entry `shown_day` is: 1 on the day it started."""
        day = self.shown_day or timezone.localdate()
        return (day - timezone.localtime(self.start).date()).days + 1

    @property
    def is_running(self):
        return self.start <= timezone.now() < self.end

    @property
    def is_past(self):
        return self.end <= timezone.now()

    @property
    def is_cancelled(self):
        return self.status == EventStatusChoices.CANCELLED

    @property
    def last_day(self):
        return timezone.localtime(self.end - timedelta(seconds=1)).date()

    def days(self):
        """The local dates this entry covers."""
        first = timezone.localtime(self.start).date()
        last = self.last_day if self.end > self.start else first
        return [first + timedelta(days=n) for n in range((last - first).days + 1)]


@dataclass
class Day:
    date: date
    in_month: bool
    is_today: bool


@dataclass
class Bar:
    """An entry's piece in one week row: columns `column` .. `column + span - 1` (1-based)."""
    entry: Entry
    column: int
    span: int
    lane: int = 0
    continues_before: bool = False
    continues_after: bool = False
    starts_here: bool = True


@dataclass
class Week:
    """One row of the month grid: its 7 Days and the bars laid over them in lanes."""
    days: list
    bars: list = field(default_factory=list)

    @property
    def lanes(self):
        return max((bar.lane for bar in self.bars), default=0)


def overlapping(after, before):
    """Filter for the events that may have an occurrence in [after, before); a series is worked out later."""
    return Q(start__lt=before) & (end_q('gt', after) | ~Q(rrule=''))


def event_entries(queryset, after, before):
    """Entries for every occurrence of the events in `queryset` that overlaps [after, before)."""
    events = queryset.filter(overlapping(after, before)).select_related(
        'event_type',
    ).prefetch_related('occurrence_changes')
    found = []
    for event in events:
        for occurrence in event.occurrences(after, before):
            found.append(event_entry(event, occurrence))
    return found


def event_entry(event, occurrence, **fields):
    """The Entry of one occurrence of `event`; `fields` set or replace its values."""
    event_type = event.event_type
    values = dict(
        title=event.title,
        start=occurrence.start,
        end=occurrence.end,
        url=event.get_absolute_url(),
        color=event_type.color,
        all_day=event.all_day,
        event=event,
        occurrence=occurrence,
        icon=event_type.icon,
        status=event.status,
        status_label=str(event.status_text()),
        status_color=event.get_status_color(),
        impact=event.impact,
        type_name=event_type.name,
        ongoing=event.ongoing,
    )
    values.update(fields)
    return Entry(**values)


def entries(queryset, after, before, user=None):
    """Events and (when shown) scheduled change requests in [after, before), oldest first."""
    found = event_entries(queryset, after, before)
    if user is not None and get_setting('change_requests', True) is not False:
        found += integrations.change_request_entries(user, after, before)
    found.sort(key=lambda entry: (entry.start, not entry.all_day, entry.title))
    return found


def month_bounds(year, month, first_weekday=0):
    """(first, last) dates shown for a month: whole weeks around it."""
    first = date(year, month, 1)
    last = date(year, month, calendar.monthrange(year, month)[1])
    first -= timedelta(days=(first.weekday() - first_weekday) % 7)
    last += timedelta(days=(first_weekday - 1 - last.weekday()) % 7)
    return first, last


def local_midnight(day):
    return timezone.make_aware(datetime.combine(day, time(0)), timezone.get_current_timezone())


def month_grid(year, month, all_entries, first_weekday=0):
    """
    Weeks of the month. Each Week has its 7 Days and one Bar per entry
    piece in that week, stacked in lanes so bars never overlap.
    """
    first, last = month_bounds(year, month, first_weekday)
    today = timezone.localdate()
    days = {}
    day = first
    while day <= last:
        days[day] = Day(day, day.month == month, day == today)
        day += timedelta(days=1)
    ordered = list(days.values())
    weeks = [Week(ordered[i:i + 7]) for i in range(0, len(ordered), 7)]
    for week in weeks:
        week.bars = week_bars(week, all_entries)
    return weeks


def week_bars(week, all_entries):
    """The entries' bars in one week, each given the lowest free lane (1-based)."""
    week_first = week.days[0].date
    week_last = week.days[-1].date
    bars = []
    for order, entry in enumerate(all_entries):
        covered = entry.days()
        first, last = covered[0], covered[-1]
        if last < week_first or first > week_last:
            continue
        shown_first, shown_last = max(first, week_first), min(last, week_last)
        bars.append((order, Bar(
            entry=entry,
            column=(shown_first - week_first).days + 1,
            span=(shown_last - shown_first).days + 1,
            continues_before=first < week_first,
            continues_after=last > week_last,
            starts_here=first >= week_first,
        )))
    # Longer bars first on a day (as calendar apps do), then the entries' own order.
    bars.sort(key=lambda item: (item[1].column, -item[1].span, item[0]))
    lane_ends = []  # lane_ends[n]: last column used in lane n + 1
    for _order, bar in bars:
        end = bar.column + bar.span - 1
        for n, used_until in enumerate(lane_ends):
            if used_until < bar.column:
                lane_ends[n] = end
                bar.lane = n + 1
                break
        else:
            lane_ends.append(end)
            bar.lane = len(lane_ends)
    return [bar for _order, bar in bars]


def by_day(all_entries, first_day=None, days=None):
    """
    [(date, entries)] for the timeline: an entry lasting days is listed on
    its first shown day (not before `first_day`). An ongoing entry is
    listed on every day it covers within `days` (first, last), each copy
    knowing its day (Entry.ongoing_day), so the timeline shows how long it
    has been going on.
    """
    groups = {}
    for entry in all_entries:
        start = timezone.localtime(entry.start).date()
        if first_day is not None and start < first_day:
            start = first_day
        if entry.ongoing and days is not None:
            for day in entry.days():
                if max(start, days[0]) <= day <= days[1]:
                    groups.setdefault(day, []).append(replace(entry, shown_day=day))
            continue
        groups.setdefault(start, []).append(entry)
    return sorted(groups.items())


def weekday_names(first_weekday=0):
    """Short weekday names in column order."""

    return [WEEKDAYS_ABBR[(first_weekday + n) % 7] for n in range(7)]
