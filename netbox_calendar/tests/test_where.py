from django.test import TestCase

from dcim.models import Location, Region, Site

from ..filtersets import EventFilterSet
from ..lookup import affected_devices, events_at
from ..models import Event
from .utils import make_device, make_event


class WhereTests(TestCase):
    """A place says where an event happens, and adds no devices to it."""

    def setUp(self):
        self.region = Region.objects.create(name='North', slug='north')
        self.site = Site.objects.create(name='Site A', slug='site-a', region=self.region)
        self.other = Site.objects.create(name='Site B', slug='site-b')
        self.room = Location.objects.create(name='Room', slug='room', site=self.site)
        make_device('dev-1')  # At Site A.
        self.event = make_event()

    def test_no_devices(self):
        self.event.sites.add(self.site)
        self.assertFalse(affected_devices(self.event).exists())

    def test_around_and_inside(self):
        # An event at the region happens at its sites and their locations.
        self.event.regions.add(self.region)
        everything = Event.objects.all()
        for place in (self.region, self.site, self.room):
            with self.subTest(place=str(place)):
                self.assertIn(self.event, events_at(place, everything))
        self.assertNotIn(self.event, events_at(self.other, everything))
        # An event in a location shows on its site and region, and in the list filter.
        self.event.regions.clear()
        self.event.locations.add(self.room)
        self.assertIn(self.event, events_at(self.region, everything))
        self.assertIn(self.event, EventFilterSet({'site_id': [self.site.pk]}, everything).qs)
        self.assertNotIn(self.event, EventFilterSet({'site_id': [self.other.pk]}, everything).qs)
