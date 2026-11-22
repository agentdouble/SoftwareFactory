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
        with chdir(self.repo), patch('builtins.input', side_effect=['', 'Ajouter un filtre', '.']), \
                patch.object(self.factory, 'run', return_value=result) as run, redirect_stdout(io.StringIO()) as out:
            self.assertEqual(0, welcome(self.factory))
        job = self.factory.store.job(run.call_args.args[0])
        self.assertEqual(('test', 'Ajouter un filtre'), (job['project'], job['request']))
        self.assertEqual([], job['profile']['checks'])
        self.assertIn('Commit vérifié : abc', out.getvalue())

    def test_paste_and_inline_answer_resume_the_same_job(self):
        requests = ['Un jeu rapide', '', 'sur le web.', '.', 'Une cible', 'au toucher', '.']
        self.factory.register('game', self.repo)

        def run(job):
            row = self.factory.store.job(job)
            self.assertEqual('Un jeu rapide\n\nsur le web.', row['request'])
            if any(e['kind'] == 'answer' for e in self.factory.store.events(job)):
                return {'state': 'verified', 'candidate': 'abc'}
            self.factory.store.record(job, 'question', 'Quelle mécanique ?', state='clarify')
            return {'state': 'clarify', 'plan': {'question': 'Quelle mécanique ?'}}

        with chdir(self.repo), patch('builtins.input', side_effect=requests), \
                patch.object(self.factory, 'run', side_effect=run), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(0, welcome(self.factory))
        job, = self.factory.store.list()
        answers = [e['detail'] for e in self.factory.store.events(job['id']) if e['kind'] == 'answer']
        self.assertEqual(['Une cible\nau toucher'], answers)
        self.assertIn('Quelle mécanique ?', out.getvalue())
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
