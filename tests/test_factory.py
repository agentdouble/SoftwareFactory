import json
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from softwarefactory.github import deliver

from softwarefactory import Factory, FactoryError
from softwarefactory.agents import validate_plan
from softwarefactory.cli import dispatch, parser
from softwarefactory.desk_state import Desk
from softwarefactory.task_tree import RecoveryError, restore_worker
from softwarefactory.time_budget import can_resume_timeout
from softwarefactory.process import git
from softwarefactory.storage import Busy


def task(name, deps=()):
    return dict(id=name, instructions='Update ' + name, files=[name + '.txt'], depends_on=list(deps))


class Agents:
    def __init__(self):
        self.plan = dict(question='', criteria=['Both changes work'], tasks=[task('one'), task('two')])
        self.plan['proofs'] = [dict(id='both', criterion='Both changes work', owner='', baseline=None,
                                    expected='True', command=[sys.executable, '-c',
                                    "from pathlib import Path; print('SFACTORY_OBSERVED', all("
                                    "Path(p).read_text() == 'done' for p in ['one.txt', 'two.txt']))"])]
        self.barrier = threading.Barrier(2)
        self.extra = False
        self.reject = False
        self.prompts = []

    def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
        self.prompts.append((role, prompt))
        if role == 'diagnostician':
            return dict(tasks=['one', 'two'], reason='Inspect both changes')
        if role == 'coordinator':
            return self.plan
        if role == 'worker':
            name = output.name.removeprefix('worker-')
            self.barrier.wait(timeout=10)
            (cwd / (name + '.txt')).write_text('done')
            if self.extra:
                (cwd / 'unplanned').touch()
            return 'ok'
        return {'results': [{'criterion': self.plan['criteria'][0], 'passed': not self.reject,
                             'evidence': 'Inspected both files on ' + git(cwd, 'rev-parse', 'HEAD')}]}


class FactoryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'main')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        git(self.repo, 'config', 'user.name', 'Test')
        (self.repo / 'check.py').write_text("from pathlib import Path\nassert all(Path(p).read_text() == 'done' for p in ['one.txt','two.txt'])")
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'baseline')
        self.agents = Agents()
        self.factory = Factory(self.root / 'state', self.agents)
        self.register()

    def register(self, attempts=1, checks=None):
        self.factory.register('app', self.repo, checks or [[sys.executable, 'check.py']],
                              attempts=attempts, protected=['check.py'])

    def submit(self):
        return self.factory.submit('app', 'Do both', 'ticket-1')

    def test_new_and_legacy_default_jobs_can_verify_after_fifteen_minutes(self):
        self.assertIsNone(parser().parse_args(['init', 'app']).timeout)
        for source, legacy in [('new', False), ('legacy', True)]:
            with self.subTest(source):
                job = self.factory.submit('app', 'Do both', source)
                profile = self.factory.store.job(job)['profile']
                self.assertIsNone(profile['timeout'])
                if legacy:
                    profile['timeout'] = 900
                self.factory.store.record(job, 'duration', elapsed=901, profile=json.dumps(profile))
                with patch.object(self.agents, 'invoke', wraps=self.agents.invoke) as invoke:
                    data = self.factory.run(job)
                self.assertEqual('verified', data['state'], data['feedback'])
                self.assertIsNone(data['profile']['timeout'])
                self.assertTrue(all(call.args[4] is None for call in invoke.call_args_list))

    def test_explicit_timeout_is_enforced_including_nine_hundred_seconds(self):
        for limit in (45, 900):
            with self.subTest(limit):
                self.factory.register('app', self.repo, timeout=limit)
                job = self.factory.submit('app', 'Do both', str(limit))
                self.factory.store.record(job, 'duration', elapsed=limit)
                result = self.factory.run(job)
                self.assertEqual(('failed', 0), (result['state'], result['attempt']))
                self.assertFalse(can_resume_timeout(self.factory.store.job(job)))
        self.assertFalse(self.agents.prompts)

    def test_resume_legacy_timeout_reuses_partial_files_and_verifies(self):
        job = self.submit()
        original = self.agents.invoke

        def interrupted(role, prompt, cwd, output, deadline, fd, model):
            if role == 'worker':
                (cwd / (output.name.removeprefix('worker-') + '.txt')).write_text('partial')
                raise FactoryError('temps maximal atteint (agent.log)')
            return original(role, prompt, cwd, output, deadline, fd, model)

        with patch.object(self.agents, 'invoke', side_effect=interrupted):
            self.assertEqual('failed', self.factory.run(job)['state'])
        old = self.factory.store.job(job)
        self.factory.store.record(job, 'duration', elapsed=900.01, profile=json.dumps(dict(old['profile'], timeout=900)))
        desk = Desk(self.factory, self.repo)
        desk.job = job
        with patch('softwarefactory.desk_tasks.launch') as launch:
            desk.resume()
            launch.assert_called_once_with(self.factory.store, 'run', job)

        def continued(role, prompt, cwd, output, deadline, fd, model):
            self.assertIsNone(deadline)
            if role == 'worker':
                self.assertEqual('partial', (cwd / (output.name.removeprefix('worker-') + '.txt')).read_text())
            return original(role, prompt, cwd, output, deadline, fd, model)

        with patch.object(self.agents, 'invoke', side_effect=continued):
            result = self.factory.run(job)
        self.assertEqual(('verified', 1), (result['state'], result['attempt']), result['feedback'])
        self.assertEqual(1, sum(e['kind'] == 'coordinator_started' for e in result['events']))
        self.assertEqual(1, sum(e['kind'] == 'timeout_resumed' for e in self.factory.run(job)['events']))
        for name in ('one', 'two'):
            files = self.factory.store.directory(job).glob(f'attempt-*/tree-{name}/{name}.txt')
            self.assertCountEqual(['partial', 'done'], [f.read_text() for f in files])

    def test_restored_changes_preserve_concurrent_work_and_report_conflicts(self):
        bare = self.root / 'objects.git'
        git(self.root, 'clone', '--bare', self.repo, bare)
        git(bare, 'config', 'user.name', 'Test')
        git(bare, 'config', 'user.email', 'test@example.invalid')
        previous = self.root / 'previous'
        checkout = self.root / 'checkout'
        for tree in (previous, checkout):
            git(bare, 'worktree', 'add', '--detach', tree, 'HEAD')
        (previous / 'partial.txt').write_bytes(b'partial\x00data')
        (checkout / 'other.txt').write_text('another task')
        git(checkout, 'add', '-A')
        git(checkout, 'commit', '-m', 'concurrent task')
        restore_worker(previous, checkout, bare)
        self.assertEqual(b'partial\x00data', (checkout / 'partial.txt').read_bytes())
        self.assertEqual('another task', (checkout / 'other.txt').read_text())
        (checkout / 'partial.txt').write_text('other edit')
        git(checkout, 'commit', '-am', 'competing edit')
        with self.assertRaises(RecoveryError):
            restore_worker(previous, checkout, bare)
        self.assertEqual('other edit', (checkout / 'partial.txt').read_text())
        self.assertEqual(b'partial\x00data', (previous / 'partial.txt').read_bytes())

    def test_parallel_integration_and_pinned_approval(self):
        job = self.submit()
        data = self.factory.run(job)
        self.assertEqual('verified', data['state'], data['feedback'])
        self.assertEqual(2, sum(e['kind'] == 'worker_started' for e in data['events']))
        prompt = next(p for role, p in self.agents.prompts if role == 'coordinator')
        context = json.loads(prompt.split('Request context:\n')[1])
        self.assertEqual((str(self.repo.resolve()), 'dev', 'prod', data['base']),
                         (context['repository'], context['target_branch'], context['production_branch'], context['base_commit']))
        self.assertFalse((self.repo / 'one.txt').exists())
        with self.assertRaises(FactoryError):
            self.factory.approve(job, data['base'])
        branch = self.factory.approve(job, data['candidate'])
        self.assertEqual(data['candidate'], git(self.repo, 'rev-parse', branch))
        self.assertEqual(branch, self.factory.approve(job, data['candidate']))
        self.assertEqual('approved', self.factory.run(job)['state'])

    def test_concurrent_replay_and_explicit_grouping(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            jobs = list(pool.map(lambda _: self.factory.submit('app', 'abc', 's1', 'same'), range(12)))
        self.assertEqual(1, len(set(jobs)))
        self.assertEqual(jobs[0], self.factory.submit('app', 'more detail', 's2', 'same'))
        self.assertNotEqual(jobs[0], self.factory.submit('app', 'abc', 's3'))
        self.assertEqual(2, len(self.factory.status(jobs[0])['signals']))
        with self.assertRaises(FactoryError):
            self.factory.submit('app', 'conflicting replay', 's1')
        with self.factory.store.claim(jobs[0]), self.assertRaises(Busy):
            self.factory.run(jobs[0])

    def test_forbidden_write_is_never_exported(self):
        self.agents.extra = True
        data = self.factory.run(self.submit())
        self.assertEqual('failed', data['state'])
        self.assertIn('hors périmètre', data['feedback'])
        self.assertIsNone(data['candidate'])

    def test_failed_check_retries_with_feedback(self):
        self.register(attempts=2, checks=[[sys.executable, '-c', "raise SystemExit('failed assertion')"]])
        data = self.factory.run(self.submit())
        self.assertEqual(('failed', 2), (data['state'], data['attempt']))
        self.assertIn('failed assertion', data['feedback'])
        self.assertNotIn('reviewer', [role for role, prompt in self.agents.prompts])
        self.assertTrue(any('failed assertion' in prompt for role, prompt in self.agents.prompts if role == 'worker'))

    def test_cli_project_without_checks_runs_the_coordinators_choice(self):
        cli = [sys.executable, '-m', 'softwarefactory', '--home', str(self.factory.store.home)]
        subprocess.run([*cli, 'init', 'auto', '--repo', str(self.repo)], check=True, capture_output=True)
        self.agents.plan['checks'] = [[sys.executable, 'check.py']]
        job = self.factory.submit('auto', 'Do both', 'auto-1')
        data = self.factory.run(job)
        self.assertEqual('verified', data['state'], data['feedback'])
        started, = [json.loads(e['detail']) for e in data['events'] if e['kind'] == 'check_started']
        self.assertEqual([data['candidate'], [sys.executable, 'check.py']], started[:2])
        self.assertTrue(Path(started[2]).is_file())

    def test_missing_or_invalid_agent_checks_cannot_run_workers(self):
        self.factory.register('auto', self.repo, attempts=1)
        for checks in ([], 'python check.py', [['python', None]]):
            with self.subTest(checks=checks):
                self.agents.plan['checks'] = checks
                job = self.factory.submit('auto', 'Do both', str(checks))
                data = self.factory.run(job)
                self.assertEqual('failed', data['state'])
                self.assertIn('vérification', data['feedback'])
                self.assertNotIn('worker_started', [e['kind'] for e in data['events']])

    def test_discovered_check_failure_prevents_verification(self):
        self.factory.register('auto', self.repo, attempts=1)
        self.agents.plan['checks'] = [[sys.executable, '-c', "raise SystemExit('broken behavior')"]]
        data = self.factory.run(self.factory.submit('auto', 'Do both', 'auto-fail'))
        self.assertEqual('failed', data['state'])
        self.assertIn('broken behavior', data['feedback'])
        self.assertNotIn('reviewer', [role for role, prompt in self.agents.prompts])

    def test_review_can_reject_passing_checks(self):
        self.agents.reject = True
        data = self.factory.run(self.submit())
        self.assertEqual('failed', data['state'])
        self.assertIn('revue en échec', data['feedback'])

    def test_clarification_and_stale_base(self):
        job = self.submit()
        self.agents.plan['question'] = 'Which variant?'
        self.assertEqual('clarify', self.factory.run(job)['state'])
        self.factory.answer(job, 'Use the compact one')
        self.agents.plan['question'] = ''
        data = self.factory.run(job)
        self.assertEqual('verified', data['state'], data['feedback'])
        self.assertTrue(any('compact one' in p for _, p in self.agents.prompts))
        git(self.repo, 'switch', 'dev')
        git(self.repo, 'commit', '--allow-empty', '-m', 'new base')
        with self.assertRaisesRegex(FactoryError, 'avancé'):
            self.factory.approve(job, data['candidate'])

    def test_dependency_validation(self):
        def validate(tasks):
            validate_plan(dict(question='', criteria=['pass'], tasks=tasks), 6, ['check.py'])
        validate([task('one'), task('two', ['one'])])
        second = dict(task('two'), files=['one.txt'])
        with self.assertRaises(FactoryError):
            validate([task('one'), second])
        validate([task('one'), dict(second, depends_on=['one'])])
        for tasks in ([task('one', ['one'])], [dict(task('one'), files=['../bad'])],
                      [dict(task('one'), files=['check.py'])]):
            with self.assertRaises(FactoryError):
                validate(tasks)

    def test_cli_and_orch_import(self):
        plan = self.root / 'orchestre.yaml'
        plan.write_text(json.dumps({'projects': [{'project_id': 'app', 'tasks': [
            dict(id='A1', title='Try it', done_when=['works'])]}]}))
        cli = [sys.executable, '-m', 'softwarefactory', '--home', str(self.factory.store.home)]
        payload = subprocess.check_output([*cli, 'import-orch', 'app', 'A1', '--plan', str(plan)])
        job = json.loads(payload)['id']
        row = json.loads(subprocess.check_output([*cli, 'status', job]))
        self.assertEqual(['works'], json.loads(row['request'])['criteria'])

    def test_recovery_after_controller_crash(self):
        self.register(attempts=2)
        job = self.submit()
        runner = """
import os, sys
from softwarefactory import Factory
class Crash:
    def invoke(self, *args):
        os._exit(22)
Factory(sys.argv[1], Crash()).run(sys.argv[2])
"""
        child = subprocess.run([sys.executable, '-c', runner, str(self.factory.store.home), job])
        self.assertEqual(22, child.returncode)
        self.assertEqual('running', self.factory.status(job)['state'])
        data = self.factory.run(job)
        self.assertEqual(('verified', 2), (data['state'], data['attempt']))
        self.assertIn('interrupted', [e['kind'] for e in data['events']])

    def test_pr_push_and_reconciliation(self):
        remote = self.root / 'upstream.git'
        git(self.root, 'init', '--bare', remote)
        git(self.repo, 'remote', 'add', 'origin', remote)
        git(self.repo, 'push', 'origin', 'main')
        job = self.submit()
        data = self.factory.run(job)
        with self.assertRaises(FactoryError):
            deliver(self.factory, job)
        branch = self.factory.approve(job, data['candidate'])
        pr = {'state': 'OPEN', 'isCrossRepository': False, 'headRefOid': data['candidate'], 'url': 'test-pr'}
        with patch('softwarefactory.github.github_repo', return_value='test/repo'), patch('softwarefactory.github.gh') as api:
            api.side_effect = ['[]', 'test-pr', json.dumps([pr]), json.dumps([dict(pr, state='MERGED')])]
            self.assertEqual('test-pr', deliver(self.factory, job))
            self.assertEqual(data['candidate'], git(remote, 'rev-parse', branch))
            self.assertEqual('test-pr', deliver(self.factory, job))
            self.assertEqual('test-pr', deliver(self.factory, job))
            self.assertEqual('merged', self.factory.run(job)['state'])
            self.assertEqual(1, sum(c.args[1] == 'create' for c in api.call_args_list))

    def test_checkout_failure_is_recorded_and_other_jobs_remain_runnable(self):
        job = self.submit()
        rename = self.repo.with_name('moved')
        self.repo.rename(rename)
        data = self.factory.run(job)
        self.assertEqual('failed', data['state'])
        self.assertTrue(data['feedback'])
        rename.rename(self.repo)
        second = self.factory.submit('app', 'Another request', 'ticket-2')
        self.assertEqual('verified', self.factory.run(second)['state'])

    def test_resume_failed_job_verifies_existing_candidate_and_supports_feedback(self):
        self.register(attempts=1)
        job = self.factory.submit('app', 'Ajouter la landing', 'resume-1')
        self.agents.reject = True
        failed = self.factory.run(job)
        self.assertEqual(('failed', 1), (failed['state'], failed['attempt']))
        worker_calls_before = sum(1 for role, _ in self.agents.prompts if role == 'worker')

        # Resume without feedback: verifies existing candidate without re-running workers
        self.agents.reject = False
        self.factory.resume(job)
        verified = self.factory.run(job)
        self.assertEqual(('verified', 2), (verified['state'], verified['attempt']), verified['feedback'])
        self.assertEqual(worker_calls_before, sum(1 for role, _ in self.agents.prompts if role == 'worker'))
        self.assertIn('resumed', [e['kind'] for e in verified['events']])

        # Resume a failed job with explicit feedback via CLI: workers re-run with the user's feedback
        second = self.factory.submit('app', 'Autre demande', 'resume-2')
        self.agents.reject = True
        self.assertEqual('failed', self.factory.run(second)['state'])
        worker_calls_before = sum(1 for role, _ in self.agents.prompts if role == 'worker')
        self.agents.reject = False
        resumed = dispatch(self.factory, parser().parse_args(['resume', second, '--feedback', 'Police Inter requise']))
        self.assertEqual('verified', resumed['state'], resumed['feedback'])
        self.assertGreater(sum(1 for role, _ in self.agents.prompts if role == 'worker'), worker_calls_before)
        worker_prompts = [p for role, p in self.agents.prompts if role == 'worker']
        self.assertIn('Police Inter requise', worker_prompts[-1])

    def test_operator_keyboard_interrupt_on_final_attempt_preserves_budget(self):
        self.register(attempts=1)
        job = self.submit()

        def interrupt_once(*args):
            raise KeyboardInterrupt()

        with patch.object(self.agents, 'invoke', side_effect=interrupt_once):
            with self.assertRaises(KeyboardInterrupt):
                self.factory.run(job)

        interrupted = self.factory.store.job(job)
        self.assertEqual(('retry', 1), (interrupted['state'], interrupted['attempt']))
        self.assertEqual(2, interrupted['profile']['attempts'])
        self.assertEqual('Exécution interrompue par son opérateur.', interrupted['feedback'])
        non_duration = [e for e in self.factory.store.events(job) if e['kind'] != 'duration']
        self.assertEqual('interrupted', non_duration[-1]['kind'])

        data = self.factory.run(job)
        self.assertEqual(('verified', 2), (data['state'], data['attempt']), data['feedback'])

    def test_crash_recovery_on_final_attempt_preserves_budget(self):
        self.register(attempts=1)
        job = self.submit()
        runner = """
import os, sys
from softwarefactory import Factory
class Crash:
    def invoke(self, *args):
        os._exit(22)
Factory(sys.argv[1], Crash()).run(sys.argv[2])
"""
        child = subprocess.run([sys.executable, '-c', runner, str(self.factory.store.home), job])
        self.assertEqual(22, child.returncode)
        crashed = self.factory.status(job)
        self.assertEqual(('running', 1, 1), (crashed['state'], crashed['attempt'], crashed['profile']['attempts']))

        data = self.factory.run(job)
        self.assertEqual(('verified', 2), (data['state'], data['attempt']), data['feedback'])
        self.assertGreaterEqual(data['profile']['attempts'], 2)
        self.assertIn('interrupted', [e['kind'] for e in data['events']])
