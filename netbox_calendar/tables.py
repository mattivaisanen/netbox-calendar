from datetime import timedelta

import django_tables2 as tables
from django.db.models import QuerySet
from django.urls import reverse
from django.utils.formats import date_format
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe
from django.utils.timezone import localtime, now
from django.utils.translation import gettext_lazy as _

from dcim.models import Device, Interface
from netbox.tables import NetBoxTable, columns
from virtualization.models import VirtualMachine

from .lookup import hidden_links, visible
from .models import ComplianceRule, Event, EventRole, EventType
from .overrun import overruns


class EventTypeTable(NetBoxTable):
    name = tables.Column(linkify=True)
    color = columns.ColorColumn()
    change_freeze = columns.BooleanColumn()
    allows_ongoing = columns.BooleanColumn()
    send_email = columns.BooleanColumn()
    notify_group = tables.Column(linkify=True)
    # Counted by the views (EVENT_TYPE_QUERYSET in views): `events` itself is the type's related events.
    events = columns.LinkedCountColumn(
        accessor='event_count', viewname='plugins:netbox_calendar:event_list', url_params={'event_type_id': 'pk'},
        verbose_name=_('Events'),
    )
    tags = columns.TagColumn(url_name='plugins:netbox_calendar:eventtype_list')

    class Meta(NetBoxTable.Meta):
        model = EventType
        fields = (
            'pk', 'id', 'name', 'slug', 'color', 'icon', 'description', 'default_duration', 'change_freeze',
            'allows_ongoing', 'notify_on', 'reminders', 'notify_group', 'send_email', 'events', 'tags',
            'created', 'last_updated',
        )
        default_columns = ('pk', 'name', 'color', 'default_duration', 'change_freeze', 'send_email', 'events')


class EventRoleTable(NetBoxTable):
    name = tables.Column(linkify=True)
    can_edit = columns.BooleanColumn()
    notify = columns.BooleanColumn()
    tags = columns.TagColumn(url_name='plugins:netbox_calendar:eventrole_list')

    class Meta(NetBoxTable.Meta):
        model = EventRole
        fields = ('pk', 'id', 'name', 'slug', 'can_edit', 'notify', 'weight', 'description', 'tags', 'created',
                  'last_updated')
        default_columns = ('pk', 'name', 'can_edit', 'notify', 'weight', 'description')


class StatusColumn(columns.ChoiceFieldColumn):
    """
    An event's status as pages show it, with an Overrun badge when its end
    passed with tasks open. Exports keep the stored label.
    """

    def render(self, record, bound_column, value, table):
        html = super().render(record, bound_column, record.status_text())
        found = table_overruns(table).get(record.pk)
        if not found:
            return html
        # Side by side, as on the event page.
        return format_html('<span class="text-nowrap">{} {}</span>', html, overrun_badge(found))


def table_overruns(table):
    """{event pk: Overrun} for the events in `table`, worked out once per table."""
    found = getattr(table, '_overruns', None)
    if found is None:
        rows = getattr(table.data, 'data', None)
        found = overruns(rows) if isinstance(rows, QuerySet) else {}
        table._overruns = found
    return found


def overrun_badge(found):
    """The red Overdue badge, with the open task count as its tooltip."""
    return format_html(
        '<span class="badge text-bg-red" title="{}">{}</span>',
        _('Tasks open: {open} of {total}').format(open=found.open, total=found.total),
        _('Overdue'),
    )


