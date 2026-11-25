import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory, FactoryError, providers
from softwarefactory.agents import Codex
from softwarefactory.agy import Agy, review_evidence
from softwarefactory.claude import Claude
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
        self.assertEqual(('codex', {'codex': 'ultra', 'claude': 'low', 'agy': 'medium'}), (selected, efforts))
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
            rules = json.loads(command[command.index('--settings') + 1])['permissions']['deny']
            self.assertEqual(structured, 'write_file(*)' in rules)
            self.assertIn('command(*)', rules)
            folder = Path(command[command.index('--add-dir') + 1])
            self.assertEqual(b'asset', (folder / '1.png').read_bytes())
            self.assertIn(str(folder / '1.png'), json.loads(prompt)['message']['content'])

    def test_agy_rejects_error_and_incomplete_final_results(self):
        output = self.root / 'fail'
        output.mkdir()
        for result in ({'status': 'ERROR', 'response': 'failed'}, {'status': 'SUCCESS'}):
            (output / 'agent.log').write_text(json.dumps({'event': 'result', 'result': result}))
            with patch('softwarefactory.agy.execute'), self.assertRaises(FactoryError):
                Agy().invoke('reviewer', 'test', self.repo, output, None, 1, None)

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
