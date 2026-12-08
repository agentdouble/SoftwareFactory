import fcntl
import json
import re
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import bug_hunt, bugs, kanban, pause, providers, usage, web_health
from .branches import DEV, development_base
from .checks import sandbox_check
from .github import origin
from .monitor import lock_held
from .process import git
from .project_memory import catalog, repository
from .proofs import observation
from .repo_digest import build_repo_digest
from .storage import Busy, FactoryError
from .time_budget import deadline_for

KEY_AUTO_QA = 'auto_qa_policy'
DEFAULT_AUTO_QA = {
    'enabled': False,
    'min_merges': 3,
    'cooldown_seconds': 14400,
    'static_only': False,
    'explore': True,
    'create_kanban': True,
    'max_parallel': 1,
    'projects': [],
}


def _project_lock_path(store, project):
    slug = re.sub(r'[^a-zA-Z0-9._-]+', '-', str(project or '').strip().lower()).strip('-') or 'project'
    return store.home / 'qa' / f'project-{slug}.lock'


def _parse_utc(value):
    text = str(value or '').strip()
    if not text:
        return None
    for fmt in ('%Y-%m-%dT%H:%M:%S.%fZ', '%Y-%m-%dT%H:%M:%SZ', '%Y-%m-%d %H:%M:%S'):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def auto_policy(
    store,
    *,
    enabled=None,
    min_merges=None,
    cooldown_seconds=None,
    static_only=None,
    explore=None,
    create_kanban=None,
    max_parallel=None,
    projects=None,
):
    with store.connection() as db:
        row = db.execute('SELECT value FROM settings WHERE key=?', (KEY_AUTO_QA,)).fetchone()
    current = dict(DEFAULT_AUTO_QA)
    if row and row['value']:
        try:
            loaded = json.loads(row['value'])
            if isinstance(loaded, dict):
                current.update({k: loaded[k] for k in DEFAULT_AUTO_QA if k in loaded})
        except ValueError:
            pass
    changed = False
    if enabled is not None:
        current['enabled'] = bool(enabled)
        changed = True
    if min_merges is not None:
        try:
            parsed = int(min_merges)
        except (TypeError, ValueError) as exc:
            raise FactoryError('min_merges doit être un entier positif.') from exc
        if parsed < 1:
            raise FactoryError('min_merges doit être >= 1.')
        current['min_merges'] = parsed
        changed = True
    if cooldown_seconds is not None:
        try:
            parsed = int(cooldown_seconds)
        except (TypeError, ValueError) as exc:
            raise FactoryError('cooldown_seconds doit être un entier >= 0.') from exc
        if parsed < 0:
            raise FactoryError('cooldown_seconds doit être >= 0.')
        current['cooldown_seconds'] = parsed
        changed = True
    if static_only is not None:
        current['static_only'] = bool(static_only)
        changed = True
    if explore is not None:
        current['explore'] = bool(explore)
        changed = True
    if create_kanban is not None:
        current['create_kanban'] = bool(create_kanban)
        changed = True
    if max_parallel is not None:
        try:
            parsed = int(max_parallel)
        except (TypeError, ValueError) as exc:
            raise FactoryError('max_parallel doit être un entier >= 1.') from exc
        if parsed < 1:
            raise FactoryError('max_parallel doit être >= 1.')
        current['max_parallel'] = parsed
        changed = True
    if projects is not None:
        if isinstance(projects, str):
            items = [p.strip() for p in projects.split(',') if p.strip()]
        elif isinstance(projects, (list, tuple, set)):
            items = [str(p).strip() for p in projects if str(p).strip()]
        else:
            raise FactoryError('projects invalide.')
        current['projects'] = list(dict.fromkeys(items))
        changed = True
    if changed:
        with store.connection() as db:
            db.execute(
                'INSERT OR REPLACE INTO settings VALUES (?,?)',
                (KEY_AUTO_QA, json.dumps(current, ensure_ascii=False, sort_keys=True)),
            )
    return current


def active_run_count(store):
    qa_root = store.home / 'qa'
    if not qa_root.is_dir():
        return 0
    return sum(1 for lock in qa_root.glob('qa-*/lock') if lock_held(lock))


def is_project_running(store, project):
    return lock_held(_project_lock_path(store, project))


def _latest_project_run(store, project, repo_id):
    with store.connection() as db:
        row = db.execute(
            'SELECT id, sha, state, created_at FROM qa_runs WHERE project=? AND repository=? ORDER BY rowid DESC LIMIT 1',
            (project, repo_id),
        ).fetchone()
    return dict(row) if row else None


def _commits_since(repo, old_sha, new_sha, fallback):
    try:
        out = git(repo, 'rev-list', '--count', f'{old_sha}..{new_sha}').strip()
        return int(out)
    except (FactoryError, ValueError, OSError):
        return fallback


def due_projects(store, *, now=None):
    cfg = auto_policy(store)
    if not cfg['enabled'] or pause.is_all_paused(store):
        return []
    available = max(0, int(cfg['max_parallel']) - active_run_count(store))
    if available <= 0:
        return []
    allowed = {p.casefold() for p in cfg.get('projects') or ()}
    current_time = now if now is not None else datetime.now(timezone.utc)
    selected = []
    for proj_name, profile in store.list_projects():
        if allowed and proj_name.casefold() not in allowed:
            continue
        repo = profile.get('repo')
        if not repo or not Path(repo).is_dir():
            continue
        if pause.is_paused(store, proj_name, repo=repo):
            continue
        if is_project_running(store, proj_name):
            continue
        branch = str(profile.get('branch') or DEV).strip() or DEV
        try:
            sha = development_base(repo, branch)
        except FactoryError:
            try:
                sha = git(repo, 'rev-parse', branch)
            except (FactoryError, OSError):
                continue
        prev = _latest_project_run(store, proj_name, repository(profile))
        if prev is not None:
            if prev.get('sha') == sha:
                continue
            prev_at = _parse_utc(prev.get('created_at'))
            if prev_at is not None and (current_time - prev_at).total_seconds() < cfg['cooldown_seconds']:
                continue
            if _commits_since(repo, prev['sha'], sha, cfg['min_merges']) < cfg['min_merges']:
                continue
        selected.append({
            'project': proj_name,
            'sha': sha,
            'branch': branch,
            'opts': {
                'static_only': bool(cfg['static_only']),
                'explore': bool(cfg['explore']),
                'create_jobs': bool(cfg['create_kanban']),
                'create_kanban': bool(cfg['create_kanban']),
            },
        })
        if len(selected) >= available:
            break
    return selected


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
        target_rev = rev
        sha = git(repo, 'rev-parse', rev)
    else:
        branch = str(profile.get('branch') or DEV).strip() or DEV
        target_rev = branch
        try:
            sha = development_base(repo, branch)
        except FactoryError:
            sha = git(repo, 'rev-parse', branch)
    run_id = 'qa-' + uuid.uuid4().hex[:12]
    qa_dir = store.home / 'qa' / run_id
    qa_dir.mkdir(parents=True, exist_ok=True)
    proj_lock_path = _project_lock_path(store, project)
    proj_lock_path.parent.mkdir(parents=True, exist_ok=True)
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

    with proj_lock_path.open('a') as proj_lock:
        try:
            fcntl.flock(proj_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Busy(f'audit QA déjà en cours pour {project}') from exc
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
                        'repo_digest': build_repo_digest(checkout),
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
            guardrail=bugs.auto_guardrail(item),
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
