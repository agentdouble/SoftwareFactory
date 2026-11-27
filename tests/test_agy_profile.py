import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory import agy_profile, providers
from softwarefactory.agy import Agy2


class AgyProfileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.main = Path(tmp.name) / 'home'
        data = self.main / '.gemini' / 'antigravity-cli'
        (data / 'conversations').mkdir(parents=True)
        (data / 'conversations' / 'c1.pb').write_text('conv')
        (data / 'conversation_summaries.db').write_text('db')
        (data / 'installation_id').write_text('main-install')
        (self.main / '.gemini' / 'config').mkdir()
        (self.main / '.gemini' / 'config' / 'config.json').write_text('{}')
        self.profile = Path(tmp.name) / 'agy2'
        env = patch.dict(os.environ, {'SF_AGY_MAIN_HOME': str(self.main), 'SF_AGY2_HOME': str(self.profile)})
        env.start()
        self.addCleanup(env.stop)

    def test_profile_shares_conversations_but_not_login_state(self):
        home = agy_profile.prepare()
        data = home / '.gemini' / 'antigravity-cli'
        self.assertEqual('conv', (data / 'conversations' / 'c1.pb').read_text())
        self.assertTrue((data / 'conversation_summaries.db').is_symlink())
        self.assertTrue((data / 'history.jsonl').is_symlink())
        self.assertTrue((home / '.gemini' / 'config' / 'config.json').is_symlink())
        self.assertFalse((data / 'installation_id').exists())
        (data / 'conversations' / 'c2.pb').write_text('new')
        self.assertTrue((self.main / '.gemini' / 'antigravity-cli' / 'conversations' / 'c2.pb').exists())
        self.assertEqual(home, agy_profile.prepare())

    def test_profile_exposes_shared_tools_and_config_from_main_home(self):
        (self.main / '.config' / 'work-environment').mkdir(parents=True)
        (self.main / '.config' / 'work-environment' / 'config.json').write_text('{}')
        (self.main / '.local' / 'bin').mkdir(parents=True)
        (self.main / '.local' / 'bin' / 'work-sync').write_text('#!/bin/sh')
        home = agy_profile.prepare()
        self.assertEqual('{}', (home / '.config' / 'work-environment' / 'config.json').read_text())
        self.assertTrue((home / '.local' / 'bin' / 'work-sync').exists())
        self.assertFalse((home / '.config' / 'gh').exists())

    def test_profile_copies_agy_permissions_and_keeps_its_model(self):
        data = self.main / '.gemini' / 'antigravity-cli'
        (data / 'settings.json').write_text(json.dumps({
            'permissions': {'allow': ['command(*)']}, 'toolPermission': 'always-proceed',
            'allowNonWorkspaceAccess': True, 'model': 'main', 'trustedWorkspaces': ['/a', '/b']}))
        own = self.profile / '.gemini' / 'antigravity-cli' / 'settings.json'
        own.parent.mkdir(parents=True)
        own.write_text(json.dumps({'model': 'second', 'trustedWorkspaces': ['/c', '/a']}))
        agy_profile.prepare()
        merged = json.loads(own.read_text())
        self.assertEqual({'allow': ['command(*)']}, merged['permissions'])
        self.assertEqual('always-proceed', merged['toolPermission'])
        self.assertTrue(merged['allowNonWorkspaceAccess'])
        self.assertEqual('second', merged['model'])
        self.assertEqual(['/c', '/a', '/b'], merged['trustedWorkspaces'])
        self.assertFalse(own.is_symlink())

    def test_agy2_runs_agy_with_separate_home_and_file_tokens(self):
        def cli(command, cwd, log, *args, env=None, **kwargs):
            self.assertEqual('agy', command[0])
            self.assertEqual(str(self.profile), env['HOME'])
            self.assertEqual('1', env['AGY_CLI_FORCE_FILE_TOKEN_STORAGE'])
            result = {'status': 'SUCCESS', 'response': 'fait'}
            log.write_text(json.dumps({'event': 'result', 'result': result}) + '\n')

        agent = providers.adapter({'provider': 'agy2', 'effort': 'low'})
        self.assertIsInstance(agent, Agy2)
        with patch('softwarefactory.agy.execute', side_effect=cli) as call:
            out = Path(tempfile.mkdtemp(dir=self.profile.parent))
            self.assertEqual('fait', agent.invoke('worker', 'go', out, out / 'w', None, 1, None))
        self.assertTrue(call.called)
        self.assertEqual('Antigravity 2 (agy2)', providers.LABELS['agy2'])


if __name__ == '__main__':
    unittest.main()
