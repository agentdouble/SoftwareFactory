import json
import math
import os
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath

from . import agy, merge_queue, providers, sandbox_env, usage
from .agents import BLOCKING_SEVERITIES, validate_findings
from .branches import DEV, is_mergeable_base_branch
from .checks import sandbox_check, validate_checks
from .github import gh, origin
from .github_evidence import api
from .pr_verification import has_verifiable_plan, verify_one
from .process import git
from .task_prs import same_commit_tree
from .time_budget import deadline_for
from .storage import Busy, FactoryError


def card(pr):
    return dict(
        number=pr['number'],
        title=pr['title'],
        head=pr['head']['sha'],
        base=pr['base']['ref'],
        draft=pr['draft'],
        url=pr['html_url'],
    )


def list_open(repo, slug):
    pages = api(repo, f'repos/{slug}/pulls?state=open&per_page=100', pages=True)
    return sorted((card(pr) for page in pages for pr in page), key=lambda pr: pr['number'])


def details(repo, slug, number):
    route = f'repos/{slug}/pulls/{number}'
    pr = api(repo, route)
    pages = api(repo, route + '/files?per_page=100', pages=True)
    files = [f"{row['filename']}  +{row['additions']} −{row['deletions']}" for page in pages for row in page]
    summary = f"#{number} {pr['title']}\n{pr['head']['sha'][:8]} → {pr['base']['ref']}"
    body = (pr.get('body') or '').strip()
    return card(pr), '\n\n'.join(part for part in (summary, body, '\n'.join(files)) if part)


def tracked_job(store, url):
    with store.connection() as db:
        row = db.execute(
            'SELECT job,head FROM job_prs WHERE url=? LIMIT 1', (url,)
        ).fetchone()
        if row:
            return store.job(row['job']), None, row['head']
        row = db.execute(
            'SELECT job,task,head FROM task_outputs WHERE url=? ORDER BY seq DESC LIMIT 1', (url,)
        ).fetchone()
        if row:
            return store.job(row['job']), row['task'], row['head']
        row = db.execute(
            "SELECT job FROM events WHERE kind='pr_opened' AND detail=? ORDER BY seq DESC LIMIT 1", (url,)
        ).fetchone()
    if row:
        job = store.job(row['job'])
        return job, None, job['candidate']


CONFLICT_MARKERS = ('<<<<<<<', '=======', '>>>>>>>')
SF_CONFLICT_EMAIL = 'agent@softwarefactory.local'
SF_CONFLICT_MARKER = '(conflits résolus par SoftwareFactory)'
GITHUB_CHECK_POLL_TIMEOUT = 600.0
GITHUB_CHECK_POLL_INTERVAL = 5.0


def _sync_tracked_head(store, url, old_head, new_head):
    if not url or not old_head or not new_head or old_head == new_head:
        return False
    with store.connection() as db:
        jp = db.execute(
            'SELECT job, head FROM job_prs WHERE url=? LIMIT 1', (url,)
        ).fetchone()
        if jp:
            if jp['head'] == old_head:
                db.execute('UPDATE job_prs SET head=? WHERE job=?', (new_head, jp['job']))
                return True
            return False
        row = db.execute(
            'SELECT seq, head FROM task_outputs WHERE url=? ORDER BY seq DESC LIMIT 1', (url,)
        ).fetchone()
        if row:
            if row['head'] == old_head:
                db.execute('UPDATE task_outputs SET head=? WHERE seq=?', (new_head, row['seq']))
                return True
            return False
        ev = db.execute(
            "SELECT job FROM events WHERE kind='pr_opened' AND detail=? ORDER BY seq DESC LIMIT 1", (url,)
        ).fetchone()
        if ev:
            cur = db.execute(
                "UPDATE jobs SET candidate=? WHERE id=? AND state='pr_opened' AND candidate=?",
                (new_head, ev['job'], old_head),
            )
            return cur.rowcount > 0
    return False


def _has_commit(git_dir, sha):
    return (
        subprocess.run(
            ['git', 'cat-file', '-e', f'{sha}^{{commit}}'],
            cwd=git_dir,
            capture_output=True,
        ).returncode
        == 0
    )


def _walk_sf_conflict_resolution(git_dir, remote, pr_number, expected, head, *, max_hops=10):
    if not _has_commit(git_dir, head):
        if not remote:
            return False
        if pr_number is not None:
            try:
                git(git_dir, 'fetch', '--no-tags', '--no-write-fetch-head', remote, f'refs/pull/{pr_number}/head')
            except (FactoryError, OSError):
                pass
        if not _has_commit(git_dir, head):
            try:
                git(git_dir, 'fetch', '--no-tags', '--no-write-fetch-head', remote, head)
            except (FactoryError, OSError):
                return False
        if not _has_commit(git_dir, head):
            return False
    current = head
    for _ in range(max_hops):
        try:
            meta = git(git_dir, 'show', '-s', '--format=%ae%x00%ce%x00%P%x00%s', current)
        except (FactoryError, OSError):
            return False
        parts = meta.split('\0', 3)
        if len(parts) != 4:
            return False
        author_email, committer_email, parents_raw, subject = parts
        parents = parents_raw.split()
        if (
            author_email.strip().casefold() != SF_CONFLICT_EMAIL
            or committer_email.strip().casefold() != SF_CONFLICT_EMAIL
            or SF_CONFLICT_MARKER not in subject
            or len(parents) != 2
        ):
            return False
        first_parent = parents[0]
        if first_parent == expected or same_commit_tree(git_dir, first_parent, expected):
            return True
        current = first_parent
    return False


