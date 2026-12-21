import copy
import fcntl
import json
import os
import re
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import activity, allocation, auto_merge, full_auto, merge_queue, pause, providers, pull_inbox
from .github import origin as github_origin
from .monitor import controller_present, lock_held
from .process import git
from .storage import FactoryError
from .task_prs import same_commit_tree, task_branch
from .time_budget import can_resume_timeout

DEFAULT_KANBAN_FILE = Path.home() / '.local/state/mimpli/kanban.json'
DEFAULT_MAX_PARALLEL = 2
DEFAULT_TRIGGER_STATUS = 'todo'
TRIGGER_STATUSES = ('todo', 'in_progress')

KEY_FILE = 'kanban_file'
KEY_MAX_PARALLEL = 'kanban_max_parallel'
KEY_TRIGGER_STATUS = 'kanban_trigger_status'
KEY_PAUSE_SNAPSHOT = 'kanban_pause_snapshot'
KEY_PAUSE_JOBS_SNAPSHOT = 'kanban_pause_jobs_snapshot'
KEY_AUTO_MERGE_SNAPSHOT = 'kanban_auto_merge_snapshot'

SYNC_EVENTS = frozenset({
    'queued',
    'running',
    'coordinator_started',
    'planned',
    'worker_started',
    'worker_finished',
    'integrated',
    'check_started',
    'check_passed',
    'web_health',
    'bug_hunt',
    'review_findings',
    'review_started',
    'question',
    'answer',
    'user_note',
    'design_answer',
    'resumed',
    'paused',
    'revision_requested',
    'revision_routed',
    'timeout_resumed',
    'repair',
    'retry',
    'interrupted',
    'verified',
    'approved',
    'pr_opened',
    'merged',
    'failed',
    'job_pr',
    'task_pr',
    'task_pr_merged',
})

_SYNCING = threading.local()


def _utc_now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _clean_text(value, limit=None):
    if value is None:
        return None
    text = ' '.join(str(value).split()).strip()
    if not text:
        return None
    if limit and len(text) > limit:
        return text[: max(1, limit - 1)].rstrip() + '…'
    return text


def _normalize_urls(urls):
    result = []
    seen = set()
    for raw in urls:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned or not cleaned.startswith(('http://', 'https://')):
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _set_optional(ticket, key, value):
    if value is None or value == '' or value == [] or value is False:
        ticket.pop(key, None)
    else:
        ticket[key] = value


def _serialize_board(doc):
    return json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + '\n'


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


def configured_file(store, override=None):
    if override is not None:
        raw = str(override).strip()
        return Path(raw).expanduser().resolve() if raw else None
    env = os.environ.get('SFACTORY_KANBAN_FILE')
    if env is not None:
        raw = env.strip()
        return Path(raw).expanduser().resolve() if raw else None
    raw = (_setting(store, KEY_FILE) or '').strip()
    return Path(raw).expanduser().resolve() if raw else None


def config(store):
    path = configured_file(store)
    alloc = allocation.current(store)
    trigger = _setting(store, KEY_TRIGGER_STATUS) or DEFAULT_TRIGGER_STATUS
    if trigger not in TRIGGER_STATUSES:
        trigger = DEFAULT_TRIGGER_STATUS
    return {
        'enabled': path is not None,
        'kanban_file': str(path) if path else None,
        'max_parallel': alloc['tasks'],
        'max_parallel_per_project': alloc['tasks_per_project'],
        'worker_parallel': alloc['workers'],
        'unblock_max_parallel': alloc['unblockers'],
        'trigger_status': trigger,
    }


def configure(store, kanban_file=None, *, max_parallel=None, trigger_status=None):
    target = Path(kanban_file).expanduser().resolve() if kanban_file is not None else DEFAULT_KANBAN_FILE.resolve()
    if max_parallel is not None and max_parallel < 1:
        raise FactoryError('--max-parallel doit être positif')
    if trigger_status is not None and trigger_status not in TRIGGER_STATUSES:
        raise FactoryError(f'colonne déclencheuse invalide : {trigger_status}')
    _set_setting(store, KEY_FILE, str(target))
    if max_parallel is not None:
        _set_setting(store, KEY_MAX_PARALLEL, str(max_parallel))
    if trigger_status is not None:
        _set_setting(store, KEY_TRIGGER_STATUS, trigger_status)
    return config(store)


def disable(store):
    _set_setting(store, KEY_FILE, None)
    return config(store)


def _link_for_job(store, job_id):
    with store.connection() as db:
        row = db.execute('SELECT job, ticket_id, origin FROM kanban_links WHERE job=?', (job_id,)).fetchone()
    return dict(row) if row else None


def _link_for_ticket(store, ticket_id):
    with store.connection() as db:
        row = db.execute(
            'SELECT job, ticket_id, origin FROM kanban_links WHERE lower(ticket_id)=lower(?)',
            (str(ticket_id),),
        ).fetchone()
    return dict(row) if row else None


def _save_link(store, job_id, ticket_id, origin):
    with store.connection() as db:
        db.execute(
            'INSERT OR IGNORE INTO kanban_links(job, ticket_id, origin) VALUES (?,?,?)',
            (job_id, str(ticket_id), origin),
        )


def _delete_link(store, job_id):
    with store.connection() as db:
        db.execute('DELETE FROM kanban_links WHERE job=?', (job_id,))


def _error_record(store, ticket_id):
    with store.connection() as db:
        row = db.execute(
            'SELECT project_path FROM kanban_errors WHERE lower(ticket_id)=lower(?)',
            (str(ticket_id),),
        ).fetchone()
    return row['project_path'] if row else None


def _save_error_record(store, ticket_id, project_path):
    with store.connection() as db:
        db.execute(
            'INSERT OR REPLACE INTO kanban_errors(ticket_id, project_path) VALUES (?,?)',
            (str(ticket_id), str(project_path)),
        )


def _clear_error_record(store, ticket_id):
    with store.connection() as db:
        db.execute('DELETE FROM kanban_errors WHERE lower(ticket_id)=lower(?)', (str(ticket_id),))


@contextmanager
def _board_lock(store):
    lock_path = store.home / 'kanban.lock'
    with lock_path.open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def read_board(path, *, retries=3, delay=0.08):
    path = Path(path)
    last_error = None
    for attempt in range(max(1, retries)):
        try:
            raw = path.read_text(encoding='utf-8')
        except FileNotFoundError:
            return {'version': 1, 'tickets': []}
        if not raw.strip():
            return {'version': 1, 'tickets': []}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(delay)
                continue
            raise FactoryError(f'kanban JSON invalide ({path}) : {exc}') from exc
        if isinstance(data, list):
            return {'version': 1, 'tickets': data}
        if not isinstance(data, dict):
            raise FactoryError(f'kanban JSON inattendu ({path})')
        tickets = data.get('tickets')
        if not isinstance(tickets, list):
            data['tickets'] = []
        data.setdefault('version', 1)
        return data
    raise FactoryError(f'impossible de lire {path}: {last_error}')


def write_board(path, doc):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = _serialize_board(doc)
    fd, tmp_name = tempfile.mkstemp(prefix='.kanban-', suffix='.tmp', dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


_MISSING = object()


@contextmanager
def _board_file_lock(path):
    target = Path(path)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = target.parent / f'.{target.name}.lock'
    with lock_path.open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _merge_ticket(base_t, sf_t, disk_t):
    merged = copy.deepcopy(disk_t)
    disk_changed_status = disk_t.get('status', _MISSING) != base_t.get('status', _MISSING)
    disk_changed_paused = disk_t.get('paused', _MISSING) != base_t.get('paused', _MISSING)
    disk_changed_resume = disk_t.get('resume_requested', _MISSING) != base_t.get('resume_requested', _MISSING)
    disk_changed_project = (
        disk_t.get('project_path', _MISSING) != base_t.get('project_path', _MISSING)
        or disk_t.get('project_name', _MISSING) != base_t.get('project_name', _MISSING)
        or disk_t.get('project_id', _MISSING) != base_t.get('project_id', _MISSING)
    )
    sf_applied = False
    for key in set(base_t) | set(sf_t) | set(disk_t):
        if key == 'updated_at':
            continue
        base_val = base_t.get(key, _MISSING)
        sf_val = sf_t.get(key, _MISSING)
        disk_val = disk_t.get(key, _MISSING)
        if sf_val == base_val or disk_val != base_val:
            continue
        if (disk_changed_status or disk_changed_paused or disk_changed_resume) and key in (
            'status',
            'progress',
            'needs_attention',
            'error',
            'paused',
            'resume_requested',
        ):
            continue
        if disk_changed_project and key in (
            'job_id',
            'status',
            'progress',
            'branch',
            'pr_url',
            'pr_urls',
            'needs_attention',
            'error',
        ):
            continue
        if sf_val is _MISSING:
            merged.pop(key, None)
        else:
            merged[key] = copy.deepcopy(sf_val)
        sf_applied = True

    if sf_applied:
        disk_ts = str(disk_t.get('updated_at') or '')
        sf_ts = str(sf_t.get('updated_at') or '')
        if sf_ts > disk_ts:
            merged['updated_at'] = sf_ts
    return merged


def merge_board_changes(base_doc, sf_doc, disk_doc):
    merged = copy.deepcopy(disk_doc)
    for key in (set(base_doc) | set(sf_doc) | set(disk_doc)) - {'tickets'}:
        base_val = base_doc.get(key, _MISSING)
        sf_val = sf_doc.get(key, _MISSING)
        disk_val = disk_doc.get(key, _MISSING)
        if sf_val == base_val or disk_val != base_val:
            continue
        if sf_val is _MISSING:
            merged.pop(key, None)
        else:
            merged[key] = copy.deepcopy(sf_val)

    def _tid(ticket):
        return str(ticket.get('id') or '').strip().lower() if isinstance(ticket, dict) else ''

    base_by_id = {_tid(t): t for t in (base_doc.get('tickets') or []) if _tid(t)}
    sf_by_id = {_tid(t): t for t in (sf_doc.get('tickets') or []) if _tid(t)}
    disk_tickets = list(disk_doc.get('tickets') or [])
    disk_ids = set()

    merged_tickets = []
    for disk_t in disk_tickets:
        tid = _tid(disk_t)
        if not tid:
            merged_tickets.append(copy.deepcopy(disk_t))
            continue
        disk_ids.add(tid)
        base_t = base_by_id.get(tid)
        sf_t = sf_by_id.get(tid)
        if base_t is not None and sf_t is not None:
            merged_tickets.append(_merge_ticket(base_t, sf_t, disk_t))
        else:
            merged_tickets.append(copy.deepcopy(disk_t))

    for sf_t in (sf_doc.get('tickets') or []):
        tid = _tid(sf_t)
        if tid and tid not in base_by_id and tid not in disk_ids:
            merged_tickets.append(copy.deepcopy(sf_t))

    merged['tickets'] = merged_tickets
    return merged


def commit_board(path, base_doc, target_doc):
    base_raw = _serialize_board(base_doc)
    target_raw = _serialize_board(target_doc)
    with _board_file_lock(path):
        disk_doc = read_board(path)
        disk_raw = _serialize_board(disk_doc)
        if disk_raw == base_raw:
            if target_raw != base_raw:
                write_board(path, target_doc)
                return True, False
            return False, False
        merged = merge_board_changes(base_doc, target_doc, disk_doc)
        merged_raw = _serialize_board(merged)
        if merged_raw != disk_raw:
            write_board(path, merged)
            return True, True
        return False, True


def request_title_and_description(request):
    text = str(request or '').strip()
    if text.startswith('{'):
        try:
            payload = json.loads(text)
            if isinstance(payload, dict) and (payload.get('title') or payload.get('request')):
                title = _clean_text(payload.get('title') or payload.get('request'), limit=120) or 'Demande SoftwareFactory'
                body = str(payload.get('request') or '').strip()
                desc = body if body and _clean_text(body) != title else ''
                return title, desc
        except json.JSONDecodeError:
            pass
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    first = lines[0] if lines else 'Demande SoftwareFactory'
    title = _clean_text(first, limit=120) or 'Demande SoftwareFactory'
    description = text if len(lines) > 1 or len(first) > 120 else ''
    return title, description


def ticket_replies(ticket):
    raw = ticket.get('replies')
    replies = []
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, str):
                text = entry.strip()
                if text:
                    replies.append(text)
            elif isinstance(entry, dict):
                author = str(entry.get('author') or 'user').strip().lower()
                if author == 'agent':
                    continue
                text = str(entry.get('text') or '').strip()
                if text:
                    replies.append(text)
    if not ticket.get('job_id'):
        pending = str(ticket.get('review_feedback') or '').strip()
        if pending and pending not in replies:
            replies.append(pending)
    return replies


