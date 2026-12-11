from datetime import timedelta
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from extras.models import JournalEntry

from .. import agenda, jobs, notifications
from ..choices import EventStatusChoices, NoticeChoices
from ..models import Event, EventType, ongoing_end
from .utils import commit, make_event, make_user


def url(name, *args):
    return reverse(f'plugins:netbox_calendar:{name}', args=args)


class OngoingEventTests(TestCase):
    """Events with no end yet: shown up to today, never "ended", resolved by hand."""

    def setUp(self):
        self.owner = make_user('owner', is_superuser=True)
        self.event_type = EventType.objects.get(slug='upgrade')
        self.event_type.allows_ongoing = True
        self.event_type.save()

    def make_ongoing(self, days_ago=3):
        event = make_event(owner=self.owner, hours_from_now=-24 * days_ago, ongoing=True)
        # As if last saved days ago: the stored end is stale.
        Event.objects.filter(pk=event.pk).update(end=event.start + timedelta(hours=1))
        return Event.objects.get(pk=event.pk)

    def test_done_or_cancelled_resolves_it(self):
        # Set Done through bulk edit or the API: resolved now, not left ongoing forever.
        event = self.make_ongoing()
        event.status = EventStatusChoices.DONE
        event.save()
        event.refresh_from_db()
        self.assertFalse(event.ongoing)
        self.assertLessEqual(event.end, timezone.now())

    def test_end_is_always_today(self):
        event = self.make_ongoing()
        self.assertEqual(event.end, ongoing_end(event.start))
        self.assertEqual(agenda.Entry(event.title, event.start, event.end, '', '').last_day, timezone.localdate())
        self.assertEqual(event.ongoing_days, 4)
        # Found by time filters although the stored end is days old.
        now = timezone.now()
        [entry] = agenda.event_entries(Event.objects.all(), now, now + timedelta(hours=1))
        self.assertTrue(entry.ongoing)

    def test_type_must_allow_it_and_it_cannot_repeat(self):
        other = EventType.objects.exclude(pk=self.event_type.pk).first()
        with self.assertRaises(ValidationError):
            make_event(event_type=other, ongoing=True)
        with self.assertRaises(ValidationError):
            make_event(ongoing=True, rrule='FREQ=DAILY')

    def test_kept_out_of_calendars(self):
        from ..sync import engine
        from ..models import CalendarConnection

        event = self.make_ongoing()
        connection = CalendarConnection(user=self.owner, scope=CalendarConnection.SCOPE_ALL)
        self.assertNotIn(event, engine.events_for(connection))

    def test_never_ended_by_the_job(self):
        event = self.make_ongoing()
        with mock.patch.object(notifications, 'notify') as notify:
            jobs.send_notices(now=timezone.now() + timedelta(hours=6))
        self.assertNotIn(NoticeChoices.ENDED, [call.args[1] for call in notify.call_args_list])
        event.refresh_from_db()
        self.assertTrue(event.ongoing)
        self.assertNotEqual(event.status, EventStatusChoices.DONE)

    def test_add_with_end_by_ongoing(self):
        self.client.force_login(self.owner)
        start = timezone.localtime() - timedelta(hours=5)
        response = self.client.post(url('event_add'), {
            'title': 'Core link down', 'event_type': self.event_type.pk, 'status': 'planned',
            'impact': 'outage', 'start': start.strftime('%Y-%m-%d %H:%M:%S'), 'end_by': 'ongoing',
            'repeat': 'daily',
        })
        self.assertEqual(response.status_code, 302)
        event = Event.objects.get(title='Core link down')
        self.assertTrue(event.ongoing)
        self.assertEqual(event.rrule, '')
        # Started already: in progress, not planned.
        self.assertEqual(event.status, EventStatusChoices.IN_PROGRESS)

    def test_resolve(self):
        event = self.make_ongoing()
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(url('event', event.pk)), url('event_resolve', event.pk))
        resolved = timezone.localtime().replace(second=0, microsecond=0) - timedelta(minutes=30)
        with mock.patch.object(notifications, 'notify') as notify:
            response = self.client.post(url('event_resolve', event.pk), {
                'resolved': resolved.strftime('%Y-%m-%d %H:%M:%S'), 'note': 'Replaced the optic',
            })
            commit()
        self.assertEqual(response.status_code, 302)
        event.refresh_from_db()
        self.assertFalse(event.ongoing)
        self.assertEqual(event.end, resolved)
        self.assertEqual(event.status, EventStatusChoices.DONE)
        self.assertTrue(JournalEntry.objects.filter(assigned_object_id=event.pk, comments__contains='optic').exists())
        # Told as an invite change (e-mailed), and no "Event ended" notice follows.
        self.assertIn('resolved', notify.call_args.kwargs['changes'])
        self.assertTrue(notify.call_args.kwargs['email'])
        with mock.patch.object(notifications, 'notify') as notify:
            jobs.send_notices(now=resolved + timedelta(minutes=31))
        self.assertNotIn(NoticeChoices.ENDED, [call.args[1] for call in notify.call_args_list])
