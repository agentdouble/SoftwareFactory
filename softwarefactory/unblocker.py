import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import allocation, kanban, merge_queue, pause, providers, pull_inbox, sandbox_env, task_prs, usage
from .github import origin as github_origin
from .monitor import controller_present, lock_held
from .process import _failure_excerpt, failure_excerpt_text, git
from .storage import Busy, FactoryError, candidate_ready_for_verify
from .time_budget import deadline_for

KEY_ENABLED = 'unblock_enabled'
KEY_AUTO_FIX_SF = 'unblock_auto_fix_sf'
KEY_MAX_ATTEMPTS = 'unblock_max_attempts'
KEY_COOLDOWN = 'unblock_cooldown'
KEY_SF_REPO = 'unblock_sf_repo'

DEFAULT_ENABLED = False
DEFAULT_AUTO_FIX_SF = True
DEFAULT_MAX_ATTEMPTS = 2
MIN_MAX_ATTEMPTS = 1
MAX_MAX_ATTEMPTS = 5
DEFAULT_COOLDOWN_SECONDS = 120
MIN_COOLDOWN_SECONDS = 0
MAX_COOLDOWN_SECONDS = 3600

CORE_SF_TEST_MODULES = (
    'tests/test_kanban.py',
    'tests/test_sandbox_env.py',
    'tests/test_project_memory.py',
)
TEST_TIMEOUT_SECONDS = 420
VALID_CATEGORIES = frozenset({'sf_bug', 'transient', 'task_guidance', 'merge_blocked', 'needs_human'})
VALID_ACTIONS = frozenset({'fix_sf', 'resume_job', 'revise_job', 'requeue_merge', 'republish_pr', 'escalate_human'})
_GH_ACTIONS_JOB_URL = re.compile(r'https://github\.com/([\w.-]+/[\w.-]+)/actions/runs/\d+/job/(\d+)')
_GH_ACTIONS_TIMESTAMP = re.compile(
    r'^\ufeff?(?:[^\t]+\t[^\t]*\t)?\ufeff?\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s?'
)
_GH_CHECK_LOG_MAX_JOBS = 2
_GH_CHECK_LOG_TIMEOUT = 30
_GH_CHECK_FALLBACK_LIMIT = 4000
_GH_LOG_FETCH_ERROR_LIMIT = 300
_GH_IN_PROGRESS_LOG_WAIT = 120.0
_GH_IN_PROGRESS_LOG_POLL = 5.0
_GH_RUN_IN_PROGRESS_RE = re.compile(r'\bis still in progress\b', re.IGNORECASE)
_GH_ALLOW_ESCAPE_SEQUENCES_RE = re.compile(r'--allow-escape-sequences', re.IGNORECASE)
_GH_ANSI_ESCAPE = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\^_])')


def _utc_now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _parse_utc(raw):
    if not raw:
        return None
    text = str(raw).strip()
    for fmt in ('%Y-%m-%dT%H:%M:%S.%fZ', '%Y-%m-%dT%H:%M:%SZ'):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _setting(store, key, default=None):
    with store.connection() as db:
        row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return row['value'] if row else default


def _set_setting(store, key, value):
    with store.connection() as db:
        if value is None:
            db.execute('DELETE FROM settings WHERE key=?', (key,))
        else:
            db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, str(value)))


def default_sf_repo():
    candidate = Path(__file__).resolve().parents[1]
    if not candidate.is_dir():
        return None
    try:
        root = Path(git(candidate, 'rev-parse', '--show-toplevel')).resolve()
    except FactoryError:
        return None
    if (root / 'softwarefactory').is_dir():
        return root
    return None


def resolve_sf_repo(store, override=None):
    raw = override if override is not None else _setting(store, KEY_SF_REPO)
    if raw:
        path = Path(str(raw)).expanduser()
        if path.is_dir():
            try:
                return Path(git(path, 'rev-parse', '--show-toplevel')).resolve()
            except FactoryError:
                return None
        return None
    return default_sf_repo()


def policy(
    store,
    *,
    enabled=None,
    auto_fix_sf=None,
    max_attempts_per_job=None,
    cooldown_seconds=None,
    sf_repo=None,
    max_parallel=None,
):
    if enabled is not None:
        _set_setting(store, KEY_ENABLED, '1' if enabled else '0')
    if auto_fix_sf is not None:
        _set_setting(store, KEY_AUTO_FIX_SF, '1' if auto_fix_sf else '0')
    if max_attempts_per_job is not None:
        try:
            parsed = int(max_attempts_per_job)
        except (TypeError, ValueError) as exc:
            raise FactoryError('Le plafond d’interventions doit être un entier.') from exc
        if not MIN_MAX_ATTEMPTS <= parsed <= MAX_MAX_ATTEMPTS:
            raise FactoryError(f'Le plafond d’interventions doit être entre {MIN_MAX_ATTEMPTS} et {MAX_MAX_ATTEMPTS}.')
        _set_setting(store, KEY_MAX_ATTEMPTS, str(parsed))
    if cooldown_seconds is not None:
        try:
            parsed_cd = int(cooldown_seconds)
        except (TypeError, ValueError) as exc:
            raise FactoryError('Le délai entre tentatives doit être un entier.') from exc
        if not MIN_COOLDOWN_SECONDS <= parsed_cd <= MAX_COOLDOWN_SECONDS:
            raise FactoryError(
                f'Le délai entre tentatives doit être entre {MIN_COOLDOWN_SECONDS} et {MAX_COOLDOWN_SECONDS} s.'
            )
        _set_setting(store, KEY_COOLDOWN, str(parsed_cd))
    if sf_repo is not None:
        cleaned = str(sf_repo).strip()
        if not cleaned:
            _set_setting(store, KEY_SF_REPO, None)
        else:
            root = Path(git(Path(cleaned).expanduser(), 'rev-parse', '--show-toplevel')).resolve()
            _set_setting(store, KEY_SF_REPO, str(root))
    if max_parallel is not None:
        allocation.configure(store, unblockers=max_parallel)

    raw_enabled = _setting(store, KEY_ENABLED)
    raw_fix = _setting(store, KEY_AUTO_FIX_SF)
    raw_max = _setting(store, KEY_MAX_ATTEMPTS)
    raw_cd = _setting(store, KEY_COOLDOWN)
    try:
        max_attempts = max(MIN_MAX_ATTEMPTS, min(MAX_MAX_ATTEMPTS, int(raw_max))) if raw_max is not None else DEFAULT_MAX_ATTEMPTS
    except ValueError:
        max_attempts = DEFAULT_MAX_ATTEMPTS
    try:
        cooldown = max(MIN_COOLDOWN_SECONDS, min(MAX_COOLDOWN_SECONDS, int(raw_cd))) if raw_cd is not None else DEFAULT_COOLDOWN_SECONDS
    except ValueError:
        cooldown = DEFAULT_COOLDOWN_SECONDS
    resolved_repo = resolve_sf_repo(store)
    return {
        'enabled': (raw_enabled == '1') if raw_enabled is not None else DEFAULT_ENABLED,
        'auto_fix_sf': (raw_fix != '0') if raw_fix is not None else DEFAULT_AUTO_FIX_SF,
        'max_attempts_per_job': max_attempts,
        'cooldown_seconds': cooldown,
        'max_parallel': allocation.current(store)['unblockers'],
        'sf_repo': str(resolved_repo) if resolved_repo else None,
    }


def _lock_path(store):
    folder = store.home / 'unblock'
    folder.mkdir(parents=True, exist_ok=True)
    return folder / 'unblocker.lock'


def _dispatch_lock_path(store):
    folder = store.home / 'unblock'
    folder.mkdir(parents=True, exist_ok=True)
    return folder / 'dispatch.lock'


def _sf_apply_lock_path(store):
    folder = store.home / 'unblock'
    folder.mkdir(parents=True, exist_ok=True)
    return folder / 'sf-apply.lock'


def _jobs_dir(store):
    folder = store.home / 'unblock' / 'jobs'
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _job_lock_path(store, job_id):
    return _jobs_dir(store) / f'{job_id}.lock'


def _job_active_path(store, job_id):
    return _jobs_dir(store) / f'{job_id}.json'


def _active_path(store):
    folder = store.home / 'unblock'
    folder.mkdir(parents=True, exist_ok=True)
    return folder / 'active.json'


def _read_json_dict(path):
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def active_runs(store):
    runs = []
    seen_jobs = set()
    jobs_folder = store.home / 'unblock' / 'jobs'
    if jobs_folder.is_dir():
        for lock_file in sorted(jobs_folder.glob('*.lock')):
            if not lock_held(lock_file):
                continue
            job_id = lock_file.stem
            data = _read_json_dict(jobs_folder / f'{job_id}.json') or {'job_id': job_id, 'stage': 'diagnosing'}
            data.setdefault('job_id', job_id)
            runs.append(data)
            seen_jobs.add(data['job_id'])
    legacy_lock = store.home / 'unblock' / 'unblocker.lock'
    if legacy_lock.exists() and lock_held(legacy_lock):
        legacy_data = _read_json_dict(store.home / 'unblock' / 'active.json') or {'job_id': '', 'stage': 'diagnosing'}
        legacy_job = legacy_data.get('job_id') or ''
        if not legacy_job or legacy_job not in seen_jobs:
            runs.append(legacy_data)
    return runs


def active_count(store):
    return len(active_runs(store))


def is_running(store):
    return active_count(store) > 0


def is_job_running(store, job_id):
    if not job_id:
        return False
    lock_file = store.home / 'unblock' / 'jobs' / f'{job_id}.lock'
    if lock_file.exists() and lock_held(lock_file):
        return True
    legacy_lock = store.home / 'unblock' / 'unblocker.lock'
    if legacy_lock.exists() and lock_held(legacy_lock):
        legacy_data = _read_json_dict(store.home / 'unblock' / 'active.json')
        if legacy_data and legacy_data.get('job_id') == job_id:
            return True
    return False


def has_capacity(store, *, cfg=None):
    settings = cfg if cfg is not None else policy(store)
    limit = max(1, int(settings.get('max_parallel') or allocation.current(store)['unblockers']))
    return active_count(store) < limit


def active_state(store):
    runs = active_runs(store)
    return runs[0] if runs else None


def _write_active(store, payload, *, job_id=None):
    target_job = job_id or (payload.get('job_id') if isinstance(payload, dict) else None)
    path = _job_active_path(store, target_job) if target_job else _active_path(store)
    if payload is None:
        path.unlink(missing_ok=True)
    else:
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')


def active_label_for_job(store, job_id):
    runs = active_runs(store)
    state = next((item for item in runs if item.get('job_id') == job_id), None)
    if not state:
        state = next(
            (
                item
                for item in runs
                if item.get('stage') in ('fixing_sf', 'testing_sf')
                and job_id in (item.get('related_job_ids') or ())
            ),
            None,
        )
    if not state:
        return None
    stage = state.get('stage')
    if stage == 'fixing_sf':
        return 'Débloqueur · corrige SoftwareFactory'
    if stage == 'testing_sf':
        return 'Débloqueur · vérifie les tests SF'
    return 'Débloqueur · analyse le blocage'


