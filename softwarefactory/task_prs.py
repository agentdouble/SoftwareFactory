import json
import subprocess
from pathlib import Path

from .github import gh, origin
from .process import git
from .pr_previews import automatic as publish_preview, outcomes as preview_outcomes
from .repair import RepairNeeded
from .storage import FactoryError
from .task_tree import task_tree


def remote_tip(repo, url, branch):
    ref = git(repo, 'ls-remote', '--heads', url, 'refs/heads/' + branch).split()
    return ref[0] if ref else ''


def push_branch(bare, url, branch, head, previous=''):
    remote = remote_tip(bare, url, branch)
    if remote == head:
        return
    if remote != previous:
        raise FactoryError(f'la branche distante {branch} a changé')
    git(bare, 'push', url, head + ':refs/heads/' + branch)


def task_branch(job, name):
    return f"sf-task/{job['id']}/{name}"


def job_branch(job):
    return f"factory/{job['id']}"


def use_single_pr(store, job):
    profile = job.get('profile') or {}
    if profile.get('pr_mode') == 'per_task':
        return False
    if any(p.get('state') == 'opened' and p.get('url') for p in store.task_prs(job['id'])):
        return False
    return True


def _has_commit(bare, sha):
    return (
        subprocess.run(
            ['git', 'cat-file', '-e', f'{sha}^{{commit}}'],
            cwd=bare,
            capture_output=True,
        ).returncode
        == 0
    )


def _is_ancestor(bare, ancestor, descendant):
    return (
        subprocess.run(
            ['git', 'merge-base', '--is-ancestor', ancestor, descendant],
            cwd=bare,
            capture_output=True,
        ).returncode
        == 0
    )


def same_commit_tree(bare, first, second):
    if not first or not second:
        return False
    if first == second:
        return True
    if not bare or not Path(bare).exists():
        return False
    if not (_has_commit(bare, first) and _has_commit(bare, second)):
        return False
    try:
        return git(bare, 'rev-parse', first + '^{tree}') == git(bare, 'rev-parse', second + '^{tree}')
    except (FactoryError, OSError):
        return False


def _resolve_job_pr_head(bare, url, candidate, remote_head):
    if not remote_head:
        return candidate
    if not _has_commit(bare, remote_head):
        git(bare, 'fetch', '--no-tags', '--no-write-fetch-head', url, remote_head)
    if git(bare, 'rev-parse', remote_head + '^{tree}') == git(bare, 'rev-parse', candidate + '^{tree}'):
        return remote_head
    if _is_ancestor(bare, remote_head, candidate):
        return candidate
    tree = git(bare, 'rev-parse', candidate + '^{tree}')
    return git(bare, 'commit-tree', tree, '-p', remote_head, '-m', 'Mise à jour SoftwareFactory')


def _job_pr_outcome(
    store,
    job_id,
    branch,
    base_sha,
    base_ref,
    *,
    slug='',
    head='',
    candidate='',
    state,
    url='',
    error='',
):
    existing = store.job_pr(job_id)
    changed = (
        existing is None
        or (existing['state'], existing['url'], existing['head'], existing['error']) != (state, url, head, error)
    )
    with store.connection() as db:
        db.execute(
            """INSERT INTO job_prs(job,branch,base_sha,base_ref,slug,head,candidate,state,url,error)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(job) DO UPDATE SET
                   branch=excluded.branch,
                   base_sha=excluded.base_sha,
                   base_ref=excluded.base_ref,
                   slug=excluded.slug,
                   head=excluded.head,
                   candidate=excluded.candidate,
                   state=excluded.state,
                   url=excluded.url,
                   error=excluded.error""",
            (job_id, branch, base_sha, base_ref, slug, head, candidate, state, url, error),
        )
        if changed:
            detail = json.dumps(dict(branch=branch, state=state, head=head, url=url, error=error))
            db.execute("INSERT INTO events(job,kind,detail) VALUES (?,'job_pr',?)", (job_id, detail))
    if changed:
        from . import issues, kanban

        kanban.notify_job(store, job_id, kind='job_pr')
        if state == 'opened' and url:
            issues.notify_pr_opened(store, job_id, url)


