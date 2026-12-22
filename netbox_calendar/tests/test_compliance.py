from datetime import timedelta
from unittest import mock

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from dcim.models import DeviceRole
from extras.models import Notification

from ..choices import ComplianceStatusChoices as Status
from ..compliance import check, run_checks
from ..models import ComplianceRule, ComplianceRuleObject, Event, EventObject, EventType
from .utils import make_device, make_event, make_user


class ComplianceRuleTests(TestCase):
    """Devices with role UPS must have an Upgrade every year."""

    def setUp(self):
        self.ups = DeviceRole.objects.create(name='UPS', slug='ups')
        self.done = self.device('ups-done')
        self.planned = self.device('ups-planned')
        self.due = self.device('ups-due')
        self.never = self.device('ups-never')
        make_device('router-1')  # Another role: not covered.

        self.owner = make_user('owner')
        self.rule = ComplianceRule.objects.create(name='UPS upgrades', warn_days=30)
        self.rule.event_types.set([EventType.objects.get(slug='upgrade')])
        self.rule.notify_users.set([self.owner])
        ComplianceRuleObject.objects.create(rule=self.rule, object=self.ups)

        # Done two months ago; never done but planned next week; done 350 days ago, nothing planned.
        self.upgrade(self.done, hours=-24 * 60)
        self.upgrade(self.planned, hours=24 * 7)
        self.upgrade(self.due, hours=-24 * 350)

    def device(self, name):
        obj = make_device(name)
        obj.role = self.ups
        obj.save()
        return obj

    def upgrade(self, device, hours):
        event = make_event(hours_from_now=hours)
        EventObject.objects.create(event=event, object=device)
        return event

    def test_statuses(self):
        found = {row.obj.name: row.status for row in check(self.rule)}
        self.assertEqual(found, {
            'ups-done': Status.OK, 'ups-planned': Status.PLANNED, 'ups-due': Status.DUE, 'ups-never': Status.MISSING,
        })

    def test_planned_in_time_is_compliant(self):
        self.upgrade(self.due, hours=24 * 5)
        row = next(row for row in check(self.rule) if row.obj == self.due)
        self.assertEqual(row.status, Status.OK)

    def test_event_awaiting_approval_does_not_count(self):
        pending = self.upgrade(self.due, hours=24 * 5)
        with mock.patch('netbox_calendar.integrations.all_awaiting_approval',
                        return_value=Event.objects.filter(pk=pending.pk).values('pk')):
            row = next(row for row in check(self.rule) if row.obj == self.due)
        self.assertEqual(row.status, Status.DUE)

    def test_notifies_once_per_change(self):
        self.assertEqual(run_checks(), 2)  # ups-due and ups-never
        self.assertEqual(Notification.objects.filter(user=self.owner).count(), 1)
        self.assertEqual(run_checks(), 0)  # Nothing got worse since.
        # Out of compliance a year after the last upgrade.
        self.assertEqual(run_checks(now=timezone.now() + timedelta(days=20)), 1)

    def test_rule_page(self):
        self.client.force_login(make_user('admin', is_superuser=True))
        response = self.client.get(reverse('plugins:netbox_calendar:compliancerule', args=[self.rule.pk]))
        self.assertContains(response, 'ups-never')
        self.assertNotContains(response, 'router-1')
