import json
import os
import re
import subprocess
import time
from urllib.parse import urlparse

from . import web_health
from .design import gate as design_gate
from .checks import run_checks
from .github import gh
from .github_evidence import commit_status, publish_report
from .process import git
from .time_budget import deadline_for
from .proofs import ProofFailure, run_proofs
from .storage import FactoryError, pr_number_from_url
from .task_prs import origin


class DesignUncertain(FactoryError):
    pass


class ClosedPullRequest(FactoryError):
    pass


def pull_requests(store, job):
    jp = store.job_pr(job['id'])
    if jp and jp['state'] == 'opened' and jp['url']:
        return [dict(name=None, url=jp['url'], head=jp['head'], base=jp['base_ref'])]
    rows = [dict(name=p['task'], url=p['url'], head=p['head'], base=p['base_ref'])
            for p in store.task_prs(job['id']) if p['state'] == 'opened']
    if job['state'] == 'pr_opened':
        event = next(e for e in reversed(store.events(job['id'])) if e['kind'] == 'pr_opened')
        rows.append(dict(name=None, url=event['detail'], head=job['candidate'], base=job['profile']['branch']))
    return rows


def _has_commit(bare, sha):
    return (
        subprocess.run(
            ['git', 'cat-file', '-e', f'{sha}^{{commit}}'],
            cwd=bare,
            capture_output=True,
        ).returncode
        == 0
    )


def _synthesize_local_merge(bare, url, number, base_ref, target_base, head):
    if not _has_commit(bare, target_base):
        try:
            git(bare, 'fetch', '--no-tags', '--no-write-fetch-head', url, f'refs/heads/{base_ref}')
        except FactoryError:
            pass
        if not _has_commit(bare, target_base):
            git(bare, 'fetch', '--no-tags', '--no-write-fetch-head', url, target_base)
    if not _has_commit(bare, head):
        try:
            git(bare, 'fetch', '--no-tags', '--no-write-fetch-head', url, f'refs/pull/{number}/head')
        except FactoryError:
            pass
        if not _has_commit(bare, head):
            git(bare, 'fetch', '--no-tags', '--no-write-fetch-head', url, head)
    try:
        tree = git(bare, 'merge-tree', '--write-tree', target_base, head)
    except FactoryError as exc:
        msg = str(exc).lower()
        if 'merge-tree' in msg or 'conflict' in msg:
            raise FactoryError(f'Conflit avec {base_ref} : merge-tree a échoué') from exc
        raise
    tree = tree.splitlines()[0].strip()
    commit_env = dict(
        os.environ,
        GIT_AUTHOR_DATE='1970-01-01T00:00:00Z',
        GIT_COMMITTER_DATE='1970-01-01T00:00:00Z',
        GIT_AUTHOR_NAME='SoftwareFactory',
        GIT_AUTHOR_EMAIL='agent@softwarefactory.local',
        GIT_COMMITTER_NAME='SoftwareFactory',
        GIT_COMMITTER_EMAIL='agent@softwarefactory.local',
    )
    return git(
        bare,
        'commit-tree',
        tree,
        '-p',
        target_base,
        '-p',
        head,
        '-m',
        'Intégration locale',
        env=commit_env,
    )


def _revisions_match(first, second):
    if first.get('synthetic') or second.get('synthetic'):
        return (first['number'], first['base'], first['head']) == (second['number'], second['base'], second['head'])
    return first == second


def merge_revision(repo, bare, url, slug, pr, *, expected_base=None, allow_local_merge=False):
    parsed = urlparse(pr['url'])
    match = re.fullmatch('/' + re.escape(slug) + r'/pull/(\d+)/?', parsed.path, re.I)
    if parsed.hostname != 'github.com' or not match:
        raise FactoryError('PR étrangère au dépôt enregistré')
    number = match[1]
    info = json.loads(gh(repo, 'view', number, '--repo', slug, '--json',
                         'state,baseRefName,baseRefOid,headRefOid,isCrossRepository'))
    if info['state'] in ('MERGED', 'CLOSED'):
        raise ClosedPullRequest('la PR est fermée ou fusionnée')
    if (info['state'] != 'OPEN' or info['isCrossRepository'] or info['baseRefName'] != pr['base']
            or info['headRefOid'] != pr['head']):
        raise FactoryError('la PR a changé de tête, de cible ou d’état')
    base_listing = git(bare, 'ls-remote', '--heads', url, f"refs/heads/{pr['base']}").split()
    live_base = base_listing[0] if base_listing else ''
    if expected_base and live_base and live_base != expected_base:
        raise FactoryError('la cible ou la PR a avancé pendant la vérification')
    target_base = live_base or expected_base or info['baseRefOid']
    ref = 'refs/pull/' + number + '/merge'
    listing = git(bare, 'ls-remote', url, ref).split()
    if listing:
        sha = listing[0]
        try:
            git(bare, 'fetch', '--no-tags', '--no-write-fetch-head', url, ref)
            parents = git(bare, 'show', '-s', '--format=%P', sha).split()
        except FactoryError:
            if not allow_local_merge:
                raise
            parents = []
        if parents == [target_base, pr['head']]:
            return dict(number=number, base=target_base, head=pr['head'], merge=sha)
        if not allow_local_merge:
            raise FactoryError('le commit de fusion ne correspond pas aux versions courantes de la PR')
    elif not allow_local_merge:
        raise FactoryError('commit de fusion GitHub indisponible')
    local_sha = _synthesize_local_merge(bare, url, number, pr['base'], target_base, pr['head'])
    return dict(number=number, base=target_base, head=pr['head'], merge=local_sha, synthetic=True)


