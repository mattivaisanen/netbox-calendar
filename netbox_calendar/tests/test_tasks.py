from datetime import datetime, timedelta

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from .. import forms
from ..forms import parse_task_time
from ..models import EventTask, TaskCompletion
from .utils import grant, make_device, make_event, make_user


def url(name, *args):
    return reverse(f'plugins:netbox_calendar:{name}', args=args)


class TaskTimeTests(SimpleTestCase):
    def test_huge_reminders_and_lengths_are_form_errors(self):
        for parse, text in ((forms.parse_minutes, '53w'), (forms.parse_minutes, '99999999999m'),
                            (forms.parse_length, '999999999999w')):
            with self.subTest(text=text), self.assertRaises(ValidationError):
                parse(text)
        self.assertEqual(forms.parse_minutes('52w'), [52 * 7 * 1440])

    def test_clock_times_and_offsets(self):
        start = timezone.make_aware(datetime(2026, 3, 2, 9, 0))
        self.assertIsNone(parse_task_time('', start))
        self.assertEqual(parse_task_time('09:30', start), 30)
        self.assertEqual(parse_task_time('2026-03-02 10:15:00', start), 75)
        self.assertEqual(parse_task_time('08:00', start), -60)
        self.assertEqual(parse_task_time('1d 08:00', start), 23 * 60)
        self.assertEqual(parse_task_time('-1h 30m', start), -90)
        self.assertEqual(parse_task_time('+2h', start), 120)
        for bad in ('soon', '25:00'):
            with self.assertRaises(ValidationError):
                parse_task_time(bad, start)


