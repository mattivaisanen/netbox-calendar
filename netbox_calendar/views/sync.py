"""Connecting an outside calendar, and the Calendar Sync page (sync/)."""
import base64
import hashlib
import secrets

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db.models import Count
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.generic import View

from utilities.views import ConditionalLoginRequiredMixin

from .. import ical, plugin_settings
from ..models import CalendarConnection

#: Where the sign-in state waits in the session between connect and callback.
_SESSION_KEY = 'netbox_calendar_sync'


def sync_redirect_uri(request, provider):
    """The callback address registered with the provider (the Entra app's redirect URI)."""
    path = reverse('plugins:netbox_calendar:sync_callback', args=[provider.name])
    if plugin_settings.get_setting('netbox_url'):
        return ical.absolute_url(path)
    return request.build_absolute_uri(path)


def sync_cards(request):
    """One entry per enabled provider for the Calendar Feed page, with the user's connection."""
    from .. import sync

    connections = {
        row.provider: row for row in CalendarConnection.objects.filter(user=request.user)
    }
    return [
        {'provider': provider, 'ready': provider.is_ready(), 'connection': connections.get(provider.name)}
        for provider in sync.enabled_providers()
    ]


def _provider_or_404(name):
    from .. import sync

    provider = sync.get_provider(name)
    if provider is None or not provider.is_enabled():
        raise Http404
    return provider


def _back(request, default='plugins:netbox_calendar:my_feed'):
    """The page to return to: a local `return_url`, else `default`."""
    url = request.POST.get('return_url') or request.GET.get('return_url') or ''
    if url and url_has_allowed_host_and_scheme(url, allowed_hosts={request.get_host()}):
        return redirect(url)
    return redirect(default)


class SyncConnectView(ConditionalLoginRequiredMixin, View):
    """
    Connecting a calendar. GET (OAuth providers): send the browser to the
    provider's sign-in, with a one-time state and a PKCE challenge. POST
    (CalDAV): check the server, user name and password.
    """

    def get(self, request, provider):
        if not request.user.is_authenticated:
            return redirect(f"{reverse('login')}?next={request.path}")
        provider = _provider_or_404(provider)
        if not provider.is_ready() or not provider.uses_oauth:
            messages.error(request, _('{provider} sync is not set up yet. Contact your administrator.').format(
                provider=provider.label,
            ))
            return redirect('plugins:netbox_calendar:my_feed')
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
        request.session[_SESSION_KEY] = {'provider': provider.name, 'state': state, 'verifier': verifier}
        return redirect(provider.authorize_url(
            sync_redirect_uri(request, provider), state, challenge, login_hint=request.user.email or '',
        ))


    def post(self, request, provider):
        """Providers that take a server, user name and password (CalDAV): check them and connect."""
        from ..sync import engine
        from .sync.base import SyncError

        if not request.user.is_authenticated:
            raise PermissionDenied
        provider = _provider_or_404(provider)
        if provider.uses_oauth or not provider.is_ready():
            raise Http404
        connection = CalendarConnection.objects.filter(user=request.user, provider=provider.name).first() or \
            CalendarConnection(user=request.user, provider=provider.name)
        try:
            provider.connect_password(
                connection, request.POST.get('server', ''), request.POST.get('username', '').strip(),
                request.POST.get('password', ''),
            )
        except SyncError as error:
            messages.error(request, _('Could not connect {provider}: {reason}').format(
                provider=provider.label, reason=error,
            ))
            return redirect('plugins:netbox_calendar:my_feed')
        connection.status = CalendarConnection.STATUS_ACTIVE
        connection.last_error = ''
        connection.save()
        engine.enqueue('sync_one', connection.pk)
        messages.success(request, _(
            '{provider} is connected. Your events will appear there in a few minutes.'
        ).format(provider=provider.label))
        return redirect('plugins:netbox_calendar:my_feed')


