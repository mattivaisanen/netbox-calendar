from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from dcim.models import Location, Region, Site

from .. import ical
from ..filtersets import EventFilterSet
from ..lookup import affected_devices, events_at
from ..models import Event
from ..sync import base as sync_base
from .utils import grant, make_device, make_event, make_user


def url(name, *args):
    return reverse(f'plugins:netbox_calendar:{name}', args=args)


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

    def test_hidden_places(self):
        # A reader sees only the places they may view: in feeds, synced calendars and invites alike.
        self.event.regions.add(self.region)
        self.event.sites.add(self.site, self.other)
        reader = make_user('reader')
        # May view Site A only: not Site B, nor the region.
        permission = grant(reader, ['view'], Site)
        permission.constraints = {'slug': 'site-a'}
        permission.save()
        self.assertEqual(self.event.where_text(reader), 'Site: Site A')
        self.assertEqual(self.event.where_text(), 'Region: North, Site: Site A, Site: Site B')
        feed = ical.calendar([self.event], where=lambda event: event.where_text(reader))
        self.assertIn('LOCATION:Site: Site A\r\n', feed)
        token = sync_base.viewer.set(reader)
        try:
            self.assertEqual(sync_base.event_text(self.event)[0], 'Site: Site A')
        finally:
            sync_base.viewer.reset(token)

    def test_filled_from_objects(self):
        # Left empty, Where takes the places picked as objects; a Where the user set stays.
        self.client.force_login(make_user('admin', is_superuser=True))
        start = timezone.localtime() + timedelta(days=2)
        form = {
            'title': self.event.title, 'event_type': self.event.event_type.pk, 'status': 'planned',
            'impact': 'none', 'start': start.strftime('%Y-%m-%d %H:%M:%S'), 'repeat': '',
            'objects_shown': '1', 'include__dcim__site': [self.site.pk], 'include__dcim__location': [self.room.pk],
        }
        self.assertEqual(self.client.post(url('event_edit', self.event.pk), form).status_code, 302)
        self.assertEqual(list(self.event.sites.all()), [self.site])
        self.assertEqual(list(self.event.locations.all()), [self.room])

        self.client.post(url('event_edit', self.event.pk), {**form, 'sites': [self.other.pk]})
        self.assertEqual(list(self.event.sites.all()), [self.other])
        self.assertFalse(self.event.locations.exists())
