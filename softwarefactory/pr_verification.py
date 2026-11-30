import json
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
from .storage import FactoryError
from .task_prs import origin


class DesignUncertain(FactoryError):
    pass


class ClosedPullRequest(FactoryError):
    pass


def pull_requests(store, job):
    rows = [dict(name=p['task'], url=p['url'], head=p['head'], base=p['base_ref'])
            for p in store.task_prs(job['id']) if p['state'] == 'opened']
    if job['state'] == 'pr_opened':
        event = next(e for e in reversed(store.events(job['id'])) if e['kind'] == 'pr_opened')
        rows.append(dict(name=None, url=event['detail'], head=job['candidate'], base=job['profile']['branch']))
    return rows


def merge_revision(repo, bare, url, slug, pr):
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
    ref = 'refs/pull/' + number + '/merge'
    listing = git(bare, 'ls-remote', url, ref).split()
    if not listing:
        raise FactoryError('commit de fusion GitHub indisponible')
    sha = listing[0]
    git(bare, 'fetch', '--no-tags', '--no-write-fetch-head', url, ref)
    if git(bare, 'show', '-s', '--format=%P', sha).split() != [info['baseRefOid'], pr['head']]:
        raise FactoryError('le commit de fusion ne correspond pas aux versions courantes de la PR')
    return dict(number=number, base=info['baseRefOid'], head=pr['head'], merge=sha)


def has_verifiable_plan(job):
    plan = job.get('plan')
    if not isinstance(plan, dict) or not plan:
        return False
    if plan.get('proofs') or plan.get('regressions'):
        return True
    profile = job.get('profile') or {}
    return profile.get('proof_version', 0) >= 2 and bool(profile.get('checks') or plan.get('checks'))


def applicable_proofs(job, task):
    proofs = (job.get('plan') or {}).get('proofs') or []
    if task is not None:
        owners = {''}
        pending = [task]
        tasks = {t['id']: t for t in job['plan']['tasks']}
        while pending:
            name = pending.pop()
            if name not in owners:
                owners.add(name)
                pending.extend(tasks[name]['depends_on'])
        proofs = [p for p in proofs if p['owner'] in owners] or proofs
    return proofs


def verify_one(store, job, bare, url, slug, pr, lock_fd, *, force):
    key = job['id']
    repo = job['profile']['repo']
    revision = merge_revision(repo, bare, url, slug, pr)
    previous = [json.loads(e['detail']) for e in store.events(key) if e['kind'] == 'pr_verification']
    if not force:
        for result in reversed(previous):
            if result['url'] == pr['url']:
                if result.get('revision') == revision and result['state'] == 'passed':
                    return result
                break
    folder = store.directory(key) / f"pr-{revision['number']}-{time.time_ns()}"
    folder.mkdir()
    sha = revision['merge']
    deadline = deadline_for(job['profile'])
    proofs = applicable_proofs(job, pr['name'])
    commit_status(repo, slug, sha, 'pending')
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
        checkout = folder / 'integration'
        git(bare, 'worktree', 'add', '--detach', checkout, sha)
        checks = job['profile']['checks'] or job['plan']['checks']
        check_state = 'échec'
        run_checks(store, key, sha, checks, checkout, folder, deadline, lock_fd, repo=repo)
        check_state = 'réussis'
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
    if merge_revision(repo, bare, url, slug, pr) != revision:
        raise FactoryError('la cible ou la PR a avancé pendant la vérification')
    report = publish_report(repo, slug, key, revision, state, design_rows + rows, check_state)
    commit_status(repo, slug, sha, {'passed': 'success', 'failed': 'failure', 'inconclusive': 'error'}[state], report)
    result = dict(url=pr['url'], task=pr['name'], state=state, revision=revision, artifacts=str(folder),
                  detail=diagnosis, report=report)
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
