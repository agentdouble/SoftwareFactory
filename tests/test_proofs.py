import json
import shutil
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from softwarefactory import Factory, FactoryError
from softwarefactory.process import git
from softwarefactory.proofs import measure, validate_proofs


class DensityTeam:
    def __init__(self):
        self.calls = Counter()
        self.proofs = [
            self.proof('density', 'Le mode compact persiste', 'preferences', 'compact', 'normal',
                       "from pathlib import Path; from preferences import load, save; "
                       "p = Path('state.json'); save(p, 'compact'); print('SFACTORY_OBSERVED', load(p))"),
            self.proof('label', 'Le libellé est Compact', 'labels', 'Compact', 'compact',
                       "from labels import label; print('SFACTORY_OBSERVED', label('compact'))"),
        ]

    def proof(self, name, criterion, owner, expected, baseline, probe):
        return dict(id=name, criterion=criterion, owner=owner, expected=expected, baseline=baseline,
                    command=[sys.executable, '-B', '-c', probe], test_files=[])

    def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
        if role == 'coordinator':
            tasks = [dict(id=n, instructions='Corriger ' + n, files=[n + '.py'], depends_on=[])
                     for n in ('preferences', 'labels')]
            return dict(question='', tasks=tasks, criteria=[p['criterion'] for p in self.proofs],
                        proofs=self.proofs, checks=[])
        if role == 'worker':
            name = output.name.removeprefix('worker-')
            self.calls[name] += 1
            if name == 'labels':
                (cwd / 'labels.py').write_text("def label(value):\n    return value.capitalize()\n")
            elif self.calls[name] == 1:
                (cwd / 'preferences.py').write_text("def save(path, value):\n    path.touch()\n\n"
                                                    "def load(path):\n    return 'normal'\n")
            else:
                (cwd / 'preferences.py').write_text("def save(path, value):\n    path.write_text(value)\n\n"
                                                    "def load(path):\n    return path.read_text() if path.exists() else 'normal'\n")
            return 'ok'
        if role == 'diagnostician':
            return dict(tasks=[], reason='Environnement incomplet')
        return dict(results=[dict(criterion=p['criterion'], passed=True, evidence='Test exécuté')
                             for p in self.proofs])


class CriteriaTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / 'density'
        shutil.copytree(Path(__file__).resolve().parents[1] / 'examples/density', self.repo)
        git(self.repo, 'init', '-b', 'main')
        git(self.repo, 'add', '.')
        git(self.repo, '-c', 'user.name=test', '-c', 'user.email=test@example.org', 'commit', '-m', 'base')
        self.team = DensityTeam()
        self.team.proofs[0].update(command=[sys.executable, '-B', 'probe.py', 'persist'], test_files=['probe.py'])
        self.factory = Factory(self.root / 'state', self.team)
        self.factory.register('density', self.repo, [[sys.executable, '-B', 'check.py']], protected=['check.py'])
        self.job = self.factory.submit('density', 'Corriger le mode compact et son libellé', 'demo')

    def test_density_repair_reuses_work_and_rechecks_both_on_final_commit(self):
        result = self.factory.run(self.job)
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual({'preferences': 2, 'labels': 1}, self.team.calls)
        rows = [p for p in result['proofs'] if p['id'] == 'density']
        self.assertEqual(['normal', 'normal', 'normal', 'compact'], [p['observed'] for p in rows])
        self.assertEqual(['passed', 'failed', 'passed', 'passed'], [p['state'] for p in rows])
        self.assertEqual(result['base'], rows[0]['sha'])
        self.assertNotEqual(result['candidate'], rows[1]['sha'])
        final = [p for p in result['proofs'] if p['sha'] == result['candidate']]
        self.assertEqual({'label', 'density'}, {p['id'] for p in final})
        self.assertTrue(all(p['state'] == 'passed' and Path(p['log']).exists() for p in final))
        self.assertEqual(result['proofs'], Factory(self.root / 'state').status(self.job)['proofs'])

    def test_broken_environment_and_skipped_probes_never_verify(self):
        for probe in ("print('skipped')", "raise RuntimeError('fixture')",
                      "print('SFACTORY_OBSERVED normal\\nSFACTORY_OBSERVED compact')"):
            with self.subTest(probe=probe):
                self.team.proofs[0]['command'] = [sys.executable, '-c', probe]
                key = self.factory.submit('density', 'test', probe)
                result = self.factory.run(key)
                self.assertEqual('failed', result['state'])
                self.assertEqual('inconclusive', result['proofs'][0]['state'])
                self.assertFalse(self.team.calls)

    def test_baseline_has_to_show_the_specific_symptom(self):
        self.team.proofs[0]['baseline'] = 'unexpected'
        result = self.factory.run(self.job)
        self.assertEqual('failed', result['state'])
        self.assertFalse(self.team.calls)

    def test_unknown_owner_gets_diagnosis_before_repair(self):
        self.team.proofs[0]['owner'] = ''
        result = self.factory.run(self.job)
        self.assertEqual('failed', result['state'])
        self.assertIn('Environnement incomplet', result['feedback'])
        self.assertEqual({'preferences': 1, 'labels': 1}, self.team.calls)

    def test_persisted_legacy_plan_can_complete_without_claiming_criterion_proofs(self):
        plan = self.team.invoke('coordinator', '', None, None, None, None, None)
        del plan['proofs']
        profile = self.factory.store.job(self.job)['profile']
        profile.pop('proof_version')
        self.factory.store.record(self.job, 'planned', plan=json.dumps(plan), profile=json.dumps(profile))
        self.team.calls['preferences'] = 1
        result = self.factory.run(self.job)
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual([], result['proofs'])

    def test_missing_evidence_and_mutable_test_files_are_rejected(self):
        plan = self.team.invoke('coordinator', '', None, None, None, None, None)
        plan['criteria'].append('sans preuve')
        with self.assertRaisesRegex(FactoryError, 'sans preuve'):
            validate_proofs(plan)
        plan['proofs'][0]['test_files'] = ['preferences.py']
        with self.assertRaisesRegex(FactoryError, 'modifiable'):
            validate_proofs(plan)

    def test_measure_sets_recreated_flag_for_regression_stages(self):
        bare = self.root / 'bare.git'
        git(self.root, 'clone', '--bare', self.repo, bare)
        sha = git(bare, 'rev-parse', 'HEAD')
        base_proof = dict(
            id='journey-hist',
            criterion='Observation historique',
            owner='',
            expected='ok',
            baseline=None,
            steps=['Exécuter le parcours'],
            test_files=[],
            command=[sys.executable, '-B', '-c', "print('SFACTORY_OBSERVED ok')"],
        )
        with (self.root / 'lock').open('w') as lock:
            lock_fd = lock.fileno()
            candidate_row = measure(
                self.factory.store, self.job, bare, self.root / 'run-cand', 'candidate', sha, base_proof, None, lock_fd
            )
            self.assertEqual('passed', candidate_row['state'])
            self.assertNotIn('recreated', candidate_row)

            for stage in ('regression', 'merge-regression'):
                unchanged_row = measure(
                    self.factory.store, self.job, bare, self.root / f'run-{stage}-unchanged', stage, sha, base_proof, None, lock_fd
                )
                self.assertEqual('passed', unchanged_row['state'])
                self.assertIs(False, unchanged_row['recreated'])

                recreated_proof = dict(base_proof, recreated_from=[sys.executable, '-B', '-c', "print('old')"])
                recreated_row = measure(
                    self.factory.store, self.job, bare, self.root / f'run-{stage}-recreated', stage, sha, recreated_proof, None, lock_fd
                )
                self.assertEqual('passed', recreated_row['state'])
                self.assertIs(True, recreated_row['recreated'])
