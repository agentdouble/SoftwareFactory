import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory, FactoryError, providers
from softwarefactory.agents import Codex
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
