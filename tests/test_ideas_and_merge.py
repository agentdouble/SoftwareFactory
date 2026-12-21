import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory, cli, ideas, kanban, merge_queue, providers, pull_inbox
from softwarefactory.desk_state import Desk
from softwarefactory.desk_ui import Workspace
from softwarefactory.process import git


def _init_repo(root):
    repo = root / 'repo'
    repo.mkdir()
    git(repo, 'init', '-b', 'dev')
    git(repo, 'config', 'user.email', 'test@example.com')
    git(repo, 'config', 'user.name', 'Test')
    (repo / 'app.py').write_text('def greet():\n    return "hello"\n')
    (repo / 'SPEC.md').write_text('# Spec\n\nAdd audit logging.\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'init')
    return repo


class IdeasAndMergeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.factory = Factory(self.root / 'home')
        self.store = self.factory.store
        self.repo = _init_repo(self.root)
        self.board_path = self.root / 'kanban.json'
        kanban.configure(self.store, self.board_path)
        self.factory.register('demo', self.repo)

    def test_ideator_and_merger_roles_have_fallbacks_and_independent_config(self):
        providers.select(self.store, 'codex', 'medium', 'gpt-coord', role='coordinator')
        providers.select(self.store, 'claude', 'high', 'sonnet', role='reviewer')
        prefs = providers.role_preferences(self.store)
        self.assertEqual(prefs['coordinator'], prefs['ideator'])
        self.assertEqual(prefs['reviewer'], prefs['merger'])

        providers.select(self.store, 'agy', 'max', 'gemini-ideas', role='ideator')
        providers.select(self.store, 'claude', 'max', 'opus', role='merger')
        prefs = providers.role_preferences(self.store)
        self.assertEqual(('agy', 'max', 'gemini-ideas'), (prefs['ideator']['provider'], prefs['ideator']['effort'], prefs['ideator']['model']))
        self.assertEqual(('claude', 'max', 'opus'), (prefs['merger']['provider'], prefs['merger']['effort'], prefs['merger']['model']))

        profile = providers.profile_for(self.store, self.store.profile('demo'))
        self.assertEqual('gemini-ideas', providers.for_role(profile, 'ideator')['model'])
        self.assertEqual('opus', providers.for_role(profile, 'merge-reviewer')['model'])
        self.assertEqual('opus', providers.for_role(profile, 'merge-resolver')['model'])

    def test_ideas_policy_cli_and_tui(self):
        cfg = ideas.policy(self.store, 'demo')
        self.assertEqual({'project': 'demo', 'enabled': False, 'max_ideas': 4, 'guidance': ''}, cfg)

        args = cli.parser().parse_args(
            ['--home', str(self.store.home), 'ideas', 'policy', 'demo', '--on', '--max', '4', '--guidance', 'Sécurité prioritaire']
        )
        res = cli.dispatch(self.factory, args)
        self.assertTrue(res['enabled'])
        self.assertEqual(4, res['max_ideas'])
        self.assertEqual('Sécurité prioritaire', res['guidance'])

        desk = Desk(self.factory, self.repo.resolve())
        ui = Workspace(desk)
        ui.show('ideas', focus=False)
        self.assertTrue(ui.ideas_enabled)
        self.assertEqual('Sécurité prioritaire', ui.ideas_guidance.text)
        ui.ideas_guidance.text = 'Nouvelles features produit'
        ui.ideas_max.text = '3'
        ui.toggle_ideas()
        updated = ideas.policy(self.store, 'demo')
        self.assertFalse(updated['enabled'])
        self.assertEqual(3, updated['max_ideas'])
        self.assertEqual('Nouvelles features produit', updated['guidance'])

    def test_desk_rebinds_stale_deleted_worktree_project_on_ideas_activation(self):
        old_worktree = self.root / 'deleted-worktree' / 'ProjetB'
        old_worktree.mkdir(parents=True)
        git(old_worktree, 'init', '-b', 'dev')
        git(old_worktree, 'config', 'user.email', 'test@example.com')
        git(old_worktree, 'config', 'user.name', 'Test')
        (old_worktree / 'a.txt').write_text('x')
        git(old_worktree, 'add', '.')
        git(old_worktree, 'commit', '-m', 'init')
        self.factory.register('ProjetB', old_worktree)
        # Delete the old worktree so its path becomes stale
        import shutil
        shutil.rmtree(old_worktree)

        live_repo = self.root / 'ProjetB'
        live_repo.mkdir()
        git(live_repo, 'init', '-b', 'dev')
        git(live_repo, 'config', 'user.email', 'test@example.com')
        git(live_repo, 'config', 'user.name', 'Test')
        (live_repo / 'a.txt').write_text('x')
        git(live_repo, 'add', '.')
        git(live_repo, 'commit', '-m', 'init')

        desk = Desk(self.factory, live_repo.resolve())
        cfg = desk.save_ideas_policy(enabled=True, max_ideas=4, guidance='Sécurité')
        self.assertTrue(cfg['enabled'])
        self.assertEqual(str(live_repo.resolve()), self.store.profile('ProjetB')['repo'])

    def test_ideas_generate_uses_guidance_avoids_rejected_and_caps_at_4(self):
        ideas.policy(self.store, 'demo', enabled=True, max_ideas=4, guidance='Priorité sécurité : auth et validation')
        kanban.write_board(
            self.board_path,
            {
                'version': 1,
                'tickets': [
                    {
                        'id': '11111111-1111-1111-1111-111111111111',
                        'title': 'Ajouter un mode sombre',
                        'description': 'Refusé par utilisateur',
                        'status': 'rejected',
                        'project_id': 'AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA',
                        'project_name': 'demo',
                        'project_path': str(self.repo.resolve()),
                        'created_at': '2026-11-29T00:00:00Z',
                        'updated_at': '2026-11-29T00:00:00Z',
                    }
                ],
            },
        )
        captured = {}

        class FakeIdeator:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                captured['role'] = role
                captured['prompt'] = prompt
                return {
                    'summary': 'Propositions sécurité générées',
                    'ideas': [
                        {'title': 'Ajouter un mode sombre', 'description': 'Doublon rejeté', 'rationale': 'dup'},
                        {'title': 'Valider les entrées API', 'description': 'Rejeter les payloads invalides.', 'rationale': 'sec'},
                        {'title': 'Journaliser les accès', 'description': 'Ajouter un audit log.', 'rationale': 'sec'},
                        {'title': 'Limiter les tentatives', 'description': 'Rate limit sur les endpoints.', 'rationale': 'sec'},
                        {'title': 'Signer les jetons', 'description': 'Vérifier la signature HMAC.', 'rationale': 'sec'},
                        {'title': 'Cinquième idée en trop', 'description': 'Doit être coupée au plafond.', 'rationale': 'cap'},
                    ],
                }

        self.factory.agent = FakeIdeator()
        report = ideas.generate(self.factory, 'demo')
        self.assertEqual('ideator', captured['role'])
        self.assertIn('Priorité sécurité : auth et validation', captured['prompt'])
        self.assertIn('Ajouter un mode sombre', captured['prompt'])
        self.assertIn(ideas.DESCRIPTION_FORMAT_INSTRUCTION, captured['prompt'])
        self.assertEqual('ok', report['state'])
        self.assertEqual(4, len(report['created']))
        self.assertEqual(1, report['skipped_duplicates'])

        board = kanban.read_board(self.board_path)
        idea_tickets = [t for t in board['tickets'] if t['status'] == 'ideas']
        self.assertEqual(4, len(idea_tickets))
        self.assertEqual('AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA', idea_tickets[0].get('project_id'))
        self.assertNotIn('Ajouter un mode sombre', [t['title'] for t in idea_tickets])

        # Second run without --force skips because 4 ideas are already pending
        second = ideas.generate(self.factory, 'demo')
        self.assertEqual('skipped', second['state'])
        self.assertEqual([], second['created'])

    def test_kanban_auto_triggers_ideas_only_when_enabled_and_zero_pending(self):
        ideas.policy(self.store, 'demo', enabled=True, max_ideas=4, guidance='Sécurité')
        kanban.write_board(
            self.board_path,
            {
                'version': 1,
                'tickets': [
                    {
                        'id': '22222222-2222-2222-2222-222222222222',
                        'title': 'Idée en attente',
                        'description': 'Ne doit pas lancer de dev ni regénérer',
                        'status': 'ideas',
                        'project_name': 'demo',
                        'project_path': str(self.repo.resolve()),
                        'created_at': '2026-11-29T00:00:00Z',
                        'updated_at': '2026-11-29T00:00:00Z',
                    },
                    {
                        'id': '33333333-3333-3333-3333-333333333333',
                        'title': 'Idée refusée',
                        'description': 'Ne doit pas lancer de dev',
                        'status': 'rejected',
                        'project_name': 'demo',
                        'project_path': str(self.repo.resolve()),
                        'created_at': '2026-11-29T00:00:00Z',
                        'updated_at': '2026-11-29T00:00:00Z',
                    },
                ],
            },
        )
        launched_jobs = []
        launched_ideas = []
        result = kanban.sync_board(
            self.factory,
            launcher=launched_jobs.append,
            merge_launcher=lambda r, s: None,
            ideas_launcher=launched_ideas.append,
        )
        self.assertEqual([], result['submitted'])
        self.assertEqual([], launched_jobs)
        self.assertEqual([], launched_ideas)

        # User moves the last idea from 'ideas' -> 'todo': ideas count drops to 0!
        board = kanban.read_board(self.board_path)
        board['tickets'][0]['status'] = 'todo'
        kanban.write_board(self.board_path, board)

        result = kanban.sync_board(
            self.factory,
            launcher=launched_jobs.append,
            merge_launcher=lambda r, s: None,
            ideas_launcher=launched_ideas.append,
        )
        self.assertEqual(1, len(result['submitted']))
        self.assertEqual(['demo'], launched_ideas)

    def test_kanban_merge_column_enqueues_tracks_and_completes(self):
        slug = 'owner/demo'
        ticket_id = '44444444-4444-4444-4444-444444444444'
        pr_url = f'https://github.com/{slug}/pull/12'
        kanban.write_board(
            self.board_path,
            {
                'version': 1,
                'tickets': [
                    {
                        'id': ticket_id,
                        'title': 'Feature prête',
                        'description': 'PR prête à merger',
                        'status': 'merge',
                        'pr_url': pr_url,
                        'pr_urls': [pr_url],
                        'project_name': 'demo',
                        'project_path': str(self.repo.resolve()),
                        'created_at': '2026-11-29T00:00:00Z',
                        'updated_at': '2026-11-29T00:00:00Z',
                    }
                ],
            },
        )
        providers.select(self.store, 'claude', 'max', 'opus-merger', role='merger')
        merges_launched = []
        open_prs = [
            {'number': 12, 'title': 'Feature prête', 'head': 'abc12345', 'base': 'dev', 'draft': True, 'url': pr_url}
        ]
        with (
            patch('softwarefactory.kanban.github_origin', return_value=(str(self.repo), slug)),
            patch('softwarefactory.kanban.pull_inbox.list_open', return_value=open_prs),
        ):
            res = kanban.sync_board(
                self.factory,
                launcher=lambda j: None,
                merge_launcher=lambda r, s: merges_launched.append((r, s)),
                ideas_launcher=lambda p: None,
            )
        self.assertEqual([{'ticket_id': ticket_id, 'pr': 12, 'slug': slug}], res['merged_queued'])
        self.assertEqual([(str(self.repo.resolve()), slug)], merges_launched)
        row, = merge_queue.entries(self.store, slug)
        self.assertEqual(('claude', 'max', 'opus-merger', 'agent'), (row['provider'], row['effort'], row['model'], row['mode']))
        ticket = kanban.read_board(self.board_path)['tickets'][0]
        self.assertEqual('merge', ticket['status'])
        self.assertIn('PR #12', ticket['progress'])

        # Simulate blocked merge -> card stays in merge with Attention + error
        with self.store.connection() as db:
            db.execute("UPDATE merge_queue SET state='blocked', detail='Conflit ambigu' WHERE slug=? AND number=12", (slug,))
        with patch('softwarefactory.kanban.github_origin', return_value=(str(self.repo), slug)):
            kanban.sync_board(self.factory, launcher=lambda j: None, merge_launcher=lambda r, s: None, ideas_launcher=lambda p: None)
        ticket = kanban.read_board(self.board_path)['tickets'][0]
        self.assertEqual('merge', ticket['status'])
        self.assertTrue(ticket.get('needs_attention'))
        self.assertEqual('Conflit ambigu', ticket.get('error'))

        # Simulate merged -> card moves to done
        with self.store.connection() as db:
            db.execute("UPDATE merge_queue SET state='merged', detail='Fusionnée' WHERE slug=? AND number=12", (slug,))
        with patch('softwarefactory.kanban.github_origin', return_value=(str(self.repo), slug)):
            kanban.sync_board(self.factory, launcher=lambda j: None, merge_launcher=lambda r, s: None, ideas_launcher=lambda p: None)
        ticket = kanban.read_board(self.board_path)['tickets'][0]
        self.assertEqual('done', ticket['status'])
        self.assertFalse(ticket.get('needs_attention', False))

    def test_kanban_merge_without_pr_reports_attention(self):
        kanban.write_board(
            self.board_path,
            {
                'version': 1,
                'tickets': [
                    {
                        'id': '55555555-5555-5555-5555-555555555555',
                        'title': 'Carte sans PR',
                        'description': '',
                        'status': 'merge',
                        'project_name': 'demo',
                        'project_path': str(self.repo.resolve()),
                        'created_at': '2026-11-29T00:00:00Z',
                        'updated_at': '2026-11-29T00:00:00Z',
                    }
                ],
            },
        )
        kanban.sync_board(self.factory, launcher=lambda j: None, merge_launcher=lambda r, s: None, ideas_launcher=lambda p: None)
        ticket = kanban.read_board(self.board_path)['tickets'][0]
        self.assertEqual('merge', ticket['status'])
        self.assertTrue(ticket.get('needs_attention'))
        self.assertIn('Aucune PR', ticket.get('error', ''))


class MergeConflictResolverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.factory = Factory(self.root / 'home')
        self.store = self.factory.store
        self.slug = 'owner/conflict-demo'

        # Create a bare remote so non-force push works cleanly
        self.remote = self.root / 'remote.git'
        git(self.root, 'init', '--bare', self.remote)

        self.repo = self.root / 'work'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'dev')
        git(self.repo, 'config', 'user.email', 'test@example.com')
        git(self.repo, 'config', 'user.name', 'Test')
        (self.repo / 'notes.txt').write_text('header\nline-base\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')
        git(self.repo, 'remote', 'add', 'origin', str(self.remote))
        git(self.repo, 'push', 'origin', 'dev')

        # Branch PR #1 modifying notes.txt
        git(self.repo, 'checkout', '-b', 'feat/pr-1')
        (self.repo / 'notes.txt').write_text('header\nline-from-pr\n')
        git(self.repo, 'add', 'notes.txt')
        git(self.repo, 'commit', '-m', 'pr change')
        git(self.repo, 'push', 'origin', 'feat/pr-1')
        self.pr_head = git(self.repo, 'rev-parse', 'HEAD')
        git(self.remote, 'update-ref', 'refs/pull/1/head', self.pr_head)

        # Advance dev modifying the same line -> real conflict!
        git(self.repo, 'checkout', 'dev')
        (self.repo / 'notes.txt').write_text('header\nline-from-dev\n')
        git(self.repo, 'add', 'notes.txt')
        git(self.repo, 'commit', '-m', 'dev change')
        git(self.repo, 'push', 'origin', 'dev')
        self.dev_head = git(self.repo, 'rev-parse', 'HEAD')

        self.factory.register('conflict-demo', self.repo, checks=[['python3', '-c', "assert 'line-from-dev' in open('notes.txt').read() and 'line-from-pr' in open('notes.txt').read()"]])
        self.pr = {
            'number': 1,
            'title': 'Add PR line',
            'state': 'open',
            'draft': False,
            'merged': False,
            'mergeable': False,
            'html_url': f'https://github.com/{self.slug}/pull/1',
            'head': {'sha': self.pr_head, 'ref': 'feat/pr-1', 'repo': {'full_name': self.slug}},
            'base': {'sha': self.dev_head, 'ref': 'dev', 'repo': {'full_name': self.slug}},
        }

    def _api(self, repo, path, data=None, method='GET', pages=False):
        if path == f'repos/{self.slug}':
            return {'allow_merge_commit': True}
        if path == f'repos/{self.slug}/pulls/1':
            # Reflect any pushed commit on remote feat/pr-1
            current = git(self.remote, 'rev-parse', 'refs/heads/feat/pr-1')
            if current != self.pr['head']['sha']:
                self.pr['head']['sha'] = current
                self.pr['mergeable'] = True
                git(self.remote, 'update-ref', 'refs/pull/1/head', current)
            return json.loads(json.dumps(self.pr))
        if path == f'repos/{self.slug}/pulls/1/merge' and method == 'PUT':
            merged_tree = git(self.remote, 'merge-tree', '--write-tree', self.pr['base']['sha'], data['sha'])
            sha = git(
                self.remote,
                '-c', 'user.name=GitHub',
                '-c', 'user.email=gh@example.com',
                'commit-tree', merged_tree,
                '-p', self.pr['base']['sha'],
                '-p', data['sha'],
                '-m', 'Merge PR #1',
            )
            git(self.remote, 'update-ref', 'refs/heads/dev', sha)
            self.pr['merged'] = True
            self.pr['state'] = 'closed'
            self.pr['merge_commit_sha'] = sha
            return {'merged': True, 'sha': sha}
        raise AssertionError((method, path))

    def _gh(self, repo, *args):
        if args[0] == 'view':
            return json.dumps({
                'reviewDecision': '',
                'statusCheckRollup': [],
                'headRefOid': self.pr['head']['sha'],
                'baseRefOid': self.pr['base']['sha'],
                'baseRefName': 'dev',
            })
        return ''

    def test_agent_resolves_real_conflict_preserves_both_and_merges(self):
        roles_seen = []

        class FakeMerger:
            def invoke(self, role, prompt, tree, output, deadline, fd, model):
                roles_seen.append(role)
                if role == 'merge-resolver':
                    content = (tree / 'notes.txt').read_text()
                    assert '<<<<<<<' in content
                    (tree / 'notes.txt').write_text('header\nline-from-dev\nline-from-pr\n')
                    return {'resolved': True, 'summary': 'Les deux lignes conservées'}
                assert role == 'merge-reviewer'
                return {'approve': True, 'reason': 'Fusion propre', 'checks': [], 'findings': []}

        merge_queue.enqueue(self.store, self.slug, [pull_inbox.card(self.pr)], 'agent', 'claude', 'conflict-demo')
        with (
            patch('softwarefactory.pull_inbox.origin', return_value=(str(self.remote), self.slug)),
            patch('softwarefactory.pull_inbox.api', side_effect=self._api),
            patch('softwarefactory.pull_inbox.gh', side_effect=self._gh),
            patch('softwarefactory.pull_inbox.providers.adapter', return_value=FakeMerger()),
        ):
            merge_queue.drain(self.store, self.slug, lambda item, fd: pull_inbox.merge(self.store, self.repo, item, fd))

        row, = merge_queue.entries(self.store, self.slug)
        self.assertEqual('merged', row['state'])
        self.assertEqual(['merge-resolver', 'merge-reviewer'], roles_seen)
        merged_content = git(self.remote, 'show', 'refs/heads/dev:notes.txt')
        self.assertIn('line-from-dev', merged_content)
        self.assertIn('line-from-pr', merged_content)
        # Verify non-force push: original pr_head is still an ancestor of feat/pr-1
        check = subprocess.run(
            ['git', 'merge-base', '--is-ancestor', self.pr_head, 'refs/heads/feat/pr-1'],
            cwd=self.remote,
        )
        self.assertEqual(0, check.returncode)

    def test_conflict_markers_remaining_blocks_merge_without_push(self):
        class BrokenResolver:
            def invoke(self, role, prompt, tree, output, deadline, fd, model):
                return {'resolved': True, 'summary': 'Prétend avoir résolu sans éditer'}

        merge_queue.enqueue(self.store, self.slug, [pull_inbox.card(self.pr)], 'agent', 'claude', 'conflict-demo')
        with (
            patch('softwarefactory.pull_inbox.origin', return_value=(str(self.remote), self.slug)),
            patch('softwarefactory.pull_inbox.api', side_effect=self._api),
            patch('softwarefactory.pull_inbox.gh', side_effect=self._gh),
            patch('softwarefactory.pull_inbox.providers.adapter', return_value=BrokenResolver()),
        ):
            merge_queue.drain(self.store, self.slug, lambda item, fd: pull_inbox.merge(self.store, self.repo, item, fd))

        row, = merge_queue.entries(self.store, self.slug)
        self.assertEqual('blocked', row['state'])
        self.assertIn('Marqueurs de conflit', row['detail'])
        # Remote PR branch was NOT modified
        self.assertEqual(self.pr_head, git(self.remote, 'rev-parse', 'refs/heads/feat/pr-1'))

    def test_agent_resolves_late_http_405_conflict_on_put_merge_against_live_dev(self):
        # Start with dev NOT conflicting during review, then advance dev right before PUT /merge -> HTTP 405!
        self.factory.register(
            'conflict-demo',
            self.repo,
            checks=[['python3', '-c', "assert 'line-from-pr' in open('notes.txt').read()"]],
        )
        base_sha = git(self.remote, 'rev-parse', 'refs/heads/dev~1')
        git(self.remote, 'update-ref', 'refs/heads/dev', base_sha)
        self.pr['mergeable'] = True
        self.pr['base']['sha'] = base_sha
        roles_seen = []
        put_attempts = [0]

        class FakeMerger:
            def invoke(self, role, prompt, tree, output, deadline, fd, model):
                roles_seen.append(role)
                if role == 'merge-resolver':
                    content = (tree / 'notes.txt').read_text()
                    assert '<<<<<<<' in content
                    (tree / 'notes.txt').write_text('header\nline-from-dev\nline-from-pr\n')
                    return {'resolved': True, 'summary': 'Conflit tardif résolu'}
                return {'approve': True, 'reason': 'Fusion propre', 'checks': [], 'findings': []}

        def api_with_late_conflict(repo, path, data=None, method='GET', pages=False):
            if path == f'repos/{self.slug}/pulls/1/merge' and method == 'PUT':
                put_attempts[0] += 1
                if put_attempts[0] == 1:
                    # Simulate another PR landing on dev right before PUT /merge
                    git(self.remote, 'update-ref', 'refs/heads/dev', self.dev_head)
                    self.pr['base']['sha'] = self.dev_head
                    self.pr['mergeable'] = False
                    raise pull_inbox.FactoryError('gh: Pull Request has merge conflicts (HTTP 405)')
            return self._api(repo, path, data=data, method=method, pages=pages)

        merge_queue.enqueue(self.store, self.slug, [pull_inbox.card(self.pr)], 'agent', 'claude', 'conflict-demo')
        with (
            patch('softwarefactory.pull_inbox.origin', return_value=(str(self.remote), self.slug)),
            patch('softwarefactory.pull_inbox.api', side_effect=api_with_late_conflict),
            patch('softwarefactory.pull_inbox.gh', side_effect=self._gh),
            patch('softwarefactory.pull_inbox.providers.adapter', return_value=FakeMerger()),
        ):
            merge_queue.drain(self.store, self.slug, lambda item, fd: pull_inbox.merge(self.store, self.repo, item, fd))

        row, = merge_queue.entries(self.store, self.slug)
        self.assertEqual('merged', row['state'], row)
        self.assertEqual(2, put_attempts[0])
        self.assertEqual(['merge-reviewer', 'merge-resolver', 'merge-reviewer'], roles_seen)
        merged_content = git(self.remote, 'show', 'refs/heads/dev:notes.txt')
        self.assertIn('line-from-dev', merged_content)
        self.assertIn('line-from-pr', merged_content)

    def test_agent_resolves_stale_base_conflict_before_invoking_reviewer(self):
        # GitHub returns stale base.sha + mergeable=True even though live refs/heads/dev already conflicts
        stale_base = git(self.remote, 'rev-parse', 'refs/heads/dev~1')
        self.pr['mergeable'] = True
        self.pr['base']['sha'] = stale_base
        roles_seen = []

        class FakeMerger:
            def invoke(self, role, prompt, tree, output, deadline, fd, model):
                roles_seen.append(role)
                if role == 'merge-resolver':
                    content = (tree / 'notes.txt').read_text()
                    assert '<<<<<<<' in content
                    (tree / 'notes.txt').write_text('header\nline-from-dev\nline-from-pr\n')
                    return {'resolved': True, 'summary': 'Base dev rattrapée'}
                return {'approve': True, 'reason': 'Revue OK', 'checks': [], 'findings': []}

        def api_refreshes_base_on_push(repo, path, data=None, method='GET', pages=False):
            if path == f'repos/{self.slug}/pulls/1':
                current = git(self.remote, 'rev-parse', 'refs/heads/feat/pr-1')
                if current != self.pr['head']['sha']:
                    self.pr['base']['sha'] = self.dev_head
            return self._api(repo, path, data=data, method=method, pages=pages)

        merge_queue.enqueue(self.store, self.slug, [pull_inbox.card(self.pr)], 'agent', 'claude', 'conflict-demo')
        with (
            patch('softwarefactory.pull_inbox.origin', return_value=(str(self.remote), self.slug)),
            patch('softwarefactory.pull_inbox.api', side_effect=api_refreshes_base_on_push),
            patch('softwarefactory.pull_inbox.gh', side_effect=self._gh),
            patch('softwarefactory.pull_inbox.providers.adapter', return_value=FakeMerger()),
        ):
            merge_queue.drain(self.store, self.slug, lambda item, fd: pull_inbox.merge(self.store, self.repo, item, fd))

        row, = merge_queue.entries(self.store, self.slug)
        self.assertEqual('merged', row['state'], row)
        self.assertEqual(['merge-resolver', 'merge-reviewer'], roles_seen)

    def test_direct_mode_blocks_on_http_405_without_invoking_resolver(self):
        self.pr['mergeable'] = True

        def api_405(repo, path, data=None, method='GET', pages=False):
            if path == f'repos/{self.slug}/pulls/1/merge' and method == 'PUT':
                self.pr['mergeable'] = False
                raise pull_inbox.FactoryError('gh: Pull Request has merge conflicts (HTTP 405)')
            return self._api(repo, path, data=data, method=method, pages=pages)

        merge_queue.enqueue(self.store, self.slug, [pull_inbox.card(self.pr)], 'direct', 'claude', 'conflict-demo')
        with (
            patch('softwarefactory.pull_inbox.origin', return_value=(str(self.remote), self.slug)),
            patch('softwarefactory.pull_inbox.api', side_effect=api_405),
            patch('softwarefactory.pull_inbox.gh', side_effect=self._gh),
            patch('softwarefactory.pull_inbox.providers.adapter') as adapter_mock,
        ):
            merge_queue.drain(self.store, self.slug, lambda item, fd: pull_inbox.merge(self.store, self.repo, item, fd))

        row, = merge_queue.entries(self.store, self.slug)
        self.assertEqual('blocked', row['state'])
        self.assertIn('Conflit avec dev', row['detail'])
        adapter_mock.assert_not_called()

    def test_resolve_conflicts_updates_tracked_task_output_head(self):
        job_id = self.factory.submit('conflict-demo', 'Tracked task PR', 'tracked-conflict')
        self.store.record(job_id, 'verified', state='verified', candidate=self.pr_head)
        with self.store.connection() as db:
            db.execute(
                """INSERT INTO task_outputs(job,task,wave,source,head,base_ref,state,url)
                   VALUES (?,?,?,?,?,?,'opened',?)""",
                (job_id, 'backend', self.dev_head, self.pr_head, self.pr_head, 'dev', self.pr['html_url']),
            )

        class ResolveThenReject:
            def invoke(self, role, prompt, tree, output, deadline, fd, model):
                if role == 'merge-resolver':
                    (tree / 'notes.txt').write_text('header\nline-from-dev\nline-from-pr\n')
                    return {'resolved': True, 'summary': 'Conflit résolu'}
                return {'approve': False, 'reason': 'Blocage simulé après résolution', 'checks': [], 'findings': []}

        merge_queue.enqueue(self.store, self.slug, [pull_inbox.card(self.pr)], 'agent', 'claude', 'conflict-demo')
        with (
            patch('softwarefactory.pull_inbox.origin', return_value=(str(self.remote), self.slug)),
            patch('softwarefactory.pull_inbox.api', side_effect=self._api),
            patch('softwarefactory.pull_inbox.gh', side_effect=self._gh),
            patch('softwarefactory.pull_inbox.providers.adapter', return_value=ResolveThenReject()),
        ):
            merge_queue.drain(self.store, self.slug, lambda item, fd: pull_inbox.merge(self.store, self.repo, item, fd))

        new_head = git(self.remote, 'rev-parse', 'refs/heads/feat/pr-1')
        self.assertNotEqual(self.pr_head, new_head)
        row, = merge_queue.entries(self.store, self.slug)
        self.assertEqual('blocked', row['state'])
        self.assertEqual(new_head, row['head'])
        _, task_name, tracked_head = pull_inbox.tracked_job(self.store, self.pr['html_url'])
        self.assertEqual('backend', task_name)
        self.assertEqual(new_head, tracked_head)

        # Also verify _sync_tracked_head updates jobs.candidate for single-PR state='pr_opened' jobs
        single_job = self.factory.submit('conflict-demo', 'Single PR', 'single-pr')
        single_url = f'https://github.com/{self.slug}/pull/99'
        self.store.record(single_job, 'pr_opened', single_url, state='pr_opened', candidate=self.pr_head)
        self.assertTrue(pull_inbox._sync_tracked_head(self.store, single_url, self.pr_head, new_head))
        self.assertEqual(new_head, self.store.job(single_job)['candidate'])

    def test_conflict_resolver_receives_intent_handoff_and_targeted_dev_delta(self):
        job_id = self.factory.submit('conflict-demo', 'Ajouter la ligne PR dans notes.txt', 'conflict-handoff')
        base_sha = git(self.remote, 'rev-parse', 'refs/heads/dev~1')
        plan = {
            'question': '',
            'criteria': ['notes.txt conserve les lignes existantes et ajoute line-from-pr'],
            'tasks': [{
                'id': 'notes-task',
                'instructions': 'Ajouter line-from-pr dans notes.txt',
                'files': ['notes.txt'],
                'depends_on': [],
                'hints': ['notes.txt commence par header'],
            }],
            'proofs': [],
            'checks': [],
        }
        with self.store.connection() as db:
            db.execute('UPDATE jobs SET base=?, candidate=?, state=?, plan=? WHERE id=?',
                       (base_sha, self.pr_head, 'verified', json.dumps(plan), job_id))
            db.execute(
                "INSERT INTO job_prs(job,branch,base_sha,base_ref,slug,head,state,url) VALUES (?,?,?,?,?,?,'opened',?)",
                (job_id, f'factory/{job_id}', base_sha, 'dev', self.slug, self.pr_head, self.pr['html_url']),
            )

        resolver_prompts = []

        class CaptureMerger:
            def invoke(self, role, prompt, tree, output, deadline, fd, model):
                if role == 'merge-resolver':
                    resolver_prompts.append(prompt)
                    (tree / 'notes.txt').write_text('header\nline-from-dev\nline-from-pr\n')
                    return {'resolved': True, 'summary': 'Conflit résolu avec contexte'}
                return {'approve': True, 'reason': 'Fusion propre', 'checks': [], 'findings': []}

        merge_queue.enqueue(self.store, self.slug, [pull_inbox.card(self.pr)], 'agent', 'claude', 'conflict-demo')
        with (
            patch('softwarefactory.pull_inbox.origin', return_value=(str(self.remote), self.slug)),
            patch('softwarefactory.pull_inbox.api', side_effect=self._api),
            patch('softwarefactory.pull_inbox.gh', side_effect=self._gh),
            patch('softwarefactory.pull_inbox._verify_pr_for_merge', return_value=('ok', self.pr)),
            patch('softwarefactory.pull_inbox.providers.adapter', return_value=CaptureMerger()),
        ):
            merge_queue.drain(self.store, self.slug, lambda item, fd: pull_inbox.merge(self.store, self.repo, item, fd))

        self.assertEqual(1, len(resolver_prompts))
        prompt = resolver_prompts[0]
        self.assertIn('Task intent handoff', prompt)
        self.assertIn('Ajouter la ligne PR dans notes.txt', prompt)
        self.assertIn('notes.txt commence par header', prompt)
        self.assertIn('Targeted dev changes on conflicted files', prompt)
        self.assertIn('line-from-dev', prompt)

    def test_requeue_accepts_and_syncs_already_pushed_sf_conflict_resolution_commit(self):
        # Set up a tracked job whose task_outputs.head is still self.pr_head, and whose objects.git
        # was cloned BEFORE the conflict-resolution commit was pushed to remote.
        job_id = self.factory.submit('conflict-demo', 'Tracked requeue', 'tracked-requeue')
        bare = self.store.directory(job_id) / 'objects.git'
        git(self.root, 'clone', '--bare', self.remote, bare)
        plan = dict(
            tasks=[dict(id='backend', depends_on=[])],
            proofs=[dict(id='p1', owner='backend', criterion='OK', expected='ok', command=['true'])],
            checks=[['true']],
        )
        self.store.record(job_id, 'verified', state='verified', candidate=self.pr_head, plan=json.dumps(plan))
        with self.store.connection() as db:
            db.execute(
                """INSERT INTO task_outputs(job,task,wave,source,head,base_ref,state,url)
                   VALUES (?,?,?,?,?,?,'opened',?)""",
                (job_id, 'backend', self.dev_head, self.pr_head, self.pr_head, 'dev', self.pr['html_url']),
            )

        # Push an SF conflict-resolution merge commit onto feat/pr-1 without updating task_outputs.head
        git(self.repo, 'checkout', 'feat/pr-1')
        subprocess.run(['git', 'merge', '--no-commit', '--no-ff', 'dev'], cwd=self.repo, capture_output=True)
        (self.repo / 'notes.txt').write_text('header\nline-from-dev\nline-from-pr\n')
        git(self.repo, 'add', 'notes.txt')
        git(
            self.repo,
            '-c', 'user.name=SoftwareFactory',
            '-c', 'user.email=agent@softwarefactory.local',
            'commit', '--no-edit', '-m', 'Merge dev into feat/pr-1 (conflits résolus par SoftwareFactory)',
        )
        resolved_head = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'push', 'origin', 'feat/pr-1')
        git(self.remote, 'update-ref', 'refs/pull/1/head', resolved_head)
        self.pr['head']['sha'] = resolved_head
        self.pr['mergeable'] = True

        verify_calls = []

        def fake_verify(store, repo, remote, slug, path, item, pr, job, task, *, force, expected_base=None):
            verify_calls.append((item['head'], force, expected_base))
            return 'ok', pr

        class ApproveReviewer:
            def invoke(self, role, prompt, tree, output, deadline, fd, model):
                assert role == 'merge-reviewer'
                return {'approve': True, 'reason': 'Fusion propre', 'checks': [], 'findings': []}

        merge_queue.enqueue(self.store, self.slug, [pull_inbox.card(self.pr)], 'agent', 'claude', 'conflict-demo')
        with (
            patch('softwarefactory.pull_inbox.origin', return_value=(str(self.remote), self.slug)),
            patch('softwarefactory.pull_inbox.api', side_effect=self._api),
            patch('softwarefactory.pull_inbox.gh', side_effect=self._gh),
            patch('softwarefactory.pull_inbox._verify_pr_for_merge', side_effect=fake_verify),
            patch('softwarefactory.pull_inbox.providers.adapter', return_value=ApproveReviewer()),
        ):
            merge_queue.drain(self.store, self.slug, lambda item, fd: pull_inbox.merge(self.store, self.repo, item, fd))

        row, = merge_queue.entries(self.store, self.slug)
        self.assertEqual('merged', row['state'], row)
        self.assertEqual([(resolved_head, True, self.dev_head)], verify_calls)
        _, _, synced_head = pull_inbox.tracked_job(self.store, self.pr['html_url'])
        self.assertEqual(resolved_head, synced_head)

    def test_requeue_rejects_external_non_sf_commit_push_on_tracked_pr(self):
        job_id = self.factory.submit('conflict-demo', 'Tracked external push', 'tracked-external')
        bare = self.store.directory(job_id) / 'objects.git'
        git(self.root, 'clone', '--bare', self.remote, bare)
        self.store.record(job_id, 'verified', state='verified', candidate=self.pr_head)
        with self.store.connection() as db:
            db.execute(
                """INSERT INTO task_outputs(job,task,wave,source,head,base_ref,state,url)
                   VALUES (?,?,?,?,?,?,'opened',?)""",
                (job_id, 'backend', self.dev_head, self.pr_head, self.pr_head, 'dev', self.pr['html_url']),
            )

        # Push an external (non-SF) commit on top of feat/pr-1
        git(self.repo, 'checkout', 'feat/pr-1')
        (self.repo / 'extra.txt').write_text('unreviewed external edit\n')
        git(self.repo, 'add', 'extra.txt')
        git(
            self.repo,
            '-c', 'user.name=External',
            '-c', 'user.email=external@example.com',
            'commit', '-m', 'manual tweak',
        )
        external_head = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'push', 'origin', 'feat/pr-1')
        git(self.remote, 'update-ref', 'refs/pull/1/head', external_head)
        self.pr['head']['sha'] = external_head
        self.pr['mergeable'] = True

        merge_queue.enqueue(self.store, self.slug, [pull_inbox.card(self.pr)], 'agent', 'claude', 'conflict-demo')
        with (
            patch('softwarefactory.pull_inbox.origin', return_value=(str(self.remote), self.slug)),
            patch('softwarefactory.pull_inbox.api', side_effect=self._api),
            patch('softwarefactory.pull_inbox.gh', side_effect=self._gh),
            patch('softwarefactory.pull_inbox.providers.adapter') as adapter_mock,
        ):
            merge_queue.drain(self.store, self.slug, lambda item, fd: pull_inbox.merge(self.store, self.repo, item, fd))

        row, = merge_queue.entries(self.store, self.slug)
        self.assertEqual('blocked', row['state'])
        self.assertIn('La demande SoftwareFactory attend sa validation pour cette version.', row['detail'])
        _, _, tracked_head = pull_inbox.tracked_job(self.store, self.pr['html_url'])
        self.assertEqual(self.pr_head, tracked_head)
        adapter_mock.assert_not_called()

        # Even a spoofed single-parent commit with SF email and marker must be rejected
        git(self.repo, 'checkout', self.pr_head)
        (self.repo / 'spoof.txt').write_text('spoof\n')
        git(self.repo, 'add', 'spoof.txt')
        git(
            self.repo,
            '-c', 'user.name=SoftwareFactory',
            '-c', 'user.email=agent@softwarefactory.local',
            'commit', '-m', 'Merge dev into feat/pr-1 (conflits résolus par SoftwareFactory)',
        )
        spoof_head = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'push', '-f', 'origin', f'{spoof_head}:refs/heads/feat/pr-1')
        git(self.remote, 'update-ref', 'refs/pull/1/head', spoof_head)
        self.assertFalse(
            pull_inbox._is_sf_conflict_resolution(bare, str(self.remote), 1, self.pr_head, spoof_head)
        )

    def test_verify_pr_for_merge_retries_until_stale_merge_ref_catches_up_to_live_dev(self):
        # Create PR #2 branched from pre-sibling dev (stale_base) adding a non-conflicting file.
        # Live refs/heads/dev on self.remote is already at self.dev_head (after a sibling PR merged).
        stale_base = git(self.remote, 'rev-parse', 'refs/heads/dev~1')
        git(self.repo, 'checkout', '-b', 'feat/pr-2', stale_base)
        (self.repo / 'pr2.txt').write_text('from-pr-2\n')
        git(self.repo, 'add', 'pr2.txt')
        git(self.repo, 'commit', '-m', 'pr2 change')
        pr2_head = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'push', 'origin', 'feat/pr-2')
        git(self.remote, 'update-ref', 'refs/pull/2/head', pr2_head)

        # Stale GitHub merge ref built against stale_base instead of live self.dev_head
        stale_tree = git(self.remote, 'merge-tree', '--write-tree', stale_base, pr2_head)
        stale_merge = git(
            self.remote,
            '-c', 'user.name=GitHub',
            '-c', 'user.email=gh@example.com',
            'commit-tree', stale_tree,
            '-p', stale_base,
            '-p', pr2_head,
            '-m', 'Stale merge PR #2',
        )
        git(self.remote, 'update-ref', 'refs/pull/2/merge', stale_merge)

        # Fresh combined merge commit built against live self.dev_head
        fresh_tree = git(self.remote, 'merge-tree', '--write-tree', self.dev_head, pr2_head)
        fresh_merge = git(
            self.remote,
            '-c', 'user.name=GitHub',
            '-c', 'user.email=gh@example.com',
            'commit-tree', fresh_tree,
            '-p', self.dev_head,
            '-p', pr2_head,
            '-m', 'Fresh merge PR #2',
        )

        job_id = self.factory.submit('conflict-demo', 'Stale merge ref retry', 'stale-ref-retry')
        bare = self.store.directory(job_id) / 'objects.git'
        git(self.root, 'clone', '--bare', self.remote, bare)
        pr2_url = f'https://github.com/{self.slug}/pull/2'
        plan = dict(
            tasks=[dict(id='task-2', depends_on=[])],
            proofs=[],
            checks=[['true']],
        )
        self.store.record(job_id, 'verified', state='verified', candidate=pr2_head, plan=json.dumps(plan))
        with self.store.connection() as db:
            db.execute(
                """INSERT INTO task_outputs(job,task,wave,source,head,base_ref,state,url)
                   VALUES (?,?,?,?,?,?,'opened',?)""",
                (job_id, 'task-2', stale_base, pr2_head, pr2_head, 'dev', pr2_url),
            )

        pr2 = {
            'number': 2,
            'title': 'PR #2',
            'state': 'open',
            'draft': False,
            'merged': False,
            'mergeable': True,
            'html_url': pr2_url,
            'head': {'sha': pr2_head, 'ref': 'feat/pr-2', 'repo': {'full_name': self.slug}},
            'base': {'sha': stale_base, 'ref': 'dev', 'repo': {'full_name': self.slug}},
        }
        item = dict(slug=self.slug, number=2, head=pr2_head)
        gh_info = {
            'state': 'OPEN',
            'baseRefName': 'dev',
            'baseRefOid': stale_base,
            'headRefOid': pr2_head,
            'isCrossRepository': False,
        }
        api_refreshes = [0]
        checked_shas = []
        checked_contents = []
        sleep_calls = []

        def fake_pull_api(repo, path, data=None, method='GET', pages=False):
            self.assertEqual(f'repos/{self.slug}/pulls/2', path)
            api_refreshes[0] += 1
            if api_refreshes[0] >= 2:
                # GitHub finishes recomputing baseRefOid and refs/pull/2/merge against live dev
                pr2['base']['sha'] = self.dev_head
                gh_info['baseRefOid'] = self.dev_head
                git(self.remote, 'update-ref', 'refs/pull/2/merge', fresh_merge)
            return json.loads(json.dumps(pr2))

        def fake_pr_gh(repo, *args):
            return json.dumps(gh_info)

        def fake_evidence_api(repo, path, payload=None, pages=False):
            if path == 'user':
                return {'login': 'runner'}
            if pages:
                return [[]]
            if '/statuses/' in path:
                return {}
            return {'user': {'login': 'runner'}, 'body': payload['body'], 'html_url': f'{pr2_url}#issuecomment-1'}

        def fake_run_checks(store, key, sha, checks, checkout, folder, deadline, lock_fd, repo=None):
            checked_shas.append(sha)
            checked_contents.append((
                (checkout / 'notes.txt').read_text(),
                (checkout / 'pr2.txt').read_text(),
            ))

        with (
            patch('softwarefactory.pull_inbox.api', side_effect=fake_pull_api),
            patch('softwarefactory.pull_inbox.time.sleep', side_effect=sleep_calls.append),
            patch('softwarefactory.pr_verification.gh', side_effect=fake_pr_gh),
            patch('softwarefactory.github_evidence.api', side_effect=fake_evidence_api),
            patch('softwarefactory.pr_verification.run_proofs', return_value=[]),
            patch('softwarefactory.pr_verification.run_checks', side_effect=fake_run_checks),
        ):
            status, refreshed = pull_inbox._verify_pr_for_merge(
                self.store,
                self.repo,
                str(self.remote),
                self.slug,
                f'repos/{self.slug}/pulls/2',
                item,
                pr2,
                self.store.job(job_id),
                'task-2',
                force=False,
                expected_base=self.dev_head,
            )

        self.assertEqual('ok', status)
        self.assertEqual(self.dev_head, refreshed['base']['sha'])
        self.assertEqual(2, api_refreshes[0])
        self.assertEqual([0.5, 1.0], [d for d in sleep_calls if d >= 0.5])
        self.assertEqual([fresh_merge], checked_shas)
        self.assertEqual(1, len(checked_contents))
        self.assertIn('line-from-dev', checked_contents[0][0])
        self.assertEqual('from-pr-2\n', checked_contents[0][1])

    def test_verify_pr_for_merge_succeeds_with_fresh_merge_ref_and_stale_base_metadata(self):
        # Create PR #3 branched from pre-sibling dev (stale_base) adding a non-conflicting file.
        # Live refs/heads/dev on self.remote is already at self.dev_head.
        # GitHub rebuilds refs/pull/3/merge against self.dev_head while both gh baseRefOid and
        # REST pr['base']['sha'] continue reporting stale_base.
        stale_base = git(self.remote, 'rev-parse', 'refs/heads/dev~1')
        git(self.repo, 'checkout', '-b', 'feat/pr-3', stale_base)
        (self.repo / 'pr3.txt').write_text('from-pr-3\n')
        git(self.repo, 'add', 'pr3.txt')
        git(self.repo, 'commit', '-m', 'pr3 change')
        pr3_head = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'push', 'origin', 'feat/pr-3')
        git(self.remote, 'update-ref', 'refs/pull/3/head', pr3_head)

        stale_tree = git(self.remote, 'merge-tree', '--write-tree', stale_base, pr3_head)
        stale_merge = git(
            self.remote,
            '-c', 'user.name=GitHub',
            '-c', 'user.email=gh@example.com',
            'commit-tree', stale_tree,
            '-p', stale_base,
            '-p', pr3_head,
            '-m', 'Stale merge PR #3',
        )
        git(self.remote, 'update-ref', 'refs/pull/3/merge', stale_merge)

        fresh_tree = git(self.remote, 'merge-tree', '--write-tree', self.dev_head, pr3_head)
        fresh_merge = git(
            self.remote,
            '-c', 'user.name=GitHub',
            '-c', 'user.email=gh@example.com',
            'commit-tree', fresh_tree,
            '-p', self.dev_head,
            '-p', pr3_head,
            '-m', 'Fresh merge PR #3',
        )

        job_id = self.factory.submit('conflict-demo', 'Stale base metadata', 'stale-base-meta')
        bare = self.store.directory(job_id) / 'objects.git'
        git(self.root, 'clone', '--bare', self.remote, bare)
        pr3_url = f'https://github.com/{self.slug}/pull/3'
        plan = dict(
            tasks=[dict(id='task-3', depends_on=[])],
            proofs=[],
            checks=[['true']],
        )
        self.store.record(job_id, 'verified', state='verified', candidate=pr3_head, plan=json.dumps(plan))
        with self.store.connection() as db:
            db.execute(
                """INSERT INTO task_outputs(job,task,wave,source,head,base_ref,state,url)
                   VALUES (?,?,?,?,?,?,'opened',?)""",
                (job_id, 'task-3', stale_base, pr3_head, pr3_head, 'dev', pr3_url),
            )

        pr3 = {
            'number': 3,
            'title': 'PR #3',
            'state': 'open',
            'draft': False,
            'merged': False,
            'mergeable': True,
            'html_url': pr3_url,
            'head': {'sha': pr3_head, 'ref': 'feat/pr-3', 'repo': {'full_name': self.slug}},
            'base': {'sha': stale_base, 'ref': 'dev', 'repo': {'full_name': self.slug}},
        }
        item = dict(slug=self.slug, number=3, head=pr3_head)
        gh_info = {
            'state': 'OPEN',
            'baseRefName': 'dev',
            'baseRefOid': stale_base,
            'headRefOid': pr3_head,
            'isCrossRepository': False,
        }
        api_refreshes = [0]
        checked_shas = []
        checked_contents = []
        comment_bodies = []
        sleep_calls = []

        def fake_pull_api(repo, path, data=None, method='GET', pages=False):
            self.assertEqual(f'repos/{self.slug}/pulls/3', path)
            api_refreshes[0] += 1
            if api_refreshes[0] >= 1:
                # GitHub updates refs/pull/3/merge against live dev, but baseRefOid and pr['base']['sha'] stay stale
                git(self.remote, 'update-ref', 'refs/pull/3/merge', fresh_merge)
            return json.loads(json.dumps(pr3))

        def fake_pr_gh(repo, *args):
            return json.dumps(gh_info)

        def fake_evidence_api(repo, path, payload=None, pages=False):
            if path == 'user':
                return {'login': 'runner'}
            if pages:
                return [[]]
            if '/statuses/' in path:
                return {}
            comment_bodies.append(payload['body'])
            return {'user': {'login': 'runner'}, 'body': payload['body'], 'html_url': f'{pr3_url}#issuecomment-1'}

        def fake_run_checks(store, key, sha, checks, checkout, folder, deadline, lock_fd, repo=None):
            checked_shas.append(sha)
            checked_contents.append((
                (checkout / 'notes.txt').read_text(),
                (checkout / 'pr3.txt').read_text(),
            ))

        with (
            patch('softwarefactory.pull_inbox.api', side_effect=fake_pull_api),
            patch('softwarefactory.pull_inbox.time.sleep', side_effect=sleep_calls.append),
            patch('softwarefactory.pr_verification.gh', side_effect=fake_pr_gh),
            patch('softwarefactory.github_evidence.api', side_effect=fake_evidence_api),
            patch('softwarefactory.pr_verification.run_proofs', return_value=[]),
            patch('softwarefactory.pr_verification.run_checks', side_effect=fake_run_checks),
        ):
            status, refreshed = pull_inbox._verify_pr_for_merge(
                self.store,
                self.repo,
                str(self.remote),
                self.slug,
                f'repos/{self.slug}/pulls/3',
                item,
                pr3,
                self.store.job(job_id),
                'task-3',
                force=False,
                expected_base=self.dev_head,
            )

        self.assertEqual('ok', status)
        self.assertEqual(stale_base, refreshed['base']['sha'])
        self.assertEqual(stale_base, gh_info['baseRefOid'])
        self.assertEqual(1, api_refreshes[0])
        self.assertEqual([0.5], [d for d in sleep_calls if d >= 0.5])
        self.assertEqual([fresh_merge], checked_shas)
        self.assertEqual(1, len(checked_contents))
        self.assertIn('line-from-dev', checked_contents[0][0])
        self.assertEqual('from-pr-3\n', checked_contents[0][1])
        self.assertEqual(1, len(comment_bodies))
        self.assertIn(f'Base `{self.dev_head}`', comment_bodies[0])

    def test_verify_pr_for_merge_falls_back_to_local_merge_when_ref_stays_stale(self):
        # Create PR #4 branched from pre-sibling dev (stale_base) adding a non-conflicting file.
        # Live refs/heads/dev is already at self.dev_head, while refs/pull/4/merge stays stale
        # across every retry attempt.
        stale_base = git(self.remote, 'rev-parse', 'refs/heads/dev~1')
        git(self.repo, 'checkout', '-b', 'feat/pr-4', stale_base)
        (self.repo / 'pr4.txt').write_text('from-pr-4\n')
        git(self.repo, 'add', 'pr4.txt')
        git(self.repo, 'commit', '-m', 'pr4 change')
        pr4_head = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'push', 'origin', 'feat/pr-4')
        git(self.remote, 'update-ref', 'refs/pull/4/head', pr4_head)

        stale_tree = git(self.remote, 'merge-tree', '--write-tree', stale_base, pr4_head)
        stale_merge = git(
            self.remote,
            '-c', 'user.name=GitHub',
            '-c', 'user.email=gh@example.com',
            'commit-tree', stale_tree,
            '-p', stale_base,
            '-p', pr4_head,
            '-m', 'Stale merge PR #4',
        )
        git(self.remote, 'update-ref', 'refs/pull/4/merge', stale_merge)

        job_id = self.factory.submit('conflict-demo', 'Chronically stale merge ref', 'stale-ref-fallback')
        bare = self.store.directory(job_id) / 'objects.git'
        git(self.root, 'clone', '--bare', self.remote, bare)
        pr4_url = f'https://github.com/{self.slug}/pull/4'
        plan = dict(
            tasks=[dict(id='task-4', depends_on=[])],
            proofs=[],
            checks=[['true']],
        )
        self.store.record(job_id, 'verified', state='verified', candidate=pr4_head, plan=json.dumps(plan))
        with self.store.connection() as db:
            db.execute(
                """INSERT INTO task_outputs(job,task,wave,source,head,base_ref,state,url)
                   VALUES (?,?,?,?,?,?,'opened',?)""",
                (job_id, 'task-4', stale_base, pr4_head, pr4_head, 'dev', pr4_url),
            )

        pr4 = {
            'number': 4,
            'title': 'PR #4',
            'state': 'open',
            'draft': False,
            'merged': False,
            'mergeable': True,
            'html_url': pr4_url,
            'head': {'sha': pr4_head, 'ref': 'feat/pr-4', 'repo': {'full_name': self.slug}},
            'base': {'sha': stale_base, 'ref': 'dev', 'repo': {'full_name': self.slug}},
        }
        item = dict(slug=self.slug, number=4, head=pr4_head)
        gh_info = {
            'state': 'OPEN',
            'baseRefName': 'dev',
            'baseRefOid': stale_base,
            'headRefOid': pr4_head,
            'isCrossRepository': False,
        }
        sleep_calls = []
        status_paths = []
        checked_contents = []

        def fake_pull_api(repo, path, data=None, method='GET', pages=False):
            return json.loads(json.dumps(pr4))

        def fake_evidence_api(repo, path, payload=None, pages=False):
            if path == 'user':
                return {'login': 'runner'}
            if pages:
                return [[]]
            if '/statuses/' in path:
                status_paths.append((path, payload['state']))
                return {}
            return {'user': {'login': 'runner'}, 'body': payload['body'], 'html_url': f'{pr4_url}#issuecomment-1'}

        def fake_run_checks(store, key, sha, checks, checkout, folder, deadline, lock_fd, repo=None):
            checked_contents.append((
                sha,
                (checkout / 'notes.txt').read_text(),
                (checkout / 'pr4.txt').read_text(),
            ))

        with (
            patch('softwarefactory.pull_inbox.api', side_effect=fake_pull_api),
            patch('softwarefactory.pull_inbox.time.sleep', side_effect=sleep_calls.append),
            patch('softwarefactory.pr_verification.gh', return_value=json.dumps(gh_info)),
            patch('softwarefactory.github_evidence.api', side_effect=fake_evidence_api),
            patch('softwarefactory.pr_verification.run_proofs', return_value=[]),
            patch('softwarefactory.pr_verification.run_checks', side_effect=fake_run_checks),
        ):
            status, refreshed = pull_inbox._verify_pr_for_merge(
                self.store,
                self.repo,
                str(self.remote),
                self.slug,
                f'repos/{self.slug}/pulls/4',
                item,
                pr4,
                self.store.job(job_id),
                'task-4',
                force=False,
                expected_base=self.dev_head,
            )

        self.assertEqual('ok', status)
        self.assertEqual(7, len(sleep_calls))
        self.assertEqual(1, len(checked_contents))
        self.assertNotEqual(stale_merge, checked_contents[0][0])
        self.assertIn('line-from-dev', checked_contents[0][1])
        self.assertEqual('from-pr-4\n', checked_contents[0][2])
        self.assertEqual(
            [
                (f'repos/{self.slug}/statuses/{pr4_head}', 'pending'),
                (f'repos/{self.slug}/statuses/{pr4_head}', 'success'),
            ],
            status_paths,
        )

    def test_verify_pr_for_merge_returns_conflict_when_local_merge_tree_conflicts_with_stale_mergeable(self):
        # PR #1 conflicts with self.dev_head on notes.txt, while GitHub's mergeable stays None
        # and refs/pull/1/merge is missing.
        stale_base = git(self.remote, 'rev-parse', 'refs/heads/dev~1')
        job_id = self.factory.submit('conflict-demo', 'Local merge-tree conflict', 'local-mt-conflict')
        bare = self.store.directory(job_id) / 'objects.git'
        git(self.root, 'clone', '--bare', self.remote, bare)
        plan = dict(
            tasks=[dict(id='task-1', depends_on=[])],
            proofs=[],
            checks=[['true']],
        )
        self.store.record(job_id, 'verified', state='verified', candidate=self.pr_head, plan=json.dumps(plan))
        with self.store.connection() as db:
            db.execute(
                """INSERT INTO task_outputs(job,task,wave,source,head,base_ref,state,url)
                   VALUES (?,?,?,?,?,?,'opened',?)""",
                (job_id, 'task-1', stale_base, self.pr_head, self.pr_head, 'dev', self.pr['html_url']),
            )

        stale_pr = json.loads(json.dumps(self.pr))
        stale_pr['mergeable'] = None
        stale_pr['base']['sha'] = stale_base
        item = dict(slug=self.slug, number=1, head=self.pr_head)
        gh_info = {
            'state': 'OPEN',
            'baseRefName': 'dev',
            'baseRefOid': stale_base,
            'headRefOid': self.pr_head,
            'isCrossRepository': False,
        }
        sleep_calls = []

        with (
            patch('softwarefactory.pull_inbox.api', return_value=stale_pr),
            patch('softwarefactory.pull_inbox.time.sleep', side_effect=sleep_calls.append),
            patch('softwarefactory.pr_verification.gh', return_value=json.dumps(gh_info)),
            patch('softwarefactory.pr_verification.run_proofs') as run_proofs_mock,
            patch('softwarefactory.pr_verification.run_checks') as run_checks_mock,
        ):
            status, returned_pr = pull_inbox._verify_pr_for_merge(
                self.store,
                self.repo,
                str(self.remote),
                self.slug,
                f'repos/{self.slug}/pulls/1',
                item,
                stale_pr,
                self.store.job(job_id),
                'task-1',
                force=False,
                expected_base=self.dev_head,
            )

        self.assertEqual('conflict', status)
        self.assertEqual(7, len(sleep_calls))
        self.assertEqual(self.pr_head, returned_pr['head']['sha'])
        run_proofs_mock.assert_not_called()
        run_checks_mock.assert_not_called()


if __name__ == '__main__':
    unittest.main()
