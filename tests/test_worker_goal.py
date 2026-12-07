import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory.agents import TASK, validate_plan
from softwarefactory.agy import (
    DEFAULT_GOAL_TIMEOUT_SECONDS,
    GOAL_GUIDANCE,
    Agy,
    _neutralize_slash_commands,
    _strip_goal_markers,
)
from softwarefactory.engine import Factory
from softwarefactory.process import git
from softwarefactory.storage import FactoryError


class WorkerGoalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'main')
        (self.repo / 'app.py').write_text('def greet(name):\n    return "hi " + name\n')
        (self.repo / 'test_app.py').write_text(
            'import unittest\nfrom app import greet\n\n'
            'class T(unittest.TestCase):\n'
            '    def test_greet(self):\n'
            '        self.assertEqual("hi bob", greet("bob"))\n'
        )
        git(self.repo, 'add', 'app.py', 'test_app.py')
        git(self.repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'init')

    def tearDown(self):
        self.temp.cleanup()

    def test_task_schema_and_validate_plan_support_validation_fields(self):
        self.assertIn('validation_criteria', TASK['properties'])
        self.assertIn('verify_commands', TASK['properties'])
        self.assertIn('validation_criteria', TASK['required'])
        self.assertIn('verify_commands', TASK['required'])

        base_plan = {
            'question': '',
            'criteria': ['greet returns hello'],
            'tasks': [{
                'id': 'greet',
                'instructions': 'Update greet',
                'files': ['app.py', 'test_app.py'],
                'depends_on': [],
                'visual': False,
                'hints': ['app.py:1 greet()'],
                'validation_criteria': ['greet("bob") returns "hello bob"'],
                'verify_commands': [[sys.executable, '-m', 'unittest', 'test_app']],
            }],
        }
        validate_plan(base_plan, 6, [])

        # Backward compatibility: legacy plans without the new task fields still pass.
        legacy = json.loads(json.dumps(base_plan))
        legacy['tasks'][0].pop('validation_criteria')
        legacy['tasks'][0].pop('verify_commands')
        validate_plan(legacy, 6, [])

        for bad_criteria in ('not-a-list', [''], ['   '], [123]):
            broken = json.loads(json.dumps(base_plan))
            broken['tasks'][0]['validation_criteria'] = bad_criteria
            with self.assertRaisesRegex(FactoryError, 'critères de validation'):
                validate_plan(broken, 6, [])

        for bad_commands in ('not-a-list', [[]], [['']], [['pytest', 'a\x00b']], [['   ']]):
            broken = json.loads(json.dumps(base_plan))
            broken['tasks'][0]['verify_commands'] = bad_commands
            with self.assertRaisesRegex(FactoryError, 'commandes de validation'):
                validate_plan(broken, 6, [])

    def test_neutralize_slash_commands_and_strip_goal_markers(self):
        prompt = (
            'Support /plan and /schedule routes, do not run /grill-me or /boost.\n'
            '/compact should not expand either.\n'
            'Keep JSON "/plan", subpath /plan/edit, backtick `/model`, and path /Users/dev/1.png intact.'
        )
        neutralized = _neutralize_slash_commands(prompt)
        self.assertIn('Support `/plan` and `/schedule` routes', neutralized)
        self.assertIn('`/grill-me`', neutralized)
        self.assertIn('`/boost`.', neutralized)
        self.assertIn('\n`/compact` should not expand either.', neutralized)
        self.assertIn('JSON "/plan"', neutralized)
        self.assertIn('subpath /plan/edit', neutralized)
        self.assertIn('backtick `/model`', neutralized)
        self.assertIn('/Users/dev/1.png', neutralized)

        self.assertEqual('Travail validé.', _strip_goal_markers('Travail validé.\n<!-- GOAL_COMPLETE -->\n'))
        self.assertEqual('Bloqué hors périmètre', _strip_goal_markers('Bloqué hors périmètre <!-- GOAL_CANCELLED -->'))
        self.assertEqual('Terminé', _strip_goal_markers('<!-- GOAL_COMPLETE -->\n'))
        self.assertEqual('plain text', _strip_goal_markers('plain text'))

    def test_agy_enables_goal_for_worker_and_keeps_other_roles_disabled(self):
        def make_cli(response_text):
            def cli(command, cwd, log, *args, **kwargs):
                result = {'status': 'SUCCESS', 'response': response_text, 'structured_output': {}}
                log.write_text(json.dumps({'event': 'result', 'result': result}) + '\n')
            return cli

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('SF_AGY_WORKER_GOAL', None)
            os.environ.pop('SF_AGY_GOAL_TIMEOUT', None)

            with patch('softwarefactory.agy.execute', side_effect=make_cli('Modifs OK\n<!-- GOAL_COMPLETE -->\n')) as call:
                answer = Agy('medium').invoke(
                    'worker', 'Fix /plan route and run tests', self.repo, self.root / 'worker-goal', None, 1, None
                )
            self.assertEqual('Modifs OK', answer)
            self.assertEqual('Modifs OK', (self.root / 'worker-goal' / 'message.txt').read_text())
            command, _, _, _, _, payload = call.call_args.args
            self.assertNotIn('--disable-slash-commands', command)
            self.assertEqual(f'{DEFAULT_GOAL_TIMEOUT_SECONDS}s', command[command.index('--print-timeout') + 1])
            content = json.loads(payload)['message']['content']
            self.assertTrue(content.startswith('/goal '))
            self.assertIn('Fix `/plan` route', content)
            self.assertIn(GOAL_GUIDANCE, content)

            # Explicit deadline overrides default goal print-timeout
            deadline = time.monotonic() + 180
            with patch('softwarefactory.agy.execute', side_effect=make_cli('<!-- GOAL_COMPLETE -->')) as call:
                answer = Agy('medium').invoke(
                    'worker', 'Finish task', self.repo, self.root / 'worker-deadline', deadline, 1, None
                )
            self.assertEqual('Terminé', answer)
            command = call.call_args.args[0]
            timeout_val = int(command[command.index('--print-timeout') + 1].rstrip('s'))
            self.assertGreaterEqual(timeout_val, 170)
            self.assertLessEqual(timeout_val, 180)

            # Explicit goal=False (used by base-sync) disables /goal even for worker role
            with patch('softwarefactory.agy.execute', side_effect=make_cli('synced')) as call:
                answer = Agy('medium').invoke(
                    'worker', 'Resolve /plan conflict', self.repo, self.root / 'worker-nosync', None, 1, None, goal=False
                )
            self.assertEqual('synced', answer)
            command, _, _, _, _, payload = call.call_args.args
            self.assertIn('--disable-slash-commands', command)
            self.assertNotIn('--print-timeout', command)
            self.assertFalse(json.loads(payload)['message']['content'].startswith('/goal '))

            # Structured / non-worker roles never use /goal
            for role in ('coordinator', 'reviewer', 'merge-resolver', 'unblocker-fixer'):
                with patch('softwarefactory.agy.execute', side_effect=make_cli('ok')) as call:
                    Agy('medium').invoke(role, 'inspect', self.repo, self.root / f'role-{role}', None, 1, None)
                command, _, _, _, _, payload = call.call_args.args
                self.assertIn('--disable-slash-commands', command)
                self.assertNotIn('--print-timeout', command)
                self.assertFalse(json.loads(payload)['message']['content'].startswith('/goal '))

    def test_agy_goal_mode_env_controls_always_repair_and_off(self):
        def cli(command, cwd, log, *args, **kwargs):
            log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok'}}) + '\n')

        with patch.dict(os.environ, {'SF_AGY_WORKER_GOAL': 'off'}):
            with patch('softwarefactory.agy.execute', side_effect=cli) as call:
                Agy('medium').invoke('worker', 'task', self.repo, self.root / 'off', None, 1, None, is_repair=True)
            self.assertIn('--disable-slash-commands', call.call_args.args[0])

        with patch.dict(os.environ, {'SF_AGY_WORKER_GOAL': 'repair'}):
            with patch('softwarefactory.agy.execute', side_effect=cli) as call:
                Agy('medium').invoke('worker', 'task', self.repo, self.root / 'repair-0', None, 1, None, is_repair=False)
            self.assertIn('--disable-slash-commands', call.call_args.args[0])

            with patch('softwarefactory.agy.execute', side_effect=cli) as call:
                Agy('medium').invoke('worker', 'task', self.repo, self.root / 'repair-1', None, 1, None, is_repair=True)
            self.assertNotIn('--disable-slash-commands', call.call_args.args[0])
            self.assertTrue(json.loads(call.call_args.args[5])['message']['content'].startswith('/goal '))

    def test_engine_wires_coordinator_task_validation_criteria_into_worker_prompt(self):
        class ValidatedTeam:
            def __init__(self):
                self.prompts = []

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                self.prompts.append((role, prompt))
                if role == 'coordinator':
                    return {
                        'question': '',
                        'criteria': ['greet uses hello prefix'],
                        'tasks': [{
                            'id': 'greet',
                            'instructions': 'Change hi to hello and update test_app.py',
                            'files': ['app.py', 'test_app.py'],
                            'depends_on': [],
                            'visual': False,
                            'hints': ['app.py:1 greet()'],
                            'validation_criteria': [
                                'greet("bob") returns "hello bob"',
                                'test_app.py verifies hello prefix',
                            ],
                            'verify_commands': [[sys.executable, '-m', 'unittest', 'test_app']],
                        }],
                        'proofs': [],
                        'recreated_journeys': [],
                        'checks': [[sys.executable, '-m', 'unittest', 'test_app']],
                    }
                if role == 'worker':
                    (cwd / 'app.py').write_text('def greet(name):\n    return "hello " + name\n')
                    (cwd / 'test_app.py').write_text(
                        'import unittest\nfrom app import greet\n\n'
                        'class T(unittest.TestCase):\n'
                        '    def test_greet(self):\n'
                        '        self.assertEqual("hello bob", greet("bob"))\n'
                    )
                    return 'ok'
                return {
                    'results': [{'criterion': 'greet uses hello prefix', 'passed': True, 'evidence': 'unittest OK'}],
                    'findings': [],
                }

        team = ValidatedTeam()
        factory = Factory(self.root / 'state', team)
        factory.register('demo', self.repo, attempts=1)
        job = factory.submit('demo', 'Passer greet à hello', 'goal-1')
        result = factory.run(job)
        self.assertEqual('verified', result['state'], result['feedback'])

        coord_prompt = next(p for r, p in team.prompts if r == 'coordinator')
        worker_prompt = next(p for r, p in team.prompts if r == 'worker')
        self.assertIn('validation_criteria', coord_prompt)
        self.assertIn('verify_commands', coord_prompt)
        self.assertIn('Task validation criteria', worker_prompt)
        self.assertIn(json.dumps('greet("bob") returns "hello bob"'), worker_prompt)
        self.assertIn('Targeted local verification commands', worker_prompt)
        self.assertIn('test_app', worker_prompt)

    def test_factory_invoke_passes_goal_flags_to_agy_adapter(self):
        seen = []

        def fake_agy_invoke(self_agent, role, prompt, cwd, output, deadline, lock_fd, model, **kwargs):
            seen.append((role, kwargs.get('goal'), kwargs.get('is_repair')))
            if role == 'coordinator':
                return {
                    'question': '',
                    'criteria': ['greet uses hello'],
                    'tasks': [{
                        'id': 'greet',
                        'instructions': 'Update greet',
                        'files': ['app.py', 'test_app.py'],
                        'depends_on': [],
                        'visual': False,
                        'hints': [],
                        'validation_criteria': ['greet returns hello'],
                        'verify_commands': [],
                    }],
                    'proofs': [],
                    'recreated_journeys': [],
                    'checks': [[sys.executable, '-m', 'unittest', 'test_app']],
                }
            if role == 'worker':
                (cwd / 'app.py').write_text('def greet(name):\n    return "hello " + name\n')
                (cwd / 'test_app.py').write_text(
                    'import unittest\nfrom app import greet\n\n'
                    'class T(unittest.TestCase):\n'
                    '    def test_greet(self):\n'
                    '        self.assertEqual("hello bob", greet("bob"))\n'
                )
                return 'ok'
            return {
                'results': [{'criterion': 'greet uses hello', 'passed': True, 'evidence': 'ok'}],
                'findings': [],
            }

        factory = Factory(self.root / 'state-agy')
        factory.register('demo', self.repo, attempts=1)
        from softwarefactory import providers
        providers.select(factory.store, 'agy', 'medium')
        job = factory.submit('demo', 'Passer greet à hello', 'goal-agy')
        with patch.object(Agy, 'invoke', autospec=True, side_effect=fake_agy_invoke):
            result = factory.run(job)
        self.assertEqual('verified', result['state'], result['feedback'])
        by_role = {role: (goal, is_repair) for role, goal, is_repair in seen}
        self.assertEqual((None, False), by_role['worker'])
        self.assertEqual((None, False), by_role['coordinator'])
        self.assertEqual((None, False), by_role['reviewer'])


if __name__ == '__main__':
    unittest.main()
