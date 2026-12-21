import json
import os
import plistlib
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory, desk_tasks, kanban, kanban_launchd
from softwarefactory.cli import dispatch, parser
from softwarefactory.desk_state import Desk
from softwarefactory.process import git
from softwarefactory.pull_inbox import merged_notice


def _init_repo(path: Path, filename='app.txt', content='base\n'):
    path.mkdir(parents=True, exist_ok=True)
    git(path, 'init', '-b', 'main')
    (path / filename).write_text(content, encoding='utf-8')
    git(path, 'add', '-A')
    git(
        path,
        '-c', 'user.name=Test',
        '-c', 'user.email=test@example.invalid',
        'commit', '-m', 'initial',
    )
    return path.resolve()


class _FakeAgent:
    def __init__(self, *, question='', fail_review=False):
        self.question = question
        self.fail_review = fail_review

    def invoke(self, role, prompt, checkout, output, deadline, lock_fd, model):
        output.mkdir(parents=True, exist_ok=True)
        if role == 'coordinator':
            if self.question:
                return {'question': self.question, 'criteria': [], 'tasks': [], 'checks': [], 'proofs': []}
            return {
                'question': '',
                'criteria': ['Met à jour app.txt'],
                'tasks': [
                    {
                        'id': 'update-app',
                        'instructions': 'Modifier app.txt',
                        'files': ['app.txt'],
                        'depends_on': [],
                        'visual': False,
                    }
                ],
                'checks': [[sys.executable, '-B', '-c', "assert 'updated' in open('app.txt').read()"]],
                'proofs': [
                    {
                        'id': 'check-app',
                        'criterion': 'Met à jour app.txt',
                        'owner': 'update-app',
                        'command': [sys.executable, '-B', '-c', "print('SFACTORY_OBSERVED ' + open('app.txt').read().strip())"],
                        'test_files': [],
                        'expected': 'updated',
                        'baseline': None,
                        'steps': ['Lire app.txt'],
                    }
                ],
                'recreated_journeys': [],
            }
        if role == 'worker':
            (checkout / 'app.txt').write_text('updated\n', encoding='utf-8')
            return 'ok'
        if role == 'reviewer':
            return {
                'results': [
                    {
                        'criterion': 'Met à jour app.txt',
                        'passed': not self.fail_review,
                        'evidence': 'Revue refusée' if self.fail_review else 'app.txt vaut updated',
                    }
                ],
            }
        if role == 'diagnostician':
            return {'tasks': [], 'reason': 'Revue refusée'}
        raise AssertionError(f'rôle inattendu: {role}')


class KanbanBridgeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / 'sf-home'
        self.board = self.root / 'mimpli' / 'kanban.json'
        self.repo = _init_repo(self.root / 'repos' / 'alpha')
        self.factory = Factory(self.home)

    def _write_tickets(self, tickets):
        kanban.write_board(self.board, {'version': 1, 'tickets': tickets})

    def _read_tickets(self):
        return kanban.read_board(self.board)['tickets']

    def _make_ticket(self, title='Ajouter filtre', *, description='', status='todo', project_path=None, project_name=None, **extra):
        now = '2026-11-27T20:00:00Z'
        ticket = {
            'id': str(uuid.uuid4()).upper(),
            'title': title,
            'description': description,
            'status': status,
            'created_at': now,
            'updated_at': now,
        }
        if project_path is not None:
            ticket['project_path'] = str(project_path)
        if project_name is not None:
            ticket['project_name'] = project_name
        ticket.update(extra)
        return ticket

    def test_disabled_by_default_does_not_touch_board(self):
        self.factory.register('alpha', self.repo)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('SFACTORY_KANBAN_FILE', None)
            self.factory.submit('alpha', 'Ne pas écrire dans Mimpli', 'manual:isolated')
        self.assertFalse(self.board.exists())

    def test_todo_ticket_auto_registers_submits_launches_and_is_idempotent(self):
        kanban.configure(self.factory.store, self.board)
        ticket_with_repo = self._make_ticket(
            'Corriger le tri',
            description='Conserver l’ordre choisi après rechargement.',
            project_path=self.repo,
            project_name='Alpha',
        )
        ticket_no_repo = self._make_ticket('Idée sans projet')
        self._write_tickets([ticket_with_repo, ticket_no_repo])

        launched = []
        result = kanban.sync_board(self.factory, launcher=launched.append)
        self.assertEqual(1, len(result['submitted']))
        self.assertEqual(1, len(result['launched']))
        self.assertEqual(result['launched'], launched)
        self.assertTrue(result['wrote'])

        job_id = result['submitted'][0]['job_id']
        job = self.factory.store.job(job_id)
        self.assertEqual('Alpha', job['project'])
        self.assertEqual('Corriger le tri\n\nConserver l’ordre choisi après rechargement.', job['request'])
        self.assertEqual(f"mimpli:{ticket_with_repo['id']}", job['source'])

        tickets = self._read_tickets()
        self.assertEqual('in_progress', tickets[0]['status'])
        self.assertEqual(job_id, tickets[0]['job_id'])
        self.assertEqual('Démarrage…', tickets[0]['progress'])
        self.assertEqual('todo', tickets[1]['status'])
        self.assertNotIn('job_id', tickets[1])
        self.assertNotIn('error', tickets[1])

        # Re-sync while controller is live: must do nothing and NOT rewrite kanban.json
        with self.factory.store.claim(job_id):
            self.factory.store.record(job_id, 'running', '1', state='running')
            self.factory.store.record(job_id, 'coordinator_started')
            second = kanban.sync_board(self.factory, launcher=launched.append)
            self.assertEqual([], second['submitted'])
            self.assertEqual([], second['launched'])
            self.assertFalse(second['wrote'])
            third = kanban.sync_board(self.factory, launcher=launched.append)
            self.assertFalse(third['wrote'])
        self.assertEqual(1, len(launched))

    def test_project_name_collision_disambiguates_cleanly(self):
        other_repo = _init_repo(self.root / 'other' / 'alpha')
        self.factory.register('alpha', other_repo)
        kanban.configure(self.factory.store, self.board)
        self._write_tickets([self._make_ticket('Tâche repo 2', project_path=self.repo, project_name='alpha')])

        launched = []
        result = kanban.sync_board(self.factory, launcher=launched.append)
        self.assertEqual('alpha-2', result['submitted'][0]['project'])
        self.assertEqual(str(other_repo), self.factory.store.profile('alpha')['repo'])
        self.assertEqual(str(self.repo), self.factory.store.profile('alpha-2')['repo'])

    def test_invalid_project_path_flags_attention_once_then_recovers_when_fixed(self):
        kanban.configure(self.factory.store, self.board)
        not_a_repo = self.root / 'plain-folder'
        not_a_repo.mkdir()
        t = self._make_ticket('Essai dossier non git', project_path=not_a_repo)
        self._write_tickets([t])

        first = kanban.sync_board(self.factory, launcher=lambda _: None)
        self.assertEqual(1, len(first['errors']))
        self.assertTrue(first['wrote'])
        saved = self._read_tickets()[0]
        self.assertTrue(saved['needs_attention'])
        self.assertTrue(saved['error'])

        # Second sync with unchanged invalid path does not rewrite file or spam errors
        second = kanban.sync_board(self.factory, launcher=lambda _: None)
        self.assertEqual([], second['errors'])
        self.assertFalse(second['wrote'])

        # User fixes project_path to a real Git repo in Mimpli -> automatically picked up
        saved['project_path'] = str(self.repo)
        self._write_tickets([saved])
        launched = []
        third = kanban.sync_board(self.factory, launcher=launched.append)
        self.assertEqual([], third['errors'])
        self.assertEqual(1, len(third['submitted']))
        self.assertEqual(1, len(launched))
        updated = self._read_tickets()[0]
        self.assertEqual('in_progress', updated['status'])
        self.assertNotIn('needs_attention', updated)
        self.assertNotIn('error', updated)

    def test_max_parallel_queues_excess_tickets_and_dispatches_when_slot_frees(self):
        kanban.configure(self.factory.store, self.board, max_parallel=2)
        t1 = self._make_ticket('T1', project_path=self.repo)
        t2 = self._make_ticket('T2', project_path=self.repo)
        t3 = self._make_ticket('T3', project_path=self.repo)
        self._write_tickets([t1, t2, t3])

        launched = []
        first = kanban.sync_board(self.factory, launcher=launched.append)
        self.assertEqual(3, len(first['submitted']))
        self.assertEqual(2, len(first['launched']))
        j1, j2, j3 = [item['job_id'] for item in first['submitted']]

        tickets = self._read_tickets()
        self.assertEqual(['in_progress', 'in_progress', 'todo'], [t['status'] for t in tickets])
        self.assertIn('En file', tickets[2]['progress'])

        # Hold locks for j1 & j2 as live running jobs -> j3 stays queued
        with self.factory.store.claim(j1), self.factory.store.claim(j2):
            self.factory.store.record(j1, 'running', '1', state='running')
            self.factory.store.record(j2, 'running', '1', state='running')
            mid = kanban.sync_board(self.factory, launcher=launched.append)
            self.assertEqual([], mid['launched'])

        # j1 completes -> j2 still running -> slot opens -> j3 launches
        self.factory.store.record(j1, 'verified', 'abc123', state='verified')
        with self.factory.store.claim(j2):
            after = kanban.sync_board(self.factory, launcher=launched.append)
            self.assertEqual([j3], after['launched'])
        tickets = self._read_tickets()
        self.assertEqual('review', tickets[0]['status'])
        self.assertEqual('in_progress', tickets[2]['status'])

    def test_end_to_end_live_updates_prs_review_done_and_respects_user_done(self):
        factory = Factory(self.home, agent=_FakeAgent())
        kanban.configure(factory.store, self.board)
        t = self._make_ticket('Mettre à jour app.txt', project_path=self.repo)
        self._write_tickets([t])

        launched = []
        res = kanban.sync_board(factory, launcher=launched.append)
        job_id = res['launched'][0]

        # Run the actual controller end-to-end with fake agent
        status = factory.run(job_id)
        self.assertEqual('verified', status['state'])

        ticket = self._read_tickets()[0]
        self.assertEqual('review', ticket['status'])
        self.assertEqual(job_id, ticket['job_id'])
        self.assertNotIn('needs_attention', ticket)
        self.assertNotIn('error', ticket)

        # Simulate a published task PR and merge notice -> card transitions to Done
        pr_url = 'https://github.com/org/alpha/pull/42'
        with factory.store.connection() as db:
            db.execute(
                "UPDATE task_outputs SET state='opened', url=?, head='deadbeef' WHERE job=?",
                (pr_url, job_id),
            )
        kanban.sync_job(factory.store, job_id)
        ticket = self._read_tickets()[0]
        self.assertEqual(pr_url, ticket['pr_url'])
        self.assertEqual([pr_url], ticket['pr_urls'])
        self.assertEqual(f'sf-task/{job_id}/update-app', ticket['branch'])
        self.assertEqual('review', ticket['status'])

        merged_notice(factory.store, {'head': {'sha': 'deadbeef'}, 'html_url': pr_url}, '12345678')
        ticket = self._read_tickets()[0]
        self.assertEqual('done', ticket['status'])
        self.assertEqual('Fusionnée', ticket['progress'])

        # Another sync never drags a Done ticket back to Review
        again = kanban.sync_board(factory, launcher=launched.append)
        self.assertFalse(again['wrote'])
        self.assertEqual('done', self._read_tickets()[0]['status'])

    def test_clarify_question_and_answer_relaunch(self):
        factory = Factory(self.home, agent=_FakeAgent(question='Quelle couleur pour le bouton ?'))
        kanban.configure(factory.store, self.board)
        self._write_tickets([self._make_ticket('Changer la couleur', project_path=self.repo)])

        launched = []
        job_id = kanban.sync_board(factory, launcher=launched.append)['launched'][0]
        factory.run(job_id)

        ticket = self._read_tickets()[0]
        self.assertEqual('in_progress', ticket['status'])
        self.assertTrue(ticket['needs_attention'])
        self.assertIn('Quelle couleur pour le bouton ?', ticket['error'])

        # Answer via SF -> clears attention and next sync relaunches the kanban-origin job
        factory.answer(job_id, 'Vert émeraude')
        ticket = self._read_tickets()[0]
        self.assertNotIn('needs_attention', ticket)
        self.assertNotIn('error', ticket)

        relaunch = []
        res = kanban.sync_board(factory, launcher=relaunch.append)
        self.assertEqual([job_id], res['launched'])
        self.assertEqual('in_progress', self._read_tickets()[0]['status'])

    def test_failed_job_dragged_back_to_todo_resumes_and_relaunches(self):
        factory = Factory(self.home, agent=_FakeAgent(fail_review=True))
        factory.register('alpha', self.repo, attempts=1)
        kanban.configure(factory.store, self.board)
        self._write_tickets([self._make_ticket('Tâche qui échoue', project_path=self.repo)])

        job_id = kanban.sync_board(factory, launcher=lambda _: None)['launched'][0]
        factory.run(job_id)
        self.assertEqual('failed', factory.store.job(job_id)['state'])

        ticket = self._read_tickets()[0]
        self.assertEqual('in_progress', ticket['status'])
        self.assertTrue(ticket['needs_attention'])
        self.assertTrue(ticket['error'])

        # User drags failed ticket back to Todo -> sync resumes & relaunches
        ticket['status'] = 'todo'
        self._write_tickets([ticket])
        relaunched = []
        res = kanban.sync_board(factory, launcher=relaunched.append)
        self.assertEqual([job_id], res['resumed'])
        self.assertEqual([job_id], res['launched'])
        self.assertEqual('in_progress', self._read_tickets()[0]['status'])
        self.assertNotIn('needs_attention', self._read_tickets()[0])

    def test_interrupted_job_recovery_and_desk_tasks_dispatches_next(self):
        kanban.configure(self.factory.store, self.board, max_parallel=1)
        t1 = self._make_ticket('Job 1', project_path=self.repo)
        t2 = self._make_ticket('Job 2', project_path=self.repo)
        self._write_tickets([t1, t2])

        launched = []
        res = kanban.sync_board(self.factory, launcher=launched.append)
        j1, j2 = [item['job_id'] for item in res['submitted']]
        self.assertEqual([j1], launched)

        # Simulate j1 crashed while in 'running' state on its final allowed attempt (no lock held)
        j1_profile = self.factory.store.job(j1)['profile']
        final_attempt = int(j1_profile['attempts'])
        self.factory.store.record(j1, 'running', str(final_attempt), state='running', attempt=final_attempt)
        kanban.sync_board(self.factory, launch=False)
        card1 = self._read_tickets()[0]
        self.assertTrue(card1['needs_attention'])
        self.assertIn('interrompue', card1['error'].lower())

        # Drag interrupted card back to Todo -> resumes cleanly and preserves attempt budget
        card1['status'] = 'todo'
        self._write_tickets([card1, self._read_tickets()[1]])
        resumed_launch = []
        res2 = kanban.sync_board(self.factory, launcher=resumed_launch.append)
        self.assertEqual([j1], res2['resumed'])
        self.assertEqual([j1], resumed_launch)
        self.assertGreaterEqual(self.factory.store.job(j1)['profile']['attempts'], final_attempt + 1)

        # When desk_tasks finishes j1 (verified), dispatch_next automatically starts j2
        self.factory.store.record(j1, 'verified', 'abc', state='verified')
        with patch('softwarefactory.engine.Factory.run', return_value={'state': 'verified'}), \
                patch('softwarefactory.desk_tasks.launch') as next_launch:
            desk_tasks.main(str(self.home), 'run', j1)
        next_launch.assert_called_once()
        self.assertEqual(('run', j2), next_launch.call_args.args[1:])

    def test_bidirectional_sf_terminal_creates_card_and_respects_deletion(self):
        kanban.configure(self.factory.store, self.board)
        with patch('softwarefactory.desk_tasks.launch') as desk_launch:
            desk = Desk(self.factory, self.repo)
            desk.message('Ajouter un raccourci clavier\n\nCmd+K ouvre la recherche.')
        self.assertEqual(1, desk_launch.call_count)
        job_id = desk.job

        tickets = self._read_tickets()
        self.assertEqual(1, len(tickets))
        card = tickets[0]
        self.assertEqual(job_id, card['job_id'])
        self.assertEqual('Ajouter un raccourci clavier', card['title'])
        self.assertEqual('Ajouter un raccourci clavier\n\nCmd+K ouvre la recherche.', card['description'])
        self.assertEqual(str(self.repo), card['project_path'])
        self.assertEqual('alpha', card['project_name'])
        self.assertEqual('todo', card['status'])

        # An sf-origin queued job sitting in Todo is NOT auto-hijacked by kanban sync
        launched = []
        res = kanban.sync_board(self.factory, launcher=launched.append)
        self.assertEqual([], res['launched'])

        # Moving it to In Progress in Mimpli DOES launch it
        card['status'] = 'in_progress'
        self._write_tickets([card])
        res = kanban.sync_board(self.factory, launcher=launched.append)
        self.assertEqual([job_id], res['launched'])

        # Deleting the card in Mimpli must NOT be resurrected on later SF updates
        self._write_tickets([])
        self.factory.store.record(job_id, 'verified', 'abc123', state='verified')
        self.assertEqual([], self._read_tickets())

    def test_launchd_plist_generation_and_cli_commands(self):
        plist_dir = self.root / 'LaunchAgents'
        log_dir = self.root / 'Logs'
        with patch('softwarefactory.kanban_launchd.sys.platform', 'darwin'):
            installed = kanban_launchd.install(
                self.factory.store,
                kanban_file=self.board,
                max_parallel=3,
                trigger_status='todo',
                sf_bin='/Users/test/.local/bin/sf',
                plist_dir=plist_dir,
                log_dir=log_dir,
                load=False,
            )
        self.assertTrue(installed['enabled'])
        self.assertEqual(3, installed['max_parallel'])
        self.assertEqual('todo', installed['trigger_status'])
        plist_file = Path(installed['plist'])
        self.assertTrue(plist_file.is_file())
        self.assertTrue(self.board.is_file())

        data = plistlib.loads(plist_file.read_bytes())
        self.assertEqual(kanban_launchd.LABEL, data['Label'])
        self.assertTrue(data['AbandonProcessGroup'])
        self.assertEqual('Standard', data['ProcessType'])
        self.assertTrue(data['RunAtLoad'])
        self.assertEqual(2, data['ThrottleInterval'])
        self.assertEqual(30, data['StartInterval'])
        self.assertIn(str(self.board.resolve()), data['WatchPaths'])
        self.assertIn(str(self.board.resolve().parent), data['WatchPaths'])
        self.assertEqual(
            ['/Users/test/.local/bin/sf', '--home', str(self.home.resolve()), 'kanban', 'sync', '--quiet'],
            data['ProgramArguments'],
        )
        self.assertIn('/opt/homebrew/bin', data['EnvironmentVariables']['PATH'])

        # CLI round-trip
        root_parser = parser()
        status_args = root_parser.parse_args(['--home', str(self.home), 'kanban', 'status'])
        with patch('softwarefactory.kanban_launchd.is_loaded', return_value=False):
            st = dispatch(self.factory, status_args)
        self.assertTrue(st['enabled'])
        self.assertEqual(str(self.board.resolve()), st['kanban_file'])

        sync_args = root_parser.parse_args(['--home', str(self.home), 'kanban', 'sync', '--no-launch'])
        sync_res = dispatch(self.factory, sync_args)
        self.assertEqual(str(self.board.resolve()), sync_res['kanban_file'])

        with patch('softwarefactory.kanban_launchd.sys.platform', 'darwin'):
            uninstalled = kanban_launchd.uninstall(self.factory.store, plist_dir=plist_dir, unload=False)
        self.assertTrue(uninstalled['removed'])
        self.assertFalse(uninstalled['enabled'])
        self.assertFalse(plist_file.exists())

    def test_systemd_unit_generation_and_lifecycle_on_linux(self):
        unit_dir = self.root / 'systemd'
        log_dir = self.root / 'linux-logs'
        calls = []

        def fake_systemctl(*args, check=False):
            calls.append(args)
            if args and args[0] == 'is-active':
                return type('P', (), {'returncode': 0, 'stdout': 'active\n', 'stderr': ''})()
            return type('P', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

        with patch('softwarefactory.kanban_launchd.sys.platform', 'linux'), \
             patch('softwarefactory.kanban_launchd._systemctl', side_effect=fake_systemctl):
            installed = kanban_launchd.install(
                self.factory.store,
                kanban_file=self.board,
                max_parallel=4,
                trigger_status='todo',
                sf_bin='/home/agentia/.local/bin/sf',
                plist_dir=unit_dir,
                log_dir=log_dir,
                load=True,
            )
            self.assertEqual(installed['backend'], 'systemd')
            self.assertEqual(installed['label'], kanban_launchd.SYSTEMD_UNIT_PREFIX)
            self.assertTrue(installed['loaded'])

            service_file = Path(installed['units']['service'])
            path_file = Path(installed['units']['path'])
            timer_file = Path(installed['units']['timer'])
            self.assertTrue(service_file.is_file())
            self.assertTrue(path_file.is_file())
            self.assertTrue(timer_file.is_file())

            service_text = service_file.read_text(encoding='utf-8')
            self.assertIn('Type=oneshot', service_text)
            self.assertIn('KillMode=process', service_text)
            self.assertIn('StartLimitIntervalSec=0', service_text)
            self.assertIn('/home/agentia/.local/bin/sf', service_text)
            self.assertIn('kanban" "sync" "--quiet"', service_text)

            path_text = path_file.read_text(encoding='utf-8')
            self.assertIn(f'PathModified={self.board.resolve()}', path_text)
            self.assertNotIn('PathExists=', path_text)

            timer_text = timer_file.read_text(encoding='utf-8')
            self.assertIn('OnUnitActiveSec=30s', timer_text)

            # Preserves custom Environment= across reinstall
            service_file.write_text(
                service_text.replace(
                    'Type=oneshot\n',
                    'Type=oneshot\nEnvironment="CUSTOM_LINUX_VAR=keep-me"\n',
                ),
                encoding='utf-8',
            )
            kanban_launchd.install(
                self.factory.store,
                kanban_file=self.board,
                sf_bin='/home/agentia/.local/bin/sf',
                plist_dir=unit_dir,
                log_dir=log_dir,
                load=False,
            )
            self.assertIn('Environment="CUSTOM_LINUX_VAR=keep-me"', service_file.read_text(encoding='utf-8'))

            st = kanban_launchd.service_status(self.factory.store, plist_dir=unit_dir)
            self.assertEqual(st['backend'], 'systemd')
            self.assertTrue(st['plist_installed'])
            self.assertTrue(st['loaded'])

            kanban_launchd.stop(self.factory.store, plist_dir=unit_dir, kill_processes=False)
            kanban_launchd.start(self.factory.store, plist_dir=unit_dir)
            kanban_launchd.restart(self.factory.store, plist_dir=unit_dir, kill=True)

            uninstalled = kanban_launchd.uninstall(self.factory.store, plist_dir=unit_dir, unload=True, stop_processes=False)
            self.assertTrue(uninstalled['removed'])
            self.assertFalse(service_file.exists())
            self.assertFalse(path_file.exists())
            self.assertFalse(timer_file.exists())

    def test_launchd_merged_path_includes_cargo_bin(self):
        cargo_bin = str(Path.home() / '.cargo/bin')
        merged = kanban_launchd.merged_path('/usr/bin:/bin').split(':')
        self.assertIn(cargo_bin, merged)
        self.assertEqual(1, merged.count(cargo_bin))

        deduped = kanban_launchd.merged_path(f'{cargo_bin}:/usr/bin').split(':')
        self.assertEqual(1, deduped.count(cargo_bin))
        self.assertEqual(cargo_bin, deduped[0])

        payload = kanban_launchd.build_plist(
            self.home,
            self.board,
            sf_bin='/Users/test/.local/bin/sf',
            path_env='/usr/bin',
        )
        self.assertIn(cargo_bin, payload['EnvironmentVariables']['PATH'].split(':'))

    def test_prelaunch_replies_on_ideas_card_are_folded_into_submitted_request_and_ideator_context(self):
        from softwarefactory import ideas

        kanban.configure(self.factory.store, self.board)
        self.factory.register('alpha', self.repo)
        ideas.policy(self.factory.store, 'alpha', enabled=True, max_ideas=4, guidance='Robustesse')

        idea_card = self._make_ticket(
            'Ajouter un export CSV',
            description='Exporter les données filtrées depuis le tableau.',
            status='ideas',
            project_path=self.repo,
            project_name='alpha',
            replies=[
                {'id': str(uuid.uuid4()).upper(), 'author': 'user', 'text': 'Uniquement pour les admins', 'created_at': '2026-11-30T00:01:00Z'},
                {'id': str(uuid.uuid4()).upper(), 'author': 'user', 'text': 'Séparateur point-virgule UTF-8 BOM', 'created_at': '2026-11-30T00:02:00Z'},
            ],
        )
        rejected_card = self._make_ticket(
            'Ajouter un export PDF',
            description='Générer un PDF.',
            status='rejected',
            project_path=self.repo,
            project_name='alpha',
            replies=[{'id': str(uuid.uuid4()).upper(), 'author': 'user', 'text': 'Pas de PDF, on reste sur CSV uniquement', 'created_at': '2026-11-30T00:00:30Z'}],
        )
        self._write_tickets([idea_card, rejected_card])

        # While still in 'ideas', replies do NOT submit a dev job (they only queue refinement)
        refined = []
        res0 = kanban.sync_board(
            self.factory,
            launcher=lambda _: None,
            ideas_launcher=lambda _: None,
            refine_idea_launcher=refined.append,
        )
        self.assertEqual([], res0['submitted'])
        self.assertEqual([idea_card['id']], refined)

        # Ideator receives user_replies from rejected and existing ideas
        captured_prompts = []

        class _CaptureIdeator:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                captured_prompts.append(prompt)
                return {'summary': 'ok', 'ideas': []}

        self.factory.agent = _CaptureIdeator()
        ideas.generate(self.factory, 'alpha', force=True)
        self.assertEqual(1, len(captured_prompts))
        self.assertIn('Pas de PDF, on reste sur CSV uniquement', captured_prompts[0])
        self.assertIn('Uniquement pour les admins', captured_prompts[0])

        # User drags idea card to Todo -> submitted request includes both user replies!
        tickets = self._read_tickets()
        tickets[0]['status'] = 'todo'
        self._write_tickets(tickets)

        launched = []
        res = kanban.sync_board(
            self.factory,
            launcher=launched.append,
            ideas_launcher=lambda _: None,
            refine_idea_launcher=refined.append,
        )
        self.assertEqual(1, len(res['submitted']))
        job_id = res['submitted'][0]['job_id']
        job = self.factory.store.job(job_id)
        self.assertIn('Ajouter un export CSV', job['request'])
        self.assertIn('Exporter les données filtrées depuis le tableau.', job['request'])
        self.assertIn('Précisions utilisateur', job['request'])
        self.assertIn('- Uniquement pour les admins', job['request'])
        self.assertIn('- Séparateur point-virgule UTF-8 BOM', job['request'])

    def test_reply_on_queued_and_live_running_jobs_is_preserved_and_applied(self):
        prompts_by_role = {'coordinator': [], 'worker': [], 'reviewer': []}

        class _PromptCapturingAgent(_FakeAgent):
            def invoke(self, role, prompt, checkout, output, deadline, lock_fd, model):
                if role in prompts_by_role:
                    prompts_by_role[role].append(prompt)
                if role == 'revision-router':
                    return {'tasks': ['update-app'], 'replan': False, 'reason': 'ok'}
                return super().invoke(role, prompt, checkout, output, deadline, lock_fd, model)

        factory = Factory(self.home, agent=_PromptCapturingAgent())
        kanban.configure(factory.store, self.board, max_parallel=1)

        t1 = self._make_ticket('Tâche 1', project_path=self.repo)
        t2 = self._make_ticket('Tâche 2', project_path=self.repo)
        self._write_tickets([t1, t2])

        launched = []
        first = kanban.sync_board(factory, launcher=launched.append)
        j1, j2 = [item['job_id'] for item in first['submitted']]
        self.assertEqual([j1], launched)

        # Hold j1 live while j2 sits queued in Todo
        with factory.store.claim(j1):
            factory.store.record(j1, 'running', '1', state='running')
            factory.store.record(j1, 'coordinator_started')

            # User replies on BOTH the live job (j1) and the queued job (j2)
            tickets = self._read_tickets()
            tickets[0]['review_feedback'] = 'Garder aussi la compatibilité mobile'
            tickets[1]['review_feedback'] = 'Utiliser le format ISO pour les dates'
            self._write_tickets(tickets)

            mid = kanban.sync_board(factory, launcher=launched.append)
            # j2 (queued) immediately records the user_note without error
            self.assertEqual([j2], mid['noted'])
            self.assertEqual([], mid['errors'])
            self.assertEqual(['Utiliser le format ISO pour les dates'], factory.status(j2)['user_notes'])

            after_mid = self._read_tickets()
            # j1 (live) keeps review_feedback queued, shows 'Retour en file', and does NOT flag attention
            self.assertEqual('Garder aussi la compatibilité mobile', after_mid[0].get('review_feedback'))
            self.assertNotIn('needs_attention', after_mid[0])
            self.assertNotIn('error', after_mid[0])
            self.assertIn('Retour en file', after_mid[0].get('progress', ''))
            # j2 (queued) cleared review_feedback after attaching the user_note
            self.assertNotIn('review_feedback', after_mid[1])

        # Run j2 -> coordinator, worker, and reviewer all receive user_notes!
        status2 = factory.run(j2)
        self.assertEqual('verified', status2['state'])
        self.assertIn('Utiliser le format ISO pour les dates', prompts_by_role['coordinator'][-1])
        self.assertIn('Utiliser le format ISO pour les dates', prompts_by_role['worker'][-1])
        self.assertIn('Utiliser le format ISO pour les dates', prompts_by_role['reviewer'][-1])

        # Now j1 finishes (verified) and lock is released -> next sync auto-applies its queued reply as a revision!
        factory.store.record(j1, 'verified', 'abc123', state='verified')
        relaunched = []
        after_finish = kanban.sync_board(factory, launcher=relaunched.append)
        self.assertEqual([j1], after_finish['revised'])
        self.assertEqual([j1], relaunched)
        self.assertEqual('Garder aussi la compatibilité mobile', factory.store.job(j1)['feedback'])
        self.assertNotIn('review_feedback', self._read_tickets()[0])

    def test_retargeting_ticket_project_cancels_wrong_job_and_submits_on_new_project(self):
        from softwarefactory import unblocker

        factory = self.factory
        kanban.configure(factory.store, self.board)

        # Create a second git repository for ProjetB
        repo_b = _init_repo(self.root / 'repos' / 'ProjetB', filename='README.md', content='# ProjetB\n')

        # Initially ticket is submitted on self.repo (wrong project)
        ticket = self._make_ticket('Confirmer avant suppression de formation', project_path=self.repo)
        self._write_tickets([ticket])
        launched1 = []
        first = kanban.sync_board(factory, launcher=launched1.append)
        old_job = first['submitted'][0]['job_id']
        factory.store.record(old_job, 'question', 'Fichier introuvable dans ce dépôt', state='clarify')

        # User fixes the project on the Kanban card to ProjetB
        tickets = self._read_tickets()
        tickets[0]['project_name'] = 'ProjetB'
        tickets[0]['project_path'] = str(repo_b)
        tickets[0]['replies'] = [{'author': 'user', 'text': 'Page /formations'}]
        self._write_tickets(tickets)

        launched2 = []
        second = kanban.sync_board(factory, launcher=launched2.append)
        self.assertEqual(len(second['submitted']), 1)
        new_job = second['submitted'][0]['job_id']
        self.assertNotEqual(new_job, old_job)
        self.assertEqual(second['submitted'][0]['project'], 'ProjetB')
        self.assertEqual(launched2, [new_job])

        # Old job is cancelled, excluded from unblocker, and ticket now points to new_job on ProjetB
        self.assertEqual(factory.store.job(old_job)['state'], 'cancelled')
        self.assertEqual(factory.store.job(new_job)['project'], 'ProjetB')
        self.assertEqual(Path(factory.store.job(new_job)['profile']['repo']).resolve(), repo_b.resolve())
        self.assertIn('Page /formations', factory.store.job(new_job)['request'])
        self.assertNotIn(old_job, [c['job_id'] for c in unblocker.blocked_candidates(factory.store)])

        after = self._read_tickets()[0]
        self.assertEqual(after['job_id'], new_job)
        self.assertEqual(after['project_name'], 'ProjetB')

        # Moving the card back to self.repo later does not collide on UNIQUE(project, source)
        after['project_name'] = self.repo.name
        after['project_path'] = str(self.repo)
        self._write_tickets([after])
        launched3 = []
        third = kanban.sync_board(factory, launcher=launched3.append)
        self.assertEqual(len(third['submitted']), 1)
        third_job = third['submitted'][0]['job_id']
        self.assertNotIn(third_job, (old_job, new_job))
        self.assertEqual(factory.store.job(new_job)['state'], 'cancelled')

    def test_concurrent_review_to_merge_drag_during_sync_never_reverts_and_enqueues_both(self):
        from softwarefactory import merge_queue, pull_inbox

        factory = self.factory
        kanban.configure(factory.store, self.board)
        factory.register('alpha', self.repo)

        j1 = factory.submit('alpha', 'Card 1', source='mimpli:CARD-M1')
        j2 = factory.submit('alpha', 'Card 2', source='mimpli:CARD-M2')
        j3 = factory.submit('alpha', 'Card 3', source='mimpli:CARD-M3')
        for jid, num in ((j1, 10), (j2, 11), (j3, 12)):
            factory.store.record(jid, 'pr_opened', f'https://github.com/org/alpha/pull/{num}')
            factory.store.record(jid, 'verified', 'abc123', state='verified', candidate='abc123')

        # Card 1 dragged to Merge; Card 2 & Card 3 still in Review at start of sync
        tickets = [
            {
                'id': 'CARD-M1',
                'title': 'Card 1',
                'description': '',
                'status': 'merge',
                'project_name': 'alpha',
                'project_path': str(self.repo),
                'job_id': j1,
                'pr_url': 'https://github.com/org/alpha/pull/10',
                'pr_urls': ['https://github.com/org/alpha/pull/10'],
                'progress': 'Vérifié · 1 PR',
                'created_at': '2026-11-30T10:00:00Z',
                'updated_at': '2026-11-30T11:00:00Z',
            },
            {
                'id': 'CARD-M2',
                'title': 'Card 2',
                'description': '',
                'status': 'review',
                'project_name': 'alpha',
                'project_path': str(self.repo),
                'job_id': j2,
                'pr_url': 'https://github.com/org/alpha/pull/11',
                'pr_urls': ['https://github.com/org/alpha/pull/11'],
                'progress': 'Vérifié · 1 PR',
                'created_at': '2026-11-30T10:00:00Z',
                'updated_at': '2026-11-30T10:00:00Z',
            },
            {
                'id': 'CARD-M3',
                'title': 'Card 3',
                'description': '',
                'status': 'review',
                'project_name': 'alpha',
                'project_path': str(self.repo),
                'job_id': j3,
                'pr_url': 'https://github.com/org/alpha/pull/12',
                'pr_urls': ['https://github.com/org/alpha/pull/12'],
                'progress': 'Vérifié · 1 PR',
                'created_at': '2026-11-30T10:00:00Z',
                'updated_at': '2026-11-30T10:00:00Z',
            },
        ]
        self._write_tickets(tickets)

        list_open_calls = []

        def fake_list_open(repo_root, slug):
            list_open_calls.append(slug)
            # Simulate Mimpli user dragging Card 2 to Merge, pausing Card 3, and adding Card 4
            # WHILE `sf kanban sync` is blocked inside `gh api`!
            if len(list_open_calls) == 1:
                live_doc = kanban.read_board(self.board)
                for item in live_doc['tickets']:
                    if item['id'] == 'CARD-M2':
                        item['status'] = 'merge'
                        item['updated_at'] = '2026-11-30T11:00:01Z'
                    elif item['id'] == 'CARD-M3':
                        item['paused'] = True
                        item['progress'] = 'En pause'
                        item['updated_at'] = '2026-11-30T11:00:02Z'
                live_doc['tickets'].append(
                    {
                        'id': 'CARD-NEW-CONCURRENT',
                        'title': 'Créée pendant le sync',
                        'description': '',
                        'status': 'ideas',
                        'project_name': 'alpha',
                        'project_path': str(self.repo),
                        'created_at': '2026-11-30T11:00:03Z',
                        'updated_at': '2026-11-30T11:00:03Z',
                    }
                )
                kanban.write_board(self.board, live_doc)
            return [
                {'number': 10, 'title': 'PR 10', 'head': 'aaa10', 'base': 'dev'},
                {'number': 11, 'title': 'PR 11', 'head': 'bbb11', 'base': 'dev'},
                {'number': 12, 'title': 'PR 12', 'head': 'ccc12', 'base': 'dev'},
            ]

        merges_launched = []
        with patch.object(kanban, 'github_origin', return_value=('origin', 'org/alpha')), \
                patch.object(pull_inbox, 'list_open', side_effect=fake_list_open):
            res = kanban.sync_board(
                factory,
                launch=True,
                launcher=lambda j: None,
                merge_launcher=lambda r, s: merges_launched.append(s),
                ideas_launcher=lambda p: None,
                unblock_launcher=lambda j: None,
            )

        # Open PRs fetched only once across both passes via open_prs_cache
        self.assertEqual(list_open_calls, ['org/alpha'])
        # Both Card 1 (PR #10) and concurrently dragged Card 2 (PR #11) were enqueued
        queued_prs = sorted(item['pr'] for item in res['merged_queued'])
        self.assertEqual(queued_prs, [10, 11])
        queue_nums = sorted(row['number'] for row in merge_queue.entries(factory.store, 'org/alpha'))
        self.assertEqual(queue_nums, [10, 11])

        after = {t['id']: t for t in self._read_tickets()}
        self.assertEqual(after['CARD-M1']['status'], 'merge')
        self.assertEqual(after['CARD-M1'].get('progress'), 'Fusion en file · PR #10')
        # Card 2 NEVER bounced back to Review!
        self.assertEqual(after['CARD-M2']['status'], 'merge')
        self.assertEqual(after['CARD-M2'].get('progress'), 'Fusion en file · PR #11')
        # Card 3 kept its concurrent Pause click
        self.assertTrue(after['CARD-M3'].get('paused'))
        # Card 4 created concurrently was never wiped
        self.assertIn('CARD-NEW-CONCURRENT', after)

    def test_resume_requested_resumes_failed_card_in_place(self):
        factory = self.factory
        kanban.configure(factory.store, self.board, max_parallel=2)
        factory.register('alpha', self.repo)
        job_id = factory.submit('alpha', 'Corriger un bug bloqué', source='mimpli:CARD-FAIL')
        factory.store.record(job_id, 'failed', 'Tests en échec', state='failed', feedback='Tests en échec')
        kanban.write_board(self.board, {'version': 1, 'tickets': [
            {
                'id': 'CARD-FAIL',
                'title': 'Corriger un bug bloqué',
                'description': '',
                'status': 'in_progress',
                'project_name': 'alpha',
                'project_path': str(self.repo),
                'job_id': job_id,
                'needs_attention': False,
                'resume_requested': True,
                'progress': 'Reprise…',
                'created_at': '2026-11-30T11:00:00Z',
                'updated_at': '2026-11-30T11:00:05Z',
            }
        ]})
        launched = []
        res = kanban.sync_board(
            factory,
            launch=True,
            launcher=launched.append,
            ideas_launcher=lambda p: None,
            unblock_launcher=lambda j: None,
        )
        self.assertEqual(res['resumed'], [job_id])
        self.assertEqual(launched, [job_id])
        self.assertEqual(factory.store.job(job_id)['state'], 'retry')
        ticket = self._read_tickets()[0]
        self.assertEqual(ticket['status'], 'in_progress')
        self.assertFalse(ticket.get('resume_requested', False))
        self.assertFalse(ticket.get('needs_attention', False))
        self.assertIsNone(ticket.get('error'))

    def test_resume_requested_requeues_blocked_merge_card(self):
        from softwarefactory import merge_queue, pull_inbox

        factory = self.factory
        kanban.configure(factory.store, self.board, max_parallel=2)
        factory.register('alpha', self.repo)
        job_id = factory.submit('alpha', 'PR bloquée en fusion', source='mimpli:CARD-MERGE')
        factory.store.record(job_id, 'pr_opened', 'https://github.com/org/alpha/pull/42')
        factory.store.record(job_id, 'verified', 'ok', state='verified')
        merge_queue.enqueue(
            factory.store,
            'org/alpha',
            [{'number': 42, 'title': 'PR 42', 'head': 'oldsha', 'base': 'dev'}],
            'agent',
            'codex',
            'alpha',
        )
        with factory.store.connection() as db:
            db.execute("UPDATE merge_queue SET state='blocked', detail='Conflit' WHERE slug='org/alpha' AND number=42")

        kanban.write_board(self.board, {'version': 1, 'tickets': [
            {
                'id': 'CARD-MERGE',
                'title': 'PR bloquée en fusion',
                'description': '',
                'status': 'merge',
                'project_name': 'alpha',
                'project_path': str(self.repo),
                'job_id': job_id,
                'pr_url': 'https://github.com/org/alpha/pull/42',
                'pr_urls': ['https://github.com/org/alpha/pull/42'],
                'resume_requested': True,
                'progress': 'Reprise fusion…',
                'created_at': '2026-11-30T11:00:00Z',
                'updated_at': '2026-11-30T11:00:05Z',
            }
        ]})

        merges_launched = []
        with patch.object(kanban, 'github_origin', return_value=('origin', 'org/alpha')), \
                patch.object(
                    pull_inbox,
                    'list_open',
                    return_value=[{'number': 42, 'title': 'PR 42', 'head': 'newsha42', 'base': 'dev'}],
                ):
            res = kanban.sync_board(
                factory,
                launch=True,
                launcher=lambda j: None,
                merge_launcher=lambda r, s: merges_launched.append(s),
                ideas_launcher=lambda p: None,
                unblock_launcher=lambda j: None,
            )

        self.assertEqual(merges_launched, ['org/alpha'])
        self.assertEqual([item['pr'] for item in res['merged_queued']], [42])
        entries = merge_queue.entries(factory.store, 'org/alpha')
        self.assertEqual(entries[0]['state'], 'queued')
        self.assertEqual(entries[0]['head'], 'newsha42')
        ticket = self._read_tickets()[0]
        self.assertEqual(ticket['status'], 'merge')
        self.assertEqual(ticket['progress'], 'Fusion en file · PR #42')
        self.assertFalse(ticket.get('resume_requested', False))
        self.assertFalse(ticket.get('needs_attention', False))


if __name__ == '__main__':
    unittest.main()
