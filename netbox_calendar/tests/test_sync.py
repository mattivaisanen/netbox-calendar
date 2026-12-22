"""Calendar sync against fake services: no network."""
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.test import TestCase, override_settings
from django.utils import timezone

from ..models import CalendarConnection, Event, OccurrenceChange
from ..sync import engine, tokens
from ..sync.base import SyncError
from ..sync.caldav import CalDAVProvider
from ..sync.google import GoogleProvider
from ..sync.outlook import OutlookProvider, graph_recurrence
from .utils import make_event, make_user

# The real plugin config with sync turned on; other plugins keep theirs.
PLUGIN_CONFIG = {
    **settings.PLUGINS_CONFIG,
    'netbox_calendar': {
        **settings.PLUGINS_CONFIG.get('netbox_calendar', {}),
        'outlook_sync': True, 'outlook_client_id': 'client', 'outlook_client_secret': 'secret',
    },
}


class FakeGraph:
    """Enough of Graph for the sync: calendars, events, instances, tokens."""

    def __init__(self):
        self.calendars, self.events, self.calls, self.next_id = {}, {}, [], 0
        self.transaction_ids = []

    def _id(self):
        self.next_id += 1
        return f'id{self.next_id}'

    def __call__(self, method, url, **kwargs):
        path = url.split('/v1.0', 1)[-1]
        self.calls.append((method, path))
        body = kwargs.get('json') or {}
        if url.endswith('/token'):
            return 200, {'access_token': 'access', 'refresh_token': 'refresh', 'expires_in': 3600}, {}
        if path == '/me/calendars' and method == 'POST':
            calendar_id = self._id()
            self.calendars[calendar_id] = body
            return 201, {'id': calendar_id}, {}
        if path.startswith('/me/calendars/') and path.endswith('/events') and method == 'POST':
            event_id = self._id()
            self.events[event_id] = dict(body)
            self.transaction_ids.append(body.get('transactionId'))
            return 201, {'id': event_id}, {}
        if path.startswith('/me/calendars/'):
            calendar_id = path.split('/')[3]
            if calendar_id not in self.calendars:
                return 404, {}, {}
            if method == 'DELETE':
                del self.calendars[calendar_id]
            return 200, {'id': calendar_id}, {}
        if path.endswith('/instances'):
            # One instance per call, at the start asked for plus an hour.
            series_id = path.split('/')[3]
            start = kwargs['params']['startDateTime']
            from datetime import datetime
            original = datetime.fromisoformat(start) + timedelta(hours=1)
            instance_id = f'{series_id}-{original:%Y%m%d}'
            return 200, {'value': [{'id': instance_id, 'originalStart': original.isoformat()}]}, {}
        event_id = path.split('/')[3]
        if method == 'DELETE':
            self.events.pop(event_id, None)
            return 204, {}, {}
        if method == 'PATCH':
            self.events.setdefault(event_id, {}).update(body)
            return 200, {'id': event_id}, {}
        return 404, {}, {}


