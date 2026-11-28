import io
import json
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from softwarefactory.events import event_message
from softwarefactory.monitor import snapshot
from softwarefactory.progress import run_with_progress
from softwarefactory.storage import Store
from softwarefactory.terminal import elapsed, frame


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

    def _record_common_attempt(self, store, job, candidate):
        plan = {
            'tasks': [{'id': 'interface', 'depends_on': [], 'instructions': 'Mettre à jour le rendu'}],
            'criteria': ['affichage conforme'],
            'checks': [],
        }
        store.record(job, 'running', '1', state='running', attempt=1)
        store.record(job, 'coordinator_started')
        store.record(job, 'planned', 'interface', plan=json.dumps(plan))
        store.record(job, 'worker_started', 'interface')
        store.record(job, 'agent_spawned', json.dumps(dict(role='worker', task='interface', pid=42)))
        store.record(job, 'agent_exited', json.dumps(dict(role='worker', task='interface', state='done')))
        store.record(job, 'worker_finished', json.dumps(['interface', candidate, ['softwarefactory/monitor.py']]))
        store.record(job, 'integrated', candidate, candidate=candidate)

    def test_review_skipped_and_review_enabled_display(self):
        candidate = 'abc123456789'
        self.assertEqual(
            'Vérificateur désactivé · revue ignorée',
            event_message({'kind': 'review_skipped', 'detail': candidate}),
        )
        with tempfile.TemporaryDirectory() as root:
            store = Store(root)

            skipped = store.submit('app', 'skipped-1', 'Demande sans vérificateur', {'disabled_agents': ['reviewer']}, 'base123', None)
            self._record_common_attempt(store, skipped, candidate)
            store.record(skipped, 'review_skipped', candidate)
            store.record(skipped, 'verified', candidate, state='verified')

            skipped_view = snapshot(store, skipped)['job']
            skipped_agents = skipped_view['runs'][-1]['agents']
            self.assertEqual(['coordinator', 'worker'], [a['role'] for a in skipped_agents])
            self.assertEqual(
                [('', 'done', None), ('interface', 'done', 42)],
                [(a['task'], a['state'], a['pid']) for a in skipped_agents],
            )
            skipped_lines = frame(skipped_view)
            skipped_tree_rows = [line for line in skipped_lines if line.startswith(('├─', '└─'))]
            self.assertEqual(2, len(skipped_tree_rows))
            self.assertFalse(any('Vérificateur' in row for row in skipped_tree_rows))
            skipped_journal_texts = [entry['text'] for entry in skipped_view['journal']]
            self.assertIn('Vérificateur désactivé · revue ignorée', skipped_journal_texts)

            reviewed = store.submit('app', 'reviewed-1', 'Demande avec vérificateur', {}, 'base123', None)
            self._record_common_attempt(store, reviewed, candidate)
            store.record(reviewed, 'review_started', candidate)
            store.record(reviewed, 'agent_spawned', json.dumps(dict(role='reviewer', task='', pid=43)))
            store.record(reviewed, 'agent_exited', json.dumps(dict(role='reviewer', task='', state='done')))
            store.record(reviewed, 'verified', candidate, state='verified')

            reviewed_view = snapshot(store, reviewed)['job']
            reviewed_agents = reviewed_view['runs'][-1]['agents']
            self.assertEqual(['coordinator', 'worker', 'reviewer'], [a['role'] for a in reviewed_agents])
            self.assertEqual(('done', 43), (reviewed_agents[-1]['state'], reviewed_agents[-1]['pid']))
            reviewed_lines = frame(reviewed_view)
            reviewer_rows = [
                line for line in reviewed_lines
                if line.startswith(('├─', '└─')) and 'Vérificateur' in line
            ]
            self.assertEqual(1, len(reviewer_rows))
            self.assertIn('terminé', reviewer_rows[0])
            self.assertIn('PID 43', reviewer_rows[0])
            self.assertNotIn(
                'Vérificateur désactivé · revue ignorée',
                [entry['text'] for entry in reviewed_view['journal']],
            )

    def test_verified_marks_existing_reviewer_done_without_creating_missing_node(self):
        candidate = 'def987654321'
        with tempfile.TemporaryDirectory() as root:
            store = Store(root)
            job = store.submit('app', 'legacy-review', 'Demande revue simple', {}, 'base123', None)
            self._record_common_attempt(store, job, candidate)
            store.record(job, 'review_started', candidate)
            store.record(job, 'verified', candidate, state='verified')

            view = snapshot(store, job)['job']
            agents = view['runs'][-1]['agents']
            self.assertEqual(['coordinator', 'worker', 'reviewer'], [a['role'] for a in agents])
            self.assertEqual('done', agents[-1]['state'])
            self.assertIsNotNone(agents[-1]['end'])