def _normalize_detail(text):
    cleaned = str(text or '').strip()
    cleaned = re.sub(r'attempt-\d+-\d+', 'attempt-N', cleaned)
    cleaned = re.sub(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z', '<ts>', cleaned)
    cleaned = re.sub(r'\b[0-9A-Fa-f]{3,8}(?::[0-9A-Fa-f]{3,8}){2,}\b', '<req-id>', cleaned)
    cleaned = re.sub(r'/Users/[^/\s]+/[^\s]+', '<path>', cleaned)
    cleaned = re.sub(r'\b[0-9a-f]{12,40}\b', '<sha>', cleaned)
    return ' '.join(cleaned.split())[:260]


def failure_fingerprint(job_id, kind, detail):
    raw = f'{job_id}|{kind}|{_normalize_detail(detail)}'
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]


def shared_error_signature(kind, detail):
    """Job-agnostic error signature used to deduplicate concurrent unblockers on identical errors."""
    norm = _normalize_detail(detail)
    norm = re.sub(r'#\d+\b', '#N', norm)
    norm = re.sub(r'\bpr-\d+\b', 'pr-N', norm, flags=re.IGNORECASE)
    raw = f'{kind}|{norm}'
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]


def active_error_signatures(store):
    return {
        str(item.get('error_signature') or '').strip()
        for item in active_runs(store)
        if str(item.get('error_signature') or '').strip()
    }


def active_covered_jobs(store):
    covered = set()
    for item in active_runs(store):
        if item.get('job_id'):
            covered.add(item['job_id'])
        if item.get('stage') in ('fixing_sf', 'testing_sf'):
            for rel in item.get('related_job_ids') or ():
                if rel:
                    covered.add(rel)
    return covered


def _active_sibling_sf_fix(store, target_job_id, related_job_ids):
    related_set = {str(jid).strip() for jid in (related_job_ids or ()) if str(jid).strip()}
    for item in active_runs(store):
        other_job = item.get('job_id') or ''
        if not other_job or other_job == target_job_id:
            continue
        if item.get('stage') not in ('fixing_sf', 'testing_sf'):
            continue
        other_related = {str(jid).strip() for jid in (item.get('related_job_ids') or ()) if str(jid).strip()}
        if other_job in related_set or target_job_id in other_related:
            return item
    return None


def _blocked_merge_info(store, ticket):
    if str(ticket.get('status') or '') != 'merge':
        return None
    pr_numbers = kanban._ticket_pr_numbers(store, ticket)
    if not pr_numbers:
        return None
    job_id = ticket.get('job_id')
    repo = None
    if job_id:
        try:
            repo = (store.job(job_id).get('profile') or {}).get('repo')
        except FactoryError:
            repo = None
    if not repo:
        repo = ticket.get('project_path')
    if not repo or not Path(str(repo)).is_dir():
        return None
    try:
        _, slug = github_origin(Path(str(repo)).resolve())
    except (FactoryError, OSError):
        return None
    if not slug:
        return None
    entries = {row['number']: row for row in merge_queue.entries(store, slug)}
    if any(num in entries and entries[num]['state'] in ('working', 'queued') for num in pr_numbers):
        return None
    blocked = [entries[num] for num in pr_numbers if num in entries and entries[num]['state'] == 'blocked']
    if not blocked:
        return None
    return {
        'slug': slug,
        'repo': str(Path(str(repo)).resolve()),
        'blocked_rows': blocked,
        'detail': blocked[0].get('detail') or f"Fusion bloquée · PR #{blocked[0]['number']}",
    }


def _pr_error_info(store, job_data):
    if job_data.get('state') not in ('verified', 'approved', 'pr_opened'):
        return None
    job_id = job_data['id']
    jp = store.job_pr(job_id)
    if jp and jp.get('state') == 'error':
        detail = str(jp.get('error') or '').strip() or 'Erreur de publication de la PR'
        return {
            'mode': 'single',
            'branch': jp.get('branch') or '',
            'detail': detail,
            'job_pr': jp,
            'task_prs': [],
        }
    task_prs_rows = store.task_prs(job_id)
    failed_prs = [row for row in task_prs_rows if row.get('state') == 'error']
    if failed_prs:
        first = failed_prs[0]
        detail = str(first.get('error') or '').strip() or f"Erreur de publication de la PR ({first.get('task') or ''})"
        return {
            'mode': 'per_task',
            'branch': '',
            'detail': detail,
            'job_pr': jp,
            'task_prs': failed_prs,
        }
    return None


def blocked_candidates(store, tickets=None):
    candidates = []
    seen_jobs = set()
    ticket_by_job = {}
    if tickets is not None:
        for ticket in tickets:
            if not isinstance(ticket, dict):
                continue
            job_id = ticket.get('job_id')
            if job_id:
                ticket_by_job[job_id] = ticket
            if str(ticket.get('review_feedback') or '').strip():
                continue
            merge_info = _blocked_merge_info(store, ticket)
            if merge_info and job_id:
                try:
                    job_data = store.job(job_id)
                except FactoryError:
                    continue
                if not controller_present(store.home, job_id):
                    seen_jobs.add(job_id)
                    candidates.append({
                        'job_id': job_id,
                        'project': job_data['project'],
                        'kind': 'merge_blocked',
                        'detail': merge_info['detail'],
                        'fingerprint': failure_fingerprint(job_id, 'merge_blocked', merge_info['detail']),
                        'error_signature': shared_error_signature('merge_blocked', merge_info['detail']),
                        'merge_info': merge_info,
                        'ticket_id': ticket.get('id'),
                        'paused': bool(ticket.get('paused')),
                    })

    jobs_to_scan = list(ticket_by_job.keys()) if tickets is not None else [row['id'] for row in store.list()]
    for job_id in jobs_to_scan:
        if job_id in seen_jobs:
            continue
        ticket = ticket_by_job.get(job_id)
        if ticket is not None:
            if str(ticket.get('status') or '') == 'done':
                continue
            if str(ticket.get('review_feedback') or '').strip():
                continue
        try:
            job_data = store.job(job_id)
        except FactoryError:
            continue
        if controller_present(store.home, job_id):
            continue
        state = job_data['state']
        if state == 'failed':
            detail = str(job_data.get('feedback') or '').strip() or 'Demande en échec'
            candidates.append({
                'job_id': job_id,
                'project': job_data['project'],
                'kind': 'failed',
                'detail': detail,
                'fingerprint': failure_fingerprint(job_id, 'failed', detail),
                'error_signature': shared_error_signature('failed', detail),
                'merge_info': None,
                'ticket_id': ticket.get('id') if ticket else None,
                'paused': bool(ticket.get('paused')) if ticket else False,
            })
        elif state == 'running':
            detail = 'Exécution interrompue (contrôleur absent)'
            candidates.append({
                'job_id': job_id,
                'project': job_data['project'],
                'kind': 'interrupted',
                'detail': detail,
                'fingerprint': failure_fingerprint(job_id, 'interrupted', detail),
                'error_signature': shared_error_signature('interrupted', detail),
                'merge_info': None,
                'ticket_id': ticket.get('id') if ticket else None,
                'paused': bool(ticket.get('paused')) if ticket else False,
            })
        elif state in ('verified', 'approved', 'pr_opened'):
            pr_error = _pr_error_info(store, job_data)
            if pr_error is not None:
                detail = pr_error['detail']
                candidates.append({
                    'job_id': job_id,
                    'project': job_data['project'],
                    'kind': 'pr_error',
                    'detail': detail,
                    'fingerprint': failure_fingerprint(job_id, 'pr_error', detail),
                    'error_signature': shared_error_signature('pr_error', detail),
                    'merge_info': None,
                    'pr_error_info': pr_error,
                    'ticket_id': ticket.get('id') if ticket else None,
                    'paused': bool(ticket.get('paused')) if ticket else False,
                })
    return candidates


def list_runs(store, *, job_id=None, limit=50):
    where = ' WHERE job_id=?' if job_id else ''
    params = (job_id, int(limit)) if job_id else (int(limit),)
    with store.connection() as db:
        rows = db.execute(f'SELECT * FROM unblock_runs{where} ORDER BY rowid DESC LIMIT ?', params).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item['resumed_jobs'] = json.loads(item.get('resumed_jobs') or '[]')
        except ValueError:
            item['resumed_jobs'] = []
        result.append(item)
    return result