class EventTable(NetBoxTable):
    # The title gets room first, so it wraps less than the short columns beside it.
    title = tables.Column(linkify=True, attrs={'td': {'style': 'min-width: 12rem;'}})
    event_type = columns.ColoredLabelColumn(verbose_name=_('Type'))
    status = StatusColumn()
    impact = columns.ChoiceFieldColumn()
    all_day = columns.BooleanColumn()
    event_owner = tables.Column()
    recurrence = tables.Column(accessor='rrule', verbose_name=_('Repeats'), orderable=False)
    # How long the shown occurrence lasts; takes less room than its end time.
    length = tables.Column(accessor='pk', verbose_name=_('Length'), orderable=False)
    objects = tables.Column(accessor='pk', verbose_name=_('Scope'), orderable=False)
    where = tables.Column(accessor='pk', verbose_name=_('Where'), orderable=False)
    tags = columns.TagColumn(url_name='plugins:netbox_calendar:event_list')

    class Meta(NetBoxTable.Meta):
        model = Event
        fields = (
            'pk', 'id', 'title', 'event_owner', 'start', 'length', 'end', 'all_day', 'recurrence', 'event_type',
            'status', 'impact', 'where', 'objects', 'description', 'tags', 'created', 'last_updated',
        )
        # Title, owner and start first. End, Where and Scope can be added in Configure Table.
        default_columns = (
            'pk', 'title', 'event_owner', 'start', 'length', 'recurrence', 'event_type', 'status', 'impact',
        )

    def render_event_owner(self, value, record):
        # Full name, not the username, kept on one line.
        return format_html('<span class="text-nowrap">{}</span>', record.owner_name)

    def value_event_owner(self, value, record):
        return record.owner_name

    #: How many linked objects the Scope column names.
    SCOPE_SHOWN = 3

    def _records(self, record):
        """The rows of this page (or of the whole export), for checks done once for all of them."""
        page = getattr(self, 'page', None)
        records = [row.record for row in page.object_list] if page is not None else list(self.data)
        return records if record in records else [record]

    def _scope_names(self, record):
        """
        The names of the record's linked objects ("not ..." for excluded ones),
        leaving out objects the reader may not view. Which ones are hidden is
        worked out once for the page (or the whole export), not per row.
        """
        request = getattr(self, 'request', None)
        user = request.user if request else None
        checked = getattr(self, '_scope_checked', None)
        if checked is None or record.pk not in checked:
            records = self._records(record)
            self._scope_checked = {row.pk for row in records} | (checked or set())
            links = [link for row in records for link in row.links.all()]
            self._scope_hidden = getattr(self, '_scope_hidden', set()) | (
                hidden_links(links, user) if user is not None else set()
            )
        return [
            (_('not {name}').format(name=link.object_repr) if link.exclude else link.object_repr)
            for link in record.links.all() if link.pk not in self._scope_hidden
        ]

    def render_objects(self, value, record):
        names = self._scope_names(record)
        text = ', '.join(names[:self.SCOPE_SHOWN])
        return f'{text} …' if len(names) > self.SCOPE_SHOWN else text

    def value_objects(self, value, record):
        # The export names them all.
        return ', '.join(self._scope_names(record))

    def render_where(self, value, record):
        # Names only; the column header says what they are. Only places the
        # reader may view (the request is set when the table is configured),
        # worked out once for the page like the Scope column.
        request = getattr(self, 'request', None)
        checked = getattr(self, '_where_checked', set())
        if record.pk not in checked:
            records = self._records(record)
            places = [place for row in records for place in row.where()]
            self._where_checked = checked | {row.pk for row in records}
            self._where_shown = getattr(self, '_where_shown', set()) | {
                (type(place), place.pk) for place in visible(places, request.user if request else None)
            }
        return ', '.join(str(place) for place in record.where() if (type(place), place.pk) in self._where_shown)

    # Start and End show the occurrence that matters now (Event.shown_occurrence):
    # for a series that is the one running or next, not when the series began.

    @staticmethod
    def _moment(record, start):
        """The shown occurrence's start or end as text; date only for all-day events."""
        occurrence = record.shown_occurrence()
        if record.all_day:
            # All-day occurrences end at the midnight after their last day; show that day.
            day = localtime(occurrence.start if start else occurrence.end - timedelta(seconds=1)).date()
            return date_format(day, 'SHORT_DATE_FORMAT')
        return date_format(localtime(occurrence.start if start else occurrence.end), 'SHORT_DATETIME_FORMAT')

    @staticmethod
    def _series_mark(record):
        """A repeat icon after a series' times, saying which occurrence they are."""
        if not record.rrule:
            return ''
        occurrence = record.shown_occurrence()
        if occurrence.end <= now():
            hint = _('Last occurrence. The series has ended')
        elif record.is_endless:
            hint = _('Next occurrence. The event repeats with no end date')
        else:
            hint = _('Next occurrence of a repeating event')
        return format_html(' <i class="mdi mdi-repeat text-secondary" title="{}"></i>', hint)

    def render_start(self, value, record):
        # One line, so the date and time read together.
        return format_html(
            '<span class="text-nowrap">{}{}</span>', self._moment(record, start=True), self._series_mark(record),
        )

    def render_end(self, value, record):
        if record.ongoing:
            return format_html('<span class="badge text-bg-blue">{}</span>', _('Ongoing'))
        return self._moment(record, start=False)

    # Exports get the same times as plain text, without the icon.
    def value_start(self, value, record):
        return self._moment(record, start=True)

    def value_end(self, value, record):
        return str(_('ongoing')) if record.ongoing else self._moment(record, start=False)

    def render_length(self, value, record):
        if record.ongoing:
            # No end yet: the badge, then how long it has run so far.
            badge = format_html('<span class="badge text-bg-blue">{}</span>', _('Ongoing'))
            if record.start > now():
                return badge
            return format_html(
                '<span class="text-nowrap" title="{}">{} {}</span>', _('Running for this long so far'), badge,
                duration_text(now() - record.start),
            )
        occurrence = record.shown_occurrence()
        return format_html('<span class="text-nowrap">{}</span>', duration_text(occurrence.end - occurrence.start))

    def value_length(self, value, record):
        if record.ongoing:
            return str(_('ongoing'))
        occurrence = record.shown_occurrence()
        return duration_text(occurrence.end - occurrence.start)

    def render_recurrence(self, value, record):
        # Short words in the row, the whole rule as the tooltip.
        return format_html(
            '<span class="text-nowrap" title="{}">{}</span>', record.recurrence_text(), record.recurrence_summary(),
        )

    def value_recurrence(self, value, record):
        # Exports keep the whole rule in words.
        return record.recurrence_text()


