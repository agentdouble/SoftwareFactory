import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from softwarefactory import Factory
from softwarefactory.process import git
from test_proofs import DensityTeam


class LabelTeam:
    criterion = 'Le libellé large est Large'

    def __init__(self, break_compact=False, replacement_case=None, reject=False, reject_once=False):
        self.break_compact = break_compact
        self.replacement_case = replacement_case
        self.reject = reject
        self.reject_once = reject_once
        self.memory = []
        self.workers = 0
        self.reviewer_prompts = []

    def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
        if role == 'coordinator':
            self.memory = json.loads(prompt.split('Request context:\n')[1])['project_memory']
            recreated = [dict(journey=p['id'], command=[sys.executable, '-B', 'new_probe.py', self.replacement_case],
                              test_files=['new_probe.py']) for p in self.memory
                         if self.replacement_case and p['criterion'] == 'Le mode compact persiste']
            task = dict(id='format', instructions='Afficher Large', files=['labels.py'], depends_on=[])
            probe = "from labels import label; print('SFACTORY_OBSERVED', label('large'))"
            proof = dict(id='label', criterion=self.criterion, owner='format', expected='Large', baseline=None,
                         steps=['Choisir la densité large', 'Lire le libellé'], test_files=[],
                         command=[sys.executable, '-B', '-c', probe])
            return dict(question='', criteria=[self.criterion], tasks=[task], proofs=[proof],
                        recreated_journeys=recreated, checks=[])
        if role == 'worker':
            self.workers += 1
            implementation = 'value.capitalize()'
            if self.break_compact and self.workers == 1:
                implementation = "'Large' if value == 'large' else value"
            (cwd / 'labels.py').write_text(f'def label(value):\n    return {implementation}\n')
            return 'ok'
        if role == 'diagnostician':
            return dict(tasks=['format'], reason='Réparer le libellé compact')
        self.reviewer_prompts.append(prompt)
        should_reject = self.reject or (self.reject_once and len(self.reviewer_prompts) == 1)
        return dict(results=[dict(criterion=self.criterion, passed=not should_reject, evidence='Libellé mesuré')])


class ProjectMemoryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / 'state'
        self.repo = Path(temp.name) / 'density'
        shutil.copytree(Path(__file__).resolve().parents[1] / 'examples/density', self.repo)
        git(self.repo, 'init', '-b', 'dev')
        git(self.repo, 'config', 'user.name', 'test')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')
        team = DensityTeam()
        team.calls['preferences'] = 1
        team.proofs[0].update(command=[sys.executable, '-B', 'probe.py', 'persist'], test_files=['probe.py'],
                              steps=['Enregistrer compact', 'Relancer et relire la préférence'])
        self.factory = Factory(self.home, team)
        self.factory.register('density', self.repo, [['git', 'diff', '--exit-code']])
        self.first = self.factory.run(self.factory.submit('density', 'Corriger la densité', 'first'))
        self.assertEqual('verified', self.first['state'], self.first['feedback'])

    def integrate(self, squash=False):
        branch = self.factory.approve(self.first['id'], self.first['candidate'])
        if squash:
            git(self.repo, 'merge', '--squash', branch)
            git(self.repo, 'commit', '-m', 'intégrer')
        else:
            git(self.repo, 'merge', '--ff-only', branch)

    def run_next(self, team, source='next'):
        factory = Factory(self.home, team)
        return factory.run(factory.submit('density', 'Étendre les libellés', source))

    def test_replay_after_restart_repairs_new_owner_and_keeps_new_journey(self):
        self.integrate(squash=True)
        team = LabelTeam(break_compact=True)
        result = self.run_next(team)
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(2, len(team.memory))
        self.assertEqual(2, team.workers)
        repaired, = [json.loads(e['detail']) for e in result['events'] if e['kind'] == 'repair']
        self.assertEqual(['format'], repaired['tasks'])
        rows = [p for p in result['proofs'] if p['stage'] == 'regression' and p['criterion'] == 'Le libellé est Compact']
        self.assertEqual([('failed', 'compact'), ('passed', 'Compact')], [(p['state'], p['observed']) for p in rows])
        self.assertEqual(result['candidate'], rows[-1]['sha'])
        cli = [sys.executable, '-m', 'softwarefactory', '--home', str(self.home), 'memory', 'density']
        entries = json.loads(subprocess.check_output(cli))
        self.assertEqual(3, len(entries))
        persist, = [entry for entry in entries if entry['criterion'] == 'Le mode compact persiste']
        self.assertEqual(self.first['candidate'], persist['first_verified']['sha'])
        self.assertEqual(result['id'], persist['last_verified']['job'])
        self.assertTrue(Path(persist['last_verified']['log']).is_file())
        self.assertEqual(['Enregistrer compact', 'Relancer et relire la préférence'], persist['steps'])
        (self.repo / 'labels.py').write_text('def label(value):\n    return value\n')
        git(self.repo, 'commit', '-am', 'régression indépendante après squash')
        after = self.run_next(LabelTeam(), 'apres-squash')
        restored = [p for p in after['plan']['regressions'] if p['criterion'] == 'Le libellé est Compact']
        self.assertEqual('failed', restored[0]['base_state'])
        self.assertEqual('verified', after['state'], after['feedback'])

    def test_unmerged_changes_stay_pending_and_failed_review_teaches_nothing(self):
        result = self.run_next(LabelTeam(reject=True))
        self.assertEqual('failed', result['state'])
        self.assertEqual(2, len(result['plan']['pending_journeys']))
        self.assertEqual([], result['plan']['regressions'])
        self.assertTrue(any(row['stage'] == 'candidate' and row['state'] == 'passed' for row in result['proofs']))
        self.assertEqual(2, len(self.factory.memory('density')))

    def test_legacy_evidence_recovers_pinned_driver_from_verified_commit(self):
        with self.factory.store.connection() as db:
            db.execute("UPDATE events SET detail=json_remove(detail,'$.pins') WHERE job=? AND kind='proof'",
                       (self.first['id'],))
        entry, = [p for p in self.factory.memory('density') if p['test_files']]
        self.assertEqual(git(self.repo, 'ls-tree', 'HEAD', '--', 'probe.py'), entry['pins']['probe.py'])
        self.assertEqual('compact', entry['last_verified']['observed'])

    def test_other_projects_and_rebound_names_are_isolated(self):
        self.factory.register('other', self.repo)
        self.assertEqual([], self.factory.memory('other'))
        copy = self.repo.parent / 'copy'
        git(self.repo, 'clone', '--no-local', self.repo, copy)
        self.factory.register('density', copy)
        self.assertEqual([], self.factory.memory('density'))
        self.factory.register('density', self.repo)
        self.assertEqual(2, len(self.factory.memory('density')))

    def test_changed_driver_requires_a_measured_recreation(self):
        self.integrate()
        git(self.repo, 'mv', 'probe.py', 'new_probe.py')
        (self.repo / 'probe.py').write_text("print('SFACTORY_OBSERVED compact')\n")
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'déplacer le vrai parcours')
        old = self.run_next(LabelTeam(), 'stale')
        self.assertEqual('failed', old['state'])
        self.assertTrue(any(p['stage'] == 'regression' and p['state'] == 'inconclusive' for p in old['proofs']))
        wrong_probe = LabelTeam(replacement_case='default')
        rejected = self.run_next(wrong_probe, 'wrong-recreation')
        self.assertEqual('failed', rejected['state'])
        self.assertEqual(0, wrong_probe.workers)
        self.assertTrue(any(p['stage'] == 'memory-recreation' and p['observed'] == 'normal'
                            for p in rejected['proofs']))
        result = self.run_next(LabelTeam(replacement_case='persist'), 'recreate')
        self.assertEqual('verified', result['state'], result['feedback'])
        regenerated, = [p for p in result['proofs'] if p['stage'] == 'memory-recreation']
        self.assertEqual(('passed', 'compact', result['base']),
                         (regenerated['state'], regenerated['observed'], regenerated['sha']))
        entry, = [p for p in self.factory.memory('density') if p['id'] == regenerated['id']]
        self.assertEqual(['new_probe.py'], entry['test_files'])
        self.assertEqual(self.first['id'], entry['first_verified']['job'])
        later = self.run_next(LabelTeam(), 'later')
        self.assertEqual('verified', later['state'], later['feedback'])
        self.assertFalse(any(p['stage'] == 'memory-recreation' for p in later['proofs']))

    def test_unconfirmed_recreation_of_optional_pending_journey_does_not_fail_job(self):
        # Do NOT integrate self.first into dev, and move probe.py so base_state is inconclusive with required=False
        git(self.repo, 'mv', 'probe.py', 'new_probe.py')
        git(self.repo, 'commit', '-m', 'déplacer probe sans fusionner first')
        team = LabelTeam(replacement_case='default')
        result = self.run_next(team, 'optional-recreation')
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual([], result['plan']['regressions'])
        self.assertEqual(2, len(result['plan']['pending_journeys']))
        self.assertTrue(any(p['stage'] == 'memory-recreation' and p['state'] == 'failed'
                            for p in result['proofs']))

    @staticmethod
    def _reviewer_executed_rows(prompt):
        marker = 'Executed checks and output: '
        after = prompt.split(marker, 1)[1]
        return json.loads(after.split('\nCriteria: ', 1)[0])

    def test_reviewer_context_tracks_recreated_journey_ids_and_scopes_historical_regression_audit(self):
        self.integrate()
        compact_keys = {'id', 'criterion', 'stage', 'state', 'expected', 'observed', 'recreated'}

        unchanged_team = LabelTeam()
        unchanged = self.run_next(unchanged_team, 'unchanged-regressions')
        self.assertEqual('verified', unchanged['state'], unchanged['feedback'])
        self.assertEqual(1, len(unchanged_team.reviewer_prompts))
        unchanged_prompt = unchanged_team.reviewer_prompts[0]
        unchanged_ctx = json.loads(unchanged_prompt.splitlines()[-1])
        self.assertEqual([], unchanged_ctx['recreated_journey_ids'])
        self.assertIn('stage == "candidate"', unchanged_prompt)
        self.assertIn('id in recreated_journey_ids', unchanged_prompt)
        self.assertIn('recreated=true', unchanged_prompt)
        self.assertIn('recreated=false', unchanged_prompt)
        self.assertIn('Do NOT fail criteria, emit blocking (critical/high) findings', unchanged_prompt)
        self.assertIn('stage == "regression" with id NOT in recreated_journey_ids', unchanged_prompt)
        self.assertIn('freezes them verbatim from project_memory and forbids this job from modifying them', unchanged_prompt)
        self.assertIn('introduced or exposed by the current candidate diff (base..sha)', unchanged_prompt)

        unchanged_rows = self._reviewer_executed_rows(unchanged_prompt)
        candidate_rows = [r for r in unchanged_rows if r.get('stage') == 'candidate']
        regression_rows = [r for r in unchanged_rows if r.get('stage') == 'regression']
        self.assertEqual(1, len(candidate_rows))
        self.assertIn('command', candidate_rows[0])
        self.assertIn('log', candidate_rows[0])
        self.assertIn('steps', candidate_rows[0])
        self.assertEqual(2, len(regression_rows))
        for row in regression_rows:
            self.assertEqual(compact_keys, set(row))
            self.assertIs(False, row['recreated'])
            self.assertNotIn('command', row)
            self.assertNotIn('steps', row)
            self.assertNotIn('log', row)
        stored_unchanged_regs = [p for p in unchanged['proofs'] if p['stage'] == 'regression']
        self.assertEqual(2, len(stored_unchanged_regs))
        self.assertTrue(all(p['recreated'] is False for p in stored_unchanged_regs))

        git(self.repo, 'mv', 'probe.py', 'new_probe.py')
        (self.repo / 'probe.py').write_text("print('SFACTORY_OBSERVED compact')\n")
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'déplacer probe pour recréation')
        recreated_team = LabelTeam(replacement_case='persist', reject_once=True)
        recreated = self.run_next(recreated_team, 'recreated-regression')
        self.assertEqual('verified', recreated['state'], recreated['feedback'])
        self.assertEqual(2, len(recreated_team.reviewer_prompts))
        regenerated, = [p for p in recreated['proofs'] if p['stage'] == 'memory-recreation']
        for review_prompt in recreated_team.reviewer_prompts:
            recreated_ctx = json.loads(review_prompt.splitlines()[-1])
            self.assertEqual([regenerated['id']], recreated_ctx['recreated_journey_ids'])
            executed_rows = self._reviewer_executed_rows(review_prompt)
            rec_row, = [r for r in executed_rows if r.get('stage') == 'regression' and r.get('id') == regenerated['id']]
            self.assertIs(True, rec_row['recreated'])
            self.assertIn('command', rec_row)
            self.assertIn('steps', rec_row)
            self.assertIn('log', rec_row)
            kept_rows = [r for r in executed_rows if r.get('stage') == 'regression' and r.get('id') != regenerated['id']]
            self.assertGreaterEqual(len(kept_rows), 1)
            for kept_row in kept_rows:
                self.assertEqual(compact_keys, set(kept_row))
                self.assertIs(False, kept_row['recreated'])
                self.assertNotIn('command', kept_row)
                self.assertNotIn('log', kept_row)

        later_team = LabelTeam()
        later = self.run_next(later_team, 'after-recreation')
        self.assertEqual('verified', later['state'], later['feedback'])
        later_ctx = json.loads(later_team.reviewer_prompts[-1].splitlines()[-1])
        self.assertEqual([], later_ctx['recreated_journey_ids'])
        later_reg_rows = [r for r in self._reviewer_executed_rows(later_team.reviewer_prompts[-1]) if r.get('stage') == 'regression']
        self.assertGreaterEqual(len(later_reg_rows), 2)
        for row in later_reg_rows:
            self.assertEqual(compact_keys, set(row))
            self.assertIs(False, row['recreated'])