def publish_job_pr(store, job_id):
    job = store.job(job_id)
    candidate = job.get('candidate')
    if not candidate or candidate == job['base']:
        return None
    bare = store.directory(job_id) / 'objects.git'
    if not bare.exists():
        return None
    existing = store.job_pr(job_id)
    repo, target, base_sha = job['profile']['repo'], job['profile']['branch'], job['base']
    branch = job_branch(job)
    try:
        url, slug = origin(repo)
        if not slug:
            _job_pr_outcome(
                store,
                job_id,
                branch,
                base_sha,
                target,
                head=existing['head'] if existing else '',
                candidate=existing.get('candidate', '') if existing else '',
                state='local',
                url=existing['url'] if existing else '',
                error='origin GitHub requis',
            )
            return None
        expected = (existing and existing.get('slug')) or job['profile'].get('github_origin')
        if expected and expected.casefold() != slug.casefold():
            raise FactoryError('origin a changé depuis la création de la demande')
        prs = json.loads(
            gh(
                repo,
                'list',
                '--repo',
                slug,
                '--head',
                branch,
                '--state',
                'all',
                '--json',
                'state,url,baseRefName,headRefOid,isCrossRepository',
            )
        )
        pr = next((p for p in prs if not p['isCrossRepository']), None)
        remote_head = remote_tip(bare, url, branch)
        head = _resolve_job_pr_head(bare, url, candidate, remote_head)
        if pr and (pr['baseRefName'] != target or pr['state'] != 'OPEN'):
            if pr['state'] == 'MERGED' and pr['headRefOid'] == head:
                _job_pr_outcome(
                    store,
                    job_id,
                    branch,
                    base_sha,
                    target,
                    slug=slug,
                    head=head,
                    candidate=candidate,
                    state='opened',
                    url=pr['url'],
                )
                return pr['url']
            raise FactoryError('la PR a été fermée, fusionnée ou redirigée : ' + pr['url'])
        if not pr and existing and existing.get('state') == 'opened' and existing.get('url'):
            raise FactoryError('la PR déjà enregistrée est introuvable sur GitHub')
        upstream = remote_tip(bare, url, target)
        if not upstream:
            raise FactoryError(f'branche cible {target} absente sur origin')
        if upstream != base_sha:
            git(bare, 'fetch', '--no-tags', '--no-write-fetch-head', url, upstream)
            if git(bare, 'merge-base', upstream, base_sha) != base_sha:
                raise FactoryError('le commit de départ de la demande doit être présent sur la branche distante')
        git(bare, 'update-ref', f"refs/sfactory/job_pr/{job['id']}", head)
        push_branch(bare, url, branch, head, remote_head)
        if pr:
            link = pr['url']
        else:
            title = job['request'].splitlines()[0][:120]
            tasks = (job.get('plan') or {}).get('tasks') or []
            task_lines = '\n'.join(
                f"- `{t['id']}` — {str(t.get('instructions') or '').strip()}"
                for t in tasks
                if isinstance(t, dict) and t.get('id')
            )
            body = f"Demande\n\n{job['request']}\n"
            if task_lines:
                body += f"\nTâches intégrées\n\n{task_lines}\n"
            body += f"\nDemande SoftwareFactory `{job['id']}`. Candidat vérifié `{candidate[:12]}`."
            from . import issues

            closing_ref = issues.closing_reference_for_job(store, job_id, slug=slug)
            if closing_ref:
                body += f'\n\n{closing_ref}\n'
            link = gh(
                repo,
                'create',
                '--repo',
                slug,
                '--draft',
                '--head',
                branch,
                '--base',
                target,
                '--title',
                title,
                '--body-file',
                '-',
                body=body,
            )
        _job_pr_outcome(
            store,
            job_id,
            branch,
            base_sha,
            target,
            slug=slug,
            head=head,
            candidate=candidate,
            state='opened',
            url=link,
        )
        publish_preview(store, job, bare, origin, slug, link, base_sha, head)
        return link
    except (FactoryError, OSError, ValueError, subprocess.SubprocessError) as exc:
        _job_pr_outcome(
            store,
            job_id,
            branch,
            base_sha,
            target,
            slug=existing['slug'] if existing else '',
            head=existing['head'] if existing else '',
            candidate=existing.get('candidate', '') if existing else '',
            state='error',
            url=existing['url'] if existing else '',
            error=str(exc)[:1200],
        )
        return None