def _is_sf_conflict_resolution(bare, remote, pr_number, expected, head):
    if not expected or not head or expected == head:
        return False
    bare_path = Path(bare) if bare is not None else None
    if bare_path is not None and bare_path.exists():
        return _walk_sf_conflict_resolution(bare_path, remote, pr_number, expected, head)
    with tempfile.TemporaryDirectory(prefix='sfactory-head-check-') as temp:
        temp_bare = Path(temp) / 'objects.git'
        try:
            git(temp, 'init', '--bare', temp_bare)
        except (FactoryError, OSError):
            return False
        return _walk_sf_conflict_resolution(temp_bare, remote, pr_number, expected, head)


def _item_profile(store, repo, item):
    resolved_repo = Path(repo).resolve()
    profile = store.profile(item['project']) if item['project'] in store.projects_for_repo(resolved_repo) else {}
    model = (item.get('model') or None) or (
        profile.get('model') if profile.get('model_provider', 'codex') == item['provider'] else None
    )
    resolved = dict(profile, provider=item['provider'], effort=item['effort'], model=model)
    resolved.pop('roles', None)
    return resolved, model


def _has_conflict_markers(tree, paths):
    marked = []
    for rel in paths:
        target = tree / rel
        if not target.is_file():
            continue
        try:
            text = target.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        for line in text.splitlines():
            if line.startswith(CONFLICT_MARKERS):
                marked.append(rel)
                break
    return marked


def _item_base_branch(item, pr=None):
    base = str((item or {}).get('base') or '').strip()
    if not base and isinstance(pr, dict):
        base = str((pr.get('base') or {}).get('ref') or '').strip()
    return base or DEV


def _remote_branch_sha(repo, remote, branch=DEV):
    ref = str(branch or DEV).strip() or DEV
    try:
        listing = git(repo, 'ls-remote', '--heads', remote, f'refs/heads/{ref}').split()
    except (FactoryError, OSError):
        return ''
    return listing[0] if listing else ''


def _remote_dev_sha(repo, remote):
    return _remote_branch_sha(repo, remote, DEV)


def _is_merge_conflict_error(exc, observed=None):
    if isinstance(observed, dict) and observed.get('mergeable') is False:
        return True
    msg = str(exc or '').casefold()
    return any(
        needle in msg
        for needle in (
            'merge conflict',
            'not mergeable',
            'cannot be rebased due to conflicts',
            'pull request is not mergeable',
        )
    )


def _is_transient_merge_ref_error(exc):
    msg = str(exc or '').casefold()
    return any(
        needle in msg
        for needle in (
            'commit de fusion github indisponible',
            'le commit de fusion ne correspond pas aux versions courantes',
            'la cible ou la pr a avancé pendant la vérification',
        )
    )


def _refresh_pr_mergeable(repo, path, pr, *, attempts=4, delay=0.5):
    current = pr
    for _ in range(attempts):
        if current.get('merged') or current.get('mergeable') is not None:
            return current
        time.sleep(delay)
        current = api(repo, path)
    return current


def _verify_pr_for_merge(store, repo, remote, slug, path, item, pr, job, task, *, force, expected_base=None):
    delays = (0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 4.0)
    current = pr
    base_ref = _item_base_branch(item, current)
    for idx in range(len(delays) + 1):
        try:
            with store.claim(job['id']) as fd:
                result = verify_one(
                    store,
                    job,
                    store.directory(job['id']) / 'objects.git',
                    remote,
                    slug,
                    dict(name=task, url=current['html_url'], head=item['head'], base=base_ref),
                    fd,
                    force=force,
                    expected_base=expected_base,
                    allow_local_merge=(idx == len(delays)),
                )
        except Busy:
            if idx >= len(delays):
                raise
            time.sleep(delays[idx])
            continue
        except FactoryError as exc:
            if _is_merge_conflict_error(exc) or 'merge-tree' in str(exc).lower():
                return 'conflict', current
            if not _is_transient_merge_ref_error(exc) or idx >= len(delays):
                raise
            current = api(repo, path)
            validate(current, item)
            if current['merged']:
                return 'merged', current
            if current.get('mergeable') is False:
                return 'conflict', current
            expected_base = _remote_branch_sha(repo, remote, base_ref) or expected_base
            time.sleep(delays[idx])
            continue
        if result['state'] != 'passed':
            raise FactoryError(result['detail'] or 'Preuves en échec sur le commit de fusion.')
        return 'ok', current
    raise FactoryError('Commit de fusion GitHub indisponible après attente.')


_SHARED_DEV_FILENAMES = frozenset({
    'package.json',
    'package-lock.json',
    'pnpm-lock.yaml',
    'yarn.lock',
    'bun.lockb',
    'go.mod',
    'go.sum',
    'pyproject.toml',
    'requirements.txt',
    'cargo.toml',
    'cargo.lock',
    'package.swift',
    'makefile',
    'dockerfile',
    'docker-compose.yml',
    'docker-compose.yaml',
    '.env.example',
})


def _is_shared_config_path(rel_path):
    posix = PurePosixPath(str(rel_path or '').strip())
    name = posix.name.casefold()
    if name in _SHARED_DEV_FILENAMES or name.endswith('.sql'):
        return True
    parts = [part.casefold() for part in posix.parts]
    return bool(parts and parts[0] in ('.github', 'migrations', 'schema', 'deploy'))


