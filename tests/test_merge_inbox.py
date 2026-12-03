import copy
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory, FactoryError
from softwarefactory import merge_queue, providers, pull_inbox
from softwarefactory.process import git


class MergeInboxTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'dev')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        git(self.repo, 'commit', '--allow-empty', '-m', 'base')
        self.factory = Factory(root / 'store')
        self.store = self.factory.store
        self.slug = 'test/shop'
        self.base = git(self.repo, 'rev-parse', 'dev')
        self.pulls = {}
        self.merges = []
        self.drafts = []
        self.checks = []
        for n in (1, 2, 3):
            git(self.repo, 'switch', '-c', f'pr-{n}', self.base)
            (self.repo / f'feature-{n}').write_text(str(n))
            git(self.repo, 'add', '.')
            git(self.repo, 'commit', '-m', f'feature {n}')
            head = git(self.repo, 'rev-parse', 'HEAD')
            git(self.repo, 'update-ref', f'refs/pull/{n}/head', head)
            self.pulls[n] = dict(
                number=n,
                title=f'Feature {n}',
                head=dict(sha=head),
                draft=True,
                state='open',
                merged=False,
                html_url=f'https://github.com/{self.slug}/pull/{n}',
                mergeable=True,
                base=dict(ref='dev', repo=dict(full_name=self.slug)),
            )
        self.enterContext(patch.dict(os.environ, {}, clear=False))
        os.environ.pop('SF_GITHUB_CHECK_TIMEOUT', None)
        self.enterContext(patch('softwarefactory.pull_inbox.origin', return_value=(str(self.repo), self.slug)))
        self.enterContext(patch('softwarefactory.pull_inbox.api', side_effect=self.api))
        self.enterContext(patch('softwarefactory.pull_inbox.gh', side_effect=self.gh))

    def api(self, repo, path, payload=None, *, method=None, pages=False):
        if pages:
            return [[copy.deepcopy(self.pulls[1])], [copy.deepcopy(self.pulls[n]) for n in (2, 3)]]
        if path == f'repos/{self.slug}':
            return {'allow_merge_commit': True}
        n = int(path.split('/pulls/')[1].split('/')[0])
        pr = self.pulls[n]
        base = git(repo, 'rev-parse', 'dev')
        if method is None:
            pr['base']['sha'] = base
            return copy.deepcopy(pr)
        self.assertEqual(('PUT', 'merge', pr['head']['sha']), (method, payload['merge_method'], payload['sha']))
        self.assertFalse(pr['draft'])
        tree = git(repo, 'merge-tree', '--write-tree', base, payload['sha'])
        result = git(repo, 'commit-tree', tree, '-p', base, '-p', payload['sha'], '-m', f'merge {n}')
        git(repo, 'update-ref', 'refs/heads/dev', result, base)
        self.merges.append((n, base))
        pr.update(merged=True, state='closed', merge_commit_sha=result)
        return dict(merged=True, sha=result)

    def gh(self, repo, action, number, *args):
        n = int(number)
        if action == 'view':
            rollup = self.checks() if callable(self.checks) else self.checks
            return json.dumps(
                dict(
                    reviewDecision='',
                    statusCheckRollup=rollup,
                    headRefOid=self.pulls[n]['head']['sha'],
                    baseRefOid=git(repo, 'rev-parse', 'dev'),
                    baseRefName=self.pulls[n]['base']['ref'],
                )
            )
        self.assertEqual('ready', action)
        self.pulls[n]['draft'] = False
        self.drafts.append(n)

    def queue(self, n, mode='direct', effort='high'):
        merge_queue.enqueue(self.store, self.slug, [pull_inbox.card(self.pulls[n])], mode, 'claude', 'shop', effort=effort)

    def drain(self, store=None):
        store = store or self.store
        merge_queue.drain(store, self.slug, lambda item, fd: pull_inbox.merge(store, self.repo, item, fd))

    def test_multiple_merges_use_new_dev_and_preserve_every_file(self):
        self.assertEqual([1, 2, 3], [p['number'] for p in pull_inbox.list_open(self.repo, self.slug)])
        self.queue(1)
        self.queue(2)
        self.queue(2)
        self.drain(Factory(self.store.home).store)
        self.assertEqual([(1, self.base), (2, self.pulls[1]['merge_commit_sha'])], self.merges)
        self.assertEqual(['feature-1', 'feature-2'], git(self.repo, 'ls-tree', '--name-only', 'dev').splitlines())
        self.assertEqual(['merged', 'merged'], [r['state'] for r in merge_queue.entries(self.store, self.slug)])
        self.assertEqual([1, 2], self.drafts)

    def test_conflict_keeps_blocked_pr_and_continues_with_rest(self):
        self.pulls[1]['mergeable'] = False
        self.queue(1)
        self.queue(2)
        self.drain()
        self.assertEqual(['blocked', 'merged'], [r['state'] for r in merge_queue.entries(self.store, self.slug)])
        self.pulls[1]['mergeable'] = True
        self.queue(1)
        self.drain()
        self.assertEqual([2, 1], self.drafts)
        self.assertEqual(['feature-1', 'feature-2'], git(self.repo, 'ls-tree', '--name-only', 'dev').splitlines())

    def test_changed_head_failing_checks_and_retarget_never_merge(self):
        self.queue(1)
        self.queue(2)
        self.queue(3)
        self.pulls[1]['head']['sha'] = self.base
        self.pulls[2]['base']['ref'] = 'prod'
        self.checks = [dict(name='test', status='COMPLETED', conclusion='FAILURE')]
        self.drain()
        self.assertEqual(['blocked'] * 3, [r['state'] for r in merge_queue.entries(self.store, self.slug)])
        self.assertEqual([], self.merges)
        self.assertEqual([], self.drafts)

    def test_agent_tests_real_integration_before_merge_and_rejects_another(self):
        tested = []

        class Reviewer:
            def invoke(self, role, prompt, tree, out, deadline, fd, model):
                self_test.assertEqual('merge-reviewer', role)
                tested.append(sorted(p.name for p in tree.glob('feature-*')))
                return dict(
                    approve=len(tested) == 1,
                    reason='Revue de la version intégrée',
                    checks=[['python3', '-c', "from pathlib import Path; assert Path('feature-1').exists()"]],
                )

        self_test = self
        with patch('softwarefactory.pull_inbox.providers.adapter', return_value=Reviewer()) as adapter:
            self.queue(1, 'agent', 'medium')
            self.queue(2, 'agent', 'max')
            providers.select(self.store, 'agy', 'low')
            self.drain()
            self.assertEqual([('claude', 'medium'), ('claude', 'max')],
                             [(call.args[0]['provider'], call.args[0]['effort']) for call in adapter.call_args_list])
        self.assertEqual([['feature-1'], ['feature-1', 'feature-2']], tested)
        self.assertEqual(['merged', 'blocked'], [r['state'] for r in merge_queue.entries(self.store, self.slug)])

    def test_migration_keeps_existing_merge_and_its_original_effort(self):
        self.queue(1, 'agent')
        with self.store.connection() as db:
            db.execute('ALTER TABLE merge_queue DROP COLUMN effort')
            db.execute('ALTER TABLE merge_queue DROP COLUMN model')
        providers.select(self.store, 'claude', 'max')
        store = Factory(self.store.home).store
        row, = merge_queue.entries(store, self.slug)
        self.assertEqual(
            (1, 'queued', 'claude', 'high', ''),
            (row['number'], row['state'], row['provider'], row['effort'], row['model']),
        )

    def test_merge_agent_uses_reviewer_role_provider_effort_and_model(self):
        from softwarefactory.desk_state import Desk

        providers.select(self.store, 'codex', 'low', 'gpt-coord', role='coordinator')
        providers.select(self.store, 'agy', 'max', 'gemini-4-neon-xhigh', role='reviewer')
        desk = Desk(self.factory, self.repo.resolve())
        desk.slug = self.slug
        with patch('softwarefactory.desk_tasks.launch'):
            desk.enqueue([pull_inbox.card(self.pulls[1])], 'agent')
        providers.select(self.store, 'claude', 'low', 'haiku', role='reviewer')

        seen = []

        class Reviewer:
            def invoke(self, role, prompt, tree, out, deadline, fd, model):
                seen.append((role, model))
                return dict(approve=True, reason='OK', checks=[['true']])

        with patch('softwarefactory.pull_inbox.providers.adapter', return_value=Reviewer()) as adapter:
            self.drain()
            profile = adapter.call_args.args[0]
        self.assertEqual(('agy', 'max', 'gemini-4-neon-xhigh'), (profile['provider'], profile['effort'], profile['model']))
        self.assertEqual([('merge-reviewer', 'gemini-4-neon-xhigh')], seen)

    def test_candidate_pr_updates_its_request_only(self):
        self.factory.register('shop', self.repo, [['true']])
        first = self.factory.submit('shop', 'Un candidat', 'first')
        another = self.factory.submit('shop', 'Une autre demande', 'second')
        head = self.pulls[1]['head']['sha']
        self.store.record(first, 'pr_opened', self.pulls[1]['html_url'], state='pr_opened', candidate=head)
        self.store.record(another, 'verified', state='verified', candidate=head)
        self.queue(1)
        self.drain()
        self.assertEqual('merged', self.store.job(first)['state'])
        self.assertEqual('verified', self.store.job(another)['state'])

    def test_reopening_after_github_merged_recovers_without_second_mutation(self):
        self.queue(1)
        self.drain()
        with self.store.connection() as db:
            db.execute("UPDATE merge_queue SET state='working'")
        self.drain()
        self.assertEqual(1, len(self.merges))
        self.assertEqual('merged', merge_queue.entries(self.store, self.slug)[0]['state'])

    def test_lost_github_response_is_reconciled_and_next_merge_is_preserved(self):
        self.queue(1)
        self.queue(2)

        def lose_reply(repo, path, payload=None, **kwargs):
            result = self.api(repo, path, payload, **kwargs)
            if kwargs.get('method') == 'PUT' and '/pulls/1/' in path:
                raise FactoryError('réponse perdue')
            return result

        with patch('softwarefactory.pull_inbox.api', side_effect=lose_reply):
            self.drain()
        self.assertEqual([1, 2], [number for number, base in self.merges])
        self.assertEqual(['merged', 'merged'], [r['state'] for r in merge_queue.entries(self.store, self.slug)])

    def test_failed_agent_checks_leave_head_and_dev_intact(self):
        class Reviewer:
            def invoke(self, *args):
                return dict(approve=True, reason='Avis favorable', checks=[['false']])

        self.queue(2, 'agent')
        with patch('softwarefactory.pull_inbox.providers.adapter', return_value=Reviewer()):
            self.drain()
        self.assertEqual([], self.merges)
        self.assertEqual(self.base, git(self.repo, 'rev-parse', 'dev'))
        self.assertEqual('blocked', merge_queue.entries(self.store, self.slug)[0]['state'])

    def test_parallel_consumers_claim_each_merge_once(self):
        self.queue(1)
        self.queue(2)
        threads = [threading.Thread(target=self.drain) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
            self.assertFalse(thread.is_alive())
        self.assertEqual([1, 2], [n for n, base in self.merges])

    def test_pending_check_run_polls_until_success_and_merges(self):
        snapshots = iter(
            [
                [dict(name='sandbox', status='QUEUED')],
                [dict(name='sandbox', status='IN_PROGRESS')],
                [dict(name='sandbox', status='COMPLETED', conclusion='SUCCESS')],
            ]
        )
        self.checks = lambda: next(snapshots)
        sleeps = []
        self.queue(1)
        with (
            patch.object(pull_inbox, 'GITHUB_CHECK_POLL_TIMEOUT', 30.0),
            patch.object(pull_inbox, 'GITHUB_CHECK_POLL_INTERVAL', 2.0),
            patch('softwarefactory.pull_inbox.time.sleep', side_effect=sleeps.append),
        ):
            self.drain()
        self.assertEqual([1], [n for n, _ in self.merges])
        self.assertEqual(['merged'], [r['state'] for r in merge_queue.entries(self.store, self.slug)])
        self.assertEqual(2, len(sleeps))

    def test_pending_status_context_polls_until_success_and_merges(self):
        snapshots = iter(
            [
                [dict(context='ci/build', state='PENDING')],
                [dict(context='ci/build', state='SUCCESS')],
            ]
        )
        self.checks = lambda: next(snapshots)
        sleeps = []
        self.queue(1)
        with (
            patch.object(pull_inbox, 'GITHUB_CHECK_POLL_TIMEOUT', 30.0),
            patch.object(pull_inbox, 'GITHUB_CHECK_POLL_INTERVAL', 1.0),
            patch('softwarefactory.pull_inbox.time.sleep', side_effect=sleeps.append),
        ):
            self.drain()
        self.assertEqual([1], [n for n, _ in self.merges])
        self.assertEqual(['merged'], [r['state'] for r in merge_queue.entries(self.store, self.slug)])
        self.assertEqual(1, len(sleeps))

    def test_failing_check_run_blocks_immediately_without_sleeping(self):
        self.checks = [
            dict(name='lint', status='IN_PROGRESS'),
            dict(
                name='sandbox',
                status='COMPLETED',
                conclusion='FAILURE',
                detailsUrl='https://github.com/test/shop/runs/42',
            ),
        ]
        self.queue(1)
        with patch('softwarefactory.pull_inbox.time.sleep') as sleep:
            self.drain()
        sleep.assert_not_called()
        self.assertEqual([], self.merges)
        row, = merge_queue.entries(self.store, self.slug)
        self.assertEqual('blocked', row['state'])
        self.assertEqual(
            'Contrôle GitHub en échec · sandbox (FAILURE) · https://github.com/test/shop/runs/42',
            row['detail'],
        )

    def test_pending_check_run_times_out_with_pending_message(self):
        self.checks = [
            dict(
                name='sandbox',
                status='IN_PROGRESS',
                detailsUrl='https://github.com/test/shop/runs/99',
            )
        ]
        clock = [100.0]
        sleeps = []

        def fake_sleep(delay):
            sleeps.append(delay)
            clock[0] += delay

        self.queue(1)
        with (
            patch.object(pull_inbox, 'GITHUB_CHECK_POLL_TIMEOUT', 10.0),
            patch.object(pull_inbox, 'GITHUB_CHECK_POLL_INTERVAL', 4.0),
            patch('softwarefactory.pull_inbox.time.monotonic', side_effect=lambda: clock[0]),
            patch('softwarefactory.pull_inbox.time.sleep', side_effect=fake_sleep),
        ):
            self.drain()
        self.assertEqual([], self.merges)
        self.assertEqual([4.0, 4.0, 2.0], sleeps)
        row, = merge_queue.entries(self.store, self.slug)
        self.assertEqual('blocked', row['state'])
        self.assertEqual(
            'Contrôle GitHub toujours en attente · sandbox (IN_PROGRESS) · https://github.com/test/shop/runs/99',
            row['detail'],
        )

    def test_default_github_check_timeout_allows_ci_past_old_180s_limit(self):
        self.assertEqual(600.0, pull_inbox.GITHUB_CHECK_POLL_TIMEOUT)
        clock = [1000.0]
        sleeps = []

        def fake_sleep(delay):
            sleeps.append(delay)
            clock[0] += delay

        def dynamic_checks():
            if clock[0] - 1000.0 < 210.0:
                return [
                    dict(
                        name='backend',
                        status='IN_PROGRESS',
                        detailsUrl='https://github.com/test/shop/runs/210',
                    )
                ]
            return [dict(name='backend', status='COMPLETED', conclusion='SUCCESS')]

        self.checks = dynamic_checks
        self.queue(1)
        with (
            patch.dict(os.environ, {}, clear=False),
            patch('softwarefactory.pull_inbox.time.monotonic', side_effect=lambda: clock[0]),
            patch('softwarefactory.pull_inbox.time.sleep', side_effect=fake_sleep),
        ):
            os.environ.pop('SF_GITHUB_CHECK_TIMEOUT', None)
            self.drain()

        self.assertEqual([1], [n for n, _ in self.merges])
        self.assertEqual(['merged'], [r['state'] for r in merge_queue.entries(self.store, self.slug)])
        self.assertEqual([pull_inbox.GITHUB_CHECK_POLL_INTERVAL] * 42, sleeps)
        self.assertEqual(210.0, sum(sleeps))

    def test_github_check_timeout_env_override_and_fallback(self):
        with patch.dict(os.environ, {'SF_GITHUB_CHECK_TIMEOUT': '15'}):
            self.assertEqual(15.0, pull_inbox._github_check_poll_timeout())

        for invalid in ('', '   ', 'abc', '0', '-5', 'nan', 'inf', '-inf'):
            with self.subTest(invalid=invalid):
                with patch.dict(os.environ, {'SF_GITHUB_CHECK_TIMEOUT': invalid}):
                    self.assertEqual(pull_inbox.GITHUB_CHECK_POLL_TIMEOUT, pull_inbox._github_check_poll_timeout())

        self.checks = [
            dict(
                name='backend',
                status='IN_PROGRESS',
                detailsUrl='https://github.com/test/shop/runs/15',
            )
        ]
        clock = [500.0]
        sleeps = []

        def fake_sleep(delay):
            sleeps.append(delay)
            clock[0] += delay

        self.queue(1)
        with (
            patch.dict(os.environ, {'SF_GITHUB_CHECK_TIMEOUT': '15'}),
            patch('softwarefactory.pull_inbox.time.monotonic', side_effect=lambda: clock[0]),
            patch('softwarefactory.pull_inbox.time.sleep', side_effect=fake_sleep),
        ):
            self.drain()

        self.assertEqual([], self.merges)
        self.assertEqual([5.0, 5.0, 5.0], sleeps)
        row, = merge_queue.entries(self.store, self.slug)
        self.assertEqual('blocked', row['state'])
        self.assertEqual(
            'Contrôle GitHub toujours en attente · backend (IN_PROGRESS) · https://github.com/test/shop/runs/15',
            row['detail'],
        )

        clock[0] = 600.0
        sleeps.clear()
        self.queue(2)
        with (
            patch.dict(os.environ, {'SF_GITHUB_CHECK_TIMEOUT': 'nan'}),
            patch.object(pull_inbox, 'GITHUB_CHECK_POLL_TIMEOUT', 8.0),
            patch('softwarefactory.pull_inbox.time.monotonic', side_effect=lambda: clock[0]),
            patch('softwarefactory.pull_inbox.time.sleep', side_effect=fake_sleep),
        ):
            self.drain()

        self.assertEqual([], self.merges)
        self.assertEqual([5.0, 3.0], sleeps)
        rows = merge_queue.entries(self.store, self.slug)
        self.assertEqual(['blocked', 'blocked'], [r['state'] for r in rows])

    def test_verify_pr_for_merge_retries_transient_busy_claim_until_unlocked(self):
        from softwarefactory.storage import Busy

        self.factory.register('shop', self.repo, [['true']])
        job_id = self.factory.submit('shop', 'Busy lock retry', 'busy-retry')
        head = self.pulls[1]['head']['sha']
        plan = {'question': '', 'criteria': ['ok'], 'tasks': [], 'proofs': [], 'checks': [['true']]}
        self.store.record(
            job_id, 'verified', head, state='verified', candidate=head, plan=json.dumps(plan)
        )
        job = self.store.job(job_id)
        pr = copy.deepcopy(self.pulls[1])
        item = {'number': 1, 'head': head, 'slug': self.slug}

        # Hold the real job lock and release it after 2 transient Busy retries
        claim_cm = self.store.claim(job_id)
        claim_cm.__enter__()
        lock_released = [False]
        sleeps = []

        def fake_sleep(delay):
            sleeps.append(delay)
            if len(sleeps) == 2 and not lock_released[0]:
                claim_cm.__exit__(None, None, None)
                lock_released[0] = True

        try:
            with (
                patch('softwarefactory.pull_inbox.time.sleep', side_effect=fake_sleep),
                patch('softwarefactory.pull_inbox.verify_one', return_value={'state': 'passed', 'detail': ''}) as v_one,
            ):
                status, verified_pr = pull_inbox._verify_pr_for_merge(
                    self.store,
                    self.repo,
                    str(self.repo),
                    self.slug,
                    f'repos/{self.slug}/pulls/1',
                    item,
                    pr,
                    job,
                    None,
                    force=False,
                    expected_base=self.base,
                )
        finally:
            if not lock_released[0]:
                claim_cm.__exit__(None, None, None)

        self.assertEqual('ok', status)
        self.assertEqual(pr['html_url'], verified_pr['html_url'])
        self.assertEqual([0.5, 1.0], sleeps)
        self.assertEqual(1, v_one.call_count)

        # If lock remains held through all retries, Busy is eventually raised
        exhausted_sleeps = []
        with self.store.claim(job_id):
            with (
                patch('softwarefactory.pull_inbox.time.sleep', side_effect=exhausted_sleeps.append),
                self.assertRaises(Busy),
            ):
                pull_inbox._verify_pr_for_merge(
                    self.store,
                    self.repo,
                    str(self.repo),
                    self.slug,
                    f'repos/{self.slug}/pulls/1',
                    item,
                    pr,
                    job,
                    None,
                    force=False,
                    expected_base=self.base,
                )
        self.assertEqual(7, len(exhausted_sleeps))

    def test_merge_rejects_stale_job_pr_head_not_matching_verified_candidate(self):
        self.factory.register('shop', self.repo, [['true']])
        job_id = self.factory.submit('shop', 'Stale job_pr head', 'stale-head')
        stale_head = self.pulls[1]['head']['sha']
        new_candidate = self.pulls[2]['head']['sha']
        plan = {'question': '', 'criteria': ['ok'], 'tasks': [], 'proofs': [], 'checks': [['true']]}
        self.store.record(
            job_id,
            'verified',
            new_candidate,
            state='verified',
            candidate=new_candidate,
            plan=json.dumps(plan),
        )
        with self.store.connection() as db:
            db.execute(
                """INSERT INTO job_prs(job,branch,base_sha,base_ref,slug,head,state,url,error)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    job_id,
                    f'factory/{job_id}',
                    self.base,
                    'dev',
                    self.slug,
                    stale_head,
                    'opened',
                    self.pulls[1]['html_url'],
                    '',
                ),
            )

        self.queue(1)
        with patch('softwarefactory.pull_inbox.verify_one', side_effect=AssertionError('verify_one must not run')):
            self.drain()

        self.assertEqual([], self.merges)
        row, = merge_queue.entries(self.store, self.slug)
        self.assertEqual('blocked', row['state'])
        self.assertEqual(
            'La demande SoftwareFactory attend sa validation pour cette version.',
            row['detail'],
        )

    def test_merge_accepts_synthetic_job_pr_head_matching_verified_candidate_tree(self):
        self.factory.register('shop', self.repo, [['true']])
        job_id = self.factory.submit('shop', 'Synthetic job_pr head', 'synthetic-head')
        old_head = self.pulls[1]['head']['sha']
        new_candidate = self.pulls[2]['head']['sha']
        new_tree = git(self.repo, 'rev-parse', f'{new_candidate}^{{tree}}')
        synthetic_head = git(self.repo, 'commit-tree', new_tree, '-p', old_head, '-m', 'Mise à jour SoftwareFactory')
        self.assertNotEqual(new_candidate, synthetic_head)
        git(self.repo, 'update-ref', 'refs/pull/1/head', synthetic_head)
        self.pulls[1]['head']['sha'] = synthetic_head

        bare = self.store.directory(job_id) / 'objects.git'
        bare.parent.mkdir(parents=True, exist_ok=True)
        git(bare.parent, 'clone', '--bare', str(self.repo), str(bare))
        git(bare, 'fetch', '--no-tags', '--no-write-fetch-head', str(self.repo), synthetic_head)
        git(bare, 'update-ref', f'refs/sfactory/job_pr/{job_id}', synthetic_head)

        plan = {'question': '', 'criteria': ['ok'], 'tasks': [], 'proofs': [], 'checks': [['true']]}
        self.store.record(
            job_id,
            'verified',
            new_candidate,
            state='verified',
            candidate=new_candidate,
            plan=json.dumps(plan),
        )
        with self.store.connection() as db:
            db.execute(
                """INSERT INTO job_prs(job,branch,base_sha,base_ref,slug,head,candidate,state,url,error)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    job_id,
                    f'factory/{job_id}',
                    self.base,
                    'dev',
                    self.slug,
                    synthetic_head,
                    '',
                    'opened',
                    self.pulls[1]['html_url'],
                    '',
                ),
            )

        self.queue(1)
        with patch('softwarefactory.pull_inbox.verify_one', return_value={'state': 'passed', 'detail': ''}):
            self.drain()

        self.assertEqual([(1, self.base)], self.merges)
        row, = merge_queue.entries(self.store, self.slug)
        self.assertEqual('merged', row['state'])

    def test_conflict_resolution_walk_accepts_synthetic_ancestor_matching_candidate_tree(self):
        bare = self.repo.parent / 'walk-objects.git'
        git(self.repo.parent, 'clone', '--bare', str(self.repo), str(bare))
        old_head = self.pulls[1]['head']['sha']
        new_candidate = self.pulls[2]['head']['sha']
        new_tree = git(bare, 'rev-parse', f'{new_candidate}^{{tree}}')
        synthetic_head = git(bare, 'commit-tree', new_tree, '-p', old_head, '-m', 'Mise à jour SoftwareFactory')
        conflict_env = dict(
            os.environ,
            GIT_AUTHOR_NAME='SoftwareFactory',
            GIT_AUTHOR_EMAIL=pull_inbox.SF_CONFLICT_EMAIL,
            GIT_COMMITTER_NAME='SoftwareFactory',
            GIT_COMMITTER_EMAIL=pull_inbox.SF_CONFLICT_EMAIL,
        )
        resolved_head = git(
            bare,
            'commit-tree',
            new_tree,
            '-p',
            synthetic_head,
            '-p',
            self.base,
            '-m',
            f'Merge dev {pull_inbox.SF_CONFLICT_MARKER}',
            env=conflict_env,
        )
        self.assertTrue(
            pull_inbox._is_sf_conflict_resolution(bare, None, 1, new_candidate, resolved_head)
        )

    def test_agent_review_prompt_includes_already_checked_and_argv_guidance(self):
        self.factory.register('shop', self.repo)
        pr = copy.deepcopy(self.pulls[1])
        pr['base']['sha'] = self.base
        item = dict(number=1, slug=self.slug, project='shop', provider='claude', effort='medium', model='')
        already_checked = (
            ['node', '--test', 'sandbox/tests/mistral.test.mjs', 'sandbox/tests/voix-mistral.test.mjs'],
            ['node', '--test', 'sandbox/tests/media-client.test.mjs'],
        )

        prompts = []

        class RecordingReviewer:
            def __init__(self, checks):
                self.checks = checks

            def invoke(self, role, prompt, tree, out, deadline, fd, model):
                prompts.append(prompt)
                return dict(approve=True, reason='Revue OK', checks=self.checks, findings=[])

        lock_path = self.repo.parent / 'agent-review.lock'
        with lock_path.open('a') as lock:
            with (
                patch('softwarefactory.pull_inbox.providers.adapter', return_value=RecordingReviewer([])),
                patch('softwarefactory.pull_inbox.sandbox_check') as run_sandbox_check,
            ):
                reason = pull_inbox.agent_review(
                    self.store,
                    self.repo,
                    str(self.repo),
                    item,
                    pr,
                    lock.fileno(),
                    base_sha=self.base,
                    already_checked=already_checked,
                )
        self.assertEqual('Revue OK', reason)
        run_sandbox_check.assert_not_called()
        prompt_with_checked = prompts[-1]
        self.assertIn('Checks already executed and passed on this merge commit', prompt_with_checked)
        self.assertIn(json.dumps(already_checked[0]), prompt_with_checked)
        self.assertIn(json.dumps(already_checked[1]), prompt_with_checked)
        self.assertIn('executed directly as argv without a shell', prompt_with_checked)
        self.assertIn('node --test', prompt_with_checked)

        with lock_path.open('a') as lock:
            with (
                patch('softwarefactory.pull_inbox.providers.adapter', return_value=RecordingReviewer([['true']])),
                patch('softwarefactory.pull_inbox.sandbox_check') as run_sandbox_check,
            ):
                reason = pull_inbox.agent_review(
                    self.store,
                    self.repo,
                    str(self.repo),
                    item,
                    pr,
                    lock.fileno(),
                    base_sha=self.base,
                )
        self.assertEqual('Revue OK', reason)
        self.assertEqual(1, run_sandbox_check.call_count)
        self.assertEqual(['true'], run_sandbox_check.call_args.args[1])
        prompt_without_checked = prompts[-1]
        self.assertNotIn('Checks already executed and passed on this merge commit', prompt_without_checked)
        self.assertIn('executed directly as argv without a shell', prompt_without_checked)
        self.assertIn('node --test', prompt_without_checked)

    def test_agent_review_uses_merge_queue_dir_for_worktree_and_cleans_up(self):
        self.factory.register('shop', self.repo)
        pr = copy.deepcopy(self.pulls[1])
        pr['base']['sha'] = self.base
        item = dict(number=1, slug=self.slug, project='shop', provider='claude', effort='medium', model='')
        merge_root = merge_queue.directory(self.store, self.slug).resolve()
        self.assertFalse(merge_root.exists())
        lock_path = self.repo.parent / 'agent-review-worktree.lock'

        reviewer_trees = []
        check_calls = []

        class RecordingReviewer:
            def invoke(self_reviewer, role, prompt, tree, out, deadline, fd, model):
                self.assertEqual('merge-reviewer', role)
                self.assertTrue(tree.is_dir())
                self.assertTrue((tree / 'feature-1').is_file())
                self.assertTrue(tree.is_relative_to(merge_root))
                self.assertTrue(tree.is_relative_to(self.store.home))
                self.assertEqual(merge_root, tree.parent.parent)
                self.assertTrue(tree.parent.name.startswith('sfactory-merge-'))
                reviewer_trees.append(tree)
                return dict(approve=True, reason='Revue OK', checks=[['true']], findings=[])

        def fake_sandbox_check(checkout, command, log, deadline, lock_fd, repo=None):
            self.assertTrue(checkout.is_dir())
            self.assertTrue((checkout / 'feature-1').is_file())
            self.assertTrue(checkout.is_relative_to(merge_root))
            self.assertTrue(checkout.is_relative_to(self.store.home))
            check_calls.append((checkout, command))

        with lock_path.open('a') as lock:
            with (
                patch('softwarefactory.pull_inbox.providers.adapter', return_value=RecordingReviewer()),
                patch('softwarefactory.pull_inbox.sandbox_check', side_effect=fake_sandbox_check),
            ):
                reason = pull_inbox.agent_review(
                    self.store,
                    self.repo,
                    str(self.repo),
                    item,
                    pr,
                    lock.fileno(),
                    base_sha=self.base,
                )

        self.assertEqual('Revue OK', reason)
        self.assertEqual(1, len(reviewer_trees))
        self.assertEqual([(reviewer_trees[0], ['true'])], check_calls)
        self.assertFalse(reviewer_trees[0].exists())
        self.assertFalse(reviewer_trees[0].parent.exists())
        self.assertEqual([], list(merge_root.glob('sfactory-merge-*')))
        self.assertTrue((merge_root / 'pr-1').is_dir())

    def test_resolve_conflicts_uses_merge_queue_dir_for_worktree_and_cleans_up(self):
        remote = self.repo.parent / 'conflict-remote.git'
        work = self.repo.parent / 'conflict-work'
        git(self.repo.parent, 'init', '--bare', remote)
        work.mkdir()
        git(work, 'init', '-b', 'dev')
        git(work, 'config', 'user.name', 'Test')
        git(work, 'config', 'user.email', 'test@example.invalid')
        (work / 'notes.txt').write_text('header\nbase\n')
        git(work, 'add', 'notes.txt')
        git(work, 'commit', '-m', 'base')
        base_sha = git(work, 'rev-parse', 'HEAD')
        git(work, 'remote', 'add', 'origin', str(remote))
        git(work, 'push', '-u', 'origin', 'dev')

        git(work, 'switch', '-c', 'feat/conflict-1', base_sha)
        (work / 'notes.txt').write_text('header\nfrom-pr\n')
        git(work, 'add', 'notes.txt')
        git(work, 'commit', '-m', 'pr change')
        pr_head = git(work, 'rev-parse', 'HEAD')
        git(work, 'push', 'origin', 'feat/conflict-1')

        git(work, 'switch', 'dev')
        (work / 'notes.txt').write_text('header\nfrom-dev\n')
        git(work, 'add', 'notes.txt')
        git(work, 'commit', '-m', 'dev change')
        dev_head = git(work, 'rev-parse', 'HEAD')
        git(work, 'push', 'origin', 'dev')

        self.factory.register('conflict-shop', work, [['true']])
        pr_number = 10
        pr = dict(
            number=pr_number,
            title='Conflict PR',
            state='open',
            draft=False,
            merged=False,
            mergeable=False,
            html_url=f'https://github.com/{self.slug}/pull/{pr_number}',
            head=dict(ref='feat/conflict-1', sha=pr_head, repo=dict(full_name=self.slug)),
            base=dict(ref='dev', sha=dev_head, repo=dict(full_name=self.slug)),
        )
        item = dict(
            number=pr_number,
            slug=self.slug,
            project='conflict-shop',
            head=pr_head,
            provider='claude',
            effort='medium',
            model='',
        )
        merge_root = merge_queue.directory(self.store, self.slug).resolve()
        merge_root.mkdir(parents=True, exist_ok=True)
        lock_path = merge_root / 'lock'
        lock_path.write_text('')
        existing_pr_dir = merge_root / 'pr-99'
        existing_pr_dir.mkdir()

        resolver_trees = []
        check_calls = []

        class RecordingResolver:
            def invoke(self_resolver, role, prompt, tree, out, deadline, fd, model):
                self.assertEqual('merge-resolver', role)
                self.assertTrue(tree.is_dir())
                self.assertTrue(tree.is_relative_to(merge_root))
                self.assertTrue(tree.is_relative_to(self.store.home))
                self.assertEqual(merge_root, tree.parent.parent)
                self.assertTrue(tree.parent.name.startswith('sfactory-conflict-'))
                self.assertIn('<<<<<<<', (tree / 'notes.txt').read_text())
                (tree / 'notes.txt').write_text('header\nfrom-dev\nfrom-pr\n')
                resolver_trees.append(tree)
                return dict(resolved=True, summary='Conflit résolu')

        def fake_sandbox_check(checkout, command, log, deadline, lock_fd, repo=None):
            self.assertTrue(checkout.is_dir())
            self.assertTrue(checkout.is_relative_to(merge_root))
            self.assertTrue(checkout.is_relative_to(self.store.home))
            check_calls.append((checkout, command))

        def fake_api(repo, path, payload=None, *, method=None, pages=False):
            self.assertEqual(f'repos/{self.slug}/pulls/{pr_number}', path)
            updated = copy.deepcopy(pr)
            updated['head']['sha'] = git(remote, 'rev-parse', 'refs/heads/feat/conflict-1')
            updated['mergeable'] = True
            return updated

        with lock_path.open('a') as lock:
            with (
                patch('softwarefactory.pull_inbox.providers.adapter', return_value=RecordingResolver()),
                patch('softwarefactory.pull_inbox.sandbox_check', side_effect=fake_sandbox_check),
                patch('softwarefactory.pull_inbox.api', side_effect=fake_api),
            ):
                refreshed, new_head, summary = pull_inbox.resolve_conflicts(
                    self.store,
                    work,
                    str(remote),
                    item,
                    pr,
                    lock.fileno(),
                    base_sha=dev_head,
                )

        self.assertEqual('Conflit résolu', summary)
        self.assertEqual(git(remote, 'rev-parse', 'refs/heads/feat/conflict-1'), new_head)
        self.assertEqual(new_head, refreshed['head']['sha'])
        self.assertEqual(1, len(resolver_trees))
        self.assertEqual([(resolver_trees[0], ['true'])], check_calls)
        self.assertFalse(resolver_trees[0].exists())
        self.assertFalse(resolver_trees[0].parent.exists())
        self.assertEqual([], list(merge_root.glob('sfactory-conflict-*')))
        self.assertTrue(lock_path.exists())
        self.assertTrue(existing_pr_dir.is_dir())
        self.assertTrue((merge_root / f'pr-{pr_number}').is_dir())

    def test_drain_max_items_and_has_pending_ignore_paused_prs(self):
        from softwarefactory import pause

        self.factory.register('shop', self.repo, [['true']])
        job_2 = self.factory.submit('shop', 'PR 2 job', 'pr-2-job')
        self.store.record(
            job_2,
            'pr_opened',
            self.pulls[2]['html_url'],
            state='pr_opened',
            candidate=self.pulls[2]['head']['sha'],
        )
        self.assertFalse(merge_queue.has_pending(self.store, self.slug))
        self.queue(1)
        self.queue(2)
        self.queue(3)
        self.assertTrue(merge_queue.has_pending(self.store, 'TEST/SHOP'))

        # max_items <= 0 exits immediately without touching the queue or invoking merge.
        called = []
        self.assertEqual(0, merge_queue.drain(self.store, self.slug, lambda row, fd: called.append(row['number']), max_items=0))
        self.assertEqual(0, merge_queue.drain(self.store, self.slug, lambda row, fd: called.append(row['number']), max_items=-2))
        self.assertEqual([], called)
        self.assertEqual(['queued', 'queued', 'queued'], [r['state'] for r in merge_queue.entries(self.store, self.slug)])

        # max_items=1 processes only PR #1 and leaves PR #2 and #3 queued.
        processed = merge_queue.drain(
            self.store,
            self.slug,
            lambda item, fd: pull_inbox.merge(self.store, self.repo, item, fd),
            max_items=1,
        )
        self.assertEqual(1, processed)
        self.assertEqual([1], [n for n, _ in self.merges])
        self.assertEqual(['merged', 'queued', 'queued'], [r['state'] for r in merge_queue.entries(self.store, self.slug)])
        self.assertTrue(merge_queue.has_pending(self.store, self.slug))

        # Blocked item still counts as processed so a single worker exits after 1 PR.
        pause.pause_job(self.factory, job_2, stop=False, sync_kanban=False, pr_numbers=[2])
        self.pulls[3]['mergeable'] = False
        processed_blocked = merge_queue.drain(
            self.store,
            self.slug,
            lambda item, fd: pull_inbox.merge(self.store, self.repo, item, fd),
            max_items=1,
        )
        self.assertEqual(1, processed_blocked)
        self.assertEqual(['merged', 'queued', 'blocked'], [r['state'] for r in merge_queue.entries(self.store, self.slug)])

        # Only paused PR #2 remains -> has_pending is False and drain returns 0.
        self.assertFalse(merge_queue.has_pending(self.store, self.slug))
        self.assertEqual(0, merge_queue.drain(self.store, self.slug, lambda row, fd: 'ok', max_items=1))

        # Unpausing PR #2 restores has_pending and lets drain finish the queue.
        pause.unpause_job(self.factory, job_2, dispatch=False, sync_kanban=False)
        self.assertTrue(merge_queue.has_pending(self.store, self.slug))
        self.assertEqual(
            1,
            merge_queue.drain(
                self.store,
                self.slug,
                lambda item, fd: pull_inbox.merge(self.store, self.repo, item, fd),
            ),
        )
        self.assertFalse(merge_queue.has_pending(self.store, self.slug))
        self.assertEqual(['merged', 'merged', 'blocked'], [r['state'] for r in merge_queue.entries(self.store, self.slug)])

    def test_desk_tasks_merge_recycles_after_each_pr_and_guards_relaunch(self):
        import fcntl
        from softwarefactory import desk_tasks, pause

        self.factory.register('shop', self.repo, [['true']])
        self.queue(1)
        self.queue(2)
        self.queue(3)

        # 1. Standalone mode (dispatch_next returns None): processes 1 PR and relaunches fresh merge worker.
        with (
            patch('softwarefactory.kanban.dispatch_next', return_value=None) as dispatch_mock,
            patch('softwarefactory.desk_tasks.launch') as launch_mock,
        ):
            desk_tasks.main(str(self.store.home), 'merge', str(self.repo), self.slug)
        dispatch_mock.assert_called_once()
        self.assertEqual([1], [n for n, _ in self.merges])
        self.assertEqual(['merged', 'queued', 'queued'], [r['state'] for r in merge_queue.entries(self.store, self.slug)])
        launch_mock.assert_called_once()
        self.assertEqual(('merge', str(self.repo), self.slug), launch_mock.call_args.args[1:])

        # 2. When dispatch_next already launched slug (case-insensitive), do not double-launch.
        with (
            patch('softwarefactory.kanban.dispatch_next', return_value={'merges_launched': ['Test/Shop']}),
            patch('softwarefactory.desk_tasks.launch') as launch_mock,
        ):
            desk_tasks.main(str(self.store.home), 'merge', str(self.repo), self.slug)
        self.assertEqual([1, 2], [n for n, _ in self.merges])
        self.assertEqual(['merged', 'merged', 'queued'], [r['state'] for r in merge_queue.entries(self.store, self.slug)])
        launch_mock.assert_not_called()

        # 3. Last PR in queue -> queue becomes empty -> do not relaunch.
        with (
            patch('softwarefactory.kanban.dispatch_next', return_value={'merges_launched': []}),
            patch('softwarefactory.desk_tasks.launch') as launch_mock,
        ):
            desk_tasks.main(str(self.store.home), 'merge', str(self.repo), self.slug)
        self.assertEqual([1, 2, 3], [n for n, _ in self.merges])
        self.assertEqual(['merged', 'merged', 'merged'], [r['state'] for r in merge_queue.entries(self.store, self.slug)])
        launch_mock.assert_not_called()

        # 4. Remaining PR paused -> do not relaunch.
        with self.store.connection() as db:
            db.execute("UPDATE merge_queue SET state='queued', detail='' WHERE number IN (1, 2)")
        job_2 = self.factory.submit('shop', 'Paused PR 2', 'paused-pr-2')
        self.store.record(
            job_2,
            'pr_opened',
            self.pulls[2]['html_url'],
            state='pr_opened',
            candidate=self.pulls[2]['head']['sha'],
        )
        pause.pause_job(self.factory, job_2, stop=False, sync_kanban=False, pr_numbers=[2])
        with (
            patch('softwarefactory.pull_inbox.merge', return_value='ok') as merge_mock,
            patch('softwarefactory.kanban.dispatch_next', return_value=None),
            patch('softwarefactory.desk_tasks.launch') as launch_mock,
        ):
            desk_tasks.main(str(self.store.home), 'merge', str(self.repo), self.slug)
        self.assertEqual([1], [call.args[2]['number'] for call in merge_mock.call_args_list])
        launch_mock.assert_not_called()

        # 5. Another worker already holds merge-runs/<hash>/lock during finally -> do not relaunch.
        pause.unpause_job(self.factory, job_2, dispatch=False, sync_kanban=False)
        with self.store.connection() as db:
            db.execute("UPDATE merge_queue SET state='queued', detail='' WHERE number IN (1, 2)")
        held_lock = (merge_queue.directory(self.store, self.slug) / 'lock').open('a')
        self.addCleanup(held_lock.close)

        def acquire_during_dispatch(_factory):
            fcntl.flock(held_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return None

        try:
            with (
                patch('softwarefactory.pull_inbox.merge', return_value='ok'),
                patch('softwarefactory.kanban.dispatch_next', side_effect=acquire_during_dispatch),
                patch('softwarefactory.desk_tasks.launch') as launch_mock,
            ):
                desk_tasks.main(str(self.store.home), 'merge', str(self.repo), self.slug)
        finally:
            fcntl.flock(held_lock, fcntl.LOCK_UN)
        launch_mock.assert_not_called()

        # 6. KeyboardInterrupt -> neither dispatch_next nor launch is invoked.
        with self.store.connection() as db:
            db.execute("UPDATE merge_queue SET state='queued', detail='' WHERE number IN (1, 2)")
        with (
            patch('softwarefactory.pull_inbox.merge', side_effect=KeyboardInterrupt()),
            patch('softwarefactory.kanban.dispatch_next') as dispatch_mock,
            patch('softwarefactory.desk_tasks.launch') as launch_mock,
        ):
            desk_tasks.main(str(self.store.home), 'merge', str(self.repo), self.slug)
        dispatch_mock.assert_not_called()
        launch_mock.assert_not_called()

        # 7. Empty/no-op drain (processed == 0) does not relaunch even if a PR appears during dispatch_next.
        with self.store.connection() as db:
            db.execute("UPDATE merge_queue SET state='merged', detail='done'")

        def requeue_during_dispatch(_factory):
            with self.store.connection() as db:
                db.execute("UPDATE merge_queue SET state='queued', detail='' WHERE number=2")
            return None

        with (
            patch('softwarefactory.kanban.dispatch_next', side_effect=requeue_during_dispatch),
            patch('softwarefactory.desk_tasks.launch') as launch_mock,
        ):
            desk_tasks.main(str(self.store.home), 'merge', str(self.repo), self.slug)
        launch_mock.assert_not_called()
