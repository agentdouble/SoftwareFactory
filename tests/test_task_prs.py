import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory, FactoryError
from softwarefactory.pr_previews import RenderError
from softwarefactory.process import git


class WorkerTeam:
    def __init__(self, tasks, files, reject_once=False):
        self.tasks, self.files = tasks, files
        self.reject_once = reject_once
        self.reviews = 0

    def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
        if role == 'diagnostician':
            return dict(tasks=[t['id'] for t in self.tasks], reason='Inspect the integration')
        if role == 'coordinator':
            return dict(question='', criteria=['Fonctionne'], tasks=self.tasks,
                        proofs=[dict(id='output', criterion='Fonctionne', owner='', baseline=None,
                                     expected='True', command=['python3', '-c',
                                     "from pathlib import Path; import sys; print('SFACTORY_OBSERVED', "
                                     "any(Path(p).is_file() for p in sys.argv[1:]))",
                                     *[p for task in self.tasks for p in task['files']]])])
        if role == 'reviewer':
            self.reviews += 1
            return {'results': [dict(criterion='Fonctionne', passed=self.reviews > 1 or not self.reject_once,
                                     evidence='Inspection du résultat')]}
        name = output.name.removeprefix('worker-')
        for path, content in self.files(name, self.reviews).items():
            (cwd / path).write_text(content)


def task(name, files, dependencies=()):
    return dict(id=name, instructions='Livrer ' + name, files=files, depends_on=list(dependencies))


class TaskPRTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'main')
        git(self.repo, '-c', 'user.email=test@example.invalid', '-c', 'user.name=Test',
            'commit', '--allow-empty', '-m', 'base')
        self.remote = self.root / 'github.git'
        git(self.root, 'init', '--bare', self.remote)
        git(self.repo, 'remote', 'add', 'origin', self.remote)
        git(self.repo, 'push', self.remote, 'main')
        self.prs = {}
        self.created = threading.Event()
        self.created_count = 0
        self.lose_reply = False
        self.enterContext(patch('softwarefactory.task_prs.origin', return_value=(str(self.remote), 'owner/app')))
        self.enterContext(patch('softwarefactory.task_prs.gh', side_effect=self.github))

    def github(self, repo, command, *args, body=None):
        branch = args[args.index('--head') + 1]
        if command == 'list':
            pr = self.prs.get(branch)
            return json.dumps([dict(pr, headRefOid=git(self.remote, 'rev-parse', branch))] if pr else [])
        self.assertEqual('create', command)
        self.assertIn('--draft', args)
        self.assertNotIn(branch, self.prs)
        self.created_count += 1
        url = 'https://github.com/owner/app/pull/' + str(self.created_count)
        self.prs[branch] = dict(url=url, state='OPEN', baseRefName=args[args.index('--base') + 1],
                                isCrossRepository=False)
        self.created.set()
        if self.lose_reply:
            self.lose_reply = False
            raise FactoryError('Réponse perdue')
        return url

    def start(self, team, attempts=1):
        self.factory = Factory(self.root / 'state', team)
        self.factory.register('app', self.repo, [['true']], attempts=attempts, pr_mode='per_task')
        self.job = self.factory.submit('app', 'Tester les PR', 'one')
        return self.factory.run(self.job)

    def test_fast_worker_publishes_while_sibling_runs_and_empty_task_skips(self):
        def changes(name, review):
            if name == 'slow':
                self.assertTrue(self.created.wait(6))
                return {}
            return {'fast.txt': 'ok'}
        result = self.start(WorkerTeam([task('slow', ['slow.txt']), task('fast', ['fast.txt'])], changes))
        self.assertEqual('verified', result['state'], result['feedback'])
        pr, = result['task_prs']
        self.assertEqual(('fast', 'opened', 'dev'), (pr['task'], pr['state'], pr['base_ref']))
        self.assertEqual(1, self.created_count)

    def test_dependent_edit_targets_dev_and_retry_updates_existing_pr(self):
        tasks = [task('first', ['shared', 'needed']), task('unrelated', ['other']), task('second', ['shared'], ['first'])]
        def changes(name, review):
            if name == 'first' and review:
                return {}
            if name == 'first':
                return {'shared': 'first0', 'needed': 'from first'}
            if name == 'unrelated':
                return {} if review else {'other': 'unrelated'}
            return {'shared': name + str(review)}
        result = self.start(WorkerTeam(tasks, changes, reject_once=True), attempts=2)
        self.assertEqual('verified', result['state'], result['feedback'])
        parent, child = [f'sf-task/{self.job}/{n}' for n in ('first', 'second')]
        self.assertTrue(all(pr['baseRefName'] == 'dev' for pr in self.prs.values()))
        self.assertEqual('second1', git(self.remote, 'show', child + ':shared'))
        self.assertEqual('from first', git(self.remote, 'show', child + ':needed'))
        self.assertEqual(['needed', 'shared'], git(self.remote, 'ls-tree', '--name-only', child).splitlines())
        self.assertEqual('first0', git(self.remote, 'show', parent + ':shared'))
        self.assertEqual(3, self.created_count)
        self.assertTrue(all(p['state'] == 'opened' for p in result['task_prs']))

    def test_lost_create_response_reconciled_without_rerunning_agents(self):
        self.lose_reply = True
        team = WorkerTeam([task('one', ['one'])], lambda name, review: {'one': 'ok'})
        result = self.start(team)
        self.assertEqual('error', result['task_prs'][0]['state'])
        result = self.factory.run(self.job)
        self.assertEqual('opened', result['task_prs'][0]['state'])
        self.assertEqual((1, 1), (team.reviews, self.created_count))

    def test_frontend_task_retries_screenshot_without_reopening_pr_or_worker(self):
        team = WorkerTeam([task('page', ['index.html'])], lambda name, review: {'index.html': '<main>Bonjour</main>'})
        api = self.enterContext(patch('softwarefactory.pr_previews.api'))
        def pr(repo, route, payload=None, **kwargs):
            return dict(base=dict(repo=dict(full_name='owner/app')), head=dict(sha=git(
                self.remote, 'rev-parse', f'sf-task/{self.job}/page')), state='open', merged=False, body='Demande')
        api.side_effect = pr
        with patch('softwarefactory.pr_previews.publish', side_effect=FactoryError('capture indisponible')) as preview:
            result = self.start(team)
            self.assertEqual('verified', result['state'], result['feedback'])
            self.assertEqual('error', result['pr_screenshots'][0]['state'])
            head = git(self.remote, 'rev-parse', f'sf-task/{self.job}/page')
            self.assertEqual(head, preview.call_args.kwargs['expected_head'])
            self.assertTrue(any('Capture en attente' in c.args[2]['body'] for c in api.call_args_list if len(c.args) > 2))
            preview.side_effect = None
            preview.return_value = dict(state='published', sha=head, images=2, assets='fixture')
            result = self.factory.run(self.job)
            self.assertEqual('published', result['pr_screenshots'][0]['state'])
            calls = preview.call_count
            self.factory.run(self.job)
            self.assertEqual(calls, preview.call_count)
        self.assertEqual((1, 1), (team.reviews, self.created_count))

    def test_broken_visual_journey_returns_to_its_worker_before_verification(self):
        ui = dict(task('screen', ['screen.py']), visual=True)
        edits = []
        def change(name, review):
            edits.append(name)
            return {name + '.py': str(edits.count(name))}
        team = WorkerTeam([ui, task('data', ['data.py'])], change)
        self.enterContext(patch('softwarefactory.pr_previews.api', return_value={'state': 'closed'}))
        results = [RenderError('aucune capture PNG'), dict(state='published', images=1)]
        with patch('softwarefactory.pr_previews.publish', side_effect=results) as preview:
            result = self.start(team, attempts=2)
        self.assertTrue(all(call.kwargs['visual'] for call in preview.call_args_list))
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(('published', 2, 1), (result['pr_screenshots'][0]['state'], edits.count('screen'), edits.count('data')))
        self.assertEqual(2, self.created_count)

    def test_visual_task_with_no_capture_exhausts_attempts_without_becoming_verified(self):
        team = WorkerTeam([dict(task('screen', ['screen.py']), visual=True)],
                          lambda name, review: {'screen.py': 'example'})
        self.enterContext(patch('softwarefactory.pr_previews.api', return_value={'state': 'closed'}))
        with patch('softwarefactory.pr_previews.publish', side_effect=RenderError('aucune capture PNG')):
            result = self.start(team)
        self.assertEqual('failed', result['state'])
        self.assertIn('aucune capture PNG', result['feedback'])
        self.assertEqual((0, 1), (team.reviews, self.created_count))

    def test_retry_before_integration_replaces_task_diff_on_same_branch(self):
        generation = 0
        slow_calls = 0

        def changes(name, review):
            nonlocal generation, slow_calls
            if name == 'fast':
                generation += 1
                return {'fast': str(generation)}
            self.assertTrue(self.created.wait(6))
            slow_calls += 1
            if slow_calls == 1:
                raise FactoryError('travail interrompu')
            return {}
        result = self.start(WorkerTeam([task('fast', ['fast']), task('slow', ['slow'])], changes), attempts=2)
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual('opened', result['task_prs'][0]['state'])
        branch = f'sf-task/{self.job}/fast'
        self.assertEqual('2', git(self.remote, 'show', branch + ':fast'))
        self.assertEqual('1', git(self.remote, 'show', branch + '^:fast'))
        self.assertEqual(1, self.created_count)


class SingleConsolidatedPRTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'main')
        git(self.repo, '-c', 'user.email=test@example.invalid', '-c', 'user.name=Test',
            'commit', '--allow-empty', '-m', 'base')
        self.remote = self.root / 'github.git'
        git(self.root, 'init', '--bare', self.remote)
        git(self.repo, 'remote', 'add', 'origin', self.remote)
        git(self.repo, 'push', self.remote, 'main')
        self.prs = {}
        self.created_count = 0
        self.lose_reply = False
        self.enterContext(patch('softwarefactory.task_prs.origin', return_value=(str(self.remote), 'owner/app')))
        self.enterContext(patch('softwarefactory.task_prs.gh', side_effect=self.github))

    def github(self, repo, command, *args, body=None):
        branch = args[args.index('--head') + 1]
        if command == 'list':
            pr = self.prs.get(branch)
            return json.dumps([dict(pr, headRefOid=git(self.remote, 'rev-parse', branch))] if pr else [])
        self.assertEqual('create', command)
        self.assertIn('--draft', args)
        self.assertNotIn(branch, self.prs)
        self.created_count += 1
        url = 'https://github.com/owner/app/pull/' + str(self.created_count)
        self.prs[branch] = dict(url=url, state='OPEN', baseRefName=args[args.index('--base') + 1],
                                isCrossRepository=False)
        if self.lose_reply:
            self.lose_reply = False
            raise FactoryError('Réponse perdue')
        return url

    def test_multi_worker_job_opens_single_pr_only_after_verification(self):
        tasks = [task('backend', ['backend.txt']), task('frontend', ['frontend.txt'])]
        failed_team = WorkerTeam(tasks, lambda name, review: {name + '.txt': 'v1'}, reject_once=True)
        factory = Factory(self.root / 'state-fail', failed_team)
        factory.register('app', self.repo, [['true']], attempts=1)
        job_fail = factory.submit('app', 'Livrer backend et frontend', 'single-fail')
        failed = factory.run(job_fail)
        self.assertEqual('failed', failed['state'])
        self.assertEqual(0, self.created_count)
        self.assertIsNone(failed['job_pr'])

        ok_team = WorkerTeam(tasks, lambda name, review: {name + '.txt': f'{name}-{review}'}, reject_once=True)
        factory_ok = Factory(self.root / 'state-ok', ok_team)
        factory_ok.register('app', self.repo, [['true']], attempts=2)
        job = factory_ok.submit('app', 'Livrer backend et frontend', 'single-ok')
        result = factory_ok.run(job)
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(1, self.created_count)
        self.assertEqual('opened', result['job_pr']['state'])
        self.assertEqual(f'factory/{job}', result['job_pr']['branch'])
        self.assertEqual('https://github.com/owner/app/pull/1', result['job_pr']['url'])
        self.assertEqual(result['candidate'], result['job_pr']['head'])
        self.assertEqual('backend-1', git(self.remote, 'show', f'factory/{job}:backend.txt'))
        self.assertEqual('frontend-1', git(self.remote, 'show', f'factory/{job}:frontend.txt'))
        self.assertTrue(all(p['state'] == 'pending' and not p['url'] for p in result['task_prs']))

    def test_revise_updates_single_pr_in_place_without_duplicate_pr(self):
        version = [1]

        class _ReviseTeam:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                if role == 'coordinator':
                    return dict(question='', criteria=['OK'],
                                tasks=[task('backend', ['backend.txt']), task('frontend', ['frontend.txt'])],
                                proofs=[])
                if role == 'revision-router':
                    return dict(replan=False, tasks=['frontend'], reason='Mettre à jour frontend')
                if role == 'reviewer':
                    return {'results': [dict(criterion='OK', passed=True, evidence='ok')], 'findings': []}
                name = output.name.removeprefix('worker-')
                (cwd / f'{name}.txt').write_text(f'{name}-v{version[0]}')

        factory = Factory(self.root / 'state-rev', _ReviseTeam())
        factory.register('app', self.repo, [['true']], attempts=2)
        job = factory.submit('app', 'Feature complète', 'single-rev')
        first = factory.run(job)
        self.assertEqual('verified', first['state'], first['feedback'])
        self.assertEqual(1, self.created_count)
        first_head = first['job_pr']['head']
        self.assertEqual('frontend-v1', git(self.remote, 'show', f'factory/{job}:frontend.txt'))

        version[0] = 2
        factory.revise(job, 'Passer frontend en v2')
        second = factory.run(job)
        self.assertEqual('verified', second['state'], second['feedback'])
        self.assertEqual(1, self.created_count)
        self.assertEqual(first['job_pr']['url'], second['job_pr']['url'])
        self.assertNotEqual(first_head, second['job_pr']['head'])
        self.assertEqual('frontend-v2', git(self.remote, 'show', f'factory/{job}:frontend.txt'))
        self.assertEqual('backend-v1', git(self.remote, 'show', f'factory/{job}:backend.txt'))
        self.assertEqual(first_head, git(self.remote, 'rev-parse', f'factory/{job}^'))

    def test_lost_create_response_reconciles_single_pr_without_rerunning_agents(self):
        self.lose_reply = True
        team = WorkerTeam([task('one', ['one.txt'])], lambda name, review: {'one.txt': 'ok'})
        factory = Factory(self.root / 'state-lost', team)
        factory.register('app', self.repo, [['true']], attempts=1)
        job = factory.submit('app', 'Tester reprise PR', 'single-lost')
        first = factory.run(job)
        self.assertEqual('verified', first['state'])
        self.assertEqual('error', first['job_pr']['state'])
        second = factory.run(job)
        self.assertEqual('opened', second['job_pr']['state'])
        self.assertEqual((1, 1), (team.reviews, self.created_count))

    def test_single_pr_tracking_merge_kanban_and_legacy_compat(self):
        from softwarefactory import kanban, pr_verification, pull_inbox
        from softwarefactory.task_prs import use_single_pr

        team = WorkerTeam([task('backend', ['backend.txt']), task('ui', ['ui.txt'])],
                          lambda name, review: {name + '.txt': 'ok'})
        factory = Factory(self.root / 'state-merge', team)
        factory.register('app', self.repo, [['true']], attempts=1)
        job = factory.submit('app', 'PR consolidée', 'single-merge')
        res = factory.run(job)
        url = res['job_pr']['url']
        head = res['job_pr']['head']
        self.assertEqual([1], factory.store.job_pr_numbers(job))
        self.assertEqual(job, factory.store.find_job_by_pr(1))
        self.assertEqual(
            [dict(name=None, url=url, head=head, base='dev')],
            pr_verification.pull_requests(factory.store, factory.store.job(job)),
        )
        proj = kanban.job_projection(factory.store, factory.store.job(job))
        self.assertEqual('review', proj['status'])
        self.assertEqual([url], proj['pr_urls'])
        self.assertEqual(f'factory/{job}', proj['branch'])

        # Head sync after conflict resolution updates job_prs.head
        fake_new_head = 'a' * 40
        self.assertTrue(pull_inbox._sync_tracked_head(factory.store, url, head, fake_new_head))
        _, task_name, synced_head = pull_inbox.tracked_job(factory.store, url)
        self.assertIsNone(task_name)
        self.assertEqual(fake_new_head, synced_head)

        # Merging consolidated PR marks job merged and projects Kanban ticket to done
        pull_inbox.merged_notice(factory.store, {'html_url': url, 'head': {'sha': fake_new_head}}, 'b' * 40)
        merged_job = factory.store.job(job)
        self.assertEqual('merged', merged_job['state'])
        done_proj = kanban.job_projection(factory.store, merged_job)
        self.assertEqual('done', done_proj['status'])

        # Legacy job with an already-opened per-task PR stays in per-task mode automatically
        legacy_job = factory.submit('app', 'Ancienne demande multi-PR', 'legacy-multi')
        with factory.store.connection() as db:
            db.execute(
                "INSERT INTO task_outputs(job,task,wave,source,head,base_ref,state,url) VALUES (?,?,?,?,?,?,'opened',?)",
                (legacy_job, 'api', res['base'], head, head, 'dev', 'https://github.com/owner/app/pull/99'),
            )
        self.assertFalse(use_single_pr(factory.store, factory.store.job(legacy_job)))
