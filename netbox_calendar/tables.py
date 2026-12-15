from datetime import timedelta

import django_tables2 as tables
from django.utils.formats import date_format
from django.urls import reverse
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.timezone import localtime, now
from django.utils.translation import gettext_lazy as _

from dcim.models import Device
from netbox.tables import NetBoxTable, columns
from virtualization.models import VirtualMachine

from .lookup import hidden_links
from .models import ComplianceRule, Event, EventRole, EventType


class EventTypeTable(NetBoxTable):
    name = tables.Column(linkify=True)
    color = columns.ColorColumn()
    change_freeze = columns.BooleanColumn()
    allows_ongoing = columns.BooleanColumn()
    send_email = columns.BooleanColumn()
    notify_group = tables.Column(linkify=True)
    events = columns.LinkedCountColumn(
        viewname='plugins:netbox_calendar:event_list', url_params={'event_type_id': 'pk'}, verbose_name=_('Events'),
    )
    tags = columns.TagColumn(url_name='plugins:netbox_calendar:eventtype_list')

    class Meta(NetBoxTable.Meta):
        model = EventType
        fields = (
            'pk', 'id', 'name', 'slug', 'color', 'icon', 'description', 'default_duration', 'change_freeze',
            'allows_ongoing', 'notify_on', 'reminders', 'notify_group', 'send_email', 'events', 'tags', 'created', 'last_updated',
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


class EventTable(NetBoxTable):
    title = tables.Column(linkify=True)
    event_type = columns.ColoredLabelColumn(verbose_name=_('Type'))
    status = columns.ChoiceFieldColumn()
    impact = columns.ChoiceFieldColumn()
    all_day = columns.BooleanColumn()
    event_owner = tables.Column()
    recurrence = tables.Column(accessor='rrule', verbose_name=_('Repeats'), orderable=False)
    objects = tables.Column(accessor='pk', verbose_name=_('Scope'), orderable=False)
    where = tables.Column(accessor='pk', verbose_name=_('Where'), orderable=False)
    tags = columns.TagColumn(url_name='plugins:netbox_calendar:event_list')

    class Meta(NetBoxTable.Meta):
        model = Event
        fields = (
            'pk', 'id', 'title', 'event_type', 'status', 'impact', 'start', 'end', 'all_day', 'event_owner',
            'recurrence', 'where', 'objects', 'description', 'tags', 'created', 'last_updated',
        )
        default_columns = (
            'pk', 'title', 'event_type', 'status', 'impact', 'start', 'end', 'event_owner', 'recurrence', 'where',
            'objects',
        )

    def render_event_owner(self, value, record):
        # Full name, not the username.
        return record.owner_name

    #: How many linked objects the Scope column names.
    SCOPE_SHOWN = 3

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
            page = getattr(self, 'page', None)
            records = list(page.object_list) if page is not None else list(self.data)
            if record not in records:
                records = [record]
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
        # reader may view (the request is set when the table is configured).
        request = getattr(self, 'request', None)
        return ', '.join(str(place) for place in record.where(request.user if request else None))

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
            hint = _('Last occurrence; the series has ended')
        elif record.is_endless:
            hint = _('Next occurrence; repeats with no end')
        else:
            hint = _('Next occurrence of a repeating event')
        return format_html(' <i class="mdi mdi-repeat text-secondary" title="{}"></i>', hint)

    def render_start(self, value, record):
        return format_html('{}{}', self._moment(record, start=True), self._series_mark(record))

    def render_end(self, value, record):
        if record.ongoing:
            return format_html('<span class="badge text-bg-red">{}</span>', _('Ongoing'))
        return self._moment(record, start=False)

    # Exports get the same times as plain text, without the icon.
    def value_start(self, value, record):
        return self._moment(record, start=True)

    def value_end(self, value, record):
        return str(_('ongoing')) if record.ongoing else self._moment(record, start=False)

    def render_recurrence(self, value, record):
        return record.recurrence_text()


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
    checked = columns.DateTimeColumn(verbose_name=_('Checked'))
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
    same columns as AffectedVMTable (a host's cluster here), so the two tables
    on the event page line up column by column.
    """
    name = tables.Column(linkify=True, attrs={'th': {'class': 'nbcal-col-name'}, 'td': {'class': 'nbcal-name'}})
    site = tables.Column(linkify=True, attrs={'th': {'class': 'nbcal-col-site'}})
    cluster = tables.Column(linkify=True, attrs={'th': {'class': 'nbcal-col-cluster'}})
    role = columns.ColoredLabelColumn(attrs={'th': {'class': 'nbcal-col-role'}})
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
    The interfaces at the ends of an event's picked cables, one row per
    device, grouped by cable: Device, then each picked cable reaching it,
    then that cable's interfaces (trace button and name) and their
    descriptions. Every column draws one text line per interface, so the
    lines of one group line up across the columns. The view sets `ends`:
    {device pk: [(interface, cable)]}, interfaces in name order.
    """
    name = tables.Column(
        linkify=True, verbose_name=_('Device'),
        attrs={'th': {'class': 'nbcal-col-name'}, 'td': {'class': 'nbcal-name'}},
    )
    event_cables = tables.Column(
        empty_values=(), orderable=False, verbose_name=_('Cable'), attrs={'th': {'class': 'nbcal-col-cable'}},
    )
    ports = tables.Column(
        empty_values=(), orderable=False, verbose_name=_('Interface'), attrs={'th': {'class': 'nbcal-col-iface'}},
    )
    port_descriptions = tables.Column(empty_values=(), orderable=False, verbose_name=_('Description'))

    exempt_columns = ('pk',)

    class Meta(NetBoxTable.Meta):
        model = Device
        fields = ('pk', 'id', 'name', 'event_cables', 'ports', 'port_descriptions')
        exclude = ('actions',)
        default_columns = ('name', 'event_cables', 'ports', 'port_descriptions')

    def __init__(self, *args, ends=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.ends = ends or {}

    def groups(self, record):
        """[(cable, [interfaces])] for a device: its interfaces by picked cable, cables in label order."""
        by_cable = {}
        for interface, cable in self.ends.get(record.pk, []):
            by_cable.setdefault(cable, []).append(interface)
        return sorted(by_cable.items(), key=lambda item: str(item[0]))

    @staticmethod
    def lines(groups, line):
        """
        One block per cable group, each with one line per interface: `line`
        (interface, index in its group) gives a line's HTML.
        """
        return mark_safe(''.join(
            format_html('<div class="nbcal-group">{}</div>', mark_safe(''.join(
                format_html('<div class="nbcal-line">{}</div>', line(interface, index))
                for index, interface in enumerate(interfaces)
            )))
            for _cable, interfaces in groups
        ))

    def render_event_cables(self, record):
        # The cable on its group's first line; the other lines stay empty.
        groups = dict(self.groups(record))
        owner = {interface.pk: cable for cable, interfaces in groups.items() for interface in interfaces}
        return self.lines(groups.items(), lambda interface, index: format_html(
            '<a href="{}">{}</a>', owner[interface.pk].get_absolute_url(), owner[interface.pk],
        ) if index == 0 else '')

    def render_ports(self, record):
        # NetBox's trace icon first, so the names line up.
        return self.lines(self.groups(record), lambda interface, index: format_html(
            '<a href="{}" class="btn btn-sm btn-ghost-primary nbcal-trace" title="{}" aria-label="{}">'
            '<i class="mdi mdi-transit-connection-variant" aria-hidden="true"></i></a><a href="{}">{}</a>',
            reverse('dcim:interface_trace', kwargs={'pk': interface.pk}), _('Trace'),
            _('Trace {interface}').format(interface=interface), interface.get_absolute_url(), interface,
        ))

    def render_port_descriptions(self, record):
        # Cut to one line (full text on hover), so the lines stay level.
        return self.lines(self.groups(record), lambda interface, index: format_html(
            '<span title="{}">{}</span>', interface.description, interface.description,
        ) if interface.description else '')