class TaskTests(TestCase):
    def setUp(self):
        self.admin = make_user('admin', is_superuser=True)
        self.client.force_login(self.admin)
        self.event = make_event(owner=self.admin, hours_from_now=2, rrule='FREQ=WEEKLY')

    def post_form(self, rows, first=None, **extra):
        """
        Save the event form with task rows given as (key, title, time, assignee pk or '').
        `first` holds fields sent ahead of the rows, as the hidden ones at the top of the form.
        """
        data = {
            'title': self.event.title, 'event_type': self.event.event_type.pk, 'status': 'planned',
            'impact': 'none', 'start': timezone.localtime(self.event.start).strftime('%Y-%m-%d %H:%M:%S'),
            'repeat': 'weekly', 'repeat_interval': 1, 'tasks_shown': '1', 'event_owner': self.admin.pk,
        }
        data.update(first or {})
        for key, title, at, assignee in rows:
            data.update({f'task__{key}__title': title, f'task__{key}__at': at, f'task__{key}__assignee': assignee})
        data.update(extra)
        return self.client.post(url('event_edit', self.event.pk), data)

    def test_form_adds_orders_changes_and_removes_tasks(self):
        helper = make_user('helper')
        self.assertEqual(self.client.get(url('event_task_row')).status_code, 200)
        response = self.post_form([
            ('n1', 'Announce', '-30m', ''), ('n2', 'Upgrade', '', helper.pk), ('n3', '', '', ''),
        ])
        self.assertEqual(response.status_code, 302)
        first, second = self.event.tasks.all()
        self.assertEqual((first.title, first.offset, first.assignee), ('Announce', -30, None))
        self.assertEqual((second.title, second.offset, second.assignee), ('Upgrade', None, helper))

        # The form opens with the saved rows; moving a row and dropping another saves that order.
        form = self.client.get(url('event_edit', self.event.pk)).context['form']
        self.assertEqual(form.initial[f'task__{first.pk}__at'], forms.task_moment_text(self.event.start, -30))
        self.assertTrue(form.task_rows[0]['outside'])  # Before the start: flagged.
        # The owner (on the event) comes before other users in the assignee menu.
        choices = form.fields[f'task__{first.pk}__assignee'].choices
        self.assertEqual([pk for pk, _label in choices[1][1]], [self.admin.pk])
        self.assertIn(helper.pk, [pk for pk, _label in choices[2][1]])
        response = self.post_form([(second.pk, 'Upgrade firmware', '1h', helper.pk), ('n9', 'Check', '', '')])
        self.assertEqual(response.status_code, 302)
        self.assertEqual(list(self.event.tasks.values_list('pk', 'title', 'offset')),
                         [(second.pk, 'Upgrade firmware', 60), (self.event.tasks.last().pk, 'Check', None)])

        # A time that can't be read is an error on its row.
        response = self.post_form([('n1', 'Announce', 'soon', '')])
        self.assertEqual(response.status_code, 200)
        self.assertIn('task__n1__at', response.context['form'].errors)

    def test_moved_rows_save_in_the_order_of_their_titles(self):
        # Every row has a hidden object field (empty when not linked), and hidden
        # fields may come before the rows in the data; the order of the titles,
        # as listed, is the order saved. Linked and unlinked rows are mixed here.
        device = make_device()
        tasks = [EventTask.objects.create(event=self.event, position=n, title=f'T{n}',
                                          object=device if n % 2 else None) for n in range(1, 6)]
        hidden = {
            f'task__{task.pk}__object': f'{task.object_type_id}.{device.pk}' if task.object_id else ''
            for task in tasks
        }
        moved = [tasks[0], tasks[1], tasks[4], tasks[2], tasks[3]]  # 5 moved to 3.
        self.post_form([(task.pk, task.title, '', '') for task in moved], first=hidden)
        self.assertEqual(list(self.event.tasks.values_list('pk', flat=True)), [task.pk for task in moved])

        # The edit page draws each row's hidden object field in its row only, linked or not.
        page = self.client.get(url('event_edit', self.event.pk)).content.decode()
        for task in tasks:
            self.assertEqual(page.count(f'name="task__{task.pk}__object"'), 1)

    def test_rows_for_affected_objects_link_and_are_not_repeated(self):
        device = make_device()
        params = {'include__dcim__device': [device.pk], 'other_affected': 'Cooling unit'}
        rows = self.client.get(url('event_task_object_rows'), params).context['rows']
        self.assertEqual([(row['title'].value(), row['linked']) for row in rows],
                         [(device.name, device), ('Cooling unit', None)])
        # Rows already in the form are skipped.
        params.update({'task__n1__object': rows[0]['object'].value(), 'task__n2__title': 'Cooling unit'})
        self.assertEqual(self.client.get(url('event_task_object_rows'), params).context['rows'], [])

        # Saving keeps the link, and the list style.
        response = self.post_form([('n1', device.name, '', '')], task__n1__object=rows[0]['object'].value(),
                                  task_list='ordered')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.event.tasks.get().object, device)
        self.event.refresh_from_db()
        self.assertEqual(self.event.task_list, 'ordered')

        # Forced order: tasks after an open one wait; a done one is locked once a later one moved on.
        from ..views import task_order_blocked
        self.event.tasks_in_order = True
        tasks = [EventTask(pk=pk) for pk in (1, 2, 3, 4)]
        self.assertEqual(task_order_blocked(self.event, tasks, done={1, 2}, active={1, 2, 3}), ({4}, {1, 2}))

    def test_ticks_are_per_occurrence_and_by_editor_or_assignee(self):
        helper, other = make_user('helper'), make_user('other')
        task = EventTask.objects.create(event=self.event, title='Back up config', assignee=helper)
        first = self.event.start
        second = first + timedelta(weeks=1)

        # Ticked for the first occurrence only.
        response = self.client.post(url('event_task_done', self.event.pk, task.pk),
                                    {'occurrence': first.isoformat(), 'done': '1'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(list(TaskCompletion.objects.values_list('occurrence', 'done_by')), [(first, self.admin.pk)])
        page = self.client.get(self.event.get_absolute_url())
        self.assertEqual(page.context['tasks_done'], 1)

        # The assignee may tick it for the next one; someone else who may only view may not.
        for user in (helper, other):
            grant(user, ['view'])
        self.client.force_login(other)
        response = self.client.post(url('event_task_done', self.event.pk, task.pk),
                                    {'occurrence': second.isoformat(), 'done': '1'})
        self.assertEqual(response.status_code, 403)
        self.client.force_login(helper)
        self.client.post(url('event_task_done', self.event.pk, task.pk),
                         {'occurrence': second.isoformat(), 'done': '1'})
        self.assertEqual(TaskCompletion.objects.count(), 2)

        # Started, then done, then taken back to in progress.
        self.client.force_login(self.admin)
        task_two = EventTask.objects.create(event=self.event, title='Upgrade')
        for action in ('start', 'done', 'undo'):
            self.client.post(url('event_task_done', self.event.pk, task_two.pk),
                             {'occurrence': first.isoformat(), 'action': action})
        progress = TaskCompletion.objects.get(task=task_two)
        self.assertEqual((progress.started_by, progress.is_done), (self.admin, False))
        progress.delete()
        self.client.force_login(helper)

        # Unticking removes it; a time that is no occurrence is not found.
        self.client.post(url('event_task_done', self.event.pk, task.pk), {'occurrence': second.isoformat()})
        self.assertEqual(TaskCompletion.objects.count(), 1)
        response = self.client.post(url('event_task_done', self.event.pk, task.pk),
                                    {'occurrence': (first + timedelta(hours=1)).isoformat(), 'done': '1'})
        self.assertEqual(response.status_code, 404)

    def test_press_on_an_outdated_page_changes_nothing(self):
        # Another user started the task after this page was loaded (it still shows "none").
        other = make_user('other')
        task = EventTask.objects.create(event=self.event, title='Swap PSU')
        occurrence = self.event.start.isoformat()
        TaskCompletion.objects.create(task=task, occurrence=self.event.start, started_by=other,
                                      started_at=timezone.now())
        response = self.client.post(url('event_task_done', self.event.pk, task.pk),
                                    {'occurrence': occurrence, 'action': 'start', 'shown': 'none'},
                                    HTTP_HX_REQUEST='true')
        self.assertContains(response, 'already started by other')

        # Done meanwhile: an undo from a page still showing it in progress keeps it done.
        completion = TaskCompletion.objects.get(task=task)
        completion.done_by, completion.done_at = other, timezone.now()
        completion.save()
        self.client.post(url('event_task_done', self.event.pk, task.pk),
                         {'occurrence': occurrence, 'action': 'undo', 'shown': 'started'})
        self.assertTrue(TaskCompletion.objects.get(task=task).is_done)


class StaleFormTests(TestCase):
    """An edit form opened before someone else changed the event can't undo their work."""

    def setUp(self):
        self.admin = make_user('admin', is_superuser=True)
        self.client.force_login(self.admin)
        self.event = make_event(owner=self.admin, hours_from_now=2)

    def post(self, loaded_at):
        start = timezone.localtime(self.event.start).strftime('%Y-%m-%d %H:%M:%S')
        return self.client.post(url('event_edit', self.event.pk), {
            'title': 'New title', 'event_type': self.event.event_type.pk, 'status': 'planned', 'impact': 'none',
            'start': start, 'event_owner': self.admin.pk, 'tasks_shown': '1', 'loaded_at': loaded_at,
        })

    def test_tasks_added_meanwhile_are_kept(self):
        loaded_at = self.client.get(url('event_edit', self.event.pk)).context['form'].initial['loaded_at']
        task = EventTask.objects.create(event=self.event, title='Added on the event page')
        self.assertEqual(self.post(loaded_at).status_code, 302)
        self.assertTrue(EventTask.objects.filter(pk=task.pk).exists())

    def test_event_changed_meanwhile_is_refused(self):
        loaded_at = self.client.get(url('event_edit', self.event.pk)).context['form'].initial['loaded_at']
        self.event.snapshot()
        self.event.status = 'cancelled'
        self.event.save()
        response = self.post(loaded_at)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Reload the page', str(response.context['form'].non_field_errors()))
        self.assertEqual(self.event.__class__.objects.get(pk=self.event.pk).status, 'cancelled')


class TaskOrderAPITests(TestCase):
    def test_api_keeps_forced_order(self):
        admin = make_user('admin', is_superuser=True)
        self.client.force_login(admin)
        event = make_event(owner=admin, hours_from_now=2, tasks_in_order=True)
        first = EventTask.objects.create(event=event, title='One', position=1)
        second = EventTask.objects.create(event=event, title='Two', position=2)
        api = reverse('plugins-api:netbox_calendar-api:taskcompletion-list')
        post = lambda task: self.client.post(  # noqa: E731
            api, {'task': task.pk}, content_type='application/json', HTTP_ACCEPT='application/json',
        )
        self.assertEqual(post(second).status_code, 400)
        self.assertEqual(post(first).status_code, 201)
        self.assertEqual(post(second).status_code, 201)
        # The first can't be taken back once the second is done.
        done = TaskCompletion.objects.get(task=first)
        response = self.client.delete(f'{api}{done.pk}/', HTTP_ACCEPT='application/json')
        self.assertEqual(response.status_code, 400)