def _tracked_intent_handoff(tracked):
    if not tracked:
        return ''
    job, task_name, _expected = tracked
    lines = []
    req = str(job.get('request') or '').strip()
    if req:
        lines.append('Original request:\n' + req[:600])
    plan = job.get('plan') if isinstance(job.get('plan'), dict) else {}
    tasks = [t for t in (plan.get('tasks') or []) if isinstance(t, dict)]
    if task_name:
        matched = [t for t in tasks if t.get('id') == task_name]
    else:
        matched = tasks[:6]
    for item in matched:
        tid = item.get('id') or 'task'
        instr = str(item.get('instructions') or '').strip()[:260]
        hints = [str(h).strip() for h in (item.get('hints') or []) if str(h).strip()][:5]
        entry = f'- Task `{tid}`: {instr}'
        if hints:
            entry += '\n  Hints: ' + '; '.join(hints)[:360]
        lines.append(entry)
    criteria = [str(c).strip() for c in (plan.get('criteria') or []) if str(c).strip()][:6]
    if criteria:
        lines.append('Acceptance criteria:\n' + '\n'.join(f'- {c[:180]}' for c in criteria))
    if not lines:
        return ''
    return '\nTask intent handoff (from SoftwareFactory planner/worker):\n' + '\n'.join(lines) + '\n'


def _conflict_dev_delta(bare, remote, job_base, resolved_base, conflicted_files):
    if not job_base or not resolved_base or job_base == resolved_base or not conflicted_files:
        return ''
    try:
        if subprocess.run(['git', 'cat-file', '-e', f'{job_base}^{{commit}}'], cwd=bare, capture_output=True).returncode != 0:
            git(bare, 'fetch', '--no-tags', remote, job_base)
        commits = git(bare, 'log', '--oneline', '-n', '10', f'{job_base}..{resolved_base}', '--', *conflicted_files)
        diff = git(bare, 'diff', '--no-ext-diff', '--no-color', job_base, resolved_base, '--', *conflicted_files)
    except FactoryError:
        return ''
    if not commits and not diff:
        return ''
    parts = [f'\nTargeted dev changes on conflicted files ({job_base[:8]}..{resolved_base[:8]}):']
    if commits:
        parts.append('Commits on dev touching these files:\n' + commits)
    if diff:
        parts.append('Diff on dev for these files:\n' + diff[:16000])
    return '\n'.join(parts) + '\n'


def _dirs_overlap(dirs_a, dirs_b):
    if dirs_a & dirs_b:
        return True
    for a in dirs_a:
        if a == '.':
            continue
        prefix_a = a + '/'
        for b in dirs_b:
            if b == '.':
                continue
            if b.startswith(prefix_a) or a.startswith(b + '/'):
                return True
    return False


def _dev_delta_is_disjoint(store, remote, job, current_base, pr_head, *, pr_number=None):
    job_base = str(job.get('base') or '').strip()
    if not job_base or not current_base or not pr_head:
        return False
    if job_base == current_base:
        return True
    bare = store.directory(job['id']) / 'objects.git'
    temp_ctx = None
    try:
        if not bare.exists():
            temp_ctx = tempfile.TemporaryDirectory(prefix='sfactory-disjoint-')
            bare = Path(temp_ctx.name) / 'objects.git'
            git(Path(temp_ctx.name), 'init', '--bare', bare)
        missing = [
            sha
            for sha in (job_base, current_base, pr_head)
            if subprocess.run(['git', 'cat-file', '-e', f'{sha}^{{commit}}'], cwd=bare, capture_output=True).returncode != 0
        ]
        if missing:
            try:
                git(bare, 'fetch', '--no-tags', '--no-write-fetch-head', remote, *missing)
            except FactoryError:
                refs = ['refs/heads/dev']
                if pr_number is not None:
                    refs.append(f'refs/pull/{pr_number}/head')
                git(bare, 'fetch', '--no-tags', '--no-write-fetch-head', remote, *refs)
        raw_dev = git(bare, 'diff', '--name-only', '-z', job_base, current_base)
        raw_pr = git(bare, 'diff', '--name-only', '-z', job_base, pr_head)
        dev_files = {p for p in raw_dev.split('\0') if p}
        pr_files = {p for p in raw_pr.split('\0') if p}
        if not dev_files or not pr_files:
            return True
        if dev_files & pr_files:
            return False
        if any(_is_shared_config_path(p) for p in dev_files):
            return False
        dev_dirs = {str(PurePosixPath(p).parent) for p in dev_files}
        pr_dirs = {str(PurePosixPath(p).parent) for p in pr_files}
        if _dirs_overlap(dev_dirs, pr_dirs):
            return False
        return True
    except (FactoryError, OSError):
        return False
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


def _merge_tempdir(store, slug, prefix):
    parent = merge_queue.directory(store, slug)
    parent.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(prefix=prefix, dir=parent)


