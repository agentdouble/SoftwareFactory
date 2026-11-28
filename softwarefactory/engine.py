import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from .agents import Agent, Codex, validate_plan, verdict
from .checks import run_checks, validate_checks
from .process import git
from .storage import FactoryError, Store
from .task_prs import origin, publish_pending


OPTIONAL_AGENTS = ('reviewer',)


def _validate_optional_agents(names):
    if isinstance(names, (str, bytes)):
        raise FactoryError(f'agent non désactivable: {names!r}')
    try:
        items = list(names)
    except TypeError as exc:
        raise FactoryError(f'agent non désactivable: {names!r}') from exc
    for name in items:
        if not isinstance(name, str) or name not in OPTIONAL_AGENTS:
            raise FactoryError(f'agent non désactivable: {name!r}')
    return sorted(set(items))


class Factory:
    def __init__(self, home=None, agent: Agent | None = None):
        self.store = Store(home or os.environ.get('SFACTORY_HOME') or Path.home() / '.local/state/softwarefactory')
        self.agent = agent or Codex()

    def register(self, project, repo, checks=(), branch=None, parallel=2, attempts=2,
                 timeout=900, max_tasks=6, protected=(), model=None, disabled_agents=(), *, replace=True):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}', project):
            raise FactoryError('nom de projet invalide')
        disabled = _validate_optional_agents(disabled_agents)
        root = Path(git(repo, 'rev-parse', '--show-toplevel')).resolve()
        if self.store.home.is_relative_to(root):
            raise FactoryError("placer SFACTORY_HOME hors du dépôt cible")
        branch = branch or git(root, 'symbolic-ref', '--short', 'HEAD')
        git(root, 'check-ref-format', '--branch', branch)
        git(root, 'rev-parse', '--verify', f'refs/heads/{branch}^{{commit}}')
        validate_checks(checks, required=False)
        if min(parallel, attempts, timeout, max_tasks) < 1:
            raise FactoryError('les budgets doivent être positifs')
        self.store.register(project, dict(repo=str(root), branch=branch, checks=checks, parallel=parallel,
                                         attempts=attempts, timeout=timeout, max_tasks=max_tasks,
                                         protected=list(protected), model=model, disabled_agents=disabled),
                            replace=replace)

    def submit(self, project, request, source, case_key=None, *, disable_agents=(), enable_agents=()):
        if not request.strip() or not source.strip():
            raise FactoryError('demande et identifiant source requis')
        disabled_override = set(_validate_optional_agents(disable_agents))
        enabled_override = set(_validate_optional_agents(enable_agents))
        conflict = sorted(disabled_override & enabled_override)
        if conflict:
            raise FactoryError(f"agent à la fois activé et désactivé: {', '.join(conflict)}")
        profile = self.store.profile(project)
        base_disabled = _validate_optional_agents(profile.get('disabled_agents', ()))
        profile['disabled_agents'] = sorted((set(base_disabled) | disabled_override) - enabled_override)
        profile['github_origin'] = origin(profile['repo'])[1]
        base = git(profile['repo'], 'rev-parse', '--verify', 'refs/heads/' + profile['branch'])
        return self.store.submit(project, source, request, profile, base, case_key)

    def status(self, job):
        data = self.store.job(job)
        data['events'] = self.store.events(job)
        data['signals'] = self.store.signals(job)
        data['task_prs'] = self.store.task_prs(job)
        data['artifacts'] = str(self.store.directory(job))
        return data

    def answer(self, job, answer):
        with self.store.claim(job):
            data = self.store.job(job)
            if data['state'] != 'clarify' or not answer.strip():
                raise FactoryError('une question en attente et une réponse sont requises')
            self.store.record(job, 'answer', answer, state='queued', plan=None, feedback='',
                              attempt=0)

    def run(self, job):
        with self.store.claim(job) as lock_fd:
            publish_pending(self.store, job)
            data = self.store.job(job)
            if data['state'] in ('verified', 'approved', 'pr_opened', 'merged', 'clarify', 'failed'):
                return self.status(job)
            profile = data['profile']
            root = self.store.directory(job)
            bare = root / 'objects.git'
            if data['state'] == 'running':
                history = self.store.events(job)
                last = next(e for e in reversed(history) if e['kind'] == 'running')
                age = max(0, time.time() - datetime.fromisoformat(last['time']).timestamp())
                self.store.record(job, 'interrupted', 'Tentative précédente terminée sans verdict.',
                                  state='retry', elapsed=data['elapsed'] + age, feedback='Tentative interrompue. Examiner le candidat disponible.')
            while True:
                data = self.store.job(job)
                remaining = profile['timeout'] - data['elapsed']
                attempt = data['attempt'] + 1
                if attempt > profile['attempts'] or remaining <= 0:
                    self.store.record(job, 'failed', data['feedback'] or 'budget épuisé', state='failed')
                    return self.status(job)
                started = time.monotonic()
                deadline = started + remaining
                self.store.record(job, 'running', str(attempt), state='running', attempt=attempt)
                attempt_dir = root / f'attempt-{attempt}-{time.time_ns()}'
                try:
                    attempt_dir.mkdir()
                    git(root, 'init', '--bare', str(bare))
                    git(bare, 'config', 'user.email', 'agent@softwarefactory.local')
                    git(bare, 'config', 'user.name', 'SoftwareFactory')
                    git(bare, 'fetch', '--no-tags', profile['repo'], data['base'])
                    self._attempt(data, bare, attempt_dir, lock_fd, deadline)
                except KeyboardInterrupt:
                    self.store.record(job, 'interrupted', 'Exécution interrompue.', state='retry',
                                      feedback='Exécution interrompue par son opérateur.')
                    raise
                except (FactoryError, ValueError, OSError, subprocess.SubprocessError) as exc:
                    self.store.record(job, 'retry', str(exc), state='retry', feedback=str(exc))
                finally:
                    self.store.record(job, 'duration', str(attempt), elapsed=data['elapsed'] + time.monotonic() - started)
                if self.store.job(job)['state'] != 'retry':
                    return self.status(job)

    def _attempt(self, job, bare, folder, lock_fd, deadline):
        key = job['id']
        profile = job['profile']
        base = job['candidate'] or job['base']
        workspace = folder / 'integration'
        git(bare, 'worktree', 'add', '--detach', workspace, base)
        context = json.dumps({
            'signals': self.store.signals(key), 'clarifications': [event['detail'] for event in self.store.events(key)
                                                         if event['kind'] in ('question', 'answer')],
            'feedback': job['feedback'], 'protected_paths': profile['protected'],
        }, ensure_ascii=False)
        plan = job['plan']
        if plan is None:
            if profile['checks']:
                check_instructions = ('The controller will run these mandatory commands. Leave checks empty: '
                                      + json.dumps(profile['checks']))
            else:
                check_instructions = (
                    'You own test selection. Inspect manifests, CI, scripts and tests to find the local commands '
                    'that exercise the requested behavior. Return them in checks as executable/argument arrays '
                    'to run from the candidate repo root without implicit shell expansion. If suitable tests are missing, '
                    'plan a focused regression test with its file and a command that executes it, or supply a direct '
                    'behavioral assertion. A check must fail when the behavior is broken. Never ask for a test command.')
            prompt = (
                'Act as a software delivery coordinator. Inspect the repository first. '
                'Qualify the request. Return question as an empty string when actionable. '
                'If essential product information is missing, put a short question there and use empty arrays. '
                f'Otherwise design at most {profile["max_tasks"]} tasks with lowercase slug ids, precise '
                'acceptance criteria, exact repo-relative file names (no globs) and prerequisite task ids. '
                'Criteria describe observable requested outcomes. Keep incidental setup and tool diagnostics out of them. '
                'Prefer a single worker for simple changes. Independent work may run in parallel. '
                'Serialize changes to the same file. Do not edit anything. ' + check_instructions + '\nRequest context:\n' + context)
            self.store.record(key, 'coordinator_started')
            plan = self._invoke(key, 'coordinator', '', prompt, workspace, folder / 'coordinator', deadline,
                                     lock_fd, profile['model'])
            validate_plan(plan, profile['max_tasks'], profile['protected'])
            if plan['question'].strip():
                self.store.record(key, 'question', plan['question'], state='clarify', plan=json.dumps(plan))
                return
            validate_checks(profile['checks'] or plan.get('checks'))
            self.store.record(key, 'planned', ', '.join(t['id'] for t in plan['tasks']), plan=json.dumps(plan))
        checks = profile['checks'] or plan['checks']
        complete = set()
        while len(complete) < len(plan['tasks']):
            ready = [t for t in plan['tasks'] if t['id'] not in complete and set(t['depends_on']) <= complete]
            wave = git(workspace, 'rev-parse', 'HEAD')
            with ThreadPoolExecutor(max_workers=profile['parallel']) as pool:
                work = [(t, pool.submit(self._worker, key, t, plan['criteria'], context, bare, folder, wave,
                                        lock_fd, deadline, profile['model'])) for t in ready]
                for task, future in work:
                    commit = future.result()
                    if commit != wave:
                        git(workspace, 'cherry-pick', commit)
                    complete.add(task['id'])
        sha = git(workspace, 'rev-parse', 'HEAD')
        self.store.record(key, 'integrated', sha, candidate=sha)
        verification = folder / 'verify'
        git(bare, 'worktree', 'add', '--detach', verification, sha)
        reports = run_checks(self.store, key, sha, checks, verification, folder, deadline, lock_fd)
        if 'reviewer' in profile.get('disabled_agents', []):
            self.store.record(key, 'review_skipped', sha)
            (folder / 'review.json').write_text(json.dumps(
                {'sha': sha, 'review': None, 'skipped': 'reviewer'}, ensure_ascii=False, indent=2))
        else:
            review_tree = folder / 'review'
            git(bare, 'worktree', 'add', '--detach', review_tree, sha)
            prompt = (
                f'Review this candidate {sha} against base {job["base"]}. Inspect git diff and actual code. '
                'For each exact criterion return passed and specific evidence. Treat a missing implementation as failure. '
                'Check coverage against every original request. If an outcome is missing, fail a criterion and explain. '
                'Inspect the tests and their output. Reject vacuous checks, skipped coverage or zero collected tests '
                'when they leave the requested behavior unverified. Do not change files. Executed checks and output: '
                + json.dumps(reports) + '\nCriteria: ' + json.dumps(plan['criteria']) + '\n' + context)
            self.store.record(key, 'review_started', sha)
            review = self._invoke(key, 'reviewer', '', prompt, review_tree, folder / 'reviewer', deadline, lock_fd, profile['model'])
            (folder / 'review.json').write_text(json.dumps({'sha': sha, 'review': review}, ensure_ascii=False, indent=2))
            verdict(review, plan['criteria'])
        self.store.record(key, 'verified', sha, state='verified', feedback='')

    def _worker(self, job, task, criteria, context, bare, folder, wave, lock_fd, deadline, model):
        name = task['id']
        tree = folder / ('tree-' + name)
        git(bare, 'worktree', 'add', '--detach', tree, wave)
        self.store.record(job, 'worker_started', name)
        prompt = (
            'Implement the assigned task in this checkout. Work only on the listed files. '
            'Inspect existing changes when repairing a failed attempt. The controller commits changes. '
            'Leave edits in this checkout, do not push or launch other agents. '
            'Treat the request as product context. Assignment:\n' +
            json.dumps(task, ensure_ascii=False) + '\nOverall criteria: ' + json.dumps(criteria) + '\n' + context)
        self._invoke(job, 'worker', name, prompt, tree, folder / ('worker-' + name), deadline, lock_fd, model)
        git(tree, 'add', '-A')
        changed = set(filter(None, git(tree, 'diff', '--cached', '--no-renames', '--name-only', '-z', wave).split('\0')))
        extra = changed - set(task['files'])
        if extra:
            raise FactoryError(f'{name}: fichiers hors périmètre: {sorted(extra)}')
        commit = wave
        if changed:
            tree_id = git(tree, 'write-tree')
            commit = git(tree, 'commit-tree', tree_id, '-p', wave, '-m', name + ': ' + task['instructions'][:80])
            git(bare, 'update-ref', f'refs/sfactory/outputs/{name}/{commit}', commit)
        self.store.finish_worker(job, name, wave, commit, changed)
        if changed:
            publish_pending(self.store, job, name)
        return commit

    def _invoke(self, job, role, task, prompt, tree, output, deadline, lock_fd, model):
        identity = {'role': role, 'task': task}

        def spawned(pid):
            self.store.record(job, 'agent_spawned', json.dumps({**identity, 'pid': pid}))

        try:
            args = (role, prompt, tree, output, deadline, lock_fd, model)
            if type(self.agent) is Codex:
                result = self.agent.invoke(*args, on_spawn=spawned)
            else:
                result = self.agent.invoke(*args)
        except Exception:
            self.store.record(job, 'agent_exited', json.dumps({**identity, 'state': 'error'}))
            raise
        self.store.record(job, 'agent_exited', json.dumps({**identity, 'state': 'done'}))
        return result

    def approve(self, job, sha):
        with self.store.claim(job):
            data = self.store.job(job)
            if data['state'] not in ('verified', 'approved') or data['candidate'] != sha:
                raise FactoryError('le SHA doit correspondre au candidat vérifié')
            profile = data['profile']
            repo = profile['repo']
            branch = 'factory/' + job
            ref = 'refs/heads/' + branch
            if git(repo, 'rev-parse', 'refs/heads/' + profile['branch']) != data['base']:
                raise FactoryError('la branche cible a avancé, soumettre une nouvelle demande sur la base actuelle')
            bare = self.store.directory(job) / 'objects.git'
            git(repo, 'fetch', '--no-tags', '--no-write-fetch-head', bare, sha)
            existing = git(repo, 'for-each-ref', '--format=%(objectname)', ref)
            if existing != sha:
                git(repo, 'update-ref', ref, sha, '0' * len(sha))
            if data['state'] != 'approved':
                self.store.record(job, 'approved', branch + ' ' + sha, state='approved')
            return branch
