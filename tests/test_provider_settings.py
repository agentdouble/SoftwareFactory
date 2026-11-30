import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory, FactoryError, providers
from softwarefactory.agents import Codex
from softwarefactory.agy import Agy, Agy2, review_evidence
from softwarefactory.claude import Claude
from softwarefactory.cli import dispatch, parser
from softwarefactory.process import git


class ProviderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'main')
        git(
            self.repo,
            '-c',
            'user.name=Test',
            '-c',
            'user.email=test@example.invalid',
            'commit',
            '--allow-empty',
            '-m',
            'base',
        )
        self.factory = Factory(self.root / 'state')

    def test_selection_is_persistent_and_pinned_per_job(self):
        store = self.factory.store
        self.factory.register('app', self.repo, model='gpt-test')
        a = self.factory.submit('app', 'Première', 'a')
        providers.select(store, 'claude')
        self.assertEqual('claude', providers.current(Factory(store.home).store))
        b = self.factory.submit('app', 'Seconde', 'b')
        providers.select(store, 'codex')
        self.assertIsInstance(providers.adapter(store.job(a)['profile']), Codex)
        self.assertIsInstance(providers.adapter(store.job(b)['profile']), Claude)
        self.assertIsNone(store.job(b)['profile']['model'])
        self.assertEqual('gpt-test', store.job(a)['profile']['model'])
        self.assertEqual(b, self.factory.submit('app', 'Seconde', 'b'))
        self.assertIsInstance(providers.adapter({'model': None}), Codex)

    def test_remembers_effort_per_provider_and_pins_each_job(self):
        store = self.factory.store
        self.factory.register('app', self.repo)
        for provider, effort in [('codex', 'ultra'), ('claude', 'low'), ('agy', 'medium')]:
            providers.select(store, provider, effort)
            job = self.factory.submit('app', 'Régler le moteur', provider)
            providers.select(store, 'codex')
            profile = store.job(job)['profile']
            self.assertEqual((provider, effort), (profile['provider'], profile['effort']))
            self.assertEqual(effort, providers.adapter(profile).effort)
        with self.assertRaises(FactoryError):
            providers.select(store, 'agy', 'ultra')
        selected, efforts = providers.preferences(Factory(store.home).store)
        self.assertEqual(('codex', {'codex': 'ultra', 'claude': 'low', 'agy': 'medium', 'agy2': 'high'}), (selected, efforts))
        self.assertEqual('high', providers.adapter({}).effort)

    def test_legacy_queued_request_only_groups_with_high_effort(self):
        self.factory.register('app', self.repo)
        job = self.factory.submit('app', 'Premier signal', 'a', 'meme-cas')
        profile = self.factory.store.job(job)['profile']
        del profile['effort']
        self.factory.store.record(job, 'import', profile=json.dumps(profile))
        self.assertEqual(job, self.factory.submit('app', 'Autre signal', 'b', 'meme-cas'))
        providers.select(self.factory.store, 'codex', 'medium')
        self.assertNotEqual(job, self.factory.submit('app', 'Autre effort', 'c', 'meme-cas'))

    def test_custom_effort_reaches_codex_and_claude(self):
        def cli(command, cwd, log, *args, **kwargs):
            if command[0] == 'codex':
                (log.parent / 'message.txt').write_text('ok')
            else:
                log.write_text('{"type":"result","subtype":"success","result":"ok"}\n')

        for provider, module, effort, flag, expected in [
            ('codex', 'agents', 'max', '-c', 'model_reasoning_effort="max"'),
            ('claude', 'claude', 'xhigh', '--effort', 'xhigh'),
        ]:
            with patch('softwarefactory.' + module + '.execute', side_effect=cli) as call:
                agent = providers.adapter({'provider': provider, 'effort': effort})
                self.assertEqual('ok', agent.invoke('worker', 'test', self.repo, self.root / provider, None, 1, None))
                command = call.call_args.args[0]
                self.assertEqual(expected, command[command.index(flag) + 1])

    def test_agy_scopes_tools_and_images(self):
        source = self.root / 'preview.png'
        source.write_bytes(b'asset')

        def cli(command, cwd, log, *args, **kwargs):
            result = {'status': 'SUCCESS', 'response': 'fait', 'structured_output': {}}
            log.write_text('diagnostic\n' + json.dumps({'event': 'result', 'result': result}) + '\n')

        for role in ('worker', 'design-reviewer'):
            structured = role == 'design-reviewer'
            with patch('softwarefactory.agy.execute', side_effect=cli) as call:
                agent = providers.adapter({'provider': 'agy', 'effort': 'medium'})
                self.assertIsInstance(agent, Agy)
                answer = agent.invoke(role, 'inspecter', self.repo, self.root / role, None, 1,
                                      'selected-model', images=[source])
            self.assertEqual({} if structured else 'fait', answer)
            command, _, _, _, _, prompt = call.call_args.args
            self.assertEqual('medium', command[command.index('--effort') + 1])
            self.assertEqual('selected-model', command[command.index('--model') + 1])
            self.assertEqual(structured, '--json-schema' in command)
            settings = json.loads(command[command.index('--settings') + 1])
            self.assertEqual('proceed-in-sandbox', settings['toolPermission'])
            self.assertTrue(settings['enableTerminalSandbox'])
            self.assertFalse(settings['allowNonWorkspaceAccess'])
            self.assertIn('read_file(*)', settings['permissions']['allow'])
            rules = settings['permissions']['deny']
            self.assertEqual(structured, 'write_file(*)' in rules)
            self.assertNotIn('command(*)', rules)
            self.assertIn('command(git push)', rules)
            self.assertIn('command(gh)', rules)
            self.assertIn('command(regex:.*work-sync.*)', rules)
            folder = Path(command[command.index('--add-dir') + 1])
            self.assertEqual(b'asset', (folder / '1.png').read_bytes())
            content = json.loads(prompt)['message']['content']
            self.assertIn(str(folder / '1.png'), content)
            self.assertIn('BypassSandbox=true', content)

    def test_agy_rejects_error_and_incomplete_final_results(self):
        output = self.root / 'fail'
        output.mkdir()
        for result in ({'status': 'ERROR', 'response': 'failed'}, {'status': 'SUCCESS'}):
            (output / 'agent.log').write_text(json.dumps({'event': 'result', 'result': result}))
            with patch('softwarefactory.agy.execute'), self.assertRaises(FactoryError):
                Agy().invoke('reviewer', 'test', self.repo, output, None, 1, None)

    def test_agy_omits_effort_when_model_encodes_effort_tier(self):
        def cli(command, cwd, log, *args, **kwargs):
            log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok'}}) + '\n')

        suffixed_models = (
            'gemini-4-carbon-minimal',
            'gemini-4-carbon-low',
            'gemini-4-carbon-medium',
            'gemini-4-neon-high',
            'claude-opus-5-5-xhigh',
            'gemini-4-carbon-max',
            'gemini-4-carbon-HIGH',
        )
        for index, model in enumerate(suffixed_models):
            with patch('softwarefactory.agy.execute', side_effect=cli) as call:
                self.assertEqual('ok', Agy('low').invoke('worker', 'test', self.repo, self.root / f'agy-{index}', None, 1, model))
            command = call.call_args.args[0]
            self.assertNotIn('--effort', command)
            self.assertEqual(model, command[command.index('--model') + 1])

        fake_env = {'HOME': str(self.root / 'agy2-home')}
        with (
            patch('softwarefactory.agy.agy_profile.environment', return_value=fake_env),
            patch('softwarefactory.agy.execute', side_effect=cli) as call,
        ):
            self.assertEqual(
                'ok',
                Agy2('low').invoke('worker', 'test', self.repo, self.root / 'agy2-suffixed', None, 1, 'gemini-4-carbon-medium'),
            )
        agy2_cmd = call.call_args.args[0]
        self.assertNotIn('--effort', agy2_cmd)
        self.assertEqual('gemini-4-carbon-medium', agy2_cmd[agy2_cmd.index('--model') + 1])
        self.assertEqual(fake_env, call.call_args.kwargs['env'])

        with patch('softwarefactory.agy.execute', side_effect=cli) as call:
            self.assertEqual(
                'ok',
                Agy('medium').invoke('worker', 'test', self.repo, self.root / 'agy-plain', None, 1, 'gemini-4-carbon'),
            )
        plain_cmd = call.call_args.args[0]
        self.assertEqual('medium', plain_cmd[plain_cmd.index('--effort') + 1])
        self.assertEqual('gemini-4-carbon', plain_cmd[plain_cmd.index('--model') + 1])

        with patch('softwarefactory.agy.execute', side_effect=cli) as call:
            self.assertEqual('ok', Agy('low').invoke('worker', 'test', self.repo, self.root / 'agy-none', None, 1, None))
        none_cmd = call.call_args.args[0]
        self.assertEqual('low', none_cmd[none_cmd.index('--effort') + 1])
        self.assertNotIn('--model', none_cmd)

    def test_agy_retries_once_without_effort_on_model_effort_conflict(self):
        seen = []
        spawned = []
        deadline = time.monotonic() + 30

        def on_spawn(pid):
            spawned.append(pid)

        def cli(command, cwd, log, call_deadline, lock_fd, payload, env=None, on_spawn=None):
            seen.append((list(command), cwd, log, call_deadline, lock_fd, payload, env, on_spawn))
            if len(seen) == 1:
                raise FactoryError(
                    'agy a quitté avec le code 1: error: invalid model selection '
                    '(--model "custom-fixed-model" --effort "low"): '
                    '--model custom-fixed-model conflicts with --effort=low'
                )
            log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok'}}) + '\n')

        with patch('softwarefactory.agy.execute', side_effect=cli):
            answer = Agy('low').invoke(
                'worker', 'test', self.repo, self.root / 'agy-retry', deadline, 7, 'custom-fixed-model', on_spawn=on_spawn
            )
        self.assertEqual('ok', answer)
        self.assertEqual(2, len(seen))
        first_cmd, *first_rest = seen[0]
        second_cmd, *second_rest = seen[1]
        self.assertEqual('low', first_cmd[first_cmd.index('--effort') + 1])
        self.assertEqual('custom-fixed-model', first_cmd[first_cmd.index('--model') + 1])
        self.assertNotIn('--effort', second_cmd)
        self.assertEqual('custom-fixed-model', second_cmd[second_cmd.index('--model') + 1])
        self.assertEqual(first_rest, second_rest)

        with (
            patch('softwarefactory.agy.execute', side_effect=FactoryError('agy a quitté avec le code 1: boom')) as call,
            self.assertRaises(FactoryError),
        ):
            Agy('low').invoke('worker', 'test', self.repo, self.root / 'agy-other-err', None, 1, 'custom-fixed-model')
        self.assertEqual(1, call.call_count)

    def test_agy_review_can_read_the_candidate_diff_and_proof_logs(self):
        base = git(self.repo, 'rev-parse', 'HEAD')
        (self.repo / 'label.txt').write_text('bleu\n')
        git(self.repo, 'add', 'label.txt')
        git(self.repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'label')
        log = self.root / 'proof.log'
        log.write_text('SFACTORY_OBSERVED bleu')
        output = self.root / 'reviewer'
        diff, rows = review_evidence(output, self.repo, base, 'HEAD', [{'log': str(log)}])
        self.assertIn('+bleu', diff.read_text())
        copy = Path(rows[0]['log'])
        self.assertEqual(diff.parent, copy.parent)
        self.assertEqual(log.read_bytes(), copy.read_bytes())

    def test_claude_image_schema_and_role_tools(self):
        image = self.root / 'image.png'
        image.write_bytes(b'abc')
        for role in ('design-reviewer', 'worker'):
            structured = role != 'worker'

            def cli(command, cwd, log, deadline, fd, prompt, **opts):
                self.assertEqual('high', command[command.index('--effort') + 1])
                self.assertEqual(structured, '--json-schema' in command)
                allowed = command[command.index('--tools') + 1]
                self.assertEqual(not structured, 'Write' in allowed)
                self.assertNotIn('Bash', allowed)
                blocks = json.loads(prompt)['message']['content']
                self.assertEqual('YWJj', blocks[1]['source']['data'])
                self.assertEqual('contenu', blocks[0]['text'])
                log.write_text(
                    json.dumps(
                        dict(type='result', subtype='success', is_error=False, structured_output={}, result='fait')
                    )
                    + '\n'
                )

            with patch('softwarefactory.claude.execute', side_effect=cli):
                answer = Claude().invoke(
                    role, 'contenu', self.repo, self.root / role, time.monotonic() + 4, 1, None, images=[image]
                )
            self.assertEqual({} if structured else 'fait', answer)

    def test_result_error_never_validates_a_worker(self):
        def failure(command, cwd, log, *args, **kwargs):
            log.write_text('{"type":"result","is_error":true,"subtype":"error","result":"texte"}\n')

        with patch('softwarefactory.claude.execute', side_effect=failure), self.assertRaises(FactoryError):
            Claude().invoke('worker', 'action', self.repo, self.root / 'out', time.monotonic() + 4, 1, None)

    def test_per_role_settings_are_pinned_and_override_project_model_only_when_set(self):
        store = self.factory.store
        self.factory.register('app', self.repo, model='gpt-project')
        providers.select(store, 'claude', 'medium', None, role='worker')
        providers.select(store, 'agy', 'max', 'gemini-4-neon-high', role='reviewer')
        job = self.factory.submit('app', 'Séparer les rôles', 'roles-1', 'case-roles')
        same = self.factory.submit('app', 'Même réglage', 'roles-2', 'case-roles')
        self.assertEqual(job, same)
        providers.select(store, 'codex', 'high', 'gpt-other', role='reviewer')
        other = self.factory.submit('app', 'Autre reviewer', 'roles-3', 'case-roles')
        self.assertNotEqual(job, other)

        pinned = store.job(job)['profile']
        self.assertEqual(
            {'provider': 'codex', 'effort': 'high', 'model': 'gpt-project'},
            providers.for_role(pinned, 'coordinator'),
        )
        self.assertEqual(
            {'provider': 'codex', 'effort': 'high', 'model': 'gpt-project'},
            providers.for_role(pinned, 'conversation'),
        )
        self.assertEqual(
            {'provider': 'claude', 'effort': 'medium', 'model': None},
            providers.for_role(pinned, 'worker'),
        )
        for review_role in ('reviewer', 'reviewer-repair', 'design-reviewer', 'merge-reviewer', 'diagnostician', 'screenshot-locator', 'bug-hunter', 'qa-auditor'):
            self.assertEqual(
                {'provider': 'agy', 'effort': 'max', 'model': 'gemini-4-neon-high'},
                providers.for_role(pinned, review_role),
            )
        # Bug-hunter can be configured independently from reviewer
        providers.select(store, 'claude', 'xhigh', 'opus', role='bug-hunter')
        hunter_job = self.factory.submit('app', 'Chasseur dédié', 'roles-4', 'case-roles')
        hunter_profile = store.job(hunter_job)['profile']
        self.assertEqual(
            {'provider': 'codex', 'effort': 'high', 'model': 'gpt-other'},
            providers.for_role(hunter_profile, 'reviewer'),
        )
        for hunter_role in ('bug-hunter', 'qa-auditor'):
            self.assertEqual(
                {'provider': 'claude', 'effort': 'xhigh', 'model': 'opus'},
                providers.for_role(hunter_profile, hunter_role),
            )
        self.assertIsInstance(providers.adapter(hunter_profile, 'bug-hunter'), Claude)
        self.assertEqual('xhigh', providers.adapter(hunter_profile, 'qa-auditor').effort)
        # Legacy pinned profile without 'bug-hunter' key falls back to 'reviewer'
        legacy_profile = json.loads(json.dumps(pinned))
        legacy_profile['roles'].pop('bug-hunter', None)
        self.assertEqual(
            {'provider': 'agy', 'effort': 'max', 'model': 'gemini-4-neon-high'},
            providers.for_role(legacy_profile, 'bug-hunter'),
        )
        self.assertIsInstance(providers.adapter(pinned, 'coordinator'), Codex)
        self.assertIsInstance(providers.adapter(pinned, 'worker'), Claude)
        self.assertIsInstance(providers.adapter(pinned, 'reviewer'), Agy)
        self.assertEqual('max', providers.adapter(pinned, 'reviewer').effort)

    def test_per_role_provider_model_and_effort_route_real_pipeline(self):
        (self.repo / 'label.txt').write_text('rouge\n')
        git(self.repo, 'add', 'label.txt')
        git(
            self.repo,
            '-c',
            'user.name=Test',
            '-c',
            'user.email=test@example.invalid',
            'commit',
            '-m',
            'label',
        )
        self.factory.register('app', self.repo, [[sys.executable, '-c', 'assert True']])
        store = self.factory.store
        providers.select(store, 'codex', 'xhigh', 'gpt-coord', role='coordinator')
        providers.select(store, 'claude', 'medium', 'sonnet', role='worker')
        providers.select(store, 'agy', 'max', 'gemini-4-neon-high', role='reviewer')

        calls = []

        def codex_exec(command, cwd, log, *args, **kwargs):
            calls.append(('codex', command))
            plan = {
                'question': '',
                'criteria': ['Le libellé devient bleu'],
                'tasks': [{
                    'id': 'label',
                    'instructions': 'Changer rouge en bleu',
                    'files': ['label.txt'],
                    'depends_on': [],
                    'visual': False,
                }],
                'proofs': [{
                    'id': 'label-bleu',
                    'criterion': 'Le libellé devient bleu',
                    'owner': 'label',
                    'command': [sys.executable, '-c',
                                "from pathlib import Path; print('SFACTORY_OBSERVED', Path('label.txt').read_text().strip())"],
                    'test_files': [],
                    'steps': ['Lire label.txt'],
                    'expected': 'bleu',
                    'baseline': 'rouge',
                }],
                'recreated_journeys': [],
                'checks': [],
            }
            (log.parent / 'message.txt').write_text(json.dumps(plan))

        def claude_exec(command, cwd, log, *args, **kwargs):
            calls.append(('claude', command))
            (cwd / 'label.txt').write_text('bleu\n')
            log.write_text(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'ok'}) + '\n')

        def agy_exec(command, cwd, log, *args, **kwargs):
            calls.append(('agy', command))
            evidence_dir = Path(command[command.index('--add-dir') + 1])
            self.assertIn('+bleu', (evidence_dir / 'changes.patch').read_text())
            review = {'results': [{'criterion': 'Le libellé devient bleu', 'passed': True, 'evidence': 'Diff vérifié'}]}
            log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': review}}) + '\n')

        job = self.factory.submit('app', 'Passer le libellé en bleu', 'pipeline-roles')
        with (
            patch('softwarefactory.agents.execute', side_effect=codex_exec),
            patch('softwarefactory.claude.execute', side_effect=claude_exec),
            patch('softwarefactory.agy.execute', side_effect=agy_exec),
        ):
            result = self.factory.run(job)

        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(['codex', 'claude', 'agy'], [engine for engine, _ in calls])
        coord_cmd, worker_cmd, review_cmd = [cmd for _, cmd in calls]
        self.assertEqual('model_reasoning_effort="xhigh"', coord_cmd[coord_cmd.index('-c') + 1])
        self.assertEqual('gpt-coord', coord_cmd[coord_cmd.index('--model') + 1])
        self.assertEqual('medium', worker_cmd[worker_cmd.index('--effort') + 1])
        self.assertEqual('sonnet', worker_cmd[worker_cmd.index('--model') + 1])
        self.assertNotIn('--effort', review_cmd)
        self.assertEqual('gemini-4-neon-high', review_cmd[review_cmd.index('--model') + 1])

    def test_dirty_coordinator_workspace_is_reset_before_worker_integration(self):
        (self.repo / 'label.txt').write_text('rouge\n')
        git(self.repo, 'add', 'label.txt')
        git(
            self.repo,
            '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
            'commit', '-m', 'label',
        )
        self.factory.register('app', self.repo, [[sys.executable, '-c', 'assert True']])
        providers.select(self.factory.store, 'agy', 'low')

        def agy_exec(command, cwd, log, *args, **kwargs):
            if '--mode' in command:
                (cwd / 'label.txt').write_text('bleu\n')
                log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok'}}) + '\n')
                return
            schema = json.loads(command[command.index('--json-schema') + 1])
            if 'tasks' in schema['properties']:
                # Simulate a coordinator command that left scratch artifacts in integration workspace.
                (cwd / 'label.txt').write_text('scratch\n')
                (cwd / 'untracked.tmp').write_text('junk\n')
                plan = {
                    'question': '',
                    'criteria': ['Le libellé devient bleu'],
                    'tasks': [{
                        'id': 'label', 'instructions': 'Changer rouge en bleu',
                        'files': ['label.txt'], 'depends_on': [], 'visual': False,
                    }],
                    'proofs': [{
                        'id': 'label-bleu', 'criterion': 'Le libellé devient bleu', 'owner': 'label',
                        'command': [sys.executable, '-c', "from pathlib import Path; print('SFACTORY_OBSERVED', Path('label.txt').read_text().strip())"],
                        'test_files': [], 'steps': ['Lire label.txt'], 'expected': 'bleu', 'baseline': 'rouge',
                    }],
                    'recreated_journeys': [], 'checks': [],
                }
                log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': plan}}) + '\n')
            else:
                review = {'results': [{'criterion': 'Le libellé devient bleu', 'passed': True, 'evidence': 'ok'}], 'findings': []}
                log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': review}}) + '\n')

        job = self.factory.submit('app', 'Passer le libellé en bleu', 'dirty-coord')
        with patch('softwarefactory.agy.execute', side_effect=agy_exec):
            result = self.factory.run(job)
        self.assertEqual('verified', result['state'], result['feedback'])

    def test_cli_settings_reads_updates_resets_and_lists_models(self):
        cli_parser = parser()
        initial = dispatch(self.factory, cli_parser.parse_args(['settings']))
        self.assertEqual('codex', initial['roles']['reviewer']['provider'])

        updated = dispatch(
            self.factory,
            cli_parser.parse_args(['settings', '--role', 'reviewer', '--provider', 'claude', '--model', 'opus', '--effort', 'max']),
        )
        self.assertEqual(
            {'provider': 'claude', 'effort': 'max', 'model': 'opus'},
            updated['roles']['reviewer'],
        )
        self.assertEqual('codex', updated['roles']['worker']['provider'])

        worker_only = dispatch(
            self.factory,
            cli_parser.parse_args(['settings', '--role', 'worker', '--model', 'gpt-6.2-sol']),
        )
        self.assertEqual(
            {'provider': 'codex', 'effort': 'high', 'model': 'gpt-6.2-sol'},
            worker_only['roles']['worker'],
        )
        self.assertEqual('opus', worker_only['roles']['reviewer']['model'])

        reset = dispatch(
            self.factory,
            cli_parser.parse_args(['settings', '--role', 'reviewer', '--default-model']),
        )
        self.assertEqual(
            {'provider': 'claude', 'effort': 'max', 'model': None},
            reset['roles']['reviewer'],
        )

        with patch('softwarefactory.providers.available_models', return_value=[('opus', 'Opus'), ('sonnet', 'Sonnet')]):
            listed = dispatch(self.factory, cli_parser.parse_args(['settings', '--list-models', 'claude']))
        self.assertEqual(
            {'models': {'claude': [{'id': 'opus', 'label': 'Opus'}, {'id': 'sonnet', 'label': 'Sonnet'}]}},
            listed,
        )

        for bad in ('-injected', 'bad model', 'line\nbreak'):
            with self.assertRaises(FactoryError):
                providers.select(self.factory.store, 'codex', 'high', bad, role='worker')
        with self.assertRaises(FactoryError):
            dispatch(self.factory, cli_parser.parse_args(['settings', '--list-models', 'claude', '--provider', 'codex']))

    def test_available_models_parses_codex_claude_and_agy(self):
        fake_home = self.root / 'home'
        (fake_home / '.codex').mkdir(parents=True)
        (fake_home / '.claude').mkdir(parents=True)
        (fake_home / '.codex' / 'models_cache.json').write_text(json.dumps({
            'models': [
                {'slug': 'gpt-6.2-sol', 'display_name': 'GPT-6.2-Sol', 'visibility': 'list'},
                {'slug': 'hidden-model', 'display_name': 'Hidden', 'visibility': 'hide'},
            ]
        }))
        (fake_home / '.claude' / 'settings.json').write_text(json.dumps({'model': 'claude-opus-custom'}))
        agy_out = subprocess.CompletedProcess(
            ['agy', 'models'], 0,
            stdout='gemini-4-neon-high\tGemini 4 Neon (High)\nclaude-opus-5-5-high\tClaude Opus 5.5 (High)\n',
            stderr='Fetching available models...\n',
        )
        with patch('softwarefactory.providers.Path.home', return_value=fake_home):
            self.assertEqual([('gpt-6.2-sol', 'GPT-6.2-Sol')], providers.available_models('codex'))
            self.assertEqual(
                [('opus', 'Opus'), ('sonnet', 'Sonnet'), ('haiku', 'Haiku'), ('claude-opus-custom', 'claude-opus-custom')],
                providers.available_models('claude'),
            )
        with patch('softwarefactory.providers.subprocess.run', return_value=agy_out):
            self.assertEqual(
                [('gemini-4-neon-high', 'Gemini 4 Neon (High)'), ('claude-opus-5-5-high', 'Claude Opus 5.5 (High)')],
                providers.available_models('agy'),
            )
        with patch('softwarefactory.providers.subprocess.run', side_effect=OSError('missing')):
            self.assertEqual([], providers.available_models('agy'))
