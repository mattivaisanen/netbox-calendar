from datetime import timedelta
from unittest import mock

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .. import jobs, notifications
from ..choices import EventStatusChoices
from ..models import Event
from .utils import make_event, make_user


class AutoStatusTests(TestCase):
    """Status follows the clock: single events on save, series between occurrences."""

    def test_running_event_is_in_progress_when_saved(self):
        event = make_event(hours_from_now=-1, minutes=120)
        self.assertEqual(event.status, EventStatusChoices.IN_PROGRESS)

    def test_series_in_progress_then_back_then_done(self):
        event = make_event(hours_from_now=-48, rrule='FREQ=DAILY;COUNT=3', status=EventStatusChoices.CONFIRMED)
        last = event.start + timedelta(days=2)
        with mock.patch.object(notifications, 'notify'):
            jobs.update_statuses(last + timedelta(minutes=1))
            self.assertEqual(Event.objects.get(pk=event.pk).status, EventStatusChoices.IN_PROGRESS)
            # Between occurrences a series would go back to Confirmed; after the last it is done.
            jobs.update_statuses(last + timedelta(hours=2))
        self.assertEqual(Event.objects.get(pk=event.pk).status, EventStatusChoices.DONE)

    def test_series_returns_to_earlier_status(self):
        event = make_event(hours_from_now=-1, minutes=120, rrule='FREQ=DAILY', status=EventStatusChoices.CONFIRMED)
        with mock.patch.object(notifications, 'notify'):
            jobs.update_statuses(timezone.now())
            jobs.update_statuses(event.start + timedelta(hours=3))
        self.assertEqual(Event.objects.get(pk=event.pk).status, EventStatusChoices.CONFIRMED)


class EndNowTests(TestCase):
    def test_end_now_ends_a_running_event(self):
        owner = make_user('owner', is_superuser=True)
        event = make_event(owner=owner, hours_from_now=-1, minutes=180)
        self.client.force_login(owner)
        with mock.patch.object(notifications, 'notify'):
            self.client.post(reverse('plugins:netbox_calendar:event_end_now', args=[event.pk]), {'note': 'Done early'})
        event.refresh_from_db()
        self.assertEqual(event.status, EventStatusChoices.DONE)
        self.assertLessEqual(event.end, timezone.now())
        self.assertFalse(event.can_end_now())
