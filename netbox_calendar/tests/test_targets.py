from unittest import mock

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from dcim.models import Cable, DeviceRole, FrontPort, Interface, Location, Platform, PortMapping, RearPort
from ipam.models import VLAN
from virtualization.models import VirtualMachine

from ..lookup import affected_devices, affected_interfaces, affected_vms, concerns, describe, events_for_object
from ..models import Event, EventObject
from .utils import make_device, make_event, make_user


class TargetRuleTests(TestCase):
    """Kinds AND together, objects of one kind OR together, exclusions take out, picked devices add."""

    def setUp(self):
        self.access = DeviceRole.objects.create(name='Access', slug='access')
        self.core = DeviceRole.objects.create(name='Core', slug='core')
        site = make_device('spare').site
        self.here = Location.objects.create(name='Here', slug='here', site=site)
        self.lab = Location.objects.create(name='Lab', slug='lab', site=site, parent=self.here)
        self.elsewhere = Location.objects.create(name='Elsewhere', slug='elsewhere', site=site)

        def device(name, role, location):
            obj = make_device(name)
            obj.role, obj.location = role, location
            obj.save()
            return obj

        self.acc_here = device('acc-here', self.access, self.here)
        self.acc_lab = device('acc-lab', self.access, self.lab)
        self.acc_away = device('acc-away', self.access, self.elsewhere)
        self.core_here = device('core-here', self.core, self.here)
        self.router_here = device('router-here', DeviceRole.objects.get(slug='router'), self.here)
        self.event = make_event()

    def link(self, obj, exclude=False):
        EventObject.objects.create(event=self.event, object=obj, exclude=exclude)

    def assertAffected(self, *devices):
        self.assertEqual(set(affected_devices(self.event)), set(devices))
        # The per-object answer agrees with the list.
        for obj in (self.acc_here, self.acc_lab, self.acc_away, self.core_here, self.router_here):
            with self.subTest(device=obj.name):
                self.assertEqual(concerns(self.event, obj), obj in devices)

    def test_kinds_and_values_or(self):
        self.link(self.access)
        self.link(self.core)
        self.link(self.here)
        # Access or core devices, in Here (and its child location Lab).
        self.assertAffected(self.acc_here, self.acc_lab, self.core_here)
        self.assertIn('Access or Core', describe(self.event))
        # A reader without view permission on roles and locations sees them only counted.
        self.assertEqual(describe(self.event, user=make_user('reader')), '3 other objects')

    def test_exclusion(self):
        self.link(self.access)
        self.link(self.lab, exclude=True)
        self.assertAffected(self.acc_here, self.acc_away)

    def test_deleted_criterion_matches_nothing(self):
        # Access devices in a location that is deleted later: none, not every access device.
        empty = Location.objects.create(name='Empty', slug='empty', site=self.here.site)
        self.link(self.access)
        self.link(empty)
        self.link(self.router_here)  # Picked by hand: still in.
        empty.delete()
        self.assertAffected(self.router_here)

    def test_object_filter_lists_what_the_card_shows(self):
        # Access devices in Here: acc-here is concerned by the rule, not by a direct link.
        from ..filtersets import EventFilterSet

        self.link(self.access)
        self.link(self.here)
        found = lambda obj: set(EventFilterSet(  # noqa: E731
            {'object_type': 'dcim.device', 'object_id': obj.pk}, Event.objects.all(),
        ).qs)
        self.assertEqual(found(self.acc_here), {self.event})
        self.assertEqual(found(self.acc_away), set())

    def test_picked_devices_add_but_exclusions_win(self):
        self.link(self.access)
        self.link(self.here)
        self.link(self.router_here)  # Picked by hand: in, though not an access device.
        self.link(self.acc_away)  # In, though not in Here.
        self.link(self.lab, exclude=True)
        self.assertAffected(self.acc_here, self.router_here, self.acc_away)

    def test_vlan_narrows_devices(self):
        vlan = VLAN.objects.create(vid=30, name='Servers')
        # NetBox drops VLANs from an interface without an 802.1Q mode.
        Interface.objects.create(
            device=self.acc_here, name='eth0', type='1000base-t', mode='access', untagged_vlan=vlan,
        )
        trunk = Interface.objects.create(device=self.acc_lab, name='eth0', type='1000base-t', mode='tagged')
        trunk.tagged_vlans.add(vlan)
        self.link(self.access)
        self.link(vlan)
        # Access devices with an interface in the VLAN, untagged or tagged.
        self.assertAffected(self.acc_here, self.acc_lab)

    def test_events_on_object_pages(self):
        self.link(self.access)
        self.link(self.here)
        events = Event.objects.all()
        self.assertIn(self.event, events_for_object(self.acc_here, events))
        self.assertNotIn(self.event, events_for_object(self.acc_away, events))
        self.assertNotIn(self.event, events_for_object(self.core_here, events))
        # The location and the role pages list it too.
        self.assertIn(self.event, events_for_object(self.here, events))
        self.assertIn(self.event, events_for_object(self.access, events))

    def test_picked_component_takes_in_its_device(self):
        port = Interface.objects.create(device=self.acc_here, name='Gi0/1', type='1000base-t')
        self.link(port)
        self.assertAffected(self.acc_here)
        self.assertIn(self.event, events_for_object(self.acc_here, Event.objects.all()))
        # Without the roll-up the interface is just itself.
        with mock.patch('netbox_calendar.lookup.get_setting', return_value=False):
            self.assertAffected()

    def test_picked_cable_takes_in_the_devices_at_its_path_ends(self):
        def interface(device):
            return Interface.objects.create(device=device, name='eth9', type='1000base-t')

        def panel(name):
            # A one-port patch panel: front port 1 passes through to rear port 1.
            device = make_device(name)
            rear = RearPort.objects.create(device=device, name='R1', type='lc', positions=1)
            front = FrontPort.objects.create(device=device, name='F1', type='lc', positions=1)
            PortMapping.objects.create(
                device=device, front_port=front, rear_port=rear, front_port_position=1, rear_port_position=1,
            )
            return device, front, rear

        def cable(a, b):
            obj = Cable(a_terminations=[a], b_terminations=[b])
            obj.save()
            return obj

        # acc-here -> panel-x front, panel-x rear -> panel-y rear, panel-y front -> core-here.
        panel_x, x_front, x_rear = panel('panel-x')
        panel_y, y_front, y_rear = panel('panel-y')
        trunk = cable(x_rear, y_rear)
        cable(interface(self.acc_here), x_front)
        far = cable(y_front, interface(self.core_here))

        # The trunk between the panels takes in the far ends, not the panels it passes through.
        self.link(trunk)
        self.assertAffected(self.acc_here, self.core_here)
        self.assertFalse(concerns(self.event, panel_y))
        self.assertIn(self.event, events_for_object(self.core_here, Event.objects.all()))
        self.assertNotIn(self.event, events_for_object(self.acc_away, Event.objects.all()))
        ends = {(obj.device, obj.event_cable) for obj in affected_interfaces(self.event)}
        self.assertEqual(ends, {(self.acc_here, trunk.pk), (self.core_here, trunk.pk)})

        # The Affected Interfaces card: one row per interface, with trace buttons.
        self.client.force_login(make_user('admin', is_superuser=True))
        page = self.client.get(reverse('plugins:netbox_calendar:event', args=[self.event.pk]))
        self.assertEqual(page.context['interfaces_total'], 2)
        table = self.client.get(
            reverse('plugins:netbox_calendar:event_interfaces', args=[self.event.pk]),
            {'embedded': 'True', 'q': 'core'}, HTTP_HX_REQUEST='true',
        )
        self.assertEqual([row.record.device for row in table.context['table'].rows], [self.core_here])
        self.assertContains(table, reverse('dcim:interface_trace', args=[far.b_terminations[0].pk]))
        # Interface descriptions show under the card and are filtered on.
        Interface.objects.filter(device=self.core_here).update(description='Uplink east')
        table = self.client.get(
            reverse('plugins:netbox_calendar:event_interfaces', args=[self.event.pk]),
            {'embedded': 'True', 'q': 'uplink'}, HTTP_HX_REQUEST='true',
        )
        self.assertContains(table, 'Uplink east')
        # Each interface shows its peer at the far end of the trace.
        self.assertContains(table, '>acc-here</a>')

        # The picker finds an unlabelled cable by its number or by a device on its ends.
        cables = reverse('plugins-api:netbox_calendar-api:cable-list')
        for text in (f'#{trunk.pk}', str(trunk.pk), 'panel-x'):
            with self.subTest(q=text):
                found = self.client.get(cables, {'q': text, 'brief': 'true'}).json()['results']
                self.assertIn(trunk.pk, [row['id'] for row in found])
        self.assertEqual(self.client.get(cables, {'q': 'no-such-cable'}).json()['count'], 0)

        # Re-cabled: the old far end drops out, the new one comes in.
        far.delete()
        # Meanwhile the trace from acc-here stops at the panel: its peer is Incomplete.
        table = self.client.get(
            reverse('plugins:netbox_calendar:event_interfaces', args=[self.event.pk]),
            {'embedded': 'True'}, HTTP_HX_REQUEST='true',
        )
        self.assertContains(table, 'Incomplete')
        cable(y_front, interface(self.acc_away))
        self.assertAffected(self.acc_here, self.acc_away)
        self.assertIn(self.event, events_for_object(self.acc_away, Event.objects.all()))

        # An excluded device stays out; without the roll-up the cable is just itself.
        self.link(self.acc_here, exclude=True)
        self.assertAffected(self.acc_away)
        self.assertEqual([obj.device for obj in affected_interfaces(self.event)], [self.acc_away])
        with mock.patch('netbox_calendar.lookup.get_setting', return_value=False):
            self.assertAffected()

    def test_cable_on_no_path_takes_in_its_own_ends(self):
        # Two panels with nothing patched in: no traced path, so the cable's own ends count.
        rears = [
            RearPort.objects.create(device=device, name='R1', type='lc', positions=1)
            for device in (self.acc_here, self.core_here)
        ]
        trunk = Cable(a_terminations=[rears[0]], b_terminations=[rears[1]])
        trunk.save()
        self.link(trunk)
        self.assertAffected(self.acc_here, self.core_here)
        self.assertFalse(affected_interfaces(self.event).exists())

    def test_links_to_objects_the_reader_may_not_view_have_no_name(self):
        from ..views import target_groups

        self.link(self.acc_here)
        reader = make_user('reader')
        [group] = target_groups(self.event, reader)
        self.assertTrue(group['links'][0].hidden)
        admin = make_user('admin', is_superuser=True)
        self.assertFalse(target_groups(self.event, admin)[0]['links'][0].hidden)

    def test_events_list_scope_column_hides_names(self):
        from ..tables import EventTable

        self.link(self.acc_here)
        reader, admin = make_user('reader'), make_user('admin2', is_superuser=True)
        for user, expected in ((reader, ''), (admin, 'acc-here')):
            table = EventTable(Event.objects.prefetch_related('links'))
            table.request = mock.Mock(user=user)
            self.assertEqual(table.value_objects(None, self.event), expected)

    def test_conflicts_warn_both_ways(self):
        from ..views import conflicts

        admin = make_user('admin', is_superuser=True)
        self.link(self.here)  # Event A names the location only.
        other = make_event(hours_from_now=24)
        EventObject.objects.create(event=other, object=self.acc_here)  # Event B names a device in it.
        self.assertEqual([found for found, _occurrence in conflicts(self.event, admin)], [other])
        self.assertEqual([found for found, _occurrence in conflicts(other, admin)], [self.event])


