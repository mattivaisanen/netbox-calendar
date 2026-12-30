from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone

from .. import recurrence
from ..models import Event, EventType, OccurrenceChange, all_day_bounds, ended_ids

ZONE = ZoneInfo('Europe/Helsinki')


def local(*args):
    return datetime(*args, tzinfo=ZONE)


@override_settings(TIME_ZONE='Europe/Helsinki')
class RuleTests(TestCase):
    def test_simple_rules_round_trip(self):
        start = local(2026, 3, 10, 10, 0)  # The 2nd Tuesday of March
        cases = [
            (recurrence.DAILY, {'interval': 2, 'until': date(2026, 12, 31)}),
            (recurrence.WEEKLY, {'weekdays': ['MO', 'WE']}),
            (recurrence.MONTHLY_DATE, {}),
            (recurrence.MONTHLY_WEEKDAY, {}),
            (recurrence.YEARLY, {'count': 5}),
        ]
        for kind, fields in cases:
            with self.subTest(kind=kind):
                text = recurrence.build(kind, start, **fields)
                parsed = recurrence.parse_simple(text, start)
                self.assertEqual(parsed['kind'], kind)
                for name, value in fields.items():
                    self.assertEqual(parsed[name], value)

    def test_monthly_weekday(self):
        self.assertEqual(
            recurrence.build(recurrence.MONTHLY_WEEKDAY, local(2026, 3, 10, 10, 0)), 'FREQ=MONTHLY;BYDAY=2TU',
        )
        # The 5th Tuesday of a month is its last one.
        last = local(2026, 3, 31, 10, 0)
        self.assertEqual(recurrence.build(recurrence.MONTHLY_WEEKDAY, last), 'FREQ=MONTHLY;BYDAY=-1TU')
        self.assertEqual(recurrence.describe('FREQ=MONTHLY;BYDAY=-1TU', last), 'Every month on the last Tuesday')

    def test_monthly_on_day_31_keeps_short_months(self):
        start = local(2026, 1, 31, 10, 0)
        text = recurrence.build(recurrence.MONTHLY_DATE, start)
        self.assertEqual(recurrence.parse_simple(text, start)['kind'], recurrence.MONTHLY_DATE)
        event = Event(start=start, end=start + timedelta(hours=1), rrule=text)
        days = [o.start.date() for o in recurrence.occurrences(event, start, local(2026, 5, 1))]
        self.assertEqual(days, [date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31), date(2026, 4, 30)])
        self.assertIn('last day', recurrence.describe(text, start))

    def test_other_rules_are_custom(self):
        start = local(2026, 3, 10, 10, 0)
        self.assertEqual(recurrence.parse_simple('FREQ=MONTHLY;BYMONTHDAY=1,15', start), {'kind': recurrence.CUSTOM})
        self.assertEqual(recurrence.describe('FREQ=MONTHLY;BYMONTHDAY=1,15', start), 'FREQ=MONTHLY;BYMONTHDAY=1,15')

    def test_summary_is_short(self):
        # Table rows: no end, short day names, custom rules named by frequency.
        start = local(2026, 3, 10, 10, 0)
        cases = [
            ('FREQ=DAILY;INTERVAL=3', 'Every 3 days'),
            ('FREQ=WEEKLY;BYDAY=MO,TH;COUNT=40', 'Weekly Mon, Thu'),
            ('FREQ=MONTHLY;BYDAY=2TU', 'Monthly 2nd Tue'),
            ('FREQ=YEARLY;INTERVAL=2', 'Every 2 years 10 Mar'),
            ('FREQ=MONTHLY;BYMONTHDAY=1,15', 'Monthly (custom)'),
        ]
        for text, words in cases:
            with self.subTest(text=text):
                self.assertEqual(recurrence.summary(text, start), words)

    def test_normalize(self):
        start = local(2026, 3, 10, 10, 0)
        self.assertEqual(recurrence.normalize('RRULE:freq=weekly', start), 'FREQ=WEEKLY')
        # A local end date becomes the end of that day in UTC.
        self.assertEqual(
            recurrence.normalize('FREQ=DAILY;UNTIL=20260320', start), 'FREQ=DAILY;UNTIL=20260320T215959Z',
        )
        too_long = ('FREQ=HOURLY;UNTIL=20360101', f'FREQ=DAILY;COUNT={recurrence.MAX_SERIES + 1}')
        for bad in ('FREQ=SECONDLY', 'FREQ=DAILY;COUNT=2;UNTIL=20260320', 'FREQ=DAILY;UNTIL=20260101', 'nonsense',
                    'FREQ=WEEKLY;BYDAY=WE',  # 2026-03-10 is a Tuesday: the start is off the rule.
                    *too_long):
            with self.subTest(rule=bad), self.assertRaises(ValueError):
                recurrence.normalize(bad, start)


