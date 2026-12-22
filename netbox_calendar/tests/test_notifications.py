import json
import uuid
from datetime import timedelta
from unittest import mock

from django.core import mail
from django.test import SimpleTestCase, TestCase

from core.models import ObjectChange, ObjectType
from extras.models import EventRule, JournalEntry, Notification, Webhook
from tenancy.models import Contact
from users.models import Group

from .. import jobs, notifications, plugin_settings
from ..choices import EventStatusChoices, NoticeChoices
from ..models import EventObject, EventPerson, EventRole, EventTask, OccurrenceChange, SentNotice, display_name
from .utils import commit, make_device, make_event, make_user


class TimePartTests(SimpleTestCase):
    def test_time_part_of_a_datetime_format(self):
        self.assertEqual(notifications.time_part('d.m.Y H:i'), 'H:i')
        self.assertEqual(notifications.time_part('N j, Y, P'), 'P')
        self.assertEqual(notifications.time_part(r'j \a\t H:i'), 'H:i')


class EditNoticeTests(TestCase):
    def setUp(self):
        self.owner = make_user('owner')
        self.editor = make_user('editor')
        self.contact_role = EventRole.objects.get(slug='technical-contact')

    def test_one_notice_per_transaction(self):
        with mock.patch.object(notifications, 'notify') as notify:
            event = make_event(owner=self.owner)
            event.title = 'Renamed'
            event.save()
            EventObject.objects.create(event=event, object=make_device())
            EventPerson.objects.create(event=event, role=self.contact_role, user=self.editor)
            commit()
        self.assertEqual(notify.call_count, 1)
        self.assertEqual(notify.call_args.args[1], NoticeChoices.CHANGED)

    def test_people_added_or_removed_get_the_invite_or_its_cancellation(self):
        event = make_event(owner=self.owner)
        event.event_type.send_email = True
        event.event_type.save()
        plugin_settings.save('direct_email', True)
        contact = Contact.objects.create(name='Vendor', email='vendor@example.com')
        mail.outbox.clear()

        # Added: only they get an e-mail, with the invite.
        row = EventPerson.objects.create(event=event, role=self.contact_role, contact=contact)
        commit()
        self.assertEqual([message.to for message in mail.outbox], [['vendor@example.com']])
        self.assertIn('METHOD:REQUEST', mail.outbox[0].attachments[0][1])

        # Removed and added again in one go (a form saving its rows): nothing.
        row.delete()
        row = EventPerson.objects.create(event=event, role=self.contact_role, contact=contact)
        commit()
        self.assertEqual(len(mail.outbox), 1)

        # Removed: a cancellation of the same event, newer than the invite.
        row.delete()
        commit()
        self.assertEqual(mail.outbox[-1].to, ['vendor@example.com'])
        ics = mail.outbox[-1].attachments[0][1]
        self.assertIn('METHOD:CANCEL', ics)
        self.assertIn(f'UID:netbox-calendar-{event.pk}', ics.replace('\r\n ', ''))

    def test_occurrence_change_names_the_occurrence_and_reason(self):
        event = make_event(owner=self.owner, rrule='FREQ=DAILY')
        original = event.start + timedelta(days=2)
        with mock.patch.object(notifications, 'notify') as notify:
            OccurrenceChange.objects.create(
                event=event, original_start=original, start=original + timedelta(hours=3),
                end=original + timedelta(hours=4), reason='Vendor late',
            )
            commit()
        self.assertEqual(notify.call_args.args[1], NoticeChoices.CHANGED)
        info = notify.call_args.kwargs['occurrence']
        self.assertEqual((info['action'], info['reason']), (notifications.MOVED, 'Vendor late'))
        # The message tells what happened and why, at the new time.
        data = notifications.event_data(event, NoticeChoices.CHANGED, [], [], *notifications.occurrence_times(
            event, info), occurrence=info)
        self.assertIn('Reason: Vendor late', data['message'])
        self.assertIn('moved to', data['message'])
        self.assertEqual(data['start'], (original + timedelta(hours=3)).isoformat())

    def test_what_changed_decides_email_and_who_is_told(self):
        event = make_event(owner=self.owner)
        helper = make_user('helper')
        with mock.patch.object(notifications, 'notify') as notify:
            # Objects only: bell, no e-mail.
            EventObject.objects.create(event=event, object=make_device())
            commit()
            self.assertEqual(notify.call_args.kwargs['changes'], ['objects'])
            self.assertFalse(notify.call_args.kwargs['email'])
            # A new time changes the invite: e-mailed.
            event.start += timedelta(hours=1)
            event.end += timedelta(hours=1)
            event.save()
            commit()
            self.assertEqual(notify.call_args.kwargs['changes'], ['time'])
            self.assertTrue(notify.call_args.kwargs['email'])
            # A task assigned tells its assignee; a journal entry is a change too.
            EventTask.objects.create(event=event, title='Back up', assignee=helper)
            commit()
            self.assertEqual(notify.call_args.kwargs['also'], [helper])
            JournalEntry.objects.create(assigned_object=event, created_by=helper, comments='Vendor confirmed')
            commit()
            self.assertEqual(notify.call_args.kwargs['changes'], ['journal'])
            journal = notify.call_args.kwargs['journal']
            self.assertEqual(journal['text'], 'Vendor confirmed')
            # The notice names who wrote it, and the message carries the text.
            data = notifications.event_data(
                event, NoticeChoices.CHANGED, [], [], event.start, event.end, changes=['journal'], journal=journal,
            )
            self.assertEqual(data['event'], f'Journal entry added by {display_name(helper)}')
            self.assertIn('Vendor confirmed', data['message'])
            # A quiet entry ("Don't send notification") tells nobody.
            calls = notify.call_count
            entry = JournalEntry(assigned_object=event, comments='Just a note')
            entry._calendar_quiet = True
            entry.save()
            commit()
            self.assertEqual(notify.call_count, calls)

        # Scheduled reaches whoever added the event too; a Changed without e-mail sends none.
        event.event_type.send_email = True
        event.event_type.save()
        plugin_settings.save('direct_email', True)
        notifications.notify(event, NoticeChoices.SCHEDULED, actor=self.owner, tell_actor=True)
        self.assertEqual(mail.outbox[-1].to, ['owner@example.com'])
        notifications.notify(event, NoticeChoices.CHANGED, changes=['objects'], email=False)
        self.assertEqual(len(mail.outbox), 1)

    def test_occurrence_info_for_each_action(self):
        event = make_event(owner=self.owner, rrule='FREQ=DAILY')
        change = OccurrenceChange(
            event=event, original_start=event.start, start=event.start + timedelta(hours=1),
            end=event.end + timedelta(hours=1), reason='Vendor late',
        )
        for action in (notifications.SKIPPED, notifications.MOVED, notifications.RESTORED):
            with self.subTest(action=action):
                self.assertIn('Occurrence of', notifications.occurrence_info(change, action)['text'])

    def test_scheduled_then_cancelled(self):
        with mock.patch.object(notifications, 'notify') as notify:
            event = make_event(owner=self.owner, status=EventStatusChoices.PLANNED)
            commit()
            self.assertEqual(notify.call_count, 0)  # Created quietly

            event.status = EventStatusChoices.CANCELLED
            event.save()
            commit()
            self.assertEqual(notify.call_args.args[1], NoticeChoices.CANCELLED)

            # Moving to in progress is for the start notice, not an edit notice.
            event.status = EventStatusChoices.IN_PROGRESS
            event.save()
            commit()
            self.assertEqual(notify.call_count, 1)

    def test_recipients_skip_the_actor_and_inactive_users(self):
        event = make_event(owner=self.owner)
        gone = make_user('gone', is_active=False)
        EventPerson.objects.create(event=event, role=self.contact_role, user=self.editor)
        EventPerson.objects.create(event=event, role=self.contact_role, user=gone)
        contact = Contact.objects.create(name='Vendor desk', email='desk@example.com')
        EventPerson.objects.create(event=event, role=self.contact_role, contact=contact)

        users, contacts = notifications.recipients(event, actor=self.editor)
        self.assertEqual(users, [self.owner])
        self.assertEqual(contacts, [('Vendor desk', 'desk@example.com')])

    def test_notify_group_hears_only_of_events_it_may_view(self):
        from .utils import grant

        event = make_event(owner=self.owner)
        viewer, outsider = make_user('viewer'), make_user('outsider')
        grant(viewer, ['view'])
        group = Group.objects.create(name='NOC')
        group.users.add(viewer, outsider)
        event.event_type.notify_group = group
        event.event_type.save()
        users, _contacts = notifications.recipients(event)
        self.assertIn(viewer, users)
        self.assertNotIn(outsider, users)

    def test_group_on_event_means_its_members(self):
        event = make_event(owner=self.owner)
        member = make_user('member', first_name='Robin', last_name='Lake')
        group = Group.objects.create(name='Network team')
        group.users.add(member)
        person = EventPerson.objects.create(event=event, role=self.contact_role, group=group)

        users, _contacts = notifications.recipients(event)
        self.assertIn(member, users)
        self.assertEqual(person.person_name, 'Network team')
        self.assertEqual(display_name(member), 'Robin Lake')
        self.assertEqual(display_name(self.owner), self.owner.username)

    def test_bell_notification_and_email(self):
        event = make_event(owner=self.owner)
        EventPerson.objects.create(event=event, role=self.contact_role, user=self.editor)
        event.event_type.send_email = True
        event.event_type.save()
        plugin_settings.save('direct_email', True)

        told = notifications.notify(event, NoticeChoices.SCHEDULED, actor=self.editor)
        self.assertEqual(told, 1)
        notice = Notification.objects.get(user=self.owner)
        self.assertEqual(notice.event_type, 'netbox_calendar.scheduled')
        self.assertFalse(Notification.objects.filter(user=self.editor).exists())

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ['owner@example.com'])
        name, content, mimetype = message.attachments[0]
        self.assertEqual(name, 'event.ics')
        self.assertIn('METHOD:REQUEST', content)
        self.assertTrue(mimetype.startswith('text/calendar'))
        self.assertTrue(message.subject.startswith('Event scheduled: Firmware update ('))
        self.assertIn('When: ', message.body)

    def test_email_uses_its_own_templates(self):
        event = make_event(owner=self.owner)
        event.event_type.send_email = True
        event.event_type.save()
        plugin_settings.save('direct_email', True)
        plugin_settings.save('message', 'Webhook text')
        plugin_settings.save('email_subject', '[{{ event_type }}]\n{{ title }}')
        plugin_settings.save('email_body', 'Mail text for {{ title }}')

        notifications.notify(event, NoticeChoices.SCHEDULED)
        message = mail.outbox[0]
        self.assertEqual(message.subject, '[Upgrade] Firmware update')
        self.assertEqual(message.body, 'Mail text for Firmware update')

    def test_notices_are_event_rule_triggers(self):
        from extras.forms.model_forms import EventRuleForm

        choices = dict(EventRuleForm.base_fields['event_types'].choices)
        self.assertIn('netbox_calendar.scheduled', choices)
        self.assertIn('netbox_calendar.reminder', choices)

    def test_event_rule_list_shows_notice_names(self):
        """The Event Rules list joins trigger names as plain text."""
        from extras.tables import EventRuleTable

        webhook = Webhook.objects.create(name='Chat', payload_url='https://chat.invalid/hook')
        rule = EventRule.objects.create(
            name='Calendar to chat', event_types=['netbox_calendar.scheduled', 'object_created'],
            action_type='webhook', action_object=webhook,
        )
        table = EventRuleTable(EventRule.objects.filter(pk=rule.pk))
        self.assertIn('Event scheduled', str(table.rows[0].get_cell('event_types')))

    def test_event_rule_webhook_body(self):
        """A notice runs Event Rules, and a body template written for
        netbox-change-approval's data renders with it."""
        event = make_event(owner=self.owner)
        webhook = Webhook.objects.create(
            name='Chat', payload_url='https://chat.invalid/hook',
            body_template=(
                '{"head": {{ data.display | tojson }}, "line": {{ data.detail | tojson }}, '
                '"text": {{ data.message | tojson }}, "url": {{ data.link | tojson }}, '
                '"to": {{ data.recipients | tojson }}, "mail": {{ data.recipient_emails | tojson }}}'
            ),
        )
        rule = EventRule.objects.create(
            name='Calendar to chat', event_types=['netbox_calendar.scheduled'],
            action_type='webhook', action_object=webhook,
        )
        rule.object_types.set([ObjectType.objects.get_for_model(event)])

        with mock.patch('extras.event_rules.get_queue') as get_queue:
            notifications.notify(event, NoticeChoices.SCHEDULED, actor=self.editor)
        params = get_queue.return_value.enqueue.call_args.kwargs
        self.assertEqual(params['event_type'], 'netbox_calendar.scheduled')

        body = json.loads(webhook.render_body({'data': params['data']}))
        self.assertEqual(body['head'], 'Firmware update')
        self.assertIn('by ', body['line'])
        self.assertIn('Firmware update', body['text'])
        self.assertEqual(body['mail'], 'owner@example.com')

    def test_type_can_turn_a_notice_off(self):
        event = make_event(owner=self.owner)
        event.event_type.notify_on = [NoticeChoices.CANCELLED]
        self.assertEqual(notifications.notify(event, NoticeChoices.CHANGED), 0)
        self.assertFalse(Notification.objects.exists())


