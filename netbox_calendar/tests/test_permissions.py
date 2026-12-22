"""What a user with few permissions sees, and may pick, through the API and the pages."""
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from dcim.models import Device
from users.models import Group

from ..models import ComplianceRule, ComplianceRuleObject, Event, EventTask, EventType
from .utils import grant, make_device, make_event, make_user


class LimitedUserTests(TestCase):
    """A user who may edit events, but not view devices, users or groups."""

    def setUp(self):
        self.user = make_user('limited')
        grant(self.user, ['view', 'change'], Event)
        grant(self.user, ['view', 'add', 'change'], EventTask)
        self.device = make_device('hidden-switch')
        self.device_type = ContentType.objects.get_for_model(Device)
        self.event = make_event(self.user, filter_object_type=self.device_type, filter_query='name=hidden-switch')
        self.task = EventTask.objects.create(event=self.event, position=1, title='Check it', object=self.device)
        self.api = APIClient()
        self.api.force_authenticate(self.user)
        self.client.force_login(self.user)

    def url(self, name, *args):
        return reverse(f'plugins-api:netbox_calendar-api:{name}', args=args)

    def test_task_object(self):
        response = self.api.get(self.url('eventtask-detail', self.task.pk))
        self.assertIsNone(response.data['object'])
        # A new task can't be about an object the user may not view; an existing one can still be edited.
        response = self.api.post(self.url('eventtask-list'), {
            'event': self.event.pk, 'position': 2, 'title': 'New', 'object_type': 'dcim.device',
            'object_id': self.device.pk,
        }, format='json')
        self.assertEqual(response.status_code, 400)
        response = self.api.patch(self.url('eventtask-detail', self.task.pk), {'title': 'Renamed'}, format='json')
        self.assertEqual(response.status_code, 200)

    def test_event_pages(self):
        response = self.client.get(self.event.get_absolute_url())
        self.assertContains(response, 'Check it')
        self.assertNotContains(response, self.device.get_absolute_url())
        self.assertEqual(response.context['filter_count'], 0)
        response = self.client.get(reverse('plugins:netbox_calendar:event_edit', args=[self.event.pk]))
        self.assertNotContains(response, self.device.get_absolute_url())

    def test_rule_objects(self):
        rule = ComplianceRule.objects.create(name='Secret rule')
        link = ComplianceRuleObject.objects.create(rule=rule, object=self.device)
        grant(self.user, ['view'], ComplianceRuleObject)
        self.assertEqual(self.api.get(self.url('complianceruleobject-list')).data['count'], 0)
        grant(self.user, ['view'], ComplianceRule)
        # A fresh copy: permissions are remembered on the user.
        self.api.force_authenticate(type(self.user).objects.get(pk=self.user.pk))
        response = self.api.get(self.url('complianceruleobject-detail', link.pk))
        self.assertEqual((response.data['object'], response.data['object_repr'], response.data['display']),
                         (None, None, None))

    def test_notify_group(self):
        grant(self.user, ['view', 'change'], EventType)
        group = Group.objects.create(name='Night shift')
        event_type = EventType.objects.first()
        url = self.url('eventtype-detail', event_type.pk)
        self.assertEqual(self.api.patch(url, {'notify_group': group.pk}, format='json').status_code, 400)
        # Saving the page's form keeps the group the user can't see.
        EventType.objects.filter(pk=event_type.pk).update(notify_group=group)
        response = self.client.post(reverse('plugins:netbox_calendar:eventtype_edit', args=[event_type.pk]), {
            'name': 'Renamed', 'slug': event_type.slug, 'color': event_type.color,
            'default_duration': event_type.default_duration,
        })
        self.assertEqual(response.status_code, 302)
        event_type.refresh_from_db()
        self.assertEqual((event_type.name, event_type.notify_group), ('Renamed', group))