@override_settings(TIME_ZONE='Europe/Helsinki')
class DaylightSavingTests(TestCase):
    def test_occurrences_keep_the_clock_span_of_the_first(self):
        # A week of whole days across the end of summer time (25 Oct 2026), every 4 weeks.
        event = Event(start=local(2026, 10, 19), end=local(2026, 10, 26), all_day=True, rrule='FREQ=WEEKLY;INTERVAL=4')
        second = recurrence.occurrences(event, local(2026, 11, 1), local(2026, 12, 1))[0]
        self.assertEqual((second.start, second.end), (local(2026, 11, 16), local(2026, 11, 23)))
        # A night shift across the change stays 22:00 to 06:00.
        event = Event(start=local(2026, 10, 24, 22), end=local(2026, 10, 25, 6), rrule='FREQ=WEEKLY')
        second = recurrence.occurrences(event, local(2026, 10, 26), local(2026, 11, 2))[0]
        self.assertEqual(timezone.localtime(second.end), local(2026, 11, 1, 6))

    def test_task_times_follow_the_clock(self):
        # A task one day after a 09:00 start is at 09:00 the next day, across the change too.
        self.assertEqual(recurrence.wall_add(local(2026, 10, 24, 9), 1440), local(2026, 10, 25, 9))
        self.assertEqual(recurrence.wall_minutes(local(2026, 10, 24, 9), local(2026, 10, 25, 9)), 1440)