class VMTargetTests(TestCase):
    """VMs meet criteria like devices do; a kind VMs can't have (a location) matches none."""

    def test_vms_follow_the_rule(self):
        site = make_device().site
        role = DeviceRole.objects.create(name='Server', slug='server', vm_role=True)
        platform = Platform.objects.create(name='Windows Server', slug='windows-server')
        vm = VirtualMachine.objects.create(name='vm-1', site=site, role=role, platform=platform)
        event = make_event()
        EventObject.objects.create(event=event, object=platform)
        self.assertEqual(list(affected_vms(event)), [vm])
        self.assertTrue(concerns(event, vm))

        EventObject.objects.create(event=event, object=role)
        self.assertEqual(list(affected_vms(event)), [vm])
        EventObject.objects.create(event=event, object=Location.objects.create(name='Hall', slug='hall', site=site))
        self.assertEqual(list(affected_vms(event)), [])
        self.assertFalse(concerns(event, vm))


class TargetFormTests(TestCase):
    def setUp(self):
        self.admin = make_user('admin', is_superuser=True)
        self.client.force_login(self.admin)
        self.device = make_device()
        self.event = make_event(owner=self.admin)
        self.event.links.create(object=self.device)
        self.edit_url = reverse('plugins:netbox_calendar:event_edit', args=[self.event.pk])

    def test_rows_show_what_is_linked(self):
        # Opening shows one row per kind in use.
        form = self.client.get(self.edit_url).context['form']
        rows = [(row['label'], row['exclude']) for row in form.target_rows]
        self.assertEqual(rows, [('dcim.device', False)])

        # A row switched to Exclude keeps its objects; a type Exclude doesn't offer starts the row over.
        row_url = reverse('plugins:netbox_calendar:event_target_row')
        response = self.client.get(row_url, {
            'target_mode': 'exclude', 'target_type': 'dcim.device', 'include__dcim__device': self.device.pk,
        })
        self.assertEqual(response.context['picker'].name, 'exclude__dcim__device')
        self.assertEqual(response.context['picker'].initial, [str(self.device.pk)])
        response = self.client.get(row_url, {'target_mode': 'exclude', 'target_type': 'circuits.circuit'})
        self.assertEqual(response.context['label'], '')

    def test_save_switches_and_removes_links(self):
        location = Location.objects.create(name='Hall', slug='hall', site=self.device.site)
        response = self.client.post(self.edit_url, {
            'title': self.event.title, 'event_type': self.event.event_type.pk, 'status': 'planned',
            'impact': 'none', 'start': timezone.localtime(self.event.start).strftime('%Y-%m-%d %H:%M:%S'), 'repeat': '',
            'objects_shown': '1', 'include__dcim__devicerole': [self.device.role.pk],
            'exclude__dcim__location': [location.pk],
        })
        self.assertEqual(response.status_code, 302)
        links = {(link.object, link.exclude) for link in self.event.links.all()}
        self.assertEqual(links, {(self.device.role, False), (location, True)})

    def test_preview_counts_what_the_pickers_cover(self):
        excluded = make_device('edge-2')
        response = self.client.get(reverse('plugins:netbox_calendar:event_targets_preview'), {
            'include__dcim__devicerole': [self.device.role.pk], 'exclude__dcim__device': [excluded.pk],
        })
        self.assertEqual(response.context['device_count'], 1)
        self.assertEqual(list(response.context['devices']), [self.device])
        self.assertEqual(response.context['excluded'], [f'Device <strong>{excluded.name}</strong>'])

    def test_preview_counts_deleted_criteria_of_the_edited_event(self):
        # The event keeps a link to a deleted location, so its role criterion matches nothing.
        gone = Location.objects.create(name='Gone', slug='gone', site=self.device.site)
        EventObject.objects.create(event=self.event, object=gone)
        gone.delete()
        rows = {'include__dcim__devicerole': [self.device.role.pk]}
        url = reverse('plugins:netbox_calendar:event_targets_preview')
        self.assertEqual(self.client.get(url, rows).context['device_count'], 1)
        self.assertEqual(self.client.get(url, {**rows, 'event': self.event.pk}).context['device_count'], 0)

    def test_preview_reads_the_deleted_links_of_the_right_kind(self):
        # A compliance rule with the event's pk: its own links count, not the event's.
        from ..models import ComplianceRule, ComplianceRuleObject

        gone = Location.objects.create(name='Gone', slug='gone', site=self.device.site)
        EventObject.objects.create(event=self.event, object=gone)
        gone.delete()
        rule = ComplianceRule.objects.create(pk=self.event.pk, name='Roles')
        ComplianceRuleObject.objects.create(rule=rule, object=self.device.role)
        rows = {'include__dcim__devicerole': [self.device.role.pk], 'rule': rule.pk}
        url = reverse('plugins:netbox_calendar:event_targets_preview')
        self.assertEqual(self.client.get(url, rows).context['device_count'], 1)
        page = self.client.get(reverse('plugins:netbox_calendar:compliancerule_edit', args=[rule.pk]))
        self.assertContains(page, f'?rule={rule.pk}')
