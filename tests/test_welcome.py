import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, contextmanager, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from softwarefactory import Factory, FactoryError
from softwarefactory.compose import compose
from softwarefactory.cli import main
from softwarefactory.process import git
from softwarefactory.welcome import welcome


@contextmanager
def terminal_input(keys):
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text(keys)
        yield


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
        with chdir(self.repo), terminal_input('Ajouter un filtre\t\r'), \
                patch.object(self.factory, 'run', return_value=result) as run, redirect_stdout(io.StringIO()) as out:
            self.assertEqual(0, welcome(self.factory))
        job = self.factory.store.job(run.call_args.args[0])
        self.assertEqual(('test', 'Ajouter un filtre'), (job['project'], job['request']))
        self.assertEqual([], job['profile']['checks'])
        self.assertIn('Commit vérifié : abc', out.getvalue())

    def test_paste_and_inline_answer_resume_the_same_job(self):
        messages = iter(['\x1b[200~Un jeu rapide\n\n.\nsur le web.\x1b[201~\x13', 'Une cible\rau toucher\x13'])

        def fill(profiles, accept, **opts):
            with terminal_input(next(messages)):
                return compose(profiles, accept, **opts)

        self.factory.register('game', self.repo)

        def run(job):
            row = self.factory.store.job(job)
            self.assertEqual('Un jeu rapide\n\n.\nsur le web.', row['request'])
            if any(e['kind'] == 'answer' for e in self.factory.store.events(job)):
                return {'state': 'verified', 'candidate': 'abc'}
            self.factory.store.record(job, 'question', 'Quelle mécanique ?', state='clarify')
            return dict(row, state='clarify', plan={'question': 'Quelle mécanique ?'})

        with chdir(self.repo), patch('softwarefactory.compose.compose', side_effect=fill) as form, \
                patch.object(self.factory, 'run', side_effect=run), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(0, welcome(self.factory))
        job, = self.factory.store.list()
        answers = [e['detail'] for e in self.factory.store.events(job['id']) if e['kind'] == 'answer']
        self.assertEqual(['Une cible\nau toucher'], answers)
        self.assertEqual('Quelle mécanique ?', form.call_args.kwargs['question'])
        self.assertIn('Commit vérifié : abc', out.getvalue())

    def test_can_select_existing_repo_from_outside_and_leave(self):
        self.factory.register('pilot', self.repo, [['true']])
        with chdir(self.root), patch('builtins.input', return_value=str(self.repo)), terminal_input('\x03'), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(0, welcome(self.factory))
        self.assertEqual([], self.factory.store.list())

    def test_empty_submit_keeps_the_form_open_and_cancel_leaves_no_new_project(self):
        with chdir(self.repo), terminal_input('\x13\x03'):
            self.assertEqual(0, welcome(self.factory))
        self.assertEqual([], self.factory.store.list())
        self.assertEqual([], self.factory.store.projects_for_repo(self.repo))

    def test_interactive_registration_preserves_existing_name(self):
        self.factory.register('other', self.repo, [['true']])
        with self.assertRaisesRegex(FactoryError, 'déjà utilisé'):
            self.factory.register('other', self.repo, [['false']], replace=False)
        self.assertEqual([['true']], self.factory.store.profile('other')['checks'])

    def test_can_correct_project_name_without_losing_request(self):
        other = self.root / 'other-repo'
        git(self.root, 'clone', self.repo, other)
        self.factory.register('test', other)
        result = {'state': 'verified', 'candidate': 'abc'}
        keys = 'Ajouter un score\x13\x01\x0bmon-jeu\x13'
        with chdir(self.repo), terminal_input(keys), patch.object(self.factory, 'run', return_value=result), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(0, welcome(self.factory))
        job, = self.factory.store.list()
        self.assertEqual(('mon-jeu', 'Ajouter un score'), (job['project'], self.factory.store.job(job['id'])['request']))
        self.assertEqual(str(other.resolve()), self.factory.store.profile('test')['repo'])

    def test_can_choose_among_profiles_in_the_form(self):
        self.factory.register('app', self.repo)
        self.factory.register('game', self.repo)
        keys = 'Changer le score\x1b[Z\x1b[B\x13'
        with chdir(self.repo), terminal_input(keys), redirect_stdout(io.StringIO()), \
                patch.object(self.factory, 'run', return_value={'state': 'verified', 'candidate': 'abc'}):
            self.assertEqual(0, welcome(self.factory))
        job, = self.factory.store.list()
        self.assertEqual('game', job['project'])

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
