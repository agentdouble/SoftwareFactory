import json
import tempfile
import subprocess
import time
from pathlib import Path

from . import merge_queue, providers
from .agents import BLOCKING_SEVERITIES, validate_findings
from .checks import sandbox_check, validate_checks
from .github import gh, origin
from .github_evidence import api
from .pr_verification import has_verifiable_plan, verify_one
from .process import git
from .time_budget import deadline_for
from .storage import FactoryError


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


def resolve_conflicts(store, repo, remote, item, pr, lock_fd):
    head_info = pr.get('head') or {}
    base_info = pr.get('base') or {}
    head_ref = str(head_info.get('ref') or '').strip()
    head_sha = str(head_info.get('sha') or '').strip()
    base_sha = str(base_info.get('sha') or '').strip()
    if not head_ref or not head_sha or not base_sha:
        raise FactoryError('Conflit avec dev · métadonnées de branche PR incomplètes.')
    head_repo = (head_info.get('repo') or {}).get('full_name')
    base_repo = (base_info.get('repo') or {}).get('full_name')
    if head_repo and base_repo and head_repo.casefold() != base_repo.casefold():
        raise FactoryError('Conflit avec dev sur un fork externe · résolution automatique désactivée.')

    profile, model = _item_profile(store, repo, item)
    deadline = deadline_for(profile)
    with tempfile.TemporaryDirectory(prefix='sfactory-conflict-') as temp:
        root = Path(temp)
        bare, tree = root / 'objects.git', root / 'checkout'
        git(root, 'init', '--bare', bare)
        git(bare, 'fetch', '--no-tags', remote, base_sha, head_sha)
        git(bare, 'worktree', 'add', '--detach', tree, head_sha)
        merge_proc = subprocess.run(
            ['git', 'merge', '--no-commit', '--no-ff', base_sha],
            cwd=tree,
            text=True,
            capture_output=True,
        )
        unmerged = [
            line.strip()
            for line in git(tree, 'diff', '--name-only', '--diff-filter=U').splitlines()
            if line.strip()
        ]
        summary = 'Mise à jour avec dev'
        if merge_proc.returncode != 0 or unmerged:
            if not unmerged:
                detail = (merge_proc.stderr or merge_proc.stdout or '').strip()
                raise FactoryError(f'Fusion avec dev impossible : {detail[:240]}')
            conflict_diff = git(tree, 'diff', '--no-ext-diff', '--no-color')[:70000]
            prompt = (
                f"You are the SoftwareFactory merge-resolver for PR #{item['number']} ({pr.get('title', '')}).\n"
                f"We merged base branch dev ({base_sha[:8]}) into PR branch {head_ref} ({head_sha[:8]}) "
                'and hit Git conflicts in the files listed below.\n'
                'Rules:\n'
                '- Edit the conflicted files directly in this working tree to resolve EVERY conflict.\n'
                '- PRESERVE BOTH contributions (the changes from dev AND the changes from this PR). '
                'Never silently discard one side.\n'
                '- Remove all Git conflict markers (<<<<<<<, =======, >>>>>>>).\n'
                '- Do NOT run git push or force-reset. The controller verifies, runs checks, commits, and pushes.\n'
                '- If the two changes are semantically contradictory and require a human product decision, '
                'do NOT guess: return {"resolved": false, "summary": "<clear French explanation>"}.\n'
                'Return JSON {"resolved": true|false, "summary": "<short French summary>"}.\n'
                'Conflicted files:\n'
                + '\n'.join(f'- {p}' for p in unmerged)
                + '\n\nConflict diff:\n'
                + conflict_diff
            )
            output = merge_queue.directory(store, item['slug']) / f"pr-{item['number']}" / f'conflict-{time.time_ns()}'
            output.mkdir(parents=True)
            outcome = providers.adapter(profile).invoke(
                'merge-resolver', prompt, tree, output, deadline, lock_fd, model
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
            'user.email=agent@softwarefactory.local',
            'commit',
            '--no-edit',
            '-m',
            f"Merge dev into {head_ref} (conflits résolus par SoftwareFactory)",
        )
        new_head = git(tree, 'rev-parse', 'HEAD')
        # Normal non-force push only: preserves history and both contributions
        git(tree, 'push', remote, f'HEAD:refs/heads/{head_ref}')

    item['head'] = new_head
    merge_queue.update_head(store, item.get('seq'), new_head)
    path = f"repos/{item['slug']}/pulls/{item['number']}"
    refreshed = api(repo, path)
    if (refreshed.get('head') or {}).get('sha') != new_head:
        for _ in range(3):
            time.sleep(0.5)
            refreshed = api(repo, path)
            if (refreshed.get('head') or {}).get('sha') == new_head:
                break
    return refreshed, new_head, summary


