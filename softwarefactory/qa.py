import fcntl
import json
import subprocess
import uuid
from pathlib import Path

from . import bug_hunt, bugs, kanban, providers, usage, web_health
from .branches import DEV, development_base
from .checks import sandbox_check
from .github import origin
from .process import git
from .project_memory import catalog, repository
from .proofs import observation
from .storage import FactoryError
from .time_budget import deadline_for


def policy(store, project, *, enable_bug_hunt=None, enable_web_health=None):
    profile = store.profile(project)
    if enable_bug_hunt is not None:
        profile['bug_hunt'] = bool(enable_bug_hunt)
    if enable_web_health is not None:
        profile['web_health'] = bool(enable_web_health)
    if enable_bug_hunt is not None or enable_web_health is not None:
        store.register(project, profile, replace=True)
    return {
        'project': project,
        'bug_hunt': bool(profile.get('bug_hunt', False)),
        'web_health': bool(profile.get('web_health', True)),
    }


def _replay_journey(bare, sha, folder, journey, deadline, lock_fd, *, repo):
    directory = Path(folder) / 'memory' / journey['id']
    directory.mkdir(parents=True, exist_ok=True)
    checkout = directory / 'checkout'
    log = directory / 'output.log'
    row = dict(
        id=journey['id'],
        criterion=journey['criterion'],
        command=journey['command'],
        expected=journey['expected'],
        observed=None,
        state='inconclusive',
        detail='',
        log=str(log),
    )
    try:
        git(bare, 'worktree', 'add', '--detach', checkout, sha)
        sandbox_check(checkout, journey['command'], log, deadline, lock_fd, repo=repo)
        if git(checkout, 'rev-parse', 'HEAD') != sha or git(checkout, 'diff', '--name-only', 'HEAD'):
            raise FactoryError('le parcours mémoire a modifié le checkout')
        row['observed'] = observation(log)
        row['state'] = 'passed' if row['observed'] == journey['expected'] else 'failed'
    except (FactoryError, OSError) as exc:
        row['detail'] = str(exc)
    finally:
        if checkout.exists():
            git(bare, 'worktree', 'remove', '--force', checkout)
    return row


def _run_gh(args, repo):
    return subprocess.run(['gh', *args], cwd=repo, text=True, capture_output=True, timeout=60)


def _create_github_issue(repo, slug, bug, sha):
    marker = f"SF-QA:{bug['fingerprint']}"
    existing_proc = _run_gh(
        ['issue', 'list', '--repo', slug, '--state', 'open', '--search', marker, '--json', 'number,url,body'],
        repo,
    )
    if existing_proc.returncode == 0 and existing_proc.stdout.strip():
        for issue in json.loads(existing_proc.stdout):
            if marker in (issue.get('body') or ''):
                return {'url': issue['url'], 'created': False}
    body_lines = [
        f"<!-- {marker} -->",
        f"**Sévérité :** `{bug['severity']}` · **Catégorie :** `{bug['category']}` · **Commit :** `{sha[:12]}`",
        '',
        '### Observation',
        bug.get('observed') or bug['title'],
    ]
    if bug.get('file'):
        body_lines.extend(['', f"**Zone :** `{bug['file']}`"])
    if bug.get('reproduction'):
        body_lines.extend(['', '### Reproduction', bug['reproduction']])
    if bug.get('repro_command'):
        body_lines.extend(['', '```json', json.dumps(bug['repro_command'], ensure_ascii=False), '```'])
    proc = _run_gh(
        [
            'issue', 'create', '--repo', slug,
            '--title', f"[QA/{bug['severity']}] {bug['title']}"[:120],
            '--body', '\n'.join(body_lines),
        ],
        repo,
    )
    if proc.returncode != 0:
        raise FactoryError(proc.stderr.strip() or 'création issue GitHub impossible')
    return {'url': proc.stdout.strip(), 'created': True}


def _invoke_qa_agent(factory, profile, prompt, checkout, output, deadline, lock_fd, *, project=''):
    config = providers.for_role(profile, 'qa-auditor')
    agent = factory.agent if factory.agent is not None else providers.adapter(profile, 'qa-auditor')
    status = 'done'
    try:
        return agent.invoke('qa-auditor', prompt, checkout, output, deadline, lock_fd, config['model'])
    except Exception:
        status = 'error'
        raise
    finally:
        usage.record_from_log(
            factory.store,
            Path(output) / 'agent.log',
            scope='qa',
            project=project,
            role='qa-auditor',
            provider=config['provider'],
            model=config['model'] or '',
            effort=config['effort'],
            status=status,
        )