@override_settings(PLUGINS_CONFIG=PLUGIN_CONFIG, TIME_ZONE='Europe/Helsinki')
class OutlookSyncTests(TestCase):

    def setUp(self):
        self.user = make_user('owner', is_superuser=True)
        self.graph = FakeGraph()
        patcher = mock.patch.object(OutlookProvider, '_http', side_effect=self.graph)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.connection = CalendarConnection.objects.create(
            user=self.user, provider='outlook', refresh_token=tokens.encrypt('refresh'),
        )

    def test_recurrence(self):
        # The 2nd Tuesday of a month, 10:00 local time.
        local = timezone.localtime().replace(hour=10, minute=0, second=0, microsecond=0)
        while local.weekday() != 1 or not 8 <= local.day <= 14:
            local += timedelta(days=1)
        event = Event(start=local, end=local + timedelta(hours=1), rrule='FREQ=MONTHLY;BYDAY=2TU')
        self.assertEqual(graph_recurrence(event)['pattern'], {
            'type': 'relativeMonthly', 'interval': 1, 'daysOfWeek': ['tuesday'], 'index': 'second',
        })
        event.rrule = 'FREQ=HOURLY;INTERVAL=6'
        self.assertIsNone(graph_recurrence(event))

    def test_push_update_and_remove(self):
        event = make_event(self.user, title='Core upgrade')
        engine.sync_connection(self.connection)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.status, CalendarConnection.STATUS_ACTIVE)
        (remote,) = self.graph.events.values()
        self.assertEqual(remote['subject'], 'Core upgrade')

        # Unchanged: nothing sent.
        calls = len(self.graph.calls)
        engine.sync_connection(self.connection)
        self.assertEqual([c for c in self.graph.calls[calls:] if c[0] != 'GET'], [])

        # A new title is patched in place; cancelling removes it.
        # update(): no signals, so an approval plugin can't hold the edit back.
        Event.objects.filter(pk=event.pk).update(title='Core upgrade v2')
        engine.sync_connection(self.connection)
        self.assertEqual(list(self.graph.events.values())[0]['subject'], 'Core upgrade v2')
        Event.objects.filter(pk=event.pk).update(status='cancelled')
        engine.sync_connection(self.connection)
        self.assertEqual(self.graph.events, {})

    def test_moved_back_event_gets_a_new_transaction_id(self):
        event = make_event(self.user)
        start = event.start
        for moved in (start + timedelta(hours=2), start):
            engine.sync_connection(self.connection)
            Event.objects.filter(pk=event.pk).update(start=moved, end=moved + timedelta(hours=1))
        engine.sync_connection(self.connection)
        # Created three times (A, B, A again): never with an id used before.
        self.assertEqual(len(self.graph.transaction_ids), 3)
        self.assertEqual(len(set(self.graph.transaction_ids)), 3)

    def test_skipped_occurrence_is_deleted(self):
        event = make_event(self.user, rrule='FREQ=DAILY;COUNT=5')
        OccurrenceChange.objects.create(event=event, original_start=event.start + timedelta(days=2), reason='Holiday')
        engine.sync_connection(self.connection)
        deletes = [path for method, path in self.graph.calls if method == 'DELETE']
        self.assertEqual(len(deletes), 1)

    def test_expired_sign_in(self):
        make_event(self.user)
        with mock.patch.object(OutlookProvider, '_http', return_value=(400, {'error': 'invalid_grant'}, {})):
            engine.sync_connection(self.connection)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.status, CalendarConnection.STATUS_EXPIRED)

    def test_error_is_retried(self):
        event = make_event(self.user)
        with mock.patch.object(OutlookProvider, '_http', side_effect=SyncError('timeout')):
            engine.sync_all()
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.status, CalendarConnection.STATUS_ERROR)

        # Saving one event is sent, but doesn't hide the error: the rest is still unsent.
        engine.sync_events([event.pk])
        self.connection.refresh_from_db()
        self.assertEqual(len(self.graph.events), 1)
        self.assertEqual(self.connection.status, CalendarConnection.STATUS_ERROR)
        self.assertIn('timeout', self.connection.last_error)

        # The next hourly sync works again and clears it.
        self.assertEqual(engine.sync_all(), 1)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.status, CalendarConnection.STATUS_ACTIVE)
        self.assertEqual(self.connection.last_error, '')


GOOGLE_CONFIG = {
    **PLUGIN_CONFIG,
    'netbox_calendar': {**PLUGIN_CONFIG['netbox_calendar'], 'google_sync': True, 'caldav_sync': True,
                        'caldav_allowed_hosts': '.example.com',
                        'google_client_id': 'client', 'google_client_secret': 'secret'},
}


