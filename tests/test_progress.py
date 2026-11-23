import io
import json
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from softwarefactory.progress import run_with_progress
from softwarefactory.storage import Store
from softwarefactory.terminal import elapsed


class ProgressTest(unittest.TestCase):
    def test_worker_tree_visible_before_completion_in_plain_and_ansi_terminals(self):
        for term in ('xterm-256color', 'dumb'):
            with self.subTest(term=term), tempfile.TemporaryDirectory() as root:
                visible = threading.Event()

                class Terminal(io.StringIO):
                    def isatty(self):
                        return True

                    def flush(self):
                        if 'PID 42' in self.getvalue():
                            visible.set()

                terminal = Terminal()
                store = Store(root)
                job = store.submit('app', '1', 'Demande', {}, 'abc', None)
                factory = Mock(store=store)

                def run(key):
                    with store.claim(key):
                        store.record(key, 'running', '1', state='running')
                        store.record(key, 'worker_started', 'interface')
                        store.record(key, 'agent_spawned', json.dumps(dict(role='worker', task='interface', pid=42)))
                        self.assertTrue(visible.wait(3))
                        store.record(key, 'agent_exited', json.dumps(dict(role='worker', task='interface', state='done')))
                        store.record(key, 'verified', 'abc', state='verified')
                    return {'state': 'verified'}

                factory.run.side_effect = run
                with patch('sys.stderr', terminal), patch.dict('os.environ', TERM=term):
                    self.assertEqual({'state': 'verified'}, run_with_progress(factory, job))
                self.assertIn('Worker · interface terminé', terminal.getvalue())
                self.assertEqual(term != 'dumb', '\x1b[?1049l' in terminal.getvalue())

    def test_elapsed_uses_recorded_agent_runtime(self):
        self.assertEqual('0:10', elapsed(dict(start='2026-11-23T12:00:00Z', end='2026-11-23T12:00:10Z', state='done')))