def has_verifiable_plan(job):
    plan = job.get('plan')
    if not isinstance(plan, dict) or not plan:
        return False
    if plan.get('proofs') or plan.get('regressions'):
        return True
    profile = job.get('profile') or {}
    return profile.get('proof_version', 0) >= 2 and bool(profile.get('checks') or plan.get('checks'))


def _task_owners(job, task):
    owners = set()
    tasks = {
        t['id']: t
        for t in (job.get('plan') or {}).get('tasks') or []
        if isinstance(t, dict) and t.get('id')
    }
    if task not in tasks:
        return {task}
    pending = [task]
    while pending:
        name = pending.pop()
        if name not in owners:
            owners.add(name)
            pending.extend(tasks.get(name, {}).get('depends_on') or [])
    return owners


def _has_unmerged_sibling_tasks(store, job, bare, slug, base_sha, task):
    if task is None:
        return False
    opened = [p for p in store.task_prs(job['id']) if p.get('state') == 'opened' and p.get('task')]
    if len(opened) <= 1:
        return False
    owners = _task_owners(job, task)
    siblings = [p for p in opened if p['task'] not in owners]
    if not siblings:
        return False
    merged_urls = {
        e['detail']
        for e in store.events(job['id'])
        if e['kind'] in ('merged', 'task_pr_merged') and e.get('detail')
    }
    merged_numbers = set()
    if slug:
        from . import merge_queue

        merged_numbers = {
            row['number'] for row in merge_queue.entries(store, slug) if row.get('state') == 'merged'
        }
    for sibling in siblings:
        url = sibling.get('url') or ''
        if url and url in merged_urls:
            continue
        num = pr_number_from_url(url)
        if num is not None and num in merged_numbers:
            continue
        head = sibling.get('head') or ''
        if head and base_sha and bare is not None and bare.exists():
            proc = subprocess.run(
                ['git', 'merge-base', '--is-ancestor', head, base_sha],
                cwd=bare,
                capture_output=True,
            )
            if proc.returncode == 0:
                continue
        return True
    return False


def applicable_proofs(job, task, *, include_global=True):
    proofs = (job.get('plan') or {}).get('proofs') or []
    if task is not None:
        owners = _task_owners(job, task)
        if include_global:
            owners.add('')
            proofs = [p for p in proofs if p['owner'] in owners] or proofs
        else:
            proofs = [p for p in proofs if p['owner'] in owners]
    return proofs


def applicable_checks(job, *, include_global=True):
    profile_checks = (job.get('profile') or {}).get('checks') or []
    if profile_checks:
        return list(profile_checks)
    if not include_global:
        return []
    return list((job.get('plan') or {}).get('checks') or [])


