import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory, FactoryError
from softwarefactory.cli import main
from softwarefactory.process import git
from softwarefactory.welcome import welcome


class WelcomeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.factory = Factory(self.root / 'state')
        self.repo = self.root / 'test'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'main')
        git(self.repo, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
            'commit', '--allow-empty', '-m', 'base')

    def test_interactive_launch_registers_then_runs_from_current_repo(self):
        result = {'state': 'verified', 'candidate': 'abc'}
        with chdir(self.repo), patch('builtins.input', side_effect=['', 'python3 -m unittest', 'Ajouter un filtre']), \
                patch.object(self.factory, 'run', return_value=result) as run, redirect_stdout(io.StringIO()) as out:
            self.assertEqual(0, welcome(self.factory))
        job = self.factory.store.job(run.call_args.args[0])
        self.assertEqual(('test', 'Ajouter un filtre'), (job['project'], job['request']))
        self.assertEqual([['python3', '-m', 'unittest']], job['profile']['checks'])
        self.assertIn('Commit vérifié : abc', out.getvalue())

    def test_can_select_existing_repo_from_outside_and_leave(self):
        self.factory.register('pilot', self.repo, [['true']])
        with chdir(self.root), patch('builtins.input', side_effect=[str(self.repo), '']), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(0, welcome(self.factory))
        self.assertIn('Projet : pilot', out.getvalue())
        self.assertEqual([], self.factory.store.list())

    def test_interactive_registration_preserves_existing_name(self):
        self.factory.register('other', self.repo, [['true']])
        with self.assertRaisesRegex(FactoryError, 'déjà utilisé'):
            self.factory.register('other', self.repo, [['false']], replace=False)
        self.assertEqual([['true']], self.factory.store.profile('other')['checks'])

    def test_non_interactive_no_arguments_prints_help_without_store(self):
        home = self.root / 'unused'
        proc = subprocess.run([sys.executable, '-m', 'softwarefactory', '--home', str(home)],
                              input='', text=True, capture_output=True, timeout=5)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn('submit', proc.stdout)
        self.assertEqual('', proc.stderr)
        self.assertFalse(home.exists())

    def test_main_opens_welcome_when_both_streams_are_terminals(self):
        with patch('sys.argv', ['sfactory']), patch('sys.stdin.isatty', return_value=True), \
                patch('sys.stdout.isatty', return_value=True), patch('softwarefactory.cli.Factory', return_value=self.factory), \
                patch('softwarefactory.cli.welcome', return_value=0) as opened:
            self.assertEqual(0, main())
        opened.assert_called_once_with(self.factory)