class ReminderJobTests(TestCase):
    def test_reminder_sent_once(self):
        event = make_event(owner=make_user('owner'), hours_from_now=1, reminders=[60])
        now = event.start - timedelta(minutes=59)
        with mock.patch.object(notifications, 'notify') as notify:
            self.assertEqual(jobs.send_notices(now), 1)
            self.assertEqual(jobs.send_notices(now + timedelta(minutes=5)), 0)
        self.assertEqual(notify.call_args.args[1], NoticeChoices.REMINDER)
        self.assertEqual(notify.call_args.kwargs['offset'], 60)
        self.assertEqual(SentNotice.objects.count(), 1)

    def test_long_reminder_is_not_sent_again_after_a_month(self):
        event = make_event(owner=make_user('owner'), hours_from_now=70 * 24, reminders=[8 * 7 * 1440])
        SentNotice.objects.filter(event=event).delete()
        sent_at = event.start - timedelta(weeks=8)
        with mock.patch.object(notifications, 'notify'):
            self.assertEqual(jobs.send_notices(sent_at), 1)
            SentNotice.objects.update(sent=sent_at)
            # 36 days later the reminder is still "due": the row must still be there.
            self.assertEqual(jobs.send_notices(sent_at + timedelta(days=36)), 0)
            self.assertEqual(jobs.send_notices(sent_at + timedelta(days=36, minutes=5)), 0)

    def test_started_and_status(self):
        event = make_event(owner=make_user('owner'), hours_from_now=1, reminders=[])
        with mock.patch.object(notifications, 'notify') as notify:
            jobs.send_notices(event.start + timedelta(minutes=1))
        self.assertEqual(notify.call_args.args[1], NoticeChoices.STARTED)
        event.refresh_from_db()
        self.assertEqual(event.status, EventStatusChoices.IN_PROGRESS)
        # Saved with a change log entry, though no one is signed in.
        change = ObjectChange.objects.get(changed_object_id=event.pk, user_name=jobs.SYSTEM_NAME)
        self.assertEqual(change.postchange_data['status'], EventStatusChoices.IN_PROGRESS)

    def test_missed_reminder_is_sent_late_until_the_start(self):
        event = make_event(owner=make_user('owner'), hours_from_now=30, reminders=[1440, 60])
        # The worker was down through both reminder times: only the latest goes out.
        late = event.start - timedelta(minutes=10)
        with mock.patch.object(notifications, 'notify') as notify:
            self.assertEqual(jobs.send_notices(late), 1)
            self.assertEqual(jobs.send_notices(event.start + timedelta(minutes=1)), 1)
        self.assertEqual(notify.call_args_list[0].kwargs['offset'], 60)
        self.assertEqual(notify.call_args_list[1].args[1], NoticeChoices.STARTED)

    def test_reminder_due_before_the_event_existed_is_skipped(self):
        event = make_event(owner=make_user('owner'), hours_from_now=5, reminders=[1440])
        with mock.patch.object(notifications, 'notify') as notify:
            jobs.send_notices(event.start - timedelta(hours=4))
        notify.assert_not_called()


