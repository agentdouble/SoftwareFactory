import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory, cli, issues, kanban, pause, rpc, task_prs
from softwarefactory.process import git
from softwarefactory.storage import FactoryError


def _init_repo(root, name, slug='acme/demo'):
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


class IssuesPipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.factory = Factory(self.root / 'home')
        self.store = self.factory.store
        self.repo = _init_repo(self.root, 'demo', slug='agentdouble/termia')
        self.board = self.root / 'kanban.json'
        kanban.configure(self.store, self.board)
        self.factory.register('termia', self.repo)

    def test_policy_cli_and_rpc(self):
        initial = cli.dispatch(
            self.factory,
            cli.parser().parse_args(['--home', str(self.store.home), 'issues', 'policy', 'termia']),
        )
        self.assertFalse(initial['enabled'])
        self.assertEqual('sf', initial['label'])
        self.assertTrue(initial['comment_on_pr'])
        self.assertEqual('todo', initial['target_status'])

        updated = cli.dispatch(
            self.factory,
            cli.parser().parse_args([
                '--home', str(self.store.home),
                'issues', 'policy', 'termia',
                '--on', '--label', 'ready', '--interval', '45', '--target', 'todo',
            ]),
        )
        self.assertTrue(updated['enabled'])
        self.assertEqual('ready', updated['label'])
        self.assertEqual(45, updated['poll_interval_seconds'])

        rpc_res = rpc.invoke(self.factory, 'policy.issues.set', {
            'project': 'termia',
            'label': 'sf',
            'comment_on_pr': False,
        })
        self.assertEqual('sf', rpc_res['label'])
        self.assertFalse(rpc_res['comment_on_pr'])

        ov = rpc.invoke(self.factory, 'overview', {})
        self.assertIn('issues_policy', ov)
        self.assertTrue(ov['issues_policy']['projects']['termia']['enabled'])

    def test_sync_board_imports_labeled_issue_deduplicates_and_launches_without_auto_merge(self):
        issues.set_policy(self.store, 'termia', enabled=True, label='sf', comment_on_pr=True, target_status='todo')

        fetched_calls = []
        sample_issues = [
            {
                'number': 12,
                'title': 'Terminal text blank on Windows',
                'body': 'When I type in the terminal on Windows 11, nothing renders.',
                'url': 'https://github.com/agentdouble/termia/issues/12',
                'author': {'login': 'alice'},
                'labels': [{'name': 'sf'}, {'name': 'bug'}],
                'comments': [
                    {'author': {'login': 'bob'}, 'body': 'Same issue on Windows 11 24H2.'},
                ],
            }
        ]

        def fake_fetch(repo, slug, *, label='', limit=50):
            fetched_calls.append((slug, label))
            return sample_issues if label == 'sf' else []

        launched = []
        with patch('softwarefactory.issues.fetch_open_issues', side_effect=fake_fetch):
            res1 = kanban.sync_board(
                self.factory,
                kanban_file=self.board,
                launch=True,
                launcher=lambda jid: launched.append(jid),
                merge_launcher=lambda *_: None,
                ideas_launcher=lambda *_: None,
                refine_idea_launcher=lambda *_: None,
                unblock_launcher=lambda *_: None,
                publish_pr_launcher=lambda *_: None,
                qa_launcher=lambda *_: None,
            )

        self.assertEqual([('agentdouble/termia', 'sf')], fetched_calls)
        self.assertEqual(1, len(res1['issues_imported']))
        imp = res1['issues_imported'][0]
        self.assertEqual(12, imp['number'])
        self.assertTrue(imp['job_id'])
        self.assertEqual([imp['job_id']], launched)

        job = self.store.job(imp['job_id'])
        self.assertEqual('gh-issue:agentdouble/termia#12', job['source'])
        self.assertIn('[Issue #12] Terminal text blank on Windows', job['request'])
        self.assertIn('Consigne de sécurité', job['request'])
        self.assertIn('@bob : Same issue on Windows 11 24H2.', job['request'])
        self.assertEqual('Fixes #12', issues.closing_reference_for_job(self.store, imp['job_id'], slug='agentdouble/termia'))

        board = kanban.read_board(self.board)['tickets']
        self.assertEqual(1, len(board))
        self.assertEqual('#12 — Terminal text blank on Windows', board[0]['title'])
        self.assertEqual('in_progress', board[0]['status'])

        # Deleting the Kanban card and forcing another sync must NEVER re-import issue #12
        kanban.write_board(self.board, {'version': 1, 'tickets': []})
        with patch('softwarefactory.issues.fetch_open_issues', side_effect=fake_fetch):
            res2 = issues.sync_now(
                self.factory,
                project='termia',
                force=True,
                launch=False,
                kanban_file=self.board,
            )
        self.assertEqual([], res2['imported'])

    def test_paused_project_skips_issue_polling(self):
        issues.set_policy(self.store, 'termia', enabled=True, label='sf')
        pause.pause_project(self.factory, 'termia', stop=False, sync_kanban=False)

        called = []
        with patch('softwarefactory.issues.fetch_open_issues', side_effect=lambda *a, **kw: called.append(a) or []):
            issues.sync_board_issues(self.factory, [], force=True)
        self.assertEqual([], called)

    def test_ideas_target_binds_job_when_dragged_to_todo(self):
        issues.set_policy(self.store, 'termia', enabled=True, label='sf', target_status='ideas')
        sample = [{
            'number': 7,
            'title': 'Add tray icon',
            'body': 'Minimize to tray on Windows.',
            'url': 'https://github.com/agentdouble/termia/issues/7',
            'author': {'login': 'carol'},
            'labels': [{'name': 'sf'}],
            'comments': [],
        }]

        res = issues.sync_now(
            self.factory,
            project='termia',
            force=True,
            launch=False,
            kanban_file=self.board,
            fetcher=lambda *a, **kw: sample,
        )
        self.assertEqual(1, len(res['imported']))
        self.assertEqual('', res['imported'][0]['job_id'])

        doc = kanban.read_board(self.board)
        self.assertEqual('ideas', doc['tickets'][0]['status'])
        # User drags card from ideas -> todo
        doc['tickets'][0]['status'] = 'todo'
        kanban.write_board(self.board, doc)

        launched = []
        with patch('softwarefactory.issues.fetch_open_issues', return_value=[]):
            kanban.sync_board(
                self.factory,
                kanban_file=self.board,
                launch=True,
                launcher=lambda jid: launched.append(jid),
                merge_launcher=lambda *_: None,
                ideas_launcher=lambda *_: None,
                refine_idea_launcher=lambda *_: None,
                unblock_launcher=lambda *_: None,
                publish_pr_launcher=lambda *_: None,
                qa_launcher=lambda *_: None,
            )
        self.assertEqual(1, len(launched))
        self.assertEqual('Fixes #7', issues.closing_reference_for_job(self.store, launched[0], slug='agentdouble/termia'))

    def test_pr_opened_comments_issue_once_and_retries_on_transient_error(self):
        issues.set_policy(self.store, 'termia', enabled=True, label='sf', comment_on_pr=True)
        sample = [{
            'number': 21,
            'title': 'Fix shortcut',
            'body': 'Ctrl+Shift+T should open a tab.',
            'url': 'https://github.com/agentdouble/termia/issues/21',
            'author': {'login': 'dave'},
            'labels': [{'name': 'sf'}],
            'comments': [],
        }]
        res = issues.sync_now(
            self.factory,
            project='termia',
            force=True,
            launch=False,
            kanban_file=self.board,
            fetcher=lambda *a, **kw: sample,
        )
        job_id = res['imported'][0]['job_id']
        pr_url = 'https://github.com/agentdouble/termia/pull/99'

        # First attempt fails transiently — should NOT crash _job_pr_outcome
        def failing_commenter(*_args):
            raise FactoryError('temporary network blip')

        with patch('softwarefactory.issues.post_issue_comment', side_effect=failing_commenter):
            task_prs._job_pr_outcome(
                self.store,
                job_id,
                f'factory/{job_id}',
                '0000000',
                'dev',
                slug='agentdouble/termia',
                head='1111111',
                candidate='1111111',
                state='opened',
                url=pr_url,
            )

        tracked = issues.list_issues(self.store, project='termia')[0]
        self.assertEqual(pr_url, tracked['pr_url'])
        self.assertEqual('', tracked['commented_pr_url'])

        # Reconciliation retries and posts exactly once
        posted = []
        reconciled = issues.reconcile_pr_comments(
            self.store,
            commenter=lambda repo, slug, num, body: posted.append((slug, num, body)),
        )
        self.assertEqual(1, len(reconciled))
        self.assertEqual(1, len(posted))
        self.assertEqual('agentdouble/termia', posted[0][0])
        self.assertEqual(21, posted[0][1])
        self.assertIn(pr_url, posted[0][2])

        # Second reconciliation is a no-op (never duplicates comment)
        reconciled_again = issues.reconcile_pr_comments(
            self.store,
            commenter=lambda repo, slug, num, body: posted.append((slug, num, body)),
        )
        self.assertEqual([], reconciled_again)
        self.assertEqual(1, len(posted))


if __name__ == '__main__':
    unittest.main()
