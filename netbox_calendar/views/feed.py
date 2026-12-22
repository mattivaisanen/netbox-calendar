"""iCal: the personal feed, and the download of one event. Also the export of what an event affects."""
import secrets
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.views.generic import View

from utilities.views import ConditionalLoginRequiredMixin

from .. import export, filtersets, ical, integrations, plugin_settings
from ..lookup import Targets, affected_devices, affected_vms, describe
from ..models import CalendarConnection, Event, EventType, FeedToken
from .sync import sync_cards


class EventICSView(ConditionalLoginRequiredMixin, View):
    """One event as an .ics file, to add it to a calendar by hand."""

    def get(self, request, pk):
        event = get_object_or_404(Event.objects.restrict(request.user, 'view'), pk=pk)
        text = ical.calendar([event], name=event.title, describe=_describer(request.user),
                             where=_placer(request.user))
        response = HttpResponse(text, content_type='text/calendar; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="event-{event.pk}.ics"'
        return response


class EventAffectedExportView(ConditionalLoginRequiredMixin, View):
    """
    Every affected device, VM and other thing of an event as one file:
    ?format=csv (default), xlsx or pdf. Only objects the user may view.
    """

    def get(self, request, pk):
        event = get_object_or_404(Event.objects.restrict(request.user, 'view'), pk=pk)
        kind = request.GET.get('format', 'csv')
        if kind not in export.FORMATS:
            raise Http404
        targets = Targets(event)
        devices = affected_devices(event, targets).restrict(request.user, 'view').select_related(
            'site', 'cluster', 'role',
        )
        vms = affected_vms(event, targets).restrict(request.user, 'view').select_related('site', 'cluster', 'role')
        head = export.headers()
        # Links with the NetBox address: the netbox_url setting, else the address this request came to.
        def link(path):
            url = ical.absolute_url(path)
            return url if url != path else request.build_absolute_uri(path)

        body = export.rows(devices.order_by('name'), vms.order_by('name'), event.other_affected, link)
        if kind == 'csv':
            data = export.to_csv(head, body)
        elif kind == 'xlsx':
            data = export.to_xlsx(head, body, event.title)
        else:
            subtitle = _('Affected objects: {count}. Exported {when}.').format(
                count=len(body), when=date_format(timezone.localtime(), 'SHORT_DATETIME_FORMAT'))
            data = export.to_pdf(head, body, event.title, subtitle)
        extension, content_type = export.FORMATS[kind]
        response = HttpResponse(data, content_type=content_type)
        response['Content-Disposition'] = f'attachment; filename="event-{event.pk}-affected.{extension}"'
        return response


def _describer(user):
    """What an event concerns, in words (the iCal LOCATION), naming only objects `user` may view."""
    return lambda event: describe(event, user=user)


def _placer(user):
    """Where an event happens, in words (the iCal LOCATION), naming only places `user` may view."""
    return lambda event: event.where_text(user)


def feed_token(user, reset=False):
    """
    The user's feed token (a FeedToken), made on first use, when reset, or
    when the stored one can't be read any more (SECRET_KEY changed).
    """
    token = FeedToken.objects.filter(user=user).first()
    if token is None or reset or not token.token:
        token = token or FeedToken(user=user)
        token.set_token(secrets.token_urlsafe(32))
        token.save()
    return token


class MyFeedView(ConditionalLoginRequiredMixin, View):
    """The user's personal feed address, with optional filters, and a reset button."""

    def get(self, request):
        if not request.user.is_authenticated:
            return redirect(f"{reverse('login')}?next={request.path}")
        token = feed_token(request.user)
        path = reverse('plugins:netbox_calendar:feed', args=[token.token])
        return render(request, 'netbox_calendar/feed.html', {
            'enabled': plugin_settings.on('ical_feeds'),
            # The netbox_url setting when set, else the address this page was opened at.
            'feed_url': ical.absolute_url(path) if plugin_settings.get_setting('netbox_url') else
            request.build_absolute_uri(path),
            'base_url': plugin_settings.get_setting('netbox_url') or '',
            'event_types': EventType.objects.restrict(request.user, 'view'),
            'sync_providers': sync_cards(request),
            'scope_choices': CalendarConnection.SCOPE_CHOICES,
            'active_tab': 'feed',
        })

    def post(self, request):
        if not request.user.is_authenticated:
            raise PermissionDenied
        feed_token(request.user, reset=True)
        messages.success(request, _('Your feed has a new address. The old address no longer works.'))
        return redirect('plugins:netbox_calendar:my_feed')


# NetBox may require a login on every page (LOGIN_REQUIRED); calendar apps can't sign in.
@method_decorator(login_not_required, name='dispatch')
class FeedView(View):
    """
    A user's events as an iCal feed, for Outlook and other calendars. No
    login: the secret token in the address stands for the user, and the
    feed holds only events that user may view. Filters as on the event list
    (event_type, status, mine, tag, ...) narrow it.
    """

    def get(self, request, token):
        if not plugin_settings.on('ical_feeds'):
            raise Http404
        found = FeedToken.find(token)
        if found is None or not found.user.is_active:
            raise Http404
        user = found.user
        request.user = user
        # Events waiting for approval in netbox-change-approval are left out until approved.
        queryset = Event.objects.restrict(user, 'view').exclude(pk__in=integrations.all_awaiting_approval())
        queryset = filtersets.EventFilterSet(request.GET, queryset, request=request).qs
        # Single events from the last 90 days on; repeating series whole. Ongoing
        # events have no end to show in a calendar: left out until resolved.
        since = timezone.now() - timedelta(days=90)
        queryset = queryset.filter(ongoing=False).filter(Q(end__gte=since) | ~Q(rrule='')).select_related(
            'event_type', 'event_owner',
        ).prefetch_related('occurrence_changes')
        text = ical.calendar(queryset, name=_('NetBox events'), describe=_describer(user), where=_placer(user),
                             refresh='PT1H')
        response = HttpResponse(text, content_type='text/calendar; charset=utf-8')
        # Shown inline, never cached by proxies: the feed is personal.
        response['Content-Disposition'] = 'inline; filename="netbox-events.ics"'
        response['Cache-Control'] = 'private, no-cache'
        return response
