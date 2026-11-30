import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from softwarefactory import (
    Factory,
    cli,
    desk_tasks,
    ideas,
    kanban,
    kanban_launchd,
    merge_queue,
    pause,
    unblocker,
)
from softwarefactory.desk_state import Desk
from softwarefactory.desk_ui import Workspace
from softwarefactory.storage import FactoryError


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


class PauseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.home = base / 'home'
        self.repo_a = _init_repo(base / 'ProjetA')
        self.repo_b = _init_repo(base / 'ProjetB')
        self.board_file = base / 'kanban.json'
        self.factory = Factory(self.home)
        self.factory.register('ProjetA', self.repo_a)
        self.factory.register('ProjetB', self.repo_b)
        kanban.configure(self.factory.store, self.board_file)

    def test_cli_pause_unpause_per_project_and_global(self):
        p = cli.parser()
        # Case-insensitive project pause with reason
        res = cli.dispatch(self.factory, p.parse_args(['pause', 'projetb', '--reason', 'maintenance', '--no-stop']))
        self.assertTrue(res['paused'])
        self.assertEqual(res['project'], 'ProjetB')
        self.assertTrue(pause.is_paused(self.factory.store, 'ProjetB'))
        self.assertTrue(pause.is_paused(self.factory.store, 'projetb'))
        self.assertTrue(pause.is_paused(self.factory.store, repo=self.repo_b))
        self.assertFalse(pause.is_paused(self.factory.store, 'ProjetA'))
        self.assertFalse(pause.is_paused(self.factory.store, repo=self.repo_a))

        # Status check via `sf pause` and `sf kanban status`
        st = cli.dispatch(self.factory, p.parse_args(['pause']))
        self.assertFalse(st['paused_all'])
        self.assertIn('ProjetB', st['projects'])
        self.assertEqual(st['projects']['ProjetB']['reason'], 'maintenance')

        k_st = kanban_launchd.service_status(self.factory.store, plist_dir=Path(self.tmp.name))
        self.assertFalse(k_st['paused_all'])
        self.assertEqual(k_st['paused_projects'], ['ProjetB'])

        # Unpause via `sf unpause` (single paused project auto-detected)
        un = cli.dispatch(self.factory, p.parse_args(['unpause', '--no-dispatch']))
        self.assertFalse(un['paused'])
        self.assertTrue(un['was_paused'])
        self.assertFalse(pause.is_paused(self.factory.store, 'ProjetB'))

        # Global pause blocks all projects
        res_all = cli.dispatch(self.factory, p.parse_args(['pause', '--all', '--no-stop']))
        self.assertTrue(res_all['paused'])
        self.assertEqual(res_all['scope'], 'all')
        self.assertTrue(pause.is_paused(self.factory.store, 'ProjetA'))
        self.assertTrue(pause.is_paused(self.factory.store, 'ProjetB'))

        # Resume all via `sf pause --off --all`
        un_all = cli.dispatch(self.factory, p.parse_args(['pause', '--off', '--all']))
        self.assertFalse(un_all['paused'])
        self.assertFalse(pause.is_paused(self.factory.store, 'ProjetA'))
        self.assertFalse(pause.is_paused(self.factory.store, 'ProjetB'))

    def test_guards_block_run_ideas_unblocker_merge_and_work(self):
        job_a = self.factory.submit('ProjetA', 'Task A', source='manual:a')
        job_b = self.factory.submit('ProjetB', 'Task B', source='manual:b')
        ideas.policy(self.factory.store, 'ProjetB', enabled=True)
        unblocker.policy(self.factory.store, enabled=True)
        self.factory.store.record(job_b, 'failed', 'boom', state='failed', feedback='boom')
        self.factory.store.record(job_a, 'failed', 'boom a', state='failed', feedback='boom a')

        pause.pause_project(self.factory, 'ProjetB', stop=False, sync_kanban=False)

        # Factory.run refuses paused project
        with self.assertRaises(FactoryError) as ctx:
            self.factory.run(job_b)
        self.assertIn('ProjetB', str(ctx.exception))
        self.assertIn('pause', str(ctx.exception).casefold())

        # Ideas guard
        profile_b = self.factory.store.profile('ProjetB')
        self.assertFalse(ideas.should_auto_generate(self.factory.store, 'ProjetB', profile_b, []))
        with self.assertRaises(FactoryError):
            ideas.generate(self.factory, 'ProjetB')

        # Unblocker skips paused ProjetB and selects non-paused ProjetA
        next_cand = unblocker.find_next_blocked(self.factory.store)
        self.assertIsNotNone(next_cand)
        self.assertEqual(next_cand['project'], 'ProjetA')

        # Direct unblocker.run on paused job returns state=paused
        ub_res = unblocker.run(self.factory, job_id=job_b, dispatch=False)
        self.assertEqual(ub_res['state'], 'paused')

        # Merge queue skips paused ProjetB
        merge_queue.enqueue(
            self.factory.store,
            'org/projetb',
            [{'number': 7, 'title': 'PR 7', 'head': 'abc1234', 'base': 'dev'}],
            'agent',
            'codex',
            'ProjetB',
        )
        called = []
        merge_queue.drain(self.factory.store, 'org/projetb', lambda row, fd: called.append(row['number']) or 'ok')
        self.assertEqual(called, [])
        rows = merge_queue.entries(self.factory.store, 'org/projetb')
        self.assertEqual(rows[0]['state'], 'queued')

        # `sf work --once` skips paused project
        job_b2 = self.factory.submit('ProjetB', 'Queued B', source='manual:b2')
        ran = []
        with mock.patch.object(self.factory, 'run', side_effect=lambda jid: ran.append(jid) or {'state': 'verified'}):
            cli.dispatch(self.factory, cli.parser().parse_args(['work', '--once']))
        self.assertNotIn(job_b2, ran)

    def test_kanban_sync_respects_pause_and_resumes_on_unpause(self):
        ideas.policy(self.factory.store, 'ProjetB', enabled=True)
        unblocker.policy(self.factory.store, enabled=True)

        # Existing queued job on ProjetB + failed job on ProjetB + new unlinked todo on ProjetB + queued job on ProjetA
        job_b_queued = self.factory.submit('ProjetB', 'Queued B', source='manual:qb')
        job_b_failed = self.factory.submit('ProjetB', 'Failed B', source='manual:fb')
        self.factory.store.record(job_b_failed, 'failed', 'err', state='failed', feedback='err')
        job_a_queued = self.factory.submit('ProjetA', 'Queued A', source='manual:qa')

        doc = kanban.read_board(self.board_file)
        doc['tickets'].append(
            {
                'id': 'NEW-TICKET-B',
                'title': 'Nouvelle carte B',
                'description': 'Doit attendre la fin de la pause',
                'status': 'todo',
                'project_name': 'ProjetB',
                'project_path': str(self.repo_b),
                'created_at': '2026-11-30T00:00:00Z',
                'updated_at': '2026-11-30T00:00:00Z',
            }
        )
        # Ensure ProjetA ticket triggers launch
        for t in doc['tickets']:
            if t.get('job_id') == job_a_queued:
                t['status'] = 'in_progress'
            if t.get('job_id') == job_b_queued:
                t['status'] = 'in_progress'
        kanban.write_board(self.board_file, doc)

        pause.pause_project(self.factory, 'ProjetB', stop=False, sync_kanban=False)

        launched = []
        ideas_launched = []
        unblocks_launched = []
        result = kanban.sync_board(
            self.factory,
            kanban_file=self.board_file,
            launch=True,
            launcher=launched.append,
            merge_launcher=lambda r, s: None,
            ideas_launcher=ideas_launched.append,
            unblock_launcher=unblocks_launched.append,
        )

        # ProjetA launches, ProjetB is completely paused (no submit, no launch, no ideas, no unblock)
        self.assertEqual(launched, [job_a_queued])
        self.assertEqual(result['submitted'], [])
        self.assertEqual(ideas_launched, [])
        self.assertEqual(unblocks_launched, [])

        after = kanban.read_board(self.board_file)['tickets']
        by_id = {t['id']: t for t in after}
        by_job = {t.get('job_id'): t for t in after if t.get('job_id')}
        self.assertIsNone(by_id['NEW-TICKET-B'].get('job_id'))
        self.assertEqual(by_id['NEW-TICKET-B'].get('progress'), 'En pause')
        self.assertEqual(by_job[job_b_queued].get('progress'), 'En pause')
        self.assertFalse(by_job[job_b_queued].get('needs_attention', False))
        self.assertEqual(by_job[job_b_failed].get('progress'), 'En pause · Échec')

        # Unpause ProjetB -> now sync_board ingests new ticket and dispatches ProjetB
        pause.unpause_project(self.factory, 'ProjetB', dispatch=False)
        launched2 = []
        ideas2 = []
        unblocks2 = []
        res2 = kanban.sync_board(
            self.factory,
            kanban_file=self.board_file,
            launch=True,
            max_parallel=4,
            launcher=launched2.append,
            merge_launcher=lambda r, s: None,
            ideas_launcher=ideas2.append,
            unblock_launcher=unblocks2.append,
        )
        self.assertEqual(len(res2['submitted']), 1)
        self.assertEqual(res2['submitted'][0]['project'], 'ProjetB')
        self.assertIn(job_b_queued, launched2)
        self.assertIn('ProjetB', ideas2)
        self.assertEqual(unblocks2, [job_b_failed])

    def test_stop_active_preserves_attempt_budget_requeues_merge_and_kills_child(self):
        job_b = self.factory.submit('ProjetB', 'Running B', source='manual:runb')
        # Simulate job running on its final attempt (attempt=2, max attempts=2)
        self.factory.store.record(job_b, 'running', '2', state='running', attempt=2)
        merge_queue.enqueue(
            self.factory.store,
            'org/projetb',
            [{'number': 9, 'title': 'PR 9', 'head': 'def5678', 'base': 'dev'}],
            'agent',
            'codex',
            'ProjetB',
        )
        with self.factory.store.connection() as db:
            db.execute("UPDATE merge_queue SET state='working' WHERE slug='org/projetb' AND number=9")

        # Also test _terminate_pids on a real dummy sleep process
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
        try:
            stopped = pause._terminate_pids({proc.pid}, {proc.pid}, timeout=1.0)
            self.assertIn(proc.pid, stopped)
            proc.wait(timeout=2)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        # Pause ProjetB with stop=True -> preserves attempt budget & requeues working merge
        res = pause.pause_project(self.factory, 'ProjetB', reason='stop maintenant', stop=True, sync_kanban=True)
        self.assertEqual(res['paused_jobs'], [job_b])
        self.assertEqual(res['requeued_merges'], [{'slug': 'org/projetb', 'number': 9}])

        updated = self.factory.store.job(job_b)
        self.assertEqual(updated['state'], 'retry')
        self.assertGreaterEqual(updated['profile']['attempts'], 3)
        events = self.factory.store.events(job_b)
        self.assertEqual(events[-1]['kind'], 'paused')
        self.assertIn('stop maintenant', events[-1]['detail'])

        rows = merge_queue.entries(self.factory.store, 'org/projetb')
        self.assertEqual(rows[0]['state'], 'queued')

        # Board card shows En pause without red attention error
        tickets = kanban.read_board(self.board_file)['tickets']
        card = next(t for t in tickets if t.get('job_id') == job_b)
        self.assertEqual(card.get('progress'), 'En pause')
        self.assertFalse(card.get('needs_attention', False))
        self.assertIsNone(card.get('error'))

    def test_tui_pause_panel_and_slash_commands(self):
        desk = Desk(self.factory, self.repo_b)
        ws = Workspace(desk)

        # Open /pause panel
        ws.editor.text = '/pause'
        ws.slash_dismissed = True
        ws.send()
        self.assertEqual(ws.page, 'pause')

        # Toggle project pause via button handler
        ws.toggle_project_pause()
        self.assertTrue(pause.is_paused(self.factory.store, 'ProjetB'))
        self.assertIn('mis en pause', ws.notice)

        # Sending a message while paused submits without launching desk_tasks
        ws.show('chat', focus=False)
        ws.editor.text = 'Nouvelle feature en attente'
        with mock.patch.object(desk_tasks, 'launch') as launch_mock:
            ws.send()
        launch_mock.assert_not_called()
        self.assertIn('en pause', ws.notice)
        self.assertIsNotNone(desk.job)

        # Inline /pause off resumes project
        ws.editor.text = '/pause off'
        ws.slash_dismissed = True
        with mock.patch('softwarefactory.kanban.sync_board', return_value=None):
            ws.send()
        self.assertFalse(pause.is_paused(self.factory.store, 'ProjetB'))
        self.assertIn('repris', ws.notice)

    def test_kanban_json_bidirectional_pause_sync(self):
        job_b = self.factory.submit('ProjetB', 'Task B', source='mimpli:TICKET-SYNC-B')
        doc = kanban.read_board(self.board_file)
        doc['tickets'].append(
            {
                'id': 'TICKET-SYNC-B',
                'title': 'Task B',
                'description': '',
                'status': 'todo',
                'project_name': 'ProjetB',
                'project_path': str(self.repo_b),
                'job_id': job_b,
                'created_at': '2026-11-30T00:00:00Z',
                'updated_at': '2026-11-30T00:00:00Z',
            }
        )
        kanban.write_board(self.board_file, doc)

        # 1. SF CLI pause propagates into kanban.json
        pause.pause_project(self.factory, 'ProjetB', stop=False, sync_kanban=True)
        board1 = kanban.read_board(self.board_file)
        self.assertIsInstance(board1.get('pause'), dict)
        self.assertFalse(board1['pause']['all'])
        self.assertEqual([p['name'] for p in board1['pause']['projects']], ['ProjetB'])

        # 1b. A legacy client rewriting kanban.json without the "pause" key must NEVER unpause ProjetB
        board_legacy = dict(board1)
        board_legacy.pop('pause', None)
        kanban.write_board(self.board_file, board_legacy)
        launched_legacy = []
        kanban.sync_board(
            self.factory,
            kanban_file=self.board_file,
            launch=True,
            launcher=launched_legacy.append,
            merge_launcher=lambda r, s: None,
            ideas_launcher=lambda p: None,
            unblock_launcher=lambda j: None,
        )
        self.assertTrue(pause.is_paused(self.factory.store, 'ProjetB'))
        self.assertEqual(launched_legacy, [])
        board1 = kanban.read_board(self.board_file)
        self.assertEqual([p['name'] for p in board1['pause']['projects']], ['ProjetB'])

        # 2. Mimpli UI unpauses ProjetB by clearing pause.projects in kanban.json
        board1['pause'] = {'all': False, 'projects': [], 'updated_at': '2026-11-30T01:00:00Z'}
        kanban.write_board(self.board_file, board1)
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
        self.assertFalse(pause.is_paused(self.factory.store, 'ProjetB'))
        self.assertIn(job_b, launched)

        # 3. Mimpli UI pauses ProjetB again via kanban.json (and stops a running job)
        self.factory.store.record(job_b, 'running', '2', state='running', attempt=2)
        board2 = kanban.read_board(self.board_file)
        board2['pause'] = {
            'all': False,
            'projects': [{'name': 'ProjetB', 'path': str(self.repo_b)}],
            'updated_at': '2026-11-30T01:05:00Z',
        }
        kanban.write_board(self.board_file, board2)
        launched2 = []
        kanban.sync_board(
            self.factory,
            kanban_file=self.board_file,
            launch=True,
            launcher=launched2.append,
            merge_launcher=lambda r, s: None,
            ideas_launcher=lambda p: None,
            unblock_launcher=lambda j: None,
        )
        self.assertTrue(pause.is_paused(self.factory.store, 'ProjetB'))
        self.assertEqual(launched2, [])
        self.assertEqual(self.factory.store.job(job_b)['state'], 'retry')
        self.assertGreaterEqual(self.factory.store.job(job_b)['profile']['attempts'], 3)

        # 4. Mimpli UI toggles global pause ON, then SF CLI unpause_all clears kanban.json
        board3 = kanban.read_board(self.board_file)
        board3['pause']['all'] = True
        kanban.write_board(self.board_file, board3)
        kanban.sync_board(
            self.factory,
            kanban_file=self.board_file,
            launch=False,
        )
        self.assertTrue(pause.is_all_paused(self.factory.store))

        pause.unpause_all(self.factory, dispatch=False)
        kanban.sync_board(self.factory, kanban_file=self.board_file, launch=False)
        board4 = kanban.read_board(self.board_file)
        self.assertFalse(board4['pause']['all'])
        self.assertEqual(board4['pause']['projects'], [])

    def test_factory_run_keyboard_interrupt_while_paused_preserves_budget_and_stop_active_reports_job(self):
        self.factory.register('ProjetB', self.repo_b, attempts=1)
        job_b = self.factory.submit('ProjetB', 'Paused SIGTERM task', source='manual:sigterm-pause')

        def pause_and_interrupt(data, bare, folder, lock_fd, deadline, previous):
            pause.pause_project(
                self.factory,
                'ProjetB',
                reason='Pause demandée par Jeremy',
                stop=False,
                sync_kanban=False,
            )
            raise KeyboardInterrupt()

        with mock.patch.object(self.factory, '_attempt', side_effect=pause_and_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.factory.run(job_b)

        updated = self.factory.store.job(job_b)
        self.assertEqual(updated['state'], 'retry')
        self.assertEqual(updated['attempt'], 1)
        self.assertEqual(updated['profile']['attempts'], 2)
        self.assertEqual(
            updated['feedback'],
            'Exécution mise en pause. Examiner le candidat disponible à la reprise.',
        )
        events_before_stop = self.factory.store.events(job_b)
        non_duration = [e for e in events_before_stop if e['kind'] != 'duration']
        self.assertEqual(non_duration[-1]['kind'], 'paused')
        self.assertEqual(non_duration[-1]['detail'], 'Pause demandée par Jeremy')

        # stop_active reports a signaled run job that already moved to retry/paused without duplicating 'paused'
        fake_cmd = f'{sys.executable} -m softwarefactory.desk_tasks {self.factory.store.home} run {job_b}'
        with mock.patch.object(pause, '_process_table', return_value=[(99991, 1, fake_cmd)]), \
                mock.patch.object(pause, '_terminate_pids', return_value=[99991]):
            stop_res = pause.stop_active(
                self.factory.store,
                project='ProjetB',
                reason='Pause demandée par Jeremy',
                kill_processes=True,
            )
        self.assertEqual(stop_res['paused_jobs'], [job_b])
        self.assertEqual(
            sum(1 for e in self.factory.store.events(job_b) if e['kind'] == 'paused'),
            1,
        )

        # Race case: signaled run job recorded 'interrupted' on its final attempt before pause flag was seen
        job_race = self.factory.submit('ProjetB', 'Race SIGTERM task', source='manual:sigterm-race')
        self.factory.store.record(
            job_race,
            'interrupted',
            'Exécution interrompue.',
            state='retry',
            attempt=1,
            feedback='Exécution interrompue par son opérateur.',
        )
        self.factory.store.record(job_race, 'duration', '1', elapsed=2.0)
        fake_race_cmd = f'{sys.executable} -m softwarefactory.desk_tasks {self.factory.store.home} run {job_race}'
        with mock.patch.object(pause, '_process_table', return_value=[(99992, 1, fake_race_cmd)]), \
                mock.patch.object(pause, '_terminate_pids', return_value=[99992]):
            race_res = pause.stop_active(
                self.factory.store,
                project='ProjetB',
                reason='Pause demandée par Jeremy',
                kill_processes=True,
            )
        self.assertEqual(race_res['paused_jobs'], [job_race])
        raced = self.factory.store.job(job_race)
        self.assertEqual(raced['state'], 'retry')
        self.assertEqual(raced['profile']['attempts'], 2)
        self.assertEqual(
            raced['feedback'],
            'Exécution mise en pause. Examiner le candidat disponible à la reprise.',
        )
        self.assertEqual(self.factory.store.events(job_race)[-1]['kind'], 'paused')

        # Unpausing and re-running succeeds instead of immediately failing from exhausted budget
        pause.unpause_project(self.factory, 'ProjetB', dispatch=False)

        def succeed_attempt(data, bare, folder, lock_fd, deadline, previous):
            self.factory.store.record(
                data['id'],
                'verified',
                data['base'],
                state='verified',
                candidate=data['base'],
                feedback='',
            )

        with mock.patch.object(self.factory, '_attempt', side_effect=succeed_attempt):
            resumed = self.factory.run(job_b)
        self.assertEqual(resumed['state'], 'verified')
        self.assertEqual(resumed['attempt'], 2)

    def test_per_job_pause_stops_only_target_pipeline_and_preserves_siblings(self):
        unblocker.policy(self.factory.store, enabled=True)
        job_a1 = self.factory.submit('ProjetA', 'Task A1', source='manual:a1')
        job_a2 = self.factory.submit('ProjetA', 'Task A2', source='manual:a2')
        job_a3 = self.factory.submit('ProjetA', 'Task A3 failed', source='manual:a3')
        self.factory.store.record(job_a1, 'running', '2', state='running', attempt=2)
        self.factory.store.record(job_a1, 'pr_opened', 'https://github.com/org/projeta/pull/10')
        self.factory.store.record(job_a2, 'running', '1', state='running', attempt=1)
        self.factory.store.record(job_a2, 'pr_opened', 'https://github.com/org/projeta/pull/11')
        self.factory.store.record(job_a3, 'failed', 'boom a3', state='failed', feedback='boom a3')

        merge_queue.enqueue(
            self.factory.store,
            'org/projeta',
            [
                {'number': 10, 'title': 'PR 10', 'head': 'aaa1111', 'base': 'dev'},
                {'number': 11, 'title': 'PR 11', 'head': 'bbb2222', 'base': 'dev'},
            ],
            'agent',
            'codex',
            'ProjetA',
        )
        with self.factory.store.connection() as db:
            db.execute("UPDATE merge_queue SET state='working' WHERE slug='org/projeta' AND number=10")

        home_str = str(self.factory.store.home.resolve())
        fake_rows = [
            (1001, 1, f'{sys.executable} -m softwarefactory.desk_tasks {home_str} run {job_a1}'),
            (1002, 1001, 'agy --worker-a1'),
            (2001, 1, f'{sys.executable} -m softwarefactory.desk_tasks {home_str} run {job_a2}'),
            (3001, 1, f'{sys.executable} -m softwarefactory.desk_tasks {home_str} unblock {job_a1}'),
            (3002, 1, f'{sys.executable} -m softwarefactory.desk_tasks {home_str} unblock {job_a3}'),
            (4001, 1, f'{sys.executable} -m softwarefactory.desk_tasks {home_str} merge {self.repo_a} org/projeta'),
            (5001, 1, f'{sys.executable} -m softwarefactory.desk_tasks {home_str} ideas ProjetA'),
        ]
        terminated = []

        def fake_terminate(roots, targets, *, timeout=1.5):
            terminated.extend(sorted(targets))
            return sorted(targets)

        p = cli.parser()
        with mock.patch.object(pause, '_process_table', return_value=fake_rows), \
                mock.patch.object(pause, '_terminate_pids', side_effect=fake_terminate):
            res = cli.dispatch(self.factory, p.parse_args(['pause', job_a1, '--reason', 'Pas prioritaire']))

        self.assertTrue(res['paused'])
        self.assertEqual(res['scope'], 'job')
        self.assertEqual(res['job_id'], job_a1)
        # Only job_a1's run (+ its child worker), unblock, and working merge (PR #10) were stopped
        self.assertEqual(terminated, [1001, 1002, 3001, 4001])
        self.assertEqual(res['paused_jobs'], [job_a1])
        self.assertEqual(res['requeued_merges'], [{'slug': 'org/projeta', 'number': 10}])

        # job_a1 is paused & retry with preserved budget; job_a2 is untouched
        self.assertTrue(pause.is_paused(self.factory.store, 'ProjetA', job_id=job_a1))
        self.assertFalse(pause.is_paused(self.factory.store, 'ProjetA', job_id=job_a2))
        self.assertEqual(self.factory.store.job(job_a1)['state'], 'retry')
        self.assertGreaterEqual(self.factory.store.job(job_a1)['profile']['attempts'], 3)
        self.assertEqual(self.factory.store.job(job_a2)['state'], 'running')

        # Factory.run refuses paused job_a1
        with self.assertRaises(FactoryError) as ctx:
            self.factory.run(job_a1)
        self.assertIn(job_a1, str(ctx.exception))

        # Merge queue skips PR #10 (paused job_a1) and merges PR #11 (active job_a2)
        merged_nums = []
        merge_queue.drain(self.factory.store, 'org/projeta', lambda row, fd: merged_nums.append(row['number']) or 'ok')
        self.assertEqual(merged_nums, [11])
        rows = {r['number']: r for r in merge_queue.entries(self.factory.store, 'org/projeta')}
        self.assertEqual(rows[10]['state'], 'queued')
        self.assertEqual(rows[11]['state'], 'merged')

        # Unblocker skips paused job_a1 even if failed, picking non-paused failed job_a3
        self.factory.store.record(job_a2, 'verified', 'ok', state='verified')
        self.factory.store.record(job_a1, 'failed', 'err', state='failed', feedback='err')
        self.assertEqual(unblocker.run(self.factory, job_id=job_a1, dispatch=False)['state'], 'paused')
        next_cand = unblocker.find_next_blocked(self.factory.store)
        self.assertIsNotNone(next_cand)
        self.assertEqual(next_cand['job_id'], job_a3)

        # Global unpause keeps individually paused job parked unless --include-jobs is given
        pause.pause_all(self.factory, stop=False, sync_kanban=False)
        cli.dispatch(self.factory, p.parse_args(['unpause', '--all', '--no-dispatch']))
        self.assertFalse(pause.is_all_paused(self.factory.store))
        self.assertTrue(pause.is_job_paused(self.factory.store, job_a1))

        # CLI `sf unpause <job_id>` resumes job_a1
        un = cli.dispatch(self.factory, p.parse_args(['unpause', job_a1, '--no-dispatch']))
        self.assertFalse(un['paused'])
        self.assertTrue(un['was_paused'])
        self.assertFalse(pause.is_job_paused(self.factory.store, job_a1))

    def test_kanban_per_card_pause_bidirectional_sync_and_unlinked_ticket(self):
        unblocker.policy(self.factory.store, enabled=True)
        job_1 = self.factory.submit('ProjetA', 'Card 1 running', source='mimpli:CARD-1')
        job_2 = self.factory.submit('ProjetA', 'Card 2 queued', source='mimpli:CARD-2')
        self.factory.store.record(job_1, 'running', '2', state='running', attempt=2)

        board = {
            'version': 1,
            'tickets': [
                {
                    'id': 'CARD-UNLINKED-PAUSED',
                    'title': 'Idée en pause dans Todo',
                    'description': 'Ne doit pas partir',
                    'status': 'todo',
                    'project_name': 'ProjetA',
                    'project_path': str(self.repo_a),
                    'paused': True,
                    'created_at': '2026-11-30T00:00:00Z',
                    'updated_at': '2026-11-30T00:00:00Z',
                },
                {
                    'id': 'CARD-1',
                    'title': 'Card 1 running',
                    'description': '',
                    'status': 'in_progress',
                    'project_name': 'ProjetA',
                    'project_path': str(self.repo_a),
                    'job_id': job_1,
                    'paused': True,
                    'created_at': '2026-11-30T00:00:00Z',
                    'updated_at': '2026-11-30T00:00:00Z',
                },
                {
                    'id': 'CARD-2',
                    'title': 'Card 2 queued',
                    'description': '',
                    'status': 'todo',
                    'project_name': 'ProjetA',
                    'project_path': str(self.repo_a),
                    'job_id': job_2,
                    'created_at': '2026-11-30T00:00:00Z',
                    'updated_at': '2026-11-30T00:00:00Z',
                },
            ],
        }
        kanban.write_board(self.board_file, board)

        # 1. Board pause stops job_1, skips unlinked paused card, and launches sibling job_2
        launched = []
        unblocks = []
        res = kanban.sync_board(
            self.factory,
            kanban_file=self.board_file,
            launch=True,
            max_parallel=2,
            launcher=launched.append,
            merge_launcher=lambda r, s: None,
            ideas_launcher=lambda p: None,
            unblock_launcher=unblocks.append,
        )
        self.assertEqual(res['submitted'], [])
        self.assertEqual(launched, [job_2])
        self.assertEqual(unblocks, [])
        self.assertTrue(pause.is_job_paused(self.factory.store, job_1))
        self.assertEqual(self.factory.store.job(job_1)['state'], 'retry')

        by_id = {t['id']: t for t in kanban.read_board(self.board_file)['tickets']}
        self.assertIsNone(by_id['CARD-UNLINKED-PAUSED'].get('job_id'))
        self.assertEqual(by_id['CARD-UNLINKED-PAUSED'].get('progress'), 'En pause')
        self.assertTrue(by_id['CARD-UNLINKED-PAUSED'].get('paused'))
        self.assertEqual(by_id['CARD-1'].get('progress'), 'En pause')
        self.assertTrue(by_id['CARD-1'].get('paused'))
        self.assertFalse(by_id['CARD-1'].get('needs_attention', False))

        # 2. Dragging paused CARD-1 to Todo keeps it in Todo without launching
        doc2 = kanban.read_board(self.board_file)
        for t in doc2['tickets']:
            if t['id'] == 'CARD-1':
                t['status'] = 'todo'
        kanban.write_board(self.board_file, doc2)
        launched2 = []
        kanban.sync_board(
            self.factory,
            kanban_file=self.board_file,
            launch=True,
            max_parallel=4,
            launcher=launched2.append,
            merge_launcher=lambda r, s: None,
            ideas_launcher=lambda p: None,
            unblock_launcher=lambda j: None,
        )
        self.assertNotIn(job_1, launched2)
        by_id2 = {t['id']: t for t in kanban.read_board(self.board_file)['tickets']}
        self.assertEqual(by_id2['CARD-1']['status'], 'todo')
        self.assertEqual(by_id2['CARD-1'].get('progress'), 'En pause')

        # 3. Unpausing CARD-1 and CARD-UNLINKED-PAUSED in Mimpli immediately submits & launches them
        doc3 = kanban.read_board(self.board_file)
        for t in doc3['tickets']:
            t.pop('paused', None)
        kanban.write_board(self.board_file, doc3)
        launched3 = []
        res3 = kanban.sync_board(
            self.factory,
            kanban_file=self.board_file,
            launch=True,
            max_parallel=4,
            launcher=launched3.append,
            merge_launcher=lambda r, s: None,
            ideas_launcher=lambda p: None,
            unblock_launcher=lambda j: None,
        )
        self.assertFalse(pause.is_job_paused(self.factory.store, job_1))
        self.assertIn(job_1, launched3)
        self.assertEqual(len(res3['submitted']), 1)

        # 4. SF CLI `pause_job` propagates `paused: True` back to kanban.json, and `unpause_job` clears it
        pause.pause_job(self.factory, job_1, stop=False, sync_kanban=True)
        by_id4 = {t['id']: t for t in kanban.read_board(self.board_file)['tickets']}
        self.assertTrue(by_id4['CARD-1'].get('paused'))

        pause.unpause_job(self.factory, job_1, dispatch=False, sync_kanban=True)
        by_id5 = {t['id']: t for t in kanban.read_board(self.board_file)['tickets']}
        self.assertNotIn('paused', by_id5['CARD-1'])


if __name__ == '__main__':
    unittest.main()
