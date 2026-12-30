"""
Event types, roles, events, and what an event is linked to.

EventType, EventRole and Event are NetBoxModels: change log, tags, custom
fields, REST API and Event Rules come with that. EventObject (an event's
link to any NetBox object) and EventPerson (a user, user group or contact
on an event, with a role), OccurrenceChange (one occurrence of a series
skipped or moved, with a reason), EventTask (one step of an event's
checklist) and TaskCompletion (a task ticked off for one occurrence) are
change-logged, their entries shown under the event.
ComplianceRule (objects that must have an event of a type every so
often) and its links, ComplianceRuleObject, read like an event's.
FeedToken, SentNotice and PluginSetting are plain bookkeeping, and so are
CalendarConnection and SyncedEvent (a user's link to an outside calendar
and what was pushed there; see sync/).
"""
import hashlib
from datetime import datetime, time, timedelta

from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from netbox.models import ChangeLoggedModel, NetBoxModel
from utilities.fields import ColorField

from . import recurrence
from .choices import (
    ComplianceStatusChoices,
    EventStatusChoices,
    ImpactChoices,
    IntervalUnitChoices,
    NoticeChoices,
    TaskListChoices,
    page_choices,
)


def display_name(user):
    """A user's full name, or their username when no name is set."""
    if user is None:
        return ''
    return user.get_full_name() or user.username


def involving(user):
    """Filter for the events `user` owns or is on, directly or through a group."""
    return (
        models.Q(event_owner=user) | models.Q(people__user=user) | models.Q(people__group__user=user)
    )


def default_notices():
    return [value for value, _label in NoticeChoices.CHOICES]


def default_reminders():
    # One day and one hour before the start, in minutes.
    return [1440, 60]


#: The longest reminder: a year. Longer ones are typing mistakes, and each one
#: makes the reminder job look that far ahead on every run.
MAX_REMINDER = 52 * 7 * 1440


def check_reminders(values):
    """ValidationError for a reminder over MAX_REMINDER minutes."""
    if any(value > MAX_REMINDER for value in values or ()):
        raise ValidationError({'reminders': _('A reminder can be at most 52 weeks before the start.')})


class EventType(NetBoxModel):
    """
    A kind of event (upgrade, planned downtime, ...): its color on the
    calendar, its default length, and who hears about its events and when.
    """
    name = models.CharField(verbose_name=_('name'), max_length=100, unique=True)
    slug = models.SlugField(verbose_name=_('slug'), max_length=100, unique=True)
    color = ColorField(verbose_name=_('color'), default='2196f3')
    icon = models.CharField(
        verbose_name=_('icon'), max_length=50, blank=True,
        help_text=_('The name of a Material Design icon without the prefix "mdi-", for example "wrench" or '
                    '"update".'),
    )
    description = models.CharField(verbose_name=_('description'), max_length=200, blank=True)
    default_duration = models.PositiveIntegerField(
        verbose_name=_('default duration'), default=60,
        help_text=_('The duration in minutes of a new event without an end time.'),
    )
    change_freeze = models.BooleanField(
        verbose_name=_('change freeze'), default=False,
        help_text=_('While an event of this type is in progress, every NetBox page shows a change freeze '
                    'banner.'),
    )
    allows_ongoing = models.BooleanField(
        verbose_name=_('allow ongoing events'), default=False,
        help_text=_('Events of this type can start without an end time, for example unplanned downtime. They '
                    'are ongoing until someone resolves them.'),
    )

    # Notifications. See notifications.py.
    notify_on = ArrayField(
        base_field=models.CharField(max_length=20, choices=NoticeChoices),
        verbose_name=_('notify about'), default=default_notices, blank=True,
        help_text=_('The changes that send notifications. If nothing is selected, no notifications are sent.'),
    )
    reminders = ArrayField(
        base_field=models.PositiveIntegerField(),
        verbose_name=_('reminders'), default=default_reminders, blank=True,
        help_text=_('Minutes before the start. Each event can have its own reminders.'),
    )
    notify_owner = models.BooleanField(verbose_name=_('notify owner'), default=True)
    notify_people = models.BooleanField(
        verbose_name=_('notify participants'), default=True,
        help_text=_('Notify the people in the event whose role receives notifications.'),
    )
    notify_group = models.ForeignKey(
        to='users.Group', verbose_name=_('group to notify'), on_delete=models.SET_NULL,
        related_name='+', blank=True, null=True,
        help_text=_('All members of this group are notified about every event of this type.'),
    )
    notify_subscribers = models.BooleanField(
        verbose_name=_('notify subscribers'), default=False,
        help_text=_('Notify users who are subscribed to a linked object in NetBox.'),
    )
    notify_contacts = models.BooleanField(
        verbose_name=_('notify contacts'), default=False,
        help_text=_('Notify contacts that are assigned to a linked object. Contacts are notified only by email.'),
    )
    send_email = models.BooleanField(
        verbose_name=_('send email'), default=False,
        help_text=_('Also send an email with a calendar invitation to the notified people. Direct email must '
                    'be enabled in the plugin settings.'),
    )

    clone_fields = (
        'color', 'icon', 'default_duration', 'change_freeze', 'allows_ongoing', 'notify_on', 'reminders',
        'notify_owner', 'notify_people', 'notify_group', 'notify_subscribers', 'notify_contacts', 'send_email',
    )

    class Meta:
        ordering = ('name',)
        verbose_name = _('event type')
        verbose_name_plural = _('event types')

    def __str__(self):
        return self.name

    def notify_labels(self):
        """The notices this type sends, as pages show them."""
        labels = dict(page_choices(NoticeChoices))
        return [labels.get(value, value) for value in self.notify_on or ()]

    def get_absolute_url(self):
        return reverse('plugins:netbox_calendar:eventtype', args=[self.pk])

    def clean(self):
        super().clean()
        check_reminders(self.reminders)