class WatchdogTests(TestCase):
    def test_orphaned_schedule_is_queued_again(self):
        from core.choices import JobStatusChoices
        from core.models import Job

        from .. import watchdog

        runner = jobs.CalendarNoticesJob
        row = Job.objects.create(
            name=runner.name, status=JobStatusChoices.STATUS_SCHEDULED, interval=5, job_id=uuid.uuid4(),
        )
        Job.objects.filter(pk=row.pk).update(created=row.created - timedelta(minutes=10))
        # Redis no longer has the queued run; Redis itself isn't needed here.
        with mock.patch.object(watchdog, '_in_redis', return_value=False), \
                mock.patch.object(jobs.CalendarSyncJob, 'enqueue_once'), \
                mock.patch.object(runner, 'enqueue_once') as enqueue_once:
            self.assertIn(runner.name, watchdog.ensure_scheduled())
        self.assertFalse(Job.objects.filter(pk=row.pk).exists())
        enqueue_once.assert_called_once_with(interval=5)

    def test_entry_of_a_dead_worker_is_orphaned(self):
        import django_rq
        from rq.job import Job as RQJob
        from rq.job import JobStatus

        from core.models import Job

        from .. import watchdog

        queue = django_rq.get_queue('default')
        entry = RQJob.create(func=print, connection=queue.connection, id=str(uuid.uuid4()))
        row = Job(name='test', job_id=entry.id, queue_name='default')
        try:
            for status, worker, alive in ((JobStatus.QUEUED, '', True), (JobStatus.FAILED, '', False),
                                          (JobStatus.STARTED, 'gone-worker', False)):
                entry.set_status(status)
                entry.worker_name = worker
                entry.save()
                with self.subTest(status=status):
                    self.assertEqual(watchdog._in_redis(row), alive)
        finally:
            entry.delete()
