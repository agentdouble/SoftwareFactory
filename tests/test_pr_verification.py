import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory, FactoryError
from softwarefactory.pr_verification import merge_revision, verify_one, verify_pull_requests
from softwarefactory.process import git


class MergeProofTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'dev')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        (self.repo / 'mode').write_text('normal')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')
        self.factory = Factory(root / 'state')
        self.factory.register('app', self.repo)
        self.key = self.factory.submit('app', 'Mode compact', 'test')
        self.store = self.factory.store
        self.base = self.store.job(self.key)['base']
        git(self.repo, 'switch', '-c', 'fix')
        (self.repo / 'mode').write_text('compact')
        git(self.repo, 'commit', '-am', 'fix')
        self.head = git(self.repo, 'rev-parse', 'HEAD')
        self.merge = git(self.repo, 'commit-tree', 'HEAD^{tree}', '-p', self.base, '-p', self.head, '-m', 'integration')
        git(self.repo, 'update-ref', 'refs/pull/9/merge', self.merge)
        self.bare = self.store.directory(self.key) / 'objects.git'
        git(root, 'clone', '--bare', self.repo, self.bare)
        proof = dict(id='compact', expected='compact', criterion='Mode compact', owner='mode', baseline='normal',
                     command=['python3', '-c', "from pathlib import Path; print('SFACTORY_OBSERVED', Path('mode').read_text())"])
        plan = dict(tasks=[dict(id='mode', depends_on=[])], proofs=[proof], checks=[['true']])
        self.store.record(self.key, 'pr_opened', 'https://github.com/test/app/pull/9', state='pr_opened',
                          candidate=self.head, plan=json.dumps(plan))
        self.enterContext(patch('softwarefactory.pr_verification.origin', return_value=(str(self.repo), 'test/app')))
        self.info = dict(state='OPEN', baseRefName='dev', baseRefOid=self.base, headRefOid=self.head,
                         isCrossRepository=False)
        self.view = self.enterContext(patch('softwarefactory.pr_verification.gh', return_value=json.dumps(self.info)))
        self.comments = []
        self.statuses = []
        self.enterContext(patch('softwarefactory.github_evidence.api', side_effect=self.api))

    def api(self, repo, path, payload=None, pages=False):
        if path == 'user':
            return {'login': 'runner'}
        if pages:
            return [self.comments]
        if '/statuses/' in path:
            self.assertTrue(path.endswith(self.merge))
            self.statuses.append(payload)
            return {}
        self.assertTrue(path.endswith('/issues/9/comments'))
        comment = dict(user={'login': 'runner'}, body=payload['body'], html_url='https://github.com/test/app/pull/9#issuecomment-7')
        self.comments.append(comment)
        return comment

    def verify(self, force=False):
        with self.store.claim(self.key) as fd:
            result, = verify_pull_requests(self.store, self.store.job(self.key), fd, force=force)
        return result

    def test_publish_and_replay_proof_for_actual_merge(self):
        result = self.verify()
        self.assertEqual('passed', result['state'], result)
        self.assertEqual(self.merge, result['revision']['merge'])
        self.assertEqual(['pending', 'success'], [s['state'] for s in self.statuses])
        self.assertEqual(result['report'], self.statuses[-1]['target_url'])
        self.assertIn('Mode compact', self.comments[0]['body'])
        self.assertEqual(result, self.verify())
        self.assertEqual(2, len(self.statuses))
        self.assertEqual('passed', self.verify(force=True)['state'])
        self.assertEqual(1, len(self.comments))

    def test_task_pr_replays_project_journeys_on_its_merge_commit(self):
        job = self.store.job(self.key)
        regression = dict(job['plan']['proofs'][0], id='journey-established', owner='', expected='normal',
                          criterion='Le mode historique reste normal', test_files=[], pins={})
        job['plan']['regressions'] = [regression]
        self.store.record(self.key, 'planned', plan=json.dumps(job['plan']), state='verified')
        with self.store.connection() as db:
            db.execute("""INSERT INTO task_outputs(job,task,wave,source,head,base_ref,state,url)
                          VALUES (?,?,?,?,?,?,'opened',?)""", (self.key, 'mode', self.base, self.head, self.head,
                                                               'dev', 'https://github.com/test/app/pull/9'))
        result = self.verify()
        self.assertEqual(('failed', 'mode'), (result['state'], result['task']))
        self.assertEqual(['pending', 'failure'], [s['state'] for s in self.statuses])
        self.assertIn('Mode compact · `compact` · passed', self.comments[0]['body'])
        self.assertIn('Le mode historique reste normal · `journey-established` · failed', self.comments[0]['body'])
        row, = [p for p in self.factory.status(self.key)['proofs'] if p['stage'] == 'merge-regression']
        self.assertEqual((self.merge, 'compact'), (row['sha'], row['observed']))

    def test_design_question_on_merge_is_reported_without_publishing_success(self):
        profile = self.store.job(self.key)['profile']
        profile['design'] = dict(views=[dict(id='screen', path='/', ready='main')])
        self.store.record(self.key, 'test_config', profile=json.dumps(profile))
        report = dict(state='question', sha=self.merge, stage='merge', folder='/tmp/design-test',
                      errors=[], questions=[dict(label='Titre', reason='Décider')], pages=[])
        with patch('softwarefactory.pr_verification.design_gate.inspect', return_value=report) as inspect:
            result = self.verify()
        self.assertEqual(self.merge, inspect.call_args.args[3])
        self.assertEqual('inconclusive', result['state'])
        self.assertEqual(['pending', 'error'], [s['state'] for s in self.statuses])
        self.assertIn('Design sur mobile et ordinateur', self.comments[0]['body'])

    def test_stale_base_or_replaced_head_never_receives_success(self):
        calls = [0]

        def advance_dev_on_second_view(*args):
            calls[0] += 1
            if calls[0] == 2:
                git(self.repo, 'update-ref', 'refs/heads/dev', self.head)
                return json.dumps(dict(self.info, baseRefOid=self.head))
            return json.dumps(self.info)

        self.view.side_effect = advance_dev_on_second_view
        result = self.verify()
        self.assertEqual('inconclusive', result['state'])
        self.assertEqual(['pending'], [s['state'] for s in self.statuses])
        self.assertEqual([], self.comments)
        self.view.side_effect = None
        self.view.return_value = json.dumps(dict(self.info, headRefOid=self.base))
        self.assertEqual('inconclusive', self.verify()['state'])
        self.assertEqual(1, len(self.statuses))

    def test_existing_report_survives_status_publication_failure(self):
        def once(repo, path, payload=None, pages=False):
            if payload and payload.get('state') == 'success':
                raise FactoryError('statut indisponible')
            return self.api(repo, path, payload, pages)
        with patch('softwarefactory.github_evidence.api', side_effect=once):
            self.assertEqual('inconclusive', self.verify()['state'])
        self.assertEqual('passed', self.verify()['state'])
        self.assertEqual(1, len(self.comments))

    def test_multi_pr_defers_global_end_to_end_proof_until_final_sibling_pr(self):
        # Create two independent task branches: backend (PR #10) and frontend (PR #11)
        git(self.repo, 'switch', 'dev')
        git(self.repo, 'switch', '-c', 'task-backend')
        (self.repo / 'backend.txt').write_text('api-ok')
        git(self.repo, 'add', 'backend.txt')
        git(self.repo, 'commit', '-m', 'backend')
        backend_head = git(self.repo, 'rev-parse', 'HEAD')
        backend_merge = git(self.repo, 'commit-tree', 'HEAD^{tree}', '-p', self.base, '-p', backend_head, '-m', 'merge-10')
        git(self.repo, 'update-ref', 'refs/pull/10/merge', backend_merge)

        git(self.repo, 'switch', 'dev')
        git(self.repo, 'switch', '-c', 'task-frontend')
        (self.repo / 'frontend.txt').write_text('ui-ok')
        git(self.repo, 'add', 'frontend.txt')
        git(self.repo, 'commit', '-m', 'frontend')
        frontend_head = git(self.repo, 'rev-parse', 'HEAD')
        frontend_merge_alone = git(self.repo, 'commit-tree', 'HEAD^{tree}', '-p', self.base, '-p', frontend_head, '-m', 'merge-11-alone')
        git(self.repo, 'update-ref', 'refs/pull/11/merge', frontend_merge_alone)

        # Fetch new commits into job's bare repo
        git(self.bare, 'fetch', '--no-tags', str(self.repo), backend_head, frontend_head)

        job_id = self.factory.submit('app', 'Feature full-stack', 'multi-pr')
        bare = self.store.directory(job_id) / 'objects.git'
        git(self.repo.parent, 'clone', '--bare', self.repo, bare)

        backend_proof = dict(
            id='backend-only', expected='api-ok', criterion='Backend ok', owner='backend', baseline='missing',
            command=['python3', '-c', "from pathlib import Path; print('SFACTORY_OBSERVED', Path('backend.txt').read_text() if Path('backend.txt').exists() else 'missing')"],
        )
        frontend_proof = dict(
            id='frontend-only', expected='ui-ok', criterion='Frontend ok', owner='frontend', baseline='missing',
            command=['python3', '-c', "from pathlib import Path; print('SFACTORY_OBSERVED', Path('frontend.txt').read_text() if Path('frontend.txt').exists() else 'missing')"],
        )
        e2e_proof = dict(
            id='e2e-full', expected='api-ok+ui-ok', criterion='Full stack E2E', owner='', baseline='missing',
            command=['python3', '-c', "from pathlib import Path; b=Path('backend.txt'); f=Path('frontend.txt'); print('SFACTORY_OBSERVED', (b.read_text()+'+'+f.read_text()) if (b.exists() and f.exists()) else 'missing')"],
        )
        plan = dict(
            tasks=[dict(id='backend', depends_on=[]), dict(id='frontend', depends_on=[])],
            proofs=[backend_proof, frontend_proof, e2e_proof],
            checks=[['true']],
        )
        self.store.record(job_id, 'verified', state='verified', candidate=frontend_head, plan=json.dumps(plan))
        url10 = 'https://github.com/test/app/pull/10'
        url11 = 'https://github.com/test/app/pull/11'
        with self.store.connection() as db:
            db.execute(
                """INSERT INTO task_outputs(job,task,wave,source,head,base_ref,state,url)
                   VALUES (?,?,?,?,?,?,'opened',?)""",
                (job_id, 'backend', self.base, backend_head, backend_head, 'dev', url10),
            )
            db.execute(
                """INSERT INTO task_outputs(job,task,wave,source,head,base_ref,state,url)
                   VALUES (?,?,?,?,?,?,'opened',?)""",
                (job_id, 'frontend', self.base, frontend_head, frontend_head, 'dev', url11),
            )

        infos = {
            '10': dict(state='OPEN', baseRefName='dev', baseRefOid=self.base, headRefOid=backend_head, isCrossRepository=False),
            '11': dict(state='OPEN', baseRefName='dev', baseRefOid=self.base, headRefOid=frontend_head, isCrossRepository=False),
        }
        comments = []

        def fake_api(repo, path, payload=None, pages=False):
            if path == 'user':
                return {'login': 'runner'}
            if pages:
                return [comments]
            if '/statuses/' in path:
                return {}
            comment = dict(user={'login': 'runner'}, body=payload['body'], html_url=f'https://github.com/test/app/{path}#c')
            comments.append(comment)
            return comment

        def fake_gh(repo, action, number, *args):
            return json.dumps(infos[str(number)])

        with patch('softwarefactory.pr_verification.gh', side_effect=fake_gh), \
                patch('softwarefactory.github_evidence.api', side_effect=fake_api):
            # Step 1: Neither PR is merged yet -> PR #10 runs ONLY backend proof (no E2E deadlock!)
            with self.store.claim(job_id) as fd:
                res10, = verify_pull_requests(self.store, self.store.job(job_id), fd, task='backend')
            self.assertEqual('passed', res10['state'], res10)
            self.assertEqual(['backend-only'], res10['proof_ids'])

            # Step 2: Merge PR #10 onto dev, update PR #11 merge commit to combine dev(backend) + frontend
            git(self.repo, 'update-ref', 'refs/heads/dev', backend_merge)
            combined_tree = git(self.repo, 'merge-tree', '--write-tree', backend_merge, frontend_head)
            combined_merge = git(self.repo, 'commit-tree', combined_tree, '-p', backend_merge, '-p', frontend_head, '-m', 'merge-11-combined')
            git(self.repo, 'update-ref', 'refs/pull/11/merge', combined_merge)
            infos['11']['baseRefOid'] = backend_merge
            self.store.record(job_id, 'task_pr_merged', url10)

            # Step 3: PR #11 is now the final sibling PR -> runs frontend proof AND global E2E proof!
            with self.store.claim(job_id) as fd:
                res11, = verify_pull_requests(self.store, self.store.job(job_id), fd, task='frontend')
            self.assertEqual('passed', res11['state'], res11)
            self.assertEqual(['frontend-only', 'e2e-full'], res11['proof_ids'])

    def test_multi_pr_with_only_global_proofs_does_not_fallback_on_intermediate_pr(self):
        from softwarefactory.pr_verification import applicable_checks, applicable_proofs

        job = {
            'profile': {'checks': []},
            'plan': {
                'tasks': [{'id': 'a', 'depends_on': []}, {'id': 'b', 'depends_on': []}],
                'proofs': [{'id': 'e2e', 'owner': '', 'criterion': 'All'}],
                'checks': [['npm', '--prefix', 'frontend', 'test']],
            },
        }
        self.assertEqual([], applicable_proofs(job, 'a', include_global=False))
        self.assertEqual(['e2e'], [p['id'] for p in applicable_proofs(job, 'b', include_global=True)])
        self.assertEqual([], applicable_checks(job, include_global=False))
        self.assertEqual([['npm', '--prefix', 'frontend', 'test']], applicable_checks(job, include_global=True))

        job_with_profile_checks = dict(job, profile={'checks': [['go', 'test', './...']]})
        self.assertEqual([['go', 'test', './...']], applicable_checks(job_with_profile_checks, include_global=False))
        self.assertEqual([['go', 'test', './...']], applicable_checks(job_with_profile_checks, include_global=True))

    def test_multi_pr_defers_plan_checks_on_intermediate_pr_and_runs_profile_or_final_checks(self):
        # Two sibling PRs: backend (PR #12) adds backend.txt, frontend (PR #13) adds frontend_check.py.
        # plan['checks'] references frontend_check.py, which only exists once PR #13 is present.
        git(self.repo, 'switch', 'dev')
        git(self.repo, 'switch', '-c', 'task-backend-checks')
        (self.repo / 'backend.txt').write_text('api-ok')
        git(self.repo, 'add', 'backend.txt')
        git(self.repo, 'commit', '-m', 'backend')
        backend_head = git(self.repo, 'rev-parse', 'HEAD')
        backend_merge = git(self.repo, 'commit-tree', 'HEAD^{tree}', '-p', self.base, '-p', backend_head, '-m', 'merge-12')
        git(self.repo, 'update-ref', 'refs/pull/12/merge', backend_merge)

        git(self.repo, 'switch', 'dev')
        git(self.repo, 'switch', '-c', 'task-frontend-checks')
        (self.repo / 'frontend_check.py').write_text("from pathlib import Path\nassert Path('backend.txt').read_text() == 'api-ok'\n")
        git(self.repo, 'add', 'frontend_check.py')
        git(self.repo, 'commit', '-m', 'frontend')
        frontend_head = git(self.repo, 'rev-parse', 'HEAD')
        frontend_merge_alone = git(self.repo, 'commit-tree', 'HEAD^{tree}', '-p', self.base, '-p', frontend_head, '-m', 'merge-13-alone')
        git(self.repo, 'update-ref', 'refs/pull/13/merge', frontend_merge_alone)

        job_id = self.factory.submit('app', 'Feature avec plan.checks', 'multi-pr-checks')
        bare = self.store.directory(job_id) / 'objects.git'
        git(self.repo.parent, 'clone', '--bare', self.repo, bare)

        backend_proof = dict(
            id='backend-only', expected='api-ok', criterion='Backend ok', owner='backend', baseline='missing',
            command=['python3', '-c', "from pathlib import Path; print('SFACTORY_OBSERVED', Path('backend.txt').read_text() if Path('backend.txt').exists() else 'missing')"],
        )
        frontend_proof = dict(
            id='frontend-only', expected='present', criterion='Frontend ok', owner='frontend', baseline='missing',
            command=['python3', '-c', "from pathlib import Path; print('SFACTORY_OBSERVED', 'present' if Path('frontend_check.py').exists() else 'missing')"],
        )
        plan = dict(
            tasks=[dict(id='backend', depends_on=[]), dict(id='frontend', depends_on=[])],
            proofs=[backend_proof, frontend_proof],
            checks=[['python3', 'frontend_check.py']],
        )
        self.store.record(job_id, 'verified', state='verified', candidate=frontend_head, plan=json.dumps(plan))
        url12 = 'https://github.com/test/app/pull/12'
        url13 = 'https://github.com/test/app/pull/13'
        with self.store.connection() as db:
            db.execute(
                """INSERT INTO task_outputs(job,task,wave,source,head,base_ref,state,url)
                   VALUES (?,?,?,?,?,?,'opened',?)""",
                (job_id, 'backend', self.base, backend_head, backend_head, 'dev', url12),
            )
            db.execute(
                """INSERT INTO task_outputs(job,task,wave,source,head,base_ref,state,url)
                   VALUES (?,?,?,?,?,?,'opened',?)""",
                (job_id, 'frontend', self.base, frontend_head, frontend_head, 'dev', url13),
            )

        infos = {
            '12': dict(state='OPEN', baseRefName='dev', baseRefOid=self.base, headRefOid=backend_head, isCrossRepository=False),
            '13': dict(state='OPEN', baseRefName='dev', baseRefOid=self.base, headRefOid=frontend_head, isCrossRepository=False),
        }
        comments = []

        def fake_api(repo, path, payload=None, pages=False):
            if path == 'user':
                return {'login': 'runner'}
            if pages:
                return [comments]
            if '/statuses/' in path:
                return {}
            comment = dict(user={'login': 'runner'}, body=payload['body'], html_url=f'https://github.com/test/app/{path}#c{len(comments)}')
            comments.append(comment)
            return comment

        def fake_gh(repo, action, number, *args):
            return json.dumps(infos[str(number)])

        with patch('softwarefactory.pr_verification.gh', side_effect=fake_gh), \
                patch('softwarefactory.github_evidence.api', side_effect=fake_api):
            # Step 1: Intermediate PR #12 with empty profile['checks'] defers plan['checks']
            with self.store.claim(job_id) as fd:
                res12, = verify_pull_requests(self.store, self.store.job(job_id), fd, task='backend')
            self.assertEqual('passed', res12['state'], res12)
            self.assertFalse(res12['include_global'])
            self.assertIn('différés (PR sœurs non fusionnées)', comments[-1]['body'])
            self.assertEqual([], [e for e in self.store.events(job_id) if e['kind'] == 'check_started'])
            self.assertFalse((Path(res12['artifacts']) / 'integration').exists())

            # Step 2: Intermediate PR #12 STILL executes profile['checks'] when configured
            profile = self.store.job(job_id)['profile']
            profile['checks'] = [['python3', '-c', "from pathlib import Path; assert Path('mode').read_text() == 'normal'"]]
            self.store.record(job_id, 'test_profile_checks', profile=json.dumps(profile))
            with self.store.claim(job_id) as fd:
                res12_profile, = verify_pull_requests(self.store, self.store.job(job_id), fd, force=True, task='backend')
            self.assertEqual('passed', res12_profile['state'], res12_profile)
            self.assertFalse(res12_profile['include_global'])
            self.assertIn('Contrôles d’intégration · réussis.', comments[-1]['body'])
            check_started_12 = [json.loads(e['detail'])[0] for e in self.store.events(job_id) if e['kind'] == 'check_started']
            self.assertEqual([backend_merge], check_started_12)

            # Clear profile['checks'] again so final PR #13 exercises plan['checks']
            profile['checks'] = []
            self.store.record(job_id, 'test_clear_profile_checks', profile=json.dumps(profile))

            # Step 3: Merge PR #12 onto dev, update PR #13 merge commit to combine backend + frontend
            git(self.repo, 'update-ref', 'refs/heads/dev', backend_merge)
            combined_tree = git(self.repo, 'merge-tree', '--write-tree', backend_merge, frontend_head)
            combined_merge = git(self.repo, 'commit-tree', combined_tree, '-p', backend_merge, '-p', frontend_head, '-m', 'merge-13-combined')
            git(self.repo, 'update-ref', 'refs/pull/13/merge', combined_merge)
            infos['13']['baseRefOid'] = backend_merge
            self.store.record(job_id, 'task_pr_merged', url12)

            with self.store.claim(job_id) as fd:
                res13, = verify_pull_requests(self.store, self.store.job(job_id), fd, task='frontend')
            self.assertEqual('passed', res13['state'], res13)
            self.assertTrue(res13['include_global'])
            self.assertIn('Contrôles d’intégration · réussis.', comments[-1]['body'])
            check_passed_shas = [json.loads(e['detail'])[0] for e in self.store.events(job_id) if e['kind'] == 'check_passed']
            self.assertIn(combined_merge, check_passed_shas)

    def test_merge_revision_rejects_stale_base_ref_oid_after_dev_advances(self):
        # Simulate a sibling PR merging onto refs/heads/dev while GitHub's PR #9 still reports
        # stale baseRefOid=self.base and refs/pull/9/merge still has parents [self.base, self.head].
        git(self.repo, 'switch', 'dev')
        (self.repo / 'sibling.txt').write_text('from-sibling')
        git(self.repo, 'add', 'sibling.txt')
        git(self.repo, 'commit', '-m', 'sibling merge on dev')
        advanced_dev = git(self.repo, 'rev-parse', 'HEAD')
        self.assertNotEqual(self.base, advanced_dev)

        pr = dict(name=None, url='https://github.com/test/app/pull/9', head=self.head, base='dev')
        with self.assertRaises(FactoryError) as ctx:
            merge_revision(str(self.repo), self.bare, str(self.repo), 'test/app', pr)
        self.assertEqual(
            'le commit de fusion ne correspond pas aux versions courantes de la PR',
            str(ctx.exception),
        )

        # When expected_base lags behind live refs/heads/dev, report target advance explicitly
        with self.assertRaises(FactoryError) as ctx:
            merge_revision(str(self.repo), self.bare, str(self.repo), 'test/app', pr, expected_base=self.base)
        self.assertEqual('la cible ou la PR a avancé pendant la vérification', str(ctx.exception))

        # verify_pull_requests must NOT execute proofs or checks on the stale merge commit
        with (
            patch('softwarefactory.pr_verification.run_proofs') as run_proofs_mock,
            patch('softwarefactory.pr_verification.run_checks') as run_checks_mock,
        ):
            result = self.verify()
        self.assertEqual('inconclusive', result['state'])
        self.assertIn('le commit de fusion ne correspond pas aux versions courantes de la PR', result['detail'])
        run_proofs_mock.assert_not_called()
        run_checks_mock.assert_not_called()
        self.assertEqual([], self.statuses)
        self.assertEqual([], self.comments)

    def test_merge_revision_accepts_fresh_merge_commit_when_base_ref_oid_lags_dev(self):
        # Advance refs/heads/dev as after a sibling PR merge, and rebuild refs/pull/9/merge
        # against advanced_dev while gh pr view --json baseRefOid still reports stale self.base.
        git(self.repo, 'switch', 'dev')
        (self.repo / 'sibling.txt').write_text('from-sibling')
        git(self.repo, 'add', 'sibling.txt')
        git(self.repo, 'commit', '-m', 'sibling merge on dev')
        advanced_dev = git(self.repo, 'rev-parse', 'HEAD')
        self.assertNotEqual(self.base, advanced_dev)

        fresh_tree = git(self.repo, 'merge-tree', '--write-tree', advanced_dev, self.head)
        fresh_merge = git(
            self.repo, 'commit-tree', fresh_tree, '-p', advanced_dev, '-p', self.head, '-m', 'fresh integration'
        )
        git(self.repo, 'update-ref', 'refs/pull/9/merge', fresh_merge)

        # Keep GitHub metadata stale at self.base
        self.assertEqual(self.base, self.info['baseRefOid'])
        pr = dict(name=None, url='https://github.com/test/app/pull/9', head=self.head, base='dev')
        expected_rev = dict(number='9', base=advanced_dev, head=self.head, merge=fresh_merge)

        rev = merge_revision(str(self.repo), self.bare, str(self.repo), 'test/app', pr)
        self.assertEqual(expected_rev, rev)

        rev_with_expected = merge_revision(
            str(self.repo), self.bare, str(self.repo), 'test/app', pr, expected_base=advanced_dev
        )
        self.assertEqual(expected_rev, rev_with_expected)

        # End-to-end verification records and publishes the live verified base SHA
        self.merge = fresh_merge
        with (
            patch('softwarefactory.pr_verification.run_proofs', return_value=[]),
            patch('softwarefactory.pr_verification.run_checks'),
        ):
            result = self.verify()
        self.assertEqual('passed', result['state'], result)
        self.assertEqual(expected_rev, result['revision'])
        self.assertEqual(['pending', 'success'], [s['state'] for s in self.statuses])
        self.assertIn(f'Base `{advanced_dev}`', self.comments[0]['body'])

    def test_allow_local_merge_synthesizes_deterministic_commit_and_posts_status_to_head(self):
        # Advance refs/heads/dev after a sibling merge while refs/pull/9/merge stays stale on self.base.
        git(self.repo, 'switch', 'dev')
        (self.repo / 'sibling.txt').write_text('from-sibling')
        git(self.repo, 'add', 'sibling.txt')
        git(self.repo, 'commit', '-m', 'sibling merge on dev')
        advanced_dev = git(self.repo, 'rev-parse', 'HEAD')
        self.assertNotEqual(self.base, advanced_dev)

        pr = dict(name=None, url='https://github.com/test/app/pull/9', head=self.head, base='dev')

        # Default allow_local_merge=False keeps rejecting the stale GitHub merge ref.
        with self.assertRaises(FactoryError) as ctx:
            merge_revision(str(self.repo), self.bare, str(self.repo), 'test/app', pr)
        self.assertEqual(
            'le commit de fusion ne correspond pas aux versions courantes de la PR',
            str(ctx.exception),
        )

        # allow_local_merge=True produces a deterministic local merge commit on [advanced_dev, head].
        rev1 = merge_revision(
            str(self.repo), self.bare, str(self.repo), 'test/app', pr, expected_base=advanced_dev, allow_local_merge=True
        )
        rev2 = merge_revision(
            str(self.repo), self.bare, str(self.repo), 'test/app', pr, expected_base=advanced_dev, allow_local_merge=True
        )
        self.assertEqual(rev1, rev2)
        self.assertTrue(rev1.get('synthetic'))
        self.assertEqual(advanced_dev, rev1['base'])
        self.assertEqual(self.head, rev1['head'])
        self.assertNotEqual(self.merge, rev1['merge'])
        self.assertEqual(
            [advanced_dev, self.head],
            git(self.bare, 'show', '-s', '--format=%P', rev1['merge']).split(),
        )

        # Also works when refs/pull/9/merge is completely missing on remote.
        git(self.repo, 'update-ref', '-d', 'refs/pull/9/merge')
        rev_missing = merge_revision(
            str(self.repo), self.bare, str(self.repo), 'test/app', pr, expected_base=advanced_dev, allow_local_merge=True
        )
        self.assertEqual(rev1, rev_missing)

        # verify_one(..., allow_local_merge=True) executes proofs & checks on the combined tree,
        # posts commit statuses to pr['head'] (not the synthetic merge SHA), and tolerates
        # GitHub catching up mid-verification on the same (advanced_dev, head).
        status_calls = []
        comments = []
        proof_shas = []
        checked = []

        def fake_api(repo, path, payload=None, pages=False):
            if path == 'user':
                return {'login': 'runner'}
            if pages:
                return [comments]
            if '/statuses/' in path:
                status_calls.append((path, payload))
                return {}
            comment = dict(user={'login': 'runner'}, body=payload['body'], html_url='https://github.com/test/app/pull/9#c1')
            comments.append(comment)
            return comment

        def fake_run_proofs(store, key, bare, folder, stage, sha, proofs, deadline, lock_fd, regressions=()):
            proof_shas.append(sha)
            # Simulate GitHub catching up refs/pull/9/merge mid-verification for the same (advanced_dev, head).
            gh_tree = git(self.repo, 'merge-tree', '--write-tree', advanced_dev, self.head)
            gh_merge = git(self.repo, 'commit-tree', gh_tree, '-p', advanced_dev, '-p', self.head, '-m', 'gh-caught-up')
            git(self.repo, 'update-ref', 'refs/pull/9/merge', gh_merge)
            return [dict(id='compact', criterion='Mode compact', state='passed')]

        def fake_run_checks(store, key, sha, checks, checkout, folder, deadline, lock_fd, repo=None):
            checked.append((sha, (checkout / 'mode').read_text(), (checkout / 'sibling.txt').read_text()))

        with (
            patch('softwarefactory.github_evidence.api', side_effect=fake_api),
            patch('softwarefactory.pr_verification.run_proofs', side_effect=fake_run_proofs),
            patch('softwarefactory.pr_verification.run_checks', side_effect=fake_run_checks),
            self.store.claim(self.key) as fd,
        ):
            result = verify_one(
                self.store,
                self.store.job(self.key),
                self.bare,
                str(self.repo),
                'test/app',
                pr,
                fd,
                force=True,
                expected_base=advanced_dev,
                allow_local_merge=True,
            )

        self.assertEqual('passed', result['state'], result)
        self.assertEqual(rev1, result['revision'])
        self.assertEqual([rev1['merge']], proof_shas)
        self.assertEqual([(rev1['merge'], 'compact', 'from-sibling')], checked)
        self.assertEqual(
            [f'repos/test/app/statuses/{self.head}', f'repos/test/app/statuses/{self.head}'],
            [path for path, _ in status_calls],
        )
        self.assertEqual(['pending', 'success'], [payload['state'] for _, payload in status_calls])
        self.assertEqual(1, len(comments))
        self.assertIn(f'Base `{advanced_dev}`', comments[0]['body'])

    def test_allow_local_merge_reports_conflict_when_merge_tree_fails(self):
        # Advance dev modifying the same file ('mode') as the PR -> real merge conflict.
        git(self.repo, 'switch', 'dev')
        (self.repo / 'mode').write_text('wide')
        git(self.repo, 'commit', '-am', 'conflicting dev change')
        conflicting_dev = git(self.repo, 'rev-parse', 'HEAD')

        pr = dict(name=None, url='https://github.com/test/app/pull/9', head=self.head, base='dev')
        with self.assertRaises(FactoryError) as ctx:
            merge_revision(
                str(self.repo),
                self.bare,
                str(self.repo),
                'test/app',
                pr,
                expected_base=conflicting_dev,
                allow_local_merge=True,
            )
        self.assertIn('merge-tree', str(ctx.exception).lower())
        self.assertIn('conflit', str(ctx.exception).lower())
