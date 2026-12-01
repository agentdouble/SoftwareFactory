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


if __name__ == '__main__':
    unittest.main()
