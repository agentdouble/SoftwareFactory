import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory, auto_merge, cli, kanban, kanban_launchd, merge_queue, pause
from softwarefactory.desk_state import Desk
from softwarefactory.desk_ui import Workspace
from softwarefactory.process import git
from softwarefactory.storage import FactoryError


def _init_repo(root, name, slug=None):
    repo = root / name
    repo.mkdir()
    git(repo, 'init', '-b', 'dev')
    git(repo, 'config', 'user.email', 'test@example.com')
    git(repo, 'config', 'user.name', 'Test')
    (repo / 'app.py').write_text('VALUE = 1\n', encoding='utf-8')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'init')
    if slug:
        git(repo, 'remote', 'add', 'origin', f'https://github.com/{slug}.git')
    return repo.resolve()


class AutoMergeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.factory = Factory(self.root / 'home')
        self.store = self.factory.store
        self.repo_a = _init_repo(self.root, 'repo-a')
        self.repo_b = _init_repo(self.root, 'repo-b')
        self.board = self.root / 'kanban.json'
        kanban.configure(self.store, self.board)
        self.factory.register('alpha', self.repo_a)
        self.factory.register('beta', self.repo_b)

        def _fake_origin(repo):
            resolved = Path(repo).resolve()
            if resolved == self.repo_a:
                return str(self.repo_a), 'acme/alpha'
            if resolved == self.repo_b:
                return str(self.repo_b), 'acme/beta'
            return '', None

        origin_patch = patch('softwarefactory.kanban.github_origin', side_effect=_fake_origin)
        origin_patch.start()
        self.addCleanup(origin_patch.stop)

    def _create_verified_job_with_pr(self, project, title, source, pr_number, *, slug, pr_state='opened', pr_error=''):
        job_id = self.factory.submit(project, title, source)
        self.store.record(job_id, 'verified', 'abc1234', state='verified', candidate='abc1234', feedback='')
        url = f'https://github.com/{slug}/pull/{pr_number}' if pr_state == 'opened' else ''
        with self.store.connection() as db:
            db.execute(
                """INSERT OR REPLACE INTO job_prs(job,branch,base_sha,base_ref,slug,head,state,url,error)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (job_id, f'factory/{job_id}', '0000000', 'dev', slug, 'abc1234', pr_state, url, pr_error),
            )
        return job_id, url

    def test_cli_global_and_project_scope_and_service_status(self):
        st = cli.dispatch(self.factory, cli.parser().parse_args(['--home', str(self.store.home), 'auto-merge']))
        self.assertFalse(st['enabled_all'])
        self.assertEqual({}, st['projects'])

        res = cli.dispatch(
            self.factory,
            cli.parser().parse_args(['--home', str(self.store.home), 'auto-merge', 'alpha', '--no-dispatch']),
        )
        self.assertTrue(res['enabled'])
        self.assertEqual('alpha', res['project'])
        self.assertTrue(auto_merge.is_enabled(self.store, 'alpha'))
        self.assertTrue(auto_merge.is_enabled(self.store, repo=self.repo_a))
        self.assertFalse(auto_merge.is_enabled(self.store, 'beta'))

        svc = kanban_launchd.service_status(self.store, plist_dir=self.root / 'plists')
        self.assertFalse(svc['auto_merge_all'])
        self.assertEqual(['alpha'], svc['auto_merge_projects'])

        cli.dispatch(
            self.factory,
            cli.parser().parse_args(['--home', str(self.store.home), 'auto-merge', '--all', '--no-dispatch']),
        )
        self.assertTrue(auto_merge.is_all_enabled(self.store))
        self.assertTrue(auto_merge.is_enabled(self.store, 'beta'))

        with self.assertRaises(FactoryError):
            cli.dispatch(
                self.factory,
                cli.parser().parse_args(['--home', str(self.store.home), 'auto-merge', 'alpha', '--all']),
            )

        cli.dispatch(
            self.factory,
            cli.parser().parse_args(['--home', str(self.store.home), 'auto-merge', '--all', '--off']),
        )
        self.assertFalse(auto_merge.is_all_enabled(self.store))
        self.assertFalse(auto_merge.is_enabled(self.store, 'alpha'))
        self.assertFalse(auto_merge.is_enabled(self.store, 'beta'))

    def test_verified_job_moves_directly_to_merge_and_enqueues_including_existing_review_cards(self):
        # First create cards while auto-merge is OFF: both sit in review
        j_alpha, _ = self._create_verified_job_with_pr('alpha', 'Alpha PR', 'manual:a1', 10, slug='acme/alpha')
        j_beta, _ = self._create_verified_job_with_pr('beta', 'Beta PR', 'manual:b1', 20, slug='acme/beta')
        kanban.sync_job(self.store, j_alpha, create_if_missing=True)
        kanban.sync_job(self.store, j_beta, create_if_missing=True)

        board = kanban.read_board(self.board)['tickets']
        self.assertEqual('review', next(t for t in board if t['job_id'] == j_alpha)['status'])
        self.assertEqual('review', next(t for t in board if t['job_id'] == j_beta)['status'])

        # Enable auto-merge for alpha only
        auto_merge.enable_project(self.factory, 'alpha', dispatch=False, sync_kanban=False)

        open_prs_alpha = [{'number': 10, 'title': 'Alpha PR', 'head': 'abc1234', 'base': 'dev', 'draft': True}]
        merges_launched = []
        with patch('softwarefactory.pull_inbox.list_open', return_value=open_prs_alpha):
            result = kanban.sync_board(
                self.factory,
                launch=True,
                launcher=lambda _: None,
                merge_launcher=lambda repo, slug: merges_launched.append((repo, slug)),
            )

        self.assertEqual([(str(self.repo_a), 'acme/alpha')], merges_launched)
        self.assertEqual([10], [item['pr'] for item in result['merged_queued']])
        board_after = kanban.read_board(self.board)['tickets']
        alpha_card = next(t for t in board_after if t['job_id'] == j_alpha)
        beta_card = next(t for t in board_after if t['job_id'] == j_beta)
        self.assertEqual('merge', alpha_card['status'])
        self.assertEqual('Fusion en file · PR #10', alpha_card['progress'])
        self.assertEqual('review', beta_card['status'])

        # Next sync while alpha is already in merge must preserve merge_queue progress (e.g. working/blocked)
        with self.store.connection() as db:
            db.execute("UPDATE merge_queue SET state='blocked', detail='Conflit métier' WHERE slug='acme/alpha' AND number=10")
        with patch('softwarefactory.pull_inbox.list_open', return_value=open_prs_alpha):
            kanban.sync_board(self.factory, launch=False)
        alpha_blocked = next(t for t in kanban.read_board(self.board)['tickets'] if t['job_id'] == j_alpha)
        self.assertEqual('merge', alpha_blocked['status'])
        self.assertEqual('Fusion bloquée', alpha_blocked['progress'])
        self.assertTrue(alpha_blocked.get('needs_attention'))
        self.assertIn('Conflit métier', alpha_blocked.get('error') or '')

        # A brand-new verified job on alpha goes straight to merge on sync_job (never lands in review)
        j_alpha2, _ = self._create_verified_job_with_pr('alpha', 'Alpha PR 2', 'manual:a2', 11, slug='acme/alpha')
        kanban.sync_job(self.store, j_alpha2, create_if_missing=True)
        alpha2_card = next(t for t in kanban.read_board(self.board)['tickets'] if t['job_id'] == j_alpha2)
        self.assertEqual('merge', alpha2_card['status'])

    def test_auto_merge_respects_pause_pr_error_done_and_review_feedback(self):
        auto_merge.enable_all(self.factory, dispatch=False, sync_kanban=False)

        # Paused ticket stays in review
        j_paused, _ = self._create_verified_job_with_pr('alpha', 'Paused PR', 'manual:p1', 31, slug='acme/alpha')
        kanban.sync_job(self.store, j_paused, create_if_missing=True)
        pause.pause_job(self.factory, j_paused, stop=False, sync_kanban=False)

        # PR error ticket stays in review
        j_pr_err, _ = self._create_verified_job_with_pr(
            'alpha', 'PR error', 'manual:p2', 32, slug='acme/alpha', pr_state='error', pr_error='GraphQL 500',
        )
        kanban.sync_job(self.store, j_pr_err, create_if_missing=True)

        # Done ticket stays in done
        j_done, _ = self._create_verified_job_with_pr('alpha', 'Done PR', 'manual:p3', 33, slug='acme/alpha')
        kanban.sync_job(self.store, j_done, create_if_missing=True)
        doc = kanban.read_board(self.board)
        for ticket in doc['tickets']:
            if ticket['job_id'] == j_paused:
                ticket['status'] = 'review'
                ticket['paused'] = True
            elif ticket['job_id'] == j_done:
                ticket['status'] = 'done'
        kanban.write_board(self.board, doc)

        merges_launched = []
        with patch('softwarefactory.pull_inbox.list_open', return_value=[]):
            kanban.sync_board(
                self.factory,
                launch=True,
                launcher=lambda _: None,
                merge_launcher=lambda repo, slug: merges_launched.append((repo, slug)),
            )

        self.assertEqual([], merges_launched)
        tickets = {t['job_id']: t for t in kanban.read_board(self.board)['tickets']}
        self.assertEqual('review', tickets[j_paused]['status'])
        self.assertEqual('review', tickets[j_pr_err]['status'])
        self.assertTrue(tickets[j_pr_err].get('needs_attention'))
        self.assertEqual('done', tickets[j_done]['status'])
        self.assertEqual([], merge_queue.entries(self.store, 'acme/alpha'))

    def test_kanban_json_bidirectional_auto_merge_sync(self):
        j_alpha, _ = self._create_verified_job_with_pr('alpha', 'Alpha PR', 'manual:sync1', 40, slug='acme/alpha')
        kanban.sync_job(self.store, j_alpha, create_if_missing=True)

        # Mimpli (or board edit) enables auto_merge for alpha directly in kanban.json
        doc = kanban.read_board(self.board)
        doc['auto_merge'] = {'all': False, 'projects': [{'name': 'alpha', 'path': str(self.repo_a)}]}
        kanban.write_board(self.board, doc)

        open_prs = [{'number': 40, 'title': 'Alpha PR', 'head': 'abc1234', 'base': 'dev', 'draft': True}]
        merges_launched = []
        with patch('softwarefactory.pull_inbox.list_open', return_value=open_prs):
            kanban.sync_board(
                self.factory,
                launch=True,
                launcher=lambda _: None,
                merge_launcher=lambda repo, slug: merges_launched.append((repo, slug)),
            )

        self.assertTrue(auto_merge.is_enabled(self.store, 'alpha'))
        self.assertEqual([(str(self.repo_a), 'acme/alpha')], merges_launched)
        card = next(t for t in kanban.read_board(self.board)['tickets'] if t['job_id'] == j_alpha)
        self.assertEqual('merge', card['status'])

        # Old client rewriting kanban.json without auto_merge key must NOT clear SF state
        doc2 = kanban.read_board(self.board)
        doc2.pop('auto_merge', None)
        kanban.write_board(self.board, doc2)
        with patch('softwarefactory.pull_inbox.list_open', return_value=open_prs):
            kanban.sync_board(self.factory, launch=False)
        self.assertTrue(auto_merge.is_enabled(self.store, 'alpha'))
        restored = kanban.read_board(self.board)
        self.assertEqual([{'name': 'alpha', 'path': str(self.repo_a)}], restored['auto_merge']['projects'])

        # Disabling via SF propagates to kanban.json
        auto_merge.disable_project(self.factory, 'alpha', sync_kanban=True)
        updated_doc = kanban.read_board(self.board)
        self.assertEqual([], updated_doc['auto_merge']['projects'])
        self.assertFalse(updated_doc['auto_merge']['all'])

    def test_tui_auto_merge_panel_and_slash_shortcuts(self):
        desk = Desk(self.factory, self.repo_a)
        ui = Workspace(desk)
        ui.show('auto-merge', focus=False)
        self.assertFalse(desk.is_auto_merge())

        ui.toggle_project_auto_merge()
        self.assertTrue(desk.is_auto_merge())
        self.assertTrue(auto_merge.is_enabled(self.store, 'alpha'))

        ui.toggle_global_auto_merge()
        self.assertTrue(auto_merge.is_all_enabled(self.store))

        ui.toggle_global_auto_merge()
        self.assertFalse(auto_merge.is_all_enabled(self.store))

        ui.show('chat', focus=False)
        ui.editor.text = '/auto-merge off'
        ui.send()
        self.assertFalse(auto_merge.is_enabled(self.store, 'alpha'))

        ui.editor.text = '/auto-merge on'
        ui.send()
        self.assertTrue(auto_merge.is_enabled(self.store, 'alpha'))

        ui.editor.text = '/auto-merge all'
        ui.send()
        self.assertTrue(auto_merge.is_all_enabled(self.store))

    def test_auto_merge_defers_while_controller_locked_or_job_pr_head_stale(self):
        auto_merge.enable_project(self.factory, 'alpha', dispatch=False, sync_kanban=False)

        job_id = self.factory.submit('alpha', 'Revised PR', 'manual:race1')
        self.store.record(job_id, 'verified', 'newhead2', state='verified', candidate='newhead2', feedback='')
        pr_url = 'https://github.com/acme/alpha/pull/48'
        with self.store.connection() as db:
            db.execute(
                """INSERT OR REPLACE INTO job_prs(job,branch,base_sha,base_ref,slug,head,state,url,error)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (job_id, f'factory/{job_id}', '0000000', 'dev', 'acme/alpha', 'oldhead1', 'opened', pr_url, ''),
            )

        # 1. Stale job_prs.head != job['candidate'] must stay in review, never promote to merge
        proj = kanban.job_projection(self.store, self.store.job(job_id))
        self.assertEqual('review', proj['status'])
        kanban.sync_job(self.store, job_id, create_if_missing=True)
        card = next(t for t in kanban.read_board(self.board)['tickets'] if t['job_id'] == job_id)
        self.assertEqual('review', card['status'])

        # Even if manually placed in merge while job_prs.head is stale, _sync_merge_ticket must defer
        doc = kanban.read_board(self.board)
        for ticket in doc['tickets']:
            if ticket['job_id'] == job_id:
                ticket['status'] = 'merge'
        kanban.write_board(self.board, doc)

        stale_open_prs = [{'number': 48, 'title': 'Revised PR', 'head': 'oldhead1', 'base': 'dev', 'draft': True}]
        merges_launched = []
        with patch('softwarefactory.pull_inbox.list_open', return_value=stale_open_prs):
            res = kanban.sync_board(
                self.factory,
                launch=True,
                launcher=lambda _: None,
                merge_launcher=lambda repo, slug: merges_launched.append((repo, slug)),
            )
        self.assertEqual([], merges_launched)
        self.assertEqual([], res['merged_queued'])
        self.assertEqual([], merge_queue.entries(self.store, 'acme/alpha'))
        deferred_card = next(t for t in kanban.read_board(self.board)['tickets'] if t['job_id'] == job_id)
        self.assertEqual('merge', deferred_card['status'])
        self.assertEqual('Publication PR en cours…', deferred_card['progress'])
        self.assertFalse(deferred_card.get('needs_attention'))
        self.assertIsNone(deferred_card.get('error'))

        # 2. Matching head while controller still holds store.claim(job_id) must still defer
        with self.store.connection() as db:
            db.execute("UPDATE job_prs SET head='newhead2' WHERE job=?", (job_id,))
        doc = kanban.read_board(self.board)
        for ticket in doc['tickets']:
            if ticket['job_id'] == job_id:
                ticket['status'] = 'review'
        kanban.write_board(self.board, doc)

        fresh_open_prs = [{'number': 48, 'title': 'Revised PR', 'head': 'newhead2', 'base': 'dev', 'draft': True}]
        with self.store.claim(job_id):
            self.assertEqual('review', kanban.job_projection(self.store, self.store.job(job_id))['status'])
            with patch('softwarefactory.pull_inbox.list_open', return_value=fresh_open_prs):
                res_locked = kanban.sync_board(
                    self.factory,
                    launch=True,
                    launcher=lambda _: None,
                    merge_launcher=lambda repo, slug: merges_launched.append((repo, slug)),
                )
            self.assertEqual([], merges_launched)
            self.assertEqual([], res_locked['merged_queued'])
            self.assertEqual([], merge_queue.entries(self.store, 'acme/alpha'))
            locked_card = next(t for t in kanban.read_board(self.board)['tickets'] if t['job_id'] == job_id)
            self.assertEqual('review', locked_card['status'])

            # Also verify _sync_merge_ticket defers when card is already in merge under active controller lock
            doc = kanban.read_board(self.board)
            for ticket in doc['tickets']:
                if ticket['job_id'] == job_id:
                    ticket['status'] = 'merge'
            kanban.write_board(self.board, doc)
            with patch('softwarefactory.pull_inbox.list_open', return_value=fresh_open_prs):
                kanban.sync_board(
                    self.factory,
                    launch=True,
                    launcher=lambda _: None,
                    merge_launcher=lambda repo, slug: merges_launched.append((repo, slug)),
                )
            self.assertEqual([], merges_launched)
            self.assertEqual([], merge_queue.entries(self.store, 'acme/alpha'))
            locked_merge_card = next(t for t in kanban.read_board(self.board)['tickets'] if t['job_id'] == job_id)
            self.assertEqual('Publication PR en cours…', locked_merge_card['progress'])
            self.assertFalse(locked_merge_card.get('needs_attention'))

        # 3. Once unlocked with matching head, auto-merge promotes and enqueues the fresh head
        doc = kanban.read_board(self.board)
        for ticket in doc['tickets']:
            if ticket['job_id'] == job_id:
                ticket['status'] = 'review'
        kanban.write_board(self.board, doc)

        self.assertEqual('merge', kanban.job_projection(self.store, self.store.job(job_id))['status'])
        with patch('softwarefactory.pull_inbox.list_open', return_value=fresh_open_prs):
            res_ready = kanban.sync_board(
                self.factory,
                launch=True,
                launcher=lambda _: None,
                merge_launcher=lambda repo, slug: merges_launched.append((repo, slug)),
            )
        self.assertEqual([(str(self.repo_a), 'acme/alpha')], merges_launched)
        self.assertEqual([48], [item['pr'] for item in res_ready['merged_queued']])
        row, = merge_queue.entries(self.store, 'acme/alpha')
        self.assertEqual('newhead2', row['head'])
        ready_card = next(t for t in kanban.read_board(self.board)['tickets'] if t['job_id'] == job_id)
        self.assertEqual('merge', ready_card['status'])
        self.assertEqual('Fusion en file · PR #48', ready_card['progress'])

    def test_factory_run_notifies_kanban_after_releasing_claim_for_auto_merge(self):
        auto_merge.enable_project(self.factory, 'alpha', dispatch=False, sync_kanban=False)

        job_id = self.factory.submit('alpha', 'Post-unlock notify PR', 'manual:race2')
        self.store.record(job_id, 'verified', 'newhead2', state='verified', candidate='newhead2', feedback='')
        pr_url = 'https://github.com/acme/alpha/pull/49'
        with self.store.connection() as db:
            db.execute(
                """INSERT OR REPLACE INTO job_prs(job,branch,base_sha,base_ref,slug,head,state,url,error)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (job_id, f'factory/{job_id}', '0000000', 'dev', 'acme/alpha', 'oldhead1', 'opened', pr_url, ''),
            )
        kanban.sync_job(self.store, job_id, create_if_missing=True)
        self.assertEqual(
            'review',
            next(t for t in kanban.read_board(self.board)['tickets'] if t['job_id'] == job_id)['status'],
        )

        status_while_locked = []

        def fake_publish_pending(store, jid):
            with store.connection() as db:
                db.execute("UPDATE job_prs SET head='newhead2' WHERE job=?", (jid,))
            store.record(jid, 'job_pr', '{"state": "opened", "head": "newhead2"}')
            # Controller lock is still held here, so auto-merge must NOT have promoted yet
            card_now = next(t for t in kanban.read_board(self.board)['tickets'] if t['job_id'] == jid)
            status_while_locked.append(card_now['status'])

        with (
            patch('softwarefactory.engine.publish_pending', side_effect=fake_publish_pending),
            patch('softwarefactory.engine.verify_pull_requests'),
        ):
            self.factory.run(job_id)

        self.assertEqual(['review'], status_while_locked)
        self.assertFalse(kanban.controller_present(self.store.home, job_id))
        final_card = next(t for t in kanban.read_board(self.board)['tickets'] if t['job_id'] == job_id)
        self.assertEqual('merge', final_card['status'])

    def test_auto_merge_accepts_synthetic_job_pr_head_matching_candidate_tree(self):
        auto_merge.enable_project(self.factory, 'alpha', dispatch=False, sync_kanban=False)

        job_id = self.factory.submit('alpha', 'Revised PR synthetic commit', 'manual:synthetic')
        base_sha = git(self.repo_a, 'rev-parse', 'HEAD')
        git(self.repo_a, 'switch', '-c', 'attempt-1', base_sha)
        (self.repo_a / 'README.md').write_text('v1\n', encoding='utf-8')
        git(self.repo_a, 'add', 'README.md')
        git(self.repo_a, 'commit', '-m', 'Attempt 1')
        old_head = git(self.repo_a, 'rev-parse', 'HEAD')

        git(self.repo_a, 'switch', '-c', 'attempt-2', base_sha)
        (self.repo_a / 'README.md').write_text('v2\n', encoding='utf-8')
        git(self.repo_a, 'add', 'README.md')
        git(self.repo_a, 'commit', '-m', 'Attempt 2')
        new_candidate = git(self.repo_a, 'rev-parse', 'HEAD')
        git(self.repo_a, 'switch', 'dev')

        bare = self.store.directory(job_id) / 'objects.git'
        bare.parent.mkdir(parents=True, exist_ok=True)
        git(bare.parent, 'clone', '--bare', str(self.repo_a), str(bare))

        # Synthetic fast-forward commit created by _resolve_job_pr_head: new_candidate tree, parent = old_head
        new_tree = git(bare, 'rev-parse', f'{new_candidate}^{{tree}}')
        synthetic_head = git(bare, 'commit-tree', new_tree, '-p', old_head, '-m', 'Mise à jour SoftwareFactory')
        self.assertNotEqual(new_candidate, synthetic_head)

        self.store.record(job_id, 'verified', new_candidate, state='verified', candidate=new_candidate, feedback='')
        pr_url = 'https://github.com/acme/alpha/pull/50'
        # Legacy row with empty candidate column (as in existing SQLite DBs prior to migration)
        with self.store.connection() as db:
            db.execute(
                """INSERT OR REPLACE INTO job_prs(job,branch,base_sha,base_ref,slug,head,candidate,state,url,error)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (job_id, f'factory/{job_id}', base_sha, 'dev', 'acme/alpha', synthetic_head, '', 'opened', pr_url, ''),
            )

        self.assertFalse(kanban._job_pr_publication_pending(self.store, self.store.job(job_id)))
        proj = kanban.job_projection(self.store, self.store.job(job_id))
        self.assertEqual('merge', proj['status'])
        kanban.sync_job(self.store, job_id, create_if_missing=True)

        open_prs = [{'number': 50, 'title': 'Revised PR synthetic commit', 'head': synthetic_head, 'base': 'dev', 'draft': True}]
        merges_launched = []
        with patch('softwarefactory.pull_inbox.list_open', return_value=open_prs):
            res = kanban.sync_board(
                self.factory,
                launch=True,
                launcher=lambda _: None,
                merge_launcher=lambda repo, slug: merges_launched.append((repo, slug)),
            )
        self.assertEqual([(str(self.repo_a), 'acme/alpha')], merges_launched)
        self.assertEqual([50], [item['pr'] for item in res['merged_queued']])
        card = next(t for t in kanban.read_board(self.board)['tickets'] if t['job_id'] == job_id)
        self.assertEqual('merge', card['status'])
        self.assertEqual('Fusion en file · PR #50', card['progress'])


if __name__ == '__main__':
    unittest.main()