def duration_text(span):
    """A length as days, hours and minutes, largest first: "2d 4h", "1h 30m", "45m"."""
    minutes = max(int(span.total_seconds() // 60), 0)
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    parts = []
    if days:
        parts.append(_('{n}d').format(n=days))
    if hours:
        parts.append(_('{n}h').format(n=hours))
    # Minutes only matter below a day.
    if minutes and not days:
        parts.append(_('{n}m').format(n=minutes))
    return ' '.join(str(part) for part in parts) or str(_('{n}m').format(n=0))


class ComplianceRuleTable(NetBoxTable):
    name = tables.Column(linkify=True)
    enabled = columns.BooleanColumn()
    event_types = columns.ManyToManyColumn(linkify_item=True, verbose_name=_('Event types'))
    interval = tables.Column(accessor='interval_text', orderable=False, verbose_name=_('Interval'))
    # Counts from the last background check (ComplianceRule.states).
    not_compliant = tables.TemplateColumn(
        template_code='{% with count=record.count_missing %}{% if count %}<span class="badge text-bg-red">{{ count }}'
                      '</span>{% else %}{{ count }}{% endif %}{% endwith %}',
        orderable=False, verbose_name=_('Not compliant'),
    )
    due_soon = tables.TemplateColumn(
        template_code='{% with count=record.count_due %}{% if count %}<span class="badge text-bg-yellow">{{ count }}'
                      '</span>{% else %}{{ count }}{% endif %}{% endwith %}',
        orderable=False, verbose_name=_('Due soon'),
    )
    objects = tables.Column(accessor='object_count', orderable=False, verbose_name=_('Objects'))
    checked = columns.DateTimeColumn(verbose_name=_('Last checked'))
    notify_group = tables.Column(linkify=True)
    tags = columns.TagColumn(url_name='plugins:netbox_calendar:compliancerule_list')

    class Meta(NetBoxTable.Meta):
        model = ComplianceRule
        fields = (
            'pk', 'id', 'name', 'enabled', 'event_types', 'interval', 'warn_days', 'objects', 'not_compliant',
            'due_soon', 'checked', 'notify_group', 'description', 'tags', 'created', 'last_updated',
        )
        default_columns = ('pk', 'name', 'enabled', 'event_types', 'interval', 'objects', 'not_compliant', 'due_soon')


class AffectedDeviceTable(NetBoxTable):
    """
    The devices an event concerns, embedded in its event page. Columns sort by
    clicking their header; the card's search box filters the rows. It has the
    same columns as AffectedVMTable (a host's cluster here). Columns size to
    their content (event.html).
    """
    name = tables.Column(linkify=True)
    site = tables.Column(linkify=True)
    cluster = tables.Column(linkify=True)
    role = columns.ColoredLabelColumn()
    description = tables.Column(attrs={'td': {'class': 'nbcal-description'}})

    # Only the selection box stays fixed; there is no edit/delete menu here.
    exempt_columns = ('pk',)

    class Meta(NetBoxTable.Meta):
        model = Device
        fields = ('pk', 'id', 'name', 'site', 'cluster', 'role', 'description')
        exclude = ('actions',)
        default_columns = ('name', 'site', 'cluster', 'role', 'description')


class AffectedVMTable(AffectedDeviceTable):
    """The virtual machines an event concerns; works like AffectedDeviceTable."""

    class Meta(AffectedDeviceTable.Meta):
        model = VirtualMachine


class AffectedInterfaceTable(NetBoxTable):
    """
    The interfaces at the ends of an event's picked cables, one row each with
    every detail: device, picked cable, interface (with a trace button), the
    peer at the far end of its traced path ("Incomplete" when the path ends
    early) and description. The view sets `cables`: {pk: Cable} for the
    `event_cable` annotation.
    """
    device = tables.Column(linkify=True, order_by=('device__name', 'device_id', '_name'))
    # Picked cables sort by number: the annotation holds the cable's pk.
    event_cable = tables.Column(verbose_name=_('Cable'), order_by=('event_cable', 'device__name', '_name'))
    name = tables.Column(verbose_name=_('Interface'), order_by=('_name', 'device__name'))
    peer = tables.Column(empty_values=(), orderable=False, verbose_name=_('Connected to'))
    description = tables.Column(attrs={'td': {'class': 'nbcal-description'}})

    exempt_columns = ('pk',)

    class Meta(NetBoxTable.Meta):
        model = Interface
        fields = ('pk', 'id', 'device', 'event_cable', 'name', 'peer', 'description')
        exclude = ('actions',)
        default_columns = ('device', 'event_cable', 'name', 'peer', 'description')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cables = {}

    def render_event_cable(self, value):
        cable = self.cables.get(value)
        return format_html('<a href="{}">{}</a>', cable.get_absolute_url(), cable) if cable else ''

    def render_name(self, record):
        # NetBox's trace icon first, so the names line up.
        return format_html(
            '<span class="text-nowrap"><a href="{}" class="btn btn-sm btn-ghost-primary nbcal-trace" title="{}" '
            'aria-label="{}"><i class="mdi mdi-transit-connection-variant" aria-hidden="true"></i></a>'
            '<a href="{}">{}</a></span>',
            reverse('dcim:interface_trace', kwargs={'pk': record.pk}), _('Trace'),
            _('Trace {interface}').format(interface=record), record.get_absolute_url(), record,
        )

    def render_peer(self, record):
        # The far end of the interface's traced path, as the trace shows it.
        path = record.path
        if path is None or not path.is_complete:
            return format_html('<span class="text-secondary">{}</span>', _('Incomplete'))
        return format_html_join(mark_safe('<br>'), '{}', ((self.peer_link(peer),) for peer in path.destinations))

    @staticmethod
    def peer_link(peer):
        """'device › interface' for a device port, the object's own name for anything else (circuit, power feed)."""
        device = getattr(peer, 'device', None)
        if device is None:
            return format_html('<a href="{}">{}</a>', peer.get_absolute_url(), peer)
        return format_html(
            # Device and chevron stay together, so a narrow column wraps only before the interface.
            '<span class="text-nowrap"><a href="{}">{}</a> '
            '<i class="mdi mdi-chevron-right" aria-hidden="true"></i></span> '
            '<a href="{}">{}</a>',
            device.get_absolute_url(), device, peer.get_absolute_url(), peer,
        )