def run_audit(
    factory,
    project,
    *,
    rev=None,
    static_only=False,
    explore=True,
    create_jobs=False,
    create_kanban=False,
    create_issues=False,
):
    store = factory.store
    base_profile = store.profile(project)
    profile = providers.profile_for(store, base_profile)
    repo = profile['repo']
    if not Path(repo).is_dir():
        raise FactoryError(f'dépôt introuvable : {repo}')
    if rev:
        sha = git(repo, 'rev-parse', rev)
    else:
        branch = str(profile.get('branch') or DEV).strip() or DEV
        try:
            sha = development_base(repo, branch)
        except FactoryError:
            sha = git(repo, 'rev-parse', branch)
    run_id = 'qa-' + uuid.uuid4().hex[:12]
    qa_dir = store.home / 'qa' / run_id
    qa_dir.mkdir(parents=True, exist_ok=True)
    bare = qa_dir / 'objects.git'
    checkout = qa_dir / 'checkout'
    deadline = deadline_for(profile)

    checks_results = []
    memory_results = []
    web_report = None
    agent_summary = ''
    actionable = []
    unconfirmed = []
    all_findings = []

    with (qa_dir / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock_fd = lock.fileno()
        git(qa_dir, 'init', '--bare', str(bare))
        git(bare, 'fetch', '--no-tags', repo, sha)
        git(bare, 'worktree', 'add', '--detach', checkout, sha)
        try:
            # Phase 1A: project configured checks
            for index, cmd in enumerate(profile.get('checks', []), 1):
                log = qa_dir / f'check-{index}.log'
                try:
                    sandbox_check(checkout, cmd, log, deadline, lock_fd, repo=repo)
                    checks_results.append(dict(command=cmd, state='passed', log=str(log)))
                except FactoryError as exc:
                    checks_results.append(dict(command=cmd, state='failed', detail=str(exc), log=str(log)))
                    finding = dict(
                        severity='high',
                        category='regression',
                        file='checks',
                        title=f"Échec du contrôle projet : {' '.join(cmd)[:80]}",
                        detail=str(exc)[:400],
                        reproduction=f"Exécuter {' '.join(cmd)}",
                        repro_command=list(cmd),
                        reproduced=True,
                        repro_log=str(log),
                        status='confirmed',
                    )
                    actionable.append(finding)
                    all_findings.append(finding)

            # Phase 1B: replay verified project memory journeys
            journeys, _ = catalog(store, project, profile)
            for journey in journeys.values():
                row = _replay_journey(bare, sha, qa_dir, journey, deadline, lock_fd, repo=repo)
                memory_results.append(row)
                if row['state'] == 'failed':
                    finding = dict(
                        severity='high',
                        category='regression',
                        file='project_memory',
                        title=f"Régression parcours : {journey['criterion'][:80]}",
                        detail=f"attendu {row['expected']!r}, observé {row['observed']!r}",
                        reproduction=' → '.join(journey.get('steps') or [journey['criterion']]),
                        repro_command=list(journey['command']),
                        reproduced=True,
                        repro_log=row['log'],
                        status='confirmed',
                    )
                    actionable.append(finding)
                    all_findings.append(finding)

            # Phase 2: web runtime health + interactive smoke crawl
            if profile.get('web_health', True):
                web_report = web_health.inspect_checkout(
                    profile, bare, checkout, sha, qa_dir / 'web-health', deadline, lock_fd, explore=explore
                )
                if web_report['state'] == 'failed':
                    for item in web_report.get('findings', []):
                        enriched = dict(item, reproduced=True, status='confirmed')
                        actionable.append(enriched)
                        all_findings.append(enriched)

            # Phase 3: adversarial QA auditor with executable repro verification
            if not static_only:
                tracked = git(checkout, 'ls-files').splitlines()[:250]
                recent = git(checkout, 'log', '-n', '10', '--stat', '--oneline')
                guardrails = bugs.project_guardrails(store, project, profile)
                qa_context = {
                    'project': project,
                    'sha': sha,
                    'tracked_files': tracked,
                    'recent_commits': recent[:12000],
                    'checks': checks_results,
                    'memory_journeys': [
                        {k: r.get(k) for k in ('id', 'criterion', 'state', 'expected', 'observed', 'detail')}
                        for r in memory_results
                    ],
                    'web_health': {k: web_report.get(k) for k in ('state', 'errors')} if web_report else None,
                    'past_guardrails': guardrails,
                }
                prompt = (
                    'Act as a proactive QA Engineer & Adversarial Bug Hunter auditing this repository cleanly on '
                    f'commit {sha[:12]}. There is NO feature request: your sole job is to discover real, concrete '
                    'bugs, silent regressions, edge-case crashes, unhandled errors, broken contracts, race conditions, '
                    'security issues, UI runtime flaws, or critical untested paths.\n'
                    'Inspect the actual files in this read-only checkout. Return JSON with a concise French summary '
                    'and findings. Whenever a bug can be reproduced via command, provide repro_command as an argv list '
                    'that EXITS NON-ZERO or prints "SFACTORY_BUG_REPRODUCED <detail>" while the bug exists and exits '
                    '0 cleanly once fixed. The controller executes each repro_command in a clean sandbox to confirm '
                    'your finding. Do not invent hypothetical bugs without code evidence.\n'
                    'Audit context:\n' + json.dumps(qa_context, ensure_ascii=False)
                )
                raw = _invoke_qa_agent(
                    factory, profile, prompt, checkout, qa_dir / 'agent', deadline, lock_fd, project=project
                )
                if not isinstance(raw, dict) or not isinstance(raw.get('summary'), str):
                    raise FactoryError('rapport qa-auditor invalide')
                agent_summary = raw['summary'].strip()
                evaluated, blocking, unconf = bug_hunt.evaluate_findings(
                    raw.get('findings', []), bare, sha, qa_dir, deadline, lock_fd, repo=repo
                )
                all_findings.extend(evaluated)
                actionable.extend(blocking)
                unconfirmed.extend(unconf)
        finally:
            if checkout.exists():
                git(bare, 'worktree', 'remove', '--force', checkout)

    # Phase 4: persist, deduplicate bugs, optional job / Kanban / GitHub delegation
    should_create_jobs = bool(create_jobs or create_kanban)
    recorded_bugs = []
    created_jobs = []
    created_issues = []
    kanban_tickets = []
    for item in actionable:
        bug = bugs.record_bug(
            store,
            project,
            profile,
            source='qa',
            severity=item.get('severity', 'high'),
            category=item.get('category', 'logic'),
            title=item.get('title', 'Bug QA'),
            observed=item.get('detail', ''),
            file=item.get('file', ''),
            reproduction=item.get('reproduction', ''),
            repro_command=item.get('repro_command') or None,
            escaped=False,
            status='open',
            qa_run_id=run_id,
            sha=sha,
        )
        recorded_bugs.append(bug)
        if should_create_jobs and not bug.get('job_id'):
            request = bugs.format_bug_request(bug)
            job_id = factory.submit(
                project, request, source=f"qa:{bug['id']}", case_key=f"bug:{bug['fingerprint']}"
            )
            with store.connection() as db:
                db.execute("UPDATE bugs SET job_id=?, status='fixing' WHERE id=?", (job_id, bug['id']))
            bug = bugs.get_bug(store, bug['id'])
            recorded_bugs[-1] = bug
            created_jobs.append({'bug_id': bug['id'], 'job_id': job_id})
            if create_kanban and kanban.configured_file(store) is not None:
                kanban.notify_job(store, job_id, kind='queued', create_if_missing=True)
                kanban_tickets.append({'bug_id': bug['id'], 'job_id': job_id})
        if create_issues:
            _, slug = origin(repo)
            if not slug:
                raise FactoryError('origin GitHub requis pour --create-issues')
            issue = _create_github_issue(repo, slug, bug, sha)
            created_issues.append({'bug_id': bug['id'], **issue})

    state = 'failed' if actionable else 'passed'
    summary = (
        agent_summary
        or (f'{len(actionable)} bug(s) détecté(s) sur {sha[:8]}' if actionable else f'Aucun bug détecté sur {sha[:8]}')
    )
    report_path = qa_dir / 'report.json'
    report = {
        'id': run_id,
        'project': project,
        'rev': target_rev,
        'sha': sha,
        'state': state,
        'summary': summary,
        'checks': checks_results,
        'memory': memory_results,
        'web_health': web_report,
        'findings': all_findings,
        'actionable': actionable,
        'unconfirmed': unconfirmed,
        'bugs': recorded_bugs,
        'created_jobs': created_jobs,
        'created_issues': created_issues,
        'kanban_tickets': kanban_tickets,
        'report': str(report_path),
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    with store.connection() as db:
        db.execute(
            'INSERT INTO qa_runs(id, project, repository, rev, sha, state, summary, report_path) VALUES (?,?,?,?,?,?,?,?)',
            (run_id, project, repository(profile), target_rev, sha, state, summary, str(report_path)),
        )
    return report


def list_runs(store, project=None):
    where = ' WHERE project=?' if project else ''
    params = (project,) if project else ()
    with store.connection() as db:
        rows = db.execute(f'SELECT * FROM qa_runs{where} ORDER BY rowid DESC LIMIT 50', params).fetchall()
    return [dict(row) for row in rows]


def show_run(store, run_id):
    with store.connection() as db:
        row = db.execute('SELECT * FROM qa_runs WHERE id=?', (run_id,)).fetchone()
    if row is None:
        raise FactoryError(f'audit QA inconnu : {run_id}')
    data = dict(row)
    report_path = Path(data['report_path'])
    if report_path.is_file():
        return json.loads(report_path.read_text())
    return data
