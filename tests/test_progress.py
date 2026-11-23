import io
import threading
import unittest
from unittest.mock import Mock, patch

from softwarefactory.progress import report_progress, run_with_progress


class ProgressTest(unittest.TestCase):
    def test_events_are_visible_while_the_agent_is_still_running(self):
        visible = threading.Event()

        class Terminal(io.StringIO):
            def isatty(self):
                return True

            def flush(self):
                visible.set()

        terminal = Terminal()
        factory = Mock()
        event = {'seq': 8, 'kind': 'coordinator_started', 'detail': ''}
        factory.store.events.side_effect = lambda job, after=None: (
            [{'seq': 7}] if after is None else [event] if after == 7 else [])

        def run(job):
            self.assertTrue(visible.wait(3))
            return {'state': 'verified'}

        factory.run.side_effect = run
        with patch('sys.stderr', terminal), patch.dict('os.environ', TERM='dumb'):
            self.assertEqual({'state': 'verified'}, run_with_progress(factory, 'job'))
        self.assertEqual(1, terminal.getvalue().count('Le coordinateur analyse'))

    def test_quiet_agent_gets_a_heartbeat(self):
        stopped = Mock()
        stopped.wait.side_effect = [False, True]
        store = Mock()
        store.events.return_value = []
        stream = io.StringIO()
        with patch('softwarefactory.progress.time.monotonic', side_effect=[0, 10, 11]):
            report_progress(store, 'job', 7, stopped, stream)
        self.assertIn('[10 s] Traitement en cours', stream.getvalue())
