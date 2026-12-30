"""Regression tests for reading streak calculation beyond the 30-day window."""
from datetime import datetime, timedelta, timezone
import unittest

import db as db_mod
import stats as stats_mod


def _utc_day_ts(day):
    return int(datetime(day.year, day.month, day.day, 12, 0, tzinfo=timezone.utc).timestamp())


class StatsStreakTests(unittest.TestCase):
    def setUp(self):
        self.conn = db_mod.initialize(':memory:')
        self.today = datetime.now(timezone.utc).date()

    def tearDown(self):
        self.conn.close()

    def _seed_days(self, offsets, duration=120, device='tablet'):
        events = [
            {
                'book_key': 'book-1',
                'page': 1,
                'start_time': _utc_day_ts(self.today - timedelta(days=offset)),
                'duration': duration,
            }
            for offset in offsets
        ]
        stats_mod.ingest_stats(self.conn, {'device': device, 'page_events': events})

    def test_45_day_streak_not_capped_by_30_day_window(self):
        self._seed_days(range(45))

        summary = stats_mod.get_stats_summary(self.conn, days=30)
        self.assertEqual(len(summary['daily']), 30)
        self.assertEqual(summary['streak_days'], 45)

        summary_dev = stats_mod.get_stats_summary(self.conn, days=30, device='tablet')
        self.assertEqual(summary_dev['streak_days'], 45)

        summary_other = stats_mod.get_stats_summary(self.conn, days=30, device='kindle')
        self.assertEqual(summary_other['streak_days'], 0)

    def test_gap_breaks_streak_beyond_window(self):
        # Active on days 0..34 and 36..44, missing day 35 -> streak must be 35.
        offsets = [d for d in range(45) if d != 35]
        self._seed_days(offsets)

        summary = stats_mod.get_stats_summary(self.conn, days=30)
        self.assertEqual(summary['streak_days'], 35)

    def test_zero_duration_events_excluded_from_streak(self):
        # Continuous 45 days except day 10 has only duration=0 -> streak must be 10.
        self._seed_days([d for d in range(45) if d != 10], duration=60)
        self._seed_days([10], duration=0)

        summary = stats_mod.get_stats_summary(self.conn, days=30)
        self.assertEqual(summary['streak_days'], 10)


if __name__ == '__main__':
    unittest.main()
