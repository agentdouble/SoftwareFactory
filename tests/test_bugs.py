import json
import sys
import tempfile
import unittest
from pathlib import Path

from softwarefactory import Factory, bugs
from softwarefactory.cli import dispatch, parser
from softwarefactory.process import git


class BugsAndMetricsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'dev')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        (self.repo / 'prefs.py').write_text("def load():\n    return 'default'\n")
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')

    def test_report_escaped_bug_verifies_repro_injects_guardrail_and_computes_metrics(self):
        captured_prompts = []

        class FixTeam:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                captured_prompts.append((role, prompt))
                if role == 'coordinator':
                    return dict(
                        question='',
                        criteria=['load() retourne compact'],
                        tasks=[dict(id='prefs', instructions='Retourner compact', files=['prefs.py'], depends_on=[])],
                        proofs=[dict(
                            id='prefs-compact', criterion='load() retourne compact', owner='prefs',
                            command=[sys.executable, '-c', "import prefs; print('SFACTORY_OBSERVED', prefs.load())"],
                            test_files=[], steps=['Appeler prefs.load()'], expected='compact', baseline='default',
                        )],
                        recreated_journeys=[], checks=[[sys.executable, '-c', "import prefs; assert prefs.load() == 'compact'"]],
                    )
                if role == 'worker':
                    (cwd / 'prefs.py').write_text("def load():\n    return 'compact'\n")
                    return 'ok'
                return dict(results=[dict(criterion='load() retourne compact', passed=True, evidence='compact observé')], findings=[])

        factory = Factory(self.root / 'state', FixTeam())
        factory.register('prefs', self.repo, attempts=2)

        # Report an escaped bug with an executable repro command via CLI dispatch
        cli = parser()
        args = cli.parse_args([
            'bug', 'report', 'prefs', 'Préférence perdue au rechargement',
            '--observed', 'load() renvoie default',
            '--expected', 'load() renvoie compact',
            '--severity', 'high',
            '--category', 'regression',
            '--file', 'prefs.py',
            '--repro', f"{sys.executable} -c \"import prefs; assert prefs.load() == 'compact'\"",
            '--guardrail', 'Toujours tester la persistance après redémarrage',
            '--run',
        ])
        res = dispatch(factory, args)
        self.assertTrue(res['repro_check']['reproduced'])
        self.assertEqual('verified', res['job']['state'], res['job']['feedback'])
        self.assertEqual('fixed', res['bug']['status'])
        self.assertTrue(res['bug']['escaped'])

        # Coordinator received the guardrail in project_bugs
        coord_prompt = next(p for r, p in captured_prompts if r == 'coordinator')
        self.assertIn('Toujours tester la persistance après redémarrage', coord_prompt)

        # Record a second bug caught by SF and verify metrics calculation
        bugs.record_bug(
            factory.store, 'prefs', factory.store.profile('prefs'),
            source='review', severity='high', category='edge-case',
            title='Entrée vide non gérée', escaped=False, status='fixed',
        )
        # Deduplication: reporting same open bug twice does not duplicate
        open1 = bugs.record_bug(
            factory.store, 'prefs', factory.store.profile('prefs'),
            source='qa', severity='medium', category='logic', title='Bug ouvert', escaped=False,
        )
        open2 = bugs.record_bug(
            factory.store, 'prefs', factory.store.profile('prefs'),
            source='qa', severity='critical', category='logic', title='Bug ouvert', escaped=False,
        )
        self.assertEqual(open1['id'], open2['id'])
        self.assertEqual('critical', open2['severity'])

        resolved = dispatch(factory, cli.parse_args([
            'bug', 'resolve', open1['id'], '--guardrail', 'Valider les entrées nulles',
        ]))
        self.assertEqual('fixed', resolved['status'])
        self.assertEqual('Valider les entrées nulles', resolved['guardrail'])

        all_bugs = dispatch(factory, cli.parse_args(['bug', 'list', 'prefs', '--status', 'all']))
        self.assertEqual(3, len(all_bugs))

        stats = dispatch(factory, cli.parse_args(['metrics', 'prefs']))
        # 2 caught by SF out of 3 total bugs -> 66.7% detection rate
        self.assertEqual(3, stats['bugs']['total'])
        self.assertEqual(2, stats['bugs']['caught_by_sf'])
        self.assertEqual(1, stats['bugs']['escaped_to_human'])
        self.assertEqual(66.7, stats['bugs']['detection_rate'])
        self.assertEqual(2, stats['bugs']['guardrails_count'])
        self.assertEqual(1, stats['proofs']['baseline_runs'])
        self.assertEqual(0.0, stats['proofs']['inconclusive_rate'])
        self.assertEqual(1, stats['project_memory_journeys'])


if __name__ == '__main__':
    unittest.main()
