import fcntl
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from prompt_toolkit.utils import get_cwidth

from softwarefactory import merge_queue
from softwarefactory.activity import activity_line, project_activity
from softwarefactory.storage import Store


class ActivityTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        repo = Path(folder.name) / 'app'
        self.store = Store(Path(folder.name) / 'state')
        self.job = self.store.submit('app', '1', 'Paiement', {'repo': str(repo)}, 'abc', None)
        self.desk = SimpleNamespace(
            store=self.store, repo=repo, project='app', job=self.job, queue=[], slug='org/app'
        )

    def record(self, kind, detail='', **updates):
        self.store.record(self.job, kind, detail, **updates)

    def test_workers_phases_and_interruption(self):
        plan = {
            'tasks': [
                dict(id='button', instructions='Renomme le bouton'),
                dict(id='cart', instructions='Teste le panier'),
            ]
        }
        with self.store.claim(self.job):
            self.record('running', '1', state='running', plan=json.dumps(plan))
            self.record('coordinator_started')
            self.assertEqual(['Coordinateur · prépare le plan'], project_activity(self.desk))
            self.record('planned', 'button, cart')
            self.record('worker_started', 'button')
            self.record('worker_started', 'cart')
            self.assertEqual(['Agent · Renomme le bouton', 'Agent · Teste le panier'], project_activity(self.desk))
            self.record('agent_exited', json.dumps(dict(role='worker', task='button', state='done')))
            self.assertEqual(['Agent · Teste le panier'], project_activity(self.desk))
            self.record('worker_finished', json.dumps(['cart', 'sha', ['cart.py']]))
            self.record('integrated', 'sha')
            self.record('check_started', json.dumps(['sha', ['/bin/pytest', '-q'], 'test.log']))
            self.assertEqual(['Tests · pytest'], project_activity(self.desk))
            self.record('review_started', 'sha')
            self.assertEqual(['Vérificateur · relit le candidat'], project_activity(self.desk))
        self.assertEqual([], project_activity(self.desk))

    def test_live_sources_are_scoped_and_release_without_a_completion_event(self):
        root = self.store.directory(self.job)
        with (root / 'conversation.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(['Coordinateur · prépare sa réponse'], project_activity(self.desk))
        self.assertEqual([], project_activity(self.desk))
        self.desk.queue = [dict(number=4, state='working')]
        merge_root = merge_queue.directory(self.store, self.desk.slug)
        merge_root.mkdir(parents=True)
        with (merge_root / 'lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(['Fusion · PR #4'], project_activity(self.desk))
        self.assertEqual([], project_activity(self.desk))
        with self.store.claim(self.job):
            self.record('running', '1', state='running')
            self.record('worker_started', 'libelles')
            self.desk.job = None
            self.assertEqual(['Agent · libelles'], project_activity(self.desk))
            self.desk.project = 'autre'
            self.assertEqual([], project_activity(self.desk))

    def test_repeated_review_and_retry_ignore_previous_agents(self):
        with self.store.claim(self.job):
            self.record('running', '1', state='running')
            role = dict(role='design-reviewer', task='')
            self.record('agent_spawned', json.dumps(dict(role, pid=10)))
            self.record('agent_exited', json.dumps(dict(role, state='done')))
            self.record('agent_spawned', json.dumps(dict(role, pid=11)))
            self.assertEqual(['Revue design · examine les captures'], project_activity(self.desk))
            self.record('retry', 'build')
            self.record('running', '2', state='running')
            self.record('worker_started', 'styles')
            self.assertEqual(['Agent · styles'], project_activity(self.desk))
            self.record('question', 'Garder ?', state='clarify')
            self.assertEqual([], project_activity(self.desk))

    def test_animation_keeps_tasks_readable_on_a_single_line(self):
        actions = ['Agent · Vérifie le panier', 'Agent · Prépare le règlement']
        first = activity_line(actions, 80, 0)
        second = activity_line(actions, 80, 0.2)
        self.assertNotEqual(first[0], second[0])
        self.assertEqual(first[1:], second[1:])
        self.assertIn(actions[1], first)
        self.assertIn('1/2 Agent · Vérifie', activity_line(actions, 24, 0))
        self.assertIn('2/2 Agent · Prépare', activity_line(actions, 24, 3))
        for width in range(1, 26):
            self.assertLessEqual(get_cwidth(activity_line(['Agent · 調整畫面 ' * 3], width, 0)), width)
        self.assertEqual('', activity_line([], 20, 0))
