import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory, FactoryError
from softwarefactory.pr_verification import verify_pull_requests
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
        self.view.side_effect = [json.dumps(self.info), json.dumps(dict(self.info, baseRefOid=self.head))]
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
