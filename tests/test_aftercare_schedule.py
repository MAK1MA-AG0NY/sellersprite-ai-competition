import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, call

from aftercare_bridge import SHANGHAI, schedule_info, tick, writer


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.now = datetime(2026, 12, 23, 8, 30, tzinfo=SHANGHAI)
        self.tasks = dict(auto_collect=True, collect_at='08:30')
        self.api = Mock()
        self.api.load.return_value = ({'tasks': self.tasks}, {'state': self.state})
        self.api.run_collect.return_value = {'ok': True}
        self.api.generate_all.return_value = self.api.warm_translate.return_value = 0

    def test_once_then_next_day_catchup(self):
        tick(self.api, self.now - timedelta(seconds=1))
        self.api.run_collect.assert_not_called()
        tick(self.api, self.now)
        tick(self.api, self.now + timedelta(minutes=1))
        self.api.run_collect.assert_called_once()
        self.api.generate_all.assert_called_once_with('US')
        self.api.warm_translate.assert_called_once_with('US')
        tick(self.api, self.now + timedelta(hours=27))
        self.assertEqual(self.api.run_collect.call_count, 2)

    def test_disabled_and_busy(self):
        self.tasks['auto_collect'] = False
        tick(self.api, self.now)
        self.tasks['auto_collect'] = True
        with writer(self.state):
            tick(self.api, self.now)
        self.api.run_collect.assert_not_called()

    def test_failed_collection_stops(self):
        self.api.run_collect.return_value = {'ok': False}
        tick(self.api, self.now)
        tick(self.api, self.now)
        self.assertEqual(self.api.run_collect.call_count, 2)
        self.api.generate_all.assert_not_called()
        self.assertEqual(schedule_info(self.api)['last']['status'], 'error')

    def test_retry_partial(self):
        self.api.generate_all.side_effect = [1, 0]
        tick(self.api, self.now)
        self.assertEqual(self.api.generate_all.call_args_list, [call('US'), call('US')])
        self.assertEqual(schedule_info(self.api)['last']['status'], 'success')