def resolve_conflicts(store, repo, remote, item, pr, lock_fd, *, base_sha=None, tracked=None):
    head_info = pr.get('head') or {}
    base_info = pr.get('base') or {}
    base_ref = _item_base_branch(item, pr)
    head_ref = str(head_info.get('ref') or '').strip()
    head_sha = str(head_info.get('sha') or '').strip()
    resolved_base = (
        str(base_sha or '').strip()
        or _remote_branch_sha(repo, remote, base_ref)
        or str(base_info.get('sha') or '').strip()
    )
    if not head_ref or not head_sha or not resolved_base:
        raise FactoryError(f'Conflit avec {base_ref} · métadonnées de branche PR incomplètes.')
    head_repo = (head_info.get('repo') or {}).get('full_name')
    base_repo = (base_info.get('repo') or {}).get('full_name')
    if head_repo and base_repo and head_repo.casefold() != base_repo.casefold():
        raise FactoryError(f'Conflit avec {base_ref} sur un fork externe · résolution automatique désactivée.')

    profile, model = _item_profile(store, repo, item)
    deadline = deadline_for(profile)
    with _merge_tempdir(store, item['slug'], 'sfactory-conflict-') as temp:
        root = Path(temp).resolve()
        bare, tree = root / 'objects.git', root / 'checkout'
        git(root, 'init', '--bare', bare)
        git(bare, 'fetch', '--no-tags', remote, resolved_base, head_sha)
        git(bare, 'worktree', 'add', '--detach', tree, head_sha)
        merge_proc = subprocess.run(
            ['git', 'merge', '--no-commit', '--no-ff', resolved_base],
            cwd=tree,
            text=True,
            capture_output=True,
        )
        unmerged = [
            line.strip()
            for line in git(tree, 'diff', '--name-only', '--diff-filter=U').splitlines()
            if line.strip()
        ]
        if merge_proc.returncode == 0 and not unmerged:
            has_merge_head = (
                subprocess.run(
                    ['git', 'rev-parse', '-q', '--verify', 'MERGE_HEAD'],
                    cwd=tree,
                    capture_output=True,
                ).returncode
                == 0
            )
            if not has_merge_head:
                refreshed = _refresh_pr_mergeable(repo, f"repos/{item['slug']}/pulls/{item['number']}", api(repo, f"repos/{item['slug']}/pulls/{item['number']}"))
                if refreshed.get('mergeable') is False:
                    raise FactoryError(f'Conflit avec {base_ref} toujours signalé par GitHub malgré une branche à jour.')
                return refreshed, head_sha, ''
        summary = f'Mise à jour avec {base_ref}'
        if merge_proc.returncode != 0 or unmerged:
            if not unmerged:
                detail = (merge_proc.stderr or merge_proc.stdout or '').strip()
                raise FactoryError(f'Fusion avec {base_ref} impossible : {detail[:240]}')
            conflict_diff = git(tree, 'diff', '--no-ext-diff', '--no-color')[:70000]
            handoff_note = _tracked_intent_handoff(tracked)
            dev_delta_note = _conflict_dev_delta(
                bare, remote, (tracked[0].get('base') if tracked else ''), resolved_base, unmerged
            )
            prompt = (
                f"You are the SoftwareFactory merge-resolver for PR #{item['number']} ({pr.get('title', '')}).\n"
                f"We merged base branch {base_ref} ({resolved_base[:8]}) into PR branch {head_ref} ({head_sha[:8]}) "
                'and hit Git conflicts in the files listed below.\n'
                'Rules:\n'
                f'- Use the task intent handoff and targeted {base_ref} changes below first so you resolve the conflicts '
                'directly without re-exploring unrelated files in the repository.\n'
                '- Edit the conflicted files directly in this working tree to resolve EVERY conflict.\n'
                f'- PRESERVE BOTH contributions (the changes from {base_ref} AND the changes from this PR). '
                'Never silently discard one side.\n'
                '- Remove all Git conflict markers (<<<<<<<, =======, >>>>>>>).\n'
                '- Do NOT run git push or force-reset. The controller verifies, runs checks, commits, and pushes.\n'
                '- If the two changes are semantically contradictory and require a human product decision, '
                'do NOT guess: return {"resolved": false, "summary": "<clear French explanation>"}.\n'
                'Return JSON {"resolved": true|false, "summary": "<short French summary>"}.\n'
                + handoff_note
                + dev_delta_note
                + 'Conflicted files:\n'
                + '\n'.join(f'- {p}' for p in unmerged)
                + '\n\nConflict diff:\n'
                + conflict_diff
            )
            output = merge_queue.directory(store, item['slug']) / f"pr-{item['number']}" / f'conflict-{time.time_ns()}'
            output.mkdir(parents=True)
            agent = providers.adapter(profile)
            status = 'done'
            try:
                if type(agent) in providers.ADAPTERS.values():
                    with sandbox_env.worker_cache_env(repo=repo) as extra_env:
                        outcome = agent.invoke(
                            'merge-resolver', prompt, tree, output, deadline, lock_fd, model, extra_env=extra_env
                        )
                else:
                    outcome = agent.invoke('merge-resolver', prompt, tree, output, deadline, lock_fd, model)
            except Exception:
                status = 'error'
                raise
            finally:
                usage.record_from_log(
                    store,
                    output / 'agent.log',
                    scope='merge',
                    project=item.get('project', ''),
                    role='merge-resolver',
                    task=f"pr-{item['number']}",
                    provider=profile.get('provider', ''),
                    model=model or '',
                    effort=profile.get('effort', ''),
                    status=status,
                )
            if not isinstance(outcome, dict) or type(outcome.get('resolved')) is not bool:
                raise FactoryError('merge-resolver : réponse invalide.')
            summary = str(outcome.get('summary') or '').strip() or 'Conflits résolus'
            if not outcome['resolved']:
                raise FactoryError('Conflit non résolu · ' + summary)
            changed = [
                line[3:].strip().split(' -> ')[-1]
                for line in git(tree, 'status', '--porcelain').splitlines()
                if len(line) > 3
            ]
            remaining_markers = _has_conflict_markers(tree, sorted(set(unmerged) | set(changed)))
            if remaining_markers:
                raise FactoryError(
                    'Marqueurs de conflit encore présents après résolution : ' + ', '.join(remaining_markers[:5])
                )
            git(tree, 'add', '--', *unmerged)
            still_unmerged = [
                line.strip()
                for line in git(tree, 'diff', '--name-only', '--diff-filter=U').splitlines()
                if line.strip()
            ]
            if still_unmerged:
                raise FactoryError('Fichiers encore en conflit : ' + ', '.join(still_unmerged[:5]))
            if changed:
                git(tree, 'add', '-A')

        checks = list(profile.get('checks', []))
        if checks:
            validate_checks(checks)
            check_out = merge_queue.directory(store, item['slug']) / f"pr-{item['number']}" / f'conflict-checks-{time.time_ns()}'
            check_out.mkdir(parents=True)
            for idx, command in enumerate(checks):
                sandbox_check(tree, command, check_out / f'check-{idx}.log', deadline, lock_fd, repo=repo)

        git(
            tree,
            '-c',
            'user.name=SoftwareFactory',
            '-c',
            f'user.email={SF_CONFLICT_EMAIL}',
            'commit',
            '--no-edit',
            '-m',
            f"Merge {base_ref} into {head_ref} {SF_CONFLICT_MARKER}",
        )
        new_head = git(tree, 'rev-parse', 'HEAD')
        # Normal non-force push only: preserves history and both contributions
        git(tree, 'push', remote, f'HEAD:refs/heads/{head_ref}')

    item['head'] = new_head
    merge_queue.update_head(store, item.get('seq'), new_head)
    _sync_tracked_head(store, pr.get('html_url'), head_sha, new_head)
    path = f"repos/{item['slug']}/pulls/{item['number']}"
    refreshed = api(repo, path)
    for _ in range(6):
        head_ready = (refreshed.get('head') or {}).get('sha') == new_head
        mergeable_ready = refreshed.get('merged') or refreshed.get('mergeable') is not None
        if head_ready and mergeable_ready:
            break
        time.sleep(0.5)
        refreshed = api(repo, path)
    return refreshed, new_head, summary