def _unrefined_user_replies(ticket):
    raw = ticket.get('replies')
    entries = []
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, str):
                text = entry.strip()
                if text:
                    entries.append(('user', text))
            elif isinstance(entry, dict):
                author = str(entry.get('author') or 'user').strip().lower() or 'user'
                text = str(entry.get('text') or '').strip()
                if text:
                    entries.append((author, text))
    last_agent_idx = -1
    for idx, (author, _text) in enumerate(entries):
        if author == 'agent':
            last_agent_idx = idx
    replies = [text for author, text in entries[last_agent_idx + 1 :] if author != 'agent']
    if not ticket.get('job_id'):
        pending = str(ticket.get('review_feedback') or '').strip()
        if pending and pending not in replies:
            replies.append(pending)
    return replies


def ticket_request(ticket):
    title = str(ticket.get('title') or '').strip()
    description = str(ticket.get('description') or '').strip()
    if title and description:
        base = f'{title}\n\n{description}'
    else:
        base = title or description
    replies = _unrefined_user_replies(ticket)
    if not replies:
        return base
    notes = '\n'.join(f'- {note}' for note in replies)
    header = 'Précisions utilisateur (à prendre en compte impérativement) :'
    if not base:
        return f'{header}\n{notes}'
    return f'{base}\n\n{header}\n{notes}'


def _job_prs_and_branch(store, job_data, events):
    jp = store.job_pr(job_data['id'])
    task_prs = store.task_prs(job_data['id'])
    candidate_urls = [e['detail'] for e in events if e['kind'] in ('pr_opened', 'merged') and e.get('detail')]
    if jp and jp.get('url'):
        urls = _normalize_urls([jp['url'], *candidate_urls])
        branch = jp.get('branch') or ('factory/' + job_data['id'])
        return urls, branch, task_prs
    urls = [pr['url'] for pr in task_prs if pr.get('url')]
    urls = _normalize_urls([*candidate_urls, *urls])
    opened_task_prs = [pr for pr in task_prs if pr.get('state') == 'opened' and pr.get('url')]
    branch = None
    if job_data['state'] in ('approved', 'pr_opened', 'merged') or candidate_urls:
        branch = 'factory/' + job_data['id']
    elif opened_task_prs:
        branch = task_branch(job_data, opened_task_prs[0]['task'])
    elif jp and jp.get('branch'):
        branch = jp['branch']
    elif task_prs:
        branch = task_branch(job_data, task_prs[0]['task'])
    return urls, branch, task_prs


def _latest_run_events(events):
    start = 0
    for idx, event in enumerate(events):
        if event['kind'] == 'running':
            start = idx
    return events[start:]


def _job_pr_publication_pending(store, job_data, *, live=None, jp=None):
    job_id = job_data['id']
    if live is None:
        live = controller_present(store.home, job_id)
    if live:
        return True
    if jp is None:
        jp = store.job_pr(job_id)
    candidate = job_data.get('candidate')
    if not jp or not candidate:
        return False
    head = jp.get('head')
    if head == candidate:
        return False
    if jp.get('state') == 'opened':
        if jp.get('candidate') == candidate:
            return False
        bare = store.directory(job_id) / 'objects.git'
        if head and same_commit_tree(bare, head, candidate):
            return False
        if head and bare.exists() and pull_inbox._is_sf_conflict_resolution(bare, None, None, candidate, head):
            return False
    return True


def job_projection(store, job_data, *, running_count=0, ticket_paused=False):
    job_id = job_data['id']
    events = store.events(job_id)
    pr_urls, branch, task_prs = _job_prs_and_branch(store, job_data, events)
    jp = store.job_pr(job_id)
    state = job_data['state']
    live = controller_present(store.home, job_id)
    merged_urls = {
        e['detail'] for e in events if e['kind'] in ('merged', 'task_pr_merged') and e.get('detail')
    }
    if jp and jp.get('state') == 'opened' and jp.get('url'):
        opened_task_urls = _normalize_urls([jp['url']])
    else:
        opened_task_urls = _normalize_urls([pr['url'] for pr in task_prs if pr.get('state') == 'opened' and pr.get('url')])
    all_task_prs_merged = bool(opened_task_urls) and all(url in merged_urls for url in opened_task_urls)

    status = 'in_progress'
    progress = None
    needs_attention = False
    error = None

    if state == 'merged' or (state in ('verified', 'approved', 'pr_opened') and all_task_prs_merged):
        status = 'done'
        progress = 'Fusionnée'
    elif state == 'queued':
        status = 'todo'
        progress = f'En file ({running_count} en cours)' if running_count else 'En file'
    elif state == 'running':
        if live:
            actions = activity.run_activity(_latest_run_events(events), job_data.get('plan'))
            progress = _clean_text(' · '.join(actions), limit=140) if actions else 'En cours'
        else:
            status = 'in_progress'
            progress = 'Interrompu'
            needs_attention = True
            error = 'Exécution interrompue — glisser dans Todo ou lancer sf resume'
    elif state in ('retry', 'design_resume', 'verify_resume'):
        status = 'in_progress'
        if state == 'retry':
            latest_rev = any(
                e['kind'] == 'revision_requested'
                for e in reversed(events)
                if e['kind'] in ('revision_requested', 'running', 'verified', 'failed', 'resumed')
            ) and next(
                (e['kind'] for e in reversed(events)
                 if e['kind'] in ('revision_requested', 'running', 'verified', 'failed', 'resumed')),
                None,
            ) == 'revision_requested'
            progress = 'Correction demandée' if latest_rev else f"Nouvel essai · tentative {job_data['attempt'] + 1}"
        elif state == 'design_resume':
            progress = 'Reprise design'
        else:
            progress = 'Reprise vérification'
    elif state == 'clarify':
        question = next((e['detail'] for e in reversed(events) if e['kind'] == 'question' and e.get('detail')), '')
        status = 'in_progress'
        progress = 'Question en attente'
        needs_attention = True
        error = _clean_text(question, limit=360) or 'Question du coordinateur en attente'
    elif state == 'verified':
        from . import unblocker

        status = 'review'
        failed_task_prs = [pr for pr in task_prs if pr.get('state') == 'error']
        if jp and jp.get('state') == 'error' and not pr_urls:
            progress = 'Vérifié · PR en erreur'
            needs_attention = True
            raw_detail = str(jp.get('error') or '').strip() or 'Erreur de publication de la PR'
            notice = unblocker.card_notice(store, job_id, 'pr_error', raw_detail)
            error = _clean_text(notice or raw_detail, limit=360) or 'Erreur de publication de la PR'
        elif not jp and failed_task_prs:
            progress = f'Vérifié · {len(pr_urls)} PR · PR en erreur' if pr_urls else 'Vérifié · PR en erreur'
            needs_attention = True
            raw_detail = str(failed_task_prs[0].get('error') or '').strip() or 'Erreur de publication de la PR'
            notice = unblocker.card_notice(store, job_id, 'pr_error', raw_detail)
            error = _clean_text(notice or raw_detail, limit=360) or 'Erreur de publication de la PR'
        else:
            progress = f'Vérifié · {len(pr_urls)} PR' if pr_urls else 'Candidat vérifié'
    elif state == 'approved':
        status = 'review'
        progress = 'Candidat approuvé'
    elif state == 'pr_opened':
        status = 'review'
        progress = 'PR ouverte'
    elif state == 'failed':
        from . import unblocker

        status = 'in_progress'
        needs_attention = True
        raw_detail = str(job_data.get('feedback') or '').strip() or 'Demande en échec'
        error = _clean_text(raw_detail, limit=360) or 'Demande en échec'
        notice = unblocker.card_notice(store, job_id, 'failed', raw_detail)
        if notice:
            error = _clean_text(notice, limit=360) or error
    elif state == 'cancelled':
        status = 'todo'
        progress = 'Annulée'
    else:
        status = 'in_progress'
        progress = state

    from . import unblocker

    unblock_label = unblocker.active_label_for_job(store, job_id)
    if unblock_label:
        progress = unblock_label
        needs_attention = False
        error = None

    task_paused = bool(ticket_paused) or pause.is_paused(
        store,
        job_data.get('project'),
        repo=(job_data.get('profile') or {}).get('repo'),
        job_id=job_id,
    )
    if task_paused and not live:
        if state in ('queued', 'retry', 'design_resume', 'verify_resume', 'running'):
            progress = 'En pause'
            needs_attention = False
            error = None
        elif state == 'failed':
            progress = 'En pause · Échec'

    if (
        status == 'review'
        and not task_paused
        and not needs_attention
        and not _job_pr_publication_pending(store, job_data, live=live, jp=jp)
        and pr_urls
        and auto_merge.is_enabled(
            store,
            job_data.get('project'),
            repo=(job_data.get('profile') or {}).get('repo'),
        )
    ):
        status = 'merge'
        progress = f'Auto-merge · {len(pr_urls)} PR'

    return {
        'status': status,
        'progress': progress,
        'pr_urls': pr_urls,
        'branch': branch,
        'needs_attention': needs_attention,
        'error': error,
        'terminal_or_review': state in ('verified', 'approved', 'pr_opened', 'merged', 'failed', 'clarify', 'cancelled'),
    }


