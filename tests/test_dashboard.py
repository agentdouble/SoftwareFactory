import json
import tempfile
import unittest
from pathlib import Path

from softwarefactory.monitor import agent_runs, snapshot
from softwarefactory.storage import Store


class DashboardTest(unittest.TestCase):
    def test_legacy_clarification_retry_and_missing_start_times(self):
        entries = [('running', '1'), ('question', 'Sur quelle plateforme ?'), ('answer', 'Web'),
                   ('running', '1'), ('planned', 'ui'), ('worker_started', 'ui'),
                   ('worker_finished', json.dumps(['ui', 'abc', ['index.html']])), ('retry', 'Test en échec'),
                   ('running', '2'), ('worker_started', 'ui'), ('interrupted', 'Arrêt')]
        events = [dict(seq=i, kind=kind, detail=detail, time=str(i)) for i, (kind, detail) in enumerate(entries)]
        runs = agent_runs(events, 'retry', {})
        self.assertEqual(['1', '1', '2'], [r['attempt'] for r in runs])
        first, second, third = [r['agents'] for r in runs]
        self.assertEqual(('coordinator', None, 'done'), (first[0]['role'], first[0]['start'], first[0]['state']))
        self.assertEqual(['coordinator', 'worker'], [agent['role'] for agent in second])
        self.assertEqual([('worker', 'stopped')], [(agent['role'], agent['state']) for agent in third])

    def test_active_workers_survive_independent_exit_and_stale_lock(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(Path(root))
            self.assertEqual({'jobs': [], 'job': None}, snapshot(store))
            job = store.submit('app', '1', 'Demande', {}, 'abc', None)
            store.submit('app', '2', 'Plus récente', {}, 'abc', None)
            with store.claim(job):
                store.record(job, 'running', '1', state='running')
                for name, pid in [('api', 12), ('web', 34)]:
                    store.record(job, 'worker_started', name)
                    store.record(job, 'agent_spawned', json.dumps(dict(role='worker', task=name, pid=pid)))
                store.record(job, 'agent_exited', json.dumps(dict(role='worker', task='api', state='done')))
                view = snapshot(store)['job']
                self.assertEqual(job, view['id'])
                agents = view['runs'][0]['agents']
                self.assertEqual([(12, 'done'), (34, 'working')], [(a['pid'], a['state']) for a in agents])
            view = snapshot(store, job)['job']
            self.assertEqual('interrupted', view['state'])
            self.assertEqual(['done', 'stopped'], [a['state'] for a in view['runs'][0]['agents']])