def _can_skip_redundant_merge_review(store, tracked, item, expected_base, resolved_conflict, pr_verified_ok, *, remote=''):
    """Fast-path: skip a redundant full LLM merge review when SF's reviewer already verified this exact PR
    and dev either did not advance or only touched strictly disjoint packages/directories (with merge checks passing)."""
    if not tracked or resolved_conflict or not pr_verified_ok:
        return ''
    job, _task, expected = tracked
    if expected != item['head']:
        return ''
    if not expected_base:
        return ''
    if not any(ev['kind'] == 'verified' for ev in store.events(job['id'])):
        return ''
    if job.get('base') == expected_base:
        return 'Déjà vérifiée par le reviewer sur cette base dev (vérification de fusion réussie)'
    if remote and _dev_delta_is_disjoint(store, remote, job, expected_base, item['head'], pr_number=item.get('number')):
        return 'Déjà vérifiée par le reviewer · delta dev sur fichiers disjoints et contrôles de fusion verts'
    return ''


def _dev_delta_context(bare, remote, job_base, current_base):
    if not job_base or not current_base or job_base == current_base:
        return ''
    try:
        if subprocess.run(['git', 'cat-file', '-e', f'{job_base}^{{commit}}'], cwd=bare, capture_output=True).returncode != 0:
            git(bare, 'fetch', '--no-tags', remote, job_base)
        commits = git(bare, 'log', '--oneline', '-n', '15', f'{job_base}..{current_base}')
        stat = git(bare, 'diff', '--stat', '--no-color', job_base, current_base)
    except FactoryError:
        return ''
    if not commits and not stat:
        return ''
    return (
        f'\nNote: SoftwareFactory already verified this PR against base {job_base[:8]}. '
        f'Focus on interactions and regressions with the new commits on dev ({job_base[:8]}..{current_base[:8]}):\n'
        f'{commits}\n{stat}\n'
    )


def _already_checked_context(already_checked):
    formatted = [
        json.dumps(list(cmd), ensure_ascii=False)
        for cmd in (already_checked or ())
        if isinstance(cmd, (list, tuple)) and cmd
    ]
    if not formatted:
        return ''
    return (
        '\nChecks already executed and passed on this merge commit '
        '(only add extra checks if genuinely needed; return [] if these are sufficient):\n'
        + '\n'.join(f'- {cmd}' for cmd in formatted)
        + '\n'
    )