def _apply_projection(ticket, job_data, projection, *, force_status=None):
    before = json.dumps(ticket, sort_keys=True, ensure_ascii=False)
    desired_status = force_status or projection['status']
    keep_merge = ticket.get('status') == 'merge' and projection['status'] in ('review', 'merge') and force_status is None
    if ticket.get('status') == 'done' and projection['terminal_or_review'] and force_status is None:
        desired_status = 'done'
    elif keep_merge:
        desired_status = 'merge'

    ticket['status'] = desired_status
    ticket['job_id'] = job_data['id']
    if not ticket.get('project_name') and job_data.get('project'):
        ticket['project_name'] = job_data['project']
    repo = (job_data.get('profile') or {}).get('repo')
    if not ticket.get('project_path') and repo:
        ticket['project_path'] = repo

    urls = projection['pr_urls']
    _set_optional(ticket, 'pr_url', urls[0] if urls else None)
    _set_optional(ticket, 'pr_urls', urls if urls else None)
    _set_optional(ticket, 'branch', projection['branch'])
    if not keep_merge:
        _set_optional(ticket, 'progress', projection['progress'])
        _set_optional(ticket, 'needs_attention', True if projection['needs_attention'] else None)
        _set_optional(ticket, 'error', projection['error'])

    after = json.dumps(ticket, sort_keys=True, ensure_ascii=False)
    if after != before:
        ticket['updated_at'] = _utc_now()
        return True
    return False


def _build_ticket_for_job(store, job_data, ticket_id):
    title, description = request_title_and_description(job_data['request'])
    now = _utc_now()
    repo = (job_data.get('profile') or {}).get('repo')
    ticket = {
        'id': str(ticket_id),
        'title': title,
        'description': description,
        'status': 'todo',
        'created_at': now,
        'updated_at': now,
        'job_id': job_data['id'],
    }
    if job_data.get('project'):
        ticket['project_name'] = job_data['project']
    if repo:
        ticket['project_path'] = repo
    projection = job_projection(store, job_data)
    _apply_projection(ticket, job_data, projection)
    ticket['updated_at'] = now
    return ticket


def _find_ticket(tickets, *, ticket_id=None, job_id=None):
    target_id = str(ticket_id).lower() if ticket_id else None
    for idx, ticket in enumerate(tickets):
        if target_id and str(ticket.get('id') or '').lower() == target_id:
            return idx, ticket
        if job_id and ticket.get('job_id') == job_id:
            return idx, ticket
    return None, None


def sync_job(store, job_id, *, create_if_missing=False, kanban_file=None):
    path = configured_file(store, kanban_file)
    if path is None:
        return False
    job_data = store.job(job_id)
    link = _link_for_job(store, job_id)
    source = str(job_data.get('source') or '')
    if link is None and source.startswith('mimpli:'):
        ticket_id = source.removeprefix('mimpli:').strip()
        if ticket_id:
            _save_link(store, job_id, ticket_id, 'kanban')
            link = {'job': job_id, 'ticket_id': ticket_id, 'origin': 'kanban'}
    if link is None and not create_if_missing:
        return False

    with _board_lock(store):
        doc = read_board(path)
        base_doc = copy.deepcopy(doc)
        tickets = doc['tickets']
        ticket_id = link['ticket_id'] if link else None
        _, ticket = _find_ticket(tickets, ticket_id=ticket_id, job_id=job_id)
        if ticket is not None:
            if link is None:
                _save_link(store, job_id, ticket.get('id') or str(uuid.uuid4()).upper(), 'kanban')
            projection = job_projection(store, job_data, ticket_paused=bool(ticket.get('paused')))
            if controller_present(store.home, job_id) and str(ticket.get('review_feedback') or '').strip():
                base_progress = projection.get('progress') or 'En cours'
                projection['progress'] = _clean_text(f'{base_progress} · Retour en file', limit=140)
            _apply_projection(ticket, job_data, projection)
        elif link is None and create_if_missing:
            new_id = str(uuid.uuid4()).upper()
            tickets.append(_build_ticket_for_job(store, job_data, new_id))
            _save_link(store, job_id, new_id, 'sf')
        else:
            return False

        wrote, _ = commit_board(path, base_doc, doc)
        return wrote


def notify_job(store, job_id, *, kind=None, state_changed=False, create_if_missing=False):
    if getattr(_SYNCING, 'active', False):
        return
    if not create_if_missing and not state_changed and kind not in SYNC_EVENTS:
        return
    try:
        sync_job(store, job_id, create_if_missing=create_if_missing)
    except Exception:
        return


def on_pr_merged(store, pr_url):
    if not pr_url:
        return
    try:
        with store.connection() as db:
            rows = db.execute(
                """SELECT DISTINCT job FROM task_outputs WHERE url=?
                   UNION
                   SELECT DISTINCT job FROM job_prs WHERE url=?""",
                (pr_url, pr_url),
            ).fetchall()
            job_ids = [row['job'] for row in rows]
            for job_id in job_ids:
                already = db.execute(
                    "SELECT 1 FROM events WHERE job=? AND kind='task_pr_merged' AND detail=?",
                    (job_id, pr_url),
                ).fetchone()
                if not already:
                    db.execute(
                        "INSERT INTO events(job,kind,detail) VALUES (?,'task_pr_merged',?)",
                        (job_id, pr_url),
                    )
        for job_id in job_ids:
            notify_job(store, job_id, kind='task_pr_merged')
    except Exception:
        return


def _resolve_git_repo(raw_path):
    expanded = Path(str(raw_path)).expanduser()
    if not expanded.is_dir():
        raise FactoryError(f'Dossier projet introuvable : {raw_path}')
    root = Path(git(expanded, 'rev-parse', '--show-toplevel')).resolve()
    try:
        git(root, 'rev-parse', '--verify', 'HEAD^{commit}')
    except FactoryError as exc:
        raise FactoryError(f'Le dépôt {root.name} a besoin d’un premier commit.') from exc
    return root


def _ensure_project(factory, repo_root, preferred_name=None):
    existing = factory.store.projects_for_repo(repo_root)
    if existing:
        return existing[0]
    raw = str(preferred_name or repo_root.name)
    base = re.sub(r'[^A-Za-z0-9._-]+', '-', raw).strip('-._')[:72] or 'projet'
    candidate = base
    suffix = 2
    while True:
        try:
            factory.register(candidate, repo_root, replace=False)
            return candidate
        except FactoryError as exc:
            if 'déjà utilisé' not in str(exc):
                raise
            candidate = f'{base[:70]}-{suffix}'
            suffix += 1


def _running_controllers(store):
    return [
        row['id']
        for row in store.list()
        if row['state'] == 'running' and controller_present(store.home, row['id'])
    ]


def _eligible_trigger_statuses(trigger_status):
    if trigger_status == 'in_progress':
        return ('in_progress',)
    return ('todo', 'in_progress')


def _needs_resume_from_kanban(ticket, job_data, live):
    if ticket.get('status') != 'todo':
        return False
    if job_data['state'] == 'failed':
        return True
    if job_data['state'] == 'running' and not live:
        return True
    return False


def _should_auto_dispatch(ticket, job_data, link, live):
    if ticket.get('status') == 'done' or live:
        return False
    state = job_data['state']
    if state in ('retry', 'design_resume', 'verify_resume'):
        return True
    if state == 'running' and not live and can_resume_timeout(job_data):
        return True
    if state == 'queued':
        origin = (link or {}).get('origin')
        if origin == 'kanban' or ticket.get('status') == 'in_progress':
            return True
    return False


_PR_URL_RE = re.compile(r'/pull/(\d+)(?:/|$|\?|#)')


def _extract_pr_number(url):
    match = _PR_URL_RE.search(str(url or ''))
    return int(match.group(1)) if match else None


def _ordered_task_ids(plan):
    tasks = (plan or {}).get('tasks') or []
    deps = {t['id']: set(t.get('depends_on') or []) for t in tasks if isinstance(t, dict) and t.get('id')}
    order = []
    done = set()
    while len(order) < len(deps):
        ready = [tid for tid in deps if tid not in done and deps[tid] <= done]
        if not ready:
            for tid in deps:
                if tid not in done:
                    order.append(tid)
            break
        for tid in ready:
            order.append(tid)
            done.add(tid)
    return order


def _ticket_pr_numbers(store, ticket):
    ordered = []
    seen = set()

    def add_url(url):
        num = _extract_pr_number(url)
        if num is not None and num not in seen:
            seen.add(num)
            ordered.append(num)

    job_id = ticket.get('job_id')
    if job_id:
        try:
            job_data = store.job(job_id)
        except FactoryError:
            job_data = None
        if job_data:
            jp = store.job_pr(job_id)
            if jp and jp.get('url'):
                add_url(jp['url'])
            task_prs = store.task_prs(job_id)
            by_task = {}
            for pr in task_prs:
                if pr.get('url'):
                    by_task.setdefault(pr.get('task') or '', []).append(pr['url'])
            for tid in _ordered_task_ids(job_data.get('plan')):
                for url in by_task.pop(tid, []):
                    add_url(url)
            for urls in by_task.values():
                for url in urls:
                    add_url(url)
            for ev in store.events(job_id):
                if ev['kind'] in ('pr_opened', 'merged') and ev.get('detail'):
                    add_url(ev['detail'])

    raw_urls = list(ticket.get('pr_urls') or [])
    if ticket.get('pr_url'):
        raw_urls.insert(0, ticket['pr_url'])
    for url in raw_urls:
        add_url(url)
    return ordered


