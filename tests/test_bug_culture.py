import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory, FactoryError, bugs, pull_inbox
from softwarefactory.process import git


class BugCultureTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'dev')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        (self.repo / 'calc.py').write_text('def divide(a, b):\n    return a / b\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')

    def test_reviewer_high_finding_blocks_and_repairs_even_when_all_criteria_pass(self):
        class AdversarialReviewTeam:
            def __init__(self):
                self.writes = 0
                self.reviews = 0
                self.prompts = []

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                self.prompts.append((role, prompt))
                if role == 'coordinator':
                    return dict(
                        question='',
                        criteria=['divide(10, 2) retourne 5.0'],
                        tasks=[dict(id='calc', instructions='Ajouter safe divide', files=['calc.py'], depends_on=[])],
                        proofs=[dict(
                            id='basic', criterion='divide(10, 2) retourne 5.0', owner='calc',
                            command=[sys.executable, '-c', "from calc import divide; print('SFACTORY_OBSERVED', divide(10, 2))"],
                            test_files=[], steps=['Appeler divide(10, 2)'], expected='5.0', baseline=None,
                        )],
                        recreated_journeys=[], checks=[[sys.executable, '-c', 'import calc; assert calc.divide(10, 2) == 5.0']],
                    )
                if role == 'worker':
                    self.writes += 1
                    if self.writes == 1:
                        (cwd / 'calc.py').write_text('def divide(a, b):\n    return a / b\n')
                    else:
                        (cwd / 'calc.py').write_text('def divide(a, b):\n    return 0.0 if b == 0 else a / b\n')
                    return 'ok'
                if role == 'diagnostician':
                    return dict(tasks=['calc'], reason='Gérer la division par zéro')
                self.reviews += 1
                if self.reviews == 1:
                    # Criterion passes, but adversarial finding detects crash on b == 0
                    return dict(
                        results=[dict(criterion='divide(10, 2) retourne 5.0', passed=True, evidence='5.0 observé')],
                        findings=[dict(
                            severity='high', category='edge-case', file='calc.py',
                            title='ZeroDivisionError quand b vaut 0',
                            detail='divide(10, 0) lève ZeroDivisionError au lieu de gérer le cas limite',
                            reproduction='python3 -c "from calc import divide; divide(10, 0)"',
                        )],
                    )
                return dict(
                    results=[dict(criterion='divide(10, 2) retourne 5.0', passed=True, evidence='5.0 observé')],
                    findings=[dict(
                        severity='low', category='missing-test', file='calc.py',
                        title='Ajouter un test de précision flottante',
                        detail='Couverture de précision souhaitable',
                        reproduction='divide(1, 3)',
                    )],
                )

        team = AdversarialReviewTeam()
        factory = Factory(self.root / 'state', team)
        factory.register('calc', self.repo, attempts=2)
        result = factory.run(factory.submit('calc', 'Sécuriser la division', 'rev-1'))
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual((2, 2), (team.writes, team.reviews))
        self.assertEqual(2, len(result['review_findings']))
        # High finding was captured in bugs table and auto-marked fixed once verified
        tracked = bugs.list_bugs(factory.store, 'calc', status='all')
        self.assertTrue(any('ZeroDivisionError' in b['title'] and b['status'] == 'fixed' and not b['escaped'] for b in tracked))
        # Prompts enforce durable testing & adversarial hunting
        coord_prompt = next(p for r, p in team.prompts if r == 'coordinator')
        worker_prompt = next(p for r, p in team.prompts if r == 'worker')
        reviewer_prompt = next(p for r, p in team.prompts if r == 'reviewer')
        self.assertIn('permanent automated tests', coord_prompt)
        self.assertIn('project_bugs', coord_prompt)
        self.assertIn('durable automated tests', worker_prompt)
        self.assertIn('adversarial bug hunter', reviewer_prompt)

    def test_bug_hunter_confirms_executable_repro_and_ignores_hallucinated_probe(self):
        class HunterTeam:
            def __init__(self):
                self.writes = 0
                self.hunts = 0

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                if role == 'coordinator':
                    return dict(
                        question='',
                        criteria=['divide(10, 2) == 5.0'],
                        tasks=[dict(id='calc', instructions='Corriger divide', files=['calc.py'], depends_on=[])],
                        proofs=[dict(
                            id='div', criterion='divide(10, 2) == 5.0', owner='calc',
                            command=[sys.executable, '-c', "from calc import divide; print('SFACTORY_OBSERVED', divide(10, 2))"],
                            test_files=[], steps=['divide(10, 2)'], expected='5.0', baseline=None,
                        )],
                        recreated_journeys=[], checks=[['true']],
                    )
                if role == 'worker':
                    self.writes += 1
                    if self.writes == 1:
                        (cwd / 'calc.py').write_text('def divide(a, b):\n    return a / b\n')
                    else:
                        (cwd / 'calc.py').write_text('def divide(a, b):\n    return None if b == 0 else a / b\n')
                    return 'ok'
                if role == 'diagnostician':
                    return dict(tasks=['calc'], reason='Corriger divide(1, 0)')
                if role == 'bug-hunter':
                    self.hunts += 1
                    if self.hunts == 1:
                        return dict(
                            summary='Crash sur division par zéro',
                            findings=[
                                # Real bug: exits non-zero on divide(1, 0)
                                dict(
                                    severity='medium', category='edge-case', file='calc.py',
                                    title='Crash sur division par zéro',
                                    detail='divide(1, 0) lève ZeroDivisionError',
                                    reproduction='divide(1, 0)',
                                    repro_command=[sys.executable, '-c', 'from calc import divide; divide(1, 0)'],
                                ),
                                # Hallucinated bug: exits 0 silently, must be marked unconfirmed!
                                dict(
                                    severity='critical', category='logic', file='calc.py',
                                    title='Faux bug imaginaire',
                                    detail='Ne se produit pas',
                                    reproduction='divide(4, 2)',
                                    repro_command=[sys.executable, '-c', 'from calc import divide; assert divide(4, 2) == 2.0'],
                                ),
                            ],
                        )
                    # Second hunt: only hallucinated probe that exits 0 -> must PASS!
                    return dict(
                        summary='Aucun bug reproductible',
                        findings=[dict(
                            severity='high', category='logic', file='calc.py',
                            title='Fausse alerte non reproductible',
                            detail='La sonde réussit sans erreur',
                            reproduction='divide(1, 0)',
                            repro_command=[sys.executable, '-c', 'from calc import divide; assert divide(1, 0) is None'],
                        )],
                    )
                return dict(results=[dict(criterion='divide(10, 2) == 5.0', passed=True, evidence='ok')], findings=[])

        team = HunterTeam()
        factory = Factory(self.root / 'state-hunt', team)
        factory.register('calc', self.repo, attempts=2, bug_hunt=True)
        result = factory.run(factory.submit('calc', 'Rendre divide robuste', 'hunt-1'))
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual((2, 2), (team.writes, team.hunts))
        self.assertEqual(['failed', 'passed'], [r['state'] for r in result['bug_hunt']])
        # First hunt confirmed 1 real bug and filtered 1 hallucinated bug
        self.assertEqual(1, len(result['bug_hunt'][0]['blocking']))
        self.assertEqual(1, len(result['bug_hunt'][0]['unconfirmed']))
        self.assertTrue(result['bug_hunt'][0]['blocking'][0]['reproduced'])
        # Second hunt filtered the unconfirmed probe and passed
        self.assertEqual([], result['bug_hunt'][1]['blocking'])
        self.assertEqual(1, len(result['bug_hunt'][1]['unconfirmed']))

    def test_merge_reviewer_rejects_merge_when_critical_finding_reported(self):
        base = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'switch', '-c', 'pr-1')
        (self.repo / 'calc.py').write_text('def divide(a, b):\n    return eval(f"{a}/{b}")\n')
        git(self.repo, 'commit', '-am', 'unsafe')
        head = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'update-ref', 'refs/pull/1/head', head)

        factory = Factory(self.root / 'state-merge')
        factory.register('calc', self.repo)
        item = dict(number=1, slug='test/calc', project='calc', provider='codex', effort='high', model='')
        pr = dict(title='Unsafe divide', head=dict(sha=head), base=dict(sha=base))
        fake_outcome = dict(
            approve=True,
            reason='OK mais faille',
            checks=[['true']],
            findings=[dict(
                severity='critical', category='security', file='calc.py',
                title='Injection via eval()', detail='eval sur des entrées non fiables',
                reproduction='divide("__import__(\'os\')", 1)',
            )],
        )
        with patch('softwarefactory.pull_inbox.providers.adapter') as adapter:
            adapter.return_value.invoke.return_value = fake_outcome
            with (self.root / 'lock').open('a') as lock, self.assertRaisesRegex(FactoryError, 'bugs bloquants'):
                pull_inbox.agent_review(factory.store, self.repo, str(self.repo), item, pr, lock.fileno())


if __name__ == '__main__':
    unittest.main()