def select_base(job, bare, row, dependencies):
    wave = row['wave']
    files = git(bare, 'diff', '--name-only', '--no-renames', '-z', wave, row['source']).strip('\0').split('\0')
    candidates = [(job['base'], job['profile']['branch'])]
    candidates += [(dep['head'], task_branch(job, dep['task'])) for dep in dependencies if dep['state'] == 'opened']
    for sha, branch in candidates:
        if wave == sha or not git(bare, '--literal-pathspecs', 'diff', '--name-only', sha, wave, '--', *files):
            return sha, branch
    return wave, f"sf-base/{job['id']}/{wave}"


def legacy_publication(job, bare, row, previous, dependencies):
    wave, source = row['wave'], row['source']
    if previous:
        base, target, old = previous['base_sha'], previous['base_ref'], previous['head']
    else:
        base, target = select_base(job, bare, row, dependencies)
        old = base
    head = source
    if old != wave:
        tree = (git(bare, 'rev-parse', source + '^{tree}') if wave == base else
                git(bare, 'merge-tree', '--write-tree', '--merge-base=' + wave, old, source))
        head = old if tree == git(bare, 'rev-parse', old + '^{tree}') else git(
            bare, 'commit-tree', tree, '-p', old, '-m', 'Tâche ' + row['task'])
    return base, target, head


def prepare(store, job, bare, row, previous, slug, dependencies):
    if row['head']:
        return row
    if job['profile'].get('production_branch'):
        base, target = job['base'], job['profile']['branch']
        old = previous['head'] if previous else base
        tree = task_tree(store, job, bare, row)
        if old == row['wave'] and tree == git(bare, 'rev-parse', row['source'] + '^{tree}'):
            head = row['source']
        elif tree == git(bare, 'rev-parse', old + '^{tree}'):
            head = old
        else:
            head = git(bare, 'commit-tree', tree, '-p', old, '-m', 'Tâche ' + row['task'])
    else:
        base, target, head = legacy_publication(job, bare, row, previous, dependencies)
    git(bare, 'update-ref', f"refs/sfactory/publications/{row['seq']}", head)
    with store.connection() as db:
        db.execute('UPDATE task_outputs SET head=?,base_sha=?,base_ref=?,slug=? WHERE seq=?',
                   (head, base, target, slug, row['seq']))
    return dict(row, head=head, base_sha=base, base_ref=target, slug=slug)


def publish(store, job, bare, row, previous, url, slug):
    repo, target = job['profile']['repo'], job['profile']['branch']
    expected = row['slug'] or (previous and previous['slug']) or job['profile'].get('github_origin')
    if expected and expected.casefold() != slug.casefold():
        raise FactoryError('origin a changé depuis la création de la tâche')
    task = next(t for t in job['plan']['tasks'] if t['id'] == row['task'])
    deps = [pr for pr in store.task_prs(job['id']) if pr['task'] in task['depends_on']]
    row = prepare(store, job, bare, row, previous, slug, deps)
    branch = task_branch(job, row['task'])
    head, base = row['head'], row['base_ref']
    prs = json.loads(gh(repo, 'list', '--repo', slug, '--head', branch, '--state', 'all',
                        '--json', 'state,url,baseRefName,headRefOid,isCrossRepository'))
    pr = next((p for p in prs if not p['isCrossRepository']), None)
    if pr and (pr['baseRefName'] != base or pr['state'] != 'OPEN'):
        if pr['state'] == 'MERGED' and pr['headRefOid'] == head:
            return pr['url']
        raise FactoryError('la PR a été fermée, fusionnée ou redirigée : ' + pr['url'])
    if not pr and previous:
        raise FactoryError('la PR déjà enregistrée est introuvable sur GitHub')
    upstream = remote_tip(bare, url, target)
    if not upstream:
        raise FactoryError(f'branche cible {target} absente sur origin')
    if upstream != job['base']:
        git(bare, 'fetch', '--no-tags', '--no-write-fetch-head', url, upstream)
        if git(bare, 'merge-base', upstream, job['base']) != job['base']:
            raise FactoryError('le commit de départ de la demande doit être présent sur la branche distante')
    if base.startswith(f"sf-base/{job['id']}/"):
        push_branch(bare, url, base, row['base_sha'])
    elif base != target and not remote_tip(bare, url, base):
        raise FactoryError('la branche de la tâche prérequise est absente : ' + base)
    push_branch(bare, url, branch, head, previous['head'] if previous else '')
    if pr:
        return pr['url']
    prerequisites = '\n'.join(f"- {dep['task']} {dep['url']}" for dep in deps)
    body = (f"Demande\n\n{job['request']}\n\nTâche\n\n{task['instructions']}\n\n"
            f"Demande SoftwareFactory `{job['id']}`. La vérification globale est suivie dans la demande.")
    if prerequisites:
        body += '\n\nTâches prérequises\n\n' + prerequisites
    return gh(repo, 'create', '--repo', slug, '--draft', '--head', branch, '--base', base,
              '--title', row['task'] + ' · ' + job['request'].splitlines()[0][:110], '--body-file', '-', body=body)


