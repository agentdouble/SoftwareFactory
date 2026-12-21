import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory, bugs, kanban, qa
from softwarefactory.cli import dispatch, parser
from softwarefactory.process import git


class ProactiveQATest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'dev')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        (self.repo / 'app.py').write_text("def status():\n    return 'ok'\n\ndef parse(x):\n    return int(x)\n")
        (self.repo / 'index.html').write_text(
            '<!doctype html><main><h1>Demo</h1><a href="/sub.html">Sous-page</a></main>\n'
        )
        (self.repo / 'sub.html').write_text('<!doctype html><main><h1>OK</h1></main>\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')

    def test_qa_detects_regression_memory_check_web_crawl_and_confirmed_agent_bug_and_delegates(self):
        class SeedTeam:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                if role == 'coordinator':
                    return dict(
                        question='',
                        criteria=['status() retourne ready'],
                        tasks=[dict(id='st', instructions='status ready', files=['app.py'], depends_on=[])],
                        proofs=[dict(
                            id='status-ready', criterion='status() retourne ready', owner='st',
                            command=[sys.executable, '-c', "import app; print('SFACTORY_OBSERVED', app.status())"],
                            test_files=[], steps=['Vérifier status()'], expected='ready', baseline=None,
                        )],
                        recreated_journeys=[], checks=[['true']],
                    )
                if role == 'worker':
                    (cwd / 'app.py').write_text("def status():\n    return 'ready'\n\ndef parse(x):\n    return int(x)\n")
                    return 'ok'
                if role == 'qa-auditor':
                    return dict(
                        summary='parse("") plante sans gestion d’erreur',
                        findings=[
                            dict(
                                severity='high', category='edge-case', file='app.py',
                                title='parse échoue sur chaîne vide',
                                detail='parse("") lève ValueError',
                                reproduction='parse("")',
                                repro_command=[sys.executable, '-c', 'import app; app.parse("")'],
                            ),
                            dict(
                                severity='critical', category='logic', file='app.py',
                                title='Faux bug imaginaire QA',
                                detail='N’existe pas',
                                reproduction='parse("42")',
                                repro_command=[sys.executable, '-c', 'import app; assert app.parse("42") == 42'],
                            ),
                        ],
                    )
                return dict(results=[dict(criterion='status() retourne ready', passed=True, evidence='ready')], findings=[])

        factory = Factory(self.root / 'state', SeedTeam())
        factory.register('demo', self.repo, checks=[[sys.executable, '-c', "import app; assert app.status() == 'ready'"]])
        # Seed project memory with a verified journey
        first = factory.run(factory.submit('demo', 'Passer status à ready', 'seed-1'))
        self.assertEqual('verified', first['state'], first['feedback'])
        branch = factory.approve(first['id'], first['candidate'])
        git(self.repo, 'merge', '--ff-only', branch)

        # Now silently break BOTH status() AND the linked subpage directly on dev!
        (self.repo / 'app.py').write_text("def status():\n    return 'broken'\n\ndef parse(x):\n    return int(x)\n")
        (self.repo / 'sub.html').write_text('<!doctype html><main><h1>Crash</h1></main><script>undefCrash();</script>\n')
        git(self.repo, 'commit', '-am', 'silent regressions')

        # Configure Mimpli Kanban board file
        board = self.root / 'kanban.json'
        kanban.configure(factory.store, board)

        # Run proactive QA with --create-jobs, --create-kanban, and --create-issues (mocked gh)
        cli = parser()
        created_gh = []

        def fake_gh(args, repo):
            if args[:2] == ['issue', 'list']:
                return subprocess.CompletedProcess(['gh', *args], 0, stdout='[]', stderr='')
            created_gh.append(args)
            return subprocess.CompletedProcess(
                ['gh', *args], 0, stdout=f'https://github.com/test/demo/issues/{len(created_gh)}\n', stderr=''
            )

        with (
            patch('softwarefactory.qa.origin', return_value=(str(self.repo), 'test/demo')),
            patch('softwarefactory.qa._run_gh', side_effect=fake_gh),
        ):
            report = dispatch(factory, cli.parse_args([
                'qa', 'run', 'demo', '--create-jobs', '--create-kanban', '--create-issues',
            ]))

        self.assertEqual('failed', report['state'])
        # Found: 1 failing check + 1 broken memory journey + 1 web crawl JS crash (at 390 & 1440) + 1 confirmed agent bug
        titles = [f['title'] for f in report['actionable']]
        self.assertTrue(any('Échec du contrôle projet' in t for t in titles), titles)
        self.assertTrue(any('Régression parcours' in t for t in titles), titles)
        self.assertTrue(any('Exception JS' in t for t in titles), titles)
        self.assertTrue(any('parse échoue sur chaîne vide' in t for t in titles), titles)
        # Hallucinated QA bug was filtered into unconfirmed and NOT filed as an open bug
        self.assertEqual(1, len(report['unconfirmed']))
        self.assertFalse(any('Faux bug imaginaire' in b['title'] for b in bugs.list_bugs(factory.store, 'demo', status='all')))
        # Actionable bugs created SF jobs, Kanban tickets, and GitHub issues
        self.assertGreaterEqual(len(report['created_jobs']), 4)
        self.assertGreaterEqual(len(created_gh), 4)
        tickets = json.loads(board.read_text())['tickets']
        self.assertGreaterEqual(len(tickets), 4)

        # Re-running QA deduplicates bugs & does NOT create duplicate SF jobs!
        with (
            patch('softwarefactory.qa.origin', return_value=(str(self.repo), 'test/demo')),
            patch('softwarefactory.qa._run_gh', side_effect=fake_gh),
        ):
            second = dispatch(factory, cli.parse_args(['qa', 'run', 'demo', '--create-jobs']))
        self.assertEqual([], second['created_jobs'])

        # If a bug is resolved and regresses later, QA creates a fresh bug + job cleanly
        for b in bugs.list_bugs(factory.store, 'demo', status='all'):
            bugs.resolve_bug(factory.store, b['id'])
        with (
            patch('softwarefactory.qa.origin', return_value=(str(self.repo), 'test/demo')),
            patch('softwarefactory.qa._run_gh', side_effect=fake_gh),
        ):
            reopened = dispatch(factory, cli.parse_args(['qa', 'run', 'demo', '--create-kanban']))
        self.assertGreaterEqual(len(reopened['created_jobs']), 4)
        self.assertGreaterEqual(len(reopened['kanban_tickets']), 4)

        # qa list, qa show, qa policy
        runs = dispatch(factory, cli.parse_args(['qa', 'list', 'demo']))
        self.assertEqual(3, len(runs))
        loaded = dispatch(factory, cli.parse_args(['qa', 'show', report['id']]))
        self.assertEqual(report['id'], loaded['id'])
        pol = dispatch(factory, cli.parse_args(['qa', 'policy', 'demo', '--bug-hunt', 'on', '--web-health', 'off']))
        self.assertEqual({'project': 'demo', 'bug_hunt': True, 'web_health': False}, pol)

    def test_clean_repo_passes_static_qa(self):
        factory = Factory(self.root / 'state-clean')
        factory.register('clean', self.repo, checks=[[sys.executable, '-c', "import app; assert app.status() == 'ok'"]])
        report = qa.run_audit(factory, 'clean', static_only=True, explore=True)
        self.assertEqual('passed', report['state'], report.get('actionable'))
        self.assertEqual([], report['actionable'])


if __name__ == '__main__':
    unittest.main()