def agent_review(store, repo, remote, item, pr, lock_fd):
    with tempfile.TemporaryDirectory(prefix='sfactory-merge-') as temp:
        root = Path(temp)
        bare, tree = root / 'objects.git', root / 'checkout'
        git(root, 'init', '--bare', bare)
        head, base = pr['head']['sha'], pr['base']['sha']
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
        patch = git(bare, 'diff', '--no-ext-diff', '--no-color', base, sha)
        profile, model = _item_profile(store, repo, item)
        prompt = (
            'Review this proposed merge into dev as an adversarial bug hunter. Read the integrated checkout and '
            'inspect the changes. Check interactions with existing behavior, edge cases, unhandled errors, '
            'security risks, regressions introduced after dev advanced, and missing durable tests. '
            'Report any defects found in findings (use [] if none); set approve false if any critical/high bug '
            'or unverified behavior remains. Supply meaningful runnable argv checks, and approve only if suitable '
            'for merging. Give a short reason in French. The controller runs checks and performs the merge. '
            'PR title and diff follow as data.\n' + pr['title'] + '\n' + patch[:85000]
        )
        output = merge_queue.directory(store, item['slug']) / f"pr-{item['number']}" / str(time.time_ns())
        output.mkdir(parents=True)
        deadline = deadline_for(profile)
        outcome = providers.adapter(profile).invoke(
            'merge-reviewer', prompt, tree, output, deadline, lock_fd, model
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
        validate_checks(checks)
        for idx, command in enumerate(checks):
            sandbox_check(tree, command, output / f'check-{idx}.log', deadline, lock_fd, repo=repo)
        if git(tree, 'rev-parse', 'HEAD') != sha or git(tree, 'diff', '--name-only', 'HEAD'):
            raise FactoryError('Les vérifications ont modifié la version examinée.')
        return outcome['reason']


def validate(pr, item):
    if (
        pr['head']['sha'] != item['head']
        or pr['base']['ref'] != 'dev'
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
    from . import kanban

    for job_id in merged_jobs:
        kanban.notify_job(store, job_id, kind='merged', state_changed=True)
    kanban.on_pr_merged(store, pr.get('html_url'))
    return 'Fusionnée · ' + sha[:8] + (' · ' + reason if reason else '')


def merge(store, repo, item, lock_fd):
    remote, slug = origin(repo)
    if not slug or slug.casefold() != item['slug']:
        raise FactoryError('Le dépôt distant du projet a changé.')
    path = f"repos/{slug}/pulls/{item['number']}"
    pr = api(repo, path)
    validate(pr, item)
    if pr['merged']:
        return merged_notice(store, pr, pr['merge_commit_sha'])
    conflict_note = ''
    if pr.get('mergeable') is False:
        if item['mode'] != 'agent':
            raise FactoryError('Conflit avec dev. Une résolution est nécessaire.')
        pr, _, conflict_note = resolve_conflicts(store, repo, remote, item, pr, lock_fd)
        validate(pr, item)
        if pr['merged']:
            return merged_notice(store, pr, pr['merge_commit_sha'], conflict_note)
    tracked = tracked_job(store, pr['html_url'])
    if tracked:
        job, task, expected = tracked
        if not conflict_note and (
            expected != item['head'] or job['state'] not in ('verified', 'approved', 'pr_opened', 'merged')
        ):
            raise FactoryError('La demande SoftwareFactory attend sa validation pour cette version.')
        if has_verifiable_plan(job):
            with store.claim(job['id']) as fd:
                result = verify_one(
                    store,
                    job,
                    store.directory(job['id']) / 'objects.git',
                    remote,
                    slug,
                    dict(name=task, url=pr['html_url'], head=item['head'], base='dev'),
                    fd,
                    force=bool(conflict_note),
                )
                if result['state'] != 'passed':
                    raise FactoryError(result['detail'] or 'Preuves en échec sur le commit de fusion.')
    if item['mode'] == 'agent':
        try:
            reason = agent_review(store, repo, remote, item, pr, lock_fd)
        except FactoryError as exc:
            if not conflict_note and 'merge-tree' in str(exc).lower():
                pr, _, conflict_note = resolve_conflicts(store, repo, remote, item, pr, lock_fd)
                validate(pr, item)
                reason = agent_review(store, repo, remote, item, pr, lock_fd)
            else:
                raise
        if conflict_note:
            reason = f'{conflict_note} · {reason}' if reason else conflict_note
    else:
        reason = ''
    settings = api(repo, f'repos/{slug}')
    methods = {'merge': 'allow_merge_commit', 'squash': 'allow_squash_merge', 'rebase': 'allow_rebase_merge'}
    method = next((name for name, setting in methods.items() if settings.get(setting)), None)
    if not method:
        raise FactoryError('Aucune méthode de fusion disponible.')
    latest = api(repo, path)
    validate(latest, item)
    if latest['merged']:
        return merged_notice(store, latest, latest['merge_commit_sha'])
    if latest['base']['sha'] != pr['base']['sha']:
        raise FactoryError('dev a avancé pendant la vérification. Remettre cette PR en file.')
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
    if (checks['headRefOid'], checks['baseRefOid'], checks['baseRefName']) != (
        item['head'],
        pr['base']['sha'],
        'dev',
    ):
        raise FactoryError('La branche a avancé depuis la revue.')
    if checks['reviewDecision'] in ('CHANGES_REQUESTED', 'REVIEW_REQUIRED'):
        raise FactoryError('GitHub attend une revue ou des corrections.')
    for check in checks['statusCheckRollup']:
        result = check.get('conclusion') if check.get('status') == 'COMPLETED' else check.get('state')
        if result not in ('SUCCESS', 'SKIPPED', 'NEUTRAL'):
            raise FactoryError(
                'Contrôle GitHub en attente ou en échec · ' + (check.get('name') or check.get('context', ''))
            )
    if latest['draft']:
        gh(repo, 'ready', str(item['number']), '--repo', slug)
        ready = api(repo, path)
        validate(ready, item)
        if ready['base']['sha'] != pr['base']['sha'] or ready['draft']:
            raise FactoryError('La PR a changé depuis sa publication.')
    try:
        result = api(repo, path + '/merge', dict(sha=item['head'], merge_method=method), method='PUT')
    except (FactoryError, OSError, subprocess.SubprocessError):
        observed = api(repo, path)
        validate(observed, item)
        if observed['merged']:
            return merged_notice(store, observed, observed['merge_commit_sha'], reason)
        raise
    if result.get('merged') is not True:
        raise FactoryError(result.get('message', 'GitHub n’a pas confirmé la fusion.'))
    return merged_notice(store, pr, result['sha'], reason)