class EventRole(NetBoxModel):
    """
    What a person does on an event (technical contact, participant, ...),
    and whether that lets them edit it and get its notifications.
    """
    name = models.CharField(verbose_name=_('name'), max_length=100, unique=True)
    slug = models.SlugField(verbose_name=_('slug'), max_length=100, unique=True)
    can_edit = models.BooleanField(
        verbose_name=_('can edit'), default=False,
        help_text=_('Users with this role can edit the event, like its owner.'),
    )
    notify = models.BooleanField(
        verbose_name=_('receives notifications'), default=True,
        help_text=_('People with this role receive the notifications of the event.'),
    )
    weight = models.PositiveSmallIntegerField(
        verbose_name=_('weight'), default=100, help_text=_('Roles with a lower weight are shown first on an event.'),
    )
    description = models.CharField(verbose_name=_('description'), max_length=200, blank=True)

    class Meta:
        ordering = ('weight', 'name')
        verbose_name = _('event role')
        verbose_name_plural = _('event roles')

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse('plugins:netbox_calendar:eventrole', args=[self.pk])



def span_text(delta):
    """A length of time as "2 d 1 h 30 min" (whole minutes)."""
    minutes = max(int(delta.total_seconds() // 60), 0)
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    parts = [f'{days} d' if days else '', f'{hours} h' if hours else '', f'{minutes} min' if minutes else '']
    return ' '.join(part for part in parts if part) or '0 min'

class Event(NetBoxModel):
    """
    One scheduled event, or a series when `rrule` is set. A series is one
    row: occurrences are worked out when shown (recurrence.py), and
    OccurrenceChange rows skip or move single occurrences.

    All-day events start at local midnight and end at the midnight after
    their last day (exclusive), so overlaps and the iCal feed need no
    special cases.

    An ongoing event (`ongoing`, only for types that allow it) has no end
    yet: its `end` is always the midnight after today (ongoing_end()), set
    when the event is loaded or saved, so it reaches up to today and grows
    by a day each day. The stored `end` is only as fresh as the last save,
    so database filters on the end add `ongoing=True` (end_q()). Resolving
    the event sets a real end and clears `ongoing`.
    """
    title = models.CharField(verbose_name=_('title'), max_length=200)
    event_type = models.ForeignKey(
        to=EventType, verbose_name=_('type'), on_delete=models.PROTECT, related_name='events',
    )
    status = models.CharField(
        verbose_name=_('status'), max_length=20, choices=EventStatusChoices, default=EventStatusChoices.CONFIRMED,
    )
    impact = models.CharField(
        verbose_name=_('impact'), max_length=20, choices=ImpactChoices, default=ImpactChoices.NONE,
    )
    start = models.DateTimeField(verbose_name=_('start'))
    end = models.DateTimeField(verbose_name=_('end'))
    all_day = models.BooleanField(verbose_name=_('all day'), default=False)
    ongoing = models.BooleanField(
        verbose_name=_('ongoing'), default=False,
        help_text=_('The end is not known yet. The event is shown up to today until it is resolved.'),
    )
    event_owner = models.ForeignKey(
        to=settings.AUTH_USER_MODEL, verbose_name=_('owner'), on_delete=models.SET_NULL,
        related_name='+', blank=True, null=True,
    )
    description = models.CharField(verbose_name=_('description'), max_length=200, blank=True)
    comments = models.TextField(verbose_name=_('comments'), blank=True)
    # Things the event affects that are not in NetBox, by name only.
    other_affected = ArrayField(
        base_field=models.CharField(max_length=100), verbose_name=_('other affected items'), blank=True, default=list,
        help_text=_('Names of items that are not in NetBox.'),
    )
    # Whether the tasks are numbered steps (a runbook) or a plain list.
    task_list = models.CharField(
        verbose_name=_('task list'), max_length=20, choices=TaskListChoices, default=TaskListChoices.UNORDERED,
    )
    # Tasks must be ticked off in their listed order (unticked in reverse).
    tasks_in_order = models.BooleanField(verbose_name=_('require task order'), default=False)

    rrule = models.CharField(
        verbose_name=_('recurrence'), max_length=500, blank=True,
        help_text=_('An iCal RRULE, for example FREQ=MONTHLY;BYDAY=2TU. Leave blank if the event does not '
                    'repeat.'),
    )
    reminders = ArrayField(
        base_field=models.PositiveIntegerField(), verbose_name=_('reminders'), blank=True, null=True,
        help_text=_('Minutes before the start. Leave blank to use the reminders of the event type.'),
    )

    # Objects picked by a filter instead of one by one ("every access
    # switch"), worked out when used, so new matching objects join in.
    filter_object_type = models.ForeignKey(
        to='contenttypes.ContentType', verbose_name=_('filter object type'), on_delete=models.SET_NULL,
        related_name='+', blank=True, null=True,
    )
    filter_query = models.CharField(
        verbose_name=_('filter'), max_length=1000, blank=True,
        help_text=_('The filter of an object list, as shown in its address after the "?". For example, '
                    'role=core&status=active.'),
    )

    # Where the event happens. Unlike linked objects these only say where:
    # they never make devices or other objects part of the event.
    regions = models.ManyToManyField(to='dcim.Region', verbose_name=_('regions'), related_name='+', blank=True)
    site_groups = models.ManyToManyField(
        to='dcim.SiteGroup', verbose_name=_('site groups'), related_name='+', blank=True,
    )
    sites = models.ManyToManyField(to='dcim.Site', verbose_name=_('sites'), related_name='+', blank=True)
    locations = models.ManyToManyField(
        to='dcim.Location', verbose_name=_('locations'), related_name='+', blank=True,
    )

    clone_fields = (
        'event_type', 'status', 'impact', 'all_day', 'event_owner', 'rrule', 'reminders',
        'regions', 'site_groups', 'sites', 'locations',
    )

    class Meta:
        ordering = ('start', 'pk')
        verbose_name = _('event')
        verbose_name_plural = _('events')
        indexes = (models.Index(fields=('start', 'end')),)

    def __str__(self):
        return self.title

    @classmethod
    def from_db(cls, db, field_names, values, *args, **kwargs):
        # Newer Django versions pass more arguments (fetch_mode); handed on as they come.
        instance = super().from_db(db, field_names, values, *args, **kwargs)
        # An ongoing event reaches up to today, whatever end was stored on its last save.
        fields = instance.__dict__
        if fields.get('ongoing') and fields.get('start') is not None and 'end' in fields:
            instance.end = ongoing_end(instance.start)
        return instance

    def whole_minutes(self):
        """
        Start and end in whole minutes, as the form gives them. Repeat rules
        drop sub-seconds from the start, so a start stored with them (from
        the API) would not be the series' first occurrence.
        """
        if self.start:
            self.start = self.start.replace(second=0, microsecond=0)
        if self.end:
            end = self.end.replace(second=0, microsecond=0)
            if self.start is None or end > self.start:
                self.end = end

    def save(self, *args, **kwargs):
        # Here too: the API saves its own copy, not the instance it cleaned.
        self.whole_minutes()
        if self.ongoing and self.status in (EventStatusChoices.DONE, EventStatusChoices.CANCELLED):
            # Set Done or Cancelled some other way than Resolve (bulk edit, API): that
            # resolves it too, ending it now (or keeping its end, if not started yet).
            # Left ongoing, its end would keep moving and nothing could resolve it.
            self.ongoing = False
            now = timezone.now()
            if self.start is not None and self.start < now:
                self.end = now
        if self.ongoing and self.start is not None:
            self.end = ongoing_end(self.start)
            # An ongoing issue that has started is happening, not planned.
            if self.status in ONGOING_NOT_YET and self.start <= timezone.now():
                self.status = EventStatusChoices.IN_PROGRESS
        elif self._started_now():
            # Saved after its start: in progress at once, not at the next run of the status job.
            self.status = EventStatusChoices.IN_PROGRESS
        super().save(*args, **kwargs)

    def _started_now(self):
        """Whether this single event is running but still Planned or Confirmed, with automatic status on."""
        from .plugin_settings import on

        if self.rrule or self.start is None or self.end is None or self.status not in ONGOING_NOT_YET:
            return False
        now = timezone.now()
        return self.start <= now < self.end and on('auto_status')

    def can_end_now(self, now=None):
        """
        Whether "End now" applies: a single event that has started, has not
        ended and is not cancelled or done. A series ends one occurrence
        early by moving it instead.
        """
        now = now or timezone.now()
        if self.rrule or self.status not in EventStatusChoices.ACTIVE or self.start > now:
            return False
        return self.ongoing or now < self.end

    @property
    def owner_name(self):
        """The owner's full name, or username when no name is set."""
        return display_name(self.event_owner)

    def get_absolute_url(self):
        return reverse('plugins:netbox_calendar:event', args=[self.pk])

    def status_text(self):
        """The status as pages show it. Templates, exports and the API use get_status_display()."""
        return dict(page_choices(EventStatusChoices)).get(self.status, self.status)

    def get_status_color(self):
        return EventStatusChoices.colors.get(self.status)

    def get_impact_color(self):
        return ImpactChoices.colors.get(self.impact)

    def clean(self):
        super().clean()
        check_reminders(self.reminders)
        self.whole_minutes()
        if self.ongoing:
            self.clean_ongoing()
        if self.start and self.all_day:
            self.start, self.end = all_day_bounds(self.start, self.end or self.start)
        if self.start and self.end and self.end <= self.start:
            raise ValidationError({'end': _('The end must be after the start.')})
        if self.rrule:
            try:
                self.rrule = recurrence.normalize(self.rrule, self.start)
            except ValueError as error:
                raise ValidationError({'rrule': str(error)})
            self.clean_moved()
        if bool(self.filter_object_type_id) != bool(self.filter_query.strip()):
            raise ValidationError({'filter_query': _('Enter both the object type and the filter, or leave both '
                                                     'blank.')})
        if self.filter_object_type_id:
            from .lookup import filter_error  # Not at the top: lookup imports this module.
            if error := filter_error(self.filter_object_type.model_class(), self.filter_query):
                raise ValidationError({'filter_query': error})

    def clean_moved(self):
        """
        Refuse a later series start that would leave a moved occurrence
        before it: lists, the status job and conflicts look for a series
        from its start on, so such a move would go unseen.
        """
        if not self.pk or not self.start:
            return
        moved = self.occurrence_changes.filter(start__lt=self.start).order_by('start')
        for change in moved:
            # A change whose original time is no longer on the rule is ignored anyway.
            if recurrence.is_occurrence(self, change.original_start):
                raise ValidationError({'start': _(
                    'The occurrence of {original} was moved to {moved}, which is before the new start. '
                    'Restore the original time of the occurrence or move it to a later time first.'
                ).format(
                    original=moment_text(change.original_start, self.all_day),
                    moved=moment_text(change.start, self.all_day),
                )})

    def clean_ongoing(self):
        """An ongoing event: its type must allow it, it can't repeat, and its end is today's."""
        if self.event_type_id and not self.event_type.allows_ongoing and not self._was_ongoing():
            raise ValidationError({'ongoing': _('Events of this type must have an end. To allow ongoing '
                                                'events, change the event type first.')})
        if self.rrule:
            raise ValidationError({'rrule': _('An ongoing event cannot repeat.')})
        if self.start:
            self.end = ongoing_end(self.start)

    def _was_ongoing(self):
        """Whether the stored event is ongoing already (it may stay so after its type stops allowing it)."""
        return bool(self.pk) and Event.objects.filter(pk=self.pk, ongoing=True).exists()

    @property
    def ongoing_days(self):
        """Which day an ongoing event is on: 1 on the day it started, 2 the day after, ..."""
        return max((timezone.localdate() - timezone.localtime(self.start).date()).days + 1, 1)

    @property
    def duration(self):
        return self.end - self.start

    @property
    def duration_text(self):
        """The length as "2 d 1 h 30 min"."""
        return span_text(self.duration)

    @property
    def is_recurring(self):
        return bool(self.rrule)

    @property
    def last_day(self):
        """The last day of an all-day event (its end is the midnight after)."""
        return timezone.localtime(self.end - timedelta(seconds=1)).date()

    def effective_reminders(self):
        """Minutes before each start that reminders go out."""
        return self.reminders if self.reminders is not None else self.event_type.reminders

    def where(self, user=None):
        """
        The regions, site groups, sites and locations the event happens at,
        in that order. With `user`, only the places that user may view.
        """
        places = [*self.regions.all(), *self.site_groups.all(), *self.sites.all(), *self.locations.all()]
        if user is None:
            return places
        from .lookup import visible  # lookup imports this module.
        return visible(places, user)

    def where_text(self, user=None):
        """
        Where the event happens, as "Region: North, Site: HQ". With `user`,
        places that user may not view are left out, not even counted.
        """
        return ', '.join(f'{obj._meta.verbose_name.capitalize()}: {obj}' for obj in self.where(user))

    def recurrence_text(self):
        """The recurrence in words ("Every month on the 2nd Tuesday")."""
        return recurrence.describe(self.rrule, self.start) if self.rrule else ''

    def recurrence_summary(self):
        """The recurrence in as few words as a table row allows ("Monthly 2nd Tue")."""
        return recurrence.summary(self.rrule, self.start) if self.rrule else ''

    def occurrences(self, after, before):
        """recurrence.Occurrence objects of this event that overlap [after, before)."""
        return recurrence.occurrences(self, after, before)

    def next_occurrence(self, now=None):
        """The occurrence running now or next, or None."""
        now = now or timezone.now()
        found = recurrence.occurrences(self, now, now + timedelta(days=3660), limit=1)
        return found[0] if found else None

    @property
    def is_endless(self):
        """Whether this is a series that repeats with no end (no UNTIL or COUNT)."""
        return recurrence.is_endless(self.rrule)

    def shown_occurrence(self, now=None):
        """
        The occurrence that lists and the event page show as this event's
        start and end: the event itself when it happens once; for a series,
        the occurrence running now or next, or its last one when the series
        is over. A series' own start is only when it began, which says
        little about an event that repeats for years.

        Kept on the instance, as a table row asks for it once per column.
        """
        if not self.rrule:
            return recurrence.Occurrence(self, self.start, self.end)
        cached = getattr(self, '_shown_occurrence', None)
        if cached is not None and now is None:
            return cached
        found = self.next_occurrence(now)
        if found is None:
            # Over: the last occurrence the rule gives (moves of it are not looked up).
            start, end = recurrence.last_occurrence(self) or (self.start, self.end)
            found = recurrence.Occurrence(self, start, end)
        if now is None:
            self._shown_occurrence = found
        return found


#: Statuses an ongoing event leaves for In progress once it has started.
ONGOING_NOT_YET = (EventStatusChoices.PLANNED, EventStatusChoices.CONFIRMED)


def ongoing_end(start, now=None):
    """
    The end an ongoing event has today: the local midnight after today (or
    after its start day, for one that starts later), so it covers every day
    from its start up to and including today.
    """
    zone = timezone.get_current_timezone()
    last = max(timezone.localdate(now), timezone.localtime(start, zone).date())
    return timezone.make_aware(datetime.combine(last + timedelta(days=1), time(0)), zone)


def end_q(lookup, value):
    """
    Filter on events' end, as Q(end__<lookup>=value), that treats ongoing
    events as ending after any time: their stored end may be days old.
    """
    return models.Q(**{f'end__{lookup}': value}) | models.Q(ongoing=True)


def ended_ids(queryset, now=None):
    """
    Primary keys of the events in `queryset` that are over: nothing left
    running or to come. A one-off event is over at its end; a series when
    it has no occurrence (moved ones included) at or after `now`. An
    ongoing event is never over until resolved, and an overrun one (its
    end passed with tasks open) not until its tasks are done.
    """
    from .overrun import overruns  # overrun imports this module.

    now = now or timezone.now()
    queryset = queryset.filter(ongoing=False)
    ended = set(queryset.filter(rrule='', end__lte=now).values_list('pk', flat=True))
    # Only series whose first occurrence is over can be; check their rule.
    series = queryset.exclude(rrule='').filter(end__lte=now).prefetch_related('occurrence_changes')
    ended.update(event.pk for event in series if event.next_occurrence(now) is None)
    return ended - set(overruns(queryset, now))


def moment_text(value, all_day=False):
    """"2026-12-01 09:00" in local time, or only the date for all-day events."""
    return timezone.localtime(value).strftime('%Y-%m-%d' if all_day else '%Y-%m-%d %H:%M')


def all_day_bounds(start, end):
    """
    (start, end) of an all-day event: local midnight of the first day, and
    the midnight after the last day. An end already at midnight after the
    start is kept, so saving an event twice doesn't move it.
    """
    zone = timezone.get_current_timezone()
    first = timezone.localtime(start, zone).date()
    end_local = timezone.localtime(end, zone)
    last = end_local.date()
    if end_local.time() == time(0) and last > first:
        last -= timedelta(days=1)
    return (
        timezone.make_aware(datetime.combine(first, time(0)), zone),
        timezone.make_aware(datetime.combine(last + timedelta(days=1), time(0)), zone),
    )


class EventObject(ChangeLoggedModel):
    """
    An event's link to any NetBox object (a device, site, circuit, ...).
    How links combine into the devices an event concerns is in lookup.py.
    """
    event = models.ForeignKey(to=Event, on_delete=models.CASCADE, related_name='links')
    object_type = models.ForeignKey(to='contenttypes.ContentType', on_delete=models.CASCADE, related_name='+')
    object_id = models.PositiveBigIntegerField()
    object = GenericForeignKey(ct_field='object_type', fk_field='object_id')
    # Kept so a link to an object deleted since still says what it was.
    object_repr = models.CharField(max_length=200, blank=True)
    # Leaves the object, and the devices and VMs it covers, out of the event.
    exclude = models.BooleanField(verbose_name=_('exclude'), default=False)

    class Meta:
        ordering = ('event', 'exclude', 'object_type', 'object_repr')
        verbose_name = _('event object')
        verbose_name_plural = _('event objects')
        constraints = (
            models.UniqueConstraint(fields=('event', 'object_type', 'object_id'), name='netbox_calendar_link_unique'),
        )
        indexes = (models.Index(fields=('object_type', 'object_id')),)

    def __str__(self):
        name = self.object_repr or self.object_id
        return f'{self.event}: not {name}' if self.exclude else f'{self.event}: {name}'

    def clean(self):
        super().clean()
        from .lookup import EXCLUDABLE  # Not at the top: lookup imports this module.
        if self.exclude and self.object_type_id and \
                f'{self.object_type.app_label}.{self.object_type.model}' not in EXCLUDABLE:
            raise ValidationError({'exclude': _('Only devices, virtual machines, and objects that group them '
                                                'can be excluded.')})

    def get_absolute_url(self):
        return self.event.get_absolute_url()

    def save(self, *args, **kwargs):
        if self.object is not None:
            self.object_repr = str(self.object)[:200]
        super().save(*args, **kwargs)

    def to_objectchange(self, action):
        # Listed in the event's change log.
        objectchange = super().to_objectchange(action)
        objectchange.related_object = self.event
        return objectchange


class EventPerson(ChangeLoggedModel):
    """A NetBox user, user group or contact on an event, with a role."""
    event = models.ForeignKey(to=Event, on_delete=models.CASCADE, related_name='people')
    role = models.ForeignKey(to=EventRole, verbose_name=_('role'), on_delete=models.PROTECT, related_name='+')
    user = models.ForeignKey(
        to=settings.AUTH_USER_MODEL, verbose_name=_('user'), on_delete=models.CASCADE, related_name='+',
        blank=True, null=True,
    )
    group = models.ForeignKey(
        to='users.Group', verbose_name=_('group'), on_delete=models.CASCADE, related_name='+',
        blank=True, null=True, help_text=_('All members of the group take part in the event.'),
    )
    contact = models.ForeignKey(
        to='tenancy.Contact', verbose_name=_('contact'), on_delete=models.CASCADE, related_name='+',
        blank=True, null=True, help_text=_('A person without a NetBox account. Contacts are notified only by '
                                           'email.'),
    )

    class Meta:
        ordering = ('event', 'role__weight', 'role__name', 'pk')
        verbose_name = _('event participant')
        verbose_name_plural = _('event participants')
        constraints = (
            # Exactly one of user, group and contact.
            models.CheckConstraint(
                condition=models.Q(user__isnull=False, group__isnull=True, contact__isnull=True)
                | models.Q(user__isnull=True, group__isnull=False, contact__isnull=True)
                | models.Q(user__isnull=True, group__isnull=True, contact__isnull=False),
                name='netbox_calendar_person_one_of',
            ),
        )

    def __str__(self):
        return f'{self.person_name} ({self.role})'

    def get_absolute_url(self):
        return self.event.get_absolute_url()

    @property
    def person_name(self):
        """Full name of a user, name of a group or contact."""
        if self.user_id:
            return display_name(self.user)
        if self.group_id:
            return self.group.name
        return str(self.contact)

    @property
    def email(self):
        """The e-mail address of a user or contact. Groups have none."""
        if self.user_id:
            return self.user.email or ''
        if self.contact_id:
            return self.contact.email or ''
        return ''

    @property
    def users(self):
        """The NetBox users this row stands for: the user, or a group's members."""
        if self.user_id:
            return [self.user]
        if self.group_id:
            return list(self.group.users.all())
        return []

    def clean(self):
        super().clean()
        if [bool(self.user_id), bool(self.group_id), bool(self.contact_id)].count(True) != 1:
            raise ValidationError(_('Select one user, group or contact.'))

    def to_objectchange(self, action):
        objectchange = super().to_objectchange(action)
        objectchange.related_object = self.event
        return objectchange


class OccurrenceChange(ChangeLoggedModel):
    """
    One occurrence of a repeating event skipped or moved, and why.

    `original_start` is when the rule puts the occurrence. Without `start`
    and `end` it is skipped; with them it happens then instead. A change
    whose original start the rule no longer produces (the event's start or
    rule was edited since) is kept but has no effect.
    """
    event = models.ForeignKey(to=Event, on_delete=models.CASCADE, related_name='occurrence_changes')
    original_start = models.DateTimeField(verbose_name=_('original start'))
    start = models.DateTimeField(verbose_name=_('new start'), blank=True, null=True)
    end = models.DateTimeField(verbose_name=_('new end'), blank=True, null=True)
    reason = models.CharField(verbose_name=_('reason'), max_length=200)

    class Meta:
        ordering = ('event', 'original_start')
        verbose_name = _('changed occurrence')
        verbose_name_plural = _('changed occurrences')
        constraints = (
            models.UniqueConstraint(fields=('event', 'original_start'), name='netbox_calendar_occurrence_unique'),
        )

    def __str__(self):
        when = moment_text(self.original_start, self.event.all_day)
        return f'{self.event}: {when} {"skipped" if self.is_skipped else "moved"}'

    @property
    def is_skipped(self):
        return self.start is None

    @property
    def is_moved(self):
        return self.start is not None

    @property
    def is_active(self):
        """Whether the event's rule still has the original occurrence."""
        return recurrence.is_occurrence(self.event, self.original_start)

    def clean(self):
        super().clean()
        if not self.event_id:
            return
        if not self.event.rrule:
            raise ValidationError(_('Only occurrences of a repeating event can be skipped or moved.'))
        if self.original_start and not recurrence.is_occurrence(self.event, self.original_start):
            raise ValidationError({'original_start': _('The event has no occurrence at this time.')})
        if (self.start is None) != (self.end is None):
            raise ValidationError(_('Enter both a start and an end for the moved occurrence.'))
        if self.start is not None:
            if self.event.all_day:
                self.start, self.end = all_day_bounds(self.start, self.end)
            if self.end <= self.start:
                raise ValidationError({'end': _('The end must be after the start.')})
            if self.start < self.event.start:
                # Lists, the status job and conflicts look for a series from its start on.
                raise ValidationError({'start': _('An occurrence cannot be moved to a time before the series '
                                                  'starts.')})
            usual = (self.original_start, recurrence.occurrence_end(self.event, self.original_start))
            if (self.start, self.end) == usual:
                raise ValidationError(_('These are the original times. Restore the occurrence instead.'))
        if not (self.reason or '').strip():
            raise ValidationError({'reason': _('Enter a reason.')})

    def get_absolute_url(self):
        return self.event.get_absolute_url()

    def to_objectchange(self, action):
        # Listed in the event's change log, with the reason as its message.
        objectchange = super().to_objectchange(action)
        objectchange.related_object = self.event
        if not objectchange.message:
            objectchange.message = self.reason
        return objectchange


def offset_text(minutes):
    """
    A task's time from the event start, in words for forms and lists:
    30 -> "+30m", -90 -> "-1h 30m", 0 -> "+0m".
    """
    parts, rest = [], abs(minutes)
    for unit, size in (('d', 1440), ('h', 60), ('m', 1)):
        count, rest = divmod(rest, size)
        if count:
            parts.append(f'{count}{unit}')
    return f"{'-' if minutes < 0 else '+'}{' '.join(parts) or '0m'}"


class EventTask(ChangeLoggedModel):
    """
    One step of an event's checklist, agenda or runbook.

    Tasks are kept in the order they are listed (`position`). A time is
    optional and relative to the start of each occurrence (`offset`, in
    minutes, negative for before the start), so a task moves with the event
    and fits every occurrence of a series. Being done is not stored here:
    see TaskCompletion.
    """
    event = models.ForeignKey(to=Event, on_delete=models.CASCADE, related_name='tasks')
    position = models.PositiveIntegerField(verbose_name=_('position'), default=0)
    title = models.CharField(verbose_name=_('title'), max_length=200)
    offset = models.IntegerField(
        verbose_name=_('time from start'), blank=True, null=True,
        help_text=_('Minutes from the start of the event. Use a negative number for a time before the start. '
                    'Leave blank for no time.'),
    )
    assignee = models.ForeignKey(
        to=settings.AUTH_USER_MODEL, verbose_name=_('assignee'), on_delete=models.SET_NULL, related_name='+',
        blank=True, null=True,
    )
    # The object the task is about, when made from one of the event's
    # affected objects. Optional; deleting the object keeps the task.
    object_type = models.ForeignKey(
        to='contenttypes.ContentType', verbose_name=_('object type'), on_delete=models.SET_NULL, related_name='+',
        blank=True, null=True,
    )
    object_id = models.PositiveBigIntegerField(verbose_name=_('object ID'), blank=True, null=True)
    object = GenericForeignKey(ct_field='object_type', fk_field='object_id')

    class Meta:
        ordering = ('event', 'position', 'pk')
        verbose_name = _('event task')
        verbose_name_plural = _('event tasks')

    def __str__(self):
        return f'{self.event}: {self.title}'

    def get_absolute_url(self):
        return self.event.get_absolute_url()

    @property
    def offset_text(self):
        """The time from the start ("+1h 30m"), or '' for a task without a time."""
        return '' if self.offset is None else offset_text(self.offset)

    def time_for(self, occurrence):
        """When the task is due in `occurrence` (a recurrence.Occurrence), or None without a time."""
        if self.offset is None:
            return None
        # On the local clock, so a DST change between the start and the task doesn't move it an hour.
        return recurrence.wall_add(occurrence.start, self.offset)

    def to_objectchange(self, action):
        objectchange = super().to_objectchange(action)
        objectchange.related_object = self.event
        return objectchange


def occurrence_key(event, occurrence):
    """
    What a TaskCompletion of `occurrence` is stored under: the occurrence's
    original start for a series (moving it keeps its ticks), None for an
    event that happens once (moving it keeps them too).
    """
    return occurrence.original_start if event.rrule else None


class TaskCompletion(ChangeLoggedModel):
    """
    A task's progress for one occurrence of its event: started (in
    progress) and/or done.

    For a repeating event every occurrence has its own checklist: the row
    is keyed by the occurrence's original start (see occurrence_key()).
    For an event that happens once `occurrence` is empty. A task marked
    done without being started has no start. Taking back the last step
    deletes the row. Who did each step and when is kept.
    """
    task = models.ForeignKey(to=EventTask, on_delete=models.CASCADE, related_name='completions')
    occurrence = models.DateTimeField(verbose_name=_('occurrence'), blank=True, null=True)
    started_by = models.ForeignKey(
        to=settings.AUTH_USER_MODEL, verbose_name=_('started by'), on_delete=models.SET_NULL, related_name='+',
        blank=True, null=True,
    )
    started_at = models.DateTimeField(verbose_name=_('started at'), blank=True, null=True)
    done_by = models.ForeignKey(
        to=settings.AUTH_USER_MODEL, verbose_name=_('completed by'), on_delete=models.SET_NULL, related_name='+',
        blank=True, null=True,
    )
    # Empty while the task is only in progress.
    done_at = models.DateTimeField(verbose_name=_('completed at'), blank=True, null=True)

    class Meta:
        ordering = ('task', 'occurrence')
        verbose_name = _('task progress')
        verbose_name_plural = _('task progress records')
        constraints = (
            # Once per occurrence; for a one-off event (no occurrence) once in all.
            models.UniqueConstraint(
                fields=('task', 'occurrence'), name='netbox_calendar_task_done_unique', nulls_distinct=False,
            ),
        )

    @property
    def is_done(self):
        return self.done_at is not None

    def __str__(self):
        state = 'done' if self.is_done else 'in progress'
        if self.occurrence is None:
            return f'{self.task}: {state}'
        return f'{self.task}: {state} for {moment_text(self.occurrence, self.task.event.all_day)}'

    def get_absolute_url(self):
        return self.task.event.get_absolute_url()

    def to_objectchange(self, action):
        # Listed in the event's change log: who ticked what, and when.
        objectchange = super().to_objectchange(action)
        objectchange.related_object = self.task.event
        return objectchange


#
# Compliance rules
#

class ComplianceRule(NetBoxModel):
    """
    "Devices with role UPS must have an Upgrade event every year."
    Which devices and VMs a rule covers is read from its links exactly as an
    event's are (lookup.Targets); which events count and the interval are
    here. compliance.py works out where each object stands.
    """
    name = models.CharField(verbose_name=_('name'), max_length=100, unique=True)
    description = models.CharField(verbose_name=_('description'), max_length=200, blank=True)
    enabled = models.BooleanField(
        verbose_name=_('enabled'), default=True,
        help_text=_('The background job checks the rule and sends a notification when an object becomes '
                    'non-compliant.'),
    )
    event_types = models.ManyToManyField(
        to=EventType, verbose_name=_('event types'), related_name='compliance_rules',
        help_text=_('An event of any of these types meets the rule.'),
    )
    every = models.PositiveSmallIntegerField(verbose_name=_('interval'), default=1)
    unit = models.CharField(
        verbose_name=_('unit'), max_length=10, choices=IntervalUnitChoices, default=IntervalUnitChoices.YEARS,
    )
    warn_days = models.PositiveSmallIntegerField(
        verbose_name=_('warning period (days)'), default=30,
        help_text=_('The number of days before an object becomes non-compliant when its status changes to '
                    '"Due soon". The status does not change if an event is already planned. Enter 0 for no '
                    'warning.'),
    )
    notify_group = models.ForeignKey(
        to='users.Group', verbose_name=_('group to notify'), on_delete=models.SET_NULL,
        related_name='+', blank=True, null=True,
    )
    notify_users = models.ManyToManyField(
        to=settings.AUTH_USER_MODEL, verbose_name=_('users to notify'), related_name='+', blank=True,
    )
    comments = models.TextField(verbose_name=_('comments'), blank=True)

    # Kept by the background job, not edited: each object's status at the
    # last check ({"<content type>:<pk>": status}), so it notifies only about
    # objects whose status got worse, and the list can show counts.
    states = models.JSONField(default=dict, blank=True, editable=False)
    checked = models.DateTimeField(null=True, blank=True, editable=False)

    # A rule has no "objects by filter" (lookup.Targets reads these from events).
    filter_object_type_id = None
    filter_object_type = None

    clone_fields = ('every', 'unit', 'warn_days', 'notify_group', 'enabled')

    class Meta:
        ordering = ('name',)
        verbose_name = _('compliance rule')
        verbose_name_plural = _('compliance rules')

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse('plugins:netbox_calendar:compliancerule', args=[self.pk])

    @property
    def interval(self):
        """The interval as a relativedelta (a month is a calendar month)."""
        return relativedelta(**{self.unit: self.every})

    @property
    def interval_text(self):
        """"every year", "every 2 years"."""
        names = {
            IntervalUnitChoices.DAYS: (_('day'), _('days')),
            IntervalUnitChoices.WEEKS: (_('week'), _('weeks')),
            IntervalUnitChoices.MONTHS: (_('month'), _('months')),
            IntervalUnitChoices.YEARS: (_('year'), _('years')),
        }
        one, many = names.get(self.unit, (self.unit, self.unit))
        if self.every == 1:
            return _('every {unit}').format(unit=one)
        return _('every {count} {unit}').format(count=self.every, unit=many)

    def count(self, status):
        """How many objects had `status` at the last check."""
        return sum(1 for value in (self.states or {}).values() if value == status)

    # For the rules table and templates.
    @property
    def count_missing(self):
        return self.count(ComplianceStatusChoices.MISSING)

    @property
    def count_due(self):
        return self.count(ComplianceStatusChoices.DUE)

    @property
    def object_count(self):
        return len(self.states or {}) if self.checked else None


class ComplianceRuleObject(ChangeLoggedModel):
    """
    A compliance rule's link to a NetBox object, read like an event's link
    (EventObject): criteria pick devices and VMs, excluded links take them out.
    """
    rule = models.ForeignKey(to=ComplianceRule, on_delete=models.CASCADE, related_name='links')
    object_type = models.ForeignKey(to='contenttypes.ContentType', on_delete=models.CASCADE, related_name='+')
    object_id = models.PositiveBigIntegerField()
    object = GenericForeignKey(ct_field='object_type', fk_field='object_id')
    object_repr = models.CharField(max_length=200, blank=True)
    exclude = models.BooleanField(verbose_name=_('exclude'), default=False)

    class Meta:
        ordering = ('rule', 'exclude', 'object_type', 'object_repr')
        verbose_name = _('compliance rule object')
        verbose_name_plural = _('compliance rule objects')
        constraints = (
            models.UniqueConstraint(
                fields=('rule', 'object_type', 'object_id'), name='netbox_calendar_rule_link_unique',
            ),
        )

    def __str__(self):
        name = self.object_repr or self.object_id
        return f'{self.rule}: not {name}' if self.exclude else f'{self.rule}: {name}'

    def clean(self):
        super().clean()
        from .lookup import EXCLUDABLE  # Not at the top: lookup imports this module.
        if self.exclude and self.object_type_id and \
                f'{self.object_type.app_label}.{self.object_type.model}' not in EXCLUDABLE:
            raise ValidationError({'exclude': _('Only devices, virtual machines, and objects that group them '
                                                'can be excluded.')})

    def get_absolute_url(self):
        return self.rule.get_absolute_url()

    def save(self, *args, **kwargs):
        if self.object is not None:
            self.object_repr = str(self.object)[:200]
        super().save(*args, **kwargs)

    def to_objectchange(self, action):
        # Listed in the rule's change log.
        objectchange = super().to_objectchange(action)
        objectchange.related_object = self.rule
        return objectchange


def feed_token_hash(value):
    """The SHA-256 of a feed token, as stored and looked up (FeedToken.token_hash)."""
    return hashlib.sha256(value.encode()).hexdigest()


class FeedToken(models.Model):
    """
    The secret in a user's iCal feed URL. Resetting it makes a new one.

    Not kept in clear text: a feed is found by the token's hash, and the
    token itself is stored encrypted (sync/tokens.py, a key from
    SECRET_KEY), only so the Calendar Feed page can show the address again.
    A copy of the database alone gives no working feed address.
    """
    user = models.OneToOneField(to=settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='+')
    token_hash = models.CharField(max_length=64, unique=True)
    token_encrypted = models.TextField()
    created = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f'Feed of {self.user}'

    @property
    def token(self):
        """The token in clear text, or '' when it can't be read (SECRET_KEY changed)."""
        from .sync import tokens

        return tokens.decrypt(self.token_encrypted)

    def set_token(self, value):
        from .sync import tokens

        self.token_hash = feed_token_hash(value)
        self.token_encrypted = tokens.encrypt(value)

    @classmethod
    def find(cls, value):
        """The FeedToken of `value` (from a feed URL), or None."""
        return cls.objects.filter(token_hash=feed_token_hash(value)).select_related('user').first()


class SentNotice(models.Model):
    """
    A reminder, start or end notice the background job has sent, so it is
    sent once (jobs.py). Pruned after a month.
    """
    event = models.ForeignKey(to=Event, on_delete=models.CASCADE, related_name='+')
    occurrence = models.DateTimeField()
    kind = models.CharField(max_length=20, choices=NoticeChoices)
    # Minutes before the start, for reminders. 0 otherwise.
    offset = models.PositiveIntegerField(default=0)
    sent = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = (
            models.UniqueConstraint(
                fields=('event', 'occurrence', 'kind', 'offset'), name='netbox_calendar_notice_unique',
            ),
        )

    def __str__(self):
        return f'{self.kind} {self.event_id} {self.occurrence}'


class PluginSetting(models.Model):
    """A setting saved on the Settings page, overriding configuration.py
    until reset. See plugin_settings.py."""
    key = models.CharField(max_length=100, unique=True)
    value = models.JSONField(null=True, blank=True)
    updated = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        to=settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )

    class Meta:
        ordering = ('key',)

    def __str__(self):
        return self.key


class CalendarConnection(models.Model):
    """
    A user's link to an outside calendar (Outlook, ...), which NetBox
    pushes their events to. Tokens are stored encrypted (sync/tokens.py).
    See sync/ for how events get there.
    """
    STATUS_ACTIVE = 'active'
    STATUS_EXPIRED = 'expired'
    STATUS_ERROR = 'error'
    STATUS_CHOICES = (
        (STATUS_ACTIVE, _('Active')),
        (STATUS_EXPIRED, _('Sign-in expired')),
        (STATUS_ERROR, _('Error')),
    )
    #: Which events are pushed.
    SCOPE_MINE = 'mine'
    SCOPE_ALL = 'all'
    SCOPE_CHOICES = (
        (SCOPE_MINE, _('My events (owner or participant)')),
        (SCOPE_ALL, _('All events I can see')),
    )

    user = models.ForeignKey(to=settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='+')
    provider = models.CharField(verbose_name=_('provider'), max_length=30)
    # The outside account, such as the mailbox address, for showing.
    account = models.CharField(verbose_name=_('account'), max_length=255, blank=True)
    # The calendar in that account that holds NetBox's events, and whether
    # NetBox made it (and may delete it on disconnect).
    calendar_id = models.CharField(max_length=500, blank=True)
    own_calendar = models.BooleanField(default=True)
    # The server address, for providers the user names one for (CalDAV).
    server = models.CharField(verbose_name=_('server'), max_length=500, blank=True)
    scope = models.CharField(verbose_name=_('events'), max_length=10, choices=SCOPE_CHOICES, default=SCOPE_MINE)
    # Encrypted (sync/tokens.py). For CalDAV, refresh_token is the app password.
    refresh_token = models.TextField(blank=True)
    access_token = models.TextField(blank=True)
    access_expires = models.DateTimeField(blank=True, null=True)
    status = models.CharField(verbose_name=_('status'), max_length=10, choices=STATUS_CHOICES, default=STATUS_ACTIVE)
    last_sync = models.DateTimeField(verbose_name=_('last sync'), blank=True, null=True)
    last_error = models.TextField(verbose_name=_('last error'), blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('user__username', 'provider')
        constraints = (
            models.UniqueConstraint(fields=('user', 'provider'), name='netbox_calendar_connection_unique'),
        )

    def __str__(self):
        return f'{display_name(self.user)}: {self.provider_label}'

    @property
    def provider_label(self):
        from .sync import get_provider  # Not at the top: sync imports this module.
        provider = get_provider(self.provider)
        return provider.label if provider else self.provider

    def get_absolute_url(self):
        return reverse('plugins:netbox_calendar:my_feed')


class SyncedEvent(models.Model):
    """
    One event as pushed to a connection's calendar: the outside id, and a
    fingerprint of what was sent, so an unchanged event is not sent again.
    `event_id` is a plain number, not a foreign key, so the row outlives a
    deleted event until its outside copy is deleted too.
    """
    connection = models.ForeignKey(to=CalendarConnection, on_delete=models.CASCADE, related_name='synced')
    event_id = models.PositiveBigIntegerField()
    remote_id = models.CharField(max_length=500, blank=True)
    # Provider bookkeeping, such as the ids of single occurrences.
    extra = models.JSONField(default=dict, blank=True)
    fingerprint = models.CharField(max_length=64, blank=True)
    synced = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('connection', 'event_id')
        constraints = (
            models.UniqueConstraint(fields=('connection', 'event_id'), name='netbox_calendar_synced_unique'),
        )

    def __str__(self):
        return f'{self.connection}: event {self.event_id}'
