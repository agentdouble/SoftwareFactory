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

    def _create_merge_blocked_card(self, title, pr_number, error_detail, *, slug='owner/demo', source_id='m1'):
        from softwarefactory import merge_queue

        job_id = self.factory.submit('demo', title, f'mimpli:{source_id}')
        pr_url = f'https://github.com/{slug}/pull/{pr_number}'
        head = self.store.job(job_id)['base']
        self.store.record(job_id, 'verified', state='verified', candidate=head)
        with self.store.connection() as db:
            db.execute(
                """INSERT INTO task_outputs(job,task,wave,source,head,base_ref,state,url)
                   VALUES (?,?,?,?,?,?,'opened',?)""",
                (job_id, 'task-a', head, head, head, 'dev', pr_url),
            )
        merge_queue.enqueue(
            self.store,
            slug,
            [{'number': pr_number, 'title': title, 'head': head, 'base': 'dev'}],
            'agent',
            'claude',
            'demo',
        )
        with self.store.connection() as db:
            db.execute(
                "UPDATE merge_queue SET state='blocked', detail=? WHERE slug=? AND number=?",
                (error_detail, slug, pr_number),
            )
        doc = kanban.read_board(self.board)
        doc['tickets'].append({
            'id': source_id,
            'title': title,
            'description': title,
            'status': 'merge',
            'job_id': job_id,
            'pr_url': pr_url,
            'pr_urls': [pr_url],
            'project_name': 'demo',
            'project_path': str(self.repo),
            'created_at': '2026-11-30T00:00:00Z',
            'updated_at': '2026-11-30T00:00:00Z',
        })
        kanban.write_board(self.board, doc)
        return job_id, pr_url

    def test_merge_blocked_gets_fresh_unblocker_budget_after_prior_build_phase_runs(self):
        slug = 'owner/demo'
        job_id, _ = self._create_merge_blocked_card(
            'Persister contacts', 3, 'end-to-end proof failed', slug=slug, source_id='AAAA-1111'
        )
        # Simulate 4 prior build-phase unblocker runs (2 fixed_sf, 1 failed, 1 revised)
        for idx, (st, cat, act) in enumerate([
            ('fixed_sf', 'sf_bug', 'fix_sf'),
            ('failed', '', ''),
            ('failed', '', ''),
            ('revised', 'task_guidance', 'revise_job'),
        ]):
            unblocker._record_run(
                self.store,
                f'unblock-old-{idx}',
                job_id,
                'demo',
                f'old-fp-{idx}',
                kind='failed',
                category=cat,
                action=act,
                state=st,
                summary=f'old {idx}',
            )

        unblocker.policy(self.store, enabled=True, cooldown_seconds=120, max_attempts_per_job=2)
        launched = []
        with patch('softwarefactory.kanban.github_origin', return_value=(str(self.repo), slug)), \
                patch('softwarefactory.unblocker.github_origin', return_value=(str(self.repo), slug)):
            res = kanban.sync_board(
                self.factory,
                launcher=lambda _: None,
                merge_launcher=lambda r, s: None,
                ideas_launcher=lambda _: None,
                unblock_launcher=launched.append,
            )
            self.assertEqual([job_id], res['unblocks_launched'])

            # Escalating this merge_blocked failure stops auto-retry and is preserved by _sync_merge_ticket
            class _EscalateMerge:
                def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                    output.mkdir(parents=True, exist_ok=True)
                    return {
                        'category': 'needs_human',
                        'action': 'escalate_human',
                        'summary': 'Choix produit requis sur le conflit',
                        'sf_fix_instructions': '',
                        'sf_test_modules': [],
                        'resume_feedback': '',
                        'human_message': 'Trancher entre les deux libellés de bouton.',
                        'related_job_ids': [],
                    }

            self.factory.agent = _EscalateMerge()
            esc = unblocker.run(self.factory, job_id=job_id, sf_repo=self.sf_repo, dispatch=False)
            self.assertEqual('escalated', esc['state'])

            launched2 = []
            kanban.sync_board(
                self.factory,
                launcher=lambda _: None,
                merge_launcher=lambda r, s: None,
                ideas_launcher=lambda _: None,
                unblock_launcher=launched2.append,
            )
            self.assertEqual([], launched2)
            card = next(t for t in kanban.read_board(self.board)['tickets'] if t.get('job_id') == job_id)
            self.assertIn('Trancher entre les deux libellés', card['error'])

    def test_fix_sf_on_merge_blocked_requeues_target_and_related_blocked_merges(self):
        from softwarefactory import merge_queue

        slug = 'owner/demo'
        j1, u1 = self._create_merge_blocked_card('PR conflits 6', 6, 'HTTP 405 merge conflicts', slug=slug, source_id='BBBB-1111')
        j2, u2 = self._create_merge_blocked_card('PR conflits 7', 7, 'HTTP 405 merge conflicts', slug=slug, source_id='CCCC-2222')

        class _FixMergeSF:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                output.mkdir(parents=True, exist_ok=True)
                if role == 'unblocker':
                    return {
                        'category': 'sf_bug',
                        'action': 'fix_sf',
                        'summary': 'Bug SF de fusion',
                        'sf_fix_instructions': 'Corriger helper',
                        'sf_test_modules': ['tests/test_helper.py'],
                        'resume_feedback': 'Relancer la fusion',
                        'human_message': '',
                        'related_job_ids': [j2],
                    }
                (Path(cwd) / 'softwarefactory' / 'helper.py').write_text(
                    'def broken_helper():\n    return "fixed"\n', encoding='utf-8'
                )
                return {
                    'fixed': True,
                    'summary': 'Correctif fusion appliqué',
                    'test_modules': ['tests/test_helper.py'],
                    'commit_message': 'Fix merge bug',
                }

        self.factory.agent = _FixMergeSF()
        head = self.store.job(j1)['base']
        open_prs = [
            {'number': 6, 'title': 'PR conflits 6', 'head': head, 'base': 'dev', 'url': u1},
            {'number': 7, 'title': 'PR conflits 7', 'head': head, 'base': 'dev', 'url': u2},
        ]
        with patch('softwarefactory.unblocker.github_origin', return_value=(str(self.repo), slug)), \
                patch('softwarefactory.pull_inbox.list_open', return_value=open_prs):
            report = unblocker.run(self.factory, job_id=j1, sf_repo=self.sf_repo, dispatch=False)

        self.assertEqual('fixed_sf', report['state'])
        self.assertEqual([j1, j2], report['resumed_jobs'])
        states = {row['number']: row['state'] for row in merge_queue.entries(self.store, slug)}
        self.assertEqual({6: 'queued', 7: 'queued'}, states)

    def test_merge_card_displays_active_unblocker_progress_and_collects_merge_logs(self):
        import fcntl
        from softwarefactory import merge_queue

        slug = 'owner/demo'
        job_id, _ = self._create_merge_blocked_card('PR 8 bloquée', 8, 'proof failed', slug=slug, source_id='DDDD-3333')

        # Create sample merge-run and merge-proof logs
        merge_log_dir = merge_queue.directory(self.store, slug) / 'pr-8' / '100'
        merge_log_dir.mkdir(parents=True, exist_ok=True)
        (merge_log_dir / 'message.txt').write_text('{"approve": true, "reason": "ok"}', encoding='utf-8')
        proof_log_dir = self.store.directory(job_id) / 'pr-8-100' / 'proofs' / 'merge' / 'e2e'
        proof_log_dir.mkdir(parents=True, exist_ok=True)
        (proof_log_dir / 'output.log').write_text('SFACTORY_OBSERVED missing\n', encoding='utf-8')

        with patch('softwarefactory.unblocker.github_origin', return_value=(str(self.repo), slug)):
            cands = unblocker.blocked_candidates(self.store, kanban.read_board(self.board)['tickets'])
            diag = unblocker._collect_diagnostics(self.store, cands[0], cands, self.sf_repo)
        self.assertTrue(any(k.startswith('merge-msg:pr-8') for k in diag['logs']))
        self.assertTrue(any(k.startswith('merge-proof:e2e') for k in diag['logs']))
        self.assertIsNotNone(diag['target']['task_prs'])

        # Hold unblocker lock + active stage -> sync_board must show active Débloqueur status on Merge card
        lock_path = unblocker._job_lock_path(self.store, job_id)
        with lock_path.open('a') as lock_f:
            fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            unblocker._write_active(
                self.store,
                {'run_id': 'unblock-live', 'job_id': job_id, 'project': 'demo', 'stage': 'fixing_sf'},
                job_id=job_id,
            )
            try:
                with patch('softwarefactory.kanban.github_origin', return_value=(str(self.repo), slug)):
                    kanban.sync_board(
                        self.factory,
                        launcher=lambda _: None,
                        merge_launcher=lambda r, s: None,
                        ideas_launcher=lambda _: None,
                        unblock_launcher=lambda _: None,
                    )
            finally:
                unblocker._write_active(self.store, None, job_id=job_id)
                fcntl.flock(lock_f, fcntl.LOCK_UN)

        card = next(t for t in kanban.read_board(self.board)['tickets'] if t.get('job_id') == job_id)
        self.assertEqual('Débloqueur · corrige SoftwareFactory', card['progress'])
        self.assertFalse(card.get('needs_attention', False))
        self.assertIsNone(card.get('error'))

    def test_run_sf_tests_handles_bytes_timeout_output_without_crashing(self):
        import subprocess

        log_path = self.root / 'timeout-tests.log'
        timeout_exc = subprocess.TimeoutExpired(
            cmd=['python', '-m', 'unittest'],
            timeout=180,
            output=b'partial stdout \xc3\xa9',
            stderr=b'partial stderr',
        )
        with patch('softwarefactory.unblocker.subprocess.run', side_effect=timeout_exc):
            ok, tail = unblocker._run_sf_tests(self.sf_repo, ['tests/test_helper.py'], log_path)
        self.assertFalse(ok)
        self.assertIn('partial stdout é', tail)
        self.assertIn('partial stderr', tail)
        self.assertIn('Timeout des tests SoftwareFactory.', log_path.read_text(encoding='utf-8'))

    def test_internal_unblocker_crashes_do_not_exhaust_same_fp_budget(self):
        job_id = self._create_failed_job('Supprimer formation', 'revue en échec: No visual-review artifact', 'manual:crash-budget')
        kanban.sync_job(self.store, job_id, create_if_missing=True)
        cand = next(c for c in unblocker.blocked_candidates(self.store) if c['job_id'] == job_id)
        for idx in range(2):
            unblocker._record_run(
                self.store,
                f'unblock-crash-{idx}',
                job_id,
                'demo',
                cand['fingerprint'],
                kind='failed',
                category='',
                action='',
                state='failed',
                error='can only concatenate str (not "bytes") to str',
            )
        cfg = unblocker.policy(self.store, enabled=True, cooldown_seconds=0, max_attempts_per_job=2)
        self.assertTrue(unblocker.should_auto_unblock(self.store, cand, cfg=cfg))

    def test_parallel_fix_sf_defers_when_sibling_already_fixing_related_job(self):
        import fcntl

        j1 = self._create_failed_job('Job A', 'revue incomplète', 'manual:dup-fix-a')
        j2 = self._create_failed_job('Job B', 'résultat de revue sans critère unique', 'manual:dup-fix-b')
        kanban.sync_job(self.store, j1, create_if_missing=True)
        kanban.sync_job(self.store, j2, create_if_missing=True)

        roles = []

        class _DiagOnlyAgent:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                output.mkdir(parents=True, exist_ok=True)
                roles.append(role)
                if role == 'unblocker':
                    return {
                        'category': 'sf_bug',
                        'action': 'fix_sf',
                        'summary': 'Même bug format revue',
                        'sf_fix_instructions': 'Fix verdict',
                        'sf_test_modules': ['tests/test_helper.py'],
                        'resume_feedback': 'Reprise',
                        'human_message': '',
                        'related_job_ids': [j1],
                    }
                raise AssertionError(f'ne doit pas lancer {role} en doublon')

        self.factory.agent = _DiagOnlyAgent()
        unblocker.policy(self.store, enabled=True, max_parallel=2, cooldown_seconds=0)
        # Hold j1 active in fixing_sf covering j2
        lock_path = unblocker._job_lock_path(self.store, j1)
        with lock_path.open('a') as lock_f:
            fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            unblocker._write_active(
                self.store,
                {
                    'run_id': 'unblock-sibling',
                    'job_id': j1,
                    'project': 'demo',
                    'stage': 'fixing_sf',
                    'related_job_ids': [j2],
                },
                job_id=j1,
            )
            try:
                # find_next_blocked_batch skips j2 while j1 is covering it
                self.assertEqual([], unblocker.find_next_blocked_batch(self.store))
                self.assertEqual('Débloqueur · corrige SoftwareFactory', unblocker.active_label_for_job(self.store, j2))
                # Even if j2 was already diagnosing in parallel, fix_sf defers cleanly instead of duplicating fixer
                report = unblocker.run(self.factory, job_id=j2, sf_repo=self.sf_repo, dispatch=False)
                self.assertEqual('deferred', report['state'])
                self.assertEqual(['unblocker'], roles)
                self.assertEqual([], unblocker.list_runs(self.store, job_id=j2))
            finally:
                unblocker._write_active(self.store, None, job_id=j1)
                fcntl.flock(lock_f, fcntl.LOCK_UN)

    def test_fix_sf_self_repairs_failing_test_in_same_worktree_and_applies(self):
        j1 = self._create_failed_job('Tâche bloquée', 'Bug SF auto-réparable', 'manual:self-repair')
        fixer_prompts = []

        class _SelfRepairFixAgent:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                output.mkdir(parents=True, exist_ok=True)
                if role == 'unblocker':
                    return {
                        'category': 'sf_bug',
                        'action': 'fix_sf',
                        'summary': 'Bug helper',
                        'sf_fix_instructions': 'Corriger helper.py',
                        'sf_test_modules': ['tests/test_helper.py'],
                        'resume_feedback': 'Reprise',
                        'human_message': '',
                        'related_job_ids': [],
                    }
                fixer_prompts.append(prompt)
                if len(fixer_prompts) == 1:
                    (Path(cwd) / 'softwarefactory' / 'helper.py').write_text(
                        'def broken_helper():\n    return "still_broken"\n', encoding='utf-8'
                    )
                else:
                    self.assert_prompt_has_failure = 'AssertionError' in prompt or 'FAILED' in prompt
                    (Path(cwd) / 'softwarefactory' / 'helper.py').write_text(
                        'def broken_helper():\n    return "fixed"\n', encoding='utf-8'
                    )
                return {
                    'fixed': True,
                    'summary': 'Fix corrigé après retour de test',
                    'test_modules': ['tests/test_helper.py'],
                    'commit_message': 'Fix helper after test feedback',
                }

        agent = _SelfRepairFixAgent()
        self.factory.agent = agent
        report = unblocker.run(self.factory, job_id=j1, sf_repo=self.sf_repo, dispatch=False)
        self.assertEqual('fixed_sf', report['state'], report)
        self.assertEqual(2, len(fixer_prompts))
        self.assertTrue(getattr(agent, 'assert_prompt_has_failure', False))
        self.assertIn('return "fixed"', (self.sf_repo / 'softwarefactory' / 'helper.py').read_text(encoding='utf-8'))

    def test_blocked_merge_waits_while_sibling_pr_is_still_working_or_queued(self):
        from softwarefactory import merge_queue

        slug = 'owner/demo'
        job_id, url15 = self._create_merge_blocked_card('Multi-PR', 15, 'stale merge ref', slug=slug, source_id='MULTI-1')
        head = self.store.job(job_id)['base']
        url14 = f'https://github.com/{slug}/pull/14'
        with self.store.connection() as db:
            db.execute(
                """INSERT INTO task_outputs(job,task,wave,source,head,base_ref,state,url)
                   VALUES (?,?,?,?,?,?,'opened',?)""",
                (job_id, 'task-b', head, head, head, 'dev', url14),
            )
        merge_queue.enqueue(
            self.store,
            slug,
            [{'number': 14, 'title': 'Sibling', 'head': head, 'base': 'dev'}],
            'agent',
            'claude',
            'demo',
        )
        with self.store.connection() as db:
            db.execute("UPDATE merge_queue SET state='working' WHERE slug=? AND number=14", (slug,))
        doc = kanban.read_board(self.board)
        doc['tickets'][-1]['pr_urls'] = [url14, url15]
        kanban.write_board(self.board, doc)

        with patch('softwarefactory.unblocker.github_origin', return_value=(str(self.repo), slug)):
            self.assertEqual([], unblocker.blocked_candidates(self.store, kanban.read_board(self.board)['tickets']))
            with self.store.connection() as db:
                db.execute("UPDATE merge_queue SET state='merged' WHERE slug=? AND number=14", (slug,))
            cands = unblocker.blocked_candidates(self.store, kanban.read_board(self.board)['tickets'])
            self.assertEqual([job_id], [c['job_id'] for c in cands])

    def test_provider_change_reopens_escalated_job_refreshes_profile_and_kanban_preserves_notice(self):
        providers.select(self.store, 'claude', 'high', 'opus', role='reviewer')
        job_id = self._create_failed_job('Middleware', 'claude a quitté avec le code 1: 429 quota', 'manual:quota-esc')
        kanban.sync_job(self.store, job_id, create_if_missing=True)
        unblocker.policy(self.store, enabled=True, cooldown_seconds=120, max_attempts_per_job=2)

        class _EscalateQuota:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                output.mkdir(parents=True, exist_ok=True)
                return {
                    'category': 'needs_human',
                    'action': 'escalate_human',
                    'summary': 'Quota Claude atteint',
                    'sf_fix_instructions': '',
                    'sf_test_modules': [],
                    'resume_feedback': '',
                    'human_message': 'Quota Claude Code épuisé pour le rôle Reviewer.',
                    'related_job_ids': [],
                }

        self.factory.agent = _EscalateQuota()
        esc = unblocker.run(self.factory, job_id=job_id, sf_repo=self.sf_repo, dispatch=False)
        self.assertEqual('escalated', esc['state'])

        # Kanban sync must preserve Débloqueur notice instead of overwriting with raw stderr
        launched = []
        kanban.sync_board(self.factory, launcher=lambda _: None, unblock_launcher=launched.append)
        self.assertEqual([], launched)
        card = next(t for t in kanban.read_board(self.board)['tickets'] if t.get('job_id') == job_id)
        self.assertIn('Quota Claude Code épuisé', card['error'])

        # Switching reviewer provider in settings immediately reopens eligibility & resume refreshes profile!
        providers.select(self.store, 'codex', 'high', 'gpt-6.2-sol', role='reviewer')
        cand = next(c for c in unblocker.blocked_candidates(self.store) if c['job_id'] == job_id)
        self.assertTrue(unblocker.should_auto_unblock(self.store, cand))

        self.factory.resume(job_id, feedback='Relance sur Codex')
        self.assertEqual('codex', self.store.job(job_id)['profile']['roles']['reviewer']['provider'])

    def test_fixed_sf_does_not_exhaust_same_fp_budget(self):
        job_id = self._create_failed_job('Multi-PR', 'stale merge ref', 'manual:fixed-sf-budget')
        kanban.sync_job(self.store, job_id, create_if_missing=True)
        cand = next(c for c in unblocker.blocked_candidates(self.store) if c['job_id'] == job_id)
        unblocker._record_run(
            self.store, 'unblock-f1', job_id, 'demo', cand['fingerprint'],
            kind='failed', category='sf_bug', action='fix_sf', state='fixed_sf', summary='Fix 1',
        )
        unblocker._record_run(
            self.store, 'unblock-f2', job_id, 'demo', cand['fingerprint'],
            kind='failed', category='sf_bug', action='fix_sf', state='fix_failed', error='1 test failed',
        )
        cfg = unblocker.policy(self.store, enabled=True, cooldown_seconds=0, max_attempts_per_job=2)
        self.assertTrue(unblocker.should_auto_unblock(self.store, cand, cfg=cfg))

    def _create_verified_pr_error_job(self, title, source, err_msg):
        job_id = self.factory.submit('demo', title, source)
        self.store.record(job_id, 'verified', 'abc1234', state='verified', candidate='abc1234', feedback='')
        with self.store.connection() as db:
            db.execute(
                """INSERT OR REPLACE INTO job_prs(job,branch,base_sha,base_ref,slug,head,state,url,error)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (job_id, f'factory/{job_id}', '0000000', 'dev', '', '', 'error', '', err_msg),
            )
        return job_id

    def test_pr_error_detection_dedup_phase_isolation_and_republish_siblings(self):
        j1 = self._create_verified_pr_error_job(
            'Durcir pi-bridge',
            'manual:pr-err-1',
            'pull request create failed: GraphQL: Something went wrong while executing your query on 2026-12-01T15:07:02Z. Please include `1209:167E69:768489:AFFE19:6B0EE295` when reporting this issue.',
        )
        j2 = self._create_verified_pr_error_job(
            'Fiabiliser client API',
            'manual:pr-err-2',
            'pull request create failed: GraphQL: Something went wrong while executing your query on 2026-12-01T15:15:29Z. Please include `120B:3E0B5:454D7:73CC7:6B0EE490` when reporting this issue.',
        )
        kanban.sync_job(self.store, j1, create_if_missing=True)
        kanban.sync_job(self.store, j2, create_if_missing=True)
        unblocker.policy(self.store, enabled=True, cooldown_seconds=0, max_attempts_per_job=2, max_parallel=2)

        # Even if j1 hit its build-phase cap earlier, pr_publish phase is isolated and still eligible
        for idx in range(4):
            unblocker._record_run(
                self.store, f'unblock-old-{idx}', j1, 'demo', f'fp-build-{idx}',
                kind='failed', category='task_guidance', action='revise_job', state='revised', summary='old build',
            )

        tickets = kanban.read_board(self.board)['tickets']
        cands = unblocker.blocked_candidates(self.store, tickets)
        self.assertEqual([j1, j2], [c['job_id'] for c in cands])
        self.assertEqual(['pr_error', 'pr_error'], [c['kind'] for c in cands])
        self.assertEqual(cands[0]['error_signature'], cands[1]['error_signature'])

        # Deduplicated to 1 batch run despite max_parallel=2
        batch = unblocker.find_next_blocked_batch(self.store, tickets)
        self.assertEqual([j1], [c['job_id'] for c in batch])

        republished_calls = []

        def _fake_publish(store, job_id):
            republished_calls.append(job_id)
            with store.connection() as db:
                db.execute(
                    "UPDATE job_prs SET state='opened', url=?, error='' WHERE job=?",
                    (f'https://github.com/acme/demo/pull/{len(republished_calls)}', job_id),
                )

        class _RepublishAgent:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                output.mkdir(parents=True, exist_ok=True)
                self.prompt = prompt
                return {
                    'category': 'transient',
                    'action': 'republish_pr',
                    'summary': 'Erreur GitHub GraphQL transitoire lors de la création de PR.',
                    'sf_fix_instructions': '',
                    'sf_test_modules': [],
                    'resume_feedback': '',
                    'human_message': '',
                    'related_job_ids': [j2],
                }

        agent = _RepublishAgent()
        self.factory.agent = agent
        with patch('softwarefactory.task_prs.publish_pending', side_effect=_fake_publish):
            report = unblocker.run(self.factory, job_id=j1, sf_repo=self.sf_repo, dispatch=False)

        self.assertEqual('republished_pr', report['state'])
        self.assertEqual([j1, j2], report['resumed_jobs'])
        self.assertEqual([j1, j2], republished_calls)
        self.assertIn('"pr_error_info"', agent.prompt)

        kanban.sync_board(self.factory, launch=False)
        board = kanban.read_board(self.board)['tickets']
        for jid in (j1, j2):
            card = next(t for t in board if t.get('job_id') == jid)
            self.assertEqual('review', card['status'])
            self.assertFalse(card.get('needs_attention'))
            self.assertIsNone(card.get('error'))
            self.assertEqual('Vérifié · 1 PR', card['progress'])
            self.assertTrue((card.get('pr_url') or '').startswith('https://github.com/acme/demo/pull/'))

    def test_kanban_resume_requested_on_pr_error_triggers_publish_pr_launcher(self):
        j1 = self._create_verified_pr_error_job(
            'Durcir skills sync',
            'manual:pr-err-resume',
            'pull request create failed: GraphQL: Something went wrong',
        )
        kanban.sync_job(self.store, j1, create_if_missing=True)
        doc = kanban.read_board(self.board)
        card = next(t for t in doc['tickets'] if t.get('job_id') == j1)
        self.assertTrue(card.get('needs_attention'))
        card['resume_requested'] = True
        kanban.write_board(self.board, doc)

        pub_launched = []
        unblock_launched = []
        unblocker.policy(self.store, enabled=True, cooldown_seconds=0)
        res = kanban.sync_board(
            self.factory,
            launch=True,
            launcher=lambda _: None,
            unblock_launcher=unblock_launched.append,
            publish_pr_launcher=pub_launched.append,
        )
        self.assertEqual([j1], res['resumed'])
        self.assertEqual([j1], pub_launched)
        self.assertEqual([], unblock_launched)
        updated = next(t for t in kanban.read_board(self.board)['tickets'] if t.get('job_id') == j1)
        self.assertFalse(updated.get('needs_attention'))
        self.assertIsNone(updated.get('error'))
        self.assertEqual('Publication de la PR…', updated.get('progress'))

    def test_cap_limit_surfaces_explicit_notice_on_kanban_card(self):
        job_id = self._create_failed_job(
            'Audit multi-tenant',
            '/usr/bin/sandbox-exec a quitté avec le code 1: FAIL',
            'manual:cap-phase-limit',
        )
        kanban.sync_job(self.store, job_id, create_if_missing=True)
        unblocker.policy(self.store, enabled=True, cooldown_seconds=0, max_attempts_per_job=2)
        for idx in range(4):
            unblocker._record_run(
                self.store, f'unblock-rev-{idx}', job_id, 'demo', f'different-fp-{idx}',
                kind='failed', category='task_guidance', action='revise_job', state='revised', summary=f'Rev {idx}',
            )

        launched = []
        kanban.sync_board(self.factory, launcher=lambda _: None, unblock_launcher=launched.append)
        self.assertEqual([], launched)
        card = next(t for t in kanban.read_board(self.board)['tickets'] if t.get('job_id') == job_id)
        self.assertTrue(card.get('needs_attention'))
        self.assertIn('Débloqueur · plafond d’interventions atteint (4/4)', card['error'])
        self.assertIn('sandbox-exec', card['error'])

        # Same-fingerprint cap (2/2) also reports clear notice
        job2 = self._create_failed_job(
            'Same fp job',
            'go test failed on TestFoo',
            'manual:cap-same-fp',
        )
        kanban.sync_job(self.store, job2, create_if_missing=True)
        fp2 = unblocker.failure_fingerprint(job2, 'failed', 'go test failed on TestFoo')
        for idx in range(2):
            unblocker._record_run(
                self.store, f'unblock-same-{idx}', job2, 'demo', fp2,
                kind='failed', category='transient', action='resume_job', state='resumed', summary='Retry',
            )
        kanban.sync_board(self.factory, launcher=lambda _: None, unblock_launcher=launched.append)
        self.assertEqual([], launched)
        card2 = next(t for t in kanban.read_board(self.board)['tickets'] if t.get('job_id') == job2)
        self.assertIn('Débloqueur · même blocage non résolu (2/2)', card2['error'])

    def test_collect_diagnostics_fetches_github_actions_job_logs_strips_timestamps_and_excerpts_failures(self):
        import subprocess

        slug = 'agentdouble/formable'
        job_url = f'https://github.com/{slug}/actions/runs/46737383629/job/142964843743'
        detail = f'Contrôle GitHub en échec · backend (FAILURE) · {job_url}'
        job_id, _ = self._create_merge_blocked_card(
            'Tests PostgreSQL CI', 48, detail, slug=slug, source_id='GH-LOG-1'
        )

        noise = ''.join(
            f'backend\tRun Go tests\t2026-12-01T20:31:{i % 60:02d}.1234567Z ok  \tformable/backend/internal/pkg{i:03d}\t0.42s padding noise line\n'
            for i in range(80)
        )
        raw_ci_log = (
            '\ufeffbackend\tRun Go tests\t\ufeff2026-12-01T20:30:00.0000001Z === RUN   TestPostgresIsolation\n'
            'backend\tRun Go tests\t2026-12-01T20:30:01.1234567Z --- FAIL: TestPostgresIsolation (0.12s)\n'
            'backend\tRun Go tests\t2026-12-01T20:30:01.2345678Z     store_test.go:292: pq: relation "users" does not exist\n'
            'backend\tRun Go tests\t2026-12-01T20:30:01.3456789Z --- PASS: TestOtherFast (0.00s)\n'
            + noise
            + 'backend\tRun Go tests\t2026-12-01T20:32:59.9999999Z FAIL\tformable/backend/internal/store\t1.234s\n'
            + 'backend\tRun Go tests\t2026-12-01T20:33:00.0000000Z ##[error]Process completed with exit code 1.\n'
        )

        recorded_calls = []
        real_run = subprocess.run

        def _fake_run(cmd, **kwargs):
            if not cmd or cmd[0] != 'gh':
                return real_run(cmd, **kwargs)
            recorded_calls.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, 0, stdout=raw_ci_log, stderr='')

        with patch('softwarefactory.unblocker.github_origin', return_value=(str(self.repo), slug)), \
                patch('softwarefactory.unblocker.subprocess.run', side_effect=_fake_run):
            cands = unblocker.blocked_candidates(self.store, kanban.read_board(self.board)['tickets'])
            diag = unblocker._collect_diagnostics(self.store, cands[0], cands, self.sf_repo)

        self.assertEqual(1, len(recorded_calls))
        cmd, kwargs = recorded_calls[0]
        self.assertEqual(
            ['gh', 'run', 'view', '--repo', slug, '--job', '142964843743', '--log-failed'],
            cmd,
        )
        self.assertEqual(str(self.repo), kwargs['cwd'])
        self.assertEqual('1', kwargs['env']['GH_PROMPT_DISABLED'])
        self.assertEqual(30, kwargs['timeout'])
        self.assertEqual('utf-8', kwargs['encoding'])
        self.assertEqual('replace', kwargs['errors'])

        excerpt = diag['logs']['github-check:142964843743']
        self.assertNotIn('2026-12-01T20:30:', excerpt)
        self.assertNotIn('backend\tRun Go tests\t', excerpt)
        self.assertNotIn('\ufeff', excerpt)
        self.assertIn('--- FAIL: TestPostgresIsolation (0.12s)', excerpt)
        self.assertIn('store_test.go:292: pq: relation "users" does not exist', excerpt)
        self.assertIn('FAIL\tformable/backend/internal/store\t1.234s', excerpt)
        self.assertIn('##[error]Process completed with exit code 1.', excerpt)
        self.assertNotIn('--- PASS: TestOtherFast', excerpt)
        self.assertLessEqual(len(excerpt), 4000)

        # Deduplication and cap at 2 jobs across blocked_rows / detail
        many_detail = (
            f'https://github.com/{slug}/actions/runs/1/job/111 '
            f'https://github.com/{slug}/actions/runs/1/job/111 '
            f'https://github.com/{slug}/actions/runs/1/job/222 '
            f'https://github.com/{slug}/actions/runs/1/job/333'
        )
        with patch('softwarefactory.unblocker.subprocess.run', side_effect=_fake_run):
            collected = unblocker._collect_github_check_logs({'repo': str(self.repo), 'detail': many_detail}, many_detail)
        self.assertEqual(['github-check:111', 'github-check:222'], list(collected.keys()))

    def test_collect_github_check_logs_fallback_chain_log_then_api(self):
        import subprocess

        slug = 'agentdouble/formable'
        detail = f'Contrôle GitHub en échec · backend (FAILURE) · https://github.com/{slug}/actions/runs/46737383629/job/142964843743'
        step_log = (
            'backend\tTest\t2026-12-01T20:30:01.1234567Z --- FAIL: TestFallbackLog (0.04s)\n'
            'backend\tTest\t2026-12-01T20:30:01.2345678Z     store_test.go:101: expected 1 row\n'
        )
        api_log = (
            '\ufeff2026-12-01T20:30:01.1234567Z --- FAIL: TestFallbackApi (0.09s)\n'
            '2026-12-01T20:30:01.2345678Z     api_test.go:55: status 500\n'
        )

        # 1) --log-failed fails -> --log succeeds
        calls_step = []

        def _log_failed_to_log(cmd, **kwargs):
            calls_step.append(cmd)
            if '--log-failed' in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='no failed steps found')
            if '--log' in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=step_log, stderr='')
            raise AssertionError(f'unexpected command: {cmd}')

        with patch('softwarefactory.unblocker.subprocess.run', side_effect=_log_failed_to_log):
            collected = unblocker._collect_github_check_logs({'repo': str(self.repo)}, detail)

        self.assertEqual(
            [
                ['gh', 'run', 'view', '--repo', slug, '--job', '142964843743', '--log-failed'],
                ['gh', 'run', 'view', '--repo', slug, '--job', '142964843743', '--log'],
            ],
            calls_step,
        )
        self.assertIn('--- FAIL: TestFallbackLog (0.04s)', collected['github-check:142964843743'])
        self.assertNotIn('backend\tTest\t', collected['github-check:142964843743'])

        # 2) --log-failed fails and --log returns blank -> gh api .../logs succeeds
        calls_api = []

        def _run_view_to_api(cmd, **kwargs):
            calls_api.append(cmd)
            if '--log-failed' in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='failed to fetch failed log')
            if '--log' in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout='   \n', stderr='')
            if cmd[:2] == ['gh', 'api'] and cmd[2].endswith('/logs'):
                return subprocess.CompletedProcess(cmd, 0, stdout=api_log, stderr='')
            raise AssertionError(f'unexpected command: {cmd}')

        with patch('softwarefactory.unblocker.subprocess.run', side_effect=_run_view_to_api):
            collected = unblocker._collect_github_check_logs({'repo': str(self.repo)}, detail)

        self.assertEqual(
            [
                ['gh', 'run', 'view', '--repo', slug, '--job', '142964843743', '--log-failed'],
                ['gh', 'run', 'view', '--repo', slug, '--job', '142964843743', '--log'],
                ['gh', 'api', f'repos/{slug}/actions/jobs/142964843743/logs'],
            ],
            calls_api,
        )
        self.assertIn('--- FAIL: TestFallbackApi (0.09s)', collected['github-check:142964843743'])
        self.assertNotIn('\ufeff', collected['github-check:142964843743'])

    def test_collect_github_check_logs_falls_back_to_check_runs_and_annotations(self):
        import json
        import subprocess

        slug = 'agentdouble/formable'
        job_url = f'https://github.com/{slug}/actions/runs/46737383629/job/999888777'
        detail = f'Contrôle GitHub en échec · backend (FAILURE) · {job_url}'
        self._create_merge_blocked_card(
            'Fallback check-runs', 49, detail, slug=slug, source_id='GH-FALLBACK-1'
        )

        check_run_json = json.dumps({
            'output': {
                'title': 'backend check failed',
                'summary': '1 Go integration test failed',
                'text': ('INFO setup step padding\n' * 120)
                + '--- FAIL: TestStoreMigration (0.05s)\n    migration_test.go:44: duplicate key\n'
                + ('INFO cleanup line padding\n' * 120),
            }
        })
        annotations_json = json.dumps([
            {
                'path': 'backend/internal/store/store_test.go',
                'start_line': 292,
                'annotation_level': 'failure',
                'title': 'TestStoreMigration',
                'message': 'duplicate key value violates unique constraint',
            },
            {
                'path': '.github/workflows/checks.yml',
                'start_line': 18,
                'annotation_level': 'failure',
                'message': 'Process completed with exit code 1.',
            },
        ])
        actions_job_json = json.dumps({
            'name': 'backend',
            'status': 'completed',
            'conclusion': 'failure',
            'steps': [
                {'number': 1, 'name': 'Checkout', 'status': 'completed', 'conclusion': 'success'},
                {'number': 2, 'name': 'Run Go integration tests', 'status': 'completed', 'conclusion': 'failure'},
                {'number': 3, 'name': 'Upload coverage', 'status': 'completed', 'conclusion': 'skipped'},
                {'number': 4, 'name': 'Neutral summary', 'status': 'completed', 'conclusion': 'neutral'},
                {'number': 5, 'name': 'Post Checkout', 'status': 'in_progress', 'conclusion': None},
            ],
        })

        real_run = subprocess.run
        recorded_cmds = []

        def _fallback_run(cmd, **kwargs):
            if not cmd or cmd[0] != 'gh':
                return real_run(cmd, **kwargs)
            recorded_cmds.append(cmd)
            if cmd[:3] == ['gh', 'run', 'view'] and '--log-failed' in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='failed to fetch log: HTTP 410 Gone\nextra detail')
            if cmd[:3] == ['gh', 'run', 'view'] and '--log' in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='HTTP 410 Gone (full)')
            endpoint = cmd[2]
            if endpoint.endswith('/logs'):
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='HTTP 410 Gone (api)')
            if endpoint.endswith('/annotations'):
                return subprocess.CompletedProcess(cmd, 0, stdout=annotations_json, stderr='')
            if '/check-runs/999888777' in endpoint:
                return subprocess.CompletedProcess(cmd, 0, stdout=check_run_json, stderr='')
            if endpoint.endswith('/actions/jobs/999888777'):
                return subprocess.CompletedProcess(cmd, 0, stdout=actions_job_json, stderr='')
            raise AssertionError(f'unexpected command: {cmd}')

        with patch('softwarefactory.unblocker.github_origin', return_value=(str(self.repo), slug)), \
                patch('softwarefactory.unblocker.subprocess.run', side_effect=_fallback_run):
            cands = unblocker.blocked_candidates(self.store, kanban.read_board(self.board)['tickets'])
            diag = unblocker._collect_diagnostics(self.store, cands[0], cands, self.sf_repo)

        self.assertEqual(
            [
                ['gh', 'run', 'view', '--repo', slug, '--job', '999888777', '--log-failed'],
                ['gh', 'run', 'view', '--repo', slug, '--job', '999888777', '--log'],
                ['gh', 'api', f'repos/{slug}/actions/jobs/999888777/logs'],
                ['gh', 'api', f'repos/{slug}/check-runs/999888777'],
                ['gh', 'api', f'repos/{slug}/check-runs/999888777/annotations'],
                ['gh', 'api', f'repos/{slug}/actions/jobs/999888777'],
            ],
            recorded_cmds,
        )
        fallback_text = diag['logs']['github-check:999888777']
        self.assertIn('backend check failed', fallback_text)
        self.assertIn('1 Go integration test failed', fallback_text)
        self.assertIn('Job: backend (failure)', fallback_text)
        self.assertIn('- #2 Run Go integration tests (failure)', fallback_text)
        self.assertIn('- #5 Post Checkout (in_progress)', fallback_text)
        self.assertNotIn('#1 Checkout', fallback_text)
        self.assertNotIn('#3 Upload coverage', fallback_text)
        self.assertNotIn('#4 Neutral summary', fallback_text)
        self.assertIn('--- FAIL: TestStoreMigration (0.05s)', fallback_text)
        self.assertIn('backend/internal/store/store_test.go:292', fallback_text)
        self.assertIn('duplicate key value violates unique constraint', fallback_text)
        self.assertIn('.github/workflows/checks.yml:18', fallback_text)
        self.assertIn(
            'Log fetch error: failed to fetch log: HTTP 410 Gone extra detail | HTTP 410 Gone (api)',
            fallback_text,
        )
        self.assertLessEqual(len(fallback_text), unblocker._GH_CHECK_FALLBACK_LIMIT)

        # Also falls back when all log commands succeed with empty output (no Log fetch error appended)
        def _empty_logs_run(cmd, **kwargs):
            if cmd[:3] == ['gh', 'run', 'view'] or (cmd[:2] == ['gh', 'api'] and cmd[2].endswith('/logs')):
                return subprocess.CompletedProcess(cmd, 0, stdout='   \n', stderr='')
            return _fallback_run(cmd, **kwargs)

        with patch('softwarefactory.unblocker.subprocess.run', side_effect=_empty_logs_run):
            collected = unblocker._collect_github_check_logs({'repo': str(self.repo)}, detail)
        self.assertIn('github-check:999888777', collected)
        self.assertIn('backend check failed', collected['github-check:999888777'])
        self.assertNotIn('Log fetch error:', collected['github-check:999888777'])

        # When fallback check-runs/annotations are empty, API/HTTP error from gh is still surfaced
        def _all_http_fail(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='HTTP 403 Forbidden: token missing actions:read')

        with patch('softwarefactory.unblocker.subprocess.run', side_effect=_all_http_fail):
            collected_err = unblocker._collect_github_check_logs({'repo': str(self.repo)}, detail)
        self.assertEqual(
            'Log fetch error: HTTP 403 Forbidden: token missing actions:read',
            collected_err['github-check:999888777'],
        )
        self.assertLessEqual(len(collected_err['github-check:999888777']), unblocker._GH_CHECK_FALLBACK_LIMIT)

    def test_collect_github_check_logs_noop_on_timeout_and_oserror(self):
        import subprocess

        slug = 'agentdouble/formable'
        detail = f'Contrôle GitHub en échec · backend (FAILURE) · https://github.com/{slug}/actions/runs/10/job/555444'
        self._create_merge_blocked_card(
            'Timeout GH', 50, detail, slug=slug, source_id='GH-ERR-1'
        )

        real_run = subprocess.run

        def _timeout_gh(cmd, **kwargs):
            if not cmd or cmd[0] != 'gh':
                return real_run(cmd, **kwargs)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)

        with patch('softwarefactory.unblocker.github_origin', return_value=(str(self.repo), slug)), \
                patch('softwarefactory.unblocker.subprocess.run', side_effect=_timeout_gh):
            cands = unblocker.blocked_candidates(self.store, kanban.read_board(self.board)['tickets'])
            diag = unblocker._collect_diagnostics(self.store, cands[0], cands, self.sf_repo)
        self.assertNotIn('github-check:555444', diag['logs'])

        with patch('softwarefactory.unblocker.subprocess.run', side_effect=FileNotFoundError('gh not found')):
            collected = unblocker._collect_github_check_logs({'repo': str(self.repo)}, detail)
        self.assertEqual({}, collected)

    def test_fetch_github_job_log_extracts_node_test_tap_and_spec_failures(self):
        import subprocess

        slug = 'agentdouble/formable'
        job_id = '143003585447'
        prefix = 'sandbox\tRun sandbox tests\t2026-12-01T21:40:01.1234567Z '

        passing_suites = ''.join(
            f'{prefix}# Subtest: sandbox/suite-{i:02d}\n'
            f'{prefix}    ok 1 - passing case {i:02d} padding text for long CI log\n'
            f'{prefix}      ---\n'
            f'{prefix}      duration_ms: 1.5\n'
            f"{prefix}      type: 'test'\n"
            f'{prefix}      ...\n'
            f'{prefix}    1..1\n'
            f'{prefix}ok {i + 2} - sandbox/suite-{i:02d}\n'
            f'{prefix}  ---\n'
            f'{prefix}  duration_ms: 2.0\n'
            f"{prefix}  type: 'suite'\n"
            f'{prefix}  ...\n'
            for i in range(1, 28)
        )
        raw_tap_log = (
            f'\ufeff{prefix}TAP version 13\n'
            f'{prefix}# Subtest: sandbox/video-kit/mistral\n'
            f'{prefix}    # Subtest: aborts hung request\n'
            f'{prefix}    not ok 1 - aborts hung request\n'
            f'{prefix}      ---\n'
            f'{prefix}      duration_ms: 120.5\n'
            f"{prefix}      type: 'test'\n"
            f"{prefix}      failureType: 'cancelledByParent'\n"
            f"{prefix}      error: 'test did not finish before its parent and was cancelled'\n"
            f"{prefix}      code: 'ERR_TEST_FAILURE'\n"
            f'{prefix}      ...\n'
            f'{prefix}    ok 2 - passing subtest after failure\n'
            f'{prefix}      ---\n'
            f'{prefix}      duration_ms: 0.9\n'
            f"{prefix}      type: 'test'\n"
            f'{prefix}      ...\n'
            f'{prefix}    1..2\n'
            f'{prefix}not ok 1 - sandbox/video-kit/mistral\n'
            f'{prefix}  ---\n'
            f'{prefix}  duration_ms: 5000.1\n'
            f"{prefix}  type: 'suite'\n"
            f"{prefix}  failureType: 'subtestsFailed'\n"
            f"{prefix}  error: '1 subtest failed'\n"
            f'{prefix}  ...\n'
            f'{prefix}ok 2 - sandbox/video-kit/immediate-ok\n'
            f'{prefix}  ---\n'
            f'{prefix}  duration_ms: 1.0\n'
            f"{prefix}  type: 'suite'\n"
            f'{prefix}  ...\n'
            + passing_suites
            + f'{prefix}1..29\n'
            + f'{prefix}# tests 190\n'
            + f'{prefix}# suites 36\n'
            + f'{prefix}# pass 164\n'
            + f'{prefix}# fail 0\n'
            + f'{prefix}# cancelled 26\n'
            + f'{prefix}##[error]Process completed with exit code 1.\n'
        )

        def _fake_tap_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=raw_tap_log, stderr='')

        with patch('softwarefactory.unblocker.subprocess.run', side_effect=_fake_tap_run):
            excerpt, api_err, proc_err = unblocker._fetch_github_job_log(slug, job_id, cwd=str(self.repo))

        self.assertEqual('', api_err)
        self.assertEqual('', proc_err)
        self.assertNotIn('2026-12-01T21:40:', excerpt)
        self.assertIn('not ok 1 - aborts hung request', excerpt)
        self.assertIn("failureType: 'cancelledByParent'", excerpt)
        self.assertIn("error: 'test did not finish before its parent and was cancelled'", excerpt)
        self.assertIn('not ok 1 - sandbox/video-kit/mistral', excerpt)
        self.assertIn('# cancelled 26', excerpt)
        self.assertIn('##[error]Process completed with exit code 1.', excerpt)
        self.assertNotIn('ok 2 - passing subtest after failure', excerpt)
        self.assertNotIn('ok 2 - sandbox/video-kit/immediate-ok', excerpt)
        self.assertLessEqual(len(excerpt), 4000)

        spec_noise = ''.join(f'{prefix}✔ passing spec test {i:03d} padding text for tail truncation (1.0ms)\n' for i in range(60))
        raw_spec_log = (
            f'{prefix}▶ sandbox/video-kit/mistral\n'
            f'{prefix}  ✖ retries on 429 (12.3ms)\n'
            f"{prefix}    'expected 3 retry attempts'\n"
            + spec_noise
            + f'{prefix}ℹ fail 1\n'
            + f'{prefix}##[error]Process completed with exit code 1.\n'
        )

        def _fake_spec_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=raw_spec_log, stderr='')

        with patch('softwarefactory.unblocker.subprocess.run', side_effect=_fake_spec_run):
            spec_excerpt, _, _ = unblocker._fetch_github_job_log(slug, job_id, cwd=str(self.repo))

        self.assertIn('✖ retries on 429 (12.3ms)', spec_excerpt)
        self.assertIn("'expected 3 retry attempts'", spec_excerpt)
        self.assertIn('ℹ fail 1', spec_excerpt)
        self.assertLessEqual(len(spec_excerpt), 4000)

    def test_collect_diagnostics_preserves_go_test_v_assertions_before_fail_marker(self):
        import subprocess

        slug = 'agentdouble/formable'
        job_url = f'https://github.com/{slug}/actions/runs/47076999134/job/144150722692'
        detail = f'Contrôle GitHub en échec · backend (FAILURE) · {job_url}'
        self._create_merge_blocked_card(
            'Étanchéité multi-tenant CI', 85, detail, slug=slug, source_id='GH-GO-V-1'
        )

        prefix = 'backend\tRun backend tests\t2026-12-03T09:33:10.1234567Z '
        trailing_api_logs = ''.join(
            f'backend\tRun backend tests\t2026-12-03T09:33:{15 + (i % 40):02d}.1234567Z '
            f'2026/12/03 09:33:28 INFO http_request request_id=req-{i:03d} method=GET path=/api/conversations/conv-pg/messages status=200 bytes=244 duration_ms=3\n'
            for i in range(60)
        )
        raw_go_v_log = (
            f'\ufeff{prefix}=== RUN   TestStoreHealth\n'
            f'{prefix}--- PASS: TestStoreHealth (0.01s)\n'
            f'{prefix}=== RUN   TestPostgresClientDomainsAndBrandReassignIntegration\n'
            f'{prefix}    tenant_safety_test.go:1475: client_domains rows = [acme.dev], want [acme.dev vinci.fr]\n'
            f'{prefix}--- FAIL: TestPostgresClientDomainsAndBrandReassignIntegration (0.35s)\n'
            f'{prefix}FAIL\n'
            f'{prefix}FAIL\tformable/backend/internal/store\t9.507s\n'
            f'{prefix}=== RUN   TestPostgresConversationMessagesPaginationAPI\n'
            + trailing_api_logs
            + f'{prefix}--- PASS: TestPostgresConversationMessagesPaginationAPI (1.70s)\n'
            + f'{prefix}PASS\n'
            + f'{prefix}ok  \tformable/backend/internal/api\t12.502s\n'
            + f'{prefix}FAIL\n'
            + f'{prefix}##[error]Process completed with exit code 1.\n'
        )

        real_run = subprocess.run

        def _fake_go_v_run(cmd, **kwargs):
            if not cmd or cmd[0] != 'gh':
                return real_run(cmd, **kwargs)
            return subprocess.CompletedProcess(cmd, 0, stdout=raw_go_v_log, stderr='')

        with patch('softwarefactory.unblocker.github_origin', return_value=(str(self.repo), slug)), \
                patch('softwarefactory.unblocker.subprocess.run', side_effect=_fake_go_v_run):
            cands = unblocker.blocked_candidates(self.store, kanban.read_board(self.board)['tickets'])
            diag = unblocker._collect_diagnostics(self.store, cands[0], cands, self.sf_repo)

        excerpt = diag['logs']['github-check:144150722692']
        self.assertNotIn('2026-12-03T09:33:', excerpt)
        self.assertNotIn('\ufeff', excerpt)
        self.assertIn('=== RUN   TestPostgresClientDomainsAndBrandReassignIntegration', excerpt)
        self.assertIn('tenant_safety_test.go:1475: client_domains rows = [acme.dev], want [acme.dev vinci.fr]', excerpt)
        self.assertIn('--- FAIL: TestPostgresClientDomainsAndBrandReassignIntegration (0.35s)', excerpt)
        self.assertIn('FAIL\tformable/backend/internal/store\t9.507s', excerpt)
        self.assertIn('##[error]Process completed with exit code 1.', excerpt)
        self.assertNotIn('TestStoreHealth', excerpt)
        self.assertLessEqual(len(excerpt), 4000)

    def test_fetch_github_job_log_polls_while_run_in_progress_and_recovers_mid_run_or_on_completion(self):
        import json
        import subprocess

        slug = 'agentdouble/formable'
        job_id = '144231817215'
        detail = (
            f'Contrôle GitHub en échec · supply-chain (FAILURE) · '
            f'https://github.com/{slug}/actions/runs/47100252571/job/{job_id}'
        )
        in_progress_err = 'run 47100252571 is still in progress; logs will be available when it is complete'

        post_cleanup = ''.join(
            f'2026-12-03T11:55:{20 + (i % 35):02d}.1234567Z Cleaning up orphan file /runner/work/formable/tmp-{i:03d} padding\n'
            for i in range(45)
        )
        mid_run_api_log = (
            '\ufeff2026-12-03T11:54:50.0000001Z ##[group]Run actions/checkout\n'
            '2026-12-03T11:54:51.0000001Z Syncing repository...\n'
            '2026-12-03T11:54:52.0000001Z ##[endgroup]\n'
            '2026-12-03T11:55:00.0000001Z ##[group]Run bash ci/trivy-fs-scan.sh\n'
            '2026-12-03T11:55:01.0000001Z bash ci/trivy-fs-scan.sh\n'
            '2026-12-03T11:55:02.0000001Z ##[endgroup]\n'
            '2026-12-03T11:55:05.0000001Z backend/internal/api/audit_test.go (secrets)\n'
            '2026-12-03T11:55:05.1000001Z HIGH: Anthropic API Key (anthropic-api-key)\n'
            '2026-12-03T11:55:05.2000001Z Total: 2 (HIGH: 2)\n'
            '2026-12-03T11:55:06.0000001Z ##[error]Process completed with exit code 2.\n'
            '2026-12-03T11:55:07.0000001Z ##[group]Post Run actions/checkout\n'
            + post_cleanup
            + '2026-12-03T11:55:59.0000001Z Complete job\n'
        )

        # 1) Mid-run recovery: --log-failed reports in-progress, immediate api/logs gets 404,
        #    then after one poll interval api/logs publishes full job logs (and --log is never called).
        clock = [100.0]
        sleeps = []
        cmds = []
        api_calls = [0]

        def _fake_sleep(dt):
            sleeps.append(dt)
            clock[0] += dt

        def _mid_run_gh(cmd, **kwargs):
            cmds.append(cmd)
            if '--log' in cmd:
                raise AssertionError(f'should skip redundant --log while run is in progress: {cmd}')
            if '--log-failed' in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr=in_progress_err)
            if cmd[:2] == ['gh', 'api'] and cmd[2].endswith('/logs'):
                api_calls[0] += 1
                if api_calls[0] == 1:
                    return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='gh: Not Found (HTTP 404)')
                return subprocess.CompletedProcess(cmd, 0, stdout=mid_run_api_log, stderr='')
            raise AssertionError(f'unexpected command: {cmd}')

        with patch.object(unblocker, '_GH_IN_PROGRESS_LOG_WAIT', 15.0), \
                patch.object(unblocker, '_GH_IN_PROGRESS_LOG_POLL', 5.0), \
                patch.object(unblocker.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(unblocker.time, 'sleep', side_effect=_fake_sleep), \
                patch('softwarefactory.unblocker.subprocess.run', side_effect=_mid_run_gh):
            excerpt, api_err, proc_err = unblocker._fetch_github_job_log(slug, job_id, cwd=str(self.repo))

        self.assertEqual('', api_err)
        self.assertEqual('', proc_err)
        self.assertEqual([5.0], sleeps)
        self.assertEqual(
            [
                ['gh', 'run', 'view', '--repo', slug, '--job', job_id, '--log-failed'],
                ['gh', 'api', f'repos/{slug}/actions/jobs/{job_id}/logs'],
                ['gh', 'run', 'view', '--repo', slug, '--job', job_id, '--log-failed'],
                ['gh', 'api', f'repos/{slug}/actions/jobs/{job_id}/logs'],
            ],
            cmds,
        )
        self.assertIn('##[group]Run bash ci/trivy-fs-scan.sh', excerpt)
        self.assertIn('HIGH: Anthropic API Key (anthropic-api-key)', excerpt)
        self.assertIn('##[error]Process completed with exit code 2.', excerpt)
        self.assertNotIn('##[group]Run actions/checkout', excerpt)
        self.assertNotIn('Syncing repository...', excerpt)

        # 2) Completion recovery: workflow finishes during polling and --log-failed succeeds.
        clock = [200.0]
        sleeps = []
        cmds = []
        view_calls = [0]
        completed_log = (
            'supply-chain\tRun Trivy\t2026-12-03T11:55:05.0000001Z HIGH: Private Key detected in audit_test.go\n'
            'supply-chain\tRun Trivy\t2026-12-03T11:55:06.0000001Z ##[error]Process completed with exit code 2.\n'
        )

        def _complete_on_poll_gh(cmd, **kwargs):
            cmds.append(cmd)
            if '--log-failed' in cmd:
                view_calls[0] += 1
                if view_calls[0] == 1:
                    return subprocess.CompletedProcess(cmd, 1, stdout='', stderr=in_progress_err)
                return subprocess.CompletedProcess(cmd, 0, stdout=completed_log, stderr='')
            if cmd[:2] == ['gh', 'api'] and cmd[2].endswith('/logs'):
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='gh: Not Found (HTTP 404)')
            raise AssertionError(f'unexpected command: {cmd}')

        with patch.object(unblocker, '_GH_IN_PROGRESS_LOG_WAIT', 15.0), \
                patch.object(unblocker, '_GH_IN_PROGRESS_LOG_POLL', 5.0), \
                patch.object(unblocker.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(unblocker.time, 'sleep', side_effect=_fake_sleep), \
                patch('softwarefactory.unblocker.subprocess.run', side_effect=_complete_on_poll_gh):
            excerpt, api_err, proc_err = unblocker._fetch_github_job_log(slug, job_id, cwd=str(self.repo))

        self.assertEqual('', api_err)
        self.assertEqual('', proc_err)
        self.assertEqual([5.0], sleeps)
        self.assertEqual(
            [
                ['gh', 'run', 'view', '--repo', slug, '--job', job_id, '--log-failed'],
                ['gh', 'api', f'repos/{slug}/actions/jobs/{job_id}/logs'],
                ['gh', 'run', 'view', '--repo', slug, '--job', job_id, '--log-failed'],
            ],
            cmds,
        )
        self.assertIn('HIGH: Private Key detected in audit_test.go', excerpt)
        self.assertIn('##[error]Process completed with exit code 2.', excerpt)

        # 3) Run completes during polling, --log-failed stops reporting in-progress (returns empty/other error) ->
        #    completed-run fallback (--log) runs and polling stops immediately.
        clock = [300.0]
        sleeps = []
        cmds = []
        view_calls = [0]

        def _complete_then_fallback_gh(cmd, **kwargs):
            cmds.append(cmd)
            if '--log-failed' in cmd:
                view_calls[0] += 1
                if view_calls[0] == 1:
                    return subprocess.CompletedProcess(cmd, 1, stdout='', stderr=in_progress_err)
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='no failed steps found')
            if '--log' in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=completed_log, stderr='')
            if cmd[:2] == ['gh', 'api'] and cmd[2].endswith('/logs'):
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='gh: Not Found (HTTP 404)')
            raise AssertionError(f'unexpected command: {cmd}')

        with patch.object(unblocker, '_GH_IN_PROGRESS_LOG_WAIT', 20.0), \
                patch.object(unblocker, '_GH_IN_PROGRESS_LOG_POLL', 5.0), \
                patch.object(unblocker.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(unblocker.time, 'sleep', side_effect=_fake_sleep), \
                patch('softwarefactory.unblocker.subprocess.run', side_effect=_complete_then_fallback_gh):
            excerpt, api_err, proc_err = unblocker._fetch_github_job_log(slug, job_id, cwd=str(self.repo))

        self.assertEqual('', api_err)
        self.assertEqual('', proc_err)
        self.assertEqual([5.0], sleeps)
        self.assertEqual(
            [
                ['gh', 'run', 'view', '--repo', slug, '--job', job_id, '--log-failed'],
                ['gh', 'api', f'repos/{slug}/actions/jobs/{job_id}/logs'],
                ['gh', 'run', 'view', '--repo', slug, '--job', job_id, '--log-failed'],
                ['gh', 'run', 'view', '--repo', slug, '--job', job_id, '--log'],
            ],
            cmds,
        )
        self.assertIn('HIGH: Private Key detected in audit_test.go', excerpt)

        # 4) Timeout fallback: returns job steps + annotations + combined deduplicated errors.
        clock = [400.0]
        sleeps = []
        cmds = []
        annotations_json = json.dumps([
            {
                'path': '.github',
                'start_line': 51,
                'annotation_level': 'failure',
                'message': 'Process completed with exit code 2.',
            }
        ])
        job_json = json.dumps({
            'name': 'supply-chain',
            'status': 'completed',
            'conclusion': 'failure',
            'steps': [
                {'number': 1, 'name': 'Set up job', 'status': 'completed', 'conclusion': 'success'},
                {'number': 2, 'name': 'Checkout', 'status': 'completed', 'conclusion': 'success'},
                {'number': 5, 'name': 'Run Trivy filesystem scan', 'status': 'completed', 'conclusion': 'failure'},
                {'number': 6, 'name': 'Upload SBOM', 'status': 'completed', 'conclusion': 'skipped'},
            ],
        })

        def _timeout_fallback_gh(cmd, **kwargs):
            cmds.append(cmd)
            if '--log-failed' in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr=in_progress_err)
            endpoint = cmd[2]
            if endpoint.endswith('/logs'):
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='gh: Not Found (HTTP 404)')
            if endpoint.endswith('/annotations'):
                return subprocess.CompletedProcess(cmd, 0, stdout=annotations_json, stderr='')
            if endpoint.endswith(f'/check-runs/{job_id}'):
                return subprocess.CompletedProcess(cmd, 0, stdout='{"output": {}}', stderr='')
            if endpoint.endswith(f'/actions/jobs/{job_id}'):
                return subprocess.CompletedProcess(cmd, 0, stdout=job_json, stderr='')
            raise AssertionError(f'unexpected command: {cmd}')

        with patch.object(unblocker, '_GH_IN_PROGRESS_LOG_WAIT', 12.0), \
                patch.object(unblocker, '_GH_IN_PROGRESS_LOG_POLL', 5.0), \
                patch.object(unblocker.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(unblocker.time, 'sleep', side_effect=_fake_sleep), \
                patch('softwarefactory.unblocker.subprocess.run', side_effect=_timeout_fallback_gh):
            collected = unblocker._collect_github_check_logs({'repo': str(self.repo)}, detail)

        self.assertEqual([5.0, 5.0, 2.0], sleeps)
        text = collected[f'github-check:{job_id}']
        self.assertIn('Job: supply-chain (failure)', text)
        self.assertIn('Steps:\n- #5 Run Trivy filesystem scan (failure)', text)
        self.assertNotIn('Set up job', text)
        self.assertNotIn('Upload SBOM', text)
        self.assertIn('[failure] .github:51: Process completed with exit code 2.', text)
        self.assertIn(
            f'Log fetch error: {in_progress_err} | gh: Not Found (HTTP 404)',
            text,
        )
        self.assertEqual(1, text.count('gh: Not Found (HTTP 404)'))

        # 5) Stops polling immediately if _run_gh fails with OSError / missing gh (returncode is None).
        clock = [500.0]
        sleeps = []
        poll_attempts = [0]

        def _oserror_mid_poll(cmd, **kwargs):
            poll_attempts[0] += 1
            if poll_attempts[0] == 1:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr=in_progress_err)
            raise FileNotFoundError('gh disappeared')

        with patch.object(unblocker, '_GH_IN_PROGRESS_LOG_WAIT', 30.0), \
                patch.object(unblocker, '_GH_IN_PROGRESS_LOG_POLL', 5.0), \
                patch.object(unblocker.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(unblocker.time, 'sleep', side_effect=_fake_sleep), \
                patch('softwarefactory.unblocker.subprocess.run', side_effect=_oserror_mid_poll):
            excerpt, api_err, proc_err = unblocker._fetch_github_job_log(slug, job_id, cwd=str(self.repo))

        self.assertEqual('', excerpt)
        self.assertEqual(in_progress_err, api_err)
        self.assertIn('gh disappeared', proc_err)
        self.assertEqual([], sleeps)

    def test_fetch_github_job_log_retries_gh_api_with_allow_escape_sequences_and_strips_ansi(self):
        import subprocess

        slug = 'agentdouble/formable'
        job_id = '144292195182'
        in_progress_err = 'run 47117467470 is still in progress; logs will be available when it is complete'
        escape_err = (
            'the response contains terminal escape sequences; '
            'pass --allow-escape-sequences to output it anyway'
        )
        passing_noise = ''.join(
            f'2026-12-03T12:00:{10 + (i % 45):02d}.0000000Z \x1b[32m✔ passing sandbox test {i:03d} padding output line\x1b[39m\n'
            for i in range(60)
        )
        ansi_api_log = (
            '\ufeff\x1b[0m2026-12-03T12:00:01.0000000Z \x1b[36;1mnode --test tests/*.test.mjs\x1b[0m\n'
            '2026-12-03T12:00:02.0000000Z \x1b]0;sandbox\x1b\\\x1b[31m✖ blocks symlink escape (14.2ms)\x1b[39m\n'
            '2026-12-03T12:00:02.1000000Z \x1b]8;;https://example.com/trace\x07not ok 1 - blocks symlink escape\x1b]8;;\x07\n'
            '2026-12-03T12:00:02.2000000Z \x1bM  AssertionError: expected null to match /blocked/\n'
            + passing_noise
            + '2026-12-03T12:00:59.0000000Z \x1b[31;1m##[error]Process completed with exit code 1.\x1b[0m\n'
        )

        # 1) In-progress workflow run: immediate retry with --allow-escape-sequences, no polling sleep, ANSI stripped.
        sleeps = []
        calls = []

        def _in_progress_escape_gh(cmd, **kwargs):
            calls.append((cmd, kwargs))
            if '--log-failed' in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr=in_progress_err)
            if cmd == ['gh', 'api', f'repos/{slug}/actions/jobs/{job_id}/logs']:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr=escape_err)
            if cmd == ['gh', 'api', f'repos/{slug}/actions/jobs/{job_id}/logs', '--allow-escape-sequences']:
                return subprocess.CompletedProcess(cmd, 0, stdout=ansi_api_log, stderr='')
            raise AssertionError(f'unexpected command: {cmd}')

        with patch.object(unblocker, '_GH_IN_PROGRESS_LOG_WAIT', 30.0), \
                patch.object(unblocker, '_GH_IN_PROGRESS_LOG_POLL', 5.0), \
                patch.object(unblocker.time, 'sleep', side_effect=sleeps.append), \
                patch('softwarefactory.unblocker.subprocess.run', side_effect=_in_progress_escape_gh):
            excerpt, api_err, proc_err = unblocker._fetch_github_job_log(slug, job_id, cwd=str(self.repo))

        self.assertEqual('', api_err)
        self.assertEqual('', proc_err)
        self.assertEqual([], sleeps)
        self.assertEqual(
            [
                ['gh', 'run', 'view', '--repo', slug, '--job', job_id, '--log-failed'],
                ['gh', 'api', f'repos/{slug}/actions/jobs/{job_id}/logs'],
                ['gh', 'api', f'repos/{slug}/actions/jobs/{job_id}/logs', '--allow-escape-sequences'],
            ],
            [cmd for cmd, _ in calls],
        )
        retry_kwargs = calls[-1][1]
        self.assertEqual(str(self.repo), retry_kwargs['cwd'])
        self.assertEqual('1', retry_kwargs['env']['GH_PROMPT_DISABLED'])
        self.assertEqual(unblocker._GH_CHECK_LOG_TIMEOUT, retry_kwargs['timeout'])
        self.assertNotIn('\x1b', excerpt)
        self.assertNotIn('\ufeff', excerpt)
        self.assertNotIn('2026-12-03T12:00:', excerpt)
        self.assertIn('✖ blocks symlink escape (14.2ms)', excerpt)
        self.assertIn('not ok 1 - blocks symlink escape', excerpt)
        self.assertIn('AssertionError: expected null to match /blocked/', excerpt)
        self.assertIn('##[error]Process completed with exit code 1.', excerpt)

        # 2) Completed-run fallback: --log-failed and --log fail -> api logs retries with --allow-escape-sequences.
        completed_cmds = []

        def _completed_escape_gh(cmd, **kwargs):
            completed_cmds.append(cmd)
            if '--log-failed' in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='no failed steps found')
            if '--log' in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='HTTP 404 Not Found')
            if cmd == ['gh', 'api', f'repos/{slug}/actions/jobs/{job_id}/logs']:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr=escape_err)
            if cmd == ['gh', 'api', f'repos/{slug}/actions/jobs/{job_id}/logs', '--allow-escape-sequences']:
                return subprocess.CompletedProcess(cmd, 0, stdout=ansi_api_log, stderr='')
            raise AssertionError(f'unexpected command: {cmd}')

        with patch('softwarefactory.unblocker.subprocess.run', side_effect=_completed_escape_gh):
            excerpt, api_err, proc_err = unblocker._fetch_github_job_log(slug, job_id, cwd=str(self.repo))

        self.assertEqual('', api_err)
        self.assertEqual('', proc_err)
        self.assertEqual(
            [
                ['gh', 'run', 'view', '--repo', slug, '--job', job_id, '--log-failed'],
                ['gh', 'run', 'view', '--repo', slug, '--job', job_id, '--log'],
                ['gh', 'api', f'repos/{slug}/actions/jobs/{job_id}/logs'],
                ['gh', 'api', f'repos/{slug}/actions/jobs/{job_id}/logs', '--allow-escape-sequences'],
            ],
            completed_cmds,
        )
        self.assertNotIn('\x1b', excerpt)
        self.assertIn('✖ blocks symlink escape (14.2ms)', excerpt)
        self.assertIn('not ok 1 - blocks symlink escape', excerpt)

    def test_gh_api_get_and_run_gh_allow_escape_sequences_retry_and_bounds(self):
        import subprocess

        slug = 'agentdouble/formable'
        job_id = '144292195182'
        endpoint = f'repos/{slug}/check-runs/{job_id}'
        escape_err = (
            'the response contains terminal escape sequences; '
            'pass --allow-escape-sequences to output it anyway'
        )

        # 1) _gh_api_get retries once with --allow-escape-sequences and returns response payload.
        api_get_calls = []

        def _api_get_gh(cmd, **kwargs):
            api_get_calls.append((cmd, kwargs))
            if '--allow-escape-sequences' not in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr=escape_err)
            return subprocess.CompletedProcess(cmd, 0, stdout='{"output": {"title": "sandbox"}}', stderr='')

        with patch('softwarefactory.unblocker.subprocess.run', side_effect=_api_get_gh):
            payload = unblocker._gh_api_get(endpoint, cwd=str(self.repo), timeout=15)

        self.assertEqual('{"output": {"title": "sandbox"}}', payload)
        self.assertEqual(
            [
                ['gh', 'api', endpoint],
                ['gh', 'api', endpoint, '--allow-escape-sequences'],
            ],
            [cmd for cmd, _ in api_get_calls],
        )
        self.assertEqual(15, api_get_calls[1][1]['timeout'])
        self.assertEqual(str(self.repo), api_get_calls[1][1]['cwd'])

        # 2) Non-api gh commands never retry with --allow-escape-sequences.
        non_api_cmds = []

        def _non_api_gh(cmd, **kwargs):
            non_api_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout='', stderr=escape_err)

        with patch('softwarefactory.unblocker.subprocess.run', side_effect=_non_api_gh):
            _out, err, rc = unblocker._run_gh(['run', 'view', '--job', job_id, '--log-failed'])

        self.assertEqual(1, rc)
        self.assertEqual(escape_err, err)
        self.assertEqual([['gh', 'run', 'view', '--job', job_id, '--log-failed']], non_api_cmds)

        # 3) No infinite retry if --allow-escape-sequences retry itself fails with non-zero exit.
        nonzero_cmds = []

        def _retry_nonzero_gh(cmd, **kwargs):
            nonzero_cmds.append(cmd)
            if '--allow-escape-sequences' not in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr=escape_err)
            return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='unknown flag: --allow-escape-sequences')

        with patch('softwarefactory.unblocker.subprocess.run', side_effect=_retry_nonzero_gh):
            _out, err, rc = unblocker._run_gh(['api', endpoint])

        self.assertEqual(1, rc)
        self.assertIn('unknown flag: --allow-escape-sequences', err)
        self.assertEqual(
            [
                ['gh', 'api', endpoint],
                ['gh', 'api', endpoint, '--allow-escape-sequences'],
            ],
            nonzero_cmds,
        )

        # 4) No infinite retry if --allow-escape-sequences retry raises TimeoutExpired or OSError.
        timeout_cmds = []

        def _retry_timeout_gh(cmd, **kwargs):
            timeout_cmds.append(cmd)
            if '--allow-escape-sequences' not in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr=escape_err)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)

        with patch('softwarefactory.unblocker.subprocess.run', side_effect=_retry_timeout_gh):
            out, err, rc = unblocker._run_gh(['api', endpoint])

        self.assertIsNone(out)
        self.assertIsNone(rc)
        self.assertIn('timed out', err.lower())
        self.assertEqual(
            [
                ['gh', 'api', endpoint],
                ['gh', 'api', endpoint, '--allow-escape-sequences'],
            ],
            timeout_cmds,
        )

        oserror_cmds = []

        def _retry_oserror_gh(cmd, **kwargs):
            oserror_cmds.append(cmd)
            if '--allow-escape-sequences' not in cmd:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr=escape_err)
            raise OSError('gh crashed on retry')

        with patch('softwarefactory.unblocker.subprocess.run', side_effect=_retry_oserror_gh):
            out, err, rc = unblocker._run_gh(['api', endpoint])

        self.assertIsNone(out)
        self.assertIsNone(rc)
        self.assertIn('gh crashed on retry', err)
        self.assertEqual(
            [
                ['gh', 'api', endpoint],
                ['gh', 'api', endpoint, '--allow-escape-sequences'],
            ],
            oserror_cmds,
        )

    def test_collect_diagnostics_reads_attempt_check_logs_without_collision_and_excerpts_mid_log_failure(self):
        import os

        job_id = self._create_failed_job('Protéger stock', 'check failed', 'CHK-LOG-1')
        run_root = self.store.home / 'runs' / job_id
        attempt1 = run_root / 'attempt-1-1000'
        attempt2 = run_root / 'attempt-2-2000'
        attempt1.mkdir(parents=True)
        attempt2.mkdir(parents=True)

        long_outbox = ''.join(
            f'2026/12/03 23:13:01 outbox delivery retry: outbox_id=cap-msg-{i:02d} attempts={i + 1} '
            f'permanent=false status=retry next_attempt_at=1796336041 err=dial tcp: connection reset by peer\n'
            for i in range(25)
        )
        trailing_noise = ''.join(
            f'2026/12/03 23:14:17 INFO http_request method=GET path=/api/items/{i:03d} '
            f'status=200 duration_ms=1 bytes=128 request_id=req-{i:032d}\n'
            for i in range(35)
        ) + 'FAIL\nFAIL\tmarcelina/internal/shop\t147.066s\n'
        self.assertGreater(len(trailing_noise), 2500)

        log1 = attempt1 / 'check-1.log'
        log2 = attempt2 / 'check-1.log'
        log1.write_text(
            long_outbox
            + '--- FAIL: TestAttemptOneFailure (0.11s)\n'
            + '    shop_test.go:51: attempt 1 expected 409, got 200\n'
            + trailing_noise,
            encoding='utf-8',
        )
        log2.write_text(
            long_outbox
            + '--- FAIL: TestAttemptTwoFailure (0.22s)\n'
            + '    shop_test.go:82: attempt 2 expected version 3, got 2\n'
            + trailing_noise,
            encoding='utf-8',
        )
        # Symlink in legacy `checks/` pointing to attempt-2's `check-1.log` must be deduplicated.
        legacy_dir = attempt2 / 'checks'
        legacy_dir.mkdir()
        legacy_link = legacy_dir / 'dup.log'
        legacy_link.symlink_to(log2)
        os.utime(log1, (1000, 1000))
        os.utime(log2, (2000, 2000))

        cands = unblocker.blocked_candidates(self.store)
        target = next(c for c in cands if c['job_id'] == job_id)
        diag = unblocker._collect_diagnostics(self.store, target, cands, self.sf_repo)

        key1 = 'check:attempt-1-1000/check-1.log'
        key2 = 'check:attempt-2-2000/check-1.log'
        check_keys = [k for k in diag['logs'] if k.startswith('check:')]
        self.assertEqual([key2, key1], check_keys)
        self.assertIn('--- FAIL: TestAttemptOneFailure (0.11s)', diag['logs'][key1])
        self.assertIn('shop_test.go:51: attempt 1 expected 409, got 200', diag['logs'][key1])
        self.assertIn('--- FAIL: TestAttemptTwoFailure (0.22s)', diag['logs'][key2])
        self.assertIn('shop_test.go:82: attempt 2 expected version 3, got 2', diag['logs'][key2])
        self.assertLessEqual(len(diag['logs'][key1]), 3600)
        self.assertLessEqual(len(diag['logs'][key2]), 3600)

        # Distinct legacy `attempt-*/checks/*.log` newer than attempt-1 is included with attempt-scoped label.
        legacy_real = legacy_dir / 'legacy.log'
        legacy_real.write_text(
            '--- FAIL: TestLegacyLayout (0.05s)\n    legacy_test.go:9: boom\n' + trailing_noise,
            encoding='utf-8',
        )
        os.utime(legacy_real, (3000, 3000))
        diag_legacy = unblocker._collect_diagnostics(self.store, target, cands, self.sf_repo)
        legacy_key = 'check:attempt-2-2000/checks/legacy.log'
        self.assertEqual([legacy_key, key2], [k for k in diag_legacy['logs'] if k.startswith('check:')])
        self.assertIn('--- FAIL: TestLegacyLayout (0.05s)', diag_legacy['logs'][legacy_key])


if __name__ == '__main__':
    unittest.main()