@override_settings(TIME_ZONE='Europe/Helsinki')
class OccurrenceTests(TestCase):
    def _event(self, start, rrule, **fields):
        return Event(
            title='Patch', event_type=EventType.objects.get(slug='upgrade'),
            start=start, end=start + timedelta(hours=2), rrule=rrule, **fields,
        )

    def test_wall_clock_kept_over_daylight_saving(self):
        event = self._event(local(2026, 10, 20, 9, 0), 'FREQ=WEEKLY')
        found = event.occurrences(local(2026, 10, 1), local(2026, 11, 5))
        self.assertEqual([item.start.astimezone(ZONE).hour for item in found], [9, 9, 9])
        self.assertEqual([item.start.date() for item in found], [date(2026, 10, 20), date(2026, 10, 27),
                                                                 date(2026, 11, 3)])

    def test_running_occurrence_overlapping_the_window_is_included(self):
        event = self._event(local(2026, 1, 5, 9, 0), 'FREQ=DAILY;COUNT=3')
        found = event.occurrences(local(2026, 1, 6, 10, 0), local(2026, 1, 6, 12, 0))
        self.assertEqual([item.start for item in found], [local(2026, 1, 6, 9, 0)])

    def test_skipped_occurrences_are_left_out(self):
        event = self._event(local(2026, 1, 5, 9, 0), 'FREQ=DAILY;COUNT=3')
        event.save()
        OccurrenceChange.objects.create(event=event, original_start=local(2026, 1, 6, 9, 0), reason='Holiday')
        found = event.occurrences(local(2026, 1, 1), local(2026, 2, 1))
        self.assertEqual([item.start.day for item in found], [5, 7])

    def test_moved_occurrence_is_at_its_new_time(self):
        event = self._event(local(2026, 1, 5, 9, 0), 'FREQ=DAILY;COUNT=3')
        event.save()
        OccurrenceChange.objects.create(
            event=event, original_start=local(2026, 1, 5, 9, 0),
            start=local(2026, 1, 8, 13, 0), end=local(2026, 1, 8, 14, 0), reason='Vendor late',
        )
        found = event.occurrences(local(2026, 1, 1), local(2026, 2, 1))
        self.assertEqual([item.start for item in found], [
            local(2026, 1, 6, 9, 0), local(2026, 1, 7, 9, 0), local(2026, 1, 8, 13, 0),
        ])
        self.assertTrue(found[-1].is_moved)
        self.assertTrue(found[-1].is_first)
        self.assertEqual(found[-1].original_start, local(2026, 1, 5, 9, 0))
        # Found by its new time, not its old one.
        self.assertEqual(event.occurrences(local(2026, 1, 5), local(2026, 1, 5, 23, 0)), [])

    def test_change_off_the_rule_is_ignored(self):
        event = self._event(local(2026, 1, 5, 9, 0), 'FREQ=DAILY;COUNT=3')
        event.save()
        change = OccurrenceChange(event=event, original_start=local(2026, 1, 5, 10, 0), reason='Typo')
        with self.assertRaises(ValidationError):
            change.full_clean()
        change.save()
        self.assertEqual(len(event.occurrences(local(2026, 1, 1), local(2026, 2, 1))), 3)

    def test_occurrence_cannot_move_before_the_series(self):
        event = self._event(local(2026, 1, 5, 9, 0), 'FREQ=DAILY;COUNT=3')
        event.save()
        change = OccurrenceChange(
            event=event, original_start=local(2026, 1, 6, 9, 0), reason='Earlier',
            start=local(2026, 1, 4, 9, 0), end=local(2026, 1, 4, 10, 0),
        )
        with self.assertRaises(ValidationError):
            change.full_clean()

    def test_series_start_cannot_pass_a_moved_occurrence(self):
        event = self._event(local(2027, 1, 4, 9, 0), 'FREQ=WEEKLY')
        event.save()
        OccurrenceChange.objects.create(
            event=event, original_start=local(2027, 1, 18, 9, 0), reason='Earlier',
            start=local(2027, 1, 6, 9, 0), end=local(2027, 1, 6, 11, 0),
        )
        event.start, event.end = local(2027, 1, 11, 9, 0), local(2027, 1, 11, 11, 0)
        with self.assertRaisesMessage(ValidationError, '2027-01-18 09:00'):
            event.full_clean()

    def test_single_event(self):
        event = self._event(local(2026, 1, 5, 9, 0), '')
        self.assertEqual(len(event.occurrences(local(2026, 1, 5, 10, 0), local(2026, 1, 6))), 1)
        self.assertEqual(event.occurrences(local(2026, 1, 6), local(2026, 1, 7)), [])

    def test_shown_occurrence(self):
        # A series with no end shows its next occurrence, and is never over.
        endless = self._event(local(2026, 1, 5, 9, 0), 'FREQ=WEEKLY')
        endless.save()
        now = local(2026, 3, 1, 12, 0)
        self.assertTrue(endless.is_endless)
        self.assertEqual(endless.shown_occurrence(now).start, local(2026, 3, 2, 9, 0))
        # A series that has ended shows its last occurrence.
        ended = self._event(local(2026, 1, 5, 9, 0), 'FREQ=DAILY;COUNT=3')
        ended.save()
        self.assertFalse(ended.is_endless)
        self.assertEqual(ended.shown_occurrence(now).start, local(2026, 1, 7, 9, 0))
        self.assertEqual(ended_ids(Event.objects.all(), now), {ended.pk})

    def test_all_day_bounds(self):
        start, end = all_day_bounds(local(2026, 3, 10, 14, 0), local(2026, 3, 11, 12, 0))
        self.assertEqual((start, end), (local(2026, 3, 10), local(2026, 3, 12)))
        # Bounds already on midnights stay as they are.
        self.assertEqual(all_day_bounds(start, end), (start, end))

    def test_clean_checks_rule_and_times(self):
        event = self._event(local(2026, 1, 5, 9, 0), 'FREQ=YEARLY;COUNT=2;UNTIL=20270101')
        with self.assertRaises(ValidationError) as caught:
            event.clean()
        self.assertIn('rrule', caught.exception.message_dict)
        event = self._event(local(2026, 1, 5, 9, 0), '')
        event.end = event.start
        with self.assertRaises(ValidationError):
            event.clean()