def agent_review(store, repo, remote, item, pr, lock_fd, *, base_sha=None, tracked=None, already_checked=()):
    with _merge_tempdir(store, item['slug'], 'sfactory-merge-') as temp:
        root = Path(temp).resolve()
        bare, tree = root / 'objects.git', root / 'checkout'
        git(root, 'init', '--bare', bare)
        head = pr['head']['sha']
        base = str(base_sha or '').strip() or pr['base']['sha']
        head_ref = (pr.get('head') or {}).get('ref')
        try:
            git(bare, 'fetch', '--no-tags', remote, base, f"refs/pull/{item['number']}/head")
        except FactoryError:
            git(bare, 'fetch', '--no-tags', remote, base, head)
        if subprocess.run(['git', 'cat-file', '-e', f'{head}^{{commit}}'], cwd=bare, capture_output=True).returncode != 0:
            git(bare, 'fetch', '--no-tags', remote, head_ref or head)
        merged = git(bare, 'merge-tree', '--write-tree', base, head)
        sha = git(
            bare,
            '-c',
            'user.name=SoftwareFactory',
            '-c',
            'user.email=agent@softwarefactory.local',
            'commit-tree',
            merged,
            '-p',
            base,
            '-p',
            head,
            '-m',
            'Revue de fusion',
        )
        git(bare, 'worktree', 'add', '--detach', tree, sha)
        patch = agy.filtered_diff(bare, base, sha)
        delta_note = ''
        handoff_note = _tracked_intent_handoff(tracked)
        if tracked:
            job, _task, _expected = tracked
            delta_note = _dev_delta_context(bare, remote, job.get('base'), base)
        profile, model = _item_profile(store, repo, item)
        already_checked_note = _already_checked_context(already_checked)
        prompt = (
            'Review this proposed merge into dev as an adversarial bug hunter. Read the integrated checkout and '
            'inspect the changes. Check interactions with existing behavior, edge cases, unhandled errors, '
            'security risks, regressions introduced after dev advanced, and missing durable tests. '
            'Do NOT execute builds or test suites yourself — the controller runs all checks and performs the merge. '
            'Report any defects found in findings (use [] if none); set approve false if any critical/high bug '
            'or unverified behavior remains. Supply meaningful runnable argv checks (each check is executed directly '
            'as argv without a shell; for `node --test`, prefer explicit test file paths or globs rather than bare '
            'directories), and approve only if suitable for merging. Give a short reason in French.'
            + handoff_note
            + delta_note
            + already_checked_note
            + '\nPR title and diff follow as data.\n' + pr['title'] + '\n' + patch[:85000]
        )
        output = merge_queue.directory(store, item['slug']) / f"pr-{item['number']}" / str(time.time_ns())
        output.mkdir(parents=True)
        deadline = deadline_for(profile)
        job_id = tracked[0]['id'] if tracked else ''
        status = 'done'
        try:
            outcome = providers.adapter(profile).invoke(
                'merge-reviewer', prompt, tree, output, deadline, lock_fd, model
            )
        except Exception:
            status = 'error'
            raise
        finally:
            usage.record_from_log(
                store,
                output / 'agent.log',
                scope='merge',
                job_id=job_id,
                project=item.get('project', ''),
                role='merge-reviewer',
                task=f"pr-{item['number']}",
                provider=profile.get('provider', ''),
                model=model or '',
                effort=profile.get('effort', ''),
                status=status,
            )
        findings = validate_findings(outcome.get('findings'))
        blockers = [f for f in findings if f['severity'] in BLOCKING_SEVERITIES]
        if blockers:
            summary = ' / '.join(f"[{f['severity']}/{f['category']}] {f['title']}" for f in blockers)
            raise FactoryError('Revue agent · bugs bloquants détectés · ' + summary)
        if outcome.get('approve') is not True:
            raise FactoryError('Revue agent · ' + str(outcome.get('reason', 'fusion suspendue')))
        checks = list(profile.get('checks', []))
        for command in outcome.get('checks', []):
            if command not in checks:
                checks.append(command)
        already_set = {tuple(cmd) for cmd in already_checked if isinstance(cmd, (list, tuple))}
        all_for_validation = list(checks)
        for cmd in already_checked:
            if cmd not in all_for_validation:
                all_for_validation.append(cmd)
        validate_checks(all_for_validation)
        pending_checks = [command for command in checks if tuple(command) not in already_set]
        for idx, command in enumerate(pending_checks):
            sandbox_check(tree, command, output / f'check-{idx}.log', deadline, lock_fd, repo=repo)
        if git(tree, 'rev-parse', 'HEAD') != sha or git(tree, 'diff', '--name-only', 'HEAD'):
            raise FactoryError('Les vérifications ont modifié la version examinée.')
        return outcome['reason']


def validate(pr, item):
    expected_base = _item_base_branch(item)
    if (
        pr['head']['sha'] != item['head']
        or pr['base']['ref'] != expected_base
        or not is_mergeable_base_branch(pr['base']['ref'])
        or pr['base']['repo']['full_name'].casefold() != item['slug']
    ):
        raise FactoryError('La tête ou la cible a changé. Revoir cette PR avant de la remettre en file.')
    if pr['state'] != 'open' and not pr['merged']:
        raise FactoryError('Cette PR a été fermée.')


def merged_notice(store, pr, sha, reason=''):
    merged_jobs = []
    with store.connection() as db:
        for row in db.execute(
            """UPDATE jobs SET state='merged' WHERE state='pr_opened' AND candidate=?
                               AND id IN (SELECT job FROM events WHERE kind='pr_opened' AND detail=?) RETURNING id""",
            (pr['head']['sha'], pr['html_url']),
        ).fetchall():
            db.execute("INSERT INTO events(job,kind,detail) VALUES (?,'merged',?)", (row['id'], pr['html_url']))
            merged_jobs.append(row['id'])
        for row in db.execute(
            """UPDATE jobs SET state='merged'
               WHERE state IN ('verified', 'approved', 'pr_opened')
                 AND id IN (SELECT job FROM job_prs WHERE url=? AND state='opened')
               RETURNING id""",
            (pr['html_url'],),
        ).fetchall():
            db.execute("INSERT INTO events(job,kind,detail) VALUES (?,'merged',?)", (row['id'], pr['html_url']))
            if row['id'] not in merged_jobs:
                merged_jobs.append(row['id'])
    from . import kanban

    for job_id in merged_jobs:
        kanban.notify_job(store, job_id, kind='merged', state_changed=True)
    kanban.on_pr_merged(store, pr.get('html_url'))
    return 'Fusionnée · ' + sha[:8] + (' · ' + reason if reason else '')


