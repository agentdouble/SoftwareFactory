import fcntl
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from softwarefactory import (
    Factory,
    FactoryError,
    bugs,
    ideas,
    kanban,
    merge_queue,
    pause,
    providers,
    pull_inbox,
    unblocker,
    usage,
)
from softwarefactory.agy import Agy, COORDINATOR_DENIED_COMMANDS, review_evidence
from softwarefactory.claude import Claude
from softwarefactory.process import git
from softwarefactory.storage import Busy


def _init_repo(root: Path, name='repo') -> Path:
    repo = root / name
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, 'init', '-b', 'dev')
    git(repo, 'config', 'user.name', 'Test')
    git(repo, 'config', 'user.email', 'test@example.invalid')
    (repo / 'app.py').write_text('VALUE = "old"\n', encoding='utf-8')
    (repo / 'package-lock.json').write_text('{"lockfileVersion": 3}\n', encoding='utf-8')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'init')
    return repo.resolve()


def _init_fake_sf_repo(root: Path) -> Path:
    repo = root / 'fake-sf'
    (repo / 'softwarefactory').mkdir(parents=True)
    (repo / 'tests').mkdir(parents=True)
    (repo / 'softwarefactory' / '__init__.py').write_text('', encoding='utf-8')
    (repo / 'softwarefactory' / 'helper.py').write_text('def ok():\n    return False\n', encoding='utf-8')
    (repo / 'tests' / 'test_helper.py').write_text(
        'import unittest\nfrom softwarefactory.helper import ok\n\n'
        'class T(unittest.TestCase):\n'
        '    def test_ok(self):\n'
        '        self.assertTrue(ok())\n',
        encoding='utf-8',
    )
    git(repo, 'init', '-b', 'feat/agent-settings')
    git(repo, 'config', 'user.name', 'Test')
    git(repo, 'config', 'user.email', 'test@example.invalid')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'initial sf')
    return repo.resolve()


class CostOptimizationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = _init_repo(self.root)
        self.sf_repo = _init_fake_sf_repo(self.root)
        self.factory = Factory(self.root / 'home')
        self.store = self.factory.store
        self.board = self.root / 'kanban.json'
        kanban.configure(self.store, self.board)
        self.factory.register('demo', self.repo, checks=[[sys.executable, '-c', "assert 'new' in open('app.py').read()"]])

    def _build_candidate_job(self, source='manual:cand'):
        job = self.factory.submit('demo', 'Mettre VALUE à new', source)
        plan = {
            'question': '',
            'criteria': ['VALUE vaut new'],
            'tasks': [{'id': 'update', 'instructions': 'Mettre new', 'files': ['app.py'], 'depends_on': [], 'visual': False}],
            'proofs': [],
            'recreated_journeys': [],
            'checks': [[sys.executable, '-c', "assert 'new' in open('app.py').read()"]],
        }
        bare = self.store.directory(job) / 'objects.git'
        git(self.store.directory(job), 'init', '--bare', str(bare))
        base = self.store.job(job)['base']
        git(bare, 'fetch', '--no-tags', str(self.repo), base)
        tree = self.root / f'build-{job[:6]}'
        git(bare, 'worktree', 'add', '--detach', tree, base)
        (tree / 'app.py').write_text('VALUE = "new"\n', encoding='utf-8')
        git(tree, 'add', 'app.py')
        git(tree, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'update')
        cand = git(tree, 'rev-parse', 'HEAD')
        git(bare, 'worktree', 'remove', '--force', tree)
        self.store.record(job, 'running', '1', state='running', attempt=1)
        self.store.record(job, 'planned', 'update', plan=json.dumps(plan))
        self.store.record(job, 'integrated', cand, candidate=cand)
        return job, cand

    def test_unblocker_fix_sf_uses_verify_resume_and_skips_redundant_workers(self):
        job, _cand = self._build_candidate_job('manual:ub-verify')
        self.store.record(job, 'failed', 'sandbox GOCACHE error', state='failed', feedback='sandbox GOCACHE error')

        class _FixSF:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                output.mkdir(parents=True, exist_ok=True)
                if role == 'unblocker':
                    return {
                        'category': 'sf_bug',
                        'action': 'fix_sf',
                        'summary': 'Bug sandbox SF',
                        'sf_fix_instructions': 'Fix ok()',
                        'sf_test_modules': ['tests/test_helper.py'],
                        'resume_feedback': 'Sandbox corrigé, re-vérifier le candidat.',
                        'human_message': '',
                        'related_job_ids': [],
                    }
                (Path(cwd) / 'softwarefactory' / 'helper.py').write_text('def ok():\n    return True\n', encoding='utf-8')
                return {'fixed': True, 'summary': 'ok() corrigé', 'test_modules': ['tests/test_helper.py'], 'commit_message': 'Fix ok'}

        self.factory.agent = _FixSF()
        report = unblocker.run(self.factory, job_id=job, sf_repo=self.sf_repo, dispatch=False)
        self.assertEqual('fixed_sf', report['state'])
        after = self.store.job(job)
        self.assertEqual('verify_resume', after['state'])
        self.assertEqual('', after['feedback'])
        resumed_ev = next(e for e in reversed(self.store.events(job)) if e['kind'] == 'resumed')
        self.assertIn('Sandbox corrigé', resumed_ev['detail'])

        # Running the resumed job must NOT invoke workers again — only reviewer!
        roles = []

        class _VerifyOnlyAgent:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                roles.append(role)
                if role == 'reviewer':
                    return {'results': [{'criterion': 'VALUE vaut new', 'passed': True, 'evidence': 'check OK'}], 'findings': []}
                raise AssertionError(f'Ne doit pas invoquer {role} sur verify_resume')

        self.factory.agent = _VerifyOnlyAgent()
        result = self.factory.run(job)
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(['reviewer'], roles)

    def test_pause_and_reviewer_crash_after_integrated_preserve_verify_resume(self):
        # 1. stop_active after integrated moves job to verify_resume instead of retry
        job, _cand = self._build_candidate_job('manual:pause-verify')
        res = pause.pause_project(self.factory, 'demo', reason='pause test', stop=True, sync_kanban=False)
        self.assertEqual([job], res['paused_jobs'])
        paused_job = self.store.job(job)
        self.assertEqual('verify_resume', paused_job['state'])
        self.assertEqual('', paused_job['feedback'])
        pause.unpause_project(self.factory, 'demo', dispatch=False)

        # 2. Transient reviewer crash on attempt 1 retries straight to verification on attempt 2 (no second worker!)
        calls = []

        class _FlakyReviewerTeam:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                calls.append(role)
                if role == 'coordinator':
                    return {
                        'question': '',
                        'criteria': ['VALUE vaut new'],
                        'tasks': [{'id': 'update', 'instructions': 'Mettre new', 'files': ['app.py'], 'depends_on': [], 'visual': False}],
                        'proofs': [],
                        'recreated_journeys': [],
                        'checks': [[sys.executable, '-c', "assert 'new' in open('app.py').read()"]],
                    }
                if role == 'worker':
                    (cwd / 'app.py').write_text('VALUE = "new"\n', encoding='utf-8')
                    return 'ok'
                if role == 'reviewer':
                    if calls.count('reviewer') == 1:
                        raise FactoryError('agy CLI transient error')
                    return {'results': [{'criterion': 'VALUE vaut new', 'passed': True, 'evidence': 'ok'}], 'findings': []}
                raise AssertionError(role)

        factory2 = Factory(self.root / 'home-flaky', agent=_FlakyReviewerTeam())
        factory2.register('demo', self.repo, attempts=2)
        job2 = factory2.submit('demo', 'Passer à new', 'manual:flaky-rev')
        res2 = factory2.run(job2)
        self.assertEqual('verified', res2['state'], res2['feedback'])
        self.assertEqual(['coordinator', 'worker', 'reviewer', 'reviewer'], calls)

    def test_unblocker_deduplicates_shared_error_signature_and_wakes_all_siblings(self):
        j1, _ = self._build_candidate_job('manual:dup-1')
        j2, _ = self._build_candidate_job('manual:dup-2')
        err1 = 'sandbox-exec failed: open /Users/alice/runs/attempt-1-111/go-build: operation not permitted (PR #4)'
        err2 = 'sandbox-exec failed: open /Users/bob/runs/attempt-3-999/go-build: operation not permitted (PR #9)'
        self.store.record(j1, 'failed', err1, state='failed', feedback=err1)
        self.store.record(j2, 'failed', err2, state='failed', feedback=err2)
        unblocker.policy(self.store, enabled=True, max_parallel=4, cooldown_seconds=0)

        # Even with max_parallel=4, identical normalized errors select ONLY ONE unblocker!
        batch = unblocker.find_next_blocked_batch(self.store)
        self.assertEqual(1, len(batch))
        self.assertEqual(batch[0]['job_id'], j1)

        # Holding active lock + error_signature for j1 blocks concurrent run on j2 with Busy
        sig = batch[0]['error_signature']
        lock_file = unblocker._job_lock_path(self.store, j1)
        with lock_file.open('a') as lf:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            unblocker._write_active(
                self.store,
                {'run_id': 'live', 'job_id': j1, 'project': 'demo', 'stage': 'diagnosing', 'error_signature': sig},
                job_id=j1,
            )
            try:
                self.assertEqual([], unblocker.find_next_blocked_batch(self.store))
                with self.assertRaises(Busy):
                    unblocker.run(self.factory, job_id=j2, sf_repo=self.sf_repo, dispatch=False)
            finally:
                unblocker._write_active(self.store, None, job_id=j1)
                fcntl.flock(lf, fcntl.LOCK_UN)

        # Fixing SF on j1 automatically wakes sibling j2 too (even when diagnosis leaves related_job_ids empty!)
        class _FixWithoutRelated:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                output.mkdir(parents=True, exist_ok=True)
                if role == 'unblocker':
                    return {
                        'category': 'sf_bug',
                        'action': 'fix_sf',
                        'summary': 'Bug sandbox partagé',
                        'sf_fix_instructions': 'Fix ok()',
                        'sf_test_modules': ['tests/test_helper.py'],
                        'resume_feedback': 'Corrigé',
                        'human_message': '',
                        'related_job_ids': [],
                    }
                (Path(cwd) / 'softwarefactory' / 'helper.py').write_text('def ok():\n    return True\n', encoding='utf-8')
                return {'fixed': True, 'summary': 'ok()', 'test_modules': ['tests/test_helper.py'], 'commit_message': 'Fix'}

        self.factory.agent = _FixWithoutRelated()
        report = unblocker.run(self.factory, job_id=j1, sf_repo=self.sf_repo, dispatch=False)
        self.assertEqual('fixed_sf', report['state'])
        self.assertEqual([j1, j2], report['resumed_jobs'])
        self.assertEqual('verify_resume', self.store.job(j1)['state'])
        self.assertEqual('verify_resume', self.store.job(j2)['state'])

    def test_merge_fast_path_skips_llm_on_unchanged_dev_and_reviews_delta_when_dev_advances(self):
        slug = 'owner/demo'
        remote = self.root / 'remote.git'
        git(self.root, 'init', '--bare', remote)
        git(self.repo, 'remote', 'add', 'origin', str(remote))
        git(self.repo, 'push', 'origin', 'dev')
        base_sha = git(self.repo, 'rev-parse', 'dev')

        # Build PR #1 branch off base_sha
        git(self.repo, 'checkout', '-b', 'feat/pr-1')
        (self.repo / 'app.py').write_text('VALUE = "new"\n', encoding='utf-8')
        git(self.repo, 'add', 'app.py')
        git(self.repo, 'commit', '-m', 'update app')
        git(self.repo, 'push', 'origin', 'feat/pr-1')
        pr_head = git(self.repo, 'rev-parse', 'HEAD')
        git(remote, 'update-ref', 'refs/pull/1/head', pr_head)
        git(self.repo, 'checkout', 'dev')

        # Register verified SF job on base_sha matching PR #1
        job = self.factory.submit('demo', 'Passer VALUE à new', 'manual:fast-merge')
        plan = {
            'question': '',
            'criteria': ['VALUE vaut new'],
            'tasks': [{'id': 'update', 'instructions': 'update', 'files': ['app.py'], 'depends_on': [], 'visual': False}],
            'proofs': [],
            'recreated_journeys': [],
            'checks': [[sys.executable, '-c', "assert 'new' in open('app.py').read()"]],
        }
        pr_url = f'https://github.com/{slug}/pull/1'
        self.store.record(job, 'planned', 'update', plan=json.dumps(plan))
        self.store.record(job, 'verified', pr_head, state='verified', candidate=pr_head)
        with self.store.connection() as db:
            db.execute(
                "INSERT INTO task_outputs(job,task,wave,source,head,base_sha,base_ref,slug,state,url) VALUES (?,?,?,?,?,?,?,'owner/demo','opened',?)",
                (job, 'update', base_sha, pr_head, pr_head, base_sha, 'dev', pr_url),
            )

        pr_obj = {
            'number': 1,
            'title': 'update',
            'state': 'open',
            'draft': False,
            'merged': False,
            'mergeable': True,
            'html_url': pr_url,
            'head': {'sha': pr_head, 'ref': 'feat/pr-1', 'repo': {'full_name': slug}},
            'base': {'sha': base_sha, 'ref': 'dev', 'repo': {'full_name': slug}},
        }

        def fake_api(repo, path, data=None, method='GET', pages=False):
            if path == f'repos/{slug}':
                return {'allow_merge_commit': True}
            if path == f'repos/{slug}/pulls/1':
                return json.loads(json.dumps(pr_obj))
            if path == f'repos/{slug}/pulls/1/merge' and method == 'PUT':
                pr_obj['merged'] = True
                pr_obj['state'] = 'closed'
                pr_obj['merge_commit_sha'] = pr_head
                return {'merged': True, 'sha': pr_head}
            raise AssertionError((method, path))

        def fake_gh(repo, *args):
            return json.dumps({
                'reviewDecision': '',
                'statusCheckRollup': [],
                'headRefOid': pr_obj['head']['sha'],
                'baseRefOid': pr_obj['base']['sha'],
                'baseRefName': 'dev',
            })

        merge_queue.enqueue(self.store, slug, [pull_inbox.card(pr_obj)], 'agent', 'agy', 'demo', effort='medium')
        with (
            patch('softwarefactory.pull_inbox.origin', return_value=(str(remote), slug)),
            patch('softwarefactory.pull_inbox.api', side_effect=fake_api),
            patch('softwarefactory.pull_inbox.gh', side_effect=fake_gh),
            patch('softwarefactory.pull_inbox._verify_pr_for_merge', return_value=('ok', pr_obj)),
            patch('softwarefactory.pull_inbox.providers.adapter') as adapter_mock,
        ):
            merge_queue.drain(self.store, slug, lambda item, fd: pull_inbox.merge(self.store, self.repo, item, fd))

        adapter_mock.assert_not_called()
        row, = merge_queue.entries(self.store, slug)
        self.assertEqual('merged', row['state'])
        self.assertIn('Déjà vérifiée par le reviewer', row['detail'])

        # Now advance dev and re-run merge on PR #2 -> merge-reviewer MUST run with dev delta & skip duplicate checks!
        (self.repo / 'other.txt').write_text('dev advanced\n', encoding='utf-8')
        git(self.repo, 'add', 'other.txt')
        git(self.repo, 'commit', '-m', 'advance dev on other file')
        git(self.repo, 'push', 'origin', 'dev')
        new_dev = git(self.repo, 'rev-parse', 'dev')
        git(remote, 'update-ref', 'refs/pull/2/head', pr_head)
        pr2_url = f'https://github.com/{slug}/pull/2'
        pr2_obj = json.loads(json.dumps(pr_obj))
        pr2_obj.update(number=2, merged=False, state='open', html_url=pr2_url)
        pr2_obj['base']['sha'] = new_dev
        with self.store.connection() as db:
            db.execute("UPDATE task_outputs SET url=? WHERE job=?", (pr2_url, job))

        def fake_api2(repo, path, data=None, method='GET', pages=False):
            if path == f'repos/{slug}':
                return {'allow_merge_commit': True}
            if path == f'repos/{slug}/pulls/2':
                return json.loads(json.dumps(pr2_obj))
            if path == f'repos/{slug}/pulls/2/merge' and method == 'PUT':
                pr2_obj['merged'] = True
                pr2_obj['state'] = 'closed'
                pr2_obj['merge_commit_sha'] = pr_head
                return {'merged': True, 'sha': pr_head}
            raise AssertionError((method, path))

        def fake_gh2(repo, *args):
            return json.dumps({
                'reviewDecision': '',
                'statusCheckRollup': [],
                'headRefOid': pr2_obj['head']['sha'],
                'baseRefOid': pr2_obj['base']['sha'],
                'baseRefName': 'dev',
            })

        seen_prompts = []

        class _DeltaReviewer:
            def invoke(self, role, prompt, tree, output, deadline, fd, model):
                seen_prompts.append(prompt)
                return {
                    'approve': True,
                    'reason': 'Intégration OK',
                    'checks': [[sys.executable, '-c', "assert 'new' in open('app.py').read()"]],
                    'findings': [],
                }

        merge_queue.enqueue(self.store, slug, [pull_inbox.card(pr2_obj)], 'agent', 'agy', 'demo', effort='medium')
        with (
            patch('softwarefactory.pull_inbox.origin', return_value=(str(remote), slug)),
            patch('softwarefactory.pull_inbox.api', side_effect=fake_api2),
            patch('softwarefactory.pull_inbox.gh', side_effect=fake_gh2),
            patch('softwarefactory.pull_inbox._verify_pr_for_merge', return_value=('ok', pr2_obj)),
            patch('softwarefactory.pull_inbox.providers.adapter', return_value=_DeltaReviewer()),
            patch('softwarefactory.pull_inbox.sandbox_check') as check_mock,
        ):
            merge_queue.drain(self.store, slug, lambda item, fd: pull_inbox.merge(self.store, self.repo, item, fd))

        self.assertEqual(1, len(seen_prompts))
        self.assertIn('advance dev on other file', seen_prompts[0])
        self.assertIn('Do NOT execute builds or test suites', seen_prompts[0])
        # Duplicate check already verified in _verify_pr_for_merge was NOT re-executed a 3rd time!
        check_mock.assert_not_called()

    def test_effort_override_rewrites_agy_slug_blocks_readonly_cmds_and_filters_diff(self):
        profile = {
            'provider': 'agy',
            'effort': 'xhigh',
            'model': 'gemini-4-neon-xhigh',
            'roles': {
                'coordinator': {'provider': 'agy', 'effort': 'xhigh', 'model': 'gemini-4-neon-xhigh'},
                'worker': {'provider': 'agy', 'effort': 'high', 'model': 'gemini-4-neon-medium'},
                'reviewer': {'provider': 'agy', 'effort': 'high', 'model': 'gemini-4-carbon-high'},
            },
        }
        # Downgrade on coordinator-repair / revision-router rewrites slug cleanly
        self.assertEqual('gemini-4-neon-low', providers.for_role(profile, 'coordinator-repair', effort_override='low')['model'])
        self.assertEqual('gemini-4-carbon-low', providers.for_role(profile, 'revision-router', effort_override='low')['model'])
        # Escalate detects encoded 'medium' tier in gemini-4-neon-medium and escalates to 'high'
        self.assertEqual('high', providers.escalate_effort('agy', 'high', model='gemini-4-neon-medium'))
        self.assertEqual('gemini-4-neon-high', providers.for_role(profile, 'worker', effort_override='high')['model'])

        # Agy denies heavy commands & unsandboxed(*) for reviewer/merge-reviewer/ideator
        def fake_agy(command, cwd, log, *args, **kwargs):
            log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': {}}}) + '\n')

        for role in ('reviewer', 'merge-reviewer', 'ideator', 'revision-router'):
            with patch('softwarefactory.agy.execute', side_effect=fake_agy) as call:
                Agy('medium').invoke(role, 'inspect', self.repo, self.root / role, None, 1, 'gemini-4-neon-medium')
            cmd = call.call_args.args[0]
            settings = json.loads(cmd[cmd.index('--settings') + 1])
            deny = settings['permissions']['deny']
            self.assertIn('unsandboxed(*)', deny)
            for rule in COORDINATOR_DENIED_COMMANDS:
                self.assertIn(rule, deny)
            content = json.loads(call.call_args.args[5])['message']['content']
            self.assertIn('never call update_steps', content)

        # Claude passes --setting-sources project
        def fake_claude(command, cwd, log, *args, **kwargs):
            log.write_text(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'ok'}) + '\n')

        with patch('softwarefactory.claude.execute', side_effect=fake_claude) as call:
            Claude('medium').invoke('worker', 'go', self.repo, self.root / 'claude-out', None, 1, 'sonnet')
        claude_cmd = call.call_args.args[0]
        self.assertEqual('project', claude_cmd[claude_cmd.index('--setting-sources') + 1])

        # review_evidence excludes package-lock.json noise from diff body while keeping --stat and incremental.patch
        base = git(self.repo, 'rev-parse', 'HEAD')
        (self.repo / 'app.py').write_text('VALUE = "mid"\n', encoding='utf-8')
        (self.repo / 'package-lock.json').write_text('{"lockfileVersion": 3, "huge": "noise"}\n', encoding='utf-8')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'mid')
        mid = git(self.repo, 'rev-parse', 'HEAD')
        (self.repo / 'app.py').write_text('VALUE = "final"\n', encoding='utf-8')
        git(self.repo, 'add', 'app.py')
        git(self.repo, 'commit', '-m', 'final')
        head = git(self.repo, 'rev-parse', 'HEAD')
        patch_path, _ = review_evidence(self.root / 'rev-ev', self.repo, base, head, [], previous_sha=mid)
        patch_txt = patch_path.read_text(encoding='utf-8')
        self.assertIn('package-lock.json', patch_txt)  # listed in --stat
        self.assertNotIn('"huge": "noise"', patch_txt)  # excluded from diff hunks
        inc = patch_path.parent / 'incremental.patch'
        self.assertTrue(inc.is_file())
        self.assertIn('+VALUE = "final"', inc.read_text(encoding='utf-8'))

    def test_ideator_uses_repo_digest_and_same_sha_cooldown(self):
        ideas.policy(self.store, 'demo', enabled=True, max_ideas=2, guidance='Fiabilité')
        captured = {}

        class _FakeIdeator:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                captured['prompt'] = prompt
                return {
                    'summary': '2 idées',
                    'ideas': [
                        {'title': 'Valider config', 'description': 'Vérifier les champs.', 'rationale': 'robuste'},
                    ],
                }

        self.factory.agent = _FakeIdeator()
        rep = ideas.generate(self.factory, 'demo')
        self.assertEqual('ok', rep['state'])
        self.assertIn('"repo_digest"', captured['prompt'])
        self.assertNotIn('"tracked_files"', captured['prompt'])
        self.assertIn('8-15 focused files max', captured['prompt'])

        # When previous run created ideas and the user emptied the ideas column, auto-trigger immediately even on same SHA
        profile = self.store.profile('demo')
        now = datetime.now(timezone.utc)
        self.assertTrue(ideas.should_auto_generate(self.store, 'demo', profile, [], now=now + timedelta(seconds=10)))

        # When a run finds 0 new ideas on the same SHA, apply the 30 min same-SHA cooldown to avoid idle loops
        class _EmptyIdeator:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                return {'summary': 'Rien à proposer', 'ideas': []}

        self.factory.agent = _EmptyIdeator()
        rep_empty = ideas.generate(self.factory, 'demo', force=True)
        self.assertEqual('ok', rep_empty['state'])
        self.assertEqual([], rep_empty['created'])

        now = datetime.now(timezone.utc)
        self.assertFalse(ideas.should_auto_generate(self.store, 'demo', profile, [], now=now + timedelta(minutes=5)))
        # After cooldown expires OR when dev advances to a new commit, auto-generation is allowed again
        self.assertTrue(ideas.should_auto_generate(self.store, 'demo', profile, [], now=now + timedelta(minutes=35)))
        (self.repo / 'app.py').write_text('VALUE = "next"\n', encoding='utf-8')
        git(self.repo, 'add', 'app.py')
        git(self.repo, 'commit', '-m', 'advance dev')
        self.assertTrue(ideas.should_auto_generate(self.store, 'demo', profile, [], now=now + timedelta(minutes=2)))

    def test_usage_telemetry_parses_all_providers_and_surfaces_in_metrics_and_status(self):
        job = self.factory.submit('demo', 'Mesurer les tokens', 'manual:usage')
        agy_log = self.root / 'agy.log'
        agy_log.write_text(
            json.dumps({'event': 'init', 'init': {'model': 'gemini-4-neon-medium'}}) + '\n'
            + json.dumps({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'state': 'DONE'}}) + '\n'
            + json.dumps({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'state': 'DONE'}}) + '\n'
            + json.dumps({
                'event': 'result',
                'result': {
                    'status': 'SUCCESS',
                    'duration_seconds': 12.5,
                    'usage': {'input_tokens': 10000, 'output_tokens': 2000, 'thinking_tokens': 1000, 'cache_read_tokens': 40000},
                },
            }) + '\n',
            encoding='utf-8',
        )
        claude_log = self.root / 'claude.log'
        claude_log.write_text(
            json.dumps({
                'type': 'result',
                'subtype': 'success',
                'is_error': False,
                'num_turns': 5,
                'duration_ms': 8000,
                'total_cost_usd': 0.25,
                'modelUsage': {'claude-sonnet-5-5': {}},
                'usage': {
                    'input_tokens': 50,
                    'output_tokens': 1000,
                    'cache_read_input_tokens': 20000,
                    'cache_creation_input_tokens': 5000,
                    'output_tokens_details': {'thinking_tokens': 400},
                },
            }) + '\n',
            encoding='utf-8',
        )
        codex_log = self.root / 'codex.log'
        codex_log.write_text('model: gpt-6.2-sol\ntokens used\n12,345\n', encoding='utf-8')

        usage.record_from_log(self.store, agy_log, scope='job', job_id=job, project='demo', role='coordinator', provider='agy', effort='medium')
        usage.record_from_log(self.store, claude_log, scope='job', job_id=job, project='demo', role='reviewer', provider='claude', effort='medium')
        usage.record_from_log(self.store, codex_log, scope='job', job_id=job, project='demo', role='worker', provider='codex', effort='high')

        st = self.factory.status(job)['usage']
        self.assertEqual(3, st['calls'])
        self.assertEqual(22395, st['input_tokens'])
        self.assertEqual(3000, st['output_tokens'])
        self.assertEqual(1400, st['thinking_tokens'])
        self.assertEqual(60000, st['cache_read_tokens'])
        self.assertEqual(5000, st['cache_creation_tokens'])
        self.assertAlmostEqual(0.25, st['cost_usd'])
        self.assertIn('coordinator', st['by_role'])
        self.assertIn('reviewer', st['by_role'])
        self.assertIn('claude', st['by_provider'])

        m = bugs.metrics(self.store, 'demo')['usage']
        self.assertEqual(3, m['calls'])
        self.assertEqual(st['weighted_units'], m['weighted_units'])

    def test_worker_receives_isolated_cache_env_and_cleans_up(self):
        factory = Factory(self.root / 'home-env')
        factory.register('demo', self.repo, checks=[[sys.executable, '-c', "assert 'new' in open('app.py').read()"]])
        providers.select(factory.store, 'agy', 'medium', 'gemini-4-neon-medium', role='coordinator')
        providers.select(factory.store, 'agy', 'medium', 'gemini-4-neon-medium', role='worker')
        providers.select(factory.store, 'agy', 'medium', 'gemini-4-carbon-medium', role='reviewer')

        seen_envs = {}
        cache_dirs = []

        def fake_agy(command, cwd, log, *args, env=None, **kwargs):
            if '--mode' in command:
                seen_envs['worker'] = env
                if env and env.get('GOCACHE'):
                    cache_dirs.append(Path(env['GOCACHE']).parent)
                    self.assertTrue(Path(env['GOCACHE']).is_dir())
                (cwd / 'app.py').write_text('VALUE = "new"\n', encoding='utf-8')
                log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok'}}) + '\n')
                return
            schema = json.loads(command[command.index('--json-schema') + 1])
            if 'tasks' in schema['properties']:
                seen_envs['coordinator'] = env
                plan = {
                    'question': '',
                    'criteria': ['VALUE vaut new'],
                    'tasks': [{'id': 'upd', 'instructions': 'Mettre new', 'files': ['app.py'], 'depends_on': [], 'visual': False}],
                    'proofs': [],
                    'recreated_journeys': [],
                    'checks': [[sys.executable, '-c', "assert 'new' in open('app.py').read()"]],
                }
                log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': plan}}) + '\n')
            else:
                seen_envs['reviewer'] = env
                rev = {'results': [{'criterion': 'VALUE vaut new', 'passed': True, 'evidence': 'ok'}], 'findings': []}
                log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': rev}}) + '\n')

        job = factory.submit('demo', 'Passer VALUE à new', 'manual:env-worker')
        with patch('softwarefactory.agy.execute', side_effect=fake_agy):
            res = factory.run(job)
        self.assertEqual('verified', res['state'], res['feedback'])
        self.assertIsNone(seen_envs['coordinator'])
        self.assertIsNone(seen_envs['reviewer'])
        self.assertIsInstance(seen_envs['worker'], dict)
        self.assertEqual('off', seen_envs['worker']['GOTELEMETRY'])
        self.assertTrue(seen_envs['worker']['GOCACHE'])
        self.assertTrue(seen_envs['worker']['CLANG_MODULE_CACHE_PATH'])
        # Temporary scratch cache directory is cleaned up after worker exits
        self.assertEqual(1, len(cache_dirs))
        self.assertFalse(cache_dirs[0].exists())

    def test_disjoint_dev_delta_fast_path_skips_reviewer_and_guards_shared_or_ancestor_dirs(self):
        remote = self.root / 'remote-disjoint.git'
        git(self.root, 'init', '--bare', remote)
        git(self.repo, 'remote', 'add', 'origin', remote)
        (self.repo / 'frontend' / 'src' / 'pages').mkdir(parents=True)
        (self.repo / 'frontend' / 'src' / 'pages' / 'Studio.tsx').write_text('export const S = 1;\n', encoding='utf-8')
        (self.repo / 'frontend' / 'src' / 'App.tsx').write_text('export const App = 1;\n', encoding='utf-8')
        (self.repo / 'docs').mkdir(parents=True)
        (self.repo / 'docs' / 'guide.md').write_text('# Guide\n', encoding='utf-8')
        (self.repo / 'package.json').write_text('{"name":"demo"}\n', encoding='utf-8')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'seed layout')
        git(self.repo, 'push', '-u', 'origin', 'dev')
        base_sha = git(self.repo, 'rev-parse', 'dev')

        git(self.repo, 'checkout', '-b', 'feat/studio-pr')
        (self.repo / 'frontend' / 'src' / 'pages' / 'Studio.tsx').write_text('export const S = 2;\n', encoding='utf-8')
        git(self.repo, 'add', 'frontend/src/pages/Studio.tsx')
        git(self.repo, 'commit', '-m', 'update studio page')
        git(self.repo, 'push', 'origin', 'feat/studio-pr')
        pr_head = git(self.repo, 'rev-parse', 'HEAD')
        git(remote, 'update-ref', 'refs/pull/10/head', pr_head)
        git(remote, 'update-ref', 'refs/pull/11/head', pr_head)

        # Advance dev strictly on disjoint docs/ directory
        git(self.repo, 'checkout', 'dev')
        (self.repo / 'docs' / 'guide.md').write_text('# Guide v2\n', encoding='utf-8')
        git(self.repo, 'add', 'docs/guide.md')
        git(self.repo, 'commit', '-m', 'update docs only')
        git(self.repo, 'push', 'origin', 'dev')
        dev_docs = git(self.repo, 'rev-parse', 'dev')

        slug = 'owner/demo'
        factory = Factory(self.store.home)
        factory.register('demo', self.repo, checks=[[sys.executable, '-c', 'assert True']])
        job = factory.submit('demo', 'Mettre à jour Studio', 'manual:disjoint')
        plan = {
            'question': '',
            'criteria': ['Studio passe à 2'],
            'tasks': [{
                'id': 'studio',
                'instructions': 'Modifier Studio.tsx pour passer S à 2',
                'files': ['frontend/src/pages/Studio.tsx'],
                'depends_on': [],
                'hints': ['frontend/src/pages/Studio.tsx:1 export const S'],
            }],
            'proofs': [],
            'checks': [[sys.executable, '-c', 'assert True']],
        }
        pr10_url = f'https://github.com/{slug}/pull/10'
        with self.store.connection() as db:
            db.execute('UPDATE jobs SET base=?, candidate=?, state=?, plan=? WHERE id=?',
                       (base_sha, pr_head, 'verified', json.dumps(plan), job))
            db.execute(
                "INSERT INTO job_prs(job,branch,base_sha,base_ref,slug,head,state,url) VALUES (?,?,?,?,?,?,'opened',?)",
                (job, f'factory/{job}', base_sha, 'dev', slug, pr_head, pr10_url),
            )
            db.execute("INSERT INTO events(job,kind,detail) VALUES (?,'verified',?)", (job, pr_head))

        pr10_obj = {
            'number': 10,
            'title': 'Update Studio',
            'html_url': pr10_url,
            'state': 'open',
            'draft': False,
            'merged': False,
            'mergeable': True,
            'merge_commit_sha': None,
            'head': {'sha': pr_head, 'ref': 'feat/studio-pr', 'repo': {'full_name': slug}},
            'base': {'sha': dev_docs, 'ref': 'dev', 'repo': {'full_name': slug}},
        }

        def fake_api_10(repo, path, data=None, method='GET', pages=False):
            if path == f'repos/{slug}':
                return {'allow_merge_commit': True}
            if path == f'repos/{slug}/pulls/10':
                return json.loads(json.dumps(pr10_obj))
            if path == f'repos/{slug}/pulls/10/merge' and method == 'PUT':
                pr10_obj.update(merged=True, state='closed', merge_commit_sha=pr_head)
                return {'merged': True, 'sha': pr_head}
            raise AssertionError((method, path))

        def fake_gh(pr_ref):
            def _gh(repo, *args):
                return json.dumps({
                    'reviewDecision': '',
                    'statusCheckRollup': [],
                    'headRefOid': pr_ref['head']['sha'],
                    'baseRefOid': pr_ref['base']['sha'],
                    'baseRefName': 'dev',
                })
            return _gh

        merge_queue.enqueue(self.store, slug, [pull_inbox.card(pr10_obj)], 'agent', 'agy', 'demo', effort='medium')
        with (
            patch('softwarefactory.pull_inbox.origin', return_value=(str(remote), slug)),
            patch('softwarefactory.pull_inbox.api', side_effect=fake_api_10),
            patch('softwarefactory.pull_inbox.gh', side_effect=fake_gh(pr10_obj)),
            patch('softwarefactory.pull_inbox._verify_pr_for_merge', return_value=('ok', pr10_obj)),
            patch('softwarefactory.pull_inbox.providers.adapter') as adapter_mock,
        ):
            merge_queue.drain(self.store, slug, lambda item, fd: pull_inbox.merge(self.store, self.repo, item, fd))

        adapter_mock.assert_not_called()
        row10, = merge_queue.entries(self.store, slug)
        self.assertEqual('merged', row10['state'])
        self.assertIn('fichiers disjoints', row10['detail'])

        # Case B: dev touches ancestor directory frontend/src/App.tsx -> reviewer MUST run with task intent handoff!
        (self.repo / 'frontend' / 'src' / 'App.tsx').write_text('export const App = 2;\n', encoding='utf-8')
        git(self.repo, 'add', 'frontend/src/App.tsx')
        git(self.repo, 'commit', '-m', 'update root App router')
        git(self.repo, 'push', 'origin', 'dev')
        dev_app = git(self.repo, 'rev-parse', 'dev')
        pr11_url = f'https://github.com/{slug}/pull/11'
        with self.store.connection() as db:
            db.execute("UPDATE jobs SET state='verified' WHERE id=?", (job,))
            db.execute("UPDATE job_prs SET url=? WHERE job=?", (pr11_url, job))
        pr11_obj = json.loads(json.dumps(pr10_obj))
        pr11_obj.update(number=11, merged=False, state='open', html_url=pr11_url)
        pr11_obj['base']['sha'] = dev_app

        def fake_api_11(repo, path, data=None, method='GET', pages=False):
            if path == f'repos/{slug}':
                return {'allow_merge_commit': True}
            if path == f'repos/{slug}/pulls/11':
                return json.loads(json.dumps(pr11_obj))
            if path == f'repos/{slug}/pulls/11/merge' and method == 'PUT':
                pr11_obj.update(merged=True, state='closed', merge_commit_sha=pr_head)
                return {'merged': True, 'sha': pr_head}
            raise AssertionError((method, path))

        seen_prompts = []

        class _HandoffReviewer:
            def invoke(self, role, prompt, tree, output, deadline, fd, model):
                seen_prompts.append(prompt)
                return {'approve': True, 'reason': 'OK avec App.tsx', 'checks': [], 'findings': []}

        merge_queue.enqueue(self.store, slug, [pull_inbox.card(pr11_obj)], 'agent', 'agy', 'demo', effort='medium')
        with (
            patch('softwarefactory.pull_inbox.origin', return_value=(str(remote), slug)),
            patch('softwarefactory.pull_inbox.api', side_effect=fake_api_11),
            patch('softwarefactory.pull_inbox.gh', side_effect=fake_gh(pr11_obj)),
            patch('softwarefactory.pull_inbox._verify_pr_for_merge', return_value=('ok', pr11_obj)),
            patch('softwarefactory.pull_inbox.providers.adapter', return_value=_HandoffReviewer()),
        ):
            merge_queue.drain(self.store, slug, lambda item, fd: pull_inbox.merge(self.store, self.repo, item, fd))

        self.assertEqual(1, len(seen_prompts))
        self.assertIn('Task intent handoff', seen_prompts[0])
        self.assertIn('Modifier Studio.tsx pour passer S à 2', seen_prompts[0])
        self.assertIn('frontend/src/pages/Studio.tsx:1 export const S', seen_prompts[0])

        # Case C: shared config file (package.json) is NEVER disjoint
        (self.repo / 'package.json').write_text('{"name":"demo","version":"2.0.0"}\n', encoding='utf-8')
        git(self.repo, 'add', 'package.json')
        git(self.repo, 'commit', '-m', 'bump package.json')
        git(self.repo, 'push', 'origin', 'dev')
        dev_pkg = git(self.repo, 'rev-parse', 'dev')
        self.assertFalse(pull_inbox._dev_delta_is_disjoint(self.store, str(remote), self.store.job(job), dev_pkg, pr_head))

    def test_expand_files_avoids_replan_for_diagnostician_and_revision_router_and_guards_protected(self):
        (self.repo / 'other.py').write_text('OTHER = 1\n', encoding='utf-8')
        (self.repo / 'extra.py').write_text('EXTRA = 0\n', encoding='utf-8')
        (self.repo / 'extra2.py').write_text('EXTRA2 = 0\n', encoding='utf-8')
        (self.repo / 'secret.env').write_text('KEY=1\n', encoding='utf-8')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'add extra files')

        class _ExpandTeam:
            def __init__(self):
                self.roles = []
                self.workers = []
                self.worker_prompts = []
                self.reviewer_prompts = []
                self.rev_calls = 0

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                self.roles.append(role)
                if role == 'coordinator':
                    return {
                        'question': '',
                        'criteria': ['app et extra mis à jour'],
                        'tasks': [
                            {'id': 'app', 'instructions': 'Mettre app à new', 'files': ['app.py'], 'depends_on': [], 'visual': False, 'hints': ['app.py:1']},
                            {'id': 'other', 'instructions': 'Mettre other à 2', 'files': ['other.py'], 'depends_on': [], 'visual': False, 'hints': ['other.py:1']},
                        ],
                        'proofs': [],
                        'recreated_journeys': [],
                        'checks': [[sys.executable, '-c', "assert 'new' in open('app.py').read()"]],
                    }
                if role == 'worker':
                    self.workers.append(output.name)
                    self.worker_prompts.append(prompt)
                    if output.name == 'worker-other':
                        (cwd / 'other.py').write_text('OTHER = 2\n', encoding='utf-8')
                    elif 'extra2.py' in prompt:
                        (cwd / 'extra2.py').write_text('EXTRA2 = 2\n', encoding='utf-8')
                    elif 'extra.py' in prompt:
                        (cwd / 'extra.py').write_text('EXTRA = 1\n', encoding='utf-8')
                    else:
                        (cwd / 'app.py').write_text('VALUE = "new"\n', encoding='utf-8')
                    return 'ok'
                if role == 'reviewer':
                    self.rev_calls += 1
                    self.reviewer_prompts.append(prompt)
                    if self.rev_calls == 1:
                        return {
                            'results': [{'criterion': 'app et extra mis à jour', 'passed': False, 'evidence': 'extra.py manquant'}],
                            'findings': [{
                                'severity': 'high',
                                'category': 'missing-test',
                                'file': 'extra.py',
                                'title': 'Mettre à jour extra.py',
                                'detail': 'extra.py doit valoir 1',
                                'reproduction': 'cat extra.py',
                            }],
                        }
                    return {'results': [{'criterion': 'app et extra mis à jour', 'passed': True, 'evidence': 'ok'}], 'findings': []}
                if role == 'diagnostician':
                    return {
                        'tasks': ['app'],
                        'expand_files': [{'task': 'app', 'files': ['extra.py']}],
                        'replan': False,
                        'reason': 'Ajouter extra.py à app sans replanifier.',
                    }
                if role == 'revision-router':
                    if 'secret.env' in prompt:
                        return {
                            'tasks': ['app'],
                            'expand_files': [{'task': 'app', 'files': ['secret.env']}],
                            'replan': False,
                            'reason': 'Tenter secret.env',
                        }
                    return {
                        'tasks': ['app'],
                        'expand_files': [{'task': 'app', 'files': ['extra2.py']}],
                        'replan': False,
                        'reason': 'Ajouter extra2.py à app.',
                    }
                raise AssertionError(role)

        team = _ExpandTeam()
        factory = Factory(self.root / 'home-expand', agent=team)
        factory.register('demo', self.repo, attempts=2, protected=['secret.env'])
        job = factory.submit('demo', 'Mettre à jour app et other', 'manual:expand-1')
        res = factory.run(job)
        self.assertEqual('verified', res['state'], res['feedback'])
        # Coordinator ran ONCE only — no replan! worker-other ran ONCE only!
        self.assertEqual(1, team.roles.count('coordinator'))
        self.assertEqual(1, team.workers.count('worker-other'))
        self.assertEqual(2, team.workers.count('worker-app'))
        bare = self.root / 'home-expand' / 'runs' / job / 'objects.git'
        self.assertEqual('EXTRA = 1', git(bare, 'show', f"{res['candidate']}:extra.py"))
        # Repair worker got candidate_diff_stat and second reviewer got previous_blocking_findings
        self.assertIn('candidate_diff_stat', team.worker_prompts[-1])
        rev2_ctx = json.loads(team.reviewer_prompts[-1].splitlines()[-1])
        self.assertEqual([], rev2_ctx['project_memory'])
        self.assertIn('previous_blocking_findings', rev2_ctx)
        self.assertEqual('Mettre à jour extra.py', rev2_ctx['previous_blocking_findings'][0]['title'])

        # Revision-router expand_files also skips coordinator and unaffected worker-other
        factory.revise(job, 'Mettre à jour extra2.py également')
        res2 = factory.run(job)
        self.assertEqual('verified', res2['state'], res2['feedback'])
        self.assertEqual(1, team.roles.count('coordinator'))
        self.assertEqual(1, team.workers.count('worker-other'))
        self.assertEqual('EXTRA2 = 2', git(bare, 'show', f"{res2['candidate']}:extra2.py"))

        # Expanding into a protected file must fall back to replan (coordinator called a 2nd time)
        factory.revise(job, 'Modifier secret.env')
        res3 = factory.run(job)
        self.assertEqual('verified', res3['state'], res3['feedback'])
        self.assertEqual(2, team.roles.count('coordinator'))

    def test_claude_reviewer_receives_diff_evidence_add_dir_and_utility_stepdown_from_opus(self):
        profile = {
            'provider': 'claude',
            'effort': 'medium',
            'model': 'opus',
            'roles': {
                'coordinator': {'provider': 'agy', 'effort': 'medium', 'model': 'gemini-4-neon-medium'},
                'worker': {'provider': 'agy', 'effort': 'medium', 'model': 'gemini-4-neon-medium'},
                'reviewer': {'provider': 'claude', 'effort': 'medium', 'model': 'opus'},
            },
        }
        # Reviewer itself stays on opus, while light mechanical/routing roles step down to sonnet
        self.assertEqual('opus', providers.for_role(profile, 'reviewer')['model'])
        for light_role in ('reviewer-repair', 'revision-router', 'screenshot-locator', 'diagnostician'):
            cfg = providers.for_role(profile, light_role, effort_override=providers.LIGHT_ROLE_EFFORTS[light_role])
            self.assertEqual('sonnet', cfg['model'], light_role)

        # Claude receives --add-dir when evidence dir exists and --tools "" for reviewer-repair
        def fake_claude(command, cwd, log, *args, **kwargs):
            log.write_text(json.dumps({
                'type': 'result', 'subtype': 'success', 'is_error': False,
                'structured_output': {'results': [], 'findings': []},
            }) + '\n')

        ev_out = self.root / 'claude-rev'
        (ev_out / 'evidence').mkdir(parents=True)
        (ev_out / 'evidence' / 'changes.patch').write_text('+new\n', encoding='utf-8')
        with patch('softwarefactory.claude.execute', side_effect=fake_claude) as call:
            Claude('medium').invoke('reviewer', 'review', self.repo, ev_out, None, 1, 'opus')
        cmd = call.call_args.args[0]
        self.assertIn('--add-dir', cmd)
        self.assertEqual(str((ev_out / 'evidence').resolve()), cmd[cmd.index('--add-dir') + 1])
        self.assertEqual('Read,Glob,Grep', cmd[cmd.index('--tools') + 1])

        with patch('softwarefactory.claude.execute', side_effect=fake_claude) as call:
            Claude('low').invoke('reviewer-repair', 'fix json', self.repo, self.root / 'claude-fix', None, 1, 'sonnet')
        fix_cmd = call.call_args.args[0]
        self.assertEqual('', fix_cmd[fix_cmd.index('--tools') + 1])

        # Full Factory run with Claude reviewer generates changes.patch and passes --add-dir
        factory = Factory(self.root / 'home-claude-rev')
        factory.register('demo', self.repo, checks=[[sys.executable, '-c', "assert 'new' in open('app.py').read()"]])
        providers.select(factory.store, 'agy', 'medium', 'gemini-4-neon-medium', role='coordinator')
        providers.select(factory.store, 'agy', 'medium', 'gemini-4-neon-medium', role='worker')
        providers.select(factory.store, 'claude', 'medium', 'opus', role='reviewer')

        seen_claude = {}

        def fake_agy(command, cwd, log, *args, **kwargs):
            if '--mode' in command:
                (cwd / 'app.py').write_text('VALUE = "new"\n', encoding='utf-8')
                log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok'}}) + '\n')
                return
            plan = {
                'question': '',
                'criteria': ['VALUE vaut new'],
                'tasks': [{'id': 'upd', 'instructions': 'Mettre new', 'files': ['app.py'], 'depends_on': [], 'visual': False, 'hints': ['app.py:1']}],
                'proofs': [],
                'recreated_journeys': [],
                'checks': [[sys.executable, '-c', "assert 'new' in open('app.py').read()"]],
            }
            log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': plan}}) + '\n')

        def fake_claude_rev(command, cwd, log, *args, **kwargs):
            seen_claude['cmd'] = list(command)
            seen_claude['payload'] = args[2]
            log.write_text(json.dumps({
                'type': 'result', 'subtype': 'success', 'is_error': False,
                'structured_output': {'results': [{'criterion': 'VALUE vaut new', 'passed': True, 'evidence': 'ok'}], 'findings': []},
            }) + '\n')

        job = factory.submit('demo', 'Passer VALUE à new', 'manual:claude-diff')
        with (
            patch('softwarefactory.agy.execute', side_effect=fake_agy),
            patch('softwarefactory.claude.execute', side_effect=fake_claude_rev),
        ):
            res = factory.run(job)
        self.assertEqual('verified', res['state'], res['feedback'])
        self.assertIn('--add-dir', seen_claude['cmd'])
        ev_dir = Path(seen_claude['cmd'][seen_claude['cmd'].index('--add-dir') + 1])
        self.assertTrue((ev_dir / 'changes.patch').is_file())
        self.assertIn('changes.patch', seen_claude['payload'])

    def test_worker_escalates_only_on_repeated_task_failure_and_codex_usage_parses_nbsp(self):
        # 1. Worker keeps configured medium on attempt 1 AND 1st repair, escalating to high only on 2nd+ repair
        factory = Factory(self.root / 'home-w-esc')
        factory.register('demo', self.repo, attempts=3, checks=[[sys.executable, '-c', "assert 'v3' in open('app.py').read()"]])
        providers.select(factory.store, 'agy', 'medium', 'gemini-4-neon-medium', role='coordinator')
        providers.select(factory.store, 'agy', 'medium', 'gemini-4-neon-medium', role='worker')
        providers.select(factory.store, 'agy', 'medium', 'gemini-4-carbon-medium', role='reviewer')

        worker_models = []

        def fake_agy(command, cwd, log, *args, **kwargs):
            model = command[command.index('--model') + 1]
            if '--mode' in command:
                worker_models.append(model)
                val = f'v{len(worker_models)}'
                (cwd / 'app.py').write_text(f'VALUE = "{val}"\n', encoding='utf-8')
                log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'ok'}}) + '\n')
                return
            schema = json.loads(command[command.index('--json-schema') + 1])
            if 'tasks' in schema['properties'] and 'replan' in schema['properties']:
                out = {'tasks': ['upd'], 'expand_files': [], 'replan': False, 'reason': 'Corriger app.py'}
            elif 'tasks' in schema['properties']:
                out = {
                    'question': '',
                    'criteria': ['VALUE vaut v3'],
                    'tasks': [{'id': 'upd', 'instructions': 'Mettre v3', 'files': ['app.py'], 'depends_on': [], 'visual': False, 'hints': ['app.py:1']}],
                    'proofs': [],
                    'recreated_journeys': [],
                    'checks': [[sys.executable, '-c', "assert 'v3' in open('app.py').read()"]],
                }
            else:
                out = {'results': [{'criterion': 'VALUE vaut v3', 'passed': True, 'evidence': 'ok'}], 'findings': []}
            log.write_text(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'structured_output': out}}) + '\n')

        job = factory.submit('demo', 'Passer VALUE à v3', 'manual:w-esc')
        with patch('softwarefactory.agy.execute', side_effect=fake_agy):
            res = factory.run(job)
        self.assertEqual('verified', res['state'], res['feedback'])
        self.assertEqual(['gemini-4-neon-medium', 'gemini-4-neon-medium', 'gemini-4-neon-high'], worker_models)

        # 2. Codex usage parser handles French narrow no-break space (\u202f) and ignores diff lines matching "model: "
        codex_log = self.root / 'codex-nbsp.log'
        codex_log.write_text(
            'OpenAI Codex v0.172.0\n'
            '--------\n'
            'workdir: /tmp/x\n'
            'model: gpt-6.2-sol\n'
            '--------\n'
            'user\n'
            'model: bridge.currentModel,\n'
            'tokens used\n'
            '169\u202f281\n',
            encoding='utf-8',
        )
        parsed = usage.parse_agent_log(codex_log, provider='codex')
        self.assertIsNotNone(parsed)
        self.assertEqual('gpt-6.2-sol', parsed['model'])
        self.assertEqual(169281, parsed['input_tokens'])

        # 3. Unblocker diagnostics expose prior_unblock_runs and configured_attempts
        j_fail, _ = self._build_candidate_job('manual:ub-hist')
        self.store.record(j_fail, 'failed', 'revue en échec', state='failed', feedback='revue en échec')
        unblocker._record_run(
            self.store, 'unblock-prev', j_fail, 'demo', 'fp-old',
            kind='failed', category='task_guidance', action='revise_job',
            state='revised', summary='Révision précédente',
        )
        cands = unblocker.blocked_candidates(self.store)
        target_cand = next(c for c in cands if c['job_id'] == j_fail)
        diag = unblocker._collect_diagnostics(self.store, target_cand, cands, None)
        self.assertEqual(2, diag['target']['configured_attempts'])
        self.assertEqual(1, len(diag['prior_unblock_runs']))
        self.assertEqual('revise_job', diag['prior_unblock_runs'][0]['action'])


if __name__ == '__main__':
    unittest.main()