def _ticket_repo_and_project(factory, ticket):
    job_id = ticket.get('job_id')
    if job_id:
        try:
            job_data = factory.store.job(job_id)
            repo = (job_data.get('profile') or {}).get('repo')
            if repo and Path(repo).is_dir():
                return Path(repo).resolve(), job_data.get('project') or ticket.get('project_name') or Path(repo).name
        except FactoryError:
            pass
    raw_path = str(ticket.get('project_path') or '').strip()
    if raw_path:
        repo_root = _resolve_git_repo(raw_path)
        project = _ensure_project(factory, repo_root, preferred_name=ticket.get('project_name'))
        return repo_root, project
    raise FactoryError('Aucun projet Git associé à cette carte.')


def _sync_merge_ticket(factory, ticket, to_merge, merged_queued, errors, *, open_prs_cache=None):
    store = factory.store
    pr_numbers = _ticket_pr_numbers(store, ticket)
    if not pr_numbers:
        message = 'Aucune PR associée à fusionner.'
        if ticket.get('error') != message or not ticket.get('needs_attention'):
            ticket['needs_attention'] = True
            ticket['error'] = message
            _set_optional(ticket, 'progress', None)
            ticket['updated_at'] = _utc_now()
            errors.append({'ticket_id': ticket.get('id'), 'error': message})
        return

    try:
        repo_root, project = _ticket_repo_and_project(factory, ticket)
    except (FactoryError, OSError, ValueError) as exc:
        message = _clean_text(str(exc), limit=360) or 'Dépôt Git introuvable pour fusionner.'
        if ticket.get('error') != message or not ticket.get('needs_attention'):
            ticket['needs_attention'] = True
            ticket['error'] = message
            ticket['updated_at'] = _utc_now()
            errors.append({'ticket_id': ticket.get('id'), 'error': message})
        return

    _, slug = github_origin(repo_root)
    if not slug:
        message = 'Origine GitHub requise pour fusionner.'
        if ticket.get('error') != message or not ticket.get('needs_attention'):
            ticket['needs_attention'] = True
            ticket['error'] = message
            ticket['updated_at'] = _utc_now()
            errors.append({'ticket_id': ticket.get('id'), 'error': message})
        return

    entries = {row['number']: row for row in merge_queue.entries(store, slug)}
    merged_by_events = set()
    job_id = ticket.get('job_id')
    if job_id:
        try:
            for ev in store.events(job_id):
                if ev['kind'] in ('merged', 'task_pr_merged') and ev.get('detail'):
                    num = _extract_pr_number(ev['detail'])
                    if num is not None:
                        merged_by_events.add(num)
        except FactoryError:
            pass

    def is_merged(num):
        return num in merged_by_events or (num in entries and entries[num]['state'] == 'merged')

    if all(is_merged(num) for num in pr_numbers):
        ticket['status'] = 'done'
        ticket['progress'] = 'Fusionnée'
        ticket.pop('needs_attention', None)
        ticket.pop('error', None)
        ticket['updated_at'] = _utc_now()
        return

    ticket_paused = bool(ticket.get('paused')) or pause.is_paused(
        store,
        project,
        repo=repo_root,
        job_id=job_id,
    )
    resume_requested = bool(ticket.pop('resume_requested', None))
    if resume_requested:
        ticket.pop('paused', None)
        if job_id:
            pause.unpause_job(factory, job_id, dispatch=False, sync_kanban=False)
        ticket['updated_at'] = _utc_now()

    if ticket_paused and not resume_requested:
        if not job_id and pr_numbers:
            working_unlinked = [num for num in pr_numbers if num in entries and entries[num]['state'] == 'working']
            if working_unlinked:
                pause.stop_active(
                    store,
                    target_slug=slug,
                    target_pr_numbers=working_unlinked,
                    reason='Pause depuis le Kanban',
                )
                entries = {row['number']: row for row in merge_queue.entries(store, slug)}
            cancellable = [num for num in pr_numbers if num in entries and entries[num]['state'] in ('queued', 'blocked')]
            if cancellable:
                try:
                    merge_queue.cancel_prs(store, slug, cancellable)
                except FactoryError:
                    pass
        if ticket.get('progress') != 'En pause · Fusion':
            ticket['progress'] = 'En pause · Fusion'
            ticket['updated_at'] = _utc_now()
        return

    working = [num for num in pr_numbers if num in entries and entries[num]['state'] == 'working']
    queued = [num for num in pr_numbers if num in entries and entries[num]['state'] == 'queued']
    blocked = [num for num in pr_numbers if num in entries and entries[num]['state'] == 'blocked']
    missing = [num for num in pr_numbers if not is_merged(num) and num not in entries]
    retry_targets = list(missing)
    if resume_requested:
        for num in blocked:
            if num not in retry_targets:
                retry_targets.append(num)

    pr_publication_pending = False
    if job_id:
        try:
            job_data = store.job(job_id)
        except FactoryError:
            job_data = None
        if job_data is not None:
            pr_publication_pending = _job_pr_publication_pending(store, job_data)

    if retry_targets:
        if pr_publication_pending:
            if not working and not queued:
                label = 'Publication PR en cours…'
                before = (ticket.get('progress'), ticket.get('needs_attention'), ticket.get('error'))
                ticket['progress'] = label
                ticket.pop('needs_attention', None)
                ticket.pop('error', None)
                if before != (label, None, None):
                    ticket['updated_at'] = _utc_now()
            return
        try:
            cache_key = slug.casefold()
            if open_prs_cache is not None and cache_key in open_prs_cache:
                open_prs = open_prs_cache[cache_key]
            else:
                open_prs = {pr['number']: pr for pr in pull_inbox.list_open(repo_root, slug)}
                if open_prs_cache is not None:
                    open_prs_cache[cache_key] = open_prs
            to_enqueue = []
            for num in retry_targets:
                if num in open_prs:
                    to_enqueue.append(open_prs[num])
                else:
                    pr_data = pull_inbox.api(repo_root, f'repos/{slug}/pulls/{num}')
                    if pr_data.get('merged'):
                        merged_by_events.add(num)
                    else:
                        raise FactoryError(f'La PR #{num} est fermée ou introuvable.')
            if not to_enqueue and all(is_merged(num) for num in pr_numbers):
                ticket['status'] = 'done'
                ticket['progress'] = 'Fusionnée'
                ticket.pop('needs_attention', None)
                ticket.pop('error', None)
                ticket['updated_at'] = _utc_now()
                return
            if to_enqueue:
                merger_cfg = providers.role_config(store, 'merger')
                merge_queue.enqueue(
                    store,
                    slug,
                    to_enqueue,
                    'agent',
                    merger_cfg['provider'],
                    project,
                    effort=merger_cfg['effort'],
                    model=merger_cfg['model'],
                )
                for pr in to_enqueue:
                    merged_queued.append({'ticket_id': ticket.get('id'), 'pr': pr['number'], 'slug': slug})
                entries = {row['number']: row for row in merge_queue.entries(store, slug)}
                working = [num for num in pr_numbers if num in entries and entries[num]['state'] == 'working']
                queued = [num for num in pr_numbers if num in entries and entries[num]['state'] == 'queued']
                blocked = [num for num in pr_numbers if num in entries and entries[num]['state'] == 'blocked']
        except (FactoryError, OSError, ValueError) as exc:
            message = _clean_text(str(exc), limit=360) or 'Impossible de préparer la fusion.'
            if ticket.get('error') != message or not ticket.get('needs_attention'):
                ticket['needs_attention'] = True
                ticket['error'] = message
                ticket['updated_at'] = _utc_now()
                errors.append({'ticket_id': ticket.get('id'), 'error': message})
            return

    if working or queued:
        target_num = working[0] if working else queued[0]
        label = f'Fusion en cours · PR #{target_num}' if working else f'Fusion en file · PR #{target_num}'
        if working and str(ticket.get('review_feedback') or '').strip():
            label = f'{label} · Retour en file'
        before = (ticket.get('progress'), ticket.get('needs_attention'), ticket.get('error'))
        ticket['progress'] = label
        ticket.pop('needs_attention', None)
        ticket.pop('error', None)
        if before != (label, None, None):
            ticket['updated_at'] = _utc_now()
        merge_key = (str(repo_root), slug)
        if not pr_publication_pending and merge_key not in to_merge and not lock_held(merge_queue.directory(store, slug) / 'lock'):
            to_merge.append(merge_key)
    elif blocked:
        from . import unblocker

        unblock_label = unblocker.active_label_for_job(store, job_id) if job_id else None
        if unblock_label:
            before = (ticket.get('progress'), ticket.get('needs_attention'), ticket.get('error'))
            ticket['progress'] = unblock_label
            ticket.pop('needs_attention', None)
            ticket.pop('error', None)
            if before != (unblock_label, None, None):
                ticket['updated_at'] = _utc_now()
            return
        row = entries[blocked[0]]
        raw_detail = row.get('detail') or f"Fusion bloquée · PR #{blocked[0]}"
        message = _clean_text(raw_detail, limit=360) or f"Fusion bloquée · PR #{blocked[0]}"
        if job_id:
            esc_notice = unblocker.card_notice(store, job_id, 'merge_blocked', raw_detail)
            if esc_notice:
                message = _clean_text(esc_notice, limit=360) or message
        if ticket.get('error') != message or not ticket.get('needs_attention') or ticket.get('progress') != 'Fusion bloquée':
            ticket['needs_attention'] = True
            ticket['error'] = message
            ticket['progress'] = 'Fusion bloquée'
            ticket['updated_at'] = _utc_now()


def _has_working_merge(factory, ticket):
    pr_numbers = _ticket_pr_numbers(factory.store, ticket)
    if not pr_numbers:
        return False
    try:
        repo_root, _ = _ticket_repo_and_project(factory, ticket)
    except (FactoryError, OSError, ValueError):
        return False
    _, slug = github_origin(repo_root)
    if not slug:
        return False
    entries = {row['number']: row for row in merge_queue.entries(factory.store, slug)}
    return any(num in entries and entries[num]['state'] == 'working' for num in pr_numbers)