def get_run(store, run_id):
    with store.connection() as db:
        row = db.execute('SELECT * FROM unblock_runs WHERE id=?', (run_id,)).fetchone()
    if row is None:
        raise FactoryError(f'Exécution Débloqueur inconnue : {run_id}')
    item = dict(row)
    try:
        item['resumed_jobs'] = json.loads(item.get('resumed_jobs') or '[]')
    except ValueError:
        item['resumed_jobs'] = []
    report_path = Path(item.get('report_path') or '')
    if report_path.is_file():
        try:
            item['report'] = json.loads(report_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            pass
    return item


def _record_run(
    store,
    run_id,
    job_id,
    project,
    fingerprint,
    *,
    kind='',
    category='',
    action='',
    state,
    summary='',
    sf_commit='',
    sf_branch='',
    resumed_jobs=(),
    error='',
    report_path='',
):
    with store.connection() as db:
        db.execute(
            """INSERT OR REPLACE INTO unblock_runs(
                   id, job_id, project, kind, fingerprint, category, action, state,
                   summary, sf_commit, sf_branch, resumed_jobs, error, report_path
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                run_id,
                job_id,
                project,
                kind,
                fingerprint,
                category,
                action,
                state,
                summary,
                sf_commit,
                sf_branch,
                json.dumps(list(resumed_jobs), ensure_ascii=False),
                error,
                str(report_path),
            ),
        )


def _candidate_phase(candidate):
    kind = candidate.get('kind')
    if kind == 'merge_blocked':
        return 'merge'
    if kind == 'pr_error':
        return 'pr_publish'
    return 'build'


def _run_phase(row):
    kind = str(row.get('kind') or '').strip()
    if kind == 'merge_blocked':
        return 'merge'
    if kind == 'pr_error':
        return 'pr_publish'
    if kind:
        return 'build'
    if row.get('action') == 'republish_pr' or row.get('state') == 'republished_pr':
        return 'pr_publish'
    if (
        row.get('category') == 'merge_blocked'
        or row.get('action') == 'requeue_merge'
        or row.get('state') == 'requeued_merge'
    ):
        return 'merge'
    report_path = Path(str(row.get('report_path') or ''))
    if report_path.is_file():
        try:
            report = json.loads(report_path.read_text(encoding='utf-8'))
            if isinstance(report, dict):
                if report.get('kind') == 'pr_error':
                    return 'pr_publish'
                if report.get('kind') == 'merge_blocked' or report.get('merge_info'):
                    return 'merge'
        except (OSError, ValueError):
            pass
    return 'build'


def _read_run_report(row):
    report_path = Path(str(row.get('report_path') or ''))
    if not report_path.is_file():
        return None
    try:
        data = json.loads(report_path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _escalation_superseded_by_provider_change(store, job_id, row, current_roles_sig=None):
    if row.get('state') != 'escalated':
        return False
    sig = current_roles_sig if current_roles_sig is not None else providers.roles_signature(store)
    report = _read_run_report(row)
    if report is not None and report.get('roles_signature'):
        return report['roles_signature'] != sig
    updated_at = _parse_utc(providers.roles_updated_at(store))
    run_at = _parse_utc(row.get('created_at'))
    if updated_at is not None and run_at is not None and updated_at > run_at:
        return True
    try:
        job_data = store.job(job_id)
    except FactoryError:
        return False
    job_profile = job_data.get('profile') or {}
    job_roles = job_profile.get('roles')
    if not isinstance(job_roles, dict) or not job_roles:
        return False
    live_roles = providers.role_preferences(store)
    for role_name, live_cfg in live_roles.items():
        snap = job_roles.get(role_name)
        if isinstance(snap, dict) and snap.get('provider') and snap.get('provider') != live_cfg.get('provider'):
            return True
    return False


def latest_terminal_notice(store, job_id, fingerprint):
    if not job_id or not fingerprint:
        return None
    current_roles_sig = providers.roles_signature(store)
    for row in list_runs(store, job_id=job_id, limit=20):
        if row.get('fingerprint') != fingerprint:
            continue
        state = row.get('state')
        if state == 'escalated' and _escalation_superseded_by_provider_change(
            store, job_id, row, current_roles_sig
        ):
            return None
        if state in ('escalated', 'fix_failed', 'fix_branch_only'):
            notice = str(row.get('error') or '').strip()
            if notice:
                return notice if notice.startswith('Débloqueur') else f'Débloqueur · {notice}'
            summary = str(row.get('summary') or '').strip()
            if summary:
                return f'Débloqueur · {summary}'
        return None
    return None


latest_escalation_notice = latest_terminal_notice


def _cap_limit_reason(store, job_id, fp, detail, *, settings, phase_history, current_roles_sig):
    same_fp = [row for row in phase_history if row.get('fingerprint') == fp]

    def _is_internal_crash(row):
        return row.get('state') == 'failed' and not row.get('category') and not row.get('action')

    def _is_superseded_escalation(row):
        return _escalation_superseded_by_provider_change(store, job_id, row, current_roles_sig)

    same_fp_crashes = [row for row in same_fp if _is_internal_crash(row)]
    same_fp_fixed_sf = [row for row in same_fp if row.get('state') == 'fixed_sf']
    same_fp_effective = [
        row
        for row in same_fp
        if not _is_internal_crash(row)
        and row.get('state') != 'fixed_sf'
        and not _is_superseded_escalation(row)
    ]
    non_sf_fix = [
        row
        for row in phase_history
        if row.get('state') != 'fixed_sf'
        and not _is_internal_crash(row)
        and not _is_superseded_escalation(row)
    ]
    max_attempts = settings['max_attempts_per_job']
    phase_limit = max_attempts + 2
    total_limit = phase_limit * 3
    short_detail = kanban._clean_text(detail, limit=180)
    suffix = f' — {short_detail}' if short_detail else ''

    if len(same_fp_effective) >= max_attempts:
        return f"Débloqueur · même blocage non résolu ({len(same_fp_effective)}/{max_attempts}){suffix}"
    if len(same_fp_fixed_sf) >= phase_limit:
        return f"Débloqueur · plafond de correctifs SF atteint ({len(same_fp_fixed_sf)}/{phase_limit}){suffix}"
    if len(same_fp_crashes) >= phase_limit:
        return f"Débloqueur · erreurs internes répétées ({len(same_fp_crashes)}/{phase_limit}){suffix}"
    if len(non_sf_fix) >= phase_limit:
        return f"Débloqueur · plafond d’interventions atteint ({len(non_sf_fix)}/{phase_limit}){suffix}"
    if len(phase_history) >= total_limit:
        return f"Débloqueur · plafond global atteint ({len(phase_history)}/{total_limit}){suffix}"
    return None


def card_notice(store, job_id, kind, detail, *, cfg=None):
    if not job_id:
        return None
    fp = failure_fingerprint(job_id, kind, detail)
    notice = latest_terminal_notice(store, job_id, fp)
    if notice:
        return notice
    settings = cfg if cfg is not None else policy(store)
    if not settings['enabled']:
        return None
    history = list_runs(store, job_id=job_id, limit=50)
    if not history:
        return None
    phase = _candidate_phase({'kind': kind})
    phase_history = [row for row in history if _run_phase(row) == phase]
    if not phase_history:
        return None
    current_roles_sig = providers.roles_signature(store)
    return _cap_limit_reason(
        store,
        job_id,
        fp,
        detail,
        settings=settings,
        phase_history=phase_history,
        current_roles_sig=current_roles_sig,
    )


def should_auto_unblock(store, candidate, *, cfg=None, now=None):
    settings = cfg if cfg is not None else policy(store)
    if not settings['enabled']:
        return False
    job_id = candidate['job_id']
    if candidate.get('paused') or pause.is_paused(store, candidate.get('project'), job_id=job_id):
        return False
    if is_job_running(store, job_id):
        return False
    if not has_capacity(store, cfg=settings):
        return False
    fp = candidate['fingerprint']
    history = list_runs(store, job_id=job_id, limit=50)
    if not history:
        return True
    phase = _candidate_phase(candidate)
    phase_history = [row for row in history if _run_phase(row) == phase]
    if not phase_history:
        return True
    current_roles_sig = providers.roles_signature(store)
    latest_row = phase_history[0]
    latest_superseded = _escalation_superseded_by_provider_change(store, job_id, latest_row, current_roles_sig)
    current_now = now or datetime.now(timezone.utc)
    last_time = _parse_utc(latest_row.get('created_at'))
    if not latest_superseded and last_time is not None and settings['cooldown_seconds'] > 0:
        if (current_now - last_time).total_seconds() < settings['cooldown_seconds']:
            return False
    same_fp = [row for row in phase_history if row.get('fingerprint') == fp]
    if any(
        row.get('state') == 'escalated'
        and not _escalation_superseded_by_provider_change(store, job_id, row, current_roles_sig)
        for row in same_fp
    ):
        return False
    if _cap_limit_reason(
        store,
        job_id,
        fp,
        candidate.get('detail', ''),
        settings=settings,
        phase_history=phase_history,
        current_roles_sig=current_roles_sig,
    ):
        return False
    return True


def find_next_blocked_batch(store, tickets=None, *, limit=None, now=None):
    cfg = policy(store)
    if not cfg['enabled'] or pause.is_all_paused(store):
        return []
    available = max(0, int(cfg.get('max_parallel') or 1) - active_count(store))
    if limit is not None:
        available = min(available, max(0, int(limit)))
    if available <= 0:
        return []
    selected = []
    seen = active_covered_jobs(store)
    seen_sigs = active_error_signatures(store)
    for candidate in blocked_candidates(store, tickets):
        jid = candidate['job_id']
        sig = candidate.get('error_signature') or ''
        if jid in seen or (sig and sig in seen_sigs):
            continue
        if should_auto_unblock(store, candidate, cfg=cfg, now=now):
            selected.append(candidate)
            seen.add(jid)
            if sig:
                seen_sigs.add(sig)
            if len(selected) >= available:
                break
    return selected


def find_next_blocked(store, tickets=None, *, now=None):
    batch = find_next_blocked_batch(store, tickets, limit=1, now=now)
    return batch[0] if batch else None


def _tail_text(path, limit=3500):
    p = Path(path)
    if not p.is_file():
        return ''
    try:
        with p.open('rb') as stream:
            size = stream.seek(0, 2)
            stream.seek(max(0, size - limit * 2))
            raw = stream.read().decode('utf-8', errors='replace')
    except OSError:
        return ''
    return raw[-limit:]


def _clip_text(text, limit):
    if limit <= 0:
        return ''
    if len(text) <= limit:
        return text
    if limit == 1:
        return text[:1]
    return text[:limit - 1].rstrip() + '…'


def _extract_github_action_jobs(merge_info, detail, *, limit=_GH_CHECK_LOG_MAX_JOBS):
    sources = []
    if isinstance(merge_info, dict):
        for row in merge_info.get('blocked_rows') or []:
            if isinstance(row, dict) and row.get('detail'):
                sources.append(str(row['detail']))
        if merge_info.get('detail'):
            sources.append(str(merge_info['detail']))
    if detail:
        sources.append(str(detail))

    jobs = []
    seen = set()
    for text in sources:
        for match in _GH_ACTIONS_JOB_URL.finditer(text):
            pair = (match.group(1), match.group(2))
            if pair in seen:
                continue
            seen.add(pair)
            jobs.append(pair)
            if len(jobs) >= limit:
                return jobs
    return jobs


def _strip_github_log_timestamps(raw_log):
    cleaned_lines = []
    for line in raw_log.splitlines():
        no_ansi = _GH_ANSI_ESCAPE.sub('', line).lstrip('\ufeff')
        cleaned_lines.append(_GH_ACTIONS_TIMESTAMP.sub('', no_ansi).lstrip('\ufeff'))
    return '\n'.join(cleaned_lines)


def _needs_allow_escape_sequences(args, stdout, stderr, returncode):
    if not args or args[0] != 'api' or '--allow-escape-sequences' in args:
        return False
    if returncode in (0, None):
        return False
    return bool(_GH_ALLOW_ESCAPE_SEQUENCES_RE.search(f'{stderr or ""}\n{stdout or ""}'))


def _exec_gh(args, *, cwd, env, timeout):
    try:
        proc = subprocess.run(
            ['gh', *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc), None
    return proc.stdout or '', proc.stderr or '', proc.returncode


def _run_gh(args, *, cwd=None, timeout=_GH_CHECK_LOG_TIMEOUT):
    arg_list = list(args)
    env = dict(os.environ, GH_PROMPT_DISABLED='1')
    stdout, stderr, returncode = _exec_gh(arg_list, cwd=cwd, env=env, timeout=timeout)
    if _needs_allow_escape_sequences(arg_list, stdout, stderr, returncode):
        return _exec_gh([*arg_list, '--allow-escape-sequences'], cwd=cwd, env=env, timeout=timeout)
    return stdout, stderr, returncode


def _gh_api_get(endpoint, *, cwd=None, timeout=_GH_CHECK_LOG_TIMEOUT):
    stdout, _stderr, returncode = _run_gh(['api', endpoint], cwd=cwd, timeout=timeout)
    if returncode != 0 or stdout is None:
        return None
    return stdout


def _format_github_log_error(raw_error, *, limit=_GH_LOG_FETCH_ERROR_LIMIT):
    cleaned = ' '.join(str(raw_error or '').split())
    if not cleaned:
        return ''
    return f'Log fetch error: {_clip_text(cleaned, limit)}'


def _is_run_in_progress_error(text):
    return bool(text and _GH_RUN_IN_PROGRESS_RE.search(str(text)))


def _try_github_log_cmd(args, *, cwd=None):
    stdout, stderr, returncode = _run_gh(args, cwd=cwd)
    if returncode == 0 and stdout and stdout.strip():
        cleaned = _strip_github_log_timestamps(stdout)
        excerpt = failure_excerpt_text(cleaned, tail_limit=1500, max_excerpt=2500)
        if excerpt:
            return excerpt, '', '', returncode
        return '', '', '', returncode
    if returncode is None:
        return '', '', (stderr or '').strip(), None
    if returncode != 0:
        err_text = (stderr or '').strip() or (stdout or '').strip()
        return '', err_text, '', returncode
    return '', '', '', returncode


def _fetch_github_job_log(slug, job_id, *, cwd=None):
    log_failed_cmd = ['run', 'view', '--repo', slug, '--job', job_id, '--log-failed']
    log_full_cmd = ['run', 'view', '--repo', slug, '--job', job_id, '--log']
    api_logs_cmd = ['api', f'repos/{slug}/actions/jobs/{job_id}/logs']

    run_view_error = ''
    api_errors = []
    seen_errors = set()
    first_proc_error = ''

    def _record_view_error(err_text):
        nonlocal run_view_error
        cleaned = ' '.join(str(err_text or '').split())
        if cleaned and not run_view_error:
            run_view_error = cleaned
            seen_errors.add(cleaned)

    def _record_api_error(err_text):
        cleaned = ' '.join(str(err_text or '').split())
        if cleaned and cleaned not in seen_errors:
            seen_errors.add(cleaned)
            api_errors.append(cleaned)

    def _record_proc_error(err_text):
        nonlocal first_proc_error
        cleaned = str(err_text or '').strip()
        if cleaned and not first_proc_error:
            first_proc_error = cleaned

    def _combined_api_error():
        parts = [run_view_error] if run_view_error else []
        parts.extend(api_errors)
        return ' | '.join(parts)

    def _run_completed_fallbacks():
        for cmd, is_api in ((log_full_cmd, False), (api_logs_cmd, True)):
            ex, a_err, p_err, ret = _try_github_log_cmd(cmd, cwd=cwd)
            if ex:
                return ex
            if ret is None:
                _record_proc_error(p_err)
            elif ret != 0:
                if is_api:
                    _record_api_error(a_err)
                else:
                    _record_view_error(a_err)
        return ''

    excerpt, api_err, proc_err, rc = _try_github_log_cmd(log_failed_cmd, cwd=cwd)
    if excerpt:
        return excerpt, '', ''
    if rc is None:
        _record_proc_error(proc_err)
    elif rc != 0:
        _record_view_error(api_err)

    if not _is_run_in_progress_error(api_err):
        fallback_excerpt = _run_completed_fallbacks()
        if fallback_excerpt:
            return fallback_excerpt, '', ''
        return '', _combined_api_error(), first_proc_error

    # Parent workflow run is still in progress: skip the redundant --log call and
    # try the per-job logs endpoint immediately, then poll until completion or timeout.
    excerpt, api_err, proc_err, rc = _try_github_log_cmd(api_logs_cmd, cwd=cwd)
    if excerpt:
        return excerpt, '', ''
    if rc is None:
        _record_proc_error(proc_err)
        return '', _combined_api_error(), first_proc_error
    if rc != 0:
        _record_api_error(api_err)

    wait_seconds = max(0.0, float(_GH_IN_PROGRESS_LOG_WAIT))
    poll_seconds = max(0.0, float(_GH_IN_PROGRESS_LOG_POLL))
    if wait_seconds > 0:
        deadline = time.monotonic() + wait_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sleep_for = min(poll_seconds, remaining)
            if sleep_for > 0:
                time.sleep(sleep_for)
            excerpt, api_err, proc_err, rc = _try_github_log_cmd(log_failed_cmd, cwd=cwd)
            if excerpt:
                return excerpt, '', ''
            if rc is None:
                _record_proc_error(proc_err)
                break
            if rc != 0:
                _record_view_error(api_err)
            if _is_run_in_progress_error(api_err):
                excerpt, api_err, proc_err, rc = _try_github_log_cmd(api_logs_cmd, cwd=cwd)
                if excerpt:
                    return excerpt, '', ''
                if rc is None:
                    _record_proc_error(proc_err)
                    break
                if rc != 0:
                    _record_api_error(api_err)
                continue
            fallback_excerpt = _run_completed_fallbacks()
            if fallback_excerpt:
                return fallback_excerpt, '', ''
            break

    return '', _combined_api_error(), first_proc_error


def _format_github_job_summary(job_raw):
    if not job_raw or not job_raw.strip():
        return ''
    try:
        payload = json.loads(job_raw)
    except ValueError:
        return ''
    if not isinstance(payload, dict):
        return ''
    job_name = str(payload.get('name') or '').strip()
    job_conclusion = str(payload.get('conclusion') or '').strip()
    job_status = str(payload.get('status') or '').strip()
    job_state = job_conclusion or job_status

    step_lines = []
    raw_steps = payload.get('steps')
    if isinstance(raw_steps, list):
        for step in raw_steps:
            if not isinstance(step, dict):
                continue
            step_name = str(step.get('name') or '').strip()
            step_conclusion = str(step.get('conclusion') or '').strip()
            step_status = str(step.get('status') or '').strip()
            conclusion_norm = step_conclusion.lower()
            status_norm = step_status.lower()
            is_failing_conclusion = conclusion_norm not in ('success', 'skipped', 'neutral', '')
            is_incomplete_status = bool(status_norm) and status_norm != 'completed'
            if not (is_failing_conclusion or is_incomplete_status):
                continue
            outcome = step_conclusion or step_status
            number = step.get('number')
            num_prefix = f'#{number} ' if number is not None and str(number).strip() != '' else ''
            label = step_name or 'unnamed step'
            if outcome:
                step_lines.append(f'- {num_prefix}{label} ({outcome})')
            else:
                step_lines.append(f'- {num_prefix}{label}')

    lines = []
    if job_name:
        lines.append(f'Job: {job_name} ({job_state})' if job_state else f'Job: {job_name}')
    if step_lines:
        lines.append('Steps:')
        lines.extend(step_lines)
    return '\n'.join(lines)


def _fetch_github_check_run_fallback(slug, job_id, *, cwd=None, max_chars=_GH_CHECK_FALLBACK_LIMIT):
    header_parts = []
    text_part = ''
    run_raw = _gh_api_get(f'repos/{slug}/check-runs/{job_id}', cwd=cwd)
    if run_raw and run_raw.strip():
        try:
            payload = json.loads(run_raw)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            output = payload.get('output')
            if isinstance(output, dict):
                title = str(output.get('title') or '').strip()
                summary = str(output.get('summary') or '').strip()
                text_part = str(output.get('text') or '').strip()
                if title:
                    header_parts.append(title)
                if summary and summary != title:
                    header_parts.append(summary)

    annotation_lines = []
    ann_raw = _gh_api_get(f'repos/{slug}/check-runs/{job_id}/annotations', cwd=cwd)
    if ann_raw and ann_raw.strip():
        try:
            ann_payload = json.loads(ann_raw)
        except ValueError:
            ann_payload = None
        if isinstance(ann_payload, list):
            for item in ann_payload:
                if not isinstance(item, dict):
                    continue
                path = str(item.get('path') or '').strip()
                line = item.get('start_line') or item.get('line') or item.get('end_line') or ''
                level = str(item.get('annotation_level') or '').strip()
                title = str(item.get('title') or '').strip()
                message = str(item.get('message') or '').strip()
                loc = f'{path}:{line}' if (path and line) else path
                prefix = f'[{level}] {loc}' if (level and loc) else (loc or (f'[{level}]' if level else ''))
                body = f'{title}: {message}' if (title and message and title not in message) else (message or title)
                entry = f'{prefix}: {body}' if (prefix and body) else (prefix or body)
                if entry:
                    annotation_lines.append(entry)

    job_block = _format_github_job_summary(_gh_api_get(f'repos/{slug}/actions/jobs/{job_id}', cwd=cwd))

    sections = []
    if header_parts:
        sections.append('\n'.join(header_parts))
    if job_block:
        sections.append(job_block)
    if text_part:
        sections.append(text_part)
    if annotation_lines:
        sections.append('Annotations:\n' + '\n'.join(annotation_lines))
    combined = '\n\n'.join(sections).strip()
    if len(combined) <= max_chars:
        return combined

    bounded_sections = []
    remaining = max_chars
    header_block = _clip_text('\n'.join(header_parts), min(800, remaining)) if header_parts else ''
    if header_block:
        bounded_sections.append(header_block)
        remaining = max(0, remaining - len(header_block) - 2)
    bounded_job_block = ''
    if job_block and remaining > 0:
        job_limit = min(800, remaining) if (text_part or annotation_lines) else remaining
        bounded_job_block = _clip_text(job_block, job_limit)
        if bounded_job_block:
            bounded_sections.append(bounded_job_block)
            remaining = max(0, remaining - len(bounded_job_block) - 2)
    ann_block = ''
    if annotation_lines and remaining > 0:
        ann_limit = min(1500, remaining) if text_part else remaining
        ann_block = _clip_text('Annotations:\n' + '\n'.join(annotation_lines), ann_limit)
        if ann_block:
            remaining = max(0, remaining - len(ann_block) - 2)
    if text_part and remaining > 0:
        if len(text_part) <= remaining:
            text_block = text_part
        else:
            tail_budget = min(1000, remaining // 2)
            excerpt_budget = max(0, remaining - tail_budget)
            text_block = failure_excerpt_text(text_part, tail_limit=tail_budget, max_excerpt=excerpt_budget)
            text_block = _clip_text(text_block, remaining)
        if text_block:
            bounded_sections.append(text_block)
    if ann_block:
        bounded_sections.append(ann_block)
    return _clip_text('\n\n'.join(bounded_sections).strip(), max_chars)


def _collect_github_check_logs(merge_info, detail):
    jobs = _extract_github_action_jobs(merge_info, detail)
    if not jobs:
        return {}
    repo_dir = None
    if isinstance(merge_info, dict) and merge_info.get('repo'):
        candidate_repo = Path(str(merge_info['repo']))
        if candidate_repo.is_dir():
            repo_dir = str(candidate_repo)

    collected = {}
    for slug, job_id in jobs:
        try:
            excerpt, first_api_error, first_proc_error = _fetch_github_job_log(slug, job_id, cwd=repo_dir)
            if excerpt:
                collected[f'github-check:{job_id}'] = excerpt
                continue
            error_line = _format_github_log_error(first_api_error or first_proc_error)
            fb_budget = _GH_CHECK_FALLBACK_LIMIT
            if error_line:
                fb_budget = max(0, _GH_CHECK_FALLBACK_LIMIT - len(error_line) - 2)
            fallback = _fetch_github_check_run_fallback(slug, job_id, cwd=repo_dir, max_chars=fb_budget)
            if fallback:
                if error_line:
                    collected[f'github-check:{job_id}'] = _clip_text(
                        f'{fallback}\n\n{error_line}',
                        _GH_CHECK_FALLBACK_LIMIT,
                    )
                else:
                    collected[f'github-check:{job_id}'] = fallback
            elif first_api_error and error_line:
                collected[f'github-check:{job_id}'] = _clip_text(error_line, _GH_CHECK_FALLBACK_LIMIT)
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
    return collected


def _collect_diagnostics(store, candidate, all_candidates, sf_repo):
    job_id = candidate['job_id']
    job_data = store.job(job_id)
    events = store.events(job_id)
    recent_events = []
    failed_proof_logs = []
    for ev in events[-30:]:
        detail = ev['detail']
        if ev['kind'] == 'proof':
            try:
                row = json.loads(detail)
                if row.get('state') != 'passed' and row.get('log'):
                    failed_proof_logs.append((row.get('id') or 'proof', row.get('stage') or '', row['log']))
                summary = {
                    'id': row.get('id'),
                    'stage': row.get('stage'),
                    'state': row.get('state'),
                    'expected': row.get('expected'),
                    'observed': row.get('observed'),
                    'detail': str(row.get('detail') or '')[:600],
                }
                recent_events.append({'seq': ev['seq'], 'kind': 'proof', 'detail': summary})
                continue
            except ValueError:
                pass
        recent_events.append({'seq': ev['seq'], 'kind': ev['kind'], 'detail': str(detail)[:700]})

    logs = {}
    for proof_id, stage, log_path in failed_proof_logs[-3:]:
        content = _tail_text(log_path, limit=2500)
        if content:
            logs[f'proof:{stage}:{proof_id}'] = content

    run_root = store.home / 'runs' / job_id
    if run_root.is_dir():
        agent_logs = sorted(run_root.glob('attempt-*/*/agent.log'), key=lambda p: p.stat().st_mtime, reverse=True)
        for path in agent_logs[:2]:
            label = f'agent:{path.parent.parent.name}/{path.parent.name}'
            content = _tail_text(path, limit=2500)
            if content:
                logs[label] = content
        seen_check_paths = set()
        check_candidates = []
        for pattern in ('attempt-*/check-*.log', 'attempt-*/checks/*.log'):
            for path in run_root.glob(pattern):
                try:
                    resolved = path.resolve()
                    if resolved in seen_check_paths or not path.is_file():
                        continue
                    mtime = path.stat().st_mtime
                except OSError:
                    continue
                seen_check_paths.add(resolved)
                check_candidates.append((mtime, path))
        check_candidates.sort(key=lambda item: (item[0], item[1].as_posix()), reverse=True)
        for _mtime, path in check_candidates[:2]:
            label = f'check:{path.relative_to(run_root).as_posix()}'
            content = _failure_excerpt(path, tail_limit=1200, max_excerpt=2400)
            if content:
                logs[label] = content

    merge_info = candidate.get('merge_info')
    if merge_info:
        slug = merge_info.get('slug')
        blocked_nums = [row['number'] for row in (merge_info.get('blocked_rows') or []) if row.get('number') is not None]
        if slug and blocked_nums:
            merge_root = merge_queue.directory(store, slug)
            for num in blocked_nums[:3]:
                pr_dir = merge_root / f'pr-{num}'
                if pr_dir.is_dir():
                    for pattern, prefix, limit_bytes in (
                        ('*/message.txt', f'merge-msg:pr-{num}', 2000),
                        ('*/check-*.log', f'merge-check:pr-{num}', 2000),
                        ('*/agent.log', f'merge-agent:pr-{num}', 2000),
                    ):
                        files = sorted(pr_dir.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
                        for path in files[:1]:
                            content = _tail_text(path, limit=limit_bytes)
                            if content:
                                logs[f'{prefix}/{path.parent.name}/{path.name}'] = content
        if run_root.is_dir():
            merge_proof_logs = sorted(
                run_root.glob('pr-*/proofs/merge*/*/output.log'),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for path in merge_proof_logs[:3]:
                content = _tail_text(path, limit=2500)
                if content:
                    logs[f'merge-proof:{path.parent.name}'] = content
        for row in (merge_info.get('blocked_rows') or [])[:2]:
            match = re.search(r'Journal:\s*(\S+)', str(row.get('detail') or ''))
            if match:
                content = _tail_text(match.group(1), limit=2500)
                if content:
                    logs[f"merge-journal:pr-{row['number']}"] = content

    if merge_info or _GH_ACTIONS_JOB_URL.search(str(candidate.get('detail') or '')):
        for key, content in _collect_github_check_logs(merge_info, candidate.get('detail')).items():
            logs[key] = content

    sf_context = None
    if sf_repo is not None and Path(sf_repo).is_dir():
        try:
            branch = git(sf_repo, 'rev-parse', '--abbrev-ref', 'HEAD')
        except FactoryError:
            branch = ''
        try:
            recent_commits = git(sf_repo, 'log', '-n', '8', '--oneline')
        except FactoryError:
            recent_commits = ''
        try:
            sf_files = sorted(
                str(p.relative_to(sf_repo))
                for p in (Path(sf_repo) / 'softwarefactory').rglob('*.py')
                if '__pycache__' not in p.parts
            )
        except OSError:
            sf_files = []
        sf_context = {
            'repo': str(sf_repo),
            'branch': branch,
            'recent_commits': recent_commits,
            'source_files': sf_files[:80],
        }

    other_blocked = [
        {
            'job_id': other['job_id'],
            'project': other['project'],
            'kind': other['kind'],
            'detail': other['detail'][:300],
        }
        for other in all_candidates
        if other['job_id'] != job_id
    ][:15]

    plan = job_data.get('plan') if isinstance(job_data.get('plan'), dict) else {}
    plan_summary = {
        'tasks': [
            {'id': t.get('id'), 'depends_on': t.get('depends_on') or []}
            for t in (plan.get('tasks') or [])
            if isinstance(t, dict)
        ],
        'proofs': [
            {'id': p.get('id'), 'owner': p.get('owner'), 'criterion': p.get('criterion')}
            for p in (plan.get('proofs') or [])
            if isinstance(p, dict)
        ],
    } if plan else None

    prior_unblock_runs = [
        {
            'created_at': row.get('created_at', ''),
            'kind': row.get('kind', ''),
            'state': row.get('state', ''),
            'category': row.get('category', ''),
            'action': row.get('action', ''),
            'summary': str(row.get('summary') or '')[:180],
        }
        for row in list_runs(store, job_id=job_id, limit=8)
    ]

    include_pr_info = bool(merge_info or candidate.get('kind') == 'pr_error')
    return {
        'target': {
            'job_id': job_id,
            'project': job_data['project'],
            'repo': (job_data.get('profile') or {}).get('repo'),
            'state': job_data['state'],
            'attempt': job_data['attempt'],
            'configured_attempts': (job_data.get('profile') or {}).get('attempts'),
            'base': job_data['base'],
            'candidate': job_data.get('candidate'),
            'kind': candidate['kind'],
            'feedback': job_data.get('feedback') or candidate['detail'],
            'request': str(job_data.get('request') or '')[:1500],
            'merge_info': merge_info,
            'pr_error_info': candidate.get('pr_error_info'),
            'job_pr': store.job_pr(job_id) if include_pr_info else None,
            'task_prs': store.task_prs(job_id) if include_pr_info else None,
            'plan_summary': plan_summary if merge_info else None,
            'job_snapshot_roles': (job_data.get('profile') or {}).get('roles'),
            'current_role_settings': providers.role_preferences(store),
        },
        'prior_unblock_runs': prior_unblock_runs,
        'recent_events': recent_events,
        'logs': logs,
        'other_blocked_jobs': other_blocked,
        'softwarefactory_repo': sf_context,
    }


def _validate_diagnosis(raw):
    if not isinstance(raw, dict):
        raise FactoryError('réponse unblocker invalide')
    category = raw.get('category')
    action = raw.get('action')
    if category not in VALID_CATEGORIES or action not in VALID_ACTIONS:
        raise FactoryError('catégorie ou action unblocker invalide')
    summary = str(raw.get('summary') or '').strip()
    if not summary:
        raise FactoryError('résumé unblocker manquant')
    sf_test_modules = raw.get('sf_test_modules') or []
    related_job_ids = raw.get('related_job_ids') or []
    if not isinstance(sf_test_modules, list) or not isinstance(related_job_ids, list):
        raise FactoryError('listes unblocker invalides')
    return {
        'category': category,
        'action': action,
        'summary': summary,
        'sf_fix_instructions': str(raw.get('sf_fix_instructions') or '').strip(),
        'sf_test_modules': [str(m).strip() for m in sf_test_modules if isinstance(m, str) and str(m).strip()],
        'resume_feedback': str(raw.get('resume_feedback') or '').strip(),
        'human_message': str(raw.get('human_message') or '').strip(),
        'related_job_ids': [str(j).strip() for j in related_job_ids if isinstance(j, str) and str(j).strip()],
    }


def _validate_sf_fix(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get('fixed'), bool):
        raise FactoryError('réponse unblocker-fixer invalide')
    modules = raw.get('test_modules') or []
    if not isinstance(modules, list):
        raise FactoryError('liste test_modules invalide')
    return {
        'fixed': raw['fixed'],
        'summary': str(raw.get('summary') or '').strip(),
        'test_modules': [str(m).strip() for m in modules if isinstance(m, str) and str(m).strip()],
        'commit_message': str(raw.get('commit_message') or '').strip(),
    }


def _invoke_role(factory, profile, role, prompt, cwd, output, deadline, lock_fd, *, job_id='', project=''):
    effort_override = None
    if role == 'unblocker-fixer':
        base_cfg = providers.for_role(profile, role)
        current = providers.effective_effort(base_cfg['provider'], base_cfg['model'], base_cfg['effort'])
        escalated = providers.escalate_effort(base_cfg['provider'], base_cfg['effort'], model=base_cfg['model'])
        if escalated != current:
            effort_override = escalated
    cfg = providers.for_role(profile, role, effort_override=effort_override)
    agent = factory.agent if factory.agent is not None else providers.adapter(profile, role, effort_override=effort_override)
    status = 'done'
    try:
        if role == 'unblocker-fixer' and type(agent) in providers.ADAPTERS.values():
            with sandbox_env.worker_cache_env() as extra_env:
                return agent.invoke(role, prompt, cwd, output, deadline, lock_fd, cfg['model'], extra_env=extra_env)
        return agent.invoke(role, prompt, cwd, output, deadline, lock_fd, cfg['model'])
    except Exception:
        status = 'error'
        raise
    finally:
        usage.record_from_log(
            factory.store,
            Path(output) / 'agent.log',
            scope='unblock',
            job_id=job_id,
            project=project,
            role=role,
            provider=cfg['provider'],
            model=cfg['model'] or '',
            effort=cfg['effort'],
            status=status,
        )


def _safe_test_targets(worktree, requested_modules):
    root = Path(worktree).resolve()
    targets = []
    seen = set()

    def add_path(raw):
        cleaned = str(raw or '').strip().lstrip('./')
        if not cleaned or '..' in cleaned.split('/'):
            return
        if not cleaned.endswith('.py') and '.' in cleaned:
            cleaned = cleaned.replace('.', '/') + '.py'
        candidate = (root / cleaned).resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            return
        rel = str(candidate.relative_to(root))
        if rel.startswith('tests/') and rel.endswith('.py') and rel not in seen:
            seen.add(rel)
            targets.append(rel)

    for item in requested_modules:
        add_path(item)
    for core in CORE_SF_TEST_MODULES:
        add_path(core)
    return targets


def _decode_subprocess_output(raw):
    if raw is None:
        return ''
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode('utf-8', errors='replace')
    return str(raw)


def _run_sf_tests(worktree, requested_modules, log_path):
    targets = _safe_test_targets(worktree, requested_modules)
    if targets:
        cmd = [sys.executable, '-m', 'unittest', *targets]
    else:
        cmd = [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests']
    env = dict(os.environ)
    worktree_root = str(Path(worktree).resolve())
    tests_dir = str(Path(worktree).resolve() / 'tests')
    existing_pp = env.get('PYTHONPATH', '')
    parts = [worktree_root, tests_dir]
    if existing_pp:
        parts.append(existing_pp)
    env['PYTHONPATH'] = os.pathsep.join(parts)
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(worktree),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=TEST_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        stdout_text = _decode_subprocess_output(exc.stdout)
        stderr_text = _decode_subprocess_output(exc.stderr)
        output = stdout_text + '\n' + stderr_text + '\nTimeout des tests SoftwareFactory.'
        Path(log_path).write_text(output, encoding='utf-8')
        return False, output[-2000:]
    combined = (proc.stdout or '') + ('\n' if proc.stdout and proc.stderr else '') + (proc.stderr or '')
    Path(log_path).write_text(combined, encoding='utf-8')
    return proc.returncode == 0, combined[-2000:]


def _dirty_paths(repo):
    raw = git(repo, 'status', '--porcelain', '-z')
    paths = set()
    entries = raw.split('\0')
    idx = 0
    while idx < len(entries):
        entry = entries[idx]
        idx += 1
        if len(entry) < 4:
            continue
        status = entry[:2]
        path = entry[3:]
        paths.add(path)
        if 'R' in status or 'C' in status:
            if idx < len(entries) and entries[idx]:
                paths.add(entries[idx])
                idx += 1
    return paths


def _apply_sf_fix(
    factory,
    store,
    profile,
    sf_repo,
    run_id,
    run_dir,
    diagnostics,
    diagnosis,
    deadline,
    lock_fd,
    *,
    error_signature='',
    related_job_ids=(),
):
    sf_repo = Path(sf_repo).resolve()
    sf_head = git(sf_repo, 'rev-parse', 'HEAD')
    bare = run_dir / 'sf.git'
    worktree = run_dir / 'sf-worktree'
    git(run_dir, 'init', '--bare', str(bare))
    git(bare, 'fetch', '--no-tags', str(sf_repo), sf_head)
    git(bare, 'worktree', 'add', '--detach', str(worktree), sf_head)
    tracked_related = [str(j).strip() for j in related_job_ids if str(j).strip()]

    try:
        fix = None
        changed = []
        test_tail = ''
        max_fix_passes = 2
        for fix_pass in range(max_fix_passes):
            _write_active(
                store,
                {
                    'run_id': run_id,
                    'job_id': diagnostics['target']['job_id'],
                    'project': diagnostics['target'].get('project', ''),
                    'stage': 'fixing_sf',
                    'error_signature': error_signature,
                    'related_job_ids': tracked_related,
                },
            )
            if fix_pass == 0:
                fixer_prompt = (
                    'You are the SoftwareFactory Unblocker Fixer working inside an isolated Git worktree of SoftwareFactory.\n'
                    'A task failed because of a bug in SoftwareFactory itself. Apply a minimal, clean, modular fix '
                    'and add a focused unit test in tests/ proving the regression is fixed.\n'
                    'Rules:\n'
                    '- Edit ONLY files inside softwarefactory/ and tests/ (never touch unrelated modules, .git, or secrets).\n'
                    '- Never run git push or touch external services.\n'
                    '- Return JSON matching the schema with fixed=true/false, a concise French summary, '
                    'the unittest module paths to verify (e.g. ["tests/test_sandbox_env.py"]), and a concise English commit_message.\n\n'
                    'Diagnosis:\n'
                    + json.dumps(diagnosis, ensure_ascii=False)
                    + '\n\nFailing job diagnostics:\n'
                    + json.dumps(diagnostics, ensure_ascii=False)
                )
                fixer_out = run_dir / 'fixer-agent'
            else:
                fixer_prompt = (
                    'Your SoftwareFactory fix in this isolated Git worktree failed the unit test verification below.\n'
                    'All your previous edits are still present in this working tree. Inspect the failing test output, '
                    'fix the issue in softwarefactory/ or tests/, and ensure the full test suite passes cleanly.\n'
                    'Rules:\n'
                    '- Edit ONLY files inside softwarefactory/ and tests/ (never touch unrelated modules, .git, or secrets).\n'
                    '- Never run git push or touch external services.\n'
                    '- Return JSON matching the schema with fixed=true/false, a concise French summary, '
                    'the unittest module paths to verify, and a concise English commit_message.\n\n'
                    'Failing test output:\n'
                    + test_tail
                    + '\n\nOriginal diagnosis:\n'
                    + json.dumps(diagnosis, ensure_ascii=False)
                )
                fixer_out = run_dir / f'fixer-agent-repair-{fix_pass}'
            raw_fix = _invoke_role(
                factory,
                profile,
                'unblocker-fixer',
                fixer_prompt,
                worktree,
                fixer_out,
                deadline,
                lock_fd,
                job_id=diagnostics['target']['job_id'],
                project=diagnostics['target'].get('project', ''),
            )
            fix = _validate_sf_fix(raw_fix)
            if not fix['fixed']:
                return {
                    'applied': False,
                    'state': 'escalated',
                    'summary': fix['summary'] or diagnosis['summary'],
                    'sf_commit': '',
                    'sf_branch': '',
                    'error': fix['summary'] or 'Le correcteur SF n’a pas pu confirmer la correction.',
                }

            git(worktree, 'add', '-A')
            changed = [
                line for line in git(worktree, 'diff', '--cached', '--name-only').splitlines() if line.strip()
            ]
            if not changed:
                return {
                    'applied': False,
                    'state': 'fix_failed',
                    'summary': fix['summary'] or diagnosis['summary'],
                    'sf_commit': '',
                    'sf_branch': '',
                    'error': 'Aucun fichier modifié dans le worktree SoftwareFactory.',
                }
            disallowed = [p for p in changed if not (p.startswith('softwarefactory/') or p.startswith('tests/'))]
            if disallowed:
                return {
                    'applied': False,
                    'state': 'fix_failed',
                    'summary': fix['summary'] or diagnosis['summary'],
                    'sf_commit': '',
                    'sf_branch': '',
                    'error': f"Fichiers hors périmètre autorisé : {', '.join(disallowed)}",
                }

            _write_active(
                store,
                {
                    'run_id': run_id,
                    'job_id': diagnostics['target']['job_id'],
                    'project': diagnostics['target'].get('project', ''),
                    'stage': 'testing_sf',
                    'error_signature': error_signature,
                    'related_job_ids': tracked_related,
                },
            )
            requested_tests = [*diagnosis['sf_test_modules'], *fix['test_modules'], *[p for p in changed if p.startswith('tests/test_') and p.endswith('.py')]]
            log_file = run_dir / ('sf-tests.log' if fix_pass == 0 else f'sf-tests-repair-{fix_pass}.log')
            tests_ok, test_tail = _run_sf_tests(worktree, requested_tests, log_file)
            if tests_ok:
                break
            if fix_pass + 1 >= max_fix_passes:
                return {
                    'applied': False,
                    'state': 'fix_failed',
                    'summary': fix['summary'] or diagnosis['summary'],
                    'sf_commit': '',
                    'sf_branch': '',
                    'error': 'Tests SoftwareFactory en échec : ' + kanban._clean_text(test_tail, limit=300),
                }

        commit_msg = fix['commit_message'] or f'Unblocker fix: {diagnosis["summary"][:72]}'
        git(
            worktree,
            '-c', 'user.name=SoftwareFactory Unblocker',
            '-c', 'user.email=unblocker@softwarefactory.local',
            'commit', '-m', commit_msg,
        )
        fix_sha = git(worktree, 'rev-parse', 'HEAD')
        branch_name = f'sf-unblock/{run_id}'
        with _sf_apply_lock_path(store).open('a') as apply_lock:
            fcntl.flock(apply_lock, fcntl.LOCK_EX)
            try:
                git(sf_repo, 'fetch', '--no-tags', str(bare), f'{fix_sha}:refs/heads/{branch_name}')

                # Integrate safely into live sf_repo without ever force-pushing or clobbering dirty files
                try:
                    current_branch = git(sf_repo, 'symbolic-ref', '--short', 'HEAD')
                except FactoryError:
                    current_branch = None
                dirty = _dirty_paths(sf_repo)
                overlap = sorted(set(changed) & dirty)
                if not current_branch or overlap:
                    reason = (
                        f"Conflit potentiel avec modifications locales sur {', '.join(overlap)}"
                        if overlap
                        else 'HEAD détaché sur le dépôt SoftwareFactory'
                    )
                    return {
                        'applied': False,
                        'state': 'fix_branch_only',
                        'summary': fix['summary'] or diagnosis['summary'],
                        'sf_commit': fix_sha,
                        'sf_branch': branch_name,
                        'changed_files': changed,
                        'error': f'{reason} — correctif vérifié conservé sur la branche {branch_name}.',
                    }

                live_head = git(sf_repo, 'rev-parse', 'HEAD')
                try:
                    if live_head == sf_head:
                        git(sf_repo, 'merge', '--ff-only', branch_name)
                        applied_sha = fix_sha
                    elif not dirty:
                        git(
                            sf_repo,
                            '-c', 'user.name=SoftwareFactory Unblocker',
                            '-c', 'user.email=unblocker@softwarefactory.local',
                            'cherry-pick', branch_name,
                        )
                        applied_sha = git(sf_repo, 'rev-parse', 'HEAD')
                    else:
                        return {
                            'applied': False,
                            'state': 'fix_branch_only',
                            'summary': fix['summary'] or diagnosis['summary'],
                            'sf_commit': fix_sha,
                            'sf_branch': branch_name,
                            'changed_files': changed,
                            'error': f'Dépôt SoftwareFactory modifié localement — correctif vérifié conservé sur {branch_name}.',
                        }
                except FactoryError as exc:
                    try:
                        git(sf_repo, 'cherry-pick', '--abort')
                    except FactoryError:
                        pass
                    return {
                        'applied': False,
                        'state': 'fix_branch_only',
                        'summary': fix['summary'] or diagnosis['summary'],
                        'sf_commit': fix_sha,
                        'sf_branch': branch_name,
                        'changed_files': changed,
                        'error': f'Application locale impossible ({exc}) — correctif vérifié conservé sur {branch_name}.',
                    }
            finally:
                fcntl.flock(apply_lock, fcntl.LOCK_UN)

        return {
            'applied': True,
            'state': 'fixed_sf',
            'summary': fix['summary'] or diagnosis['summary'],
            'sf_commit': applied_sha,
            'sf_branch': branch_name,
            'changed_files': changed,
            'error': '',
        }
    finally:
        if worktree.exists():
            try:
                git(bare, 'worktree', 'remove', '--force', str(worktree))
            except FactoryError:
                pass


def _resume_target_jobs(factory, job_ids, feedback, *, ignore_pause=False, verify_only=False):
    store = factory.store
    resumed = []
    seen = set()
    note = str(feedback or '').strip()
    for jid in job_ids:
        if not jid or jid in seen:
            continue
        seen.add(jid)
        try:
            job_data = store.job(jid)
        except FactoryError:
            continue
        if not ignore_pause and pause.is_paused(
            store,
            job_data['project'],
            repo=(job_data.get('profile') or {}).get('repo'),
            job_id=jid,
        ):
            continue
        if controller_present(store.home, jid):
            continue
        state = job_data['state']
        if state == 'failed':
            try:
                factory.resume(jid, feedback=note, verify_only=verify_only)
                resumed.append(jid)
            except FactoryError:
                continue
        elif state == 'running':
            events = store.events(jid)
            verify_ready = bool(
                verify_only
                and job_data.get('candidate')
                and job_data.get('plan')
                and candidate_ready_for_verify(events)
            )
            profile = dict(job_data['profile'])
            if verify_ready:
                profile['attempts'] = max(int(profile.get('attempts', 2)), int(job_data['attempt']) + 2)
            store.record(
                jid,
                'resumed',
                note or 'Reprise automatique par le Débloqueur.',
                state='verify_resume' if verify_ready else 'retry',
                profile=json.dumps(profile),
                feedback='' if verify_ready else (note or 'Tentative interrompue. Reprendre proprement.'),
            )
            resumed.append(jid)
    return resumed


def _requeue_blocked_merge(store, candidate):
    merge_info = candidate.get('merge_info')
    if not merge_info:
        raise FactoryError('Aucune PR bloquée trouvée pour cette carte.')
    repo = Path(merge_info['repo'])
    slug = merge_info['slug']
    open_prs = {pr['number']: pr for pr in pull_inbox.list_open(repo, slug)}
    to_requeue = []
    for row in merge_info['blocked_rows']:
        num = row['number']
        if num in open_prs:
            to_requeue.append(open_prs[num])
        else:
            to_requeue.append({
                'number': num,
                'title': row['title'],
                'head': row['head'],
                'base': row.get('base') or 'dev',
            })
    merger_cfg = providers.role_config(store, 'merger')
    merge_queue.enqueue(
        store,
        slug,
        to_requeue,
        'agent',
        merger_cfg['provider'],
        candidate['project'],
        effort=merger_cfg['effort'],
        model=merger_cfg['model'],
    )
    return [pr['number'] for pr in to_requeue]


def _requeue_merge_targets(store, candidates_by_job, job_ids, *, ignore_pause=False):
    requeued = []
    seen = set()
    for jid in job_ids:
        if not jid or jid in seen:
            continue
        seen.add(jid)
        cand = candidates_by_job.get(jid)
        if not cand or cand.get('kind') != 'merge_blocked' or not cand.get('merge_info'):
            continue
        if not ignore_pause and (
            cand.get('paused') or pause.is_paused(store, cand.get('project'), job_id=jid)
        ):
            continue
        try:
            _requeue_blocked_merge(store, cand)
            requeued.append(jid)
        except FactoryError:
            continue
    return requeued


def _publish_pr_job(store, job_id, *, fresh_process=False, sf_repo=None):
    if fresh_process and sf_repo is not None and (Path(sf_repo) / 'softwarefactory' / 'desk_tasks.py').is_file():
        env = dict(os.environ)
        sf_root = str(Path(sf_repo).resolve())
        existing_pp = env.get('PYTHONPATH', '')
        env['PYTHONPATH'] = f'{sf_root}{os.pathsep}{existing_pp}' if existing_pp else sf_root
        subprocess.run(
            [sys.executable, '-m', 'softwarefactory.desk_tasks', str(store.home), 'publish_pr', str(job_id)],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=180,
        )
        return
    task_prs.publish_pending(store, job_id)


def _republish_pr_targets(store, candidates_by_job, job_ids, *, ignore_pause=False, fresh_process=False, sf_repo=None):
    republished = []
    seen = set()
    for jid in job_ids:
        if not jid or jid in seen:
            continue
        seen.add(jid)
        cand = candidates_by_job.get(jid)
        try:
            job_data = store.job(jid)
        except FactoryError:
            continue
        if not ignore_pause and (
            (cand and cand.get('paused'))
            or pause.is_paused(
                store,
                job_data['project'],
                repo=(job_data.get('profile') or {}).get('repo'),
                job_id=jid,
            )
        ):
            continue
        if controller_present(store.home, jid):
            continue
        if _pr_error_info(store, job_data) is None:
            continue
        try:
            _publish_pr_job(store, jid, fresh_process=fresh_process, sf_repo=sf_repo)
        except (FactoryError, OSError, ValueError, subprocess.SubprocessError):
            continue
        try:
            refreshed = store.job(jid)
        except FactoryError:
            continue
        if _pr_error_info(store, refreshed) is None:
            republished.append(jid)
    return republished


def _update_ticket_notice(store, job_id, *, error_message=None, kanban_file=None):
    path = kanban.configured_file(store, kanban_file)
    if path is None or not path.exists():
        return
    with kanban._board_lock(store):
        doc = kanban.read_board(path)
        base_doc = {**doc, 'tickets': [dict(t) if isinstance(t, dict) else t for t in doc['tickets']]}
        _, ticket = kanban._find_ticket(doc['tickets'], job_id=job_id)
        if ticket is None:
            return
        if error_message:
            ticket['needs_attention'] = True
            ticket['error'] = kanban._clean_text(error_message, limit=360)
            ticket['updated_at'] = _utc_now()
            kanban.commit_board(path, base_doc, doc)


def run(factory, job_id=None, *, kanban_file=None, force=False, auto_fix_sf=None, sf_repo=None, dispatch=True):
    store = factory.store
    cfg = policy(store)
    allow_sf_fix = cfg['auto_fix_sf'] if auto_fix_sf is None else bool(auto_fix_sf)
    resolved_sf_repo = resolve_sf_repo(store, override=sf_repo)
    board_path = kanban.configured_file(store, kanban_file)
    tickets = kanban.read_board(board_path)['tickets'] if (board_path and board_path.exists()) else None

    all_candidates = blocked_candidates(store, tickets)
    if job_id:
        candidate = next((c for c in all_candidates if c['job_id'] == job_id), None)
        if candidate is None:
            job_data = store.job(job_id)
            if job_data['state'] == 'clarify':
                raise FactoryError('Cette demande attend une réponse humaine (clarify) : le Débloqueur n’intervient pas.')
            if controller_present(store.home, job_id):
                raise FactoryError('Cette demande est actuellement en cours d’exécution.')
            raise FactoryError(f"La demande {job_id} n’est pas bloquée (état : {job_data['state']}).")
    else:
        if force:
            candidate = next(
                (
                    c
                    for c in all_candidates
                    if not c.get('paused') and not pause.is_paused(store, c.get('project'), job_id=c['job_id'])
                ),
                None,
            )
        else:
            candidate = next((c for c in all_candidates if should_auto_unblock(store, c, cfg=cfg)), None)
        if candidate is None:
            return {
                'state': 'idle',
                'summary': 'Aucune tâche bloquée éligible au Débloqueur.',
                'resumed_jobs': [],
            }

    if not force and (candidate.get('paused') or pause.is_paused(store, candidate.get('project'), job_id=candidate['job_id'])):
        return {
            'state': 'paused',
            'job_id': candidate['job_id'],
            'summary': pause.paused_message(store, candidate.get('project'), job_id=candidate['job_id'])
            or f"La tâche {candidate['job_id']} est en pause.",
            'resumed_jobs': [],
        }

    if is_job_running(store, candidate['job_id']):
        raise Busy(f"Le Débloqueur travaille déjà sur {candidate['job_id']}.")

    if not force and not has_capacity(store, cfg=cfg):
        raise Busy('Tous les emplacements Débloqueur sont déjà occupés.')

    if not force and not should_auto_unblock(store, candidate, cfg=dict(cfg, enabled=True)):
        return {
            'state': 'skipped',
            'job_id': candidate['job_id'],
            'summary': 'Plafond anti-boucle ou délai atteint pour ce blocage (utiliser --force pour forcer).',
            'resumed_jobs': [],
        }

    target_job_id = candidate['job_id']
    target_sig = candidate.get('error_signature') or shared_error_signature(candidate['kind'], candidate['detail'])
    run_id = 'unblock-' + uuid.uuid4().hex[:12]
    lock_file = _job_lock_path(store, target_job_id)
    with lock_file.open('a') as lock:
        with _dispatch_lock_path(store).open('a') as admission:
            fcntl.flock(admission, fcntl.LOCK_EX)
            try:
                if is_job_running(store, target_job_id):
                    raise Busy(f'Le Débloqueur travaille déjà sur {target_job_id}.')
                if not force and target_sig and target_sig in active_error_signatures(store):
                    raise Busy('Un autre Débloqueur traite déjà cette même erreur.')
                if not force and not has_capacity(store, cfg=cfg):
                    raise Busy('Tous les emplacements Débloqueur sont déjà occupés.')
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise Busy(f'Le Débloqueur travaille déjà sur {target_job_id}.') from exc
                _write_active(
                    store,
                    {
                        'run_id': run_id,
                        'job_id': target_job_id,
                        'project': candidate['project'],
                        'stage': 'diagnosing',
                        'error_signature': target_sig,
                    },
                    job_id=target_job_id,
                )
            finally:
                fcntl.flock(admission, fcntl.LOCK_UN)
        lock_fd = lock.fileno()

        run_dir = store.home / 'unblock' / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        report_path = run_dir / 'report.json'
        job_data = store.job(target_job_id)
        profile = providers.profile_for(store, job_data['profile'])
        deadline = deadline_for(profile)
        try:
            diagnostics = _collect_diagnostics(store, candidate, all_candidates, resolved_sf_repo)
            inspect_repo = resolved_sf_repo if resolved_sf_repo is not None else Path(profile['repo'])
            inspect_bare = run_dir / 'inspect.git'
            inspect_tree = run_dir / 'inspect-checkout'
            inspect_sha = git(inspect_repo, 'rev-parse', 'HEAD')
            git(run_dir, 'init', '--bare', str(inspect_bare))
            git(inspect_bare, 'fetch', '--no-tags', str(inspect_repo), inspect_sha)
            git(inspect_bare, 'worktree', 'add', '--detach', str(inspect_tree), inspect_sha)

            try:
                diag_prompt = (
                    'Act as the SoftwareFactory Unblocker (Ops Doctor) inspecting a blocked or failed task '
                    '(including blocked merges in the Merge column and verified tasks with PR publication errors `kind="pr_error"`).\n'
                    'You are running in a read-only checkout of '
                    + ('SoftwareFactory itself (you can read softwarefactory/*.py to confirm framework bugs).'
                       if resolved_sf_repo is not None
                       else 'the target project repository.')
                    + '\n'
                    'Diagnose the true root cause from the events, logs, and code, then choose ONE action:\n'
                    '- fix_sf: ONLY when the root cause is a real bug in SoftwareFactory itself (sandbox, permissions, '
                    'pull_inbox, pr_verification, merge_queue, task_prs, github, project_memory, kanban, providers, previews, etc.) '
                    'AND softwarefactory_repo is available. '
                    'Include concrete sf_fix_instructions, sf_test_modules, clean resume_feedback, and any related_job_ids '
                    'in other_blocked_jobs affected by the exact same SF bug.\n'
                    '- resume_job: transient error, interrupted controller, provider quota/auth error ALREADY resolved '
                    'because current_role_settings now uses a different provider than job_snapshot_roles (resuming '
                    'refreshes the job profile to current_role_settings), or solvable task error where clean targeted '
                    'resume_feedback will unblock the next attempt.\n'
                    '- revise_job: blocked merge (caused by real code/test defects in the PR) or failed candidate that '
                    'needs concrete code changes via factory.revise(). Inspect prior_unblock_runs and target.attempt first: '
                    'if this job has already been revised repeatedly on code-review findings without converging (oscillating fixes '
                    'or diminishing edge cases), prefer escalate_human with a concise French summary instead of endlessly adding attempts.\n'
                    '- requeue_merge: blocked merge caused by a transient GitHub/network/merge-ref issue or conflict '
                    'that the merge agent can now retry cleanly.\n'
                    '- republish_pr: verified/approved job whose PR publication failed (kind="pr_error") due to a transient '
                    'GitHub/network/GraphQL error that can be retried cleanly via task_prs.publish_pending without re-running the job.\n'
                    '- escalate_human: genuine product ambiguity, semantic merge conflict needing a product choice, '
                    'missing credentials/secrets, external account issue, '
                    'or contradiction requiring a human decision. Provide a clear concise French human_message.\n'
                    'Return JSON matching the schema.\n\nDiagnostics:\n'
                    + json.dumps(diagnostics, ensure_ascii=False)
                )
                raw_diag = _invoke_role(
                    factory,
                    profile,
                    'unblocker',
                    diag_prompt,
                    inspect_tree,
                    run_dir / 'diagnosis-agent',
                    deadline,
                    lock_fd,
                    job_id=target_job_id,
                    project=candidate['project'],
                )
            finally:
                if inspect_tree.exists():
                    try:
                        git(inspect_bare, 'worktree', 'remove', '--force', str(inspect_tree))
                    except FactoryError:
                        pass

            diagnosis = _validate_diagnosis(raw_diag)
            action = diagnosis['action']
            category = diagnosis['category']
            summary = diagnosis['summary']
            sf_commit = ''
            sf_branch = ''
            resumed_jobs = []
            error = ''
            state = 'escalated'

            candidates_by_job = {c['job_id']: c for c in all_candidates}
            same_error_siblings = [
                c['job_id']
                for c in all_candidates
                if c['job_id'] != target_job_id and c.get('error_signature') == target_sig
            ]

            if action == 'fix_sf':
                if not allow_sf_fix or resolved_sf_repo is None:
                    state = 'escalated'
                    msg = f"Débloqueur · Bug SoftwareFactory détecté ({summary}). Auto-correction SF désactivée ou dépôt SF introuvable."
                    _update_ticket_notice(store, target_job_id, error_message=msg, kanban_file=kanban_file)
                    error = msg
                else:
                    fix_related = list(dict.fromkeys([*diagnosis['related_job_ids'], *same_error_siblings]))
                    with _dispatch_lock_path(store).open('a') as admission:
                        fcntl.flock(admission, fcntl.LOCK_EX)
                        try:
                            sibling_fix = _active_sibling_sf_fix(store, target_job_id, fix_related)
                            if sibling_fix is None:
                                _write_active(
                                    store,
                                    {
                                        'run_id': run_id,
                                        'job_id': target_job_id,
                                        'project': candidate['project'],
                                        'stage': 'fixing_sf',
                                        'error_signature': target_sig,
                                        'related_job_ids': fix_related,
                                    },
                                    job_id=target_job_id,
                                )
                        finally:
                            fcntl.flock(admission, fcntl.LOCK_UN)
                    if sibling_fix is not None:
                        return {
                            'id': run_id,
                            'job_id': target_job_id,
                            'project': candidate['project'],
                            'kind': candidate['kind'],
                            'state': 'deferred',
                            'summary': f"Correctif SF déjà pris en charge par {sibling_fix.get('run_id') or sibling_fix.get('job_id')}.",
                            'resumed_jobs': [],
                        }
                    fix_result = _apply_sf_fix(
                        factory,
                        store,
                        profile,
                        resolved_sf_repo,
                        run_id,
                        run_dir,
                        diagnostics,
                        diagnosis,
                        deadline,
                        lock_fd,
                        error_signature=target_sig,
                        related_job_ids=fix_related,
                    )
                    sf_commit = fix_result.get('sf_commit') or ''
                    sf_branch = fix_result.get('sf_branch') or ''
                    summary = fix_result.get('summary') or summary
                    error = fix_result.get('error') or ''
                    if fix_result['applied']:
                        state = 'fixed_sf'
                        clean_note = diagnosis['resume_feedback'] or f'Reprise après correctif SoftwareFactory ({sf_commit[:7]}) : {summary}'
                        target_ids = [target_job_id, *diagnosis['related_job_ids'], *same_error_siblings]
                        resumed_jobs = _resume_target_jobs(factory, target_ids, clean_note, verify_only=True)
                        merge_requeued = _requeue_merge_targets(
                            store,
                            candidates_by_job,
                            [jid for jid in target_ids if jid not in resumed_jobs],
                            ignore_pause=bool(force),
                        )
                        resumed_jobs.extend(merge_requeued)
                        pr_republished = _republish_pr_targets(
                            store,
                            candidates_by_job,
                            [jid for jid in target_ids if jid not in resumed_jobs],
                            ignore_pause=bool(force),
                            fresh_process=True,
                            sf_repo=resolved_sf_repo,
                        )
                        resumed_jobs.extend(pr_republished)
                    else:
                        state = fix_result['state']
                        notice = f"Débloqueur · {error or summary}"
                        _update_ticket_notice(store, target_job_id, error_message=notice, kanban_file=kanban_file)

            elif action == 'republish_pr' or (action == 'resume_job' and candidate.get('kind') == 'pr_error'):
                target_ids = [target_job_id, *diagnosis['related_job_ids'], *same_error_siblings]
                resumed_jobs = _republish_pr_targets(
                    store,
                    candidates_by_job,
                    target_ids,
                    ignore_pause=bool(force),
                )
                if resumed_jobs:
                    state = 'republished_pr'
                else:
                    state = 'republish_failed'
                    latest_pr_err = _pr_error_info(store, store.job(target_job_id))
                    error = (
                        latest_pr_err['detail']
                        if latest_pr_err is not None
                        else f'Impossible de republier la PR pour {target_job_id}.'
                    )

            elif action == 'resume_job':
                clean_note = diagnosis['resume_feedback'] or f'Reprise guidée par le Débloqueur : {summary}'
                is_transient = category == 'transient'
                target_ids = [target_job_id, *diagnosis['related_job_ids'], *(same_error_siblings if is_transient else ())]
                resumed_jobs = _resume_target_jobs(factory, target_ids, clean_note, verify_only=is_transient)
                if resumed_jobs:
                    state = 'resumed'
                else:
                    state = 'escalated'
                    error = f'Impossible de reprendre la demande {target_job_id}.'
                    _update_ticket_notice(store, target_job_id, error_message=f'Débloqueur · {error}', kanban_file=kanban_file)

            elif action == 'revise_job':
                note = diagnosis['resume_feedback'] or summary
                if candidate.get('kind') == 'merge_blocked' and candidate.get('merge_info'):
                    mi = candidate['merge_info']
                    try:
                        merge_queue.cancel_prs(
                            store,
                            mi['slug'],
                            [row['number'] for row in mi.get('blocked_rows') or [] if row.get('number') is not None],
                        )
                    except FactoryError:
                        pass
                factory.revise(target_job_id, note)
                resumed_jobs = [target_job_id]
                state = 'revised'

            elif action == 'requeue_merge':
                target_ids = [target_job_id, *diagnosis['related_job_ids'], *same_error_siblings]
                _requeue_blocked_merge(store, candidate)
                resumed_jobs = [target_job_id]
                related_merges = _requeue_merge_targets(
                    store,
                    candidates_by_job,
                    [jid for jid in target_ids if jid != target_job_id],
                    ignore_pause=bool(force),
                )
                resumed_jobs.extend(related_merges)
                state = 'requeued_merge'

            else:
                state = 'escalated'
                human_msg = diagnosis['human_message'] or summary
                error = f'Débloqueur · {human_msg}'
                _update_ticket_notice(
                    store,
                    target_job_id,
                    error_message=error,
                    kanban_file=kanban_file,
                )

            report = {
                'id': run_id,
                'job_id': target_job_id,
                'project': candidate['project'],
                'kind': candidate['kind'],
                'fingerprint': candidate['fingerprint'],
                'roles_signature': providers.roles_signature(store),
                'category': category,
                'action': action,
                'state': state,
                'summary': summary,
                'diagnosis': diagnosis,
                'sf_commit': sf_commit,
                'sf_branch': sf_branch,
                'resumed_jobs': resumed_jobs,
                'error': error,
                'created_at': _utc_now(),
            }
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
            _record_run(
                store,
                run_id,
                target_job_id,
                candidate['project'],
                candidate['fingerprint'],
                kind=candidate['kind'],
                category=category,
                action=action,
                state=state,
                summary=summary,
                sf_commit=sf_commit,
                sf_branch=sf_branch,
                resumed_jobs=resumed_jobs,
                error=error,
                report_path=report_path,
            )
        except Exception as exc:
            _record_run(
                store,
                run_id,
                target_job_id,
                candidate['project'],
                candidate['fingerprint'],
                kind=candidate['kind'],
                state='failed',
                summary='',
                error=str(exc),
                report_path=report_path,
            )
            raise
        finally:
            _write_active(store, None, job_id=target_job_id)

    if dispatch and resumed_jobs:
        kanban.dispatch_next(factory)
    return report