class SyncCallbackView(ConditionalLoginRequiredMixin, View):
    """Where the provider sends the browser back after sign-in: store the tokens and start the first sync."""

    def get(self, request, provider):
        from ..sync import engine
        from .sync.base import SyncError

        if not request.user.is_authenticated:
            return redirect(f"{reverse('login')}?next={request.path}")
        provider = _provider_or_404(provider)
        if not provider.uses_oauth:
            raise Http404
        waiting = request.session.pop(_SESSION_KEY, None) or {}
        back = redirect('plugins:netbox_calendar:my_feed')
        if request.GET.get('error'):
            # Declined, or the organization doesn't allow the app yet.
            messages.error(request, _('Could not connect {provider}: {reason}').format(
                provider=provider.label,
                reason=request.GET.get('error_description') or request.GET.get('error'),
            ))
            return back
        state = request.GET.get('state', '')
        if waiting.get('provider') != provider.name or not state or \
                not secrets.compare_digest(waiting.get('state', ''), state):
            messages.error(request, _('NetBox could not verify that this sign-in started in this browser. '
                                      'Connect again.'))
            return back
        connection = CalendarConnection.objects.filter(user=request.user, provider=provider.name).first() or \
            CalendarConnection(user=request.user, provider=provider.name)
        try:
            provider.finish(connection, request.GET.get('code', ''), sync_redirect_uri(request, provider),
                            waiting['verifier'])
        except SyncError as error:
            messages.error(request, _('Could not connect {provider}: {reason}').format(
                provider=provider.label, reason=error,
            ))
            return back
        connection.status = CalendarConnection.STATUS_ACTIVE
        connection.last_error = ''
        connection.save()
        engine.enqueue('sync_one', connection.pk)
        messages.success(request, _(
            '{provider} is connected. Your events will appear there in a few minutes.'
        ).format(provider=provider.label))
        return back


class SyncConnectionView(ConditionalLoginRequiredMixin, View):
    """
    Buttons on a connection: Sync now, which events, Disconnect. Users act
    on their own connections; superusers on anyone's (the admin page).
    """

    def post(self, request, pk):
        from ..sync import engine

        if not request.user.is_authenticated:
            raise PermissionDenied
        connection = get_object_or_404(CalendarConnection, pk=pk)
        if connection.user_id != request.user.pk and not request.user.is_superuser:
            raise PermissionDenied
        action = request.POST.get('action')
        if action == 'disconnect':
            remove = request.POST.get('remove_calendar') == 'on'
            label = connection.provider_label
            engine.disconnect(connection, remove_calendar=remove)
            messages.success(request, _('{provider} is disconnected.').format(provider=label))
        elif action == 'scope' and request.POST.get('scope') in dict(CalendarConnection.SCOPE_CHOICES):
            connection.scope = request.POST['scope']
            connection.save(update_fields=('scope',))
            engine.enqueue('sync_one', connection.pk)
            messages.success(request, _('Your changes were saved. The calendar is being updated.'))
        elif action == 'sync':
            if connection.status != CalendarConnection.STATUS_EXPIRED:
                connection.status = CalendarConnection.STATUS_ACTIVE
                connection.save(update_fields=('status',))
            engine.enqueue('sync_one', connection.pk)
            messages.success(request, _('The sync started in the background.'))
        return _back(request)


class SyncAdminView(ConditionalLoginRequiredMixin, View):
    """Calendar -> Calendar Sync, superusers only: setup state and every connected user."""

    def get(self, request):
        from .. import sync

        if not request.user.is_authenticated:
            return redirect(f"{reverse('login')}?next={request.path}")
        if not request.user.is_superuser:
            raise PermissionDenied(_('Only superusers can view calendar connections.'))
        providers = [
            {
                'provider': provider,
                'enabled': provider.is_enabled(),
                'missing': provider.missing_settings(),
                'redirect_uri': sync_redirect_uri(request, provider) if provider.uses_oauth else '',
            }
            for provider in sync.PROVIDERS.values()
        ]
        connections = CalendarConnection.objects.select_related('user').annotate(
            synced_count=Count('synced'),
        )
        return render(request, 'netbox_calendar/sync_admin.html', {
            'providers': providers, 'connections': connections,
        })
