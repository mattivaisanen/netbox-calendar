from io import StringIO

from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase

from extras.models import Dashboard, Notification

from ..models import Event, FeedToken
from ..widgets import UpcomingEventsWidget
from .utils import make_event, make_user


class PrepareUninstallTests(TestCase):
    def test_removes_rows_and_widget(self):
        user = make_user('someone')
        event = make_event(owner=user)
        Notification.objects.create(
            user=user, object_type=ContentType.objects.get_for_model(Event), object_id=event.pk,
            event_type='netbox_calendar.scheduled',
        )
        dashboard = Dashboard.objects.create(user=user, layout=[], config={})
        dashboard.add_widget(UpcomingEventsWidget(), x=0, y=0)
        dashboard.save()

        out = StringIO()
        call_command('prepare_calendar_uninstall', dry_run=True, stdout=out)
        self.assertIn('1 notifications', out.getvalue())
        self.assertTrue(Notification.objects.exists())

        call_command('prepare_calendar_uninstall', interactive=False, stdout=StringIO())
        self.assertFalse(Notification.objects.exists())
        dashboard.refresh_from_db()
        self.assertEqual(dashboard.config, {})
        self.assertTrue(Event.objects.filter(pk=event.pk).exists())

    def test_tables_can_be_removed_with_a_feed(self):
        FeedToken.objects.create(user=make_user('someone'), token_hash='hash', token_encrypted='encrypted')
        # Run the waiting foreign key checks now: PostgreSQL won't alter a table that has any.
        with connection.cursor() as cursor:
            cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')
        # Back past 0009, which can't restore the clear text token. Undone with the test's transaction.
        MigrationExecutor(connection).migrate([('netbox_calendar', '0008_remove_orphan_journal_entries')])
        with connection.cursor() as cursor:
            cursor.execute('SELECT count(*) FROM netbox_calendar_feedtoken')
            self.assertEqual(cursor.fetchone()[0], 0)
