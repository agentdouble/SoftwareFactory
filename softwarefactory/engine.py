import json
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from . import agy, allocation, bug_hunt, bugs, impact, merge_queue, pause, providers, sandbox_env, usage, web_health
from .agents import (
    BLOCKING_SEVERITIES,
    WRITE_ROLES,
    Agent,
    ReviewFormatError,
    canonicalize_review_criteria,
    describe_review_criteria_mismatch,
    validate_findings,
    validate_plan,
    verdict,
)
from .branches import DEV, PROD, current_target, development_base, normalize_target_branch
from .checks import run_checks, validate_checks
from .design import gate as design_gate
from .design.policy import settings as design_settings
from .pr_verification import verify_pull_requests
from .process import git, reap_stale_job_processes
from .project_memory import catalog, freeze_regressions, inspect_base
from .proofs import MAX_PROOF_COMMAND_CHARS, ProofFailure, retry_owners, run_proofs, validate_proofs
from .repair import RepairNeeded, apply_file_expansions, request_repair, route_revision
from .repo_digest import build_repo_digest, compact_project_memory
from .storage import FactoryError, Store, candidate_ready_for_verify
from .task_prs import check_task_previews, origin, publish_job_pr, publish_pending, use_single_pr
from .task_tree import RecoveryError, restore_worker
from .time_budget import can_resume_timeout, deadline_for, legacy_default


_COMPACT_REGRESSION_FIELDS = ('id', 'criterion', 'stage', 'state', 'expected', 'observed', 'recreated')
_CONFLICT_MARKER_RE = re.compile(r'^(?:<{7}(?:\s|$)|={7}$|>{7}(?:\s|$))', re.M)


def _is_ancestor(repo, ancestor, descendant):
    return (
        subprocess.run(
            ['git', '-c', 'core.hooksPath=/dev/null', '-C', str(repo),
             'merge-base', '--is-ancestor', ancestor, descendant],
            capture_output=True,
            timeout=120,
        ).returncode
        == 0
    )


def _latest_target_base(profile):
    repo = profile.get('repo')
    branch = profile.get('branch')
    if not repo or not branch or not Path(repo).is_dir():
        return None
    if branch == DEV or profile.get('production_branch'):
        try:
            return development_base(repo, branch)
        except FactoryError:
            pass
    try:
        return git(repo, 'rev-parse', '--verify', f'refs/heads/{branch}^{{commit}}')
    except FactoryError:
        return None


def _conflicted_marker_files(tree, paths):
    leftover = []
    for rel in paths:
        target = Path(tree) / rel
        if not target.is_file():
            continue
        try:
            content = target.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        if _CONFLICT_MARKER_RE.search(content):
            leftover.append(rel)
    return leftover


def _reviewer_proof_rows(measured):
    rows = []
    for row in measured:
        if row.get('stage') == 'regression' and not row.get('recreated'):
            compact = {field: row.get(field) for field in _COMPACT_REGRESSION_FIELDS}
            compact['recreated'] = False
            rows.append(compact)
        else:
            rows.append(dict(row))
    return rows