def verify_one(store, job, bare, url, slug, pr, lock_fd, *, force, expected_base=None, allow_local_merge=False):
    key = job['id']
    repo = job['profile']['repo']
    revision = merge_revision(
        repo, bare, url, slug, pr, expected_base=expected_base, allow_local_merge=allow_local_merge
    )
    include_global = not _has_unmerged_sibling_tasks(store, job, bare, slug, revision['base'], pr['name'])
    proofs = applicable_proofs(job, pr['name'], include_global=include_global)
    checks = applicable_checks(job, include_global=include_global)
    proof_ids = [p['id'] for p in proofs]
    previous = [json.loads(e['detail']) for e in store.events(key) if e['kind'] == 'pr_verification']
    if not force:
        for result in reversed(previous):
            if result['url'] == pr['url']:
                cached_ids = result.get('proof_ids')
                if (
                    result.get('revision') == revision
                    and result['state'] == 'passed'
                    and (cached_ids is None or cached_ids == proof_ids)
                    and result.get('include_global', True) == include_global
                ):
                    return result
                break
    folder = store.directory(key) / f"pr-{revision['number']}-{time.time_ns()}"
    folder.mkdir()
    sha = revision['merge']
    status_sha = revision['head'] if revision.get('synthetic') else sha
    deadline = deadline_for(job['profile'])
    commit_status(repo, slug, status_sha, 'pending')
    rows = []
    design_rows = []
    check_state = 'non exécutés'
    state = 'passed'
    diagnosis = ''
    try:
        if 'design' in job['profile']:
            design = design_gate.inspect(store, job, bare, sha, folder / 'design', deadline, lock_fd, 'merge')
            store.record(key, 'design', json.dumps(design_gate.summary(design), ensure_ascii=False))
            design_rows.append(dict(id='design', criterion='Design sur mobile et ordinateur', state=design['state']))
            if design['state'] in ('question', 'inconclusive'):
                raise DesignUncertain(design_gate.detail(design))
            if design['state'] != 'passed':
                raise FactoryError(design_gate.detail(design))
        else:
            health = web_health.inspect_candidate(
                store, job, bare, sha, folder / 'web-health', deadline, lock_fd, stage='merge'
            )
            if health and health['state'] != 'skipped':
                design_rows.append(dict(id='web-health', criterion='Santé runtime web (390/1440 px)', state=health['state']))
                if health['state'] != 'passed':
                    raise FactoryError(web_health.detail(health))
        rows = run_proofs(store, key, bare, folder, 'merge', sha, proofs, deadline, lock_fd,
                          regressions=job['plan'].get('regressions', []))
        if checks:
            checkout = folder / 'integration'
            git(bare, 'worktree', 'add', '--detach', checkout, sha)
            check_state = 'échec'
            run_checks(store, key, sha, checks, checkout, folder, deadline, lock_fd, repo=repo)
            check_state = 'réussis'
        elif not include_global and (job.get('plan') or {}).get('checks'):
            check_state = 'différés (PR sœurs non fusionnées)'
    except DesignUncertain as exc:
        state = 'inconclusive'
        diagnosis = str(exc)
    except ProofFailure as exc:
        rows = exc.results
        state = 'inconclusive' if any(r['state'] == 'inconclusive' for r in exc.failures) else 'failed'
        diagnosis = str(exc)
    except (FactoryError, OSError) as exc:
        state = 'failed'
        diagnosis = str(exc)
    latest = merge_revision(
        repo, bare, url, slug, pr, expected_base=expected_base, allow_local_merge=allow_local_merge
    )
    if not _revisions_match(latest, revision):
        raise FactoryError('la cible ou la PR a avancé pendant la vérification')
    report = publish_report(repo, slug, key, revision, state, design_rows + rows, check_state)
    commit_status(repo, slug, status_sha, {'passed': 'success', 'failed': 'failure', 'inconclusive': 'error'}[state], report)
    result = dict(url=pr['url'], task=pr['name'], state=state, revision=revision, artifacts=str(folder),
                  detail=diagnosis, report=report, proof_ids=proof_ids, include_global=include_global)
    return result


def verify_pull_requests(store, job, lock_fd, *, force=False, task=None):
    if job['state'] not in ('verified', 'approved', 'pr_opened') or not has_verifiable_plan(job):
        return []
    results = []
    bare = store.directory(job['id']) / 'objects.git'
    for pr in pull_requests(store, job):
        if task is not None and task != pr['name']:
            continue
        try:
            url, slug = origin(job['profile']['repo'])
            expected = job['profile'].get('github_origin')
            if not slug or (expected and slug.casefold() != expected.casefold()):
                raise FactoryError('origin GitHub indisponible ou modifié')
            result = verify_one(store, job, bare, url, slug, pr, lock_fd, force=force)
        except ClosedPullRequest:
            continue
        except (FactoryError, OSError, ValueError, subprocess.SubprocessError) as exc:
            result = dict(url=pr['url'], task=pr['name'], state='inconclusive', detail=str(exc))
        results.append(result)
        detail = json.dumps(result, ensure_ascii=False)
        if not any(e['detail'] == detail for e in store.events(job['id']) if e['kind'] == 'pr_verification'):
            store.record(job['id'], 'pr_verification', detail)
    return results