def _classify_github_check(check):
    name = check.get('name') or check.get('context') or 'check'
    url = (check.get('detailsUrl') or check.get('targetUrl') or '').strip()
    if check.get('status'):
        status = str(check['status']).upper()
        if status == 'COMPLETED':
            conclusion = (check.get('conclusion') or '').upper()
            if conclusion in ('SUCCESS', 'SKIPPED', 'NEUTRAL'):
                return ('passed', name, conclusion, url)
            return ('failed', name, conclusion or 'UNKNOWN', url)
        return ('pending', name, status, url)
    state = (check.get('state') or '').upper()
    if state in ('SUCCESS', 'SKIPPED', 'NEUTRAL'):
        return ('passed', name, state, url)
    if state in ('PENDING', 'EXPECTED', ''):
        return ('pending', name, state or 'PENDING', url)
    return ('failed', name, state, url)


def _github_check_poll_timeout():
    raw = os.environ.get('SF_GITHUB_CHECK_TIMEOUT', '').strip()
    if raw:
        try:
            parsed = float(raw)
        except ValueError:
            parsed = None
        if parsed is not None and math.isfinite(parsed) and parsed > 0:
            return parsed
    return float(GITHUB_CHECK_POLL_TIMEOUT)


def _wait_for_github_checks(repo, slug, item, accepted_bases):
    expected_base = _item_base_branch(item)
    deadline = time.monotonic() + _github_check_poll_timeout()
    while True:
        checks = json.loads(
            gh(
                repo,
                'view',
                str(item['number']),
                '--repo',
                slug,
                '--json',
                'reviewDecision,statusCheckRollup,headRefOid,baseRefOid,baseRefName',
            )
        )
        if (
            checks.get('headRefOid') != item['head']
            or checks.get('baseRefOid') not in accepted_bases
            or checks.get('baseRefName') != expected_base
        ):
            raise FactoryError('La branche a avancé depuis la revue.')
        if checks.get('reviewDecision') in ('CHANGES_REQUESTED', 'REVIEW_REQUIRED'):
            raise FactoryError('GitHub attend une revue ou des corrections.')
        pending = []
        for check in checks.get('statusCheckRollup') or []:
            kind, name, label, url = _classify_github_check(check)
            if kind == 'failed':
                raise FactoryError(f'Contrôle GitHub en échec · {name} ({label})' + (f' · {url}' if url else ''))
            if kind == 'pending':
                pending.append((name, label, url))
        if not pending:
            return
        now = time.monotonic()
        if now >= deadline:
            name, label, url = pending[0]
            raise FactoryError(
                f'Contrôle GitHub toujours en attente · {name} ({label})' + (f' · {url}' if url else '')
            )
        time.sleep(min(GITHUB_CHECK_POLL_INTERVAL, max(0.0, deadline - now)))


