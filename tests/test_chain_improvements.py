from datetime import datetime, timedelta, timezone
import fcntl
import json
import sys
import tempfile
import unittest
from pathlib import Path

from softwarefactory import Factory, bugs, impact, kanban, pause, qa, rpc
from softwarefactory.cli import dispatch, parser
from softwarefactory.process import git
from softwarefactory.repo_digest import MAX_LISTED_FILES, build_repo_digest
from softwarefactory.storage import Busy


class ChainImprovementsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'dev')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        (self.repo / 'checkout.py').write_text('def total(items):\n    return sum(items)\n')
        (self.repo / 'test_checkout.py').write_text(
            'import unittest\nfrom checkout import total\n\n'
            'class T(unittest.TestCase):\n'
            '    def test_total(self):\n'
            '        self.assertEqual(3, total([1, 2]))\n'
        )
        (self.repo / 'tests').mkdir()
        (self.repo / 'tests' / 'storefront.spec.js').write_text(
            '// E2E test covering checkout total behavior\n'
            'test("checkout flow", () => { /* uses checkout */ });\n'
        )
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')

    def test_auto_guardrails_capture_high_and_distill_historical_and_recurring_bugs(self):
        factory = Factory(self.root / 'state-guardrails')
        factory.register('shop', self.repo)
        profile = factory.store.profile('shop')
        job = {'id': 'job-1', 'project': 'shop', 'profile': profile}

        # 1. Newly caught critical/high findings get an automatic guardrail; medium/low do not.
        recorded = bugs.record_caught_findings(
            factory.store,
            job,
            'abc123',
            'review',
            [
                {
                    'severity': 'high',
                    'category': 'security',
                    'file': 'checkout.py',
                    'title': 'Montant négatif accepté',
                    'detail': 'Les quantités négatives réduisent le total au lieu de lever une erreur.',
                },
                {
                    'severity': 'medium',
                    'category': 'edge-case',
                    'file': 'checkout.py',
                    'title': 'Liste vide non normalisée',
                    'detail': 'Détail mineur',
                },
            ],
        )
        self.assertTrue(recorded[0]['guardrail'].startswith('[security]'))
        self.assertEqual('', recorded[1]['guardrail'])

        # Resolve them as fixed (simulating a completed job).
        bugs.resolve_bugs_for_job(factory.store, 'job-1', 'abc123')

        # 2. Historical high bug stored WITHOUT guardrail (like legacy radis rows) is still distilled.
        bugs.record_bug(
            factory.store,
            'shop',
            profile,
            source='review',
            severity='critical',
            category='concurrency',
            title='Course critique sur le stock',
            observed='Deux achats simultanés décrémentent sous zéro.',
            file='stock.go',
            escaped=False,
            status='fixed',
            guardrail='',
        )

        # 3. Recurring medium bug (>=2 on same category + file) is distilled into a pattern guardrail.
        bugs.record_bug(
            factory.store,
            'shop',
            profile,
            source='review',
            severity='medium',
            category='edge-case',
            title='Arrondi centimes manquant',
            observed='Arrondi flottant',
            file='checkout.py',
            escaped=False,
            status='fixed',
            guardrail='',
        )

        guardrails = bugs.project_guardrails(factory.store, 'shop', profile, limit=10)
        rules = [g['guardrail'] for g in guardrails]
        self.assertTrue(any('Montant négatif accepté' in r for r in rules), rules)
        self.assertTrue(any('Course critique sur le stock' in r for r in rules), rules)
        self.assertTrue(any('Motif récurrent (2×)' in r and 'checkout.py' in r for r in rules), rules)

    def test_static_test_impact_repo_digest_and_engine_companion_augmentation(self):
        # Large repo (> MAX_LISTED_FILES) exposes test_files explicitly in repo_digest
        big_repo = self.root / 'big'
        big_repo.mkdir()
        git(big_repo, 'init', '-b', 'dev')
        git(big_repo, 'config', 'user.name', 'Test')
        git(big_repo, 'config', 'user.email', 'test@example.invalid')
        (big_repo / 'src').mkdir()
        for i in range(MAX_LISTED_FILES + 10):
            (big_repo / 'src' / f'mod_{i}.py').write_text(f'X = {i}\n')
        (big_repo / 'web' / 'tests').mkdir(parents=True)
        (big_repo / 'web' / 'tests' / 'storefront.spec.js').write_text('test("ok", () => {});\n')
        git(big_repo, 'add', '.')
        git(big_repo, 'commit', '-m', 'many files')

        digest = build_repo_digest(big_repo)
        self.assertNotIn('files', digest)
        self.assertIn('test_files', digest)
        self.assertIn('web/tests/storefront.spec.js', digest['test_files'])

        # Companion & related test discovery
        found = impact.find_related_tests(self.repo, ['checkout.py'])
        self.assertEqual(['test_checkout.py'], found['companions'])
        self.assertIn('tests/storefront.spec.js', found['related'])

        # Protected and proof-pinned companions are NEVER auto-added
        plan_protected = {
            'tasks': [{'id': 't1', 'files': ['checkout.py'], 'depends_on': []}],
            'proofs': [],
            'regressions': [],
        }
        added = impact.augment_plan_with_companion_tests(plan_protected, self.repo, ['test_checkout.py'])
        self.assertEqual({}, added)
        self.assertEqual(['checkout.py'], plan_protected['tasks'][0]['files'])

        plan_pinned = {
            'tasks': [{'id': 't1', 'files': ['checkout.py'], 'depends_on': []}],
            'proofs': [{'test_files': ['test_checkout.py']}],
            'regressions': [],
        }
        self.assertEqual({}, impact.augment_plan_with_companion_tests(plan_pinned, self.repo, []))

        # End-to-end: coordinator omits test_checkout.py, controller auto-adds it and alerts worker about storefront.spec.js
        seen_prompts = []

        class ImpactTeam:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                seen_prompts.append((role, prompt))
                if role == 'coordinator':
                    return {
                        'question': '',
                        'criteria': ['total doubles values'],
                        'tasks': [{
                            'id': 'checkout',
                            'instructions': 'Double total and update its unit test',
                            'files': ['checkout.py'],
                            'depends_on': [],
                            'visual': False,
                            'hints': ['checkout.py:1'],
                            'validation_criteria': ['total([1, 2]) returns 6'],
                            'verify_commands': [[sys.executable, '-m', 'unittest', 'test_checkout']],
                        }],
                        'proofs': [],
                        'recreated_journeys': [],
                        'checks': [[sys.executable, '-m', 'unittest', 'test_checkout']],
                    }
                if role == 'worker':
                    (cwd / 'checkout.py').write_text('def total(items):\n    return sum(items) * 2\n')
                    # Allowed because controller auto-augmented companion test_checkout.py!
                    (cwd / 'test_checkout.py').write_text(
                        'import unittest\nfrom checkout import total\n\n'
                        'class T(unittest.TestCase):\n'
                        '    def test_total(self):\n'
                        '        self.assertEqual(6, total([1, 2]))\n'
                    )
                    return 'ok'
                return {
                    'results': [{'criterion': 'total doubles values', 'passed': True, 'evidence': 'unittest OK'}],
                    'findings': [],
                }

        factory = Factory(self.root / 'state-impact', ImpactTeam())
        factory.register('shop', self.repo, attempts=1)
        result = factory.run(factory.submit('shop', 'Doubler le total', 'impact-1'))
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertIn('test_checkout.py', result['plan']['tasks'][0]['files'])
        worker_prompt = next(p for r, p in seen_prompts if r == 'worker')
        self.assertIn('tests/storefront.spec.js', worker_prompt)

    def test_periodic_auto_qa_policy_triggers_respects_cooldown_merges_and_kanban(self):
        factory = Factory(self.root / 'state-qa')
        factory.register('shop', self.repo, checks=[[sys.executable, '-m', 'unittest', 'test_checkout']])
        board = self.root / 'kanban.json'
        kanban.configure(factory.store, board)

        # Disabled by default
        self.assertFalse(qa.auto_policy(factory.store)['enabled'])
        self.assertEqual([], qa.due_projects(factory.store))

        # Enable via CLI `sf qa auto`
        cli = parser()
        pol = dispatch(
            factory,
            cli.parse_args(['qa', 'auto', '--on', '--min-merges', '2', '--cooldown', '3600', '--static-only']),
        )
        self.assertTrue(pol['enabled'])
        self.assertEqual(2, pol['min_merges'])
        self.assertEqual(3600, pol['cooldown_seconds'])
        self.assertTrue(pol['static_only'])

        # RPC overview exposes qa_auto_policy and policy.qa_auto.set updates it
        overview = rpc.invoke(factory, 'overview')
        self.assertTrue(overview['qa_auto_policy']['enabled'])
        updated = rpc.invoke(factory, 'policy.qa_auto.set', {'min_merges': 2, 'cooldown_seconds': 600})
        self.assertEqual(600, updated['cooldown_seconds'])

        # First time (no prior QA run): project is due immediately
        due = qa.due_projects(factory.store)
        self.assertEqual(['shop'], [d['project'] for d in due])

        # Kanban sync_board schedules QA via qa_launcher
        launched_qa = []
        sync_res = kanban.sync_board(
            factory,
            kanban_file=board,
            launch=True,
            launcher=lambda jid: None,
            merge_launcher=lambda r, s: None,
            ideas_launcher=lambda p: None,
            refine_idea_launcher=lambda t: None,
            unblock_launcher=lambda j: None,
            publish_pr_launcher=lambda j: None,
            qa_launcher=lambda proj, opts: launched_qa.append((proj, opts)),
        )
        self.assertEqual(['shop'], sync_res['qa_launched'])
        self.assertEqual(1, len(launched_qa))
        self.assertTrue(launched_qa[0][1]['create_kanban'])

        # Per-project lock prevents concurrent QA runs
        lock_path = qa._project_lock_path(factory.store, 'shop')
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open('a') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual([], qa.due_projects(factory.store))
            with self.assertRaises(Busy):
                qa.run_audit(factory, 'shop', static_only=True)

        # Run actual static QA audit (verifies target_rev fix too!)
        report = qa.run_audit(factory, 'shop', static_only=True, explore=False)
        self.assertEqual('passed', report['state'])
        self.assertEqual('dev', report['rev'])

        # Same SHA -> not due even after cooldown
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        self.assertEqual([], qa.due_projects(factory.store, now=later))

        # 1 new commit (< min_merges=2) -> still not due
        (self.repo / 'notes.txt').write_text('c1\n')
        git(self.repo, 'add', 'notes.txt')
        git(self.repo, 'commit', '-m', 'c1')
        self.assertEqual([], qa.due_projects(factory.store, now=later))

        # 2nd new commit (== min_merges=2): blocked during cooldown, due after cooldown
        (self.repo / 'notes.txt').write_text('c2\n')
        git(self.repo, 'commit', '-am', 'c2')
        self.assertEqual([], qa.due_projects(factory.store, now=datetime.now(timezone.utc)))
        self.assertEqual(['shop'], [d['project'] for d in qa.due_projects(factory.store, now=later)])

        # Paused project is skipped
        pause.pause_project(factory, 'shop')
        self.assertEqual([], qa.due_projects(factory.store, now=later))


if __name__ == '__main__':
    unittest.main()
