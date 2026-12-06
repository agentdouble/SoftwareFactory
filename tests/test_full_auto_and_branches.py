import json
import tempfile
import unittest
from pathlib import Path

from softwarefactory import Factory, FactoryError
from softwarefactory import allocation, auto_merge, branches, cli, full_auto, ideas, kanban, merge_queue, pause, pull_inbox, rpc
from softwarefactory.process import git


def _init_repo_with_origin(root):
    repo = root / 'repo'
    remote = root / 'remote.git'
    git(root, 'init', '-b', 'main', repo)
    git(repo, 'config', 'user.name', 'Test')
    git(repo, 'config', 'user.email', 'test@example.invalid')
    (repo / 'README.md').write_text('hello\n', encoding='utf-8')
    git(repo, 'add', 'README.md')
    git(repo, 'commit', '-m', 'base')
    git(root, 'clone', '--bare', repo, remote)
    git(repo, 'remote', 'add', 'origin', remote)
    return repo, remote


class TargetBranchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo, self.remote = _init_repo_with_origin(self.root)
        self.factory = Factory(self.root / 'state')

    def test_forbidden_and_invalid_target_branches_are_rejected(self):
        for bad in ('prod', 'PROD', 'main', 'Main', 'master', 'HEAD', 'factory/abc', 'sf-task/1/a', 'gitops-dev', 'bad..name', 'a b', ''):
            with self.subTest(branch=bad):
                with self.assertRaises(FactoryError):
                    branches.normalize_target_branch(bad, default=None)
                self.assertFalse(branches.is_mergeable_base_branch(bad))

        for good in ('dev', 'sf', 'sf/exp', 'feat/sf-auto'):
            with self.subTest(branch=good):
                self.assertEqual(good, branches.normalize_target_branch(good))
                self.assertTrue(branches.is_mergeable_base_branch(good))

    def test_set_project_branch_creates_sf_from_dev_and_tracks_remote_tip(self):
        self.factory.register('app', self.repo)
        dev_sha = git(self.remote, 'rev-parse', 'dev')
        old_job = self.factory.submit('app', 'Tâche sur dev', 'src-dev')
        self.assertEqual('dev', self.factory.status(old_job)['profile']['branch'])

        res = branches.set_project_branch(self.factory.store, 'app', 'sf')
        self.assertEqual('sf', res['branch'])
        self.assertEqual('dev', res['previous_branch'])
        self.assertTrue(res['created'])
        self.assertEqual(dev_sha, res['sha'])
        self.assertEqual(dev_sha, git(self.repo, 'rev-parse', 'sf'))
        self.assertEqual(dev_sha, git(self.remote, 'rev-parse', 'sf'))

        # Second call reports created=False
        res2 = branches.set_project_branch(self.factory.store, 'app', 'sf')
        self.assertFalse(res2['created'])

        # Advance origin/sf independently of dev
        upstream = self.root / 'upstream'
        git(self.root, 'clone', self.remote, upstream)
        git(upstream, 'checkout', 'sf')
        git(upstream, 'config', 'user.name', 'Test')
        git(upstream, 'config', 'user.email', 'test@example.invalid')
        (upstream / 'sf.txt').write_text('sf only\n', encoding='utf-8')
        git(upstream, 'add', 'sf.txt')
        git(upstream, 'commit', '-m', 'sf advance')
        sf_new_sha = git(upstream, 'rev-parse', 'HEAD')
        git(upstream, 'push', 'origin', 'sf')

        new_job = self.factory.submit('app', 'Tâche sur sf', 'src-sf')
        self.assertEqual('sf', self.factory.status(new_job)['profile']['branch'])
        self.assertEqual(sf_new_sha, self.factory.status(new_job)['base'])
        self.assertEqual(sf_new_sha, branches.current_target(self.factory.store.profile('app')))
        # Existing job snapshot stays on dev
        self.assertEqual('dev', self.factory.status(old_job)['profile']['branch'])

    def test_merge_queue_and_pull_inbox_accept_custom_branch_and_reject_prod_main(self):
        store = self.factory.store
        slug = 'acme/demo'
        sf_pr = {'number': 10, 'title': 'PR sf', 'head': 'abc123', 'base': 'sf'}
        merge_queue.enqueue(store, slug, [sf_pr], 'agent', 'codex', 'app')
        rows = merge_queue.entries(store, slug)
        self.assertEqual(1, len(rows))
        self.assertEqual('sf', rows[0]['base'])

        api_pr = {
            'number': 10,
            'state': 'open',
            'merged': False,
            'head': {'sha': 'abc123'},
            'base': {'ref': 'sf', 'repo': {'full_name': 'acme/demo'}},
        }
        pull_inbox.validate(api_pr, rows[0])

        # Changing base ref to dev invalidates validation against queued sf item
        api_pr_wrong = dict(api_pr, base={'ref': 'dev', 'repo': {'full_name': 'acme/demo'}})
        with self.assertRaises(FactoryError):
            pull_inbox.validate(api_pr_wrong, rows[0])

        for bad_base in ('prod', 'main', 'master'):
            with self.assertRaises(FactoryError):
                merge_queue.enqueue(
                    store,
                    slug,
                    [{'number': 11, 'title': 'Bad', 'head': 'def456', 'base': bad_base}],
                    'agent',
                    'codex',
                    'app',
                )

    def test_cli_init_and_branch_commands(self):
        p = cli.parser()
        res = cli.dispatch(self.factory, p.parse_args(['init', 'app', '--repo', str(self.repo), '--branch', 'sf']))
        self.assertEqual({'project': 'app'}, res)
        self.assertEqual('sf', self.factory.store.profile('app')['branch'])
        self.assertEqual(git(self.remote, 'rev-parse', 'dev'), git(self.remote, 'rev-parse', 'sf'))

        listed = cli.dispatch(self.factory, p.parse_args(['branch', 'app']))
        self.assertEqual('sf', listed['current'])
        self.assertIn('dev', listed['branches'])
        self.assertIn('sf', listed['branches'])

        switched = cli.dispatch(self.factory, p.parse_args(['branch', 'app', 'dev']))
        self.assertEqual('dev', switched['branch'])
        self.assertEqual('sf', switched['previous_branch'])


class FullAutoModeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo, self.remote = _init_repo_with_origin(self.root)
        self.factory = Factory(self.root / 'state')
        self.factory.register('app', self.repo)
        self.board_path = self.root / 'kanban.json'
        kanban.configure(self.factory.store, kanban_file=self.board_path, max_parallel=3)
        allocation.configure(self.factory.store, tasks=3, tasks_per_project=1)

    def _write_board(self, tickets):
        self.board_path.write_text(json.dumps({'tickets': tickets}, indent=2), encoding='utf-8')

    def _read_board(self):
        return json.loads(self.board_path.read_text(encoding='utf-8'))

    def test_enable_and_disable_full_auto_restores_prior_policies(self):
        store = self.factory.store
        self.assertFalse(ideas.policy_from_profile('app', store.profile('app'))['enabled'])
        self.assertFalse(auto_merge.is_enabled(store, 'app'))
        self.assertFalse(full_auto.is_enabled(store, 'app'))

        full_auto.enable_project(self.factory, 'app', dispatch=False, sync_kanban=False)
        self.assertTrue(full_auto.is_enabled(store, 'app'))
        self.assertTrue(ideas.policy_from_profile('app', store.profile('app'))['enabled'])
        self.assertTrue(auto_merge.is_enabled(store, 'app'))

        full_auto.disable_project(self.factory, 'app', sync_kanban=False)
        self.assertFalse(full_auto.is_enabled(store, 'app'))
        self.assertFalse(ideas.policy_from_profile('app', store.profile('app'))['enabled'])
        self.assertFalse(auto_merge.is_enabled(store, 'app'))

        # If ideas was already enabled prior to full-auto, disabling full-auto keeps ideas enabled
        ideas.policy(store, 'app', enabled=True)
        full_auto.enable_project(self.factory, 'app', dispatch=False, sync_kanban=False)
        full_auto.disable_project(self.factory, 'app', sync_kanban=False)
        self.assertTrue(ideas.policy_from_profile('app', store.profile('app'))['enabled'])
        self.assertFalse(auto_merge.is_enabled(store, 'app'))

    def test_sync_board_auto_promotes_ideas_respecting_cap_branch_pause_and_refinements(self):
        branches.set_project_branch(self.factory.store, 'app', 'sf')
        full_auto.enable_project(self.factory, 'app', dispatch=False, sync_kanban=False)

        self._write_board([
            {
                'id': 'idea-reply',
                'title': 'Idée en discussion',
                'description': 'Attends raffinement utilisateur',
                'status': 'ideas',
                'project_path': str(self.repo),
                'project_name': 'app',
                'replies': [{'id': 'r1', 'author': 'user', 'text': 'Ajoute un export CSV'}],
            },
            {
                'id': 'idea-paused',
                'title': 'Idée en pause',
                'description': 'Ne doit pas partir',
                'status': 'ideas',
                'paused': True,
                'project_path': str(self.repo),
                'project_name': 'app',
            },
            {
                'id': 'idea-1',
                'title': 'Première idée auto',
                'description': 'Améliorer la page accueil',
                'status': 'ideas',
                'project_path': str(self.repo),
                'project_name': 'app',
            },
            {
                'id': 'idea-2',
                'title': 'Deuxième idée auto',
                'description': 'Ajouter un raccourci clavier',
                'status': 'ideas',
                'project_path': str(self.repo),
                'project_name': 'app',
            },
        ])

        launched = []
        refined = []
        ideas_runs = []
        res = kanban.sync_board(
            self.factory,
            kanban_file=self.board_path,
            launch=True,
            launcher=lambda jid: launched.append(jid),
            merge_launcher=lambda *_: None,
            ideas_launcher=lambda p: ideas_runs.append(p),
            refine_idea_launcher=lambda tid: refined.append(tid),
            unblock_launcher=lambda *_: None,
            publish_pr_launcher=lambda *_: None,
        )
        # Only idea-1 is promoted (per-project cap = 1; idea-reply and idea-paused skipped)
        self.assertEqual([{'ticket_id': 'idea-1', 'project': 'app'}], res['ideas_promoted'])
        self.assertEqual(['idea-reply'], refined)
        self.assertEqual(1, len(launched))
        job = self.factory.store.job(launched[0])
        self.assertEqual('sf', job['profile']['branch'])

        # Second sync while idea-1 is still queued/in_progress: idea-2 stays in ideas (cap=1)
        res2 = kanban.sync_board(
            self.factory,
            kanban_file=self.board_path,
            launch=True,
            launcher=lambda jid: launched.append(jid),
            merge_launcher=lambda *_: None,
            ideas_launcher=lambda p: ideas_runs.append(p),
            refine_idea_launcher=lambda *_: None,
            unblock_launcher=lambda *_: None,
            publish_pr_launcher=lambda *_: None,
            _already_launched=set(launched),
        )
        self.assertEqual([], res2['ideas_promoted'])
        tickets = {t['id']: t for t in self._read_board()['tickets']}
        self.assertEqual('ideas', tickets['idea-2']['status'])

        # Pause project: even if we mark idea-1 merged/done, idea-2 must NOT promote
        self.factory.store.record(job['id'], 'merged', 'https://github.com/acme/demo/pull/1', state='merged')
        pause.pause_project(self.factory, 'app', stop=False, sync_kanban=False)
        res3 = kanban.sync_board(
            self.factory,
            kanban_file=self.board_path,
            launch=True,
            launcher=lambda jid: launched.append(jid),
            merge_launcher=lambda *_: None,
            ideas_launcher=lambda p: ideas_runs.append(p),
            refine_idea_launcher=lambda *_: None,
            unblock_launcher=lambda *_: None,
            publish_pr_launcher=lambda *_: None,
        )
        self.assertEqual([], res3['ideas_promoted'])

        # Unpause project: idea-2 promotes now
        pause.unpause_project(self.factory, 'app', dispatch=False)
        res4 = kanban.sync_board(
            self.factory,
            kanban_file=self.board_path,
            launch=True,
            launcher=lambda jid: launched.append(jid),
            merge_launcher=lambda *_: None,
            ideas_launcher=lambda p: ideas_runs.append(p),
            refine_idea_launcher=lambda *_: None,
            unblock_launcher=lambda *_: None,
            publish_pr_launcher=lambda *_: None,
        )
        self.assertEqual([{'ticket_id': 'idea-2', 'project': 'app'}], res4['ideas_promoted'])

    def test_rpc_overview_and_policy_full_auto_and_branch(self):
        br = rpc.invoke(self.factory, 'policy.branch.set', {'project': 'app', 'branch': 'sf'})
        self.assertEqual('sf', br['branch'])
        self.assertTrue(br['created'])
        self.assertIn('sf', br['available_branches'])

        fa = rpc.invoke(self.factory, 'policy.full_auto.set', {'project': 'app', 'enabled': True, 'dispatch': False})
        self.assertTrue(fa['enabled'])

        ov = rpc.invoke(self.factory, 'overview', {})
        proj = next(p for p in ov['projects'] if p['name'] == 'app')
        self.assertEqual('sf', proj['branch'])
        self.assertTrue(proj['full_auto'])
        self.assertTrue(proj['auto_merge'])
        self.assertTrue(proj['ideas']['enabled'])
        self.assertIn('sf', proj['available_branches'])

        fa_off = rpc.invoke(self.factory, 'policy.full_auto.set', {'project': 'app', 'enabled': False})
        self.assertFalse(fa_off['enabled'])
        ov2 = rpc.invoke(self.factory, 'overview', {})
        proj2 = next(p for p in ov2['projects'] if p['name'] == 'app')
        self.assertFalse(proj2['full_auto'])
        self.assertFalse(proj2['auto_merge'])
        self.assertFalse(proj2['ideas']['enabled'])

    def test_cli_full_auto_with_branch(self):
        p = cli.parser()
        res = cli.dispatch(
            self.factory,
            p.parse_args(['full-auto', 'app', '--branch', 'sf', '--no-dispatch']),
        )
        self.assertTrue(res['enabled'])
        self.assertEqual('sf', res['branch']['branch'])
        self.assertEqual('sf', self.factory.store.profile('app')['branch'])

        res_off = cli.dispatch(self.factory, p.parse_args(['full-auto', 'app', '--off']))
        self.assertFalse(res_off['enabled'])


if __name__ == '__main__':
    unittest.main()
