import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, contextmanager
from pathlib import Path
from unittest.mock import patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from softwarefactory import Factory
from softwarefactory import providers, merge_queue
from softwarefactory.desk_ui import Workspace
from softwarefactory.desk_state import Desk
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

    def run_keys(self, keys):
        with chdir(self.repo), terminal_input(keys), patch('softwarefactory.desk_tasks.launch') as launch:
            self.assertEqual(0, welcome(self.factory))
        return launch

    def test_fixed_terminal_registers_then_accepts_multiple_messages(self):
        launch = self.run_keys('Ajouter un filtre\rPuis-je voir le détail ?\r\x03')
        (job,) = self.factory.store.list()
        row = self.factory.store.job(job['id'])
        self.assertEqual(('test', 'Ajouter un filtre'), (row['project'], row['request']))
        self.assertEqual(['run', 'chat'], [call.args[1] for call in launch.call_args_list])
        self.assertIn('Puis-je voir le détail ?', Desk(self.factory, self.repo.resolve()).transcript()[0])

    def test_settings_keeps_the_draft_and_does_not_submit_a_command(self):
        to_all = '\x1b[B' * len(providers.ROLES)
        with patch('softwarefactory.providers.available_models', return_value=[]):
            self.run_keys(f'Mon brouillon\x1b[13;2u/settings\r{to_all}\r\x1b[B\r\r\r\x1b\x13\x03')
        (job,) = self.factory.store.list()
        row = self.factory.store.job(job['id'])
        self.assertEqual(('Mon brouillon', 'claude'), (row['request'], row['profile']['provider']))
        with patch('softwarefactory.providers.available_models', return_value=[]):
            self.run_keys(f'/settings\r{to_all}\r\x1b[A\x03\x03')
        self.assertEqual('claude', providers.current(self.factory.store))
        self.assertEqual(1, len(self.factory.store.list()))

    def test_settings_selects_agy_effort_and_cancels_incomplete_changes(self):
        to_all = '\x1b[B' * len(providers.ROLES)
        with patch('softwarefactory.providers.available_models', return_value=[]):
            self.run_keys(f'/settings\r{to_all}\r\x1b[B\x1b[B\r\r\x1b[A\r\x1bUne demande\r\x03')
        (job,) = self.factory.store.list()
        self.assertEqual(('agy', 'medium'), tuple(self.factory.store.job(job['id'])['profile'][k] for k in ('provider', 'effort')))
        with patch('softwarefactory.providers.available_models', return_value=[]):
            self.run_keys(f'/settings\r{to_all}\r\x1b[A\r\r\x1b[B\x03\x03')
        self.assertEqual('agy', providers.current(self.factory.store))
        self.assertEqual('high', providers.preferences(self.factory.store)[1]['claude'])

    def test_settings_assigns_distinct_provider_model_and_effort_per_role(self):
        catalog = {
            'codex': [('gpt-6.2-sol', 'GPT-6.2-Sol')],
            'claude': [('opus', 'Opus'), ('sonnet', 'Sonnet')],
            'agy': [('gemini-4-neon-high', 'Gemini 4 Neon (High)')],
        }
        keys = (
            '/settings\r'
            # Coordinator (index 0): Codex (index 0) -> gpt-6.2-sol (index 2) -> xhigh (down from high)
            '\r\r\x1b[B\x1b[B\r\x1b[B\r'
            # Builder (down from coordinator): Claude (down from codex) -> custom model -> claude-sonnet-custom -> medium (up from high)
            '\x1b[B\r\x1b[B\r\x1b[B\rclaude-sonnet-custom\r\x1b[A\r'
            # Reviewer (down from builder): Agy (down x2 from codex) -> custom model -> gemini-4-neon-high -> max (down x2 from high)
            '\x1b[B\r\x1b[B\x1b[B\r\x1b[B\rgemini-4-neon-high\r\x1b[B\x1b[B\r'
            # Bug hunter (down from reviewer): Claude (up from agy) -> opus (index 2) -> max (down x2 from high)
            '\x1b[B\r\x1b[A\r\x1b[B\x1b[B\r\x1b[B\x1b[B\r'
            # Exit settings back to chat and submit a request
            '\x1bUne demande multi-rôles\r\x03'
        )
        with patch('softwarefactory.providers.available_models', side_effect=lambda p: catalog[p]):
            self.run_keys(keys)
        (job,) = self.factory.store.list()
        roles = self.factory.store.job(job['id'])['profile']['roles']
        self.assertEqual(
            {
                'coordinator': {'provider': 'codex', 'effort': 'xhigh', 'model': 'gpt-6.2-sol'},
                'worker': {'provider': 'claude', 'effort': 'medium', 'model': 'claude-sonnet-custom'},
                'reviewer': {'provider': 'agy', 'effort': 'max', 'model': 'gemini-4-neon-high'},
                'bug-hunter': {'provider': 'claude', 'effort': 'max', 'model': 'opus'},
                'ideator': {'provider': 'codex', 'effort': 'xhigh', 'model': 'gpt-6.2-sol'},
                'merger': {'provider': 'agy', 'effort': 'max', 'model': 'gemini-4-neon-high'},
                'unblocker': {'provider': 'codex', 'effort': 'xhigh', 'model': 'gpt-6.2-sol'},
            },
            roles,
        )
        self.assertEqual(
            'Coord: Codex (gpt-6.2-sol) · Builder: Claude (claude-sonnet-custom) · Rev: Agy (gemini-4-neon-high) · Bugs: Claude (opus)',
            providers.header_summary(roles),
        )

    def test_multiline_clarification_and_resume_same_job(self):
        self.run_keys('\x1b[200~Un jeu rapide\n\n.\nsur le web.\x1b[201~\r\x03')
        (job,) = self.factory.store.list()
        self.factory.store.record(
            job['id'], 'question', 'Quelle mécanique ?', state='clarify', plan='{"question":"Quelle mécanique ?"}'
        )
        launch = self.run_keys('Une cible\x1b[27;2;13~au toucher\r\x03')
        self.assertEqual('run', launch.call_args.args[1])
        self.assertEqual(1, len(self.factory.store.list()))
        row = self.factory.store.job(job['id'])
        self.assertEqual('Un jeu rapide\n\n.\nsur le web.', row['request'])
        self.assertEqual(
            ['Une cible\nau toucher'],
            [e['detail'] for e in self.factory.store.events(job['id']) if e['kind'] == 'answer'],
        )

    def test_shift_enter_edits_at_the_cursor_without_sending(self):
        for index, newline in enumerate(('\x1b[13;2u', '\x1b[27;2;13~', '\x1b\r', '\n')):
            with self.subTest(newline=repr(newline)):
                draft = 'AvantAprès' + '\x1b[D' * len('Après') + newline
                self.run_keys(draft + '\x03').assert_not_called()
                launch = self.run_keys(draft + '\r\x03')
                self.assertEqual(1, launch.call_count)
                job = self.factory.store.list()[0]['id']
                self.assertEqual('Avant\nAprès', self.factory.store.job(job)['request'])
                followups = [e['detail'] for e in self.factory.store.events(job) if e['kind'] == 'chat_user']
                self.assertEqual(['Avant\nAprès'] * index, followups)

    def test_can_select_existing_repo_from_outside_and_leave(self):
        self.factory.register('pilot', self.repo, [['true']])
        with chdir(self.root), patch('builtins.input', return_value=str(self.repo)), terminal_input('\x03'):
            self.assertEqual(0, welcome(self.factory))
        self.assertEqual([], self.factory.store.list())

    def test_empty_submit_and_cancel_leave_no_new_project(self):
        self.run_keys('\x13\x03')
        self.assertEqual([], self.factory.store.projects_for_repo(self.repo))

    def test_select_project_and_start_second_job(self):
        self.factory.register('app', self.repo)
        self.factory.register('game', self.repo)
        self.run_keys('/projet\r\x1b[B\rChanger le score\x13/new\rAjouter un joueur\x13\x03')
        self.assertEqual(['game', 'game'], [r['project'] for r in self.factory.store.list()])

    def test_preserve_existing_name_and_draft_on_registration_error(self):
        other = self.root / 'other'
        git(self.root, 'clone', self.repo, other)
        self.factory.register('test', other)
        self.run_keys('Ajouter un score\x13\x1b[13;2u/projet\r\x01\x0bmon-jeu\r\x13\x03')
        (job,) = self.factory.store.list()
        self.assertEqual(
            ('mon-jeu', 'Ajouter un score'), (job['project'], self.factory.store.job(job['id'])['request'])
        )
        self.assertEqual(str(other.resolve()), self.factory.store.profile('test')['repo'])

    def test_reopening_after_completion_starts_a_new_request(self):
        self.run_keys('Première demande\x13\x03')
        (job,) = self.factory.store.list()
        self.factory.store.record(job['id'], 'verified', 'abc', state='verified')
        self.run_keys('Deuxième demande\x13\x03')
        self.assertEqual(2, len(self.factory.store.list()))

    def test_batch_confirmation_pins_each_pr_and_cancel_has_no_effect(self):
        desk = Desk(self.factory, self.repo.resolve())
        desk.slug = 'test/demo'
        desk.prs = [
            dict(number=n, title=f'Change {n}', base='dev', draft=True, head=str(n) * 40, url='') for n in (2, 3)
        ]
        with (
            patch('softwarefactory.desk_tasks.launch') as launch,
            patch('softwarefactory.pull_inbox.list_open', return_value=desk.prs),
        ):
            with terminal_input('/merge-agent 2 3\r\x03\x03'):
                Workspace(desk).run()
            self.assertEqual([], merge_queue.entries(desk.store, desk.slug))
            with terminal_input('/merge-agent 3 2\r\r\x03\x03'):
                Workspace(desk).run()
            rows = merge_queue.entries(desk.store, desk.slug)
            self.assertEqual(
                [(3, '3' * 40, 'agent'), (2, '2' * 40, 'agent')],
                [(r['number'], r['head'], r['mode']) for r in rows],
            )
            launch.assert_called_once_with(desk.store, 'merge', desk.repo, desk.slug)

    def test_activity_animates_in_the_workspace_then_hides_without_losing_the_draft(self):
        self.factory.register('test', self.repo)
        store = self.factory.store
        job = self.factory.submit('test', 'Changer le panier', 'demo')
        frames = set()
        disappeared = []
        with store.claim(job), create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            store.record(job, 'running', '1', state='running')
            store.record(job, 'worker_started', 'panier')
            workspace = Workspace(Desk(self.factory, self.repo.resolve()))
            workspace.editor.text = 'Brouillon'

            def inspect(app):
                if app.is_done:
                    return
                screen = app.renderer.last_rendered_screen
                line = ''.join(screen.data_buffer[0][x].char for x in range(app.output.get_size().columns))
                if 'Agent · panier' in line:
                    frames.add(line[0])
                    if len(frames) == 2:
                        store.record(job, 'verified', 'abc', state='verified')
                elif len(frames) >= 2:
                    disappeared.append(True)
                    app.exit()

            workspace.app.after_render += inspect
            workspace.app.pre_run_callables.append(lambda: workspace.app.loop.call_later(4, workspace.app.exit))
            workspace.run()
            self.assertTrue(disappeared)
            self.assertTrue(workspace.app.layout.has_focus(workspace.editor))
            self.assertEqual('Brouillon', workspace.editor.text)

    def test_slash_menu_reacts_to_slash_filters_and_executes_without_envoyer_or_pr_inbox(self):
        desk = Desk(self.factory, self.repo.resolve())
        desk.slug = 'test/demo'
        desk.prs = [dict(number=7, title='Améliorer UI', base='dev', draft=False, head='7' * 40, url='')]
        workspace = Workspace(desk)
        self.assertFalse(workspace._slash_visible())
        self.assertNotIn('/new', workspace._footer_text())
        self.assertNotIn('/settings', workspace._footer_text())

        # Typing '/' opens all commands immediately (no /prs or direct /merge)
        workspace.editor.text = '/'
        workspace.editor.buffer.cursor_position = 1
        self.assertTrue(workspace._slash_visible())
        self.assertEqual([cmd for cmd, _, _ in workspace._slash_matches()], [
            '/settings', '/agents', '/demandes', '/projet', '/new', '/reprendre', '/merge-agent', '/modifier', '/qa', '/ideas', '/unblock', '/pause', '/auto-merge', '/allocation', '/bug'
        ])

        # Filtering with '/p' narrows to /projet and /pause, and Tab completes /projet
        workspace.editor.text = '/p'
        workspace.editor.buffer.cursor_position = 2
        self.assertEqual(['/projet', '/pause'], [cmd for cmd, _, _ in workspace._slash_matches()])
        workspace._complete_slash()
        self.assertEqual('/projet', workspace.editor.text)

        # Escape dismisses menu without deleting typed text; typing '/m' completes '/merge-agent '
        workspace._dismiss_slash()
        self.assertFalse(workspace._slash_visible())
        workspace.editor.text = '/m'
        workspace.editor.buffer.cursor_position = 2
        self.assertTrue(workspace._slash_visible())
        workspace._activate_slash_selection()
        self.assertEqual('/merge-agent ', workspace.editor.text)
        self.assertIn('#7', workspace.notice)

        # End-to-end terminal navigation: '/' -> Down to '/agents' -> Enter opens Agents view; no PR banner or Envoyer
        rendered = []
        with (
            create_pipe_input() as pipe,
            create_app_session(input=pipe, output=DummyOutput()),
        ):
            ws = Workspace(desk)
            sent = False

            def capture(app):
                nonlocal sent
                if app.is_done:
                    return
                screen = app.renderer.last_rendered_screen
                text = '\n'.join(
                    ''.join(screen.data_buffer[y][x].char for x in range(app.output.get_size().columns))
                    for y in range(app.output.get_size().rows)
                )
                rendered.append(text)
                if not sent and '/agents' in text and 'Commandes' in text and ws.page == 'chat':
                    sent = True
                    pipe.send_text('\x1b[B\r')
                elif ws.page == 'agents':
                    app.exit()

            ws.app.after_render += capture
            ws.app.pre_run_callables.append(lambda: pipe.send_text('/'))
            ws.app.pre_run_callables.append(lambda: ws.app.loop.call_later(4, ws.app.exit))
            ws.run()
            self.assertEqual('agents', ws.page)
        joined = '\n'.join(rendered)
        self.assertIn('Commandes', joined)
        self.assertIn('/settings', joined)
        self.assertIn('/merge-agent', joined)
        self.assertNotIn('Envoyer', joined)
        self.assertNotIn('PR à regarder', joined)
        self.assertNotIn('< PR >', joined)
        self.assertNotIn('SoftwareFactory  /', joined)
        self.assertNotIn('< Coordinateur >', joined)
        self.assertNotIn('< Agents >', joined)
        self.assertNotIn('< Réglages >', joined)

    def test_reprendre_command_resumes_failed_job_with_and_without_note(self):
        self.factory.register('test', self.repo, attempts=1)
        job = self.factory.submit('test', 'Landing marketing', 'failed-job')
        self.factory.store.record(
            job, 'failed', 'Erreur capture', state='failed', attempt=1, candidate='a' * 40,
            plan=json.dumps({'tasks': [{'id': 'ui', 'instructions': 'x', 'files': ['a'], 'depends_on': []}],
                             'criteria': ['ok'], 'proofs': [], 'checks': [['true']]}),
        )
        desk = Desk(self.factory, self.repo.resolve())
        desk.job = job
        with patch('softwarefactory.desk_tasks.launch') as launch, terminal_input('/reprendre\r\x03'):
            Workspace(desk).run()
        self.assertEqual('verify_resume', self.factory.store.job(job)['state'])
        launch.assert_called_once_with(self.factory.store, 'run', job)

        self.factory.store.record(job, 'failed', 'Encore bloqué', state='failed')
        with patch('softwarefactory.desk_tasks.launch') as launch, terminal_input('/reprendre Corrige le titre\r\x03'):
            Workspace(desk).run()
        row = self.factory.store.job(job)
        self.assertEqual(('retry', 'Corrige le titre'), (row['state'], row['feedback']))
        launch.assert_called_once_with(self.factory.store, 'run', job)

    def test_qa_and_bug_slash_commands_launch_background_tasks(self):
        desk = Desk(self.factory, self.repo.resolve())
        with patch('softwarefactory.desk_tasks.launch') as launch, terminal_input('/qa\r\x03'):
            Workspace(desk).run()
        launch.assert_called_once_with(self.factory.store, 'qa', 'test')

        with patch('softwarefactory.desk_tasks.launch') as launch, terminal_input('/bug Filtre cassé au reload\r\x03'):
            Workspace(desk).run()
        launch.assert_called_once_with(self.factory.store, 'run', desk.job)
        row = self.factory.store.job(desk.job)
        self.assertIn('Filtre cassé au reload', row['request'])
        self.assertIn('baseline', row['request'])

    def test_non_interactive_no_arguments_prints_help_without_store(self):
        home = self.root / 'unused'
        proc = subprocess.run(
            [sys.executable, '-m', 'softwarefactory', '--home', str(home)],
            input='',
            text=True,
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn('submit', proc.stdout)
        self.assertEqual('', proc.stderr)
        self.assertFalse(home.exists())

    def test_main_opens_welcome_when_both_streams_are_terminals(self):
        with (
            patch('sys.argv', ['sfactory']),
            patch('sys.stdin.isatty', return_value=True),
            patch('sys.stdout.isatty', return_value=True),
            patch('softwarefactory.cli.Factory', return_value=self.factory),
            patch('softwarefactory.cli.welcome', return_value=0) as opened,
        ):
            self.assertEqual(0, main())
        opened.assert_called_once_with(self.factory)
