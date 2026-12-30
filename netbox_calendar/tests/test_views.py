from datetime import timedelta
from urllib.parse import quote

from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from core.models import ObjectChange
from extras.models import JournalEntry

from .. import agenda, plugin_settings, recurrence
from ..forms import when_text
from ..models import ComplianceRule, Event, EventPerson, EventRole, EventType, FeedToken, OccurrenceChange
from ..widgets import UpcomingEventsWidget
from .utils import grant, make_device, make_event, make_user


def url(name, *args):
    return reverse(f'plugins:netbox_calendar:{name}', args=args)


class PageTests(TestCase):
    def setUp(self):
        self.admin = make_user('admin', is_superuser=True)
        self.client.force_login(self.admin)
        self.device = make_device()
        self.event = make_event(owner=self.admin, hours_from_now=2, rrule='FREQ=WEEKLY')
        self.event.links.create(object=self.device)

    def test_pages_load(self):
        pages = [
            url('month'), url('month') + '?year=2026&month=2',
            url('month') + '?year=9999&month=12', url('month') + '?year=1&month=1',
            url('timeline'), url('timeline') + '?past=true',
            url('my_feed'), url('settings'),
            url('event_list'), url('event', self.event.pk), url('event_add'), url('event_edit', self.event.pk),
            url('event_link', self.event.pk), url('event_person_add', self.event.pk),
            url('eventtype_list'), url('eventrole_list'),
            reverse('dcim:device', args=[self.device.pk]),
        ]
        for page in pages:
            with self.subTest(page=page):
                self.assertEqual(self.client.get(page).status_code, 200)

    def test_events_list_switches_views(self):
        # The list is the main page: it links to the month view and the
        # timeline with its filters, and old addresses redirect.
        page = self.client.get(url('event_list') + '?status=planned&page=2')
        self.assertContains(page, f'href="{url("month")}?status=planned"')
        self.assertContains(page, f'href="{url("timeline")}?status=planned"')
        self.assertNotContains(self.client.get(reverse('dcim:device_list')), 'nbcal-schedule-selected')
        self.assertRedirects(self.client.get('/plugins/calendar/'), url('event_list'))
        self.assertRedirects(
            self.client.get('/plugins/calendar/month/?year=2026&month=2'), url('month') + '?year=2026&month=2',
        )

    def test_lists_have_no_dead_buttons(self):
        for name in ('event_list', 'eventtype_list', 'eventrole_list', 'compliancerule_list'):
            with self.subTest(page=name):
                page = self.client.get(url(name))
                self.assertNotContains(page, 'href="None"')
                self.assertNotContains(page, 'formaction="None"')

    def test_type_labels_are_readable(self):
        rule = ComplianceRule.objects.create(name='Yearly check', every=1, unit='years')
        rule.event_types.add(self.event.event_type)
        page = self.client.get(rule.get_absolute_url())
        self.assertContains(page, f'background-color: #{self.event.event_type.color}')
        self.assertNotContains(page, '##')

    def test_only_pages_spell_canceled(self):
        # Exports, the API and message templates keep the label others may compare.
        Event.objects.update(status='cancelled')
        self.event.refresh_from_db()
        pages = url('event_list'), self.event.get_absolute_url(), url('event_edit', self.event.pk), url('timeline')
        for page in pages:
            with self.subTest(page=page):
                response = self.client.get(page)
                self.assertContains(response, 'Canceled')
                self.assertNotContains(response, 'Cancelled')
        self.assertContains(self.client.get(url('event_list') + '?export=table'), 'Cancelled')
        api = reverse('plugins-api:netbox_calendar-api:event-detail', args=[self.event.pk])
        self.assertEqual(self.client.get(api).json()['status'], {'value': 'cancelled', 'label': 'Cancelled'})
        self.assertEqual(self.event.get_status_display(), 'Cancelled')

    def test_entry_without_a_color(self):
        # A change request has no color of its own and gets NetBox's gray.
        now = timezone.now()
        entry = agenda.Entry(title='Change', start=now, end=now, url='/', color='')
        bar = {'entry': entry, 'column': 1, 'span': 1, 'lane': 0}
        html = render_to_string('netbox_calendar/inc/entry.html', {'bar': bar})
        self.assertIn('text-bg-secondary', html)
        self.assertNotIn('background-color', html)

    def test_export_affected(self):
        # Devices and things not in NetBox in one file, in each format.
        self.event.other_affected = ['Backup line']
        self.event.save()
        export = url('event_affected_export', self.event.pk)
        text = self.client.get(export + '?format=csv').content.decode('utf-8-sig')
        self.assertIn(self.device.name, text)
        self.assertIn('Backup line', text)
        self.assertTrue(self.client.get(export + '?format=xlsx').content.startswith(b'PK'))
        self.assertTrue(self.client.get(export + '?format=pdf').content.startswith(b'%PDF'))
        self.assertEqual(self.client.get(export + '?format=doc').status_code, 404)

    def test_export_files_are_safe(self):
        import io
        import zipfile
        from xml.dom import minidom

        from .. import export
        # A formula opens as text in the CSV.
        text = export.to_csv(['Name'], [['=HYPERLINK("x")'], ['-1'], ['core']]).decode('utf-8-sig')
        self.assertEqual(text.split('\r\n')[1:4], ['"\'=HYPERLINK(""x"")"', "'-1", 'core'])
        # & and < in the title and control characters in cells still make valid XML.
        archive = zipfile.ZipFile(io.BytesIO(export.to_xlsx(['a'], [['ctl\x01']], 'R&D <core>')))
        for part in ('xl/workbook.xml', 'xl/worksheets/sheet1.xml'):
            minidom.parseString(archive.read(part))

    def test_live_refresh(self):
        # The page holds a token; asking with it is a 204 until a journal entry changes things.
        page = self.client.get(url('event', self.event.pk)).content.decode()
        self.assertIn('id="nbcal_live"', page)
        token = self.client.get(url('event', self.event.pk)).context['live_token']
        occurrence = quote(self.event.start.isoformat())
        live = url('event_live', self.event.pk) + f'?occurrence={occurrence}&v='
        self.assertEqual(self.client.get(live + token).status_code, 204)
        JournalEntry.objects.create(assigned_object=self.event, created_by=self.admin, comments='Rack power checked')
        response = self.client.get(live + token)
        self.assertContains(response, 'Rack power checked')
        self.assertContains(response, 'hx-swap-oob')

    def test_settings_tabs(self):
        # Every setting sits on a tab, and every tab loads.
        on_tabs = {key for tab in plugin_settings.TABS for key in tab.keys}
        self.assertEqual(on_tabs, set(plugin_settings.BY_KEY))
        for tab in plugin_settings.TABS:
            with self.subTest(tab=tab.slug):
                self.assertEqual(self.client.get(url('settings') + f'?tab={tab.slug}').status_code, 200)

        # Saving one tab leaves the settings of the others alone.
        plugin_settings.save('ical_feeds', False)
        self.client.post(url('settings') + '?tab=general', {'first_weekday': '6', 'live_refresh': '10'})
        self.assertEqual(plugin_settings.get_setting('first_weekday'), '6')
        self.assertIs(plugin_settings.get_setting('ical_feeds'), False)

    def test_event_list_puts_past_events_in_their_own_section(self):
        # Over: a one-off yesterday and a series that ended. Not over: the weekly series from setUp.
        make_event(title='Old swap', hours_from_now=-24)
        make_event(title='Ended series', hours_from_now=-24 * 30, rrule='FREQ=DAILY;COUNT=2')
        main = self.client.get(url('event_list'))
        self.assertContains(main, self.event.title)
        self.assertNotContains(main, 'Old swap')
        self.assertContains(main, 'id="nbcal-past-events"')
        past = self.client.get(url('event_list') + '?past=true&embedded=true', HTTP_HX_REQUEST='true')
        self.assertContains(past, 'Old swap')
        self.assertContains(past, 'Ended series')
        self.assertNotContains(past, self.event.title)

    def test_device_page_shows_its_events(self):
        response = self.client.get(reverse('dcim:device', args=[self.device.pk]))
        self.assertContains(response, self.event.title)

    def test_card_only_on_chosen_object_types(self):
        # Unknown types are refused on the Settings page.
        response = self.client.post(url('settings') + '?tab=general', {'card_models': 'dcim.nothing'})
        self.assertContains(response, 'Unknown object types: dcim.nothing')

        # Devices left out: the device page has no Events card.
        self.client.post(
            url('settings') + '?tab=general', {'first_weekday': '0', 'live_refresh': '10', 'card_models': 'dcim.site'},
        )
        self.assertEqual(plugin_settings.get_setting('card_models'), 'dcim.site')
        response = self.client.get(reverse('dcim:device', args=[self.device.pk]))
        self.assertNotContains(response, self.event.title)

    def test_widget(self):
        request = RequestFactory().get('/')
        request.user = self.admin
        html = UpcomingEventsWidget(config={'days': 3}).render(request)
        self.assertIn(self.event.title, html)
        # Hovering the type badge names the event type, as in the approval widget.
        self.assertIn(f'role="img" data-bs-toggle="tooltip" title="{self.event.event_type.name}"', html)

    def test_add_event_with_links(self):
        start = (timezone.localtime() + timedelta(days=3)).replace(hour=10, minute=0, second=0, microsecond=0)
        response = self.client.post(url('event_add'), {
            'title': 'Replace power supply',
            'event_type': EventType.objects.get(slug='planned-maintenance').pk,
            'status': 'planned',
            'impact': 'degraded',
            'start': start.strftime('%Y-%m-%d %H:%M:%S'),
            'repeat': 'monthly_weekday',
            'repeat_interval': 1,
            'include__dcim__device': [self.device.pk],
        })
        self.assertEqual(response.status_code, 302)
        event = Event.objects.get(title='Replace power supply')
        self.assertEqual(event.event_owner, self.admin)
        self.assertEqual(event.end - event.start, timedelta(minutes=120))  # The type's default
        self.assertTrue(event.rrule.startswith('FREQ=MONTHLY;BYDAY='))
        self.assertEqual(event.links.get().object, self.device)

    def test_paste_names_into_an_objects_row(self):
        # A pasted list picks every device it names, case aside; unknown names are listed.
        other = make_device('core-2')
        response = self.client.get(url('event_target_row'), {
            'target_mode': 'include', 'target_type': 'dcim.device',
            'target_paste': f'{self.device.name.upper()}\n{other.name}; no-such-box\n',
        })
        html = response.content.decode()
        self.assertEqual(response.context['paste_found'], 2)
        self.assertEqual(response.context['paste_missing'], ['no-such-box'])
        self.assertRegex(html, rf'value="{other.pk}"\s+selected')
        self.assertIn('data-nbcal-paste-other', html)

    def test_add_people_in_several_roles(self):
        # People are added on the event page, several per role.
        engineer, lead = make_user('engineer'), make_user('lead')
        technical = EventRole.objects.get(slug='technical-contact')
        response = self.client.post(url('event_person_add', self.event.pk), {
            'role': technical.pk, 'users': [engineer.pk, lead.pk], '_addanother': '',
        })
        self.assertRedirects(response, url('event_person_add', self.event.pk), fetch_redirect_response=False)
        other = EventRole.objects.exclude(pk=technical.pk).first()
        self.client.post(url('event_person_add', self.event.pk), {'role': other.pk, 'users': [lead.pk]})
        people = set(self.event.people.values_list('user__username', 'role__slug'))
        self.assertEqual(people, {('engineer', technical.slug), ('lead', technical.slug), ('lead', other.slug)})

        # A role with nobody picked is refused.
        response = self.client.post(url('event_person_add', self.event.pk), {'role': technical.pk})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Select at least one')

    def test_end_by_length_or_end_date_and_repeat_ends(self):
        start = (timezone.localtime() + timedelta(days=3)).replace(hour=10, minute=0, second=0, microsecond=0)
        data = {
            'title': 'Firmware upgrade', 'event_type': EventType.objects.get(slug='upgrade').pk,
            'status': 'planned', 'impact': 'none', 'start': start.strftime('%Y-%m-%d %H:%M:%S'),
            'length': '1h 30m', 'end': (start + timedelta(hours=5)).strftime('%Y-%m-%d %H:%M:%S'),
            'repeat': 'weekly', 'repeat_interval': 1, 'repeat_until': '2030-01-01', 'repeat_count': 4,
        }
        # End by and Ends decide: the length, and the number of times.
        response = self.client.post(url('event_add'), {**data, 'end_by': 'length', 'repeat_end_by': 'count'})
        self.assertEqual(response.status_code, 302)
        event = Event.objects.get(title='Firmware upgrade')
        self.assertEqual(event.end - event.start, timedelta(minutes=90))
        self.assertIn('COUNT=4', event.rrule)
        self.assertNotIn('UNTIL', event.rrule)
        # The edit form opens with the length filled in.
        self.assertEqual(self.client.get(url('event_edit', event.pk)).context['form'].initial['length'], '1h 30m')

        # The others: the end date, and the last day.
        response = self.client.post(url('event_edit', event.pk), {**data, 'end_by': 'end', 'repeat_end_by': 'until'})
        self.assertEqual(response.status_code, 302)
        event.refresh_from_db()
        self.assertEqual(event.end - event.start, timedelta(hours=5))
        self.assertIn('UNTIL=2030', event.rrule)
        self.assertNotIn('COUNT', event.rrule)

        # A weekly repeat must include the start's weekday, and cannot end before the start.
        other_day = ['MO', 'TU', 'WE', 'TH', 'FR', 'SA', 'SU'][(start.weekday() + 1) % 7]
        response = self.client.post(url('event_edit', event.pk), {
            **data, 'repeat_weekdays': [other_day], 'repeat_until': '2020-01-01', 'repeat_end_by': 'until',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.context['form'].errors), {'repeat_weekdays', 'repeat_until'})

        # The date pickers start the week on the configured day (flatpickr: 1 = Monday).
        self.assertContains(self.client.get(url('event_add')), 'data-first-weekday="1"')

    def test_when_section_end_by_ends_all_day_and_next_times(self):
        # End by: only the field in use is shown, Length to begin with.
        page = self.client.get(url('event_add'))
        self.assertIn('length', page.context['form'].fields)
        self.assertNotIn('end', page.context['form'].fields)
        self.assertNotContains(page, 'id="repeat_next"')
        page = self.client.get(url('event_add'), {'end_by': 'end'})
        self.assertNotIn('length', page.context['form'].fields)
        self.assertIn('end', page.context['form'].fields)

        # A repeat lists its next times (in NetBox's date format), as the form is filled in.
        start = (timezone.localtime() + timedelta(days=3)).replace(hour=10, minute=0, second=0, microsecond=0)
        query = {'start': start.strftime('%Y-%m-%d %H:%M:%S'), 'repeat': 'daily', 'repeat_interval': 2, 'end_by': ''}
        page = self.client.get(url('event_add'), {**query, 'length': '1h 30m'})
        self.assertContains(page, 'id="repeat_next"')
        for days in (0, 2, 4):
            self.assertContains(page, when_text(start + timedelta(days=days)))
        # The length shows the end it gives.
        self.assertContains(page, 'ends ' + when_text(start + timedelta(minutes=90)))
        # Ends: no end to begin with (no fields), until a day, or a number of times, which the next times follow.
        self.assertNotIn('repeat_until', page.context['form'].fields)
        self.assertNotIn('repeat_count', page.context['form'].fields)
        page = self.client.get(url('event_add'), {**query, 'repeat_end_by': 'until'})
        self.assertIn('repeat_until', page.context['form'].fields)
        self.assertNotIn('repeat_count', page.context['form'].fields)
        page = self.client.get(url('event_add'), {**query, 'repeat_end_by': 'count', 'repeat_count': 2})
        self.assertNotIn('repeat_until', page.context['form'].fields)
        self.assertNotContains(page, when_text(start + timedelta(days=4)))

        # All day: the start is picked as a date, End by and Length are gone, and the next times are days.
        # NetBox sends its hidden empty value along with the ticked box.
        page = self.client.get(url('event_add'), {**query, 'all_day': ['', 'on']})
        form = page.context['form']
        self.assertEqual(form.fields['start'].widget.__class__.__name__, 'CalendarDatePicker')
        self.assertEqual(form.initial['start'], start.strftime('%Y-%m-%d'))
        self.assertNotIn('end_by', form.fields)
        self.assertNotIn('length', form.fields)
        self.assertContains(page, when_text(start, all_day=True))
        self.assertNotContains(page, when_text(start))

        # Saved as all day without a last day: the start day only. With No end, the rule has no end.
        data = {
            'title': 'Freeze', 'event_type': EventType.objects.get(slug='upgrade').pk, 'status': 'planned',
            'impact': 'none', 'start': start.strftime('%Y-%m-%d'), 'all_day': 'on', 'repeat': 'weekly',
            'repeat_interval': 1, 'repeat_end_by': 'never', 'repeat_until': '2030-01-01',
        }
        self.assertEqual(self.client.post(url('event_add'), data).status_code, 302)
        event = Event.objects.get(title='Freeze')
        self.assertEqual(event.end - event.start, timedelta(days=1))
        self.assertNotIn('UNTIL', event.rrule)
        self.assertNotIn('COUNT', event.rrule)

        # Redrawn with All day unticked, an all-day event's form shows times again.
        self.event.all_day = True
        self.event.save()
        # NetBox draws a hidden empty "all_day" next to the tick box, so an unticked box sends "".
        page = self.client.get(url('event_edit', self.event.pk), {**query, 'all_day': ''})
        self.assertEqual(page.context['form'].fields['start'].widget.__class__.__name__, 'CalendarDateTimePicker')

    def test_edit_keeps_links_and_lists_role_devices(self):
        # The edit form shows the linked device, so saving it unchanged keeps the link.
        form = self.client.get(url('event_edit', self.event.pk)).context['form']
        self.assertEqual(list(form.initial['include__dcim__device']), [self.device.pk])

        # Swap the device for its role: the role's devices are then listed as affected.
        second = make_device('edge-2')
        response = self.client.post(url('event_edit', self.event.pk), {
            'title': self.event.title, 'event_type': self.event.event_type.pk, 'status': 'planned',
            'impact': 'none', 'start': timezone.localtime(self.event.start).strftime('%Y-%m-%d %H:%M:%S'),
            'repeat': 'weekly', 'repeat_interval': 1, 'objects_shown': '1',
            'include__dcim__devicerole': [self.device.role.pk],
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.event.links.get().object, self.device.role)
        page = self.client.get(url('event', self.event.pk))
        self.assertEqual(page.context['devices_total'], 2)
        # The table loads separately (HTMX); its search box filters by name.
        devices = url('event_devices', self.event.pk)
        self.assertContains(self.client.get(devices, {'embedded': 'True'}, HTTP_HX_REQUEST='true'), second.name)
        found = self.client.get(devices, {'embedded': 'True', 'q': second.name}, HTTP_HX_REQUEST='true')
        self.assertEqual([row.record for row in found.context['table'].rows], [second])
        # Other columns match too, e.g. the site.
        found = self.client.get(devices, {'embedded': 'True', 'q': second.site.name.upper()}, HTTP_HX_REQUEST='true')
        self.assertIn(second, [row.record for row in found.context['table'].rows])

        # Unlinking asks first.
        link = self.event.links.get()
        self.assertEqual(self.client.get(url('event_unlink', self.event.pk, link.pk)).status_code, 200)
        self.assertTrue(self.event.links.exists())

    def test_other_affected_removal_asks_first(self):
        self.event.other_affected = ['Lobby kiosk', 'Spare uplink']
        self.event.save()
        target = url('event_other_affected', self.event.pk)
        # The Remove button loads a confirmation pop-up; that changes nothing.
        page = self.client.get(target, {'remove': 'Lobby kiosk'}, HTTP_HX_REQUEST='true')
        self.assertContains(page, 'name="remove" value="Lobby kiosk"')
        self.event.refresh_from_db()
        self.assertEqual(len(self.event.other_affected), 2)
        # Confirming removes just that name.
        self.client.post(target, {'remove': 'Lobby kiosk'})
        self.event.refresh_from_db()
        self.assertEqual(self.event.other_affected, ['Spare uplink'])

    def test_edit_sets_users_per_role(self):
        # The form opens with a row per role the event's users are in.
        role, other = EventRole.objects.all()[:2]
        old, new = make_user('old'), make_user('new')
        EventPerson.objects.create(event=self.event, role=role, user=old)
        form = self.client.get(url('event_edit', self.event.pk)).context['form']
        self.assertEqual(list(form.initial[f'people__{role.pk}']), [old.pk])
        self.assertEqual(self.client.get(url('event_person_row'), {'person_role': role.pk}).status_code, 200)

        # Saving swaps the old user for the new one in another role.
        response = self.client.post(url('event_edit', self.event.pk), {
            'title': self.event.title, 'event_type': self.event.event_type.pk, 'status': 'planned',
            'impact': 'none', 'start': timezone.localtime(self.event.start).strftime('%Y-%m-%d %H:%M:%S'),
            'repeat': 'weekly', 'repeat_interval': 1, 'people_shown': '1', f'people__{other.pk}': [new.pk],
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(list(self.event.people.values_list('role', 'user')), [(other.pk, new.pk)])

    def test_reminders_from_tick_boxes_and_text(self):
        event_type = EventType.objects.get(slug='upgrade')
        response = self.client.post(url('eventtype_edit', event_type.pk), {
            'name': event_type.name, 'slug': event_type.slug, 'color': event_type.color,
            'default_duration': event_type.default_duration,
            'reminder_presets': ['60', '1440'], 'reminder_other': '3d, 45m',
        })
        self.assertEqual(response.status_code, 302)
        event_type.refresh_from_db()
        self.assertEqual(event_type.reminders, [4320, 1440, 60, 45])

        # The edit form ticks the common times and lists the rest as text.
        page = self.client.get(url('eventtype_edit', event_type.pk))
        form = page.context['form']
        self.assertEqual(form.initial['reminder_presets'], ['1440', '60'])
        self.assertEqual(form.initial['reminder_other'], '3d, 45m')
        # Drawn as Bootstrap checkboxes, not bare inputs.
        self.assertContains(page, 'class="form-check form-check-inline"')
        self.assertContains(page, 'class="form-check-input"')

        # An event with its own reminders opens with them picked.
        self.event.reminders = [15]
        self.event.save()
        form = self.client.get(url('event_edit', self.event.pk)).context['form']
        self.assertEqual(form.initial['reminder_source'], 'own')

    def test_skip_move_and_restore_an_occurrence(self):
        occurrence = self.event.next_occurrence()
        page = url('event_occurrence', self.event.pk)
        value = occurrence.start.isoformat()
        self.assertEqual(self.client.get(page, {'occurrence': value}).status_code, 200)
        # Not an occurrence of the series.
        self.assertEqual(self.client.get(page, {'occurrence': (occurrence.start + timedelta(hours=1)).isoformat()})
                         .status_code, 404)

        # A reason is always needed.
        response = self.client.post(page, {'occurrence': value, 'action': 'skip', 'reason': ''})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(OccurrenceChange.objects.exists())

        self.client.post(page, {'occurrence': value, 'action': 'skip', 'reason': 'Holiday'})
        change = OccurrenceChange.objects.get()
        self.assertTrue(change.is_skipped)
        self.assertEqual(change.reason, 'Holiday')
        self.assertNotEqual(self.event.next_occurrence().start, occurrence.start)

        # Moving it instead: the same change, with new times.
        new_start = timezone.localtime(occurrence.start + timedelta(days=1))
        self.client.post(page, {
            'occurrence': value, 'action': 'move', 'reason': 'Vendor late',
            'start': new_start.strftime('%Y-%m-%d %H:%M:%S'),
            'end': (new_start + timedelta(hours=1)).strftime('%Y-%m-%d %H:%M:%S'),
        })
        change = OccurrenceChange.objects.get()
        self.assertEqual((change.start, change.reason), (new_start, 'Vendor late'))
        self.assertEqual(self.event.next_occurrence().start, new_start)
        self.assertContains(self.client.get(url('event', self.event.pk)), 'Vendor late')

        self.client.post(page, {'occurrence': value, 'action': 'restore', 'reason': 'Back on'})
        self.assertFalse(OccurrenceChange.objects.exists())
        self.assertEqual(self.event.next_occurrence().start, occurrence.start)

        # Each step is in the event's journal with its reason, and in its change log.
        journal = list(JournalEntry.objects.filter(assigned_object_id=self.event.pk).values_list('comments', flat=True))
        self.assertEqual(len(journal), 3)
        self.assertTrue(all('Reason: ' in text for text in journal))
        self.assertTrue(any(text.endswith('Back on') for text in journal))
        self.assertEqual(
            set(ObjectChange.objects.filter(related_object_id=self.event.pk).exclude(message='')
                .values_list('message', flat=True)),
            {'Holiday', 'Vendor late', 'Back on'},
        )

    def test_delete_event_with_a_skipped_occurrence(self):
        # Its skipped occurrence goes with it, and leaves no journal entry behind.
        value = self.event.next_occurrence().start.isoformat()
        self.client.post(
            url('event_occurrence', self.event.pk), {'occurrence': value, 'action': 'skip', 'reason': 'Holiday'},
        )
        self.event.delete()
        self.assertFalse(JournalEntry.objects.exists())

    def test_journal_on_the_event_page(self):
        page = url('event', self.event.pk)
        self.assertContains(self.client.get(page), 'Add Entry')
        response = self.client.post(
            url('event_journal_add', self.event.pk), {'kind': 'info', 'comments': 'Vendor confirmed'},
        )
        # Back on the event, not the Journal tab, with the new entry listed.
        self.assertRedirects(response, page)
        entry = JournalEntry.objects.get()
        self.assertEqual((entry.assigned_object, entry.created_by), (self.event, self.admin))
        self.assertContains(self.client.get(page), 'Vendor confirmed')

        # Text is required; nothing is saved without it.
        self.client.post(url('event_journal_add', self.event.pk), {'kind': 'info', 'comments': ''})
        self.assertEqual(JournalEntry.objects.count(), 1)


class EditRuleTests(TestCase):
    def setUp(self):
        self.owner = make_user('owner')
        self.other = make_user('other')
        for user in (self.owner, self.other):
            grant(user, ['view', 'change', 'delete'])
        self.event = make_event(owner=self.owner)

    def _edit(self, user):
        self.client.force_login(user)
        return self.client.get(url('event_edit', self.event.pk)).status_code

    def test_only_owner_and_editing_roles(self):
        self.assertEqual(self._edit(self.owner), 200)
        self.assertEqual(self._edit(self.other), 404)

        observer = EventRole.objects.get(slug='observer')
        person = EventPerson.objects.create(event=self.event, role=observer, user=self.other)
        self.assertEqual(self._edit(self.other), 404)
        person.role = EventRole.objects.get(slug='technical-contact')
        person.save()
        self.assertEqual(self._edit(self.other), 200)

    def test_owner_can_delete(self):
        # NetBox serializes the deleted event for Event Rules without a request; that must not fail.
        self.client.force_login(self.owner)
        response = self.client.post(url('event_delete', self.event.pk), {'confirm': 'true'})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Event.objects.filter(pk=self.event.pk).exists())

    def test_manage_permission_and_setting(self):
        grant(self.other, ['manage'])
        self.assertEqual(self._edit(self.other), 200)

        third = make_user('third')
        grant(third, ['view', 'change'])
        plugin_settings.save('restrict_editing', False)
        self.assertEqual(self._edit(third), 200)


class FeedTests(TestCase):
    def setUp(self):
        self.user = make_user('reader')
        grant(self.user, ['view'])
        self.event = make_event(owner=self.user)
        self.token = FeedToken(user=self.user)
        self.token.set_token('a' * 40)
        self.token.save()

    def test_feed_needs_no_login(self):
        response = self.client.get(url('feed', self.token.token))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/calendar; charset=utf-8')
        self.assertContains(response, f'SUMMARY:{self.event.title}')
        # The token is not stored in clear text.
        self.assertNotIn(self.token.token, str(FeedToken.objects.values().get(user=self.user)))

    def test_feed_holds_only_what_the_user_may_view(self):
        self.user.object_permissions.all().delete()
        self.assertNotContains(self.client.get(url('feed', self.token.token)), 'BEGIN:VEVENT')

    def test_bad_token_and_feeds_off(self):
        self.assertEqual(self.client.get(url('feed', 'b' * 40)).status_code, 404)
        plugin_settings.save('ical_feeds', False)
        self.assertEqual(self.client.get(url('feed', self.token.token)).status_code, 404)

    def test_reset_changes_the_address(self):
        self.client.force_login(self.user)
        self.client.post(url('my_feed'))
        self.assertNotEqual(FeedToken.objects.get(user=self.user).token, self.token.token)


class APITests(TestCase):
    def test_create_sets_the_owner(self):
        user = make_user('api')
        grant(user, ['view', 'add', 'change'])
        self.client.force_login(user)
        start = timezone.now() + timedelta(days=1)
        response = self.client.post(
            reverse('plugins-api:netbox_calendar-api:event-list'),
            {
                'title': 'Restart controller', 'event_type': EventType.objects.get(slug='upgrade').pk,
                'start': start.isoformat(), 'end': (start + timedelta(hours=1)).isoformat(),
                'rrule': 'FREQ=WEEKLY',
            },
            content_type='application/json', HTTP_ACCEPT='application/json',
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()['event_owner']['id'], user.pk)
        self.assertTrue(response.json()['recurrence'].startswith('Every week on '))
        # Stored in whole minutes, so the start is the series' first occurrence.
        event = Event.objects.get(pk=response.json()['id'])
        self.assertEqual((event.start.second, event.start.microsecond), (0, 0))
        self.assertTrue(recurrence.is_occurrence(event, event.start))

    def test_picking_users_needs_permission_to_view_them(self):
        # Without users.view_user the API refuses another owner, and import
        # gives the same error for a real and a made-up username.
        user = make_user('picker')
        other = make_user('someone')
        grant(user, ['view', 'add', 'change'])
        self.client.force_login(user)
        start = timezone.now() + timedelta(days=1)
        response = self.client.post(
            reverse('plugins-api:netbox_calendar-api:event-list'),
            {
                'title': 'Swap PSU', 'event_type': EventType.objects.get(slug='upgrade').pk,
                'start': start.isoformat(), 'end': (start + timedelta(hours=1)).isoformat(),
                'event_owner': other.pk,
            },
            content_type='application/json', HTTP_ACCEPT='application/json',
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn('event_owner', response.json())

        errors = []
        for username in ('someone', 'nobody'):
            row = f'title,event_type,start,end,event_owner\nSwap PSU,Upgrade,{start:%Y-%m-%d %H:%M},' \
                  f'{start + timedelta(hours=1):%Y-%m-%d %H:%M},{username}'
            response = self.client.post(
                reverse('plugins:netbox_calendar:event_bulk_import'),
                {'data': row, 'format': 'csv', 'csv_delimiter': ','},
            )
            errors.append(response.content.count(b'You do not have permission to select another user as the owner.'))
        self.assertEqual(errors, [1, 1])
        self.assertFalse(Event.objects.filter(title='Swap PSU').exists())