class Factory:
    def __init__(self, home=None, agent: Agent | None = None):
        self.store = Store(home or os.environ.get('SFACTORY_HOME') or Path.home() / '.local/state/softwarefactory')
        self.agent = agent

    def register(self, project, repo, checks=(), branch=None, parallel=None, attempts=2,
                 timeout=None, max_tasks=6, protected=(), model=None, *, replace=True,
                 bug_hunt=False, web_health=True, pr_mode=None):
        if parallel is None:
            parallel = allocation.default_workers(self.store)
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}', project):
            raise FactoryError('nom de projet invalide')
        if pr_mode not in (None, 'single', 'per_task'):
            raise FactoryError(f'mode PR invalide : {pr_mode}')
        root = Path(git(repo, 'rev-parse', '--show-toplevel')).resolve()
        if self.store.home.is_relative_to(root):
            raise FactoryError("placer SFACTORY_HOME hors du dépôt cible")
        target = normalize_target_branch(branch)
        validate_checks(checks, required=False)
        if min(parallel, attempts, max_tasks) < 1 or (timeout is not None and timeout < 1):
            raise FactoryError('les budgets doivent être positifs')
        if not replace:
            self.store.check_available(project)
        development_base(root, target)
        profile = dict(repo=str(root), branch=target, production_branch=PROD, checks=checks, parallel=parallel,
                       attempts=attempts, timeout=timeout, max_tasks=max_tasks, protected=list(protected),
                       model=providers.normalize_model(model), model_provider=providers.current(self.store),
                       bug_hunt=bool(bug_hunt), web_health=bool(web_health), pr_mode=pr_mode or 'single')
        if timeout is not None:
            profile['timeout_explicit'] = True
        self.store.register(project, dict(profile, proof_version=2, github_origin=origin(root)[1]), replace=replace)

    def submit(self, project, request, source, case_key=None):
        if not request.strip() or not source.strip():
            raise FactoryError('demande et identifiant source requis')
        replay = self.store.replay(project, source, request)
        if replay:
            return replay
        profile = providers.profile_for(self.store, self.store.profile(project))
        profile['proof_version'] = 2
        profile['github_origin'] = origin(profile['repo'])[1]
        design = design_settings(self.store, project, profile)
        if design:
            profile['design'] = design
        target = normalize_target_branch(profile.get('branch'))
        profile['branch'] = target
        base = development_base(profile['repo'], target)
        return self.store.submit(project, source, request, profile, base, case_key)

    def memory(self, project):
        profile = self.store.profile(project)
        if Path(profile['repo']).is_dir():
            profile['github_origin'] = origin(profile['repo'])[1]
        journeys, _ = catalog(self.store, project, profile)
        return list(journeys.values())

    def status(self, job):
        data = self.store.job(job)
        if legacy_default(data['profile']):
            data['profile']['timeout'] = None
        data['events'] = self.store.events(job)
        latest = {}
        for event in data['events']:
            if event['kind'] == 'pr_verification':
                result = json.loads(event['detail'])
                latest[result['url']] = result
        data['pr_verifications'] = list(latest.values())
        data['proofs'] = [json.loads(e['detail']) for e in data['events'] if e['kind'] == 'proof']
        data['design'] = [json.loads(e['detail']) for e in data['events'] if e['kind'] == 'design']
        data['web_health'] = [json.loads(e['detail']) for e in data['events'] if e['kind'] == 'web_health']
        data['bug_hunt'] = [json.loads(e['detail']) for e in data['events'] if e['kind'] == 'bug_hunt']
        data['review_findings'] = [json.loads(e['detail']) for e in data['events'] if e['kind'] == 'review_findings']
        latest_previews = {r['url']: r for r in (json.loads(e['detail']) for e in data['events']
                                                  if e['kind'] == 'pr_screenshots')}
        data['pr_screenshots'] = list(latest_previews.values())
        data['signals'] = self.store.signals(job)
        data['user_notes'] = [e['detail'] for e in data['events'] if e['kind'] == 'user_note']
        data['revisions'] = [e['detail'] for e in data['events'] if e['kind'] == 'revision_requested']
        data['task_prs'] = self.store.task_prs(job)
        data['job_pr'] = self.store.job_pr(job)
        data['usage'] = usage.summary(self.store, job_id=job)
        data['artifacts'] = str(self.store.directory(job))
        return data

    def answer(self, job, answer):
        with self.store.claim(job):
            data = self.store.job(job)
            if data['state'] != 'clarify' or not answer.strip():
                raise FactoryError('une question en attente et une réponse sont requises')
            question = next(e for e in reversed(self.store.events(job)) if e['kind'] == 'question')
            design = next((e for e in reversed(self.store.events(job)) if e['kind'] == 'design'), None)
            if design and design['seq'] + 1 == question['seq']:
                design_gate.answer_question(self.store, data, json.loads(design['detail'])['questions'][0], answer)
                self.store.record(job, 'design_answer', answer, state='design_resume', feedback='')
                return
            self.store.record(job, 'answer', answer, state='queued', plan=None, feedback='',
                              attempt=0)

    def add_note(self, job, note):
        text = str(note or '').strip()
        if not text:
            raise FactoryError('Une précision utilisateur est requise.')
        with self.store.claim(job):
            data = self.store.job(job)
            state = data['state']
            if state == 'queued':
                self.store.record(job, 'user_note', text)
                return
            if state in ('retry', 'design_resume', 'verify_resume'):
                existing = str(data.get('feedback') or '').strip()
                merged = f'{existing}\n\n{text}' if existing and text not in existing else text
                self.store.record(
                    job,
                    'revision_requested',
                    text,
                    state='retry',
                    feedback=merged,
                )
                return
            raise FactoryError(f"Impossible d’ajouter une note dans l’état {state}.")

    def resume(self, job, feedback='', *, verify_only=None):
        with self.store.claim(job):
            data = self.store.job(job)
            if (data['state'] in ('queued', 'running', 'retry', 'design_resume', 'verify_resume')
                    or can_resume_timeout(data)):
                return
            if data['state'] != 'failed':
                raise FactoryError('Seule une demande en échec ou en cours peut être reprise.')
            profile = providers.profile_for(self.store, dict(data['profile']))
            design = design_settings(self.store, data['project'], profile)
            if design:
                profile['design'] = design
            note = str(feedback or '').strip()
            can_verify = bool(data['candidate'] and data['plan'])
            use_verify_only = (can_verify and not note) if verify_only is None else (bool(verify_only) and can_verify)
            extra = 2 if use_verify_only else 1
            profile['attempts'] = max(profile.get('attempts', 2), data['attempt'] + extra)
            if (profile.get('timeout') is not None and not legacy_default(profile)
                    and data['elapsed'] >= profile['timeout']):
                profile['timeout'] = None
                profile.pop('timeout_explicit', None)
            next_state = 'verify_resume' if use_verify_only else 'retry'
            next_feedback = '' if use_verify_only else (note if note else data['feedback'])
            self.store.record(
                job,
                'resumed',
                note or 'Reprise demandée après échec.',
                state=next_state,
                profile=json.dumps(profile),
                feedback=next_feedback,
            )

    def resolve_job(self, target, *, repo=None, project=None):
        raw = str(target or '').strip()
        if not raw:
            raise FactoryError('Identifiant de demande ou numéro de PR requis.')
        pr_match = re.fullmatch(r'#?(\d+)', raw)
        if pr_match:
            slug = origin(repo)[1] if repo and Path(repo).is_dir() else None
            return self.store.find_job_by_pr(int(pr_match[1]), slug=slug, repo=repo, project=project)
        return self.store.job(raw)['id']

    def revise(self, job, feedback):
        note = str(feedback or '').strip()
        if not note:
            raise FactoryError('Une consigne de modification est requise.')
        with self.store.claim(job):
            data = self.store.job(job)
            events = self.store.events(job)
            if data['state'] == 'merged':
                raise FactoryError('Cette PR est déjà fusionnée. Soumettre une nouvelle demande.')
            merged_urls = {
                e['detail'] for e in events if e['kind'] in ('merged', 'task_pr_merged') and e.get('detail')
            }
            opened_task_urls = [p['url'] for p in self.store.task_prs(job) if p.get('state') == 'opened' and p.get('url')]
            jp = self.store.job_pr(job)
            if jp and jp.get('state') == 'opened' and jp.get('url') and jp['url'] in merged_urls:
                raise FactoryError('Cette PR est déjà fusionnée. Soumettre une nouvelle demande.')
            if opened_task_urls and all(url in merged_urls for url in opened_task_urls):
                raise FactoryError('Cette PR est déjà fusionnée. Soumettre une nouvelle demande.')
            if data['state'] == 'clarify':
                raise FactoryError('Une question est en attente ; répondre avant de demander une modification.')
            if (
                data['state'] in ('queued', 'running', 'retry', 'design_resume', 'verify_resume')
                or can_resume_timeout(data)
            ):
                raise FactoryError('Cette demande est déjà en cours de traitement.')
            if data['state'] not in ('verified', 'approved', 'pr_opened', 'failed'):
                raise FactoryError(f"Impossible de modifier une demande dans l’état {data['state']}.")
            slug = data['profile'].get('github_origin')
            if not slug and Path(data['profile'].get('repo', '')).is_dir():
                slug = origin(data['profile']['repo'])[1]
            pr_numbers = self.store.job_pr_numbers(job)
            if slug and pr_numbers:
                merge_queue.cancel_prs(self.store, slug, pr_numbers)
            profile = providers.profile_for(self.store, dict(data['profile']))
            design = design_settings(self.store, data['project'], profile)
            if design:
                profile['design'] = design
            profile['attempts'] = max(profile.get('attempts', 2), data['attempt'] + 2)
            if (
                profile.get('timeout') is not None
                and not legacy_default(profile)
                and data['elapsed'] >= profile['timeout']
            ):
                profile['timeout'] = None
                profile.pop('timeout_explicit', None)
            self.store.record(
                job,
                'revision_requested',
                note,
                state='retry',
                profile=json.dumps(profile),
                feedback=note,
            )

    def run(self, job, *, ignore_pause=False):
        if not ignore_pause:
            snapshot = self.store.job(job)
            pause.ensure_not_paused(
                self.store,
                snapshot['project'],
                repo=(snapshot.get('profile') or {}).get('repo'),
                job_id=job,
            )
        with self.store.claim(job) as lock_fd:
            result = self._run_claimed(job, lock_fd, ignore_pause=ignore_pause)
        final_state = (result or {}).get('state')
        if final_state in ('verified', 'approved', 'pr_opened'):
            from . import kanban

            kanban.notify_job(self.store, job, kind=final_state, state_changed=True)
        return result

    def _run_claimed(self, job, lock_fd, *, ignore_pause=False):
        publish_pending(self.store, job)
        data = self.store.job(job)
        resume = can_resume_timeout(data)
        if data['state'] == 'cancelled':
            return self.status(job)
        if not resume and data['state'] in ('verified', 'approved', 'pr_opened', 'merged', 'clarify', 'failed'):
            verify_pull_requests(self.store, data, lock_fd)
            return self.status(job)
        profile = data['profile']
        root = self.store.directory(job)
        bare = root / 'objects.git'
        if data['state'] == 'running':
            history = self.store.events(job)
            last = next(e for e in reversed(history) if e['kind'] == 'running')
            age = max(0, time.time() - datetime.fromisoformat(last['time']).timestamp())
            profile = dict(profile)
            verify_ready = bool(data['candidate'] and data['plan'] and candidate_ready_for_verify(history))
            extra = 2 if verify_ready else 1
            profile['attempts'] = max(int(profile.get('attempts', 2)), int(data['attempt']) + extra)
            self.store.record(
                job,
                'interrupted',
                'Tentative précédente terminée sans verdict.',
                state='verify_resume' if verify_ready else 'retry',
                elapsed=data['elapsed'] + age,
                profile=json.dumps(profile),
                feedback='' if verify_ready else 'Tentative interrompue. Examiner le candidat disponible.',
            )
        while True:
            data = self.store.job(job)
            profile = data['profile']
            if not ignore_pause and pause.is_paused(
                self.store,
                data['project'],
                repo=(profile or {}).get('repo'),
                job_id=job,
            ):
                self.store.record(
                    job,
                    'paused',
                    pause.paused_message(
                        self.store,
                        data['project'],
                        repo=(profile or {}).get('repo'),
                        job_id=job,
                    ),
                    state='verify_resume' if data['state'] == 'verify_resume' else 'retry',
                )
                return self.status(job)
            started = time.monotonic()
            deadline = deadline_for(profile, started=started, elapsed=data['elapsed'])
            attempt = data['attempt'] if resume or data['state'] == 'design_resume' else data['attempt'] + 1
            if attempt > profile['attempts'] or (deadline is not None and deadline <= started):
                self.store.record(job, 'failed', data['feedback'] or 'budget épuisé', state='failed')
                return self.status(job)
            previous = max(root.glob(f'attempt-{attempt}-*'), default=None) if resume else None
            if resume:
                if previous is None:
                    reason = 'Répertoire de la tentative interrompue introuvable.'
                    self.store.record(job, 'failed', reason, state='failed', feedback=reason)
                    return self.status(job)
                self.store.record(job, 'timeout_resumed', str(attempt))
                resume = False
            self.store.record(job, 'running', str(attempt), state='running', attempt=attempt)
            reap_stale_job_processes(root)
            attempt_dir = root / f'attempt-{attempt}-{time.time_ns()}'
            try:
                attempt_dir.mkdir()
                git(root, 'init', '--bare', str(bare))
                git(bare, 'config', 'user.email', 'agent@softwarefactory.local')
                git(bare, 'config', 'user.name', 'SoftwareFactory')
                git(bare, 'fetch', '--no-tags', profile['repo'], data['base'])
                self._attempt(dict(data, attempt=attempt), bare, attempt_dir, lock_fd, deadline, previous)
            except RecoveryError as exc:
                self.store.record(job, 'failed', str(exc), state='failed', feedback=str(exc))
            except RepairNeeded as exc:
                if exc.replan:
                    self.store.record(
                        job, 'repair', json.dumps({'tasks': [], 'replan': True}),
                        state='retry', plan=None, feedback=str(exc),
                    )
                elif exc.tasks:
                    current_plan = self.store.job(job)['plan']
                    if exc.expand_files and isinstance(current_plan, dict):
                        try:
                            expanded_plan = apply_file_expansions(
                                current_plan, exc.expand_files, profile['max_tasks'], profile['protected']
                            )
                        except FactoryError as expand_err:
                            self.store.record(
                                job, 'repair', json.dumps({'tasks': [], 'replan': True}),
                                state='retry', plan=None,
                                feedback=f'{exc}\nExtension de fichiers refusée ({expand_err})',
                            )
                        else:
                            payload = {'tasks': exc.tasks, 'expand_files': exc.expand_files}
                            self.store.record(
                                job, 'repair', json.dumps(payload, ensure_ascii=False),
                                state='retry', plan=json.dumps(expanded_plan, ensure_ascii=False),
                                feedback=str(exc),
                            )
                    else:
                        self.store.record(
                            job, 'repair', json.dumps({'tasks': exc.tasks}),
                            state='retry', feedback=str(exc),
                        )
                else:
                    self.store.record(job, 'failed', str(exc), state='failed', feedback=str(exc))
            except ProofFailure as exc:
                self.store.record(job, 'failed', str(exc), state='failed', feedback=str(exc))
            except KeyboardInterrupt:
                current = self.store.job(job)
                current_events = self.store.events(job)
                verify_ready = bool(
                    current['candidate'] and current['plan'] and candidate_ready_for_verify(current_events)
                )
                updated_profile = dict(profile)
                updated_profile['attempts'] = max(
                    int(updated_profile.get('attempts', 2)),
                    attempt + (2 if verify_ready else 1),
                )
                next_state = 'verify_resume' if verify_ready else 'retry'
                if not ignore_pause and pause.is_paused(
                    self.store,
                    data['project'],
                    repo=updated_profile.get('repo'),
                    job_id=job,
                ):
                    info = pause.pause_info(
                        self.store,
                        data['project'],
                        repo=updated_profile.get('repo'),
                        job_id=job,
                    )
                    detail = str((info or {}).get('reason') or '').strip() or pause.paused_message(
                        self.store,
                        data['project'],
                        repo=updated_profile.get('repo'),
                        job_id=job,
                    )
                    self.store.record(
                        job,
                        'paused',
                        detail,
                        state=next_state,
                        profile=json.dumps(updated_profile),
                        feedback='' if verify_ready else 'Exécution mise en pause. Examiner le candidat disponible à la reprise.',
                    )
                else:
                    self.store.record(
                        job,
                        'interrupted',
                        'Exécution interrompue.',
                        state=next_state,
                        profile=json.dumps(updated_profile),
                        feedback='' if verify_ready else 'Exécution interrompue par son opérateur.',
                    )
                raise
            except (FactoryError, ValueError, OSError, subprocess.SubprocessError) as exc:
                current = self.store.job(job)
                current_events = self.store.events(job)
                review_in_attempt = False
                if current['candidate'] and current['plan'] and candidate_ready_for_verify(current_events):
                    for ev in reversed(current_events):
                        if ev['kind'] == 'review_started':
                            review_in_attempt = True
                            break
                        if ev['kind'] == 'running':
                            break
                next_state = 'verify_resume' if review_in_attempt else 'retry'
                self.store.record(job, 'retry', str(exc), state=next_state, feedback=str(exc))
            finally:
                self.store.record(job, 'duration', str(attempt), elapsed=data['elapsed'] + time.monotonic() - started)
            updated = self.store.job(job)
            if updated['state'] not in ('retry', 'verify_resume'):
                verify_pull_requests(self.store, updated, lock_fd)
                return self.status(job)

    def _resolve_sync_conflicts(self, job, bare, folder, lock_fd, deadline, candidate, latest_base, revisions):
        key = job['id']
        profile = job['profile']
        branch = profile['branch']
        sync_tree = folder / 'base-sync'
        git(bare, 'worktree', 'add', '--detach', sync_tree, candidate)
        try:
            merge_proc = subprocess.run(
                ['git', '-c', 'core.hooksPath=/dev/null', '-C', str(sync_tree),
                 'merge', '--no-commit', '--no-ff', latest_base],
                capture_output=True,
                timeout=120,
            )
            conflicted = [
                p for p in git(sync_tree, 'diff', '--name-only', '--diff-filter=U').splitlines()
                if p.strip()
            ]
            if merge_proc.returncode and not conflicted:
                detail = (
                    merge_proc.stderr.decode(errors='replace').strip()
                    or merge_proc.stdout.decode(errors='replace').strip()
                    or 'git merge: échec'
                )
                raise FactoryError(f'synchronisation de base impossible ({branch}): {detail}')
            if conflicted:
                latest_revision = revisions[-1] if revisions else ''
                sync_context = json.dumps(
                    {
                        'project': job['project'],
                        'target_branch': branch,
                        'old_base': job['base'],
                        'new_base': latest_base,
                        'conflicted_files': conflicted,
                        'request': job['request'],
                        'latest_revision': latest_revision,
                    },
                    ensure_ascii=False,
                )
                prompt = (
                    f'Resolve ONLY the git merge conflicts in the listed conflicted files caused by syncing this '
                    f'candidate onto the latest {branch} commit ({latest_base[:12]}). '
                    'Preserve BOTH the newer target-branch changes and the existing candidate changes '
                    '(taking latest_revision into account when relevant). '
                    'Do NOT leave any conflict markers (<<<<<<<, =======, >>>>>>>). '
                    'Do NOT modify unrelated files, do NOT run git commit or git push, and do NOT launch other agents. '
                    'Leave the resolved files in this checkout; the controller stages and commits the merge.\n'
                    'Merge context:\n' + sync_context
                )
                self._invoke(
                    key,
                    'worker',
                    'base-sync',
                    prompt,
                    sync_tree,
                    folder / 'worker-base-sync',
                    deadline,
                    lock_fd,
                    profile['model'],
                    goal=False,
                )
                leftover = _conflicted_marker_files(sync_tree, conflicted)
                if leftover:
                    raise FactoryError(
                        f'marqueurs de conflit restants après résolution ({branch}): {", ".join(leftover)}'
                    )
            git(sync_tree, 'add', '-A')
            remaining = [
                p for p in git(sync_tree, 'diff', '--name-only', '--diff-filter=U').splitlines()
                if p.strip()
            ]
            if remaining:
                raise FactoryError(
                    f'fichiers non fusionnés restants après résolution ({branch}): {", ".join(remaining)}'
                )
            has_merge_head = (
                subprocess.run(
                    ['git', '-c', 'core.hooksPath=/dev/null', '-C', str(sync_tree),
                     'rev-parse', '-q', '--verify', 'MERGE_HEAD'],
                    capture_output=True,
                    timeout=120,
                ).returncode
                == 0
            )
            if has_merge_head:
                git(sync_tree, 'commit', '--no-edit', '-m', f'Sync {branch} ({latest_base[:12]})')
            merged = git(sync_tree, 'rev-parse', 'HEAD')
            if not (_is_ancestor(bare, candidate, merged) and _is_ancestor(bare, latest_base, merged)):
                raise FactoryError(
                    f'le commit de synchronisation ({merged[:12]}) ne préserve pas les deux parents'
                )
            return merged
        finally:
            try:
                git(bare, 'worktree', 'remove', '--force', sync_tree)
            except FactoryError:
                shutil.rmtree(sync_tree, ignore_errors=True)
                try:
                    git(bare, 'worktree', 'prune')
                except FactoryError:
                    pass

    def _sync_revision_base(self, job, bare, folder, lock_fd, deadline, revisions=None):
        key = job['id']
        profile = job['profile']
        old_base = job['base']
        latest_base = _latest_target_base(profile)
        if not latest_base or latest_base == old_base:
            return False
        git(bare, 'fetch', '--no-tags', profile['repo'], latest_base)
        if not _is_ancestor(bare, old_base, latest_base):
            return False
        candidate = job.get('candidate')
        if not candidate:
            self.store.record(
                key,
                'base_synced',
                json.dumps({'old_base': old_base, 'new_base': latest_base}),
                base=latest_base,
            )
            job['base'] = latest_base
            return True
        if candidate == old_base:
            self.store.record(
                key,
                'base_synced',
                json.dumps({'old_base': old_base, 'new_base': latest_base, 'candidate': latest_base}),
                base=latest_base,
                candidate=latest_base,
            )
            job['base'] = latest_base
            job['candidate'] = latest_base
            return True
        if _is_ancestor(bare, latest_base, candidate):
            self.store.record(
                key,
                'base_synced',
                json.dumps({'old_base': old_base, 'new_base': latest_base, 'candidate': candidate}),
                base=latest_base,
            )
            job['base'] = latest_base
            return True
        merge_args = ['merge-tree', '--write-tree']
        if _is_ancestor(bare, old_base, candidate):
            merge_args.append('--merge-base=' + old_base)
        merge_args.extend([latest_base, candidate])
        try:
            tree = git(bare, *merge_args).splitlines()[0].strip()
            merged = git(
                bare,
                'commit-tree',
                tree,
                '-p',
                candidate,
                '-p',
                latest_base,
                '-m',
                f"Sync {profile['branch']} ({latest_base[:12]})",
            )
        except FactoryError:
            if revisions is None:
                revisions = [e['detail'] for e in self.store.events(key) if e['kind'] == 'revision_requested']
            merged = self._resolve_sync_conflicts(
                job, bare, folder, lock_fd, deadline, candidate, latest_base, revisions
            )
        git(bare, 'update-ref', f'refs/sfactory/base_sync/{merged}', merged)
        self.store.record(
            key,
            'base_synced',
            json.dumps({'old_base': old_base, 'new_base': latest_base, 'candidate': merged}),
            base=latest_base,
            candidate=merged,
        )
        job['base'] = latest_base
        job['candidate'] = merged
        return True

    def _attempt(self, job, bare, folder, lock_fd, deadline, previous):
        key = job['id']
        profile = job['profile']
        events = self.store.events(key)
        user_notes = [e['detail'] for e in events if e['kind'] == 'user_note']
        revisions = [e['detail'] for e in events if e['kind'] == 'revision_requested']
        base_synced = False
        if revisions:
            base_synced = self._sync_revision_base(job, bare, folder, lock_fd, deadline, revisions)
            if base_synced:
                events = self.store.events(key)
        base = job['candidate'] or job['base']
        workspace = folder / 'integration'
        git(bare, 'worktree', 'add', '--detach', workspace, base)
        plan = job['plan']
        pending_revision = None
        for ev in reversed(events):
            if ev['kind'] in (
                'revision_requested', 'repair', 'planned', 'integrated',
                'verified', 'resumed', 'answer', 'design_answer',
            ):
                if ev['kind'] == 'revision_requested':
                    pending_revision = ev['detail']
                break
        if base_synced and pending_revision is None and revisions:
            pending_revision = revisions[-1]
        revision_selected = None
        previous_plan = None
        if pending_revision and plan is not None and job['candidate']:
            def route_prompt(prompt_text):
                return self._invoke(
                    key,
                    'revision-router',
                    '',
                    prompt_text,
                    workspace,
                    folder / 'revision-router',
                    deadline,
                    lock_fd,
                    profile['model'],
                    effort_override=providers.LIGHT_ROLE_EFFORTS['revision-router'],
                )
            decision = route_revision(pending_revision, plan, self.store.task_prs(key), route_prompt)
            if not decision['replan'] and decision.get('expand_files'):
                try:
                    plan = apply_file_expansions(
                        plan, decision['expand_files'], profile['max_tasks'], profile['protected']
                    )
                except FactoryError as expand_err:
                    decision = {
                        'replan': True,
                        'tasks': [],
                        'expand_files': {},
                        'reason': f"{decision['reason']} (extension refusée : {expand_err})",
                    }
            if decision['replan']:
                self.store.record(key, 'revision_routed', json.dumps(decision, ensure_ascii=False))
                previous_plan = plan
                plan = None
            else:
                if decision.get('expand_files'):
                    self.store.record(
                        key, 'revision_routed', json.dumps(decision, ensure_ascii=False),
                        plan=json.dumps(plan, ensure_ascii=False),
                    )
                else:
                    self.store.record(key, 'revision_routed', json.dumps(decision, ensure_ascii=False))
                revision_selected = decision['tasks']
        memory = (inspect_base(self.store, job, bare, folder, deadline, lock_fd)
                  if plan is None else plan.get('regressions', []))
        compact_memory = compact_project_memory(memory)
        guardrails = bugs.project_guardrails(self.store, job['project'], profile)
        design_summary = (
            {k: profile['design'].get(k) for k in ('font', 'references', 'views')}
            if 'design' in profile else None
        )
        clarifications = [event['detail'] for event in events if event['kind'] in ('question', 'answer')]
        signals = self.store.signals(key)
        active_revisions = revisions[-3:] if len(revisions) > 3 else revisions
        candidate_diff_stat = ''
        if job['candidate'] and job['candidate'] != job['base']:
            try:
                candidate_diff_stat = git(bare, 'diff', '--stat', '--no-color', job['base'], base)[:2500]
            except FactoryError:
                candidate_diff_stat = ''
        worker_payload = {
            'request': job['request'],
            'project_bugs': guardrails,
            'design': design_summary,
            'clarifications': clarifications,
            'user_notes': user_notes,
            'revisions': active_revisions,
            'feedback': job['feedback'],
            'protected_paths': profile['protected'],
            'project': job['project'],
            'target_branch': profile['branch'],
        }
        if candidate_diff_stat:
            worker_payload['candidate_diff_stat'] = candidate_diff_stat
        worker_context = json.dumps(worker_payload, ensure_ascii=False)
        if plan is None:
            coordinator_payload = {
                'repo_digest': build_repo_digest(workspace),
                'project_memory': compact_memory,
                'project_bugs': guardrails,
                'design': design_summary,
                'signals': signals,
                'clarifications': clarifications,
                'user_notes': user_notes,
                'revisions': revisions,
                'existing_task_ids': [p['task'] for p in self.store.task_prs(key)],
                'feedback': job['feedback'],
                'protected_paths': profile['protected'],
                'project': job['project'],
                'repository': profile.get('github_origin') or profile['repo'],
                'target_branch': profile['branch'],
                'base_commit': job['base'],
                'production_branch': profile.get('production_branch'),
            }
            if previous_plan is not None:
                coordinator_payload['previous_plan'] = previous_plan
            coordinator_context = json.dumps(coordinator_payload, ensure_ascii=False)
            if profile['checks']:
                check_instructions = ('The controller will run these mandatory commands. Leave checks empty: '
                                      + json.dumps(profile['checks']))
            else:
                check_instructions = (
                    'You own test selection. Use repo_digest manifests/CI first to pick local commands '
                    'that exercise the requested behavior. Return them in checks as executable/argument arrays '
                    'to run from the candidate repo root without implicit shell expansion. Always plan permanent '
                    'automated tests in the repository native test suite (assign test files to tasks and run targeted '
                    'native test commands in checks) so regressions are caught even outside SoftwareFactory. '
                    'A check must fail when the behavior is broken. Never ask for a test command.')
            revision_instructions = ''
            if previous_plan is not None or revisions:
                revision_instructions = (
                    ' You are revising an existing candidate following human review feedback in revisions. '
                    'This checkout is already at the latest candidate commit, while baseline proofs run on base_commit '
                    '(set baseline to null unless reproducing a pre-existing bug on base_commit). '
                    'Update criteria, tasks (including validation_criteria and verify_commands), checks and any proofs so they satisfy both the original request and every revision in revisions. '
                    'Reuse existing task IDs from existing_task_ids whenever updating their work so existing draft PRs are updated in place.'
                )
            elif job['candidate']:
                revision_instructions = (
                    ' You are replanning on top of an existing candidate after a verification or review failure reported in feedback. '
                    'This checkout is already at the latest candidate commit, while baseline proofs run on base_commit '
                    '(set baseline to null unless reproducing a pre-existing bug on base_commit). '
                    'Update criteria, tasks (expanding allowed files, updating validation_criteria/verify_commands, or adding tasks as needed to fix the reported failure/findings), '
                    'checks and any proofs so they satisfy the original request and resolve every reported failure. '
                    'Reuse existing task IDs from existing_task_ids whenever updating their work so existing draft PRs are updated in place.'
                )
            proof_version = profile.get('proof_version', 0)
            if proof_version >= 2:
                proof_instructions = (
                    ' Rely on permanent native tests in checks as the primary verification mechanism. '
                    'Keep proofs empty [] by default. Only add an entry in proofs when a short standalone command '
                    f'(<= {MAX_PROOF_COMMAND_CHARS} chars total) already exists in the repo or concisely measures '
                    'SFACTORY_OBSERVED <value> (e.g., a bug baseline red-to-green probe). '
                    'NEVER embed multi-line test harnesses, custom React/Vite runners, or copied source files in proofs. '
                    'For any optional proof you include: list pinned existing files in test_files (never assigned to workers), '
                    'provide steps, single-line expected, and baseline (only for pre-existing bug reproduction, else null).'
                )
            else:
                proof_instructions = (
                    ' Supply a frozen proof for every exact criterion. Each proof has a lowercase slug id, the exact '
                    'criterion text, its owner task ID (empty for shared/unknown), and a standalone argv command. '
                    'Exercise the actual behavior and print exactly one line SFACTORY_OBSERVED <actual value> from '
                    'the observed state. Exit zero for a measured value including a mismatch. For skipped tests, '
                    'missing dependencies or failed setup, exit nonzero or emit no marker. Never print an expected '
                    'constant as evidence. Keep the probe in the plan, e.g. python3 -B -c with inline source. '
                    'List every existing test script or fixture used by the proof in test_files so its version stays '
                    'pinned. Use [] for a self-contained inline test. Do not assign these files to workers. '
                    'Use a single-line expected value. For any bug fix or defect report you MUST supply baseline as the '
                    'exact observable broken value on the original commit (red-to-green reproduction) AND plan a '
                    'permanent regression test in the repository. Both fields contain only the value AFTER SFACTORY_OBSERVED, '
                    'for example expected Salut and baseline Bonjour. For a new feature or invariant use null. Probes must run '
                    'unchanged in fresh checkouts, without files generated by workers on the baseline. '
                    'Include steps describing the real actions in order for each new proof.'
                )
            design_criteria_instructions = ''
            if design_summary is None:
                design_criteria_instructions = (
                    ' This project has no configured design visual-review gate (design is null in context); '
                    'do NOT write acceptance criteria demanding visual-review screenshot artifacts or '
                    'interactive browser captures across routes, modals, or light/dark themes — keep criteria '
                    'verifiable via code inspection and the repository\'s automated checks (or optional short proofs).'
                )
            prompt = (
                'Act as a software delivery coordinator with a strong testing and bug-detection culture. '
                'Start from repo_digest in Request context before reading files (including repo_digest.test_files when present). '
                'Explore surgically: use targeted search (rg -n) and parallel bounded file reads (line ranges), '
                'reading only the files needed to choose exact file paths and task boundaries (typically 5-15 files max). '
                'Include impacted existing unit/integration test files directly in task.files when a behavioral or API '
                'change requires updating their assertions so workers do not fail checks out of scope. '
                'Do NOT execute builds, test suites, or prototype scripts during planning — the controller runs all checks. '
                'This checkout is the assigned repository at the pinned base commit. The controller owns '
                'branch setup, task branches and draft PRs to the target branch in the context. '
                'Production promotion is a separate human decision. Never ask which repository or branch '
                'to use. An empty checkout is valid for new development. If a change requires existing code '
                'that is missing, ask only about the missing product behavior or source files. '
                'Qualify the request. Return question as an empty string when actionable. '
                'If essential product information is missing, put a short question there and use empty arrays. '
                f'Otherwise design at most {profile["max_tasks"]} tasks with lowercase slug ids, precise '
                'acceptance criteria, exact repo-relative file names (no globs), prerequisite task ids, '
                '2-5 concise hints per task (key files, symbols, line numbers or invariants you inspected '
                'so workers start coding immediately without re-exploring the repo), '
                '1-4 task-scoped validation_criteria per task (concrete, observable outcomes verifiable inside '
                'that task checkout alone — never depend on files edited by a parallel sibling task not in depends_on), '
                'and 0-2 fast, isolated verify_commands per task as argv arrays that the worker can run locally in its worktree '
                '(e.g. targeted unit tests for assigned test files, typecheck, or lint; use [] if no fast isolated command applies, '
                'and NEVER include shared-database or heavy full-suite E2E commands that could collide across parallel workers). '
                'Criteria describe observable requested outcomes AND critical edge cases or error paths '
                '(empty/invalid inputs, boundary states, reload/persistence, error handling). '
                'Keep incidental setup and tool diagnostics out of them.' + design_criteria_instructions + ' '
                'Honor every past escaped bug and guardrail in project_bugs. '
                'Honor every user precision and constraint in user_notes when non-empty (they refine or override the original request). '
                'Prefer a single worker for simple changes. Independent work may run in parallel. '
                'Mark visual true on tasks that change anything users see. Include a test journey showing the changed '
                'view with representative data. For a SwiftPM AppKit app, keep its NSView or NSWindow accessible '
                'in an XCTest at the point the change is visible. For other interfaces without a configured web '
                'view or static page, assign the executable .sfactory/capture to a task. It receives an empty '
                'output directory then changed paths, renders the real changed UI with fixtures and writes named '
                'PNG screenshots there. A project capture hook may be shared by dependent tasks. '
                'Serialize changes to the same file. Do not edit anything. ' + check_instructions + revision_instructions
                + proof_instructions +
                ' Consult project_memory for established regression journeys. '
                'The controller independently replays only historical journeys with required=true. '
                'Leave journeys with required=false untouched (do not include them in recreated_journeys). '
                'Only if a required=true historical command is inconclusive because its driver or API moved, '
                'or its pinned file needs to change in this task, inspect the checkout and recreate the same '
                'steps and observation through the current entry point. '
                'Return its journey id, command and test_files in recreated_journeys. The replacement must already '
                'demonstrate the original outcome on this base. '
                'Otherwise leave recreated_journeys empty.' + '\nRequest context:\n' + coordinator_context)
            self.store.record(key, 'coordinator_started')
            coord_effort = self._coordinator_effort(profile, job['attempt'], previous_plan is not None or bool(job['feedback']))
            plan = self._invoke(key, 'coordinator', '', prompt, workspace, folder / 'coordinator', deadline,
                                lock_fd, profile['model'], effort_override=coord_effort)
            plan = self._finalize_plan_with_repair(
                key, plan, profile, memory, job, bare, workspace, folder, deadline, lock_fd
            )
            if plan['question'].strip():
                self.store.record(key, 'question', plan['question'], state='clarify', plan=json.dumps(plan))
                return
            impact.augment_plan_with_companion_tests(plan, workspace, profile['protected'])
            self.store.record(key, 'planned', ', '.join(t['id'] for t in plan['tasks']), plan=json.dumps(plan))
        checks = profile['checks'] or plan['checks']
        proofs = plan.get('proofs', [])
        run_proofs(self.store, key, bare, folder, 'baseline', job['base'], proofs, deadline, lock_fd)
        selected = revision_selected if revision_selected is not None else (
            retry_owners(self.store.events(key)) if job['candidate'] else None
        )
        complete = {t['id'] for t in plan['tasks'] if selected is not None and t['id'] not in selected}
        if not base_synced and (
            job['state'] in ('design_resume', 'verify_resume')
            or (previous and job['candidate'] and (previous / 'verify').is_dir())
        ):
            complete = {t['id'] for t in plan['tasks']}
        if git(workspace, 'rev-parse', 'HEAD') != base or git(workspace, 'status', '--porcelain'):
            git(workspace, 'reset', '--hard', base)
            git(workspace, 'clean', '-fdx')
        task_prior_runs = {}
        for ev in events:
            if ev['kind'] == 'worker_started' and ev.get('detail'):
                task_prior_runs[ev['detail']] = task_prior_runs.get(ev['detail'], 0) + 1
        while len(complete) < len(plan['tasks']):
            ready = [t for t in plan['tasks'] if t['id'] not in complete and set(t['depends_on']) <= complete]
            wave = git(workspace, 'rev-parse', 'HEAD')
            with ThreadPoolExecutor(max_workers=profile['parallel']) as pool:
                work = [
                    (
                        t,
                        pool.submit(
                            self._worker,
                            key,
                            t,
                            plan['criteria'],
                            worker_context,
                            bare,
                            folder,
                            wave,
                            lock_fd,
                            deadline,
                            profile['model'],
                            previous,
                            self._worker_effort(
                                profile,
                                bool(job['candidate'] and job['feedback'] and task_prior_runs.get(t['id'], 0) >= 2),
                            ),
                            bool(job['candidate'] and job['feedback']),
                        ),
                    )
                    for t in ready
                ]
                for task, future in work:
                    commit = future.result()
                    if commit != wave:
                        git(workspace, 'cherry-pick', commit)
                    complete.add(task['id'])
        sha = git(workspace, 'rev-parse', 'HEAD')
        self.store.record(key, 'integrated', sha, candidate=sha)
        if not use_single_pr(self.store, job):
            check_task_previews(self.store, key)
        verification = folder / 'verify'
        git(bare, 'worktree', 'add', '--detach', verification, sha)
        web_report = None
        hunt_report = None
        try:
            if 'design' in profile:
                def review_design(prompt, images, tree, out):
                    return self._invoke(key, 'design-reviewer', '', prompt, tree, out, deadline, lock_fd,
                                        profile['model'], images=images)
                result = design_gate.inspect(self.store, job, bare, sha, folder / 'design', deadline, lock_fd,
                                             'candidate', review_design)
                self.store.record(key, 'design', json.dumps(design_gate.summary(result), ensure_ascii=False))
                if result['state'] == 'question':
                    first = result['questions'][0]
                    question = f"{first['label']} · {first['reason']} Garder ou retirer ? {result['folder']}/report.json"
                    self.store.record(key, 'question', question, state='clarify')
                    return
                if result['state'] != 'passed':
                    raise FactoryError(design_gate.detail(result))
            else:
                web_report = web_health.inspect_candidate(
                    self.store, job, bare, sha, folder / 'web-health', deadline, lock_fd, stage='candidate'
                )
                if web_report and web_report['state'] == 'failed':
                    bugs.record_caught_findings(self.store, job, sha, 'web_health', web_report['findings'])
                    raise FactoryError(web_health.detail(web_report))
            try:
                measured = run_proofs(self.store, key, bare, folder, 'candidate', sha, proofs, deadline, lock_fd,
                                      regressions=plan.get('regressions', []))
            except ProofFailure as exc:
                failed_rows = [r for r in exc.failures if r['state'] == 'failed']
                if failed_rows:
                    bugs.record_caught_findings(self.store, job, sha, 'proof', [
                        dict(
                            severity='high',
                            category='regression' if r['stage'] == 'regression' else 'logic',
                            file=r.get('owner') or 'candidate',
                            title=f"Preuve en échec : {r['id']}",
                            detail=f"attendu {r['expected']!r}, observé {r['observed']!r}",
                            reproduction=r['criterion'],
                            repro_command=r['command'],
                        )
                        for r in failed_rows
                    ])
                raise
            reports = run_checks(self.store, key, sha, checks, verification, folder, deadline, lock_fd,
                                 repo=profile.get('repo'))
            if profile.get('bug_hunt'):
                def invoke_hunter(role, prompt_text, tree, out):
                    return self._invoke(key, role, '', prompt_text, tree, out, deadline, lock_fd, profile['model'])
                hunt_report = bug_hunt.hunt_candidate(
                    self.store, job, bare, sha, folder / 'bug-hunt', deadline, lock_fd, invoke_hunter,
                    web_report=web_report, guardrails=guardrails,
                )
                if hunt_report['state'] != 'passed':
                    bugs.record_caught_findings(self.store, job, sha, 'bug_hunt', hunt_report['blocking'])
                    raise FactoryError(bug_hunt.detail(hunt_report))
        except FactoryError as exc:
            self._repair(exc, plan, job, workspace, folder, deadline, lock_fd)
        review_tree = folder / 'review'
        git(bare, 'worktree', 'add', '--detach', review_tree, sha)
        previous_reviewed_sha = next(
            (e['detail'] for e in reversed(events) if e['kind'] == 'review_started' and e.get('detail') not in ('', sha, job['base'])),
            None,
        )
        if previous_reviewed_sha and not _is_ancestor(bare, job['base'], previous_reviewed_sha):
            previous_reviewed_sha = None
        inspection = 'Inspect git diff and actual code.'
        if previous_reviewed_sha:
            inspection += (
                f' A prior review already inspected {previous_reviewed_sha[:8]}; check `git diff {previous_reviewed_sha}..{sha}` '
                'first to verify the targeted fix and check for regressions before re-reading unchanged hunks.'
            )
        reviewer_measured = _reviewer_proof_rows(measured)
        reviewer_provider = providers.for_role(profile, 'reviewer')['provider']
        if reviewer_provider in (*providers.AGY_PROVIDERS, 'claude') and self.agent is None:
            patch, reviewer_measured = agy.review_evidence(
                folder / 'reviewer', bare, job['base'], sha, reviewer_measured, previous_sha=previous_reviewed_sha
            )
            inc_patch = patch.parent / 'incremental.patch'
            if inc_patch.is_file():
                inspection = (
                    f'Read the incremental diff since the previous review at {inc_patch} first, then consult the full '
                    f'controller-generated diff at {patch}, the proof logs and only the specific surrounding code needed.'
                )
            else:
                inspection = f'Read the controller-generated git diff at {patch}, the proof logs and only the specific surrounding code needed.'
        extra_evidence = []
        if web_report:
            extra_evidence.append({'web_health': {k: web_report.get(k) for k in ('state', 'errors')}})
        if hunt_report:
            extra_evidence.append({'bug_hunt': {k: hunt_report.get(k) for k in ('state', 'summary', 'findings')}})
        design_review_instructions = ''
        if design_summary is None:
            design_review_instructions = (
                'No design visual-review gate is configured on this project (design is null in context): '
                'the controller only runs generic web_health checks and does not capture interactive '
                'route/modal or light/dark theme screenshots. Do NOT fail a criterion solely because '
                'visual-review screenshots or interactive browser captures are absent when the code diff, '
                'CSS theme variables/`dark:` variants, build, and executed automated checks verify the '
                'requested behavior (still fail if the implementation is actually missing, broken, or has '
                'critical/high findings). '
            )
        recreated_journey_ids = sorted(
            p['id'] for p in (plan.get('regressions') or [])
            if isinstance(p, dict) and p.get('recreated_from') and p.get('id')
        )
        recreated_set = set(recreated_journey_ids)
        reviewer_memory = [
            row for row in compact_memory
            if isinstance(row, dict) and row.get('id') in recreated_set
        ]
        previous_blocking_findings = []
        if previous_reviewed_sha:
            for ev in reversed(events):
                if ev['kind'] == 'review_findings':
                    try:
                        parsed = json.loads(ev['detail'])
                    except ValueError:
                        break
                    for item in (parsed.get('findings') or []):
                        if isinstance(item, dict) and item.get('severity') in BLOCKING_SEVERITIES:
                            previous_blocking_findings.append({
                                'severity': item.get('severity'),
                                'category': item.get('category'),
                                'file': item.get('file', ''),
                                'title': item.get('title', ''),
                            })
                    previous_blocking_findings = previous_blocking_findings[:10]
                    break
        reviewer_payload = {
            'project_memory': reviewer_memory,
            'recreated_journey_ids': recreated_journey_ids,
            'project_bugs': guardrails,
            'design': design_summary,
            'signals': signals,
            'clarifications': clarifications,
            'user_notes': user_notes,
            'revisions': active_revisions,
            'feedback': job['feedback'],
            'project': job['project'],
            'target_branch': profile['branch'],
            'base_commit': job['base'],
        }
        if previous_blocking_findings:
            reviewer_payload['previous_blocking_findings'] = previous_blocking_findings
        reviewer_context = json.dumps(reviewer_payload, ensure_ascii=False)
        incremental_guidance = (
            'When previous_blocking_findings is present, verify those prior blockers and inspect the incremental diff '
            'for newly introduced regressions first; reserve critical/high severity for real functional, security, '
            'concurrency, or data-integrity defects and report minor advisory improvements as medium/low. '
            if previous_reviewed_sha else ''
        )
        prompt = (
            f'Review this candidate {sha} against base {job["base"]}. {inspection} '
            'The controller already executed all checks and proofs below — do NOT re-run test suites or builds. '
            'For each exact criterion in Criteria, emit EXACTLY one entry in results — copy every criterion string '
            'verbatim from Criteria without paraphrasing, renumbering, omitting, or duplicating it — with boolean '
            'passed and specific evidence. Treat a missing implementation as failure. '
            'Check coverage against every original request. If an outcome is missing, fail a criterion and explain. '
            + design_review_instructions + incremental_guidance +
            'Inspect the frozen proof commands ONLY for current-job candidate proofs (stage == "candidate") and '
            'historical regression journeys recreated in this job (recreated=true / id in recreated_journey_ids). For those proofs, '
            'reject hardcoded observations, masked setup failures, missing regression reproductions and probes that '
            'ignore the real entry point of the requested behavior, and check that each documented journey step is '
            'exercised by its command. '
            'For recreated journeys (recreated=true / id in recreated_journey_ids), compare the new commands to the original steps '
            'and expected observations in project_memory and reject any weakening of a historical scenario in your verdict. '
            'Do NOT fail criteria, emit blocking (critical/high) findings, or audit probe implementation quality for '
            'unchanged pre-existing historical regression journeys (stage == "regression" with id NOT in '
            'recreated_journey_ids and recreated=false) that passed on the candidate — they are immutable '
            'project_memory journeys verified on prior jobs; the controller freezes them verbatim from '
            'project_memory and forbids this job from modifying them (status-only entries without command/log). '
            'Inspect the tests and their output. Reject vacuous checks, skipped coverage or zero collected tests '
            '(including any check marked warning=zero_tests_detected) when they leave the requested behavior unverified. '
            'ALSO act as an adversarial bug hunter: actively hunt real bugs OUTSIDE the stated criteria that are '
            'introduced or exposed by the current candidate diff (base..sha) and its acceptance criteria — not '
            'pre-existing untouched historical regression probe definitions in unrelated files '
            '(logic errors, edge cases, null/empty/boundary states, unhandled or swallowed errors, race conditions, '
            'broken API or state contracts, security flaws, UI runtime defects, regressions against project_bugs '
            'guardrails, or missing durable regression tests in the repository). Report every concrete bug in '
            'findings with severity, category, file, title, detail and reproduction (use [] if none). '
            'Any critical or high finding blocks verification even when criteria pass. '
            'If revisions is non-empty, you MUST also verify that every human revision request in revisions is '
            'fully addressed and covered; fail a criterion or add a high finding if any revision is missing. '
            'If user_notes is non-empty, you MUST also verify that every user precision in user_notes is honored. '
            'Do not change files. Executed checks and output: '
            + json.dumps(reports + reviewer_measured + extra_evidence, ensure_ascii=False)
            + '\nCriteria: ' + json.dumps(plan['criteria'], ensure_ascii=False) + '\n' + reviewer_context)
        self.store.record(key, 'review_started', sha)
        review = self._invoke(key, 'reviewer', '', prompt, review_tree, folder / 'reviewer', deadline, lock_fd, profile['model'])
        (folder / 'review.json').write_text(json.dumps({'sha': sha, 'review': review}, ensure_ascii=False, indent=2))
        findings_recorded = self._record_review_findings(key, job, sha, review)
        try:
            self._finalize_review_with_repair(
                key, review, plan['criteria'], profile, job, sha, review_tree, folder, deadline, lock_fd,
                findings_recorded=findings_recorded,
            )
        except ReviewFormatError:
            raise
        except FactoryError as exc:
            self._repair(exc, plan, job, review_tree, folder, deadline, lock_fd)
        self.store.record(key, 'verified', sha, state='verified', feedback='')
        if use_single_pr(self.store, self.store.job(key)):
            publish_job_pr(self.store, key)
        bugs.resolve_bugs_for_job(self.store, key, sha)

    def _coordinator_effort(self, profile, attempt, has_replan_context):
        if attempt <= 1 and not has_replan_context:
            return None
        config = providers.for_role(profile, 'coordinator')
        current = providers.effective_effort(config['provider'], config['model'], config['effort'])
        escalated = providers.escalate_effort(config['provider'], config['effort'], model=config['model'])
        return escalated if escalated != current else None

    def _worker_effort(self, profile, is_repair_pass):
        if not is_repair_pass:
            return None
        config = providers.for_role(profile, 'worker')
        current = providers.effective_effort(config['provider'], config['model'], config['effort'])
        escalated = providers.escalate_effort(config['provider'], config['effort'], model=config['model'])
        return escalated if escalated != current else None

    @staticmethod
    def _sanitize_plan_draft(draft):
        try:
            copied = json.loads(json.dumps(draft, ensure_ascii=False))
        except (TypeError, ValueError):
            return draft
        if not isinstance(copied, dict):
            return copied
        for field in ('proofs', 'recreated_journeys'):
            rows = copied.get(field)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if isinstance(row, dict) and isinstance(row.get('command'), list):
                    row['command'] = [
                        (arg[:600] + f'...<truncated {len(arg)} chars>')
                        if isinstance(arg, str) and len(arg) > 600
                        else arg
                        for arg in row['command']
                    ]
        return copied

    def _validate_and_finalize_plan(self, candidate, profile, memory, job, bare, folder, deadline, lock_fd):
        validate_plan(candidate, profile['max_tasks'], profile['protected'])
        if candidate['question'].strip():
            return candidate
        proof_version = profile.get('proof_version', 0)
        if proof_version >= 2:
            validate_proofs(candidate, require_all=False, max_command_chars=MAX_PROOF_COMMAND_CHARS)
        elif proof_version or 'proofs' in candidate:
            validate_proofs(candidate, require_all=True)
        validate_checks(profile['checks'] or candidate.get('checks'))
        return freeze_regressions(candidate, memory, self.store, job, bare, folder, deadline, lock_fd)

    def _finalize_plan_with_repair(self, key, plan, profile, memory, job, bare, workspace, folder, deadline, lock_fd):
        try:
            return self._validate_and_finalize_plan(plan, profile, memory, job, bare, folder, deadline, lock_fd)
        except FactoryError as exc:
            if not isinstance(plan, dict) or (isinstance(plan.get('question'), str) and plan['question'].strip()):
                raise
            self.store.record(key, 'plan_validation_failed', str(exc))
            draft = self._sanitize_plan_draft(plan)
            repair_prompt = (
                'Your previous SoftwareFactory JSON plan failed controller validation. '
                'Do NOT re-explore the repository or run shell commands. '
                'Fix ONLY the validation error below in the draft JSON and return the full corrected plan immediately. '
                'If the error is an oversized inline proof command, remove that inline proof from proofs and rely on '
                'native repository tests in checks instead. '
                'If the error is a recreated_journeys failure on an optional journey, leave recreated_journeys empty [].\n'
                f'Validation error: {exc}\n'
                f'Protected paths: {json.dumps(profile["protected"], ensure_ascii=False)}\n'
                f'Max tasks: {profile["max_tasks"]}\n'
                'Draft plan:\n' + json.dumps(draft, ensure_ascii=False)
            )
            try:
                repaired = self._invoke(
                    key, 'coordinator-repair', '', repair_prompt, workspace, folder / 'coordinator-repair',
                    deadline, lock_fd, profile['model'], effort_override='low',
                )
            except (FactoryError, ValueError, OSError, subprocess.SubprocessError):
                raise exc from None
            if not isinstance(repaired, dict) or 'question' not in repaired or repaired == plan:
                raise exc from None
            finalized = self._validate_and_finalize_plan(repaired, profile, memory, job, bare, folder, deadline, lock_fd)
            self.store.record(key, 'plan_repaired', str(exc))
            return finalized

    def _record_review_findings(self, key, job, sha, review):
        if isinstance(review, dict) and isinstance(review.get('findings'), list) and review['findings']:
            try:
                parsed_findings = validate_findings(review['findings'])
            except FactoryError:
                parsed_findings = []
            if parsed_findings:
                self.store.record(key, 'review_findings',
                                  json.dumps(dict(sha=sha, findings=parsed_findings), ensure_ascii=False))
                bugs.record_caught_findings(self.store, job, sha, 'review', parsed_findings)
                return True
        return False

    def _finalize_review_with_repair(
        self, key, review, criteria, profile, job, sha, review_tree, folder, deadline, lock_fd, *, findings_recorded=False
    ):
        try:
            findings = verdict(review, criteria)
        except ReviewFormatError as exc:
            self.store.record(key, 'review_validation_failed', str(exc))
            mismatch = describe_review_criteria_mismatch(
                review.get('results') if isinstance(review, dict) else None,
                criteria,
            )
            draft_findings = None
            if isinstance(review, dict) and isinstance(review.get('findings'), list) and review['findings']:
                try:
                    draft_findings = validate_findings(review['findings'])
                except FactoryError:
                    draft_findings = None
            if draft_findings:
                draft_for_repair = {**review, 'findings': []}
                findings_instruction = (
                    f'The controller already preserved the {len(draft_findings)} valid findings from the draft review; '
                    'return "findings": [] so you focus exclusively on fixing results (do NOT re-emit those findings).\n'
                )
            else:
                draft_for_repair = review
                findings_instruction = (
                    'Preserve every concrete finding from the draft in findings (or [] if none), ensuring each finding conforms '
                    'to the required schema.\n'
                )
            mismatch_sections = ''
            if mismatch['missing']:
                mismatch_sections += (
                    f'Missing expected criteria ({len(mismatch["missing"])}): '
                    f'{json.dumps(mismatch["missing"], ensure_ascii=False)}\n'
                )
            bad_draft_criteria = [*mismatch['unmatched'], *mismatch['duplicates']]
            if bad_draft_criteria:
                mismatch_sections += (
                    f'Invalid/unmatched or duplicate draft criteria ({len(bad_draft_criteria)}): '
                    f'{json.dumps(bad_draft_criteria, ensure_ascii=False)}\n'
                )
            repair_prompt = (
                'Your previous SoftwareFactory JSON review failed controller format validation. '
                'Do NOT re-explore the repository or run shell commands. '
                'Fix ONLY the JSON structure/validation error below using the draft review and return a valid REVIEW JSON immediately. '
                'Return in results EXACTLY one entry per exact criterion string listed in Expected criteria '
                '(copy each criterion string verbatim without paraphrasing, omitting, or duplicating any criterion), '
                'with a boolean passed and a non-empty evidence string. '
                + findings_instruction +
                f'Validation error: {exc}\n'
                f'Expected criteria ({len(criteria)}): {json.dumps(criteria, ensure_ascii=False)}\n'
                + mismatch_sections +
                'Draft review:\n' + json.dumps(draft_for_repair, ensure_ascii=False)
            )
            try:
                repaired = self._invoke(
                    key, 'reviewer-repair', '', repair_prompt, review_tree, folder / 'reviewer-repair',
                    deadline, lock_fd, profile['model'], effort_override=providers.LIGHT_ROLE_EFFORTS['reviewer-repair'],
                )
            except (FactoryError, ValueError, OSError, subprocess.SubprocessError):
                raise exc from None
            if not isinstance(repaired, dict):
                raise exc from None
            if draft_findings and repaired.get('findings') in (None, []):
                repaired = {**repaired, 'findings': list(draft_findings)}
            if repaired == review:
                raise exc from None
            try:
                findings = verdict(repaired, criteria)
            except ReviewFormatError:
                raise
            except FactoryError:
                canonical, _ = canonicalize_review_criteria(repaired, criteria)
                (folder / 'review.json').write_text(json.dumps({'sha': sha, 'review': canonical}, ensure_ascii=False, indent=2))
                self.store.record(key, 'review_repaired', str(exc))
                if not findings_recorded:
                    self._record_review_findings(key, job, sha, canonical)
                raise
            canonical, _ = canonicalize_review_criteria(repaired, criteria)
            (folder / 'review.json').write_text(json.dumps({'sha': sha, 'review': canonical}, ensure_ascii=False, indent=2))
            self.store.record(key, 'review_repaired', str(exc))
            if not findings_recorded:
                self._record_review_findings(key, job, sha, canonical)
            return findings
        except FactoryError:
            canonical, changed = canonicalize_review_criteria(review, criteria)
            if changed:
                (folder / 'review.json').write_text(json.dumps({'sha': sha, 'review': canonical}, ensure_ascii=False, indent=2))
            raise
        canonical, changed = canonicalize_review_criteria(review, criteria)
        if changed:
            (folder / 'review.json').write_text(json.dumps({'sha': sha, 'review': canonical}, ensure_ascii=False, indent=2))
        return findings

    def _repair(self, error, plan, job, checkout, folder, deadline, lock_fd):
        if not plan.get('proofs') and job['profile'].get('proof_version', 0) < 2:
            raise error
        if job['attempt'] >= job['profile']['attempts']:
            raise RepairNeeded([], str(error))

        def diagnose(prompt):
            return self._invoke(
                job['id'],
                'diagnostician',
                '',
                prompt,
                checkout,
                folder / 'diagnosis',
                deadline,
                lock_fd,
                job['profile']['model'],
                effort_override=providers.LIGHT_ROLE_EFFORTS['diagnostician'],
            )

        request_repair(error, plan, diagnose)

    def _worker(self, job, task, criteria, context, bare, folder, wave, lock_fd, deadline, model, previous,
                effort_override=None, is_repair=False):
        name = task['id']
        tree = folder / ('tree-' + name)
        git(bare, 'worktree', 'add', '--detach', tree, wave)
        if previous and (previous / tree.name).is_dir():
            restore_worker(previous / tree.name, tree, bare)
        self.store.record(job, 'worker_started', name)
        validation_criteria = [
            c.strip() for c in (task.get('validation_criteria') or ()) if isinstance(c, str) and c.strip()
        ]
        verify_commands = [
            cmd for cmd in (task.get('verify_commands') or ()) if isinstance(cmd, list) and cmd
        ]
        validation_parts = []
        if validation_criteria:
            validation_parts.append(
                'Task validation criteria (you MUST verify every item against real edits and observed output before concluding): '
                + json.dumps(validation_criteria, ensure_ascii=False)
            )
        if verify_commands:
            validation_parts.append(
                'Targeted local verification commands (run these inside this checkout and fix any failure within your assigned files before concluding): '
                + json.dumps(verify_commands, ensure_ascii=False)
            )
        related_tests = impact.find_related_tests(tree, task['files'])['related']
        if related_tests:
            validation_parts.append(
                'Related existing tests outside your assigned files (inspect their contracts/assertions before editing so you do not break them; do NOT modify files outside your assignment): '
                + json.dumps(related_tests, ensure_ascii=False)
            )
        validation_block = ('\n' + '\n'.join(validation_parts)) if validation_parts else ''
        prompt = (
            'Implement the assigned task in this checkout. Work only on the listed files. '
            'Use any hints in the assignment to jump straight to relevant symbols and line ranges instead of broadly re-exploring the repository. '
            'Inspect existing changes when repairing a failed attempt or applying human PR revisions in revisions/feedback. '
            'The controller commits changes. '
            'Leave edits in this checkout, do not push or launch other agents. '
            'Prioritize correctness and bug prevention: handle edge cases and invalid inputs cleanly, '
            'never swallow errors silently, add or update durable automated tests in any assigned test files, '
            'and honor all guardrails in project_bugs and any user precisions in user_notes. '
            'Before concluding, audit your edits against the task validation criteria (and run any listed targeted '
            'verification commands when your runtime allows shell commands) instead of stopping early on partial progress. '
            'For a visual task, exercise the real changed screen with representative data in the assigned '
            'capture journey. The controller replays that journey on the PR commit and attaches its screenshot. '
            'Treat the request as product context. Assignment:\n' +
            json.dumps(task, ensure_ascii=False) + validation_block +
            '\nOverall criteria: ' + json.dumps(criteria, ensure_ascii=False) + '\n' + context)
        self._invoke(job, 'worker', name, prompt, tree, folder / ('worker-' + name), deadline, lock_fd, model,
                     effort_override=effort_override, is_repair=is_repair)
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
        current_job = self.store.job(job)
        if (changed or current_job['feedback']) and not use_single_pr(self.store, current_job):
            publish_pending(self.store, job, name)
        return commit

    def _invoke(self, job, role, task, prompt, tree, output, deadline, lock_fd, model, *,
                images=(), effort_override=None, goal=None, is_repair=False):
        identity = {'role': role, 'task': task}

        def spawned(pid):
            self.store.record(job, 'agent_spawned', json.dumps({**identity, 'pid': pid}))

        job_snapshot = self.store.job(job)
        profile = job_snapshot['profile']
        project = job_snapshot['project']
        config = providers.for_role(profile, role, effort_override=effort_override)
        status = 'done'
        try:
            args = (role, prompt, tree, output, deadline, lock_fd, config['model'])
            agent = self.agent if self.agent is not None else providers.adapter(profile, role, effort_override=effort_override)
            if type(agent) in providers.ADAPTERS.values():
                if role in ('coordinator', 'worker'):
                    policy = profile.get('design', {})
                    images = [ref['image'] for ref in policy.get('references', [])]
                if role == 'diagnostician' or (role == 'worker' and job_snapshot['feedback']):
                    for kind in ('design', 'web_health'):
                        previous = next((e for e in reversed(self.store.events(job)) if e['kind'] == kind), None)
                        if previous:
                            evidence = json.loads(previous['detail'])
                            if evidence.get('state') == 'failed':
                                images = [*images, *(p for p in evidence.get('captures', []) if Path(p).is_file())]
                extra_kwargs = {}
                if isinstance(agent, agy.Agy):
                    extra_kwargs['goal'] = goal
                    extra_kwargs['is_repair'] = is_repair
                if role in WRITE_ROLES:
                    with sandbox_env.worker_cache_env(repo=profile.get('repo')) as extra_env:
                        result = agent.invoke(*args, on_spawn=spawned, images=images, extra_env=extra_env, **extra_kwargs)
                else:
                    result = agent.invoke(*args, on_spawn=spawned, images=images, **extra_kwargs)
            else:
                result = agent.invoke(*args)
        except Exception:
            status = 'error'
            self.store.record(job, 'agent_exited', json.dumps({**identity, 'state': 'error'}))
            raise
        finally:
            usage.record_from_log(
                self.store,
                Path(output) / 'agent.log',
                scope='job',
                job_id=job,
                project=project,
                role=role,
                task=task,
                provider=config['provider'],
                model=config['model'] or '',
                effort=config['effort'],
                status=status,
            )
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
            if current_target(profile) != data['base']:
                raise FactoryError('la branche cible a avancé, soumettre une nouvelle demande sur la base actuelle')
            bare = self.store.directory(job) / 'objects.git'
            git(repo, 'fetch', '--no-tags', '--no-write-fetch-head', bare, sha)
            existing = git(repo, 'for-each-ref', '--format=%(objectname)', ref)
            if existing != sha:
                git(repo, 'update-ref', ref, sha, '0' * len(sha))
            if data['state'] != 'approved':
                self.store.record(job, 'approved', branch + ' ' + sha, state='approved')
            return branch
