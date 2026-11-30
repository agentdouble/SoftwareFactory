import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory, FactoryError, providers
from softwarefactory.agents import validate_plan
from softwarefactory.agy import Agy, COORDINATOR_DENIED_COMMANDS
from softwarefactory.checks import _zero_tests_warning
from softwarefactory.pr_verification import has_verifiable_plan
from softwarefactory.process import git
from softwarefactory.proofs import MAX_PROOF_COMMAND_CHARS, validate_proofs
from softwarefactory.repo_digest import MAX_DIGEST_CHARS, build_repo_digest, compact_project_memory


class CoordinatorEfficiencyTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'dev')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        (self.repo / 'app.py').write_text('def greet(name):\n    return "hi " + name\n')
        (self.repo / 'test_app.py').write_text(
            'import unittest\nfrom app import greet\n\n'
            'class T(unittest.TestCase):\n'
            '    def test_greet(self):\n'
            '        self.assertEqual("hi bob", greet("bob"))\n'
        )
        (self.repo / 'package.json').write_text(json.dumps({
            'name': 'demo',
            'scripts': {'test': 'vitest run', 'build': 'vite build'},
            'devDependencies': {'vitest': '^2.0.0', 'vite': '^6.0.0', 'lodash': '^4.0.0'},
        }))
        (self.repo / 'package-lock.json').write_text('{"lockfileVersion": 3}\n')
        (self.repo / 'logo.png').write_bytes(b'\x89PNG\r\n')
        wf = self.repo / '.github' / 'workflows'
        wf.mkdir(parents=True)
        (wf / 'ci.yml').write_text('jobs:\n  test:\n    steps:\n      - run: python3 -m unittest discover\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'initial commit')

    def test_repo_digest_filters_noise_extracts_manifests_and_caps_size(self):
        digest = build_repo_digest(self.repo)
        self.assertIn('app.py', digest['files'])
        self.assertIn('test_app.py', digest['files'])
        self.assertNotIn('package-lock.json', digest['files'])
        self.assertNotIn('logo.png', digest['files'])
        self.assertEqual(
            {'test': 'vitest run', 'build': 'vite build'},
            digest['manifests']['package.json']['scripts'],
        )
        self.assertIn('vitest', digest['manifests']['package.json']['tooling'])
        self.assertNotIn('lodash', digest['manifests']['package.json']['tooling'])
        self.assertEqual(['python3 -m unittest discover'], digest['manifests']['.github/workflows'])
        self.assertTrue(digest['recent_commits'])
        self.assertLessEqual(len(json.dumps(digest, ensure_ascii=False)), MAX_DIGEST_CHARS)

        # Large repository (> 150 source files) switches to directory summary
        src = self.repo / 'src'
        for idx in range(170):
            folder = src / f'mod_{idx % 10}'
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f'file_{idx}.py').write_text('x = 1\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'add many files')
        large = build_repo_digest(self.repo)
        self.assertNotIn('files', large)
        self.assertIn('directories', large)
        self.assertGreaterEqual(large['total_source_files'], 170)
        self.assertLessEqual(len(json.dumps(large, ensure_ascii=False)), MAX_DIGEST_CHARS)

    def test_compact_project_memory_drops_bulky_commands_unless_required_inconclusive(self):
        huge_probe = ['sh', '-c', 'x = ' + ('a' * 12000)]
        raw = [
            {
                'id': 'journey-pass',
                'criterion': 'Passing journey',
                'steps': ['step 1'],
                'expected': 'ok',
                'test_files': [],
                'required': True,
                'base_state': 'passed',
                'base_observed': 'ok',
                'command': huge_probe,
                'pins': {'a.py': '100644 blob deadbeef'},
                'first_verified': {'sha': 'abc'},
                'last_verified': {'sha': 'def'},
            },
            {
                'id': 'journey-broken',
                'criterion': 'Broken required journey',
                'steps': ['step 2'],
                'expected': 'ok',
                'test_files': ['old.py'],
                'required': True,
                'base_state': 'inconclusive',
                'base_detail': 'moved driver',
                'command': huge_probe,
            },
            {
                'id': 'journey-opt',
                'criterion': 'Optional inconclusive',
                'steps': ['step 3'],
                'expected': 'ok',
                'test_files': [],
                'required': False,
                'base_state': 'inconclusive',
                'command': huge_probe,
            },
        ]
        compacted = compact_project_memory(raw)
        by_id = {row['id']: row for row in compacted}
        self.assertNotIn('command', by_id['journey-pass'])
        self.assertIn('command_summary', by_id['journey-pass'])
        self.assertNotIn('pins', by_id['journey-pass'])
        self.assertNotIn('first_verified', by_id['journey-pass'])
        self.assertIn('command', by_id['journey-broken'])
        self.assertLess(len(by_id['journey-broken']['command'][2]), 900)
        self.assertNotIn('command', by_id['journey-opt'])
        self.assertIn('command_summary', by_id['journey-opt'])

    def test_validate_proofs_v2_allows_empty_and_rejects_oversized_inline_scripts(self):
        plan = {
            'question': '',
            'criteria': ['greet returns hello'],
            'tasks': [{'id': 'greet', 'instructions': 'Update greet', 'files': ['app.py', 'test_app.py'],
                       'depends_on': [], 'hints': ['app.py:1 greet()']}],
            'proofs': [],
            'recreated_journeys': [],
            'checks': [[sys.executable, '-m', 'unittest', 'test_app']],
        }
        validate_plan(plan, 6, [])
        validate_proofs(plan, require_all=False, max_command_chars=MAX_PROOF_COMMAND_CHARS)

        # Invalid hints rejected
        bad_hints = json.loads(json.dumps(plan))
        bad_hints['tasks'][0]['hints'] = 'not-a-list'
        with self.assertRaisesRegex(FactoryError, 'indices'):
            validate_plan(bad_hints, 6, [])

        # Oversized inline proof rejected
        plan['proofs'] = [{
            'id': 'huge-probe',
            'criterion': 'greet returns hello',
            'owner': 'greet',
            'command': ['sh', '-c', 'echo ' + ('z' * (MAX_PROOF_COMMAND_CHARS + 50))],
            'test_files': [],
            'steps': ['call greet'],
            'expected': 'hello',
            'baseline': None,
        }]
        with self.assertRaisesRegex(FactoryError, 'trop longue'):
            validate_proofs(plan, require_all=False, max_command_chars=MAX_PROOF_COMMAND_CHARS)

    def test_zero_tests_warning_flags_empty_test_runners_only(self):
        self.assertEqual('zero_tests_detected', _zero_tests_warning(['python3', '-m', 'unittest'], 'Ran 0 tests in 0.000s'))
        self.assertEqual('zero_tests_detected', _zero_tests_warning(['pytest', '-k', 'foo'], 'collected 0 items'))
        self.assertEqual('zero_tests_detected', _zero_tests_warning(['go', 'test', './...'], '?   pkg [no test files]'))
        self.assertIsNone(_zero_tests_warning(['true'], 'Ran 0 tests'))
        self.assertIsNone(_zero_tests_warning(['python3', '-m', 'unittest'], 'Ran 3 tests in 0.01s\nOK'))

    def test_native_checks_only_job_verifies_repairs_and_splits_role_contexts(self):
        class NativeTeam:
            def __init__(self):
                self.prompts = []
                self.worker_runs = 0
                self.diag_runs = 0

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
                            'hints': ['app.py:1 greet()', 'test_app.py:5 test_greet()'],
                        }],
                        'proofs': [],
                        'recreated_journeys': [],
                        'checks': [[sys.executable, '-m', 'unittest', 'test_app']],
                    }
                if role == 'worker':
                    self.worker_runs += 1
                    if self.worker_runs == 1:
                        # First attempt updates test only -> native check fails -> triggers diagnostician repair!
                        (cwd / 'test_app.py').write_text(
                            'import unittest\nfrom app import greet\n\n'
                            'class T(unittest.TestCase):\n'
                            '    def test_greet(self):\n'
                            '        self.assertEqual("hello bob", greet("bob"))\n'
                        )
                    else:
                        (cwd / 'app.py').write_text('def greet(name):\n    return "hello " + name\n')
                    return 'ok'
                if role == 'diagnostician':
                    self.diag_runs += 1
                    return {'tasks': ['greet'], 'reason': 'Mettre à jour app.py pour retourner hello'}
                return {
                    'results': [{'criterion': 'greet uses hello prefix', 'passed': True, 'evidence': 'unittest OK'}],
                    'findings': [],
                }

        team = NativeTeam()
        factory = Factory(self.root / 'state', team)
        factory.register('demo', self.repo, attempts=2)
        job = factory.submit('demo', 'Passer greet à hello', 'native-1')
        result = factory.run(job)
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(2, team.worker_runs)
        self.assertEqual(1, team.diag_runs)
        self.assertEqual([], result['plan']['proofs'])
        self.assertTrue(has_verifiable_plan(factory.store.job(job)))

        coord_prompt = next(p for r, p in team.prompts if r == 'coordinator')
        worker_prompt = next(p for r, p in team.prompts if r == 'worker')
        reviewer_prompt = next(p for r, p in team.prompts if r == 'reviewer')
        coord_ctx = json.loads(coord_prompt.split('Request context:\n')[1])
        self.assertIn('repo_digest', coord_ctx)
        self.assertIn('project_memory', coord_ctx)
        self.assertIn('Do NOT execute builds', coord_prompt)
        self.assertIn('hints', worker_prompt)
        self.assertNotIn('"repo_digest"', worker_prompt)
        self.assertNotIn('"project_memory"', worker_prompt)
        self.assertNotIn('"signals"', worker_prompt)
        self.assertNotIn('"repo_digest"', reviewer_prompt)

    def test_oversized_proof_triggers_lightweight_plan_repair_without_restarting_coordinator(self):
        class RepairingTeam:
            def __init__(self):
                self.roles = []
                self.repair_prompt = ''

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                self.roles.append(role)
                if role == 'coordinator':
                    return {
                        'question': '',
                        'criteria': ['greet uses hello prefix'],
                        'tasks': [{
                            'id': 'greet',
                            'instructions': 'Update greet',
                            'files': ['app.py', 'test_app.py'],
                            'depends_on': [],
                            'visual': False,
                            'hints': ['app.py:1'],
                        }],
                        'proofs': [{
                            'id': 'bloated',
                            'criterion': 'greet uses hello prefix',
                            'owner': 'greet',
                            'command': ['sh', '-c', 'x=' + ('y' * 3000)],
                            'test_files': [],
                            'steps': ['run'],
                            'expected': 'hello',
                            'baseline': None,
                        }],
                        'recreated_journeys': [],
                        'checks': [[sys.executable, '-m', 'unittest', 'test_app']],
                    }
                if role == 'coordinator-repair':
                    self.repair_prompt = prompt
                    return {
                        'question': '',
                        'criteria': ['greet uses hello prefix'],
                        'tasks': [{
                            'id': 'greet',
                            'instructions': 'Update greet',
                            'files': ['app.py', 'test_app.py'],
                            'depends_on': [],
                            'visual': False,
                            'hints': ['app.py:1'],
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
                    'results': [{'criterion': 'greet uses hello prefix', 'passed': True, 'evidence': 'ok'}],
                    'findings': [],
                }

        team = RepairingTeam()
        factory = Factory(self.root / 'state-repair', team)
        factory.register('demo', self.repo, attempts=2)
        job = factory.submit('demo', 'Passer greet à hello', 'repair-1')
        result = factory.run(job)
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(1, result['attempt'])
        self.assertEqual(['coordinator', 'coordinator-repair', 'worker', 'reviewer'], team.roles)
        self.assertIn('trop longue', team.repair_prompt)
        self.assertIn('<truncated', team.repair_prompt)
        event_kinds = [e['kind'] for e in result['events']]
        self.assertIn('plan_validation_failed', event_kinds)
        self.assertIn('plan_repaired', event_kinds)

    def test_agy_blocks_heavy_commands_for_coordinator_and_all_commands_for_plan_repair(self):
        def fake_cli(command, cwd, log, *args, **kwargs):
            log.write_text(json.dumps({
                'event': 'result',
                'result': {'status': 'SUCCESS', 'structured_output': {'question': 'ok', 'criteria': [], 'tasks': [],
                                                                      'proofs': [], 'recreated_journeys': [], 'checks': []}},
            }) + '\n')

        with patch('softwarefactory.agy.execute', side_effect=fake_cli) as call:
            Agy('medium').invoke('coordinator', 'plan', self.repo, self.root / 'coord', None, 1, None)
            coord_cmd = call.call_args.args[0]
            coord_settings = json.loads(coord_cmd[coord_cmd.index('--settings') + 1])
            deny = coord_settings['permissions']['deny']
            for rule in COORDINATOR_DENIED_COMMANDS:
                self.assertIn(rule, deny)
            self.assertNotIn('command(*)', deny)
            self.assertIn('write_file(*)', deny)
            self.assertIn('read_file(*)', coord_settings['permissions']['allow'])

        with patch('softwarefactory.agy.execute', side_effect=fake_cli) as call:
            Agy('low').invoke('coordinator-repair', 'fix', self.repo, self.root / 'fix', None, 1, None)
            fix_cmd = call.call_args.args[0]
            fix_settings = json.loads(fix_cmd[fix_cmd.index('--settings') + 1])
            self.assertIn('command(*)', fix_settings['permissions']['deny'])
            self.assertIn('write_file(*)', fix_settings['permissions']['deny'])
            self.assertEqual('low', fix_cmd[fix_cmd.index('--effort') + 1])
            self.assertIn('--json-schema', fix_cmd)

    def test_coordinator_escalates_effort_on_retry_and_uses_low_for_plan_repair(self):
        factory = Factory(self.root / 'state-effort')
        factory.register('demo', self.repo, attempts=2)
        providers.select(factory.store, 'agy', 'medium', 'gemini-4-carbon', role='coordinator')
        providers.select(factory.store, 'agy', 'medium', 'gemini-4-neon', role='worker')
        providers.select(factory.store, 'agy', 'low', 'gemini-4-carbon', role='reviewer')

        seen = []

        def fake_agy(command, cwd, log, *args, **kwargs):
            effort = command[command.index('--effort') + 1]
            settings = json.loads(command[command.index('--settings') + 1])
            deny = settings['permissions']['deny']
            if '--mode' in command:
                seen.append(('worker', effort))
                (cwd / 'app.py').write_text('def greet(name):\n    return "hello " + name\n')
                (cwd / 'test_app.py').write_text(
                    'import unittest\nfrom app import greet\n\n'
                    'class T(unittest.TestCase):\n'
                    '    def test_greet(self):\n'
                    '        self.assertEqual("hello bob", greet("bob"))\n'
                )
                log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok'}}) + '\n')
                return
            schema = json.loads(command[command.index('--json-schema') + 1])
            if 'tasks' in schema['properties'] and 'command(*)' in deny:
                seen.append(('coordinator-repair', effort))
                repaired = {
                    'question': '',
                    'criteria': ['greet uses hello'],
                    'tasks': [{'id': 'greet', 'instructions': 'Update', 'files': ['app.py', 'test_app.py'],
                               'depends_on': [], 'visual': False, 'hints': ['app.py:1']}],
                    'proofs': [],
                    'recreated_journeys': [],
                    'checks': [[sys.executable, '-m', 'unittest', 'test_app']],
                }
                log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': repaired}}) + '\n')
                return
            if 'tasks' in schema['properties']:
                seen.append(('coordinator', effort))
                if len([r for r, _ in seen if r == 'coordinator']) == 1:
                    # Force attempt 1 failure before plan save so attempt 2 runs coordinator again
                    log.write_text(json.dumps({'event': 'result', 'result': {'status': 'ERROR', 'error': 'transient'}}) + '\n')
                    return
                # Attempt 2 returns invalid oversized proof -> triggers low-effort coordinator-repair
                plan = {
                    'question': '',
                    'criteria': ['greet uses hello'],
                    'tasks': [{'id': 'greet', 'instructions': 'Update', 'files': ['app.py', 'test_app.py'],
                               'depends_on': [], 'visual': False, 'hints': ['app.py:1']}],
                    'proofs': [{
                        'id': 'too-big', 'criterion': 'greet uses hello', 'owner': 'greet',
                        'command': ['sh', '-c', 'x=' + ('a' * 2000)],
                        'test_files': [], 'steps': ['run'], 'expected': 'ok', 'baseline': None,
                    }],
                    'recreated_journeys': [],
                    'checks': [[sys.executable, '-m', 'unittest', 'test_app']],
                }
                log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': plan}}) + '\n')
                return
            seen.append(('reviewer', effort))
            review = {'results': [{'criterion': 'greet uses hello', 'passed': True, 'evidence': 'ok'}], 'findings': []}
            log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': review}}) + '\n')

        job = factory.submit('demo', 'Passer greet à hello', 'effort-1')
        with patch('softwarefactory.agy.execute', side_effect=fake_agy):
            result = factory.run(job)
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(
            [('coordinator', 'medium'), ('coordinator', 'high'), ('coordinator-repair', 'low'),
             ('worker', 'medium'), ('reviewer', 'low')],
            seen,
        )

    def test_coordinator_effort_escalation_and_repair_omit_effort_for_suffixed_agy_models(self):
        factory = Factory(self.root / 'state-suffixed-effort')
        factory.register('demo', self.repo, attempts=2)
        providers.select(factory.store, 'agy', 'medium', 'gemini-4-carbon-high', role='coordinator')
        providers.select(factory.store, 'agy', 'medium', 'gemini-4-neon-high', role='worker')
        providers.select(factory.store, 'agy', 'low', 'gemini-4-carbon-medium', role='reviewer')

        seen = []

        def fake_agy(command, cwd, log, *args, **kwargs):
            self.assertNotIn('--effort', command)
            model = command[command.index('--model') + 1]
            settings = json.loads(command[command.index('--settings') + 1])
            deny = settings['permissions']['deny']
            if '--mode' in command:
                seen.append(('worker', model))
                (cwd / 'app.py').write_text('def greet(name):\n    return "hello " + name\n')
                (cwd / 'test_app.py').write_text(
                    'import unittest\nfrom app import greet\n\n'
                    'class T(unittest.TestCase):\n'
                    '    def test_greet(self):\n'
                    '        self.assertEqual("hello bob", greet("bob"))\n'
                )
                log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok'}}) + '\n')
                return
            schema = json.loads(command[command.index('--json-schema') + 1])
            if 'tasks' in schema['properties'] and 'command(*)' in deny:
                seen.append(('coordinator-repair', model))
                repaired = {
                    'question': '',
                    'criteria': ['greet uses hello'],
                    'tasks': [{'id': 'greet', 'instructions': 'Update', 'files': ['app.py', 'test_app.py'],
                               'depends_on': [], 'visual': False, 'hints': ['app.py:1']}],
                    'proofs': [],
                    'recreated_journeys': [],
                    'checks': [[sys.executable, '-m', 'unittest', 'test_app']],
                }
                log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': repaired}}) + '\n')
                return
            if 'tasks' in schema['properties']:
                seen.append(('coordinator', model))
                if len([r for r, _ in seen if r == 'coordinator']) == 1:
                    log.write_text(json.dumps({'event': 'result', 'result': {'status': 'ERROR', 'error': 'transient'}}) + '\n')
                    return
                plan = {
                    'question': '',
                    'criteria': ['greet uses hello'],
                    'tasks': [{'id': 'greet', 'instructions': 'Update', 'files': ['app.py', 'test_app.py'],
                               'depends_on': [], 'visual': False, 'hints': ['app.py:1']}],
                    'proofs': [{
                        'id': 'too-big', 'criterion': 'greet uses hello', 'owner': 'greet',
                        'command': ['sh', '-c', 'x=' + ('a' * 2000)],
                        'test_files': [], 'steps': ['run'], 'expected': 'ok', 'baseline': None,
                    }],
                    'recreated_journeys': [],
                    'checks': [[sys.executable, '-m', 'unittest', 'test_app']],
                }
                log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': plan}}) + '\n')
                return
            seen.append(('reviewer', model))
            review = {'results': [{'criterion': 'greet uses hello', 'passed': True, 'evidence': 'ok'}], 'findings': []}
            log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': review}}) + '\n')

        job = factory.submit('demo', 'Passer greet à hello', 'effort-suffixed')
        with patch('softwarefactory.agy.execute', side_effect=fake_agy):
            result = factory.run(job)
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(
            [
                ('coordinator', 'gemini-4-carbon-high'),
                ('coordinator', 'gemini-4-carbon-high'),
                ('coordinator-repair', 'gemini-4-carbon-low'),
                ('worker', 'gemini-4-neon-high'),
                ('reviewer', 'gemini-4-carbon-medium'),
            ],
            seen,
        )

    def test_design_gate_presence_updates_reviewer_context_and_prompt_guidance(self):
        class CaptureTeam:
            def __init__(self):
                self.prompts = {}

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                self.prompts[role] = prompt
                if role == 'coordinator':
                    return {
                        'question': '',
                        'criteria': ['greet uses hello prefix'],
                        'tasks': [{
                            'id': 'greet',
                            'instructions': 'Update greet and test_app.py',
                            'files': ['app.py', 'test_app.py'],
                            'depends_on': [],
                            'visual': True,
                            'hints': ['app.py:1 greet()'],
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

        # Case 1: no design policy configured -> design is None in reviewer_context and both prompts warn accordingly.
        team_no_design = CaptureTeam()
        factory_no_design = Factory(self.root / 'state-no-design', team_no_design)
        factory_no_design.register('demo', self.repo, attempts=1)
        job_no_design = factory_no_design.submit('demo', 'Mettre à jour la vue', 'no-design-1')
        res_no_design = factory_no_design.run(job_no_design)
        self.assertEqual('verified', res_no_design['state'], res_no_design['feedback'])

        coord_prompt = team_no_design.prompts['coordinator']
        reviewer_prompt = team_no_design.prompts['reviewer']
        reviewer_ctx = json.loads(reviewer_prompt.splitlines()[-1])
        self.assertIn('design', reviewer_ctx)
        self.assertIsNone(reviewer_ctx['design'])
        self.assertIn('no configured design visual-review gate', coord_prompt)
        self.assertIn('visual-review screenshot artifacts', coord_prompt)
        self.assertIn('No design visual-review gate is configured', reviewer_prompt)
        self.assertIn('Do NOT fail a criterion solely because visual-review screenshots', reviewer_prompt)

        # Case 2: design policy configured -> design summary exposed and no-design-gate caveats omitted.
        design_policy = {
            'font': 'Inter',
            'references': [],
            'views': [{'id': 'home', 'path': '/', 'ready': 'main'}],
        }
        team_with_design = CaptureTeam()
        factory_with_design = Factory(self.root / 'state-with-design', team_with_design)
        factory_with_design.register('demo', self.repo, attempts=1)
        with (
            patch('softwarefactory.engine.design_settings', return_value=design_policy),
            patch('softwarefactory.engine.design_gate.inspect', return_value={'state': 'passed', 'errors': [], 'pages': []}),
            patch('softwarefactory.engine.design_gate.summary', return_value={'state': 'passed'}),
        ):
            job_with_design = factory_with_design.submit('demo', 'Mettre à jour la vue', 'with-design-1')
            res_with_design = factory_with_design.run(job_with_design)
        self.assertEqual('verified', res_with_design['state'], res_with_design['feedback'])

        coord_prompt_d = team_with_design.prompts['coordinator']
        reviewer_prompt_d = team_with_design.prompts['reviewer']
        reviewer_ctx_d = json.loads(reviewer_prompt_d.splitlines()[-1])
        self.assertEqual(design_policy, reviewer_ctx_d['design'])
        self.assertNotIn('no configured design visual-review gate', coord_prompt_d)
        self.assertNotIn('No design visual-review gate is configured', reviewer_prompt_d)