def outcome(store, job, row, state, url='', error=''):
    changed = (row['state'], row['url'], row['error']) != (state, url, error)
    with store.connection() as db:
        db.execute('UPDATE task_outputs SET state=?,url=?,error=? WHERE seq=?', (state, url, error, row['seq']))
        if changed:
            detail = json.dumps(dict(task=row['task'], state=state, url=url, error=error))
            db.execute("INSERT INTO events(job,kind,detail) VALUES (?,'task_pr',?)", (job, detail))
    if changed:
        from . import kanban

        kanban.notify_job(store, job, kind='task_pr')


def publish_pending(store, job_id, task=None):
    job = store.job(job_id)
    if use_single_pr(store, job):
        if task is None and job['state'] in ('verified', 'approved', 'pr_opened'):
            publish_job_pr(store, job_id)
        return
    with store.connection() as db:
        query = "SELECT * FROM task_outputs WHERE job=? AND state!='opened'"
        rows = db.execute(query + (' AND task=?' if task else '') + ' ORDER BY seq',
                          (job_id, task) if task else (job_id,)).fetchall()
    bare = store.directory(job_id) / 'objects.git'
    blocked = set()
    for row in rows:
        name = row['task']
        if name in blocked:
            continue
        with store.connection() as db:
            previous = db.execute('SELECT * FROM task_outputs WHERE job=? AND task=? AND seq<? ORDER BY seq DESC LIMIT 1',
                                  (job_id, name, row['seq'])).fetchone()
        try:
            url, slug = origin(job['profile']['repo'])
            if not slug:
                outcome(store, job_id, row, 'local', error='origin GitHub requis')
                blocked.add(name)
                continue
            link = publish(store, job, bare, row, previous, url, slug)
            outcome(store, job_id, row, 'opened', url=link)
        except (FactoryError, OSError, ValueError, subprocess.SubprocessError) as exc:
            outcome(store, job_id, row, 'error', url=previous['url'] if previous else '', error=str(exc)[:1200])
            blocked.add(name)

    with store.connection() as db:
        sql = "SELECT * FROM task_outputs WHERE job=? AND state='opened'"
        if task is not None:
            sql += ' AND task=?'
        opened = db.execute(sql + ' ORDER BY seq', (job_id, task) if task is not None else (job_id,)).fetchall()
    latest = {row['task']: row for row in opened}
    for row in latest.values():
        if row['slug']:
            publish_preview(store, job, bare, origin, row['slug'], row['url'], row['base_sha'], row['head'])


def check_task_previews(store, job):
    latest = {entry['url']: entry for entry in preview_outcomes(store, job)}
    failures = {}
    for pr in store.task_prs(job):
        entry = latest.get(pr['url'], {})
        if entry.get('state') == 'error' and entry.get('head') == pr['head']:
            if not entry.get('render_failed'):
                publish_pending(store, job, pr['task'])
                entry = next(e for e in reversed(preview_outcomes(store, job)) if e['url'] == pr['url'])
            if entry.get('render_failed'):
                failures[pr['task']] = f"{pr['url']} — {entry['detail']}"
    if failures:
        raise RepairNeeded(list(failures), 'Corriger le parcours de capture de la PR.\n' + '\n'.join(failures.values()))
