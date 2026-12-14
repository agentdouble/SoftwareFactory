import io
import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from softwarefactory import cli, desk_tasks, kanban_launchd, rpc
from softwarefactory.engine import Factory
from softwarefactory.process import git


def _init_git_repo(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    git(path, 'init', '--initial-branch=dev')
    git(path, 'config', 'user.email', 'test@example.com')
    git(path, 'config', 'user.name', 'Test')
    (path / 'README.md').write_text('# Demo\n', encoding='utf-8')
    git(path, 'add', 'README.md')
    git(path, 'commit', '-m', 'init')


class TestRPCAndLaunchdHardening(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='sf-rpc-test-')
        self.root = Path(self.tmp.name)
        self.home = self.root / 'sf-home'
        self.repo = self.root / 'demo-repo'
        _init_git_repo(self.repo)
        self.factory = Factory(self.home)
        self.factory.register('demo', str(self.repo))

    def tearDown(self):
        self.tmp.cleanup()

    def test_overview_returns_complete_schema(self):
        data = rpc.invoke(self.factory, 'overview', {})
        self.assertEqual(data['schema_version'], rpc.SCHEMA_VERSION)
        self.assertEqual(data['sf_home'], str(self.home.resolve()))
        self.assertIn('service', data)
        self.assertIn('pause', data)
        self.assertIn('auto_merge', data)
        self.assertIn('allocation', data)
        self.assertIn('roles', data)
        self.assertIn('unblock_policy', data)
        self.assertIn('metrics', data)
        self.assertEqual(len(data['projects']), 1)
        self.assertEqual(data['projects'][0]['name'], 'demo')
        self.assertEqual(data['projects'][0]['repo'], str(self.repo.resolve()))

    def test_policies_roundtrip(self):
        res_roles = rpc.invoke(
            self.factory,
            'policy.roles.set',
            {'role': 'reviewer', 'provider': 'claude', 'effort': 'high', 'model': 'opus'},
        )
        self.assertEqual(res_roles['roles']['reviewer']['provider'], 'claude')
        self.assertEqual(res_roles['roles']['reviewer']['model'], 'opus')

        res_alloc = rpc.invoke(
            self.factory,
            'policy.allocation.set',
            {'tasks': 5, 'tasks_per_project': 2, 'workers': 3, 'unblockers': 2, 'dispatch': False},
        )
        self.assertEqual(res_alloc['tasks'], 5)
        self.assertEqual(res_alloc['tasks_per_project'], 2)
        self.assertEqual(res_alloc['workers'], 3)
        self.assertEqual(res_alloc['unblockers'], 2)

        res_ideas = rpc.invoke(
            self.factory,
            'policy.ideas.set',
            {'project': 'demo', 'enabled': True, 'max_ideas': 6, 'guidance': 'Tests et UX'},
        )
        self.assertTrue(res_ideas['enabled'])
        self.assertEqual(res_ideas['max_ideas'], 6)
        self.assertEqual(res_ideas['guidance'], 'Tests et UX')

        res_unblock = rpc.invoke(
            self.factory,
            'policy.unblock.set',
            {'enabled': True, 'auto_fix_sf': False, 'max_attempts_per_job': 3, 'cooldown_seconds': 60, 'max_parallel': 2},
        )
        self.assertTrue(res_unblock['enabled'])
        self.assertFalse(res_unblock['auto_fix_sf'])
        self.assertEqual(res_unblock['max_attempts_per_job'], 3)
        self.assertEqual(res_unblock['cooldown_seconds'], 60)
        self.assertEqual(res_unblock['max_parallel'], 2)

        res_qa = rpc.invoke(
            self.factory,
            'policy.qa.set',
            {'project': 'demo', 'bug_hunt': True, 'web_health': False},
        )
        self.assertTrue(res_qa['bug_hunt'])
        self.assertFalse(res_qa['web_health'])

        res_am = rpc.invoke(
            self.factory,
            'policy.auto_merge.set',
            {'project': 'demo', 'enabled': True, 'dispatch': False},
        )
        self.assertIn('demo', res_am['projects'])

        res_pause = rpc.invoke(
            self.factory,
            'policy.pause.set',
            {'project': 'demo', 'paused': True, 'reason': 'maintenance', 'stop': False},
        )
        self.assertIn('demo', res_pause['projects'])

        ov = rpc.invoke(self.factory, 'overview', {})
        proj = ov['projects'][0]
        self.assertTrue(proj['ideas']['enabled'])
        self.assertTrue(proj['bug_hunt'])
        self.assertFalse(proj['web_health'])
        self.assertTrue(proj['auto_merge'])
        self.assertTrue(proj['paused'])

        rpc.invoke(self.factory, 'policy.pause.set', {'project': 'demo', 'paused': False})
        rpc.invoke(self.factory, 'policy.auto_merge.set', {'project': 'demo', 'enabled': False})
        ov2 = rpc.invoke(self.factory, 'overview', {})
        self.assertFalse(ov2['projects'][0]['paused'])
        self.assertFalse(ov2['projects'][0]['auto_merge'])

    def test_jobs_bugs_memory_design_and_async_launches(self):
        with mock.patch.object(desk_tasks, 'launch') as mock_launch:
            submitted = rpc.invoke(
                self.factory,
                'job.submit',
                {'project': 'demo', 'request': 'Ajouter un test de fumée', 'run': True},
            )
            self.assertTrue(submitted['launched'])
            mock_launch.assert_called_once_with(self.factory.store, 'run', submitted['id'])

        listing = rpc.invoke(self.factory, 'job.list', {'project': 'demo'})
        self.assertEqual(len(listing['jobs']), 1)
        self.assertEqual(listing['jobs'][0]['id'], submitted['id'])

        detail = rpc.invoke(self.factory, 'job.detail', {'job_id': submitted['id']})
        self.assertEqual(detail['id'], submitted['id'])
        self.assertIn('unblock_runs', detail)

        reported = rpc.invoke(
            self.factory,
            'bugs.report',
            {
                'project': 'demo',
                'title': 'Bouton cassé',
                'observed': 'Rien ne se passe au clic',
                'expected': 'Ouvre la fenêtre',
                'severity': 'high',
                'category': 'ui-runtime',
                'guardrail': 'Toujours brancher target et action',
                'submit_job': False,
                'run': False,
            },
        )
        bug_id = reported['bug']['id']
        listed_bugs = rpc.invoke(self.factory, 'bugs.list', {'project': 'demo', 'status': 'open'})
        self.assertEqual(len(listed_bugs['bugs']), 1)
        self.assertEqual(listed_bugs['bugs'][0]['id'], bug_id)

        resolved = rpc.invoke(
            self.factory,
            'bugs.resolve',
            {'bug_id': bug_id, 'status': 'fixed', 'guardrail': 'Tester le clic dans XCTest'},
        )
        self.assertEqual(resolved['status'], 'fixed')
        self.assertEqual(resolved['guardrail'], 'Tester le clic dans XCTest')

        mem = rpc.invoke(self.factory, 'memory.list', {'project': 'demo'})
        self.assertEqual(mem['project'], 'demo')
        self.assertEqual(mem['journeys'], [])

        des = rpc.invoke(self.factory, 'design.show', {'project': 'demo'})
        self.assertFalse(des['configured'])

        with mock.patch.object(desk_tasks, 'launch') as mock_launch:
            qa_res = rpc.invoke(
                self.factory,
                'qa.run',
                {'project': 'demo', 'static_only': True, 'create_kanban': True, 'async': True},
            )
            self.assertTrue(qa_res['launched'])
            self.assertEqual(mock_launch.call_args.args[1], 'qa')
            self.assertEqual(mock_launch.call_args.args[2], 'demo')

        with mock.patch.object(desk_tasks, 'launch') as mock_launch:
            ub_res = rpc.invoke(
                self.factory,
                'unblock.run',
                {'job_id': submitted['id'], 'force': True, 'async': True},
            )
            self.assertTrue(ub_res['launched'])
            self.assertEqual(mock_launch.call_args.args[1], 'unblock')
            self.assertEqual(mock_launch.call_args.args[2], submitted['id'])

    def test_cli_rpc_stdin_and_unknown_method(self):
        root = cli.parser()
        args = root.parse_args(['--home', str(self.home), 'rpc', 'job.list', '--stdin'])
        with mock.patch.object(cli.sys, 'stdin', io.StringIO('{"project":"demo"}')):
            with mock.patch.object(rpc.sys, 'stdin', io.StringIO('{"project":"demo"}')):
                out = cli.dispatch(self.factory, args)
        self.assertTrue(out['ok'])
        self.assertEqual(out['schema_version'], rpc.SCHEMA_VERSION)
        self.assertEqual(out['method'], 'job.list')
        self.assertEqual(out['data']['jobs'], [])

        with self.assertRaises(rpc.FactoryError):
            rpc.invoke(self.factory, 'nope.method', {})

    def test_launchd_install_preserves_agy_file_token_env(self):
        plist_dir = self.root / 'LaunchAgents'
        log_dir = self.root / 'Logs'
        board_file = self.root / 'kanban.json'
        plist_dir.mkdir(parents=True, exist_ok=True)
        existing = kanban_launchd.plist_path(plist_dir)
        existing.write_bytes(
            plistlib.dumps(
                {
                    'Label': kanban_launchd.LABEL,
                    'EnvironmentVariables': {
                        'AGY_CLI_FORCE_FILE_TOKEN_STORAGE': '1',
                        'CUSTOM_VAR': 'keep-me',
                    },
                },
                fmt=plistlib.FMT_XML,
            )
        )
        with mock.patch('softwarefactory.kanban_launchd.sys.platform', 'darwin'), \
             mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('AGY_CLI_FORCE_FILE_TOKEN_STORAGE', None)
            kanban_launchd.install(
                self.factory.store,
                kanban_file=board_file,
                plist_dir=plist_dir,
                log_dir=log_dir,
                load=False,
            )
        written = plistlib.loads(existing.read_bytes())
        env = written['EnvironmentVariables']
        self.assertEqual(env['AGY_CLI_FORCE_FILE_TOKEN_STORAGE'], '1')
        self.assertEqual(env['CUSTOM_VAR'], 'keep-me')
        self.assertIn('PATH', env)

        # Also check env fallback when no existing plist
        existing.unlink()
        with mock.patch('softwarefactory.kanban_launchd.sys.platform', 'darwin'), \
             mock.patch.dict(os.environ, {'AGY_CLI_FORCE_FILE_TOKEN_STORAGE': '1'}, clear=False):
            kanban_launchd.install(
                self.factory.store,
                kanban_file=board_file,
                plist_dir=plist_dir,
                log_dir=log_dir,
                load=False,
            )
        written2 = plistlib.loads(existing.read_bytes())
        self.assertEqual(written2['EnvironmentVariables']['AGY_CLI_FORCE_FILE_TOKEN_STORAGE'], '1')

    def test_service_stop_and_launch_rpc_and_cli(self):
        from softwarefactory import kanban_launchd
        from softwarefactory.cli import dispatch, parser

        plist_dir = Path(self.tmp.name) / 'LaunchAgents'
        log_dir = Path(self.tmp.name) / 'Logs'
        board_file = Path(self.tmp.name) / 'kanban.json'
        with mock.patch('softwarefactory.kanban_launchd.sys.platform', 'darwin'):
            kanban_launchd.install(
                self.factory.store,
                kanban_file=board_file,
                plist_dir=plist_dir,
                log_dir=log_dir,
                load=False,
            )

        calls = []

        def fake_launchctl(*args, check=False):
            calls.append(args)
            return mock.Mock(returncode=0, stdout='', stderr='')

        with mock.patch('softwarefactory.kanban_launchd.sys.platform', 'darwin'), \
             mock.patch('softwarefactory.kanban_launchd._launchctl', side_effect=fake_launchctl), \
             mock.patch('softwarefactory.kanban_launchd.is_loaded', side_effect=[False, False, True, True]), \
             mock.patch('softwarefactory.kanban_launchd.pause.stop_active', return_value={'stopped_pids': [4242], 'paused_jobs': ['j1'], 'requeued_merges': []}) as stop_mock:
            stopped = kanban_launchd.stop(self.factory.store, plist_dir=plist_dir)
            self.assertEqual(stopped['stopped_pids'], [4242])
            self.assertEqual(stopped['paused_jobs'], ['j1'])
            self.assertTrue(stopped['plist_installed'])
            self.assertEqual(calls[0][0], 'bootout')
            stop_mock.assert_called_once()

            started = kanban_launchd.start(self.factory.store, plist_dir=plist_dir)
            self.assertTrue(started['loaded'])
            self.assertEqual([c[0] for c in calls[1:]], ['bootstrap', 'kickstart'])

        with mock.patch('softwarefactory.kanban_launchd.stop', return_value={'loaded': False, 'stopped_pids': []}) as rpc_stop, \
             mock.patch('softwarefactory.kanban_launchd.start', return_value={'loaded': True}) as rpc_start:
            res_stop = rpc.invoke(self.factory, 'service.stop', {})
            self.assertFalse(res_stop['loaded'])
            rpc_stop.assert_called_once()

            res_start = rpc.invoke(self.factory, 'service.start', {})
            self.assertTrue(res_start['loaded'])
            res_launch = rpc.invoke(self.factory, 'service.launch', {})
            self.assertTrue(res_launch['loaded'])
            self.assertEqual(rpc_start.call_count, 2)

            p = parser()
            dispatch(self.factory, p.parse_args(['stop']))
            dispatch(self.factory, p.parse_args(['launch']))
            self.assertEqual(rpc_stop.call_count, 2)
            self.assertEqual(rpc_start.call_count, 3)


if __name__ == '__main__':
    unittest.main()
