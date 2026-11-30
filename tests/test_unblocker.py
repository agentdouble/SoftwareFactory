import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory, cli, desk_tasks, kanban, providers, unblocker
from softwarefactory.desk_state import Desk
from softwarefactory.desk_ui import Workspace
from softwarefactory.process import git
from softwarefactory.storage import FactoryError


def _init_project_repo(root):
    repo = root / 'project-repo'
    repo.mkdir()
    git(repo, 'init', '-b', 'dev')
    git(repo, 'config', 'user.email', 'test@example.com')
    git(repo, 'config', 'user.name', 'Test')
    (repo / 'app.py').write_text('VALUE = 1\n', encoding='utf-8')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'init')
    return repo.resolve()


def _init_fake_sf_repo(root):
    repo = root / 'fake-sf'
    (repo / 'softwarefactory').mkdir(parents=True)
    (repo / 'tests').mkdir(parents=True)
    (repo / 'softwarefactory' / '__init__.py').write_text('', encoding='utf-8')
    (repo / 'softwarefactory' / 'helper.py').write_text(
        'def broken_helper():\n    return "buggy"\n',
        encoding='utf-8',
    )
    (repo / 'tests' / 'test_helper.py').write_text(
        'import unittest\n'
        'from softwarefactory.helper import broken_helper\n\n'
        'class HelperTest(unittest.TestCase):\n'
        '    def test_helper(self):\n'
        '        self.assertIn(broken_helper(), ("buggy", "fixed"))\n',
        encoding='utf-8',
    )
    git(repo, 'init', '-b', 'feat/agent-settings')
    git(repo, 'config', 'user.email', 'test@example.com')
    git(repo, 'config', 'user.name', 'Test')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'initial sf')
    return repo.resolve()


class UnblockerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.factory = Factory(self.root / 'home')
        self.store = self.factory.store
        self.repo = _init_project_repo(self.root)
        self.sf_repo = _init_fake_sf_repo(self.root)
        self.board = self.root / 'kanban.json'
        kanban.configure(self.store, self.board)
        self.factory.register('demo', self.repo)

    def _create_failed_job(self, title, feedback, source):
        job_id = self.factory.submit('demo', title, source)
        self.store.record(job_id, 'failed', feedback, state='failed', feedback=feedback)
        return job_id

    def test_unblocker_role_fallback_and_independent_settings(self):
        providers.select(self.store, 'codex', 'medium', 'gpt-coord', role='coordinator')
        prefs = providers.role_preferences(self.store)
        self.assertEqual(prefs['coordinator'], prefs['unblocker'])

        providers.select(self.store, 'claude', 'max', 'opus-unblock', role='unblocker')
        prefs = providers.role_preferences(self.store)
        self.assertEqual(
            ('claude', 'max', 'opus-unblock'),
            (prefs['unblocker']['provider'], prefs['unblocker']['effort'], prefs['unblocker']['model']),
        )
        profile = providers.profile_for(self.store, self.store.profile('demo'))
        self.assertEqual('opus-unblock', providers.for_role(profile, 'unblocker')['model'])
        self.assertEqual('opus-unblock', providers.for_role(profile, 'unblocker-fixer')['model'])

    def test_unblock_policy_cli_and_tui_controls(self):
        cfg = unblocker.policy(self.store)
        self.assertFalse(cfg['enabled'])
        self.assertTrue(cfg['auto_fix_sf'])
        self.assertEqual(2, cfg['max_attempts_per_job'])

        args = cli.parser().parse_args([
            '--home', str(self.store.home),
            'unblock', 'policy', '--on', '--auto-fix-sf', 'off', '--max-attempts', '3', '--cooldown', '45',
            '--sf-repo', str(self.sf_repo),
        ])
        res = cli.dispatch(self.factory, args)
        self.assertTrue(res['enabled'])
        self.assertFalse(res['auto_fix_sf'])
        self.assertEqual(3, res['max_attempts_per_job'])
        self.assertEqual(45, res['cooldown_seconds'])
        self.assertEqual(str(self.sf_repo), res['sf_repo'])

        desk = Desk(self.factory, self.repo)
        ui = Workspace(desk)
        ui.show('unblock', focus=False)
        self.assertTrue(ui.unblock_enabled)
        self.assertFalse(ui.unblock_auto_fix)
        ui.toggle_unblock()
        self.assertFalse(unblocker.policy(self.store)['enabled'])
        ui.toggle_unblock_sf_fix()
        self.assertTrue(unblocker.policy(self.store)['auto_fix_sf'])
        with patch('softwarefactory.desk_tasks.launch') as launch_mock:
            ui.run_unblock_now()
        launch_mock.assert_called_once()
        self.assertEqual('unblock', launch_mock.call_args.args[1])

    def test_fix_sf_in_isolated_worktree_runs_tests_applies_and_resumes_related_jobs(self):
        j1 = self._create_failed_job('Exporter ZIP', 'EPERM node_modules/.vite-temp', 'mimpli:11111111-1111-1111-1111-111111111111')
        j2 = self._create_failed_job('Sélecteur avatar', 'EPERM node_modules/.vite-temp', 'mimpli:22222222-2222-2222-2222-222222222222')
        kanban.sync_job(self.store, j1, create_if_missing=True)
        kanban.sync_job(self.store, j2, create_if_missing=True)
        calls = []

        class _FixSFAgent:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                output.mkdir(parents=True, exist_ok=True)
                calls.append((role, Path(cwd)))
                if role == 'unblocker':
                    return {
                        'category': 'sf_bug',
                        'action': 'fix_sf',
                        'summary': 'Bug helper SoftwareFactory provoquant EPERM',
                        'sf_fix_instructions': 'Corriger broken_helper pour retourner fixed',
                        'sf_test_modules': ['tests/test_helper.py'],
                        'resume_feedback': 'Reprise après correctif SF.',
                        'human_message': '',
                        'related_job_ids': [j2],
                    }
                if role == 'unblocker-fixer':
                    (Path(cwd) / 'softwarefactory' / 'helper.py').write_text(
                        'def broken_helper():\n    return "fixed"\n',
                        encoding='utf-8',
                    )
                    (Path(cwd) / 'tests' / 'test_helper.py').write_text(
                        'import unittest\n'
                        'from softwarefactory.helper import broken_helper\n\n'
                        'class HelperTest(unittest.TestCase):\n'
                        '    def test_helper_fixed(self):\n'
                        '        self.assertEqual("fixed", broken_helper())\n',
                        encoding='utf-8',
                    )
                    return {
                        'fixed': True,
                        'summary': 'broken_helper retourne désormais fixed',
                        'test_modules': ['tests/test_helper.py'],
                        'commit_message': 'Fix broken_helper return value',
                    }
                raise AssertionError(f'rôle inattendu: {role}')

        self.factory.agent = _FixSFAgent()
        report = unblocker.run(self.factory, job_id=j1, sf_repo=self.sf_repo, dispatch=False)

        self.assertEqual('fixed_sf', report['state'])
        self.assertEqual([j1, j2], report['resumed_jobs'])
        self.assertTrue(report['sf_commit'])
        self.assertTrue(report['sf_branch'].startswith('sf-unblock/'))
        # Live SF repo was fast-forwarded cleanly with the tested fix!
        self.assertIn('return "fixed"', (self.sf_repo / 'softwarefactory' / 'helper.py').read_text(encoding='utf-8'))
        self.assertEqual(report['sf_commit'], git(self.sf_repo, 'rev-parse', 'HEAD'))
        # Both blocked jobs were cleanly resumed into retry with clean feedback
        self.assertEqual('retry', self.store.job(j1)['state'])
        self.assertEqual('retry', self.store.job(j2)['state'])
        self.assertEqual('Reprise après correctif SF.', self.store.job(j1)['feedback'])
        # Diagnosis and fixer ran inside isolated checkouts, never directly inside live sf_repo
        self.assertEqual(['unblocker', 'unblocker-fixer'], [r for r, _ in calls])
        for _, used_cwd in calls:
            self.assertNotEqual(self.sf_repo, used_cwd.resolve())
        # Persisted in SQLite and readable via get_run/list_runs
        loaded = unblocker.get_run(self.store, report['id'])
        self.assertEqual('fixed_sf', loaded['state'])
        self.assertEqual([j1, j2], loaded['resumed_jobs'])

    def test_fix_sf_aborts_when_tests_fail_without_touching_live_sf_repo(self):
        j1 = self._create_failed_job('Tâche bloquée', 'Bug SF', 'manual:fail-tests')
        before_head = git(self.sf_repo, 'rev-parse', 'HEAD')

        class _BrokenFixAgent:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                output.mkdir(parents=True, exist_ok=True)
                if role == 'unblocker':
                    return {
                        'category': 'sf_bug',
                        'action': 'fix_sf',
                        'summary': 'Bug SF à corriger',
                        'sf_fix_instructions': 'Corriger helper.py',
                        'sf_test_modules': ['tests/test_helper.py'],
                        'resume_feedback': '',
                        'human_message': '',
                        'related_job_ids': [],
                    }
                (Path(cwd) / 'softwarefactory' / 'helper.py').write_text(
                    'def broken_helper():\n    return "still_broken"\n',
                    encoding='utf-8',
                )
                return {
                    'fixed': True,
                    'summary': 'Tentative cassée',
                    'test_modules': ['tests/test_helper.py'],
                    'commit_message': 'Broken fix',
                }

        self.factory.agent = _BrokenFixAgent()
        report = unblocker.run(self.factory, job_id=j1, sf_repo=self.sf_repo, dispatch=False)
        self.assertEqual('fix_failed', report['state'])
        self.assertEqual([], report['resumed_jobs'])
        self.assertEqual(before_head, git(self.sf_repo, 'rev-parse', 'HEAD'))
        self.assertIn('return "buggy"', (self.sf_repo / 'softwarefactory' / 'helper.py').read_text(encoding='utf-8'))
        self.assertEqual('failed', self.store.job(j1)['state'])

    def test_fix_sf_preserves_dirty_conflicting_sf_repo_and_saves_branch(self):
        j1 = self._create_failed_job('Tâche bloquée', 'Bug SF conflit', 'manual:dirty-sf')
        before_head = git(self.sf_repo, 'rev-parse', 'HEAD')
        # Simulate another agent/user editing the same SF file locally
        local_edit = 'def broken_helper():\n    return "local_wip"\n'
        (self.sf_repo / 'softwarefactory' / 'helper.py').write_text(local_edit, encoding='utf-8')

        class _CleanFixAgent:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                output.mkdir(parents=True, exist_ok=True)
                if role == 'unblocker':
                    return {
                        'category': 'sf_bug',
                        'action': 'fix_sf',
                        'summary': 'Bug helper',
                        'sf_fix_instructions': 'Corriger helper',
                        'sf_test_modules': ['tests/test_helper.py'],
                        'resume_feedback': 'Reprise',
                        'human_message': '',
                        'related_job_ids': [],
                    }
                (Path(cwd) / 'softwarefactory' / 'helper.py').write_text(
                    'def broken_helper():\n    return "fixed"\n',
                    encoding='utf-8',
                )
                return {
                    'fixed': True,
                    'summary': 'Fix prêt sur branche',
                    'test_modules': ['tests/test_helper.py'],
                    'commit_message': 'Fix helper',
                }

        self.factory.agent = _CleanFixAgent()
        report = unblocker.run(self.factory, job_id=j1, sf_repo=self.sf_repo, dispatch=False)
        self.assertEqual('fix_branch_only', report['state'])
        self.assertTrue(report['sf_branch'].startswith('sf-unblock/'))
        # Local uncommitted edits and HEAD were NOT overwritten!
        self.assertEqual(before_head, git(self.sf_repo, 'rev-parse', 'HEAD'))
        self.assertEqual(local_edit, (self.sf_repo / 'softwarefactory' / 'helper.py').read_text(encoding='utf-8'))
        # Verified fix commit is safely preserved on sf-unblock/<run_id>
        branch_content = git(self.sf_repo, 'show', f"{report['sf_branch']}:softwarefactory/helper.py")
        self.assertIn('return "fixed"', branch_content)

    def test_kanban_auto_triggers_unblocker_skips_clarify_and_stops_after_escalation(self):
        clarify_job = self.factory.submit('demo', 'Question humaine', 'manual:clarify-1')
        self.store.record(clarify_job, 'question', 'Couleur du bouton ?', state='clarify')
        failed_job = self._create_failed_job('Tâche en échec', 'Secret API manquant', 'manual:failed-1')
        kanban.sync_job(self.store, clarify_job, create_if_missing=True)
        kanban.sync_job(self.store, failed_job, create_if_missing=True)
        self.assertEqual(2, len(kanban.read_board(self.board)['tickets']))

        # Disabled by default -> sync_board does not launch unblocker
        launched_unblocks = []
        res_off = kanban.sync_board(self.factory, launcher=lambda _: None, unblock_launcher=launched_unblocks.append)
        self.assertEqual([], res_off['unblocks_launched'])

        # Enable unblocker -> picks failed_job and NEVER picks clarify_job
        unblocker.policy(self.store, enabled=True, cooldown_seconds=0, max_attempts_per_job=2)
        res_on = kanban.sync_board(self.factory, launcher=lambda _: None, unblock_launcher=launched_unblocks.append)
        self.assertEqual([failed_job], res_on['unblocks_launched'])
        with self.assertRaisesRegex(FactoryError, 'clarify'):
            unblocker.run(self.factory, job_id=clarify_job, dispatch=False)

        # Escalate to human -> updates ticket error and NEVER auto-triggers again for the same failure
        class _EscalateAgent:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                output.mkdir(parents=True, exist_ok=True)
                return {
                    'category': 'needs_human',
                    'action': 'escalate_human',
                    'summary': 'Clé API Stripe requise',
                    'sf_fix_instructions': '',
                    'sf_test_modules': [],
                    'resume_feedback': '',
                    'human_message': 'Configurer STRIPE_API_KEY dans l’environnement local puis relancer.',
                    'related_job_ids': [],
                }

        self.factory.agent = _EscalateAgent()
        esc = unblocker.run(self.factory, job_id=failed_job, sf_repo=self.sf_repo, dispatch=False)
        self.assertEqual('escalated', esc['state'])
        tickets = kanban.read_board(self.board)['tickets']
        card = next(t for t in tickets if t.get('job_id') == failed_job)
        self.assertTrue(card['needs_attention'])
        self.assertIn('STRIPE_API_KEY', card['error'])

        # Next sync must NOT loop on the escalated failure
        launched_again = []
        res_after = kanban.sync_board(self.factory, launcher=lambda _: None, unblock_launcher=launched_again.append)
        self.assertEqual([], res_after['unblocks_launched'])

    def test_desk_tasks_unblock_invokes_unblocker_and_dispatches_next(self):
        with patch('softwarefactory.unblocker.run', return_value={'state': 'resumed'}) as run_mock, \
                patch('softwarefactory.kanban.dispatch_next') as dispatch_mock:
            desk_tasks.main(str(self.store.home), 'unblock', 'job123')
        run_mock.assert_called_once()
        self.assertEqual('job123', run_mock.call_args.kwargs['job_id'])
        dispatch_mock.assert_called_once()


if __name__ == '__main__':
    unittest.main()
