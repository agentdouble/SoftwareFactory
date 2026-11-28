import json
import shlex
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
from softwarefactory.engine import OPTIONAL_AGENTS
from softwarefactory.process import git
from softwarefactory.storage import Busy


def task(name, deps=()):
    return dict(id=name, instructions='Update ' + name, files=[name + '.txt'], depends_on=list(deps))


class Agents:
    def __init__(self):
        self.plan = dict(question='', criteria=['Both changes work'], tasks=[task('one'), task('two')])
        self.barrier = threading.Barrier(2)
        self.extra = False
        self.reject = False
        self.prompts = []

    def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
        self.prompts.append((role, prompt))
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

    def register(self, attempts=1, checks=None, disabled_agents=()):
        self.factory.register('app', self.repo, checks or [[sys.executable, 'check.py']],
                              attempts=attempts, protected=['check.py'], disabled_agents=disabled_agents)

    def submit(self):
        return self.factory.submit('app', 'Do both', 'ticket-1')

    def test_parallel_integration_and_pinned_approval(self):
        job = self.submit()
        data = self.factory.run(job)
        self.assertEqual('verified', data['state'], data['feedback'])
        self.assertEqual(2, sum(e['kind'] == 'worker_started' for e in data['events']))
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

    def test_disabled_reviewer_verifies_without_running_reviewer(self):
        self.assertEqual(('reviewer',), OPTIONAL_AGENTS)
        self.register(disabled_agents=['reviewer', 'reviewer'])
        self.assertEqual(['reviewer'], self.factory.store.profile('app')['disabled_agents'])
        job = self.submit()
        self.assertEqual(['reviewer'], self.factory.status(job)['profile']['disabled_agents'])
        data = self.factory.run(job)
        self.assertEqual('verified', data['state'], data['feedback'])
        self.assertNotIn('reviewer', [role for role, _ in self.agents.prompts])
        kinds = [e['kind'] for e in data['events']]
        self.assertNotIn('review_started', kinds)
        self.assertIn('check_passed', kinds)
        self.assertEqual([data['candidate']],
                         [e['detail'] for e in data['events'] if e['kind'] == 'review_skipped'])
        attempts = sorted(Path(data['artifacts']).glob('attempt-*'))
        self.assertEqual(1, len(attempts))
        self.assertFalse((attempts[0] / 'review').exists())
        self.assertEqual({'sha': data['candidate'], 'review': None, 'skipped': 'reviewer'},
                         json.loads((attempts[0] / 'review.json').read_text()))

    def test_cli_agent_toggle_flags_and_status_profile(self):
        cli = [sys.executable, '-m', 'softwarefactory', '--home', str(self.factory.store.home)]
        check_cmd = shlex.join([sys.executable, 'check.py'])
        subprocess.run([*cli, 'init', 'norev', '--repo', str(self.repo), '--check', check_cmd,
                        '--disable-agent', 'reviewer', '--disable-agent', 'reviewer'],
                       check=True, capture_output=True, text=True)

        job_inherited = json.loads(subprocess.check_output(
            [*cli, 'submit', 'norev', 'Do both', '--source', 'cli-1'], text=True))['id']
        self.assertEqual(['reviewer'], json.loads(subprocess.check_output(
            [*cli, 'status', job_inherited], text=True))['profile']['disabled_agents'])

        job_enabled = json.loads(subprocess.check_output(
            [*cli, 'submit', 'norev', 'Do both', '--source', 'cli-2', '--enable-agent', 'reviewer'],
            text=True))['id']
        self.assertEqual([], json.loads(subprocess.check_output(
            [*cli, 'status', job_enabled], text=True))['profile']['disabled_agents'])

        job_still_disabled = json.loads(subprocess.check_output(
            [*cli, 'submit', 'norev', 'Do both', '--source', 'cli-3'], text=True))['id']
        self.assertEqual(['reviewer'], json.loads(subprocess.check_output(
            [*cli, 'status', job_still_disabled], text=True))['profile']['disabled_agents'])

        subprocess.run([*cli, 'init', 'norev', '--repo', str(self.repo), '--check', check_cmd],
                       check=True, capture_output=True, text=True)
        self.assertEqual(['reviewer'], json.loads(subprocess.check_output(
            [*cli, 'status', job_inherited], text=True))['profile']['disabled_agents'])

        job_after_reinit = json.loads(subprocess.check_output(
            [*cli, 'submit', 'norev', 'Do both', '--source', 'cli-4'], text=True))['id']
        self.assertEqual([], json.loads(subprocess.check_output(
            [*cli, 'status', job_after_reinit], text=True))['profile']['disabled_agents'])

        job_disabled_override = json.loads(subprocess.check_output(
            [*cli, 'submit', 'norev', 'Do both', '--source', 'cli-5', '--disable-agent', 'reviewer'],
            text=True))['id']
        self.assertEqual(['reviewer'], json.loads(subprocess.check_output(
            [*cli, 'status', job_disabled_override], text=True))['profile']['disabled_agents'])

        job_default_again = json.loads(subprocess.check_output(
            [*cli, 'submit', 'norev', 'Do both', '--source', 'cli-6'], text=True))['id']
        self.assertEqual([], json.loads(subprocess.check_output(
            [*cli, 'status', job_default_again], text=True))['profile']['disabled_agents'])

        disabled_run = self.factory.run(job_disabled_override)
        self.assertEqual('verified', disabled_run['state'], disabled_run['feedback'])
        self.assertNotIn('reviewer', [role for role, _ in self.agents.prompts])
        self.assertEqual([disabled_run['candidate']],
                         [e['detail'] for e in disabled_run['events'] if e['kind'] == 'review_skipped'])

        self.agents.prompts.clear()
        enabled_run = self.factory.run(job_enabled)
        self.assertEqual('verified', enabled_run['state'], enabled_run['feedback'])
        self.assertEqual(1, sum(role == 'reviewer' for role, _ in self.agents.prompts))
        self.assertIn('review_started', [e['kind'] for e in enabled_run['events']])
        self.assertNotIn('review_skipped', [e['kind'] for e in enabled_run['events']])

    def test_frozen_disabled_agents_survives_reregister_and_retry(self):
        class FailFirstWorker(Agents):
            def __init__(self):
                super().__init__()
                self.one_calls = 0

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                result = super().invoke(role, prompt, cwd, output, deadline, lock_fd, model)
                if role == 'worker' and output.name == 'worker-one':
                    self.one_calls += 1
                    if self.one_calls == 1:
                        (cwd / 'one.txt').write_text('retry-me')
                return result

        agents = FailFirstWorker()
        factory = Factory(self.factory.store.home, agents)
        factory.register('app', self.repo, [[sys.executable, 'check.py']],
                         attempts=2, protected=['check.py'], disabled_agents=['reviewer'])
        job = factory.submit('app', 'Do both', 'frozen-1')
        factory.register('app', self.repo, [[sys.executable, 'check.py']],
                         attempts=2, protected=['check.py'])
        self.assertEqual([], factory.store.profile('app')['disabled_agents'])
        self.assertEqual(['reviewer'], factory.status(job)['profile']['disabled_agents'])

        data = factory.run(job)
        self.assertEqual(('verified', 2), (data['state'], data['attempt']), data['feedback'])
        self.assertIn('retry', [e['kind'] for e in data['events']])
        self.assertNotIn('reviewer', [role for role, _ in agents.prompts])
        self.assertNotIn('review_started', [e['kind'] for e in data['events']])
        self.assertEqual([data['candidate']],
                         [e['detail'] for e in data['events'] if e['kind'] == 'review_skipped'])

        follow_up = self.factory.submit('app', 'Do both', 'frozen-2')
        self.assertEqual([], self.factory.status(follow_up)['profile']['disabled_agents'])
        follow_up_data = self.factory.run(follow_up)
        self.assertEqual('verified', follow_up_data['state'], follow_up_data['feedback'])
        self.assertEqual(1, sum(role == 'reviewer' for role, _ in self.agents.prompts))

    def test_invalid_agent_names_and_conflicts_rejected_without_side_effects(self):
        for invalid in ('', 'coordinator', 'worker', 'unknown'):
            with self.subTest(register_invalid=invalid):
                with self.assertRaisesRegex(FactoryError, 'agent non désactivable'):
                    self.factory.register('badproj', self.repo, disabled_agents=[invalid])
                with self.assertRaises(FactoryError):
                    self.factory.store.profile('badproj')
        with self.assertRaisesRegex(FactoryError, 'agent non désactivable'):
            self.factory.register('badproj', self.repo, disabled_agents='reviewer')
        with self.assertRaises(FactoryError):
            self.factory.store.profile('badproj')

        before_jobs = self.factory.store.list()
        for invalid in ('', 'coordinator', 'worker', 'unknown'):
            with self.subTest(submit_invalid=invalid):
                with self.assertRaisesRegex(FactoryError, 'agent non désactivable'):
                    self.factory.submit('app', 'Do both', f'bad-dis-{invalid}', disable_agents=[invalid])
                with self.assertRaisesRegex(FactoryError, 'agent non désactivable'):
                    self.factory.submit('app', 'Do both', f'bad-en-{invalid}', enable_agents=[invalid])
        with self.assertRaises(FactoryError):
            self.factory.submit('app', 'Do both', 'conflict-api',
                                disable_agents=['reviewer'], enable_agents=['reviewer'])

        cli = [sys.executable, '-m', 'softwarefactory', '--home', str(self.factory.store.home)]
        for invalid in ('coordinator', 'worker', 'unknown', ''):
            with self.subTest(cli_init_invalid=invalid):
                res = subprocess.run([*cli, 'init', 'cli-bad', '--repo', str(self.repo),
                                      '--disable-agent', invalid], capture_output=True, text=True)
                self.assertNotEqual(0, res.returncode)
                with self.assertRaises(FactoryError):
                    self.factory.store.profile('cli-bad')

        for flags in (['--disable-agent', 'worker'],
                      ['--enable-agent', 'coordinator'],
                      ['--disable-agent', 'reviewer', '--enable-agent', 'reviewer']):
            with self.subTest(cli_submit_flags=flags):
                res = subprocess.run([*cli, 'submit', 'app', 'Do both', '--source', 'cli-bad', *flags],
                                     capture_output=True, text=True)
                self.assertNotEqual(0, res.returncode)

        self.assertEqual(before_jobs, self.factory.store.list())
        with self.factory.store.connection() as db:
            self.assertEqual(0, db.execute('SELECT count(*) FROM signals').fetchone()[0])

    def test_failed_check_with_disabled_reviewer_fails_without_review_skipped(self):
        self.register(attempts=1, checks=[[sys.executable, '-c', "raise SystemExit('check boom')"]],
                      disabled_agents=['reviewer'])
        data = self.factory.run(self.submit())
        self.assertEqual('failed', data['state'])
        self.assertIn('check boom', data['feedback'])
        self.assertNotIn('reviewer', [role for role, _ in self.agents.prompts])
        kinds = [e['kind'] for e in data['events']]
        self.assertNotIn('review_skipped', kinds)
        self.assertNotIn('review_started', kinds)
        self.assertNotIn('verified', kinds)

    def test_default_and_legacy_profiles_run_reviewer_and_reject_fails(self):
        job_default = self.submit()
        self.assertEqual([], self.factory.status(job_default)['profile']['disabled_agents'])
        default_data = self.factory.run(job_default)
        self.assertEqual('verified', default_data['state'], default_data['feedback'])
        self.assertEqual(1, sum(role == 'reviewer' for role, _ in self.agents.prompts))
        self.assertIn('review_started', [e['kind'] for e in default_data['events']])
        self.assertNotIn('review_skipped', [e['kind'] for e in default_data['events']])

        with self.factory.store.connection() as db:
            db.execute("UPDATE projects SET profile = json_remove(profile, '$.disabled_agents') WHERE name = ?",
                       ('app',))
        self.assertNotIn('disabled_agents', self.factory.store.profile('app'))
        job_legacy_project = self.factory.submit('app', 'Do both', 'legacy-proj')
        self.assertEqual([], self.factory.status(job_legacy_project)['profile']['disabled_agents'])

        job_legacy = self.factory.submit('app', 'Do both', 'legacy-job')
        with self.factory.store.connection() as db:
            db.execute("UPDATE jobs SET profile = json_remove(profile, '$.disabled_agents') WHERE id = ?",
                       (job_legacy,))
        self.assertNotIn('disabled_agents', self.factory.status(job_legacy)['profile'])

        self.agents.prompts.clear()
        self.agents.reject = True
        legacy_data = self.factory.run(job_legacy)
        self.assertEqual('failed', legacy_data['state'])
        self.assertIn('revue en échec', legacy_data['feedback'])
        self.assertEqual(1, sum(role == 'reviewer' for role, _ in self.agents.prompts))
        self.assertIn('review_started', [e['kind'] for e in legacy_data['events']])
        self.assertNotIn('review_skipped', [e['kind'] for e in legacy_data['events']])
