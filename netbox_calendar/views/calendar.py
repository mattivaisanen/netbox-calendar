"""The month view and the timeline."""
from datetime import date, timedelta

from django.core.exceptions import PermissionDenied
from django.db.models import Q, prefetch_related_objects
from django.shortcuts import render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.generic import View

from utilities.views import ConditionalLoginRequiredMixin

from .. import agenda, filtersets, forms, plugin_settings
from ..lookup import hidden_links
from ..models import Event


def link_names(entries, user, limit=5):
    """
    Put on each entry's event the names of its first `limit` links (as
    `link_names`) for the timeline, leaving out those `user` may not view.
    """
    # Several entries share one event: a series, or the days of an ongoing one.
    events = list({id(entry.event): entry.event for entry in entries if entry.event is not None}.values())
    prefetch_related_objects(events, 'links')
    hidden = hidden_links([link for event in events for link in event.links.all()], user)
    for event in events:
        event.link_names = [
            (_('not {name}').format(name=link.object_repr) if link.exclude else link.object_repr)
            for link in event.links.all() if link.pk not in hidden
        ][:limit]


#: The years the month view shows; the weeks around the very first and last
#: years of the date range can't be computed.
MIN_YEAR, MAX_YEAR = 1900, 2999


def filtered_events(request, drop=()):
    """The events the user may view, narrowed by the page's filters (without `drop`)."""
    queryset = Event.objects.restrict(request.user, 'view')
    data = request.GET.copy()
    for key in drop:
        data.pop(key, None)
    return filtersets.EventFilterSet(data, queryset, request=request).qs


def filter_query(request, drop=()):
    """The page's filters as a query string, without `drop`, for links that keep them."""
    query = request.GET.copy()
    for key in ('year', 'month', 'start', 'days', *drop):
        query.pop(key, None)
    return query.urlencode()


class MonthView(ConditionalLoginRequiredMixin, View):
    """The month calendar: whole weeks, each day with its events."""

    def get(self, request):
        if not request.user.has_perm('netbox_calendar.view_event'):
            raise PermissionDenied
        today = timezone.localdate()
        try:
            year = int(request.GET.get('year', today.year))
            month = int(request.GET.get('month', today.month))
            shown = date(year, month, 1)
            if not MIN_YEAR <= year <= MAX_YEAR:
                # The weeks around the first and last years overflow the date range.
                raise ValueError
        except ValueError:
            shown = today.replace(day=1)
        first_weekday = plugin_settings.first_weekday()
        first, last = agenda.month_bounds(shown.year, shown.month, first_weekday)
        after = agenda.local_midnight(first)
        before = agenda.local_midnight(last + timedelta(days=1))
        entries = agenda.entries(filtered_events(request), after, before, request.user)
        previous = (shown - timedelta(days=1)).replace(day=1)
        following = (shown + timedelta(days=32)).replace(day=1)
        return render(request, 'netbox_calendar/month.html', {
            'shown': shown,
            'weeks': agenda.month_grid(shown.year, shown.month, entries, first_weekday),
            'weekday_names': agenda.weekday_names(first_weekday),
            'previous': previous,
            'following': following,
            'today': today,
            'query': filter_query(request),
            'filter_form': forms.CalendarFilterForm(request.GET),
            'keep_month': {'year': shown.year, 'month': shown.month},
            'active_tab': 'month',
        })


class TimelineView(ConditionalLoginRequiredMixin, View):
    """Every event in date order, grouped by day: from today on, or past ones."""
    STEP = 30

    def get(self, request):
        if not request.user.has_perm('netbox_calendar.view_event'):
            raise PermissionDenied
        today = timezone.localdate()
        past = request.GET.get('past') == 'true'
        try:
            days = max(1, min(int(request.GET.get('days', self.STEP)), 3660))
        except ValueError:
            days = self.STEP
        if past:
            after = agenda.local_midnight(today - timedelta(days=days))
            before = timezone.now()
        else:
            after = timezone.now()
            before = agenda.local_midnight(today + timedelta(days=days + 1))
        events = filtered_events(request)
        if past:
            # Ongoing events are never past, but the days they have been going on are: list them too.
            ongoing = filtered_events(request, drop=('past',)).filter(ongoing=True)
            events = Event.objects.filter(Q(pk__in=events.values('pk')) | Q(pk__in=ongoing.values('pk')))
        entries = agenda.entries(events, after, before, request.user)
        link_names(entries, request.user)
        groups = agenda.by_day(
            entries, first_day=None if past else today, days=(timezone.localtime(after).date(), today),
        )
        if past:
            groups.reverse()
        return render(request, 'netbox_calendar/timeline.html', {
            'groups': groups,
            'past': past,
            'days': days,
            'more_days': days + self.STEP,
            'today': today,
            'query': filter_query(request, drop=('past',)),
            'filter_form': forms.CalendarFilterForm(request.GET),
            'keep_timeline': {'past': 'true'} if past else {},
            'active_tab': 'timeline',
        })