def _cleanup_abandoned_blocked_merges(factory, ticket):
    if ticket.get('status') in ('merge', 'done'):
        return
    pr_numbers = _ticket_pr_numbers(factory.store, ticket)
    if not pr_numbers:
        return
    try:
        repo_root, _ = _ticket_repo_and_project(factory, ticket)
    except (FactoryError, OSError, ValueError):
        return
    _, slug = github_origin(repo_root)
    if not slug:
        return
    entries = {row['number']: row for row in merge_queue.entries(factory.store, slug)}
    blocked = [num for num in pr_numbers if num in entries and entries[num]['state'] == 'blocked']
    if blocked:
        try:
            merge_queue.cancel_prs(factory.store, slug, blocked)
        except FactoryError:
            pass


def _ticket_project_paused(store, ticket):
    if pause.is_all_paused(store):
        return True
    job_id = ticket.get('job_id')
    if job_id:
        try:
            job_data = store.job(job_id)
            return pause.is_paused(
                store,
                job_data.get('project'),
                repo=(job_data.get('profile') or {}).get('repo'),
            )
        except FactoryError:
            pass
    return pause.is_paused(
        store,
        ticket.get('project_name'),
        repo=ticket.get('project_path'),
    )


def _normalize_board_pause(store, raw):
    if not isinstance(raw, dict):
        return {'all': False, 'projects': []}
    paused_all = bool(raw.get('all', False))
    items = []
    seen = set()
    raw_projects = raw.get('projects')
    if isinstance(raw_projects, list):
        for entry in raw_projects:
            if isinstance(entry, str):
                raw_name, raw_path = entry.strip(), ''
            elif isinstance(entry, dict):
                raw_name = str(entry.get('name') or '').strip()
                raw_path = str(entry.get('path') or '').strip()
            else:
                continue
            if not raw_name and not raw_path:
                continue
            try:
                resolved_name, resolved_repo = pause._resolve_or_name(store, raw_name or None, repo=raw_path or None)
            except FactoryError:
                resolved_name = raw_name or Path(raw_path).name
                resolved_repo = pause._norm_path(raw_path) or ''
            dedupe_key = resolved_repo.casefold() if resolved_repo else resolved_name.casefold()
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            item = {'name': resolved_name}
            if resolved_repo:
                item['path'] = resolved_repo
            items.append(item)
    items.sort(key=lambda row: (row['name'].casefold(), row.get('path', '').casefold()))
    return {'all': paused_all, 'projects': items}


def _canonical_pause_key(state):
    if not isinstance(state, dict):
        return ''
    entries = []
    for item in state.get('projects') or []:
        if not isinstance(item, dict):
            continue
        entries.append((str(item.get('name') or '').casefold(), str(item.get('path') or '').casefold()))
    entries.sort()
    return json.dumps({'all': bool(state.get('all', False)), 'projects': entries}, sort_keys=True)


def _write_board_pause(doc, sf_state):
    has_existing = isinstance(doc.get('pause'), dict)
    if not has_existing and not sf_state['all'] and not sf_state['projects']:
        return
    existing = doc.get('pause') if has_existing else {}
    same_shape = (
        has_existing
        and bool(existing.get('all', False)) == bool(sf_state['all'])
        and existing.get('projects') == sf_state['projects']
    )
    if same_shape:
        return
    doc['pause'] = {
        'all': bool(sf_state['all']),
        'projects': sf_state['projects'],
        'updated_at': _utc_now(),
    }


def _apply_board_pause_to_sf(factory, sf_state, board_state):
    if board_state['all'] and not sf_state['all']:
        pause.pause_all(factory, reason='Pause depuis le Kanban', stop=True, sync_kanban=False)
    elif not board_state['all'] and sf_state['all']:
        pause.unpause_all(factory, clear_projects=False, dispatch=False)

    def _entry_key(item):
        path = str(item.get('path') or '').strip().casefold()
        return f'path:{path}' if path else f"name:{str(item.get('name') or '').strip().casefold()}"

    sf_by_key = {_entry_key(item): item for item in sf_state['projects']}
    board_by_key = {_entry_key(item): item for item in board_state['projects']}

    for key, item in board_by_key.items():
        if key not in sf_by_key:
            pause.pause_project_ref(
                factory,
                item.get('name'),
                repo=item.get('path'),
                reason='Pause depuis le Kanban',
                stop=True,
                sync_kanban=False,
            )
    for key, item in sf_by_key.items():
        if key not in board_by_key:
            pause.unpause_project_ref(
                factory,
                item.get('name'),
                repo=item.get('path'),
                dispatch=False,
            )


def _sync_pause_state(factory, doc):
    store = factory.store
    sf_state = pause.board_payload(store)
    has_board_pause = isinstance(doc.get('pause'), dict)
    board_state = _normalize_board_pause(store, doc.get('pause'))

    raw_last = _setting(store, KEY_PAUSE_SNAPSHOT)
    last_synced = None
    if raw_last:
        try:
            parsed = json.loads(raw_last)
            if isinstance(parsed, dict):
                last_synced = parsed
        except ValueError:
            last_synced = None

    sf_key = _canonical_pause_key(sf_state)
    board_key = _canonical_pause_key(board_state)
    last_key = _canonical_pause_key(last_synced) if last_synced is not None else None

    if not has_board_pause:
        _write_board_pause(doc, sf_state)
    elif last_key is None:
        if (board_state['all'] or board_state['projects']) and not (sf_state['all'] or sf_state['projects']):
            _apply_board_pause_to_sf(factory, sf_state, board_state)
            sf_state = pause.board_payload(store)
            _write_board_pause(doc, sf_state)
        else:
            _write_board_pause(doc, sf_state)
    elif sf_key != last_key:
        _write_board_pause(doc, sf_state)
    elif board_key != last_key:
        _apply_board_pause_to_sf(factory, sf_state, board_state)
        sf_state = pause.board_payload(store)
        _write_board_pause(doc, sf_state)

    _set_setting(store, KEY_PAUSE_SNAPSHOT, json.dumps(sf_state, ensure_ascii=False, sort_keys=True))


def _normalize_board_auto_merge(store, raw):
    if not isinstance(raw, dict):
        return {'all': False, 'projects': []}
    enabled_all = bool(raw.get('all', False))
    items = []
    seen = set()
    raw_projects = raw.get('projects')
    if isinstance(raw_projects, list):
        for entry in raw_projects:
            if isinstance(entry, str):
                raw_name, raw_path = entry.strip(), ''
            elif isinstance(entry, dict):
                raw_name = str(entry.get('name') or '').strip()
                raw_path = str(entry.get('path') or '').strip()
            else:
                continue
            if not raw_name and not raw_path:
                continue
            try:
                resolved_name, resolved_repo = auto_merge._resolve_or_name(store, raw_name or None, repo=raw_path or None)
            except FactoryError:
                resolved_name = raw_name or Path(raw_path).name
                resolved_repo = auto_merge._norm_path(raw_path) or ''
            dedupe_key = resolved_repo.casefold() if resolved_repo else resolved_name.casefold()
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            item = {'name': resolved_name}
            if resolved_repo:
                item['path'] = resolved_repo
            items.append(item)
    items.sort(key=lambda row: (row['name'].casefold(), row.get('path', '').casefold()))
    return {'all': enabled_all, 'projects': items}


def _write_board_auto_merge(doc, sf_state):
    has_existing = isinstance(doc.get('auto_merge'), dict)
    if not has_existing and not sf_state['all'] and not sf_state['projects']:
        return
    existing = doc.get('auto_merge') if has_existing else {}
    same_shape = (
        has_existing
        and bool(existing.get('all', False)) == bool(sf_state['all'])
        and existing.get('projects') == sf_state['projects']
    )
    if same_shape:
        return
    doc['auto_merge'] = {
        'all': bool(sf_state['all']),
        'projects': sf_state['projects'],
        'updated_at': _utc_now(),
    }


def _apply_board_auto_merge_to_sf(factory, sf_state, board_state):
    if board_state['all'] and not sf_state['all']:
        auto_merge.enable_all(factory, dispatch=False, sync_kanban=False)
    elif not board_state['all'] and sf_state['all']:
        auto_merge.disable_all(factory, clear_projects=False, sync_kanban=False)

    def _entry_key(item):
        path = str(item.get('path') or '').strip().casefold()
        return f'path:{path}' if path else f"name:{str(item.get('name') or '').strip().casefold()}"

    sf_by_key = {_entry_key(item): item for item in sf_state['projects']}
    board_by_key = {_entry_key(item): item for item in board_state['projects']}

    for key, item in board_by_key.items():
        if key not in sf_by_key:
            auto_merge.enable_project_ref(
                factory,
                item.get('name'),
                repo=item.get('path'),
                dispatch=False,
                sync_kanban=False,
            )
    for key, item in sf_by_key.items():
        if key not in board_by_key:
            auto_merge.disable_project_ref(
                factory,
                item.get('name'),
                repo=item.get('path'),
                sync_kanban=False,
            )


def _sync_auto_merge_state(factory, doc):
    store = factory.store
    sf_state = auto_merge.board_payload(store)
    has_board_auto = isinstance(doc.get('auto_merge'), dict)
    board_state = _normalize_board_auto_merge(store, doc.get('auto_merge'))

    raw_last = _setting(store, KEY_AUTO_MERGE_SNAPSHOT)
    last_synced = None
    if raw_last:
        try:
            parsed = json.loads(raw_last)
            if isinstance(parsed, dict):
                last_synced = parsed
        except ValueError:
            last_synced = None

    sf_key = _canonical_pause_key(sf_state)
    board_key = _canonical_pause_key(board_state)
    last_key = _canonical_pause_key(last_synced) if last_synced is not None else None

    if not has_board_auto:
        _write_board_auto_merge(doc, sf_state)
    elif last_key is None:
        if (board_state['all'] or board_state['projects']) and not (sf_state['all'] or sf_state['projects']):
            _apply_board_auto_merge_to_sf(factory, sf_state, board_state)
            sf_state = auto_merge.board_payload(store)
            _write_board_auto_merge(doc, sf_state)
        else:
            _write_board_auto_merge(doc, sf_state)
    elif sf_key != last_key:
        _write_board_auto_merge(doc, sf_state)
    elif board_key != last_key:
        _apply_board_auto_merge_to_sf(factory, sf_state, board_state)
        sf_state = auto_merge.board_payload(store)
        _write_board_auto_merge(doc, sf_state)

    _set_setting(store, KEY_AUTO_MERGE_SNAPSHOT, json.dumps(sf_state, ensure_ascii=False, sort_keys=True))


