import fcntl
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from softwarefactory import Factory, allocation, cli, kanban, unblocker
from softwarefactory.desk_state import Desk
from softwarefactory.desk_ui import Workspace
from softwarefactory.storage import Busy, FactoryError


def _init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '-q', '-b', 'main'], cwd=root, check=True)
    subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=root, check=True)
    subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=root, check=True)
    (root / 'README.md').write_text('# Demo\n', encoding='utf-8')
    subprocess.run(['git', 'add', '.'], cwd=root, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'init'], cwd=root, check=True)
    subprocess.run(['git', 'branch', 'dev'], cwd=root, check=True)
    subprocess.run(['git', 'branch', 'prod'], cwd=root, check=True)
    return root


class AllocationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name).resolve()
        self.home = base / 'home'
        self.repo_a = _init_repo(base / 'ProjetA')
        self.repo_b = _init_repo(base / 'ProjetB')
        self.board_file = base / 'kanban.json'
        self.factory = Factory(self.home)
        self.factory.register('ProjetA', self.repo_a)
        self.factory.register('ProjetB', self.repo_b)
        kanban.configure(self.factory.store, self.board_file)

    def test_cli_allocation_config_bounds_and_worker_propagation(self):
        p = cli.parser()
        initial = cli.dispatch(self.factory, p.parse_args(['allocation']))
        self.assertEqual(initial['tasks'], 2)
        self.assertEqual(initial['tasks_per_project'], 0)
        self.assertEqual(initial['workers'], 2)
        self.assertEqual(initial['unblockers'], 1)

        queued_job = self.factory.submit('ProjetB', 'Pending task', source='manual:q1')
        updated = cli.dispatch(
            self.factory,
            p.parse_args(['allocation', '--tasks', '6', '--per-project', '3', '--workers', '4', '--unblockers', '2', '--no-dispatch']),
        )
        self.assertEqual(updated['tasks'], 6)
        self.assertEqual(updated['tasks_per_project'], 3)
        self.assertEqual(updated['workers'], 4)
        self.assertEqual(updated['unblockers'], 2)

        # Propagated to registered project profiles and queued jobs
        self.assertEqual(self.factory.store.profile('ProjetB')['parallel'], 4)
        self.assertEqual(self.factory.store.job(queued_job)['profile']['parallel'], 4)
        self.assertEqual(unblocker.policy(self.factory.store)['max_parallel'], 2)
        self.assertEqual(kanban.config(self.factory.store)['max_parallel'], 6)
        self.assertEqual(kanban.config(self.factory.store)['max_parallel_per_project'], 3)

        # Also editable via `sf unblock policy --max-parallel`
        pol = cli.dispatch(self.factory, p.parse_args(['unblock', 'policy', '--max-parallel', '3']))
        self.assertEqual(pol['max_parallel'], 3)
        self.assertEqual(allocation.current(self.factory.store)['unblockers'], 3)

        # Validation rejects out-of-range values
        with self.assertRaises(FactoryError):
            allocation.configure(self.factory.store, tasks=0)
        with self.assertRaises(FactoryError):
            allocation.configure(self.factory.store, unblockers=99)

    def test_kanban_enforces_global_and_per_project_task_limits(self):
        allocation.configure(self.factory.store, tasks=6, tasks_per_project=2)

        # Create 3 Todo tickets for ProjetB and 2 for ProjetA
        doc = kanban.read_board(self.board_file)
        for idx in range(3):
            doc['tickets'].append(
                {
                    'id': f'TB-{idx}',
                    'title': f'ProjetB task {idx}',
                    'description': '',
                    'status': 'todo',
                    'project_name': 'ProjetB',
                    'project_path': str(self.repo_b),
                    'created_at': '2026-11-30T00:00:00Z',
                    'updated_at': '2026-11-30T00:00:00Z',
                }
            )
        for idx in range(2):
            doc['tickets'].append(
                {
                    'id': f'TA-{idx}',
                    'title': f'ProjetA task {idx}',
                    'description': '',
                    'status': 'todo',
                    'project_name': 'ProjetA',
                    'project_path': str(self.repo_a),
                    'created_at': '2026-11-30T00:00:00Z',
                    'updated_at': '2026-11-30T00:00:00Z',
                }
            )
        kanban.write_board(self.board_file, doc)

        launched = []
        kanban.sync_board(
            self.factory,
            kanban_file=self.board_file,
            launch=True,
            launcher=launched.append,
            merge_launcher=lambda r, s: None,
            ideas_launcher=lambda p: None,
            unblock_launcher=lambda j: None,
        )
        # 2 from ProjetB (capped by per-project=2) + 2 from ProjetA = 4 total
        launched_projects = [self.factory.store.job(jid)['project'] for jid in launched]
        self.assertEqual(launched_projects.count('ProjetB'), 2)
        self.assertEqual(launched_projects.count('ProjetA'), 2)

        after = {t['id']: t for t in kanban.read_board(self.board_file)['tickets']}
        self.assertEqual(after['TB-2']['status'], 'todo')
        self.assertIn('2/2 sur ProjetB', after['TB-2'].get('progress') or '')

    def test_parallel_unblockers_batch_dispatch_and_slot_locks(self):
        unblocker.policy(self.factory.store, enabled=True, max_parallel=2)
        j1 = self.factory.submit('ProjetB', 'Fail 1', source='manual:f1')
        j2 = self.factory.submit('ProjetB', 'Fail 2', source='manual:f2')
        j3 = self.factory.submit('ProjetA', 'Fail 3', source='manual:f3')
        for jid, msg in ((j1, 'err1'), (j2, 'err2'), (j3, 'err3')):
            self.factory.store.record(jid, 'failed', msg, state='failed', feedback=msg)

        unblocked = []
        kanban.sync_board(
            self.factory,
            kanban_file=self.board_file,
            launch=True,
            launcher=lambda j: None,
            merge_launcher=lambda r, s: None,
            ideas_launcher=lambda p: None,
            unblock_launcher=unblocked.append,
        )
        # With unblockers=2, exactly 2 distinct blocked jobs launch in parallel
        self.assertEqual(len(unblocked), 2)
        self.assertEqual(unblocked, [j1, j2])

        # Simulate j1 holding its per-job lock -> 1 slot left (picks j2, never j1 again)
        lock1_path = unblocker._job_lock_path(self.factory.store, j1)
        with lock1_path.open('a') as lock1:
            fcntl.flock(lock1, fcntl.LOCK_EX | fcntl.LOCK_NB)
            unblocker._write_active(
                self.factory.store,
                {'run_id': 'unblock-test1', 'job_id': j1, 'project': 'ProjetB', 'stage': 'fixing_sf'},
                job_id=j1,
            )
            try:
                self.assertEqual(unblocker.active_count(self.factory.store), 1)
                self.assertEqual(
                    unblocker.active_label_for_job(self.factory.store, j1),
                    'Débloqueur · corrige SoftwareFactory',
                )
                batch = unblocker.find_next_blocked_batch(self.factory.store)
                self.assertEqual([c['job_id'] for c in batch], [j2])

                # Hold j2 as well -> capacity full (2/2), so j3 gets Busy
                lock2_path = unblocker._job_lock_path(self.factory.store, j2)
                with lock2_path.open('a') as lock2:
                    fcntl.flock(lock2, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    unblocker._write_active(
                        self.factory.store,
                        {'run_id': 'unblock-test2', 'job_id': j2, 'project': 'ProjetB', 'stage': 'diagnosing'},
                        job_id=j2,
                    )
                    try:
                        self.assertEqual(unblocker.active_count(self.factory.store), 2)
                        self.assertEqual(unblocker.find_next_blocked_batch(self.factory.store), [])
                        with self.assertRaises(Busy):
                            unblocker.run(self.factory, job_id=j3, dispatch=False)
                        with self.assertRaises(Busy):
                            unblocker.run(self.factory, job_id=j1, dispatch=False)
                    finally:
                        unblocker._write_active(self.factory.store, None, job_id=j2)
            finally:
                unblocker._write_active(self.factory.store, None, job_id=j1)

    def test_tui_allocation_panel_via_slash_and_settings(self):
        desk = Desk(self.factory, self.repo_b)
        ws = Workspace(desk)

        # Open from /settings -> select 'allocation'
        ws.show('settings', focus=False)
        ws.choice.current_value = 'allocation'
        ws.apply_choice()
        self.assertEqual(ws.page, 'allocation')

        # Edit all 4 fields and save
        ws.alloc_tasks.text = '6'
        ws.alloc_per_project.text = '3'
        ws.alloc_workers.text = '4'
        ws.alloc_unblockers.text = '2'
        with mock.patch('softwarefactory.kanban.dispatch_next', return_value=None) as disp:
            ws.save_allocation()
        disp.assert_called_once()
        cfg = allocation.current(self.factory.store)
        self.assertEqual(cfg, {'tasks': 6, 'tasks_per_project': 3, 'workers': 4, 'unblockers': 2})
        self.assertIn('6 tâches', ws.notice)
        self.assertIn('2 débloqueurs', ws.notice)

        # Also directly reachable via /allocation
        ws.show('chat', focus=False)
        ws.editor.text = '/allocation'
        ws.slash_dismissed = True
        ws.send()
        self.assertEqual(ws.page, 'allocation')

        # Invalid value keeps error notice without crashing
        ws.alloc_unblockers.text = '99'
        ws.save_allocation()
        self.assertIn('entre 1 et 6', ws.notice)


if __name__ == '__main__':
    unittest.main()