@override_settings(PLUGINS_CONFIG=GOOGLE_CONFIG, TIME_ZONE='Europe/Helsinki')
class GoogleAndCalDAVTests(TestCase):

    def setUp(self):
        self.user = make_user('owner', is_superuser=True)

    def test_google_series_with_skipped_and_moved(self):
        calls = []

        def fake(method, url, **kwargs):
            calls.append((method, url.split('/v3')[-1], kwargs.get('json')))
            if url.endswith('/token'):
                return 200, {'access_token': 'a', 'expires_in': 3600}, {}
            if method == 'POST' and url.endswith('/calendars'):
                return 200, {'id': 'cal1'}, {}
            return 200, {}, {}

        connection = CalendarConnection.objects.create(
            user=self.user, provider='google', refresh_token=tokens.encrypt('refresh'),
        )
        event = make_event(self.user, rrule='FREQ=DAILY;COUNT=5')
        OccurrenceChange.objects.create(event=event, original_start=event.start + timedelta(days=1), reason='Skip')
        OccurrenceChange.objects.create(
            event=event, original_start=event.start + timedelta(days=2), reason='Move',
            start=event.start + timedelta(days=2, hours=3), end=event.start + timedelta(days=2, hours=4),
        )
        with mock.patch.object(GoogleProvider, '_http', side_effect=fake):
            engine.sync_connection(connection)
        (create,) = [body for method, path, body in calls if method == 'POST' and path.endswith('/events')]
        self.assertEqual(create['recurrence'][0], 'RRULE:FREQ=DAILY;COUNT=5')
        self.assertTrue(create['recurrence'][1].startswith('EXDATE:'))
        (patch,) = [path for method, path, body in calls if method == 'PATCH']
        self.assertIn(f"{create['id']}_", patch)

    def test_caldav_connect_and_push(self):
        requests_made = []

        def fake(connection, method, url, body=None, headers=None, password=None):
            requests_made.append((method, url))
            if method == 'PROPFIND':
                return 207, (
                    '<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:response>'
                    '<d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype>'
                    '<c:calendar-home-set><d:href>/dav/calendars/owner/</d:href></c:calendar-home-set>'
                    '</d:prop></d:propstat></d:response></d:multistatus>'
                ), url
            return 201, '', url

        connection = CalendarConnection(user=self.user, provider='caldav')
        provider = CalDAVProvider()
        with mock.patch.object(CalDAVProvider, '_dav', side_effect=fake):
            provider.connect_password(connection, 'https://cloud.example.com/dav/', 'owner', 'app-password')
            connection.save()
            self.assertTrue(connection.calendar_id.startswith('https://cloud.example.com/dav/calendars/owner/netbox-'))
            make_event(self.user)
            with mock.patch.object(CalDAVProvider, '_propfind', return_value={'calendar': True}):
                engine.sync_connection(connection)
        put = [url for method, url in requests_made if method == 'PUT']
        self.assertEqual(len(put), 1)
        self.assertEqual(tokens.decrypt(connection.refresh_token), 'app-password')

        # Connecting again with a new app password keeps the calendar and what was pushed.
        calendar = connection.calendar_id
        with mock.patch.object(CalDAVProvider, '_dav', side_effect=fake):
            provider.connect_password(connection, 'https://cloud.example.com/dav/', 'owner', 'new-password')
        self.assertEqual(connection.calendar_id, calendar)
        self.assertEqual(connection.synced.count(), 1)
        self.assertEqual(len([m for m, _url in requests_made if m == 'MKCALENDAR']), 1)

    def test_caldav_endless_redirect_is_an_error(self):
        connection = CalendarConnection(user=self.user, provider='caldav', refresh_token=tokens.encrypt('secret'))
        answer = mock.Mock(status_code=302, headers={'Location': 'https://dav.example.com/again'})
        with mock.patch('netbox_calendar.sync.caldav.requests.request', return_value=answer), \
                self.assertRaises(SyncError):
            CalDAVProvider()._dav(connection, 'PUT', 'https://dav.example.com/event.ics')

    def test_caldav_only_allowed_servers(self):
        provider = CalDAVProvider()
        self.assertTrue(provider.allowed_url('https://cloud.example.com/dav/'))
        self.assertFalse(provider.allowed_url('http://cloud.example.com/dav/'))
        self.assertFalse(provider.allowed_url('https://intranet.local/dav/'))
        self.assertFalse(provider.allowed_url('https://example.com.attacker.test/'))
        # A redirect to another host is refused before anything is sent.
        connection = CalendarConnection(user=self.user, provider='caldav', account='owner')
        redirect = mock.Mock(status_code=302, headers={'Location': 'https://intranet.local/'})
        with mock.patch('requests.request', return_value=redirect) as sent:
            with self.assertRaises(SyncError):
                provider._dav(connection, 'PROPFIND', 'https://cloud.example.com/dav/', password='x')
        self.assertEqual(sent.call_count, 1)
