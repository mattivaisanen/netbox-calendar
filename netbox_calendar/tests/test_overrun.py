from datetime import timedelta
from unittest import mock

from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from .. import jobs, notifications
from ..choices import EventStatusChoices
from ..models import Event, EventTask, TaskCompletion, ended_ids
from ..overrun import overrun, overruns
from ..widgets import UpcomingEventsWidget
from .utils import make_event, make_user


def url(name, *args):
    return reverse(f'plugins:netbox_calendar:{name}', args=args)


class OverrunTests(TestCase):
    """An event whose end passed with tasks open is overrun, and stays in progress until they are done."""

    def setUp(self):
        self.admin = make_user('admin', is_superuser=True)
        self.client.force_login(self.admin)
        self.event = make_event(owner=self.admin, hours_from_now=-3, status=EventStatusChoices.IN_PROGRESS)
        self.first = EventTask.objects.create(event=self.event, title='Back up the configuration', position=0)
        self.second = EventTask.objects.create(event=self.event, title='Check the routing table', position=1)
        TaskCompletion.objects.create(task=self.first, done_by=self.admin, done_at=timezone.now())

    def test_overrun_event_stays_in_progress_and_listed(self):
        found = overrun(self.event)
        self.assertEqual((found.open, found.total), (1, 2))
        with mock.patch.object(notifications, 'notify'):
            jobs.update_statuses(timezone.now())
        self.assertEqual(Event.objects.get(pk=self.event.pk).status, EventStatusChoices.IN_PROGRESS)
        # Not hidden among past events; shown with its badge in the list, the filter and the widget.
        self.assertNotIn(self.event.pk, ended_ids(Event.objects.all()))
        self.assertContains(self.client.get(url('event_list')), 'Overrun')
        self.assertContains(self.client.get(url('event_list') + '?overrun=true'), self.event.title)
        request = RequestFactory().get('/')
        request.user = self.admin
        self.assertIn('Overrun', UpcomingEventsWidget(config={'days': 3}).render(request))

    def test_last_task_done_ends_the_event(self):
        response = self.client.post(
            url('event_task_done', self.event.pk, self.second.pk), {'action': 'done'}, HTTP_HX_REQUEST='true',
        )
        self.assertEqual(response['HX-Refresh'], 'true')
        self.assertIsNone(overrun(self.event))
        self.assertEqual(Event.objects.get(pk=self.event.pk).status, EventStatusChoices.DONE)

    def test_series_counts_its_last_ended_occurrence(self):
        series = make_event(owner=self.admin, hours_from_now=-50, rrule='FREQ=DAILY')
        task = EventTask.objects.create(event=series, title='Read the logs')
        found = overruns(Event.objects.filter(pk=series.pk))[series.pk]
        # Yesterday's occurrence, not the first one.
        self.assertEqual(found.occurrence.start, series.start + timedelta(days=2))
        page = self.client.get(series.get_absolute_url())
        self.assertContains(page, 'Overrun')
        TaskCompletion.objects.create(
            task=task, occurrence=found.occurrence.original_start, done_by=self.admin, done_at=timezone.now(),
        )
        self.assertIsNone(overrun(series))
