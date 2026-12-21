import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory, FactoryError, providers
from softwarefactory.agents import (
    DIAGNOSIS,
    REVIEW,
    SCHEMAS,
    ReviewFormatError,
    describe_review_criteria_mismatch,
    verdict,
)
from softwarefactory.agy import Agy, review_evidence
from softwarefactory.engine import _reviewer_proof_rows
from softwarefactory.events import event_message
from softwarefactory.process import execute, git
from softwarefactory.proofs import retry_owners
from softwarefactory.repair import RepairNeeded, request_repair


def _direct_sandbox_check(checkout, check, log, deadline, lock_fd, *, repo=None):
    execute(list(check), checkout, log, deadline, lock_fd)


def _init_repo(path: Path, files: dict[str, str]):
    path.mkdir(parents=True, exist_ok=True)
    git(path, 'init', '-b', 'dev')
    git(path, 'config', 'user.name', 'Test')
    git(path, 'config', 'user.email', 'test@example.invalid')
    for rel, content in files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding='utf-8')
    git(path, 'add', '-A')
    git(path, 'commit', '-m', 'base')
    return path.resolve()


class ReviewRepairAndReplanTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = _init_repo(
            self.root / 'repo',
            {
                'files.txt': 'unsafe\n',
                'dossier.txt': 'unsafe\n',
            },
        )

    def test_verdict_distinguishes_review_format_error_from_blocking_failure(self):
        criteria = ['Critère A', 'Critère B']
        # Missing criterion -> ReviewFormatError
        with self.assertRaises(ReviewFormatError) as ctx:
            verdict({'results': [{'criterion': 'Critère A', 'passed': True, 'evidence': 'ok'}], 'findings': []}, criteria)
        self.assertIn('revue incomplète', str(ctx.exception))

        # Unknown / duplicate criterion -> ReviewFormatError
        with self.assertRaises(ReviewFormatError) as ctx:
            verdict(
                {
                    'results': [
                        {'criterion': 'Critère A', 'passed': True, 'evidence': 'ok'},
                        {'criterion': 'Critère A', 'passed': True, 'evidence': 'dup'},
                    ],
                    'findings': [],
                },
                criteria,
            )
        self.assertIn('critère unique', str(ctx.exception))

        # Missing evidence -> ReviewFormatError
        with self.assertRaises(ReviewFormatError) as ctx:
            verdict(
                {
                    'results': [
                        {'criterion': 'Critère A', 'passed': True, 'evidence': '   '},
                        {'criterion': 'Critère B', 'passed': True, 'evidence': 'ok'},
                    ],
                    'findings': [],
                },
                criteria,
            )
        self.assertIn('preuve de revue manquante', str(ctx.exception))

        # Invalid findings schema -> ReviewFormatError
        with self.assertRaises(ReviewFormatError):
            verdict(
                {
                    'results': [
                        {'criterion': 'Critère A', 'passed': True, 'evidence': 'ok'},
                        {'criterion': 'Critère B', 'passed': True, 'evidence': 'ok'},
                    ],
                    'findings': [{'severity': 'bogus', 'category': 'logic', 'title': 'x', 'detail': 'y'}],
                },
                criteria,
            )

        # Failed criterion -> plain FactoryError (NOT ReviewFormatError)
        with self.assertRaises(FactoryError) as ctx:
            verdict(
                {
                    'results': [
                        {'criterion': 'Critère A', 'passed': False, 'evidence': 'manquant'},
                        {'criterion': 'Critère B', 'passed': True, 'evidence': 'ok'},
                    ],
                    'findings': [],
                },
                criteria,
            )
        self.assertNotIsInstance(ctx.exception, ReviewFormatError)
        self.assertIn('revue en échec', str(ctx.exception))

        # Blocking finding -> plain FactoryError (NOT ReviewFormatError)
        with self.assertRaises(FactoryError) as ctx:
            verdict(
                {
                    'results': [
                        {'criterion': 'Critère A', 'passed': True, 'evidence': 'ok'},
                        {'criterion': 'Critère B', 'passed': True, 'evidence': 'ok'},
                    ],
                    'findings': [{
                        'severity': 'high',
                        'category': 'security',
                        'file': 'dossier.txt',
                        'title': 'Symlink escape',
                        'detail': 'os.ReadFile follows symlink',
                        'reproduction': 'ln -s /etc/passwd dossier.txt',
                    }],
                },
                criteria,
            )
        self.assertNotIsInstance(ctx.exception, ReviewFormatError)
        self.assertIn('revue en échec', str(ctx.exception))

    def test_reviewer_repair_schema_provider_routing_and_agy_permissions(self):
        self.assertIs(REVIEW, SCHEMAS['reviewer-repair'])
        self.assertEqual({'type': 'boolean'}, DIAGNOSIS['properties']['replan'])
        self.assertIn('replan', DIAGNOSIS['required'])
        self.assertEqual('reviewer', providers.role_group('reviewer-repair'))
        self.assertEqual('low', providers.LIGHT_ROLE_EFFORTS['reviewer-repair'])

        profile = {
            'provider': 'agy',
            'effort': 'high',
            'model': 'gemini-4-neon-high',
            'roles': {
                'coordinator': {'provider': 'agy', 'effort': 'high', 'model': 'gemini-4-neon-high'},
                'worker': {'provider': 'agy', 'effort': 'high', 'model': 'gemini-4-neon-medium'},
                'reviewer': {'provider': 'agy', 'effort': 'high', 'model': 'gemini-4-carbon-high'},
            },
        }
        cfg = providers.for_role(profile, 'reviewer-repair', effort_override=providers.LIGHT_ROLE_EFFORTS['reviewer-repair'])
        self.assertEqual({'provider': 'agy', 'effort': 'low', 'model': 'gemini-4-carbon-low'}, cfg)

        def fake_agy(command, cwd, log, *args, **kwargs):
            log.write_text(json.dumps({
                'event': 'result',
                'result': {'status': 'SUCCESS', 'structured_output': {'results': [], 'findings': []}},
            }) + '\n')

        with patch('softwarefactory.agy.execute', side_effect=fake_agy) as call:
            Agy('low').invoke('reviewer-repair', 'fix review', self.repo, self.root / 'rev-fix', None, 1, None)
        cmd = call.call_args.args[0]
        settings = json.loads(cmd[cmd.index('--settings') + 1])
        self.assertIn('command(*)', settings['permissions']['deny'])
        self.assertIn('write_file(*)', settings['permissions']['deny'])
        self.assertIn('--json-schema', cmd)

    def test_request_repair_supports_replan_and_keeps_backwards_compatibility(self):
        plan = {
            'criteria': ['c1'],
            'tasks': [{'id': 'symlinks', 'instructions': 'fix', 'files': ['files.txt'], 'depends_on': []}],
        }
        seen_prompts = []

        # replan: true -> RepairNeeded([], ..., replan=True)
        with self.assertRaises(RepairNeeded) as ctx:
            request_repair(
                FactoryError('revue en échec: dossier.txt'),
                plan,
                lambda p: (seen_prompts.append(p) or {'tasks': [], 'replan': True, 'reason': 'dossier.txt hors périmètre'}),
            )
        self.assertTrue(ctx.exception.replan)
        self.assertEqual([], ctx.exception.tasks)
        self.assertIn('dossier.txt hors périmètre', str(ctx.exception))
        self.assertIn('replan: true', seen_prompts[0])
        self.assertIn('replan: false', seen_prompts[0])
        self.assertIn('plan.checks', seen_prompts[0])
        replan_line = next(line for line in seen_prompts[0].splitlines() if 'Choose replan: true' in line)
        self.assertIn('plan.checks', replan_line)

        # replan omitted -> backwards compatible default False
        with self.assertRaises(RepairNeeded) as ctx:
            request_repair(
                FactoryError('boom'),
                plan,
                lambda p: {'tasks': ['symlinks'], 'reason': 'Corriger files.txt'},
            )
        self.assertFalse(ctx.exception.replan)
        self.assertEqual(['symlinks'], ctx.exception.tasks)

        # replan: false with empty tasks -> blocker
        with self.assertRaises(RepairNeeded) as ctx:
            request_repair(
                FactoryError('env missing'),
                plan,
                lambda p: {'tasks': [], 'replan': False, 'reason': 'Environnement indisponible'},
            )
        self.assertFalse(ctx.exception.replan)
        self.assertEqual([], ctx.exception.tasks)

        # invalid non-bool replan -> invalid diagnosis, replan=False
        with self.assertRaises(RepairNeeded) as ctx:
            request_repair(
                FactoryError('boom'),
                plan,
                lambda p: {'tasks': [], 'replan': 'yes', 'reason': 'Bad type'},
            )
        self.assertFalse(ctx.exception.replan)
        self.assertEqual([], ctx.exception.tasks)
        self.assertIn('invalide', str(ctx.exception))

        # retry_owners ignores replan repair events and stops at planned
        self.assertIsNone(retry_owners([{'kind': 'repair', 'detail': json.dumps({'tasks': [], 'replan': True})}]))
        self.assertIsNone(retry_owners([
            {'kind': 'repair', 'detail': json.dumps({'tasks': ['symlinks']})},
            {'kind': 'planned', 'detail': 'symlinks'},
        ]))
        self.assertEqual(['symlinks'], retry_owners([{'kind': 'repair', 'detail': json.dumps({'tasks': ['symlinks']})}]))
        self.assertEqual(
            'Correction · replanification',
            event_message({'kind': 'repair', 'detail': json.dumps({'tasks': [], 'replan': True})}),
        )

    def test_review_format_error_triggers_reviewer_repair_and_succeeds(self):
        class RepairableReviewTeam:
            def __init__(self):
                self.roles = []
                self.repair_prompt = ''

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                self.roles.append(role)
                if role == 'coordinator':
                    return {
                        'question': '',
                        'criteria': ['files.txt est sécurisé', 'dossier.txt est intact'],
                        'tasks': [{
                            'id': 'symlinks',
                            'instructions': 'Sécuriser files.txt',
                            'files': ['files.txt'],
                            'depends_on': [],
                            'visual': False,
                            'hints': ['files.txt:1'],
                        }],
                        'proofs': [],
                        'recreated_journeys': [],
                        'checks': [[sys.executable, '-c', "assert open('files.txt').read().strip() == 'safe'"]],
                    }
                if role == 'worker':
                    (cwd / 'files.txt').write_text('safe\n', encoding='utf-8')
                    return 'ok'
                if role == 'reviewer':
                    # Drops second criterion AND has invalid finding -> triggers reviewer-repair
                    return {
                        'results': [{'criterion': 'files.txt est sécurisé', 'passed': True, 'evidence': 'ok'}],
                        'findings': [{'severity': 'not-a-severity', 'category': 'logic', 'title': 'x', 'detail': 'y'}],
                    }
                if role == 'reviewer-repair':
                    self.repair_prompt = prompt
                    return {
                        'results': [
                            {'criterion': 'files.txt est sécurisé', 'passed': True, 'evidence': 'files.txt vaut safe'},
                            {'criterion': 'dossier.txt est intact', 'passed': True, 'evidence': 'dossier.txt non altéré'},
                        ],
                        'findings': [{
                            'severity': 'low',
                            'category': 'missing-test',
                            'file': 'files.txt',
                            'title': 'Ajouter un test unitaire dédié',
                            'detail': 'Un test unitaire supplémentaire serait utile',
                            'reproduction': '',
                        }],
                    }
                raise AssertionError(f'Rôle inattendu: {role}')

        team = RepairableReviewTeam()
        factory = Factory(self.root / 'state-rev-ok', team)
        factory.register('demo', self.repo, attempts=2)
        job = factory.submit('demo', 'Sécuriser files.txt', 'rev-repair-1')
        with patch('softwarefactory.checks.sandbox_check', side_effect=_direct_sandbox_check):
            result = factory.run(job)

        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(1, result['attempt'])
        self.assertEqual(['coordinator', 'worker', 'reviewer', 'reviewer-repair'], team.roles)
        self.assertNotIn('diagnostician', team.roles)
        self.assertIn('revue incomplète', team.repair_prompt)
        self.assertIn('Do NOT re-explore the repository or run shell commands', team.repair_prompt)
        self.assertIn('dossier.txt est intact', team.repair_prompt)
        kinds = [e['kind'] for e in result['events']]
        self.assertIn('review_validation_failed', kinds)
        self.assertIn('review_repaired', kinds)
        self.assertEqual(1, len(result['review_findings']))
        self.assertEqual('low', result['review_findings'][0]['findings'][0]['severity'])

    def test_review_format_error_falling_back_to_verify_resume_never_calls_diagnostician(self):
        class BrokenRepairThenValidTeam:
            def __init__(self):
                self.roles = []
                self.reviews = 0
                self.workers = 0

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                self.roles.append(role)
                if role == 'coordinator':
                    return {
                        'question': '',
                        'criteria': ['files.txt est sécurisé', 'aucune régression'],
                        'tasks': [{
                            'id': 'symlinks',
                            'instructions': 'Sécuriser files.txt',
                            'files': ['files.txt'],
                            'depends_on': [],
                            'visual': False,
                            'hints': ['files.txt:1'],
                        }],
                        'proofs': [],
                        'recreated_journeys': [],
                        'checks': [[sys.executable, '-c', "assert open('files.txt').read().strip() == 'safe'"]],
                    }
                if role == 'worker':
                    self.workers += 1
                    (cwd / 'files.txt').write_text('safe\n', encoding='utf-8')
                    return 'ok'
                if role == 'reviewer':
                    self.reviews += 1
                    if self.reviews == 1:
                        # Paraphrased criterion -> ReviewFormatError('résultat de revue sans critère unique')
                        return {
                            'results': [
                                {'criterion': 'files.txt est sécurisé', 'passed': True, 'evidence': 'ok'},
                                {'criterion': 'critère paraphrasé', 'passed': True, 'evidence': 'ok'},
                            ],
                            'findings': [],
                        }
                    return {
                        'results': [
                            {'criterion': 'files.txt est sécurisé', 'passed': True, 'evidence': 'files.txt=safe'},
                            {'criterion': 'aucune régression', 'passed': True, 'evidence': 'checks verts'},
                        ],
                        'findings': [],
                    }
                if role == 'reviewer-repair':
                    # Still returns invalid criterion -> must NOT call diagnostician, must transition to verify_resume
                    return {
                        'results': [
                            {'criterion': 'files.txt est sécurisé', 'passed': True, 'evidence': 'ok'},
                            {'criterion': 'toujours faux', 'passed': True, 'evidence': 'ok'},
                        ],
                        'findings': [],
                    }
                raise AssertionError(f'Rôle inattendu: {role}')

        team = BrokenRepairThenValidTeam()
        factory = Factory(self.root / 'state-rev-fallback', team)
        factory.register('demo', self.repo, attempts=2)
        job = factory.submit('demo', 'Sécuriser files.txt', 'rev-fallback-1')
        with patch('softwarefactory.checks.sandbox_check', side_effect=_direct_sandbox_check):
            result = factory.run(job)

        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(2, result['attempt'])
        self.assertEqual(1, team.workers)  # Attempt 2 ran in verify_resume and skipped workers!
        self.assertEqual(2, team.reviews)
        self.assertEqual(['coordinator', 'worker', 'reviewer', 'reviewer-repair', 'reviewer'], team.roles)
        self.assertNotIn('diagnostician', team.roles)
        kinds = [e['kind'] for e in result['events']]
        self.assertIn('review_validation_failed', kinds)
        self.assertNotIn('review_repaired', kinds)
        self.assertNotIn('repair', kinds)
        self.assertIn('retry', kinds)

    def test_diagnostician_replan_resets_plan_and_expands_file_scope_on_candidate(self):
        class ReplanOnFindingTeam:
            def __init__(self):
                self.roles = []
                self.coordinator_prompts = []
                self.coordinator_checkouts = []
                self.worker_runs = []

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                self.roles.append(role)
                if role == 'coordinator':
                    self.coordinator_prompts.append(prompt)
                    self.coordinator_checkouts.append((cwd / 'files.txt').read_text(encoding='utf-8').strip())
                    if len(self.coordinator_prompts) == 1:
                        return {
                            'question': '',
                            'criteria': ['Confinement anti-symlink actif'],
                            'tasks': [{
                                'id': 'symlinks',
                                'instructions': 'Sécuriser files.txt',
                                'files': ['files.txt'],
                                'depends_on': [],
                                'visual': False,
                                'hints': ['files.txt:1'],
                            }],
                            'proofs': [],
                            'recreated_journeys': [],
                            'checks': [[sys.executable, '-c', "assert open('files.txt').read().strip() == 'safe'"]],
                        }
                    # Replanned with expanded file scope including dossier.txt, reusing task ID 'symlinks'
                    return {
                        'question': '',
                        'criteria': ['Confinement anti-symlink actif sur files.txt et dossier.txt'],
                        'tasks': [{
                            'id': 'symlinks',
                            'instructions': 'Sécuriser dossier.txt en conservant files.txt',
                            'files': ['files.txt', 'dossier.txt'],
                            'depends_on': [],
                            'visual': False,
                            'hints': ['dossier.txt:1'],
                        }],
                        'proofs': [],
                        'recreated_journeys': [],
                        'checks': [[
                            sys.executable, '-c',
                            "assert open('files.txt').read().strip() == 'safe' and open('dossier.txt').read().strip() == 'safe'",
                        ]],
                    }
                if role == 'worker':
                    files_before = (cwd / 'files.txt').read_text(encoding='utf-8').strip()
                    self.worker_runs.append((output.name, files_before))
                    if len(self.worker_runs) == 1:
                        (cwd / 'files.txt').write_text('safe\n', encoding='utf-8')
                    else:
                        (cwd / 'dossier.txt').write_text('safe\n', encoding='utf-8')
                    return 'ok'
                if role == 'reviewer':
                    if (cwd / 'dossier.txt').read_text(encoding='utf-8').strip() != 'safe':
                        # Also exercise reviewer-repair + blocking finding in the same pipeline!
                        return {
                            'results': [],
                            'findings': [{
                                'severity': 'high',
                                'category': 'security',
                                'file': 'dossier.txt',
                                'title': 'dossier.txt suit encore les liens symboliques',
                                'detail': 'dossier.txt est hors périmètre de la tâche symlinks et reste vulnérable',
                                'reproduction': 'ln -s /etc/passwd dossier.txt',
                            }],
                        }
                    return {
                        'results': [{
                            'criterion': 'Confinement anti-symlink actif sur files.txt et dossier.txt',
                            'passed': True,
                            'evidence': 'files.txt et dossier.txt valent safe',
                        }],
                        'findings': [],
                    }
                if role == 'reviewer-repair':
                    return {
                        'results': [{
                            'criterion': 'Confinement anti-symlink actif',
                            'passed': True,
                            'evidence': 'files.txt vaut safe',
                        }],
                        'findings': [{
                            'severity': 'high',
                            'category': 'security',
                            'file': 'dossier.txt',
                            'title': 'dossier.txt suit encore les liens symboliques',
                            'detail': 'dossier.txt est hors périmètre de la tâche symlinks et reste vulnérable',
                            'reproduction': 'ln -s /etc/passwd dossier.txt',
                        }],
                    }
                if role == 'diagnostician':
                    return {
                        'tasks': [],
                        'replan': True,
                        'reason': 'Corriger dossier.txt exige d’étendre la liste des fichiers autorisés.',
                    }
                raise AssertionError(f'Rôle inattendu: {role}')

        team = ReplanOnFindingTeam()
        factory = Factory(self.root / 'state-replan', team)
        factory.register('demo', self.repo, attempts=2)
        job = factory.submit('demo', 'Bloquer les liens symboliques', 'replan-1')
        with patch('softwarefactory.checks.sandbox_check', side_effect=_direct_sandbox_check):
            result = factory.run(job)

        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(2, result['attempt'])
        self.assertEqual(
            ['coordinator', 'worker', 'reviewer', 'reviewer-repair', 'diagnostician', 'coordinator', 'worker', 'reviewer'],
            team.roles,
        )
        # Attempt 2 coordinator saw candidate checkout (files.txt already 'safe') and existing_task_ids
        self.assertEqual(['unsafe', 'safe'], team.coordinator_checkouts)
        second_coord_prompt = team.coordinator_prompts[1]
        self.assertIn('existing_task_ids', second_coord_prompt)
        self.assertIn('latest candidate commit', second_coord_prompt)
        self.assertIn('dossier.txt', second_coord_prompt)
        context = json.loads(second_coord_prompt.split('Request context:\n', 1)[1])
        self.assertEqual(['symlinks'], context['existing_task_ids'])
        self.assertEqual([], context['revisions'])

        # Attempt 2 worker ran on top of attempt 1's candidate commit and preserved files.txt='safe'
        self.assertEqual([('worker-symlinks', 'unsafe'), ('worker-symlinks', 'safe')], team.worker_runs)
        bare = self.root / 'state-replan' / 'runs' / job / 'objects.git'
        self.assertEqual('safe', git(bare, 'show', f"{result['candidate']}:files.txt"))
        self.assertEqual('safe', git(bare, 'show', f"{result['candidate']}:dossier.txt"))

        # Repair event recorded replan=True and review_findings was not duplicated by reviewer-repair
        repair_events = [json.loads(e['detail']) for e in result['events'] if e['kind'] == 'repair']
        self.assertEqual([{'tasks': [], 'replan': True}], repair_events)
        self.assertEqual(1, len(result['review_findings']))
        self.assertIn('review_repaired', [e['kind'] for e in result['events']])

    def test_verdict_normalizes_reformatted_criteria_unambiguously_and_rejects_ambiguity(self):
        criteria = [
            "ErrorBoundary affiche « Un problème d'affichage » - bouton \"Réessayer\".",
            'Brouillons sauvegardés après 400 ms;',
            'Aucune régression sur les tests',
        ]
        # Slightly reformatted: leading prefixes, curly quotes/apostrophes, em-dash,
        # decomposed accent + NBSP (NFKC), collapsed whitespace, trailing punctuation, casefold
        findings = verdict(
            {
                'results': [
                    {
                        'criterion': '1. errorboundary affiche « un proble\u0300me d’affichage »\u00a0—  bouton “Réessayer”',
                        'passed': True,
                        'evidence': 'ErrorBoundary vérifié',
                    },
                    {
                        'criterion': '[2] Brouillons\n  sauvegardés après 400 ms.',
                        'passed': True,
                        'evidence': 'Debounce 400 ms présent',
                    },
                    {
                        'criterion': '- AUCUNE RÉGRESSION SUR LES TESTS;',
                        'passed': True,
                        'evidence': 'Suite de tests verte',
                    },
                ],
                'findings': [],
            },
            criteria,
        )
        self.assertEqual([], findings)

        # Failed criterion matched via canonical normalization still raises plain FactoryError (NOT ReviewFormatError)
        with self.assertRaises(FactoryError) as ctx:
            verdict(
                {
                    'results': [
                        {'criterion': '1. Brouillons sauvegardés après 400 ms', 'passed': False, 'evidence': 'debounce absent'},
                    ],
                    'findings': [],
                },
                ['Brouillons sauvegardés après 400 ms;'],
            )
        self.assertNotIsInstance(ctx.exception, ReviewFormatError)
        self.assertIn('revue en échec', str(ctx.exception))
        self.assertIn('debounce absent', str(ctx.exception))

        # Exact match runs first, disambiguating the remaining unmatched criterion
        self.assertEqual(
            [],
            verdict(
                {
                    'results': [
                        {'criterion': 'Option A.', 'passed': True, 'evidence': 'exact'},
                        {'criterion': 'OPTION A', 'passed': True, 'evidence': 'normalized remaining'},
                    ],
                    'findings': [],
                },
                ['Option A.', 'Option a'],
            ),
        )

        # Ambiguous canonical match against two unmatched criteria -> ReviewFormatError
        with self.assertRaises(ReviewFormatError) as ctx:
            verdict(
                {
                    'results': [
                        {'criterion': 'option a', 'passed': True, 'evidence': 'ok'},
                        {'criterion': 'OPTION A;', 'passed': True, 'evidence': 'ok'},
                    ],
                    'findings': [],
                },
                ['Option A.', 'Option a'],
            )
        self.assertIn('critère unique', str(ctx.exception))

        # Duplicate canonical match (two rows normalize to the same single criterion) -> ReviewFormatError
        with self.assertRaises(ReviewFormatError) as ctx:
            verdict(
                {
                    'results': [
                        {'criterion': '1. Critère A', 'passed': True, 'evidence': 'ok'},
                        {'criterion': '- critère a.', 'passed': True, 'evidence': 'dup'},
                    ],
                    'findings': [],
                },
                ['Critère A', 'Critère B'],
            )
        self.assertIn('critère unique', str(ctx.exception))

        # Non-string or punctuation-only criterion -> ReviewFormatError
        for bad in (None, 42, '   ', '...'):
            with self.assertRaises(ReviewFormatError) as ctx:
                verdict(
                    {'results': [{'criterion': bad, 'passed': True, 'evidence': 'ok'}], 'findings': []},
                    ['Critère A'],
                )
            self.assertIn('critère unique', str(ctx.exception))

    def test_normalized_criteria_verify_without_calling_reviewer_repair_or_diagnostician(self):
        class SlightlyReformattedReviewTeam:
            def __init__(self):
                self.roles = []
                self.reviewer_prompt = ''

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                self.roles.append(role)
                if role == 'coordinator':
                    return {
                        'question': '',
                        'criteria': [
                            "L'accès à files.txt est sécurisé - valeur \"safe\".",
                            'dossier.txt reste intact',
                        ],
                        'tasks': [{
                            'id': 'symlinks',
                            'instructions': 'Sécuriser files.txt',
                            'files': ['files.txt'],
                            'depends_on': [],
                            'visual': False,
                            'hints': ['files.txt:1'],
                        }],
                        'proofs': [],
                        'recreated_journeys': [],
                        'checks': [[sys.executable, '-c', "assert open('files.txt').read().strip() == 'safe'"]],
                    }
                if role == 'worker':
                    (cwd / 'files.txt').write_text('safe\n', encoding='utf-8')
                    return 'ok'
                if role == 'reviewer':
                    self.reviewer_prompt = prompt
                    return {
                        'results': [
                            {
                                'criterion': '1. L’accès à files.txt est sécurisé — valeur “safe”',
                                'passed': True,
                                'evidence': 'files.txt contient safe',
                            },
                            {
                                'criterion': '- Dossier.txt reste intact.',
                                'passed': True,
                                'evidence': 'dossier.txt inchangé',
                            },
                        ],
                        'findings': [],
                    }
                raise AssertionError(f'Rôle inattendu: {role}')

        team = SlightlyReformattedReviewTeam()
        factory = Factory(self.root / 'state-rev-norm', team)
        factory.register('demo', self.repo, attempts=2)
        job = factory.submit('demo', 'Sécuriser files.txt', 'rev-norm-1')
        with patch('softwarefactory.checks.sandbox_check', side_effect=_direct_sandbox_check):
            result = factory.run(job)

        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(1, result['attempt'])
        self.assertEqual(['coordinator', 'worker', 'reviewer'], team.roles)
        self.assertIn('verbatim from Criteria', team.reviewer_prompt)
        self.assertIn('EXACTLY one entry in results', team.reviewer_prompt)
        kinds = [e['kind'] for e in result['events']]
        self.assertNotIn('review_validation_failed', kinds)
        self.assertNotIn('review_repaired', kinds)

    def test_paraphrased_criterion_is_repaired_by_reviewer_repair_without_diagnostician(self):
        class ParaphrasedThenRepairedTeam:
            def __init__(self):
                self.roles = []
                self.repair_prompt = ''

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                self.roles.append(role)
                if role == 'coordinator':
                    return {
                        'question': '',
                        'criteria': ['files.txt est sécurisé', 'dossier.txt est intact'],
                        'tasks': [{
                            'id': 'symlinks',
                            'instructions': 'Sécuriser files.txt',
                            'files': ['files.txt'],
                            'depends_on': [],
                            'visual': False,
                            'hints': ['files.txt:1'],
                        }],
                        'proofs': [],
                        'recreated_journeys': [],
                        'checks': [[sys.executable, '-c', "assert open('files.txt').read().strip() == 'safe'"]],
                    }
                if role == 'worker':
                    (cwd / 'files.txt').write_text('safe\n', encoding='utf-8')
                    return 'ok'
                if role == 'reviewer':
                    return {
                        'results': [
                            {'criterion': 'files.txt est sécurisé', 'passed': True, 'evidence': 'ok'},
                            {'criterion': 'Aucun changement sur dossier.txt', 'passed': True, 'evidence': 'intact'},
                        ],
                        'findings': [],
                    }
                if role == 'reviewer-repair':
                    self.repair_prompt = prompt
                    return {
                        'results': [
                            {'criterion': 'files.txt est sécurisé', 'passed': True, 'evidence': 'ok'},
                            {'criterion': 'dossier.txt est intact', 'passed': True, 'evidence': 'intact'},
                        ],
                        'findings': [],
                    }
                raise AssertionError(f'Rôle inattendu: {role}')

        team = ParaphrasedThenRepairedTeam()
        factory = Factory(self.root / 'state-rev-paraphrase', team)
        factory.register('demo', self.repo, attempts=2)
        job = factory.submit('demo', 'Sécuriser files.txt', 'rev-paraphrase-1')
        with patch('softwarefactory.checks.sandbox_check', side_effect=_direct_sandbox_check):
            result = factory.run(job)

        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(1, result['attempt'])
        self.assertEqual(['coordinator', 'worker', 'reviewer', 'reviewer-repair'], team.roles)
        self.assertNotIn('diagnostician', team.roles)
        self.assertIn('résultat de revue sans critère unique', team.repair_prompt)
        kinds = [e['kind'] for e in result['events']]
        self.assertIn('review_validation_failed', kinds)
        self.assertIn('review_repaired', kinds)
        review_files = list((self.root / 'state-rev-paraphrase' / 'runs' / job).glob('attempt-1-*/review.json'))
        self.assertEqual(1, len(review_files))
        persisted = json.loads(review_files[0].read_text(encoding='utf-8'))
        self.assertEqual(
            ['files.txt est sécurisé', 'dossier.txt est intact'],
            [r['criterion'] for r in persisted['review']['results']],
        )

    def test_review_evidence_handles_compact_unchanged_regression_rows_without_log(self):
        base = git(self.repo, 'rev-parse', 'HEAD')
        (self.repo / 'files.txt').write_text('safe\n', encoding='utf-8')
        git(self.repo, 'add', 'files.txt')
        git(self.repo, 'commit', '-m', 'secure files')
        head = git(self.repo, 'rev-parse', 'HEAD')

        cand_log = self.root / 'cand.log'
        cand_log.write_text('SFACTORY_OBSERVED safe\n', encoding='utf-8')
        unchanged_log = self.root / 'unchanged.log'
        unchanged_log.write_text('SFACTORY_OBSERVED ok\n', encoding='utf-8')
        recreated_log = self.root / 'recreated.log'
        recreated_log.write_text('SFACTORY_OBSERVED recreated-ok\n', encoding='utf-8')

        measured = [
            {
                'id': 'cand-1',
                'criterion': 'Critère candidat',
                'owner': 'symlinks',
                'command': ['python3', '-c', "print('SFACTORY_OBSERVED safe')"],
                'steps': ['Exécuter le candidat'],
                'stage': 'candidate',
                'sha': head,
                'expected': 'safe',
                'observed': 'safe',
                'state': 'passed',
                'detail': '',
                'log': str(cand_log),
                'pins': {},
            },
            {
                'id': 'journey-unchanged',
                'criterion': 'Parcours historique inchangé',
                'owner': '',
                'command': ['python3', '-c', "print('SFACTORY_OBSERVED ok')"],
                'steps': ['Étape historique'],
                'stage': 'regression',
                'sha': head,
                'expected': 'ok',
                'observed': 'ok',
                'state': 'passed',
                'detail': '',
                'log': str(unchanged_log),
                'pins': {},
                'recreated': False,
            },
            {
                'id': 'journey-recreated',
                'criterion': 'Parcours historique recréé',
                'owner': '',
                'command': ['python3', '-c', "print('SFACTORY_OBSERVED recreated-ok')"],
                'steps': ['Étape recréée'],
                'stage': 'regression',
                'sha': head,
                'expected': 'recreated-ok',
                'observed': 'recreated-ok',
                'state': 'passed',
                'detail': '',
                'log': str(recreated_log),
                'pins': {},
                'recreated': True,
            },
        ]

        reviewer_measured = _reviewer_proof_rows(measured)
        self.assertEqual(3, len(reviewer_measured))
        self.assertEqual(
            {'id', 'criterion', 'stage', 'state', 'expected', 'observed', 'recreated'},
            set(reviewer_measured[1]),
        )
        self.assertIs(False, reviewer_measured[1]['recreated'])
        self.assertIn('command', reviewer_measured[0])
        self.assertIn('log', reviewer_measured[0])
        self.assertIn('command', reviewer_measured[2])
        self.assertIn('log', reviewer_measured[2])
        self.assertIs(True, reviewer_measured[2]['recreated'])

        patch_path, evidence_rows = review_evidence(self.root / 'reviewer-ev', self.repo, base, head, reviewer_measured)
        self.assertIn('+safe', patch_path.read_text(encoding='utf-8'))
        self.assertEqual(3, len(evidence_rows))
        self.assertEqual(cand_log.read_bytes(), Path(evidence_rows[0]['log']).read_bytes())
        self.assertEqual(reviewer_measured[1], evidence_rows[1])
        self.assertNotIn('log', evidence_rows[1])
        self.assertFalse((patch_path.parent / 'proof-2.log').exists())
        self.assertEqual(recreated_log.read_bytes(), Path(evidence_rows[2]['log']).read_bytes())
        self.assertIs(True, evidence_rows[2]['recreated'])
        self.assertEqual(measured[2]['command'], evidence_rows[2]['command'])

    def test_reviewer_and_worker_prompts_serialize_accented_criteria_as_utf8(self):
        criteria = [
            'Téléchargements média : streaming borné à 50 Mio',
            'L’assemblage vérifie « l\'encodage » des titres',
        ]

        class Utf8PromptTeam:
            def __init__(self):
                self.worker_prompt = ''
                self.reviewer_prompt = ''

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                if role == 'coordinator':
                    return {
                        'question': '',
                        'criteria': criteria,
                        'tasks': [{
                            'id': 'symlinks',
                            'instructions': 'Sécuriser files.txt',
                            'files': ['files.txt'],
                            'depends_on': [],
                            'visual': False,
                            'hints': ['files.txt:1'],
                        }],
                        'proofs': [],
                        'recreated_journeys': [],
                        'checks': [[sys.executable, '-c', "assert open('files.txt').read().strip() == 'safe'"]],
                    }
                if role == 'worker':
                    self.worker_prompt = prompt
                    (cwd / 'files.txt').write_text('safe\n', encoding='utf-8')
                    return 'ok'
                if role == 'reviewer':
                    self.reviewer_prompt = prompt
                    # Slightly reformatted criteria -> matched directly and canonicalized in review.json
                    return {
                        'results': [
                            {
                                'criterion': 'Telechargements media: streaming borne a 50 Mio',
                                'passed': True,
                                'evidence': 'streaming vérifié',
                            },
                            {
                                'criterion': 'L\'assemblage vérifie "l\'encodage" des titres',
                                'passed': True,
                                'evidence': 'encodage vérifié',
                            },
                        ],
                        'findings': [],
                    }
                raise AssertionError(f'Rôle inattendu: {role}')

        team = Utf8PromptTeam()
        factory = Factory(self.root / 'state-utf8', team)
        factory.register('demo', self.repo, attempts=2)
        job = factory.submit('demo', 'Sécuriser files.txt', 'utf8-1')
        with patch('softwarefactory.checks.sandbox_check', side_effect=_direct_sandbox_check):
            result = factory.run(job)

        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertIn('Téléchargements média : streaming borné à 50 Mio', team.reviewer_prompt)
        self.assertIn('L’assemblage vérifie « l\'encodage » des titres', team.reviewer_prompt)
        self.assertNotIn('\\u00e9', team.reviewer_prompt)
        self.assertNotIn('\\u2019', team.reviewer_prompt)
        self.assertIn('Téléchargements média : streaming borné à 50 Mio', team.worker_prompt)
        self.assertNotIn('\\u00e9', team.worker_prompt)

        review_files = list((self.root / 'state-utf8' / 'runs' / job).glob('attempt-1-*/review.json'))
        self.assertEqual(1, len(review_files))
        persisted = json.loads(review_files[0].read_text(encoding='utf-8'))
        self.assertEqual(criteria, [r['criterion'] for r in persisted['review']['results']])

    def test_verdict_matches_escapes_markdown_french_punct_truncated_prefix_and_minor_typo(self):
        criteria = [
            "Téléchargements média : erreur d'URL validée",
            'Dans sandbox/media/client.mjs (falUpload), valider MAX_MEDIA_DOWNLOAD_BYTES',
            'ErrorBoundary affiche « Un problème grave » : bouton "Réessayer" !',
            'Validation des URL directes renvoyées par fal.ai avec liste blanche stricte avant fetch',
            'Assemblage final contrôle strictement les chemins des portraits et l’encodage des titres',
            'Nettoyage atomique du fichier temporaire',
        ]
        results = [
            {
                # Literal \uXXXX escapes copied from ASCII JSON
                'criterion': 'T\\u00e9l\\u00e9chargements m\\u00e9dia : erreur d\\u2019URL valid\\u00e9e',
                'passed': True,
                'evidence': 'ok escapes',
            },
            {
                # Added markdown backticks & bold delimiters
                'criterion': 'Dans `sandbox/media/client.mjs` (`falUpload`), valider **MAX_MEDIA_DOWNLOAD_BYTES**',
                'passed': True,
                'evidence': 'ok markdown',
            },
            {
                # French guillemets vs straight quotes + French spaces before : and !
                'criterion': 'ErrorBoundary affiche "Un problème grave": bouton « Réessayer »!',
                'passed': True,
                'evidence': 'ok french punct',
            },
            {
                # Long truncated prefix (>= 24 chars) with Unicode ellipsis
                'criterion': 'Validation des URL directes renvoyées par fal.ai…',
                'passed': True,
                'evidence': 'ok long prefix',
            },
            {
                # Minor typo on a long criterion (ratio >= 0.86, unique best match with margin >= 0.08)
                'criterion': 'Assemblage final controle strcitement les chemins des portraits et l\'encodage des titres',
                'passed': True,
                'evidence': 'ok minor typo',
            },
            {
                # Shorter truncated prefix (>= 12 chars and >= 50% of target) with ASCII ellipsis
                'criterion': 'Nettoyage atomique du fichier...',
                'passed': True,
                'evidence': 'ok half prefix',
            },
        ]
        self.assertEqual([], verdict({'results': results, 'findings': []}, criteria))
        self.assertEqual(
            {'missing': [], 'unmatched': [], 'duplicates': []},
            describe_review_criteria_mismatch(results, criteria),
        )

        # Ambiguous truncated prefix matching two criteria -> ReviewFormatError
        shared_criteria = [
            'Validation des URL directes renvoyées par fal.ai pour falUpload',
            'Validation des URL directes renvoyées par fal.ai pour falGenerateImage',
        ]
        with self.assertRaises(ReviewFormatError) as ctx:
            verdict(
                {
                    'results': [
                        {'criterion': 'Validation des URL directes renvoyées par fal.ai...', 'passed': True, 'evidence': 'ok'},
                        {'criterion': 'Validation des URL directes renvoyées par fal.ai pour falGenerateImage', 'passed': True, 'evidence': 'ok'},
                    ],
                    'findings': [],
                },
                shared_criteria,
            )
        self.assertIn('résultat de revue sans critère unique', str(ctx.exception))

        # Normalized/loose duplicate of an already-matched long criterion must NOT match a similar remaining criterion
        near_criteria = [
            'Le module sandbox vérifie strictement le flux alpha',
            'Le module sandbox vérifie strictement le flux bravo',
        ]
        dup_rows = [
            {'criterion': 'Le module sandbox vérifie strictement le flux alpha', 'passed': True, 'evidence': 'ok'},
            {'criterion': '1. Le module sandbox verifie strictement le flux alpha.', 'passed': True, 'evidence': 'dup'},
        ]
        with self.assertRaises(ReviewFormatError) as ctx:
            verdict({'results': dup_rows, 'findings': []}, near_criteria)
        self.assertIn('résultat de revue sans critère unique', str(ctx.exception))
        self.assertEqual(
            {
                'missing': ['Le module sandbox vérifie strictement le flux bravo'],
                'unmatched': [],
                'duplicates': ['1. Le module sandbox verifie strictement le flux alpha.'],
            },
            describe_review_criteria_mismatch(dup_rows, near_criteria),
        )

        # Too-short prefix (< 12 chars or < 50% when < 24 chars) -> ReviewFormatError
        with self.assertRaises(ReviewFormatError) as ctx:
            verdict(
                {
                    'results': [
                        {'criterion': 'Validation des...', 'passed': True, 'evidence': 'ok'},
                    ],
                    'findings': [],
                },
                ['Validation des URL directes renvoyées par fal.ai avec liste blanche stricte'],
            )
        self.assertIn('résultat de revue sans critère unique', str(ctx.exception))

        # Ambiguous minor typos against two very close criteria (gap < 0.08) -> ReviewFormatError
        with self.assertRaises(ReviewFormatError) as ctx:
            verdict(
                {
                    'results': [
                        {'criterion': 'Le module sandbox verifii strictement le flux A', 'passed': True, 'evidence': 'ok'},
                        {'criterion': 'Le module sandbox verifii strictement le flux B', 'passed': True, 'evidence': 'ok'},
                    ],
                    'findings': [],
                },
                [
                    'Le module sandbox vérifie strictement le flux A',
                    'Le module sandbox vérifie strictement le flux B',
                ],
            )
        self.assertIn('résultat de revue sans critère unique', str(ctx.exception))

        # True paraphrases continue to be rejected so reviewer-repair handles them
        for draft_crit, expected_crit in (
            ('critère paraphrasé', 'aucune régression'),
            ('Aucun changement sur dossier.txt', 'dossier.txt est intact'),
        ):
            with self.assertRaises(ReviewFormatError) as ctx:
                verdict(
                    {'results': [{'criterion': draft_crit, 'passed': True, 'evidence': 'ok'}], 'findings': []},
                    [expected_crit],
                )
            self.assertIn('résultat de revue sans critère unique', str(ctx.exception))

        # describe_review_criteria_mismatch handles non-list inputs cleanly
        self.assertEqual(
            {'missing': ['Critère A'], 'unmatched': [], 'duplicates': []},
            describe_review_criteria_mismatch(None, ['Critère A']),
        )

    def test_reviewer_repair_targets_mismatch_and_preserves_valid_nonblocking_findings(self):
        valid_findings = [
            {
                'severity': 'low',
                'category': 'logic',
                'file': 'files.txt',
                'title': 'Cap audio trop bas',
                'detail': 'Détail volumineux unique-marker-nonblocking-1 déjà validé par le contrôleur.',
                'reproduction': 'Repro détaillée non-bloquante 1',
            },
            {
                'severity': 'medium',
                'category': 'regression',
                'file': 'dossier.txt',
                'title': 'Hôte apex rejeté',
                'detail': 'Détail volumineux unique-marker-nonblocking-2 déjà validé par le contrôleur.',
                'reproduction': 'Repro détaillée non-bloquante 2',
            },
        ]
        criteria = ['Téléchargements média sécurisés', 'dossier.txt est intact']

        class LightDraftRepairTeam:
            def __init__(self):
                self.roles = []
                self.repair_prompt = ''

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                self.roles.append(role)
                if role == 'coordinator':
                    return {
                        'question': '',
                        'criteria': criteria,
                        'tasks': [{
                            'id': 'symlinks',
                            'instructions': 'Sécuriser files.txt',
                            'files': ['files.txt'],
                            'depends_on': [],
                            'visual': False,
                            'hints': ['files.txt:1'],
                        }],
                        'proofs': [],
                        'recreated_journeys': [],
                        'checks': [[sys.executable, '-c', "assert open('files.txt').read().strip() == 'safe'"]],
                    }
                if role == 'worker':
                    (cwd / 'files.txt').write_text('safe\n', encoding='utf-8')
                    return 'ok'
                if role == 'reviewer':
                    return {
                        'results': [
                            {'criterion': 'Téléchargements média sécurisés', 'passed': True, 'evidence': 'ok'},
                            {'criterion': 'Aucun changement sur dossier.txt', 'passed': True, 'evidence': 'intact'},
                        ],
                        'findings': valid_findings,
                    }
                if role == 'reviewer-repair':
                    self.repair_prompt = prompt
                    # Follow controller instruction: return findings=[] and fix results only
                    return {
                        'results': [
                            {'criterion': 'Téléchargements média sécurisés', 'passed': True, 'evidence': 'ok'},
                            {'criterion': 'dossier.txt est intact', 'passed': True, 'evidence': 'intact'},
                        ],
                        'findings': [],
                    }
                raise AssertionError(f'Rôle inattendu: {role}')

        team = LightDraftRepairTeam()
        factory = Factory(self.root / 'state-rev-light-ok', team)
        factory.register('demo', self.repo, attempts=2)
        job = factory.submit('demo', 'Sécuriser files.txt', 'rev-light-ok')
        with patch('softwarefactory.checks.sandbox_check', side_effect=_direct_sandbox_check):
            result = factory.run(job)

        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(['coordinator', 'worker', 'reviewer', 'reviewer-repair'], team.roles)
        self.assertIn('Missing expected criteria (1): ["dossier.txt est intact"]', team.repair_prompt)
        self.assertIn(
            'Invalid/unmatched or duplicate draft criteria (1): ["Aucun changement sur dossier.txt"]',
            team.repair_prompt,
        )
        self.assertIn('2 valid findings', team.repair_prompt)
        self.assertNotIn('unique-marker-nonblocking-1', team.repair_prompt)
        self.assertNotIn('unique-marker-nonblocking-2', team.repair_prompt)
        self.assertNotIn('\\u00e9', team.repair_prompt)

        # Persisted review.json keeps both canonical criteria AND restored valid findings
        review_files = list((self.root / 'state-rev-light-ok' / 'runs' / job).glob('attempt-1-*/review.json'))
        self.assertEqual(1, len(review_files))
        persisted = json.loads(review_files[0].read_text(encoding='utf-8'))
        self.assertEqual(criteria, [r['criterion'] for r in persisted['review']['results']])
        self.assertEqual(valid_findings, persisted['review']['findings'])
        # review_findings recorded once (from draft), never duplicated
        self.assertEqual(1, len(result['review_findings']))
        self.assertEqual(2, len(result['review_findings'][0]['findings']))

    def test_reviewer_repair_restores_valid_blocking_findings_and_triggers_diagnostician(self):
        blocking_finding = {
            'severity': 'high',
            'category': 'security',
            'file': 'files.txt',
            'title': 'Faille bloquante déjà détectée',
            'detail': 'Détail unique-marker-blocking-1 devant bloquer la vérification.',
            'reproduction': 'repro bloquante',
        }
        criteria = ['files.txt est sécurisé', 'dossier.txt est intact']

        class BlockingFindingPreservedTeam:
            def __init__(self):
                self.roles = []
                self.repair_prompt = ''
                self.worker_runs = 0

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                self.roles.append(role)
                if role == 'coordinator':
                    return {
                        'question': '',
                        'criteria': criteria,
                        'tasks': [{
                            'id': 'symlinks',
                            'instructions': 'Sécuriser files.txt',
                            'files': ['files.txt'],
                            'depends_on': [],
                            'visual': False,
                            'hints': ['files.txt:1'],
                        }],
                        'proofs': [],
                        'recreated_journeys': [],
                        'checks': [[sys.executable, '-c', "assert open('files.txt').read().strip().startswith('safe')"]],
                    }
                if role == 'worker':
                    self.worker_runs += 1
                    (cwd / 'files.txt').write_text('safe-v2\n' if self.worker_runs > 1 else 'safe\n', encoding='utf-8')
                    return 'ok'
                if role == 'reviewer':
                    if (cwd / 'files.txt').read_text(encoding='utf-8').strip() == 'safe':
                        return {
                            'results': [
                                {'criterion': 'files.txt est sécurisé', 'passed': True, 'evidence': 'ok'},
                                {'criterion': 'Aucun changement sur dossier.txt', 'passed': True, 'evidence': 'intact'},
                            ],
                            'findings': [blocking_finding],
                        }
                    return {
                        'results': [
                            {'criterion': 'files.txt est sécurisé', 'passed': True, 'evidence': 'safe-v2'},
                            {'criterion': 'dossier.txt est intact', 'passed': True, 'evidence': 'intact'},
                        ],
                        'findings': [],
                    }
                if role == 'reviewer-repair':
                    self.repair_prompt = prompt
                    return {
                        'results': [
                            {'criterion': 'files.txt est sécurisé', 'passed': True, 'evidence': 'ok'},
                            {'criterion': 'dossier.txt est intact', 'passed': True, 'evidence': 'intact'},
                        ],
                        'findings': [],
                    }
                if role == 'diagnostician':
                    return {
                        'tasks': ['symlinks'],
                        'replan': False,
                        'reason': 'Corriger la faille bloquante dans files.txt',
                    }
                raise AssertionError(f'Rôle inattendu: {role}')

        team = BlockingFindingPreservedTeam()
        factory = Factory(self.root / 'state-rev-light-block', team)
        factory.register('demo', self.repo, attempts=2)
        job = factory.submit('demo', 'Sécuriser files.txt', 'rev-light-block')
        with patch('softwarefactory.checks.sandbox_check', side_effect=_direct_sandbox_check):
            result = factory.run(job)

        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(2, result['attempt'])
        self.assertEqual(
            ['coordinator', 'worker', 'reviewer', 'reviewer-repair', 'diagnostician', 'worker', 'reviewer'],
            team.roles,
        )
        self.assertIn('1 valid findings', team.repair_prompt)
        self.assertNotIn('unique-marker-blocking-1', team.repair_prompt)
        attempt1_reviews = list((self.root / 'state-rev-light-block' / 'runs' / job).glob('attempt-1-*/review.json'))
        self.assertEqual(1, len(attempt1_reviews))
        persisted = json.loads(attempt1_reviews[0].read_text(encoding='utf-8'))
        self.assertEqual(criteria, [r['criterion'] for r in persisted['review']['results']])
        self.assertEqual([blocking_finding], persisted['review']['findings'])

    def test_reviewer_repair_sends_full_draft_when_findings_schema_is_invalid(self):
        invalid_finding = {
            'severity': 'not-a-severity',
            'category': 'logic',
            'file': 'files.txt',
            'title': 'Invalid finding marker',
            'detail': 'unique-invalid-finding-detail',
            'reproduction': '',
        }
        criteria = ['files.txt est sécurisé']

        class InvalidFindingsRepairTeam:
            def __init__(self):
                self.repair_prompt = ''

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                if role == 'coordinator':
                    return {
                        'question': '',
                        'criteria': criteria,
                        'tasks': [{
                            'id': 'symlinks',
                            'instructions': 'Sécuriser files.txt',
                            'files': ['files.txt'],
                            'depends_on': [],
                            'visual': False,
                            'hints': ['files.txt:1'],
                        }],
                        'proofs': [],
                        'recreated_journeys': [],
                        'checks': [[sys.executable, '-c', "assert open('files.txt').read().strip() == 'safe'"]],
                    }
                if role == 'worker':
                    (cwd / 'files.txt').write_text('safe\n', encoding='utf-8')
                    return 'ok'
                if role == 'reviewer':
                    return {
                        'results': [{'criterion': 'files.txt est sécurisé', 'passed': True, 'evidence': 'ok'}],
                        'findings': [invalid_finding],
                    }
                if role == 'reviewer-repair':
                    self.repair_prompt = prompt
                    return {
                        'results': [{'criterion': 'files.txt est sécurisé', 'passed': True, 'evidence': 'ok'}],
                        'findings': [{**invalid_finding, 'severity': 'low'}],
                    }
                raise AssertionError(f'Rôle inattendu: {role}')

        team = InvalidFindingsRepairTeam()
        factory = Factory(self.root / 'state-rev-invalid-findings', team)
        factory.register('demo', self.repo, attempts=2)
        job = factory.submit('demo', 'Sécuriser files.txt', 'rev-invalid-findings')
        with patch('softwarefactory.checks.sandbox_check', side_effect=_direct_sandbox_check):
            result = factory.run(job)

        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertIn('unique-invalid-finding-detail', team.repair_prompt)
        self.assertIn('not-a-severity', team.repair_prompt)
        self.assertNotIn('already preserved', team.repair_prompt)
        self.assertEqual(1, len(result['review_findings']))
        self.assertEqual('low', result['review_findings'][0]['findings'][0]['severity'])


if __name__ == '__main__':
    unittest.main()