def _sync_ticket_pause_state(factory, doc):
    store = factory.store
    tickets = doc.get('tickets') or []
    sf_paused = set(pause.status(store).get('jobs', {}).keys())

    raw_last = _setting(store, KEY_PAUSE_JOBS_SNAPSHOT)
    last_synced = set()
    if raw_last:
        try:
            parsed = json.loads(raw_last)
            if isinstance(parsed, list):
                last_synced = {str(item).strip() for item in parsed if str(item).strip()}
        except ValueError:
            last_synced = set()

    for ticket in tickets:
        if not isinstance(ticket, dict):
            continue
        if 'paused' in ticket and not bool(ticket.get('paused')):
            ticket.pop('paused', None)
        job_id = str(ticket.get('job_id') or '').strip()
        if not job_id:
            continue
        in_board = bool(ticket.get('paused'))
        in_sf = job_id in sf_paused
        in_last = job_id in last_synced

        if in_board == in_sf:
            continue
        if in_sf != in_last:
            _set_optional(ticket, 'paused', True if in_sf else None)
            ticket['updated_at'] = _utc_now()
        else:
            if in_board:
                try:
                    pause.pause_job(
                        factory,
                        job_id,
                        reason='Pause depuis le Kanban',
                        stop=True,
                        sync_kanban=False,
                        pr_numbers=_ticket_pr_numbers(store, ticket),
                    )
                except FactoryError:
                    pass
            else:
                try:
                    pause.unpause_job(factory, job_id, dispatch=False, sync_kanban=False)
                except FactoryError:
                    pass

    updated_sf_paused = sorted(pause.status(store).get('jobs', {}).keys())
    _set_setting(store, KEY_PAUSE_JOBS_SNAPSHOT, json.dumps(updated_sf_paused, ensure_ascii=False))


def _retarget_mismatched_tickets(factory, tickets):
    store = factory.store
    retargeted = []
    for ticket in tickets:
        if not isinstance(ticket, dict):
            continue
        if str(ticket.get('status') or '') == 'done':
            continue
        job_id = str(ticket.get('job_id') or '').strip()
        raw_project_path = str(ticket.get('project_path') or '').strip()
        if not job_id or not raw_project_path:
            continue
        try:
            job_data = store.job(job_id)
        except FactoryError:
            continue
        if job_data['state'] in ('merged', 'cancelled'):
            continue
        job_repo_raw = str((job_data.get('profile') or {}).get('repo') or '').strip()
        if not job_repo_raw:
            continue
        try:
            ticket_repo = _resolve_git_repo(raw_project_path)
            job_repo = Path(job_repo_raw).expanduser().resolve()
        except (FactoryError, OSError, ValueError):
            continue
        if ticket_repo == job_repo:
            continue

        pr_numbers = _ticket_pr_numbers(store, ticket)
        pause.stop_active(
            store,
            job_id=job_id,
            reason='Projet modifié depuis le Kanban.',
            target_pr_numbers=pr_numbers,
        )
        pause.unpause_job(factory, job_id, dispatch=False, sync_kanban=False)
        old_source = str(job_data.get('source') or '')
        archived_source = (
            f'retargeted:{old_source}:{job_id[:8]}'
            if not old_source.startswith('retargeted:')
            else old_source
        )
        detail = f'Projet modifié depuis le Kanban ({job_repo.name} -> {ticket_repo.name}).'
        feedback = f'Déplacée vers {ticket_repo.name} depuis le Kanban.'
        try:
            with store.claim(job_id):
                store.record(job_id, 'cancelled', detail, state='cancelled', feedback=feedback)
        except Exception:
            try:
                store.record(job_id, 'cancelled', detail, state='cancelled', feedback=feedback)
            except Exception:
                pass
        with store.connection() as db:
            db.execute('UPDATE jobs SET source=? WHERE id=?', (archived_source, job_id))
            db.execute('UPDATE signals SET source=? WHERE job=?', (archived_source, job_id))
        _delete_link(store, job_id)

        ticket.pop('job_id', None)
        ticket.pop('branch', None)
        ticket.pop('pr_url', None)
        ticket.pop('pr_urls', None)
        ticket.pop('needs_attention', None)
        ticket.pop('error', None)
        ticket.pop('review_feedback', None)
        if ticket.get('status') in ('in_progress', 'review', 'merge'):
            ticket['status'] = 'todo'
        if ticket.get('paused'):
            ticket['progress'] = 'En pause'
        else:
            ticket.pop('progress', None)
        ticket['updated_at'] = _utc_now()
        retargeted.append({'ticket_id': ticket.get('id'), 'old_job_id': job_id, 'new_repo': str(ticket_repo)})
    return retargeted


def _auto_promote_full_auto_ideas(
    factory,
    tickets,
    *,
    trigger,
    max_parallel,
    max_parallel_per_project,
    pre_launched=(),
):
    store = factory.store
    if not full_auto.status(store)['projects']:
        return []
    if pause.is_all_paused(store):
        return []

    from . import ideas

    by_name = {}
    by_repo = {}
    for proj_name, profile in store.list_projects():
        repo_norm = full_auto._norm_path(profile.get('repo')) or ''
        by_name[proj_name.casefold()] = (proj_name, repo_norm)
        if repo_norm:
            by_repo[repo_norm] = (proj_name, repo_norm)

    def _resolve_registered(ticket):
        raw_path = str(ticket.get('project_path') or '').strip()
        if raw_path:
            norm = full_auto._norm_path(raw_path)
            if norm and norm in by_repo:
                return by_repo[norm]
            try:
                root = str(_resolve_git_repo(raw_path))
                if root in by_repo:
                    return by_repo[root]
            except (FactoryError, OSError, ValueError):
                pass
        raw_name = str(ticket.get('project_name') or '').strip()
        if raw_name and raw_name.casefold() in by_name:
            return by_name[raw_name.casefold()]
        return None, ''

    running_ids = set(_running_controllers(store)) | set(pre_launched)
    active_total = set()
    active_by_project = {}
    jobs_by_id = {row['id']: row for row in store.list()}
    for jid in running_ids:
        row = jobs_by_id.get(jid)
        if row:
            key = f'job:{jid}'
            active_total.add(key)
            active_by_project.setdefault(str(row['project']).casefold(), set()).add(key)

    for ticket in tickets:
        if not isinstance(ticket, dict) or ticket.get('paused'):
            continue
        jid = str(ticket.get('job_id') or '').strip()
        if jid:
            try:
                job_data = store.job(jid)
            except FactoryError:
                continue
            if job_data['state'] in ('queued', 'running', 'retry', 'design_resume', 'verify_resume'):
                if not pause.is_paused(
                    store,
                    job_data['project'],
                    repo=(job_data.get('profile') or {}).get('repo'),
                    job_id=jid,
                ):
                    key = f'job:{jid}'
                    active_total.add(key)
                    active_by_project.setdefault(str(job_data['project']).casefold(), set()).add(key)
            continue
        status = str(ticket.get('status') or '')
        if status in ('todo', 'in_progress') and not ticket.get('needs_attention') and not ticket.get('error'):
            if _ticket_project_paused(store, ticket):
                continue
            proj_name, _ = _resolve_registered(ticket)
            if proj_name:
                tid = str(ticket.get('id') or '').strip()
                if tid:
                    key = f'ticket:{tid}'
                    active_total.add(key)
                    active_by_project.setdefault(proj_name.casefold(), set()).add(key)

    pending_refinements = {tid.lower() for tid in ideas.pending_refinements(store, tickets)}
    project_cap = max_parallel_per_project if max_parallel_per_project > 0 else max_parallel
    promoted = []

    for ticket in tickets:
        if len(active_total) >= max_parallel:
            break
        if not isinstance(ticket, dict):
            continue
        if str(ticket.get('status') or '') != 'ideas':
            continue
        if ticket.get('job_id') or ticket.get('paused') or ticket.get('needs_attention') or ticket.get('error'):
            continue
        tid = str(ticket.get('id') or '').strip()
        if not tid:
            continue
        if str(ticket.get('review_feedback') or '').strip():
            continue
        if (
            tid.lower() in pending_refinements
            or ticket.get('progress') == ideas.REFINING_PROGRESS
            or ideas.is_refining(store, tid)
        ):
            continue
        if not ticket_request(ticket):
            continue
        proj_name, proj_repo = _resolve_registered(ticket)
        if not proj_name:
            continue
        if not full_auto.is_enabled(store, proj_name, repo=proj_repo):
            continue
        if pause.is_paused(store, proj_name, repo=proj_repo):
            continue
        pkey = proj_name.casefold()
        proj_active = active_by_project.setdefault(pkey, set())
        if len(proj_active) >= project_cap:
            continue

        ticket['status'] = trigger
        ticket['progress'] = 'Full-auto · Promotion en tâche'
        ticket['updated_at'] = _utc_now()
        key = f'ticket:{tid}'
        active_total.add(key)
        proj_active.add(key)
        promoted.append({'ticket_id': tid, 'project': proj_name})

    return promoted