def merge(store, repo, item, lock_fd):
    remote, slug = origin(repo)
    if not slug or slug.casefold() != item['slug']:
        raise FactoryError('Le dépôt distant du projet a changé.')
    path = f"repos/{slug}/pulls/{item['number']}"
    pr = _refresh_pr_mergeable(repo, path, api(repo, path))
    validate(pr, item)
    if pr['merged']:
        return merged_notice(store, pr, pr['merge_commit_sha'])

    resolved_conflict = False
    conflict_note = ''
    base_ref = _item_base_branch(item, pr)
    for _ in range(2):
        live_base = _remote_branch_sha(repo, remote, base_ref)
        tracked = tracked_job(store, pr['html_url'])
        if pr.get('mergeable') is False:
            if item['mode'] != 'agent':
                raise FactoryError(f'Conflit avec {base_ref}. Une résolution est nécessaire.')
            if resolved_conflict:
                raise FactoryError(f'Conflit avec {base_ref} toujours présent après résolution automatique.')
            pr, _, conflict_note = resolve_conflicts(
                store, repo, remote, item, pr, lock_fd, base_sha=live_base or None, tracked=tracked
            )
            resolved_conflict = True
            validate(pr, item)
            if pr['merged']:
                return merged_notice(store, pr, pr['merge_commit_sha'], conflict_note)
            tracked = tracked_job(store, pr['html_url'])

        pr_verified_ok = False
        verified_pr_checks = ()
        if tracked:
            job, task, expected = tracked
            force_verify = resolved_conflict
            if not resolved_conflict:
                if job['state'] not in ('verified', 'approved', 'pr_opened', 'merged'):
                    raise FactoryError('La demande SoftwareFactory attend sa validation pour cette version.')
                candidate = job.get('candidate') if task is None else None
                bare = None
                candidate_conflict_ok = False
                if candidate and candidate != item['head']:
                    bare = store.directory(job['id']) / 'objects.git'
                    jp = store.job_pr(job['id'])
                    published_for_candidate = (
                        same_commit_tree(bare, item['head'], candidate)
                        or bool(
                            jp
                            and jp.get('state') == 'opened'
                            and jp.get('head') == item['head']
                            and jp.get('candidate') == candidate
                        )
                    )
                    if published_for_candidate:
                        pass
                    elif _is_sf_conflict_resolution(bare, remote, item['number'], candidate, item['head']):
                        candidate_conflict_ok = True
                        force_verify = True
                    else:
                        raise FactoryError('La demande SoftwareFactory attend sa validation pour cette version.')
                if expected != item['head']:
                    if candidate_conflict_ok and expected == candidate:
                        _sync_tracked_head(store, pr['html_url'], expected, item['head'])
                    else:
                        if bare is None:
                            bare = store.directory(job['id']) / 'objects.git'
                        if _is_sf_conflict_resolution(bare, remote, item['number'], expected, item['head']):
                            _sync_tracked_head(store, pr['html_url'], expected, item['head'])
                            force_verify = True
                        else:
                            raise FactoryError('La demande SoftwareFactory attend sa validation pour cette version.')
            elif expected != item['head'] and job['state'] in ('verified', 'approved', 'pr_opened', 'merged'):
                bare = store.directory(job['id']) / 'objects.git'
                if _is_sf_conflict_resolution(bare, remote, item['number'], expected, item['head']):
                    _sync_tracked_head(store, pr['html_url'], expected, item['head'])
            if has_verifiable_plan(job):
                status, pr = _verify_pr_for_merge(
                    store,
                    repo,
                    remote,
                    slug,
                    path,
                    item,
                    pr,
                    job,
                    task,
                    force=force_verify,
                    expected_base=live_base or None,
                )
                if status == 'merged':
                    return merged_notice(store, pr, pr['merge_commit_sha'], conflict_note)
                if status == 'conflict':
                    if item['mode'] != 'agent':
                        raise FactoryError(f'Conflit avec {base_ref}. Une résolution est nécessaire.')
                    if resolved_conflict:
                        raise FactoryError(f'Conflit avec {base_ref} toujours présent après résolution automatique.')
                    live_base = _remote_branch_sha(repo, remote, base_ref)
                    pr, _, conflict_note = resolve_conflicts(
                        store, repo, remote, item, pr, lock_fd, base_sha=live_base or None, tracked=tracked
                    )
                    resolved_conflict = True
                    validate(pr, item)
                    if pr['merged']:
                        return merged_notice(store, pr, pr['merge_commit_sha'], conflict_note)
                    continue
                pr_verified_ok = True
                verified_pr_checks = tuple(job['profile'].get('checks') or (job.get('plan') or {}).get('checks') or ())

        if item['mode'] == 'agent':
            expected_base = live_base or pr['base']['sha']
            fast_reason = _can_skip_redundant_merge_review(
                store, tracked, item, expected_base, resolved_conflict, pr_verified_ok, remote=remote
            )
            if fast_reason:
                reason = fast_reason
            else:
                try:
                    reason = agent_review(
                        store,
                        repo,
                        remote,
                        item,
                        pr,
                        lock_fd,
                        base_sha=expected_base,
                        tracked=tracked,
                        already_checked=verified_pr_checks,
                    )
                except FactoryError as exc:
                    if not resolved_conflict and 'merge-tree' in str(exc).lower():
                        live_base = _remote_branch_sha(repo, remote, base_ref)
                        pr, _, conflict_note = resolve_conflicts(
                            store, repo, remote, item, pr, lock_fd, base_sha=live_base or None, tracked=tracked
                        )
                        resolved_conflict = True
                        validate(pr, item)
                        if pr['merged']:
                            return merged_notice(store, pr, pr['merge_commit_sha'], conflict_note)
                        continue
                    raise
            if conflict_note:
                reason = f'{conflict_note} · {reason}' if reason else conflict_note
        else:
            expected_base = pr['base']['sha']
            reason = ''

        accepted_bases = {pr['base']['sha'], expected_base}
        settings = api(repo, f'repos/{slug}')
        methods = {'merge': 'allow_merge_commit', 'squash': 'allow_squash_merge', 'rebase': 'allow_rebase_merge'}
        method = next((name for name, setting in methods.items() if settings.get(setting)), None)
        if not method:
            raise FactoryError('Aucune méthode de fusion disponible.')
        latest = api(repo, path)
        validate(latest, item)
        if latest['merged']:
            return merged_notice(store, latest, latest['merge_commit_sha'])
        if latest['base']['sha'] not in accepted_bases:
            raise FactoryError(f'{base_ref} a avancé pendant la vérification. Remettre cette PR en file.')
        _wait_for_github_checks(repo, slug, item, accepted_bases)
        if latest['draft']:
            gh(repo, 'ready', str(item['number']), '--repo', slug)
            ready = api(repo, path)
            validate(ready, item)
            if ready['base']['sha'] not in accepted_bases or ready['draft']:
                raise FactoryError('La PR a changé depuis sa publication.')
        try:
            result = api(repo, path + '/merge', dict(sha=item['head'], merge_method=method), method='PUT')
        except (FactoryError, OSError, subprocess.SubprocessError) as exc:
            observed = api(repo, path)
            validate(observed, item)
            if observed['merged']:
                return merged_notice(store, observed, observed['merge_commit_sha'], reason)
            if _is_merge_conflict_error(exc, observed):
                if item['mode'] != 'agent':
                    raise FactoryError(f'Conflit avec {base_ref}. Une résolution est nécessaire.') from exc
                if not resolved_conflict:
                    live_base = _remote_branch_sha(repo, remote, base_ref) or (observed.get('base') or {}).get('sha')
                    pr, _, conflict_note = resolve_conflicts(
                        store, repo, remote, item, observed, lock_fd, base_sha=live_base, tracked=tracked
                    )
                    resolved_conflict = True
                    validate(pr, item)
                    if pr['merged']:
                        return merged_notice(store, pr, pr['merge_commit_sha'], conflict_note)
                    continue
            raise
        if result.get('merged') is not True:
            raise FactoryError(result.get('message', 'GitHub n’a pas confirmé la fusion.'))
        return merged_notice(store, pr, result['sha'], reason)
    raise FactoryError('Fusion impossible après résolution automatique des conflits.')
