"""Pages don't get slower with every event."""
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from dcim.models import Device, Site

from ..models import Event, EventObject, EventType
from .utils import grant, make_device, make_event, make_user


class QueryCountTests(TestCase):
    def setUp(self):
        self.user = make_user('reader')
        for model in (Event, EventType, Device, Site):
            grant(self.user, ['view'], model)
        self.client.force_login(self.user)
        self.device = make_device('switch-1')
        self.add_events(2)

    def add_events(self, count):
        for _number in range(count):
            event = make_event()
            event.sites.add(self.device.site)
            EventObject.objects.create(event=event, object=self.device.site)

    def count(self, url):
        self.client.get(url)  # Fills NetBox's own caches.
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.client.get(url).status_code, 200)
        return len(queries)

    def test_same_count_with_more_events(self):
        urls = [
            self.device.get_absolute_url(),
            reverse('plugins:netbox_calendar:event_list'),
            reverse('plugins:netbox_calendar:timeline'),
            reverse('plugins-api:netbox_calendar-api:event-list'),
        ]
        before = [self.count(url) for url in urls]
        self.add_events(5)
        self.assertEqual([self.count(url) for url in urls], before)

    def test_event_type_list_counts_events(self):
        event_type = Event.objects.first().event_type
        response = self.client.get(reverse('plugins:netbox_calendar:eventtype_list'))
        self.assertContains(response, f'?event_type_id={event_type.pk}">2</a>')