def sync_board(
    factory,
    *,
    kanban_file=None,
    launch=True,
    max_parallel=None,
    trigger_status=None,
    launcher=None,
    merge_launcher=None,
    ideas_launcher=None,
    refine_idea_launcher=None,
    unblock_launcher=None,
    publish_pr_launcher=None,
    qa_launcher=None,
    _allow_repass=True,
    _already_launched=None,
    _open_prs_cache=None,
):
    store = factory.store
    cfg = config(store)
    path = configured_file(store, kanban_file)
    if path is None:
        path = DEFAULT_KANBAN_FILE.resolve()
    limit = max_parallel if max_parallel is not None else cfg['max_parallel']
    if limit < 1:
        raise FactoryError('--max-parallel doit être positif')
    trigger = trigger_status if trigger_status is not None else cfg['trigger_status']
    if trigger not in TRIGGER_STATUSES:
        raise FactoryError(f'colonne déclencheuse invalide : {trigger}')

    trigger_statuses = _eligible_trigger_statuses(trigger)
    submitted = []
    resumed = []
    revised = []
    noted = []
    launched = []
    merged_queued = []
    merges_launched = []
    ideas_launched = []
    ideas_refined = []
    ideas_promoted = []
    issues_imported = []
    unblocks_launched = []
    qa_launched = []
    errors = []
    to_launch = []
    to_merge = []
    to_generate_ideas = []
    to_refine_ideas = []
    to_unblock = []
    to_publish_pr = []
    to_qa = []
    feedback_error_ids = set()
    open_prs_cache = _open_prs_cache if _open_prs_cache is not None else {}
    pre_launched = set(_already_launched or ())
    wrote = False
    concurrent_change = False

    with _board_lock(store):
        _SYNCING.active = True
        try:
            doc = read_board(path)
            base_doc = copy.deepcopy(doc)
            tickets = doc['tickets']
            _sync_pause_state(factory, doc)
            _sync_auto_merge_state(factory, doc)
            _retarget_mismatched_tickets(factory, tickets)
            _sync_ticket_pause_state(factory, doc)

            # Step A-1: Import enabled GitHub issues (label-filtered, deduplicated) and reconcile PR comments
            from . import issues as gh_issues

            issues_imported.extend(gh_issues.sync_board_issues(factory, tickets, errors=errors))

            # Step A0: In full-auto mode, promote pending ideas into trigger status up to project capacity
            if launch:
                ideas_promoted.extend(
                    _auto_promote_full_auto_ideas(
                        factory,
                        tickets,
                        trigger=trigger,
                        max_parallel=limit,
                        max_parallel_per_project=int(cfg.get('max_parallel_per_project') or 0),
                        pre_launched=pre_launched,
                    )
                )

            # Step A: Ingest new tickets linked to a project
            for ticket in tickets:
                if not isinstance(ticket, dict):
                    continue
                ticket_id = str(ticket.get('id') or '').strip()
                if not ticket_id:
                    continue
                status = str(ticket.get('status') or 'todo')
                raw_project_path = str(ticket.get('project_path') or '').strip()
                if ticket.get('job_id'):
                    continue

                existing_link = _link_for_ticket(store, ticket_id)
                if existing_link is not None:
                    ticket['job_id'] = existing_link['job']
                    ticket['updated_at'] = _utc_now()
                    continue

                if status not in trigger_statuses or not raw_project_path:
                    continue

                if ticket.get('resume_requested'):
                    ticket.pop('resume_requested', None)
                    ticket.pop('paused', None)
                    ticket.pop('needs_attention', None)
                    ticket.pop('error', None)
                    _clear_error_record(store, ticket_id)
                    ticket['updated_at'] = _utc_now()

                if bool(ticket.get('paused')) or _ticket_project_paused(store, ticket):
                    if ticket.get('progress') != 'En pause':
                        ticket['progress'] = 'En pause'
                        ticket['updated_at'] = _utc_now()
                    continue

                last_err_path = _error_record(store, ticket_id)
                if (
                    last_err_path is not None
                    and last_err_path == raw_project_path
                    and (ticket.get('needs_attention') or ticket.get('error'))
                ):
                    continue

                request = ticket_request(ticket)
                if not request:
                    continue

                try:
                    repo_root = _resolve_git_repo(raw_project_path)
                    project = _ensure_project(factory, repo_root, preferred_name=ticket.get('project_name'))
                    job_id = factory.submit(project, request, source=f'mimpli:{ticket_id}')
                except (FactoryError, OSError, ValueError) as exc:
                    message = _clean_text(str(exc), limit=360) or 'Impossible de lancer SoftwareFactory'
                    _save_error_record(store, ticket_id, raw_project_path)
                    ticket['needs_attention'] = True
                    ticket['error'] = message
                    ticket['updated_at'] = _utc_now()
                    errors.append({'ticket_id': ticket_id, 'error': message})
                    continue

                _clear_error_record(store, ticket_id)
                _save_link(store, job_id, ticket_id, 'kanban')
                gh_issues.bind_ticket_job(store, ticket_id, job_id)
                ticket['job_id'] = job_id
                ticket.pop('needs_attention', None)
                ticket.pop('error', None)
                ticket.pop('review_feedback', None)
                if not ticket.get('project_name'):
                    ticket['project_name'] = project
                ticket['updated_at'] = _utc_now()
                submitted.append({'ticket_id': ticket_id, 'job_id': job_id, 'project': project})

            # Step B: Detect user-driven feedback (Review changes / clarify reply / pre-run notes) and drag-to-Todo retries
            for ticket in tickets:
                if not isinstance(ticket, dict):
                    continue
                job_id = ticket.get('job_id')
                if not job_id:
                    continue
                if job_id in feedback_error_ids or job_id in to_publish_pr:
                    continue
                try:
                    job_data = store.job(job_id)
                except FactoryError:
                    continue
                live = controller_present(store.home, job_id)
                raw_feedback = str(ticket.get('review_feedback') or '').strip()
                if raw_feedback:
                    if live or _has_working_merge(factory, ticket):
                        continue
                    ticket.pop('review_feedback', None)
                    ticket['updated_at'] = _utc_now()
                    try:
                        if job_data['state'] == 'clarify':
                            factory.answer(job_id, raw_feedback)
                            revised.append(job_id)
                        elif job_data['state'] in ('queued', 'retry', 'design_resume', 'verify_resume'):
                            factory.add_note(job_id, raw_feedback)
                            noted.append(job_id)
                        elif job_data['state'] in ('verified', 'approved', 'pr_opened', 'failed'):
                            factory.revise(job_id, raw_feedback)
                            revised.append(job_id)
                        elif job_data['state'] == 'running':
                            store.record(
                                job_id,
                                'revision_requested',
                                raw_feedback,
                                state='retry',
                                feedback=raw_feedback,
                            )
                            revised.append(job_id)
                        else:
                            raise FactoryError(
                                'PR déjà fusionnée — créer une nouvelle carte.'
                                if job_data['state'] == 'merged'
                                else f"Impossible d’appliquer un retour dans l’état {job_data['state']}."
                            )
                        ticket.pop('needs_attention', None)
                        ticket.pop('error', None)
                    except FactoryError as exc:
                        message = _clean_text(str(exc), limit=360) or 'Impossible de lancer la correction'
                        ticket['needs_attention'] = True
                        ticket['error'] = message
                        feedback_error_ids.add(job_id)
                        errors.append({'ticket_id': ticket.get('id'), 'job_id': job_id, 'error': message})
                    continue
                resume_requested = bool(ticket.get('resume_requested')) and ticket.get('status') != 'merge'
                if resume_requested:
                    ticket.pop('resume_requested', None)
                    ticket['updated_at'] = _utc_now()
                    if live or _has_working_merge(factory, ticket):
                        continue
                    ticket.pop('paused', None)
                    pause.unpause_job(factory, job_id, dispatch=False, sync_kanban=False)
                    ticket.pop('needs_attention', None)
                    ticket.pop('error', None)
                    if job_data['state'] == 'failed':
                        try:
                            factory.resume(job_id)
                            resumed.append(job_id)
                        except FactoryError as exc:
                            message = _clean_text(str(exc), limit=360) or 'Impossible de reprendre la tâche'
                            ticket['needs_attention'] = True
                            ticket['error'] = message
                            feedback_error_ids.add(job_id)
                            errors.append({'ticket_id': ticket.get('id'), 'job_id': job_id, 'error': message})
                    elif job_data['state'] == 'running':
                        profile = dict(job_data['profile'])
                        profile['attempts'] = max(int(profile.get('attempts', 2)), int(job_data['attempt']) + 1)
                        store.record(
                            job_id,
                            'resumed',
                            'Reprise demandée depuis le Kanban.',
                            state='retry',
                            profile=json.dumps(profile),
                            feedback='Tentative interrompue. Examiner le candidat disponible.',
                        )
                        resumed.append(job_id)
                    elif job_data['state'] in ('queued', 'retry', 'design_resume', 'verify_resume'):
                        resumed.append(job_id)
                    elif job_data['state'] in ('verified', 'approved', 'pr_opened'):
                        jp = store.job_pr(job_id)
                        failed_task_prs = [pr for pr in store.task_prs(job_id) if pr.get('state') == 'error']
                        if (jp and jp.get('state') == 'error') or failed_task_prs:
                            ticket['progress'] = 'Publication de la PR…'
                            to_publish_pr.append(job_id)
                            resumed.append(job_id)
                    continue

                task_paused = bool(ticket.get('paused')) or pause.is_paused(
                    store,
                    job_data['project'],
                    repo=(job_data.get('profile') or {}).get('repo'),
                    job_id=job_id,
                )
                if not task_paused and _needs_resume_from_kanban(ticket, job_data, live):
                    if job_data['state'] == 'failed':
                        try:
                            factory.resume(job_id)
                            resumed.append(job_id)
                        except FactoryError as exc:
                            errors.append({'ticket_id': ticket.get('id'), 'job_id': job_id, 'error': str(exc)})
                    else:
                        profile = dict(job_data['profile'])
                        profile['attempts'] = max(int(profile.get('attempts', 2)), int(job_data['attempt']) + 1)
                        store.record(
                            job_id,
                            'resumed',
                            'Reprise demandée depuis le Kanban.',
                            state='retry',
                            profile=json.dumps(profile),
                            feedback='Tentative interrompue. Examiner le candidat disponible.',
                        )
                        resumed.append(job_id)

            # Step C & D: Sync ticket status + schedule runnable jobs up to max_parallel (and per-project cap)
            running_ids = set(_running_controllers(store)) | pre_launched
            running_count = len(running_ids)
            running_by_project = {}
            for row in store.list():
                if row['id'] in running_ids:
                    key_proj = str(row['project']).casefold()
                    running_by_project[key_proj] = running_by_project.get(key_proj, 0) + 1
            per_project_limit = int(cfg.get('max_parallel_per_project') or 0)
            resumed_set = set(resumed) | set(revised)

            for ticket in tickets:
                if not isinstance(ticket, dict):
                    continue
                job_id = ticket.get('job_id')
                if not job_id:
                    continue
                if job_id in feedback_error_ids or job_id in to_publish_pr:
                    continue
                try:
                    job_data = store.job(job_id)
                except FactoryError:
                    continue

                ticket_id = str(ticket.get('id') or '')
                link = _link_for_job(store, job_id)
                if link is None and ticket_id:
                    origin = 'kanban' if str(job_data.get('source') or '').startswith('mimpli:') else 'sf'
                    _save_link(store, job_id, ticket_id, origin)
                    link = {'job': job_id, 'ticket_id': ticket_id, 'origin': origin}

                live = job_id in running_ids
                task_paused = bool(ticket.get('paused')) or pause.is_paused(
                    store,
                    job_data['project'],
                    repo=(job_data.get('profile') or {}).get('repo'),
                    job_id=job_id,
                )
                should_launch = (
                    launch
                    and not task_paused
                    and job_id not in to_launch
                    and (
                        job_id in resumed_set
                        or _should_auto_dispatch(ticket, job_data, link, live)
                    )
                )

                proj_key = str(job_data['project']).casefold()
                proj_running = running_by_project.get(proj_key, 0)
                under_project_cap = per_project_limit <= 0 or proj_running < per_project_limit

                if should_launch and running_count < limit and under_project_cap:
                    running_count += 1
                    running_by_project[proj_key] = proj_running + 1
                    to_launch.append(job_id)
                    projection = job_projection(store, job_data, running_count=running_count)
                    projection['status'] = 'in_progress'
                    projection['progress'] = 'Démarrage…'
                    projection['needs_attention'] = False
                    projection['error'] = None
                    _apply_projection(ticket, job_data, projection, force_status='in_progress')
                elif should_launch:
                    projection = job_projection(store, job_data, running_count=running_count)
                    projection['status'] = 'todo'
                    if not under_project_cap:
                        projection['progress'] = f"En file ({proj_running}/{per_project_limit} sur {job_data['project']})"
                    else:
                        projection['progress'] = f'En file ({running_count} en cours)'
                    projection['needs_attention'] = False
                    projection['error'] = None
                    _apply_projection(ticket, job_data, projection, force_status='todo')
                else:
                    projection = job_projection(
                        store,
                        job_data,
                        running_count=running_count,
                        ticket_paused=bool(ticket.get('paused')),
                    )
                    if live and str(ticket.get('review_feedback') or '').strip():
                        base_progress = projection.get('progress') or 'En cours'
                        projection['progress'] = _clean_text(f'{base_progress} · Retour en file', limit=140)
                    current_status = ticket.get('status')
                    keep_status = None
                    if task_paused and not live:
                        if current_status == 'in_progress' and job_data['state'] == 'queued':
                            keep_status = 'in_progress'
                        elif current_status in ('todo', 'ideas') and job_data['state'] in (
                            'retry',
                            'design_resume',
                            'verify_resume',
                        ):
                            keep_status = current_status
                    _apply_projection(ticket, job_data, projection, force_status=keep_status)

            # Step E: Handle Merge column (enqueue & track merger agent) and clean up abandoned blocked merges
            for ticket in tickets:
                if not isinstance(ticket, dict):
                    continue
                status = str(ticket.get('status') or 'todo')
                if status == 'merge':
                    _sync_merge_ticket(
                        factory,
                        ticket,
                        to_merge,
                        merged_queued,
                        errors,
                        open_prs_cache=open_prs_cache,
                    )
                else:
                    _cleanup_abandoned_blocked_merges(factory, ticket)

            # Step F: Auto-replenish Idées agent column & refine ideas with pending user replies
            if launch:
                from . import ideas, qa, unblocker

                for proj_name, profile, _cfg in ideas.enabled_projects(store):
                    if ideas.should_auto_generate(store, proj_name, profile, tickets):
                        to_generate_ideas.append(proj_name)

                for ticket_id in ideas.pending_refinements(store, tickets):
                    to_refine_ideas.append(ticket_id)
                    _, target_ticket = _find_ticket(tickets, ticket_id=ticket_id)
                    if target_ticket is not None:
                        target_ticket['progress'] = ideas.REFINING_PROGRESS
                        target_ticket.pop('needs_attention', None)
                        target_ticket.pop('error', None)
                        target_ticket['updated_at'] = _utc_now()

                to_refine_lower = {tid.lower() for tid in to_refine_ideas}
                for ticket in tickets:
                    if not isinstance(ticket, dict) or ticket.get('job_id'):
                        continue
                    tid = str(ticket.get('id') or '').strip()
                    if (
                        ticket.get('progress') == ideas.REFINING_PROGRESS
                        and tid.lower() not in to_refine_lower
                        and not ideas.is_refining(store, tid)
                    ):
                        ticket.pop('progress', None)
                        ticket['updated_at'] = _utc_now()

                # Step G: Auto-unblock failed / interrupted / merge-blocked / pr-error tasks up to unblock_max_parallel
                for candidate in unblocker.find_next_blocked_batch(store, tickets):
                    if (
                        candidate['job_id'] in to_launch
                        or candidate['job_id'] in pre_launched
                        or candidate['job_id'] in to_publish_pr
                    ):
                        continue
                    to_unblock.append(candidate['job_id'])
                    _, target_ticket = _find_ticket(tickets, job_id=candidate['job_id'])
                    if target_ticket is not None:
                        target_ticket['progress'] = 'Débloqueur · analyse le blocage'
                        target_ticket.pop('needs_attention', None)
                        target_ticket.pop('error', None)
                        target_ticket['updated_at'] = _utc_now()

                # Step H: Periodic post-merge QA audits on assembled target branches
                for qa_candidate in qa.due_projects(store):
                    to_qa.append(qa_candidate)

            wrote, concurrent_change = commit_board(path, base_doc, doc)
        finally:
            _SYNCING.active = False

    if (
        launcher is None
        or merge_launcher is None
        or ideas_launcher is None
        or refine_idea_launcher is None
        or unblock_launcher is None
        or publish_pr_launcher is None
        or qa_launcher is None
    ):
        from . import desk_tasks

    spawn = launcher if launcher is not None else (lambda jid: desk_tasks.launch(store, 'run', jid))
    for job_id in to_launch:
        spawn(job_id)
        launched.append(job_id)

    if launch:
        spawn_publish_pr = (
            publish_pr_launcher
            if publish_pr_launcher is not None
            else (lambda jid: desk_tasks.launch(store, 'publish_pr', jid))
        )
        for jid in to_publish_pr:
            spawn_publish_pr(jid)

        spawn_merge = (
            merge_launcher
            if merge_launcher is not None
            else (lambda repo_path, slug: desk_tasks.launch(store, 'merge', repo_path, slug))
        )
        for repo_path, slug in to_merge:
            spawn_merge(repo_path, slug)
            merges_launched.append(slug)

        spawn_ideas = (
            ideas_launcher
            if ideas_launcher is not None
            else (lambda proj_name: desk_tasks.launch(store, 'ideas', proj_name))
        )
        for proj_name in to_generate_ideas:
            spawn_ideas(proj_name)
            ideas_launched.append(proj_name)

        spawn_refine_idea = (
            refine_idea_launcher
            if refine_idea_launcher is not None
            else (lambda tid: desk_tasks.launch(store, 'refine_idea', tid))
        )
        for tid in to_refine_ideas:
            spawn_refine_idea(tid)
            ideas_refined.append(tid)

        spawn_unblock = (
            unblock_launcher
            if unblock_launcher is not None
            else (lambda jid: desk_tasks.launch(store, 'unblock', jid))
        )
        for jid in to_unblock:
            spawn_unblock(jid)
            unblocks_launched.append(jid)

        spawn_qa = (
            qa_launcher
            if qa_launcher is not None
            else (lambda proj_name, opts: desk_tasks.launch(store, 'qa', proj_name, json.dumps(opts, ensure_ascii=False)))
        )
        for qa_candidate in to_qa:
            spawn_qa(qa_candidate['project'], qa_candidate['opts'])
            qa_launched.append(qa_candidate['project'])

    result = {
        'kanban_file': str(path),
        'submitted': submitted,
        'resumed': resumed,
        'revised': revised,
        'noted': noted,
        'launched': launched,
        'merged_queued': merged_queued,
        'merges_launched': merges_launched,
        'ideas_launched': ideas_launched,
        'ideas_refined': ideas_refined,
        'ideas_promoted': ideas_promoted,
        'issues_imported': issues_imported,
        'unblocks_launched': unblocks_launched,
        'qa_launched': qa_launched,
        'errors': errors,
        'wrote': wrote,
    }
    if concurrent_change and _allow_repass:
        follow = sync_board(
            factory,
            kanban_file=path,
            launch=launch,
            max_parallel=max_parallel,
            trigger_status=trigger_status,
            launcher=launcher,
            merge_launcher=merge_launcher,
            ideas_launcher=ideas_launcher,
            refine_idea_launcher=refine_idea_launcher,
            unblock_launcher=unblock_launcher,
            publish_pr_launcher=publish_pr_launcher,
            qa_launcher=qa_launcher,
            _allow_repass=False,
            _already_launched=pre_launched | set(launched),
            _open_prs_cache=open_prs_cache,
        )
        for key in (
            'submitted',
            'resumed',
            'revised',
            'noted',
            'launched',
            'merged_queued',
            'merges_launched',
            'ideas_launched',
            'ideas_refined',
            'ideas_promoted',
            'issues_imported',
            'unblocks_launched',
            'qa_launched',
            'errors',
        ):
            result[key].extend(follow[key])
        result['wrote'] = bool(result['wrote'] or follow['wrote'])
    return result


def dispatch_next(factory):
    path = configured_file(factory.store)
    if path is None:
        return None
    try:
        return sync_board(factory, kanban_file=path, launch=True)
    except Exception:
        return None


def watch_board(factory, *, kanban_file=None, interval=1.5, max_parallel=None, trigger_status=None, once=False):
    if interval <= 0:
        raise FactoryError('--interval doit être positif')
    path = configured_file(factory.store, kanban_file) or DEFAULT_KANBAN_FILE.resolve()
    while True:
        result = sync_board(
            factory,
            kanban_file=path,
            launch=True,
            max_parallel=max_parallel,
            trigger_status=trigger_status,
        )
        if (
            result['submitted']
            or result['launched']
            or result['resumed']
            or result['revised']
            or result['noted']
            or result['merged_queued']
            or result['merges_launched']
            or result['ideas_launched']
            or result['ideas_refined']
            or result.get('ideas_promoted')
            or result.get('issues_imported')
            or result['unblocks_launched']
            or result.get('qa_launched')
            or result['errors']
        ):
            print(json.dumps(result, ensure_ascii=False), flush=True)
        if once:
            return result
        time.sleep(interval)
