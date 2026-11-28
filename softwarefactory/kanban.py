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

from . import activity
from .monitor import controller_present
from .process import git
from .storage import FactoryError
from .task_prs import task_branch
from .time_budget import can_resume_timeout

DEFAULT_KANBAN_FILE = Path.home() / '.local/state/mimpli/kanban.json'
DEFAULT_MAX_PARALLEL = 2
DEFAULT_TRIGGER_STATUS = 'todo'
TRIGGER_STATUSES = ('todo', 'in_progress')

KEY_FILE = 'kanban_file'
KEY_MAX_PARALLEL = 'kanban_max_parallel'
KEY_TRIGGER_STATUS = 'kanban_trigger_status'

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
    'design_answer',
    'resumed',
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
    raw_parallel = _setting(store, KEY_MAX_PARALLEL)
    try:
        max_parallel = max(1, int(raw_parallel)) if raw_parallel is not None else DEFAULT_MAX_PARALLEL
    except ValueError:
        max_parallel = DEFAULT_MAX_PARALLEL
    trigger = _setting(store, KEY_TRIGGER_STATUS) or DEFAULT_TRIGGER_STATUS
    if trigger not in TRIGGER_STATUSES:
        trigger = DEFAULT_TRIGGER_STATUS
    return {
        'enabled': path is not None,
        'kanban_file': str(path) if path else None,
        'max_parallel': max_parallel,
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


def ticket_request(ticket):
    title = str(ticket.get('title') or '').strip()
    description = str(ticket.get('description') or '').strip()
    if title and description:
        return f'{title}\n\n{description}'
    return title or description


def _job_prs_and_branch(store, job_data, events):
    task_prs = store.task_prs(job_data['id'])
    urls = [pr['url'] for pr in task_prs if pr.get('url')]
    candidate_urls = [e['detail'] for e in events if e['kind'] in ('pr_opened', 'merged') and e.get('detail')]
    urls = _normalize_urls([*candidate_urls, *urls])
    branch = None
    if job_data['state'] in ('approved', 'pr_opened', 'merged') or candidate_urls:
        branch = 'factory/' + job_data['id']
    elif task_prs:
        branch = task_branch(job_data, task_prs[0]['task'])
    return urls, branch, task_prs


def _latest_run_events(events):
    start = 0
    for idx, event in enumerate(events):
        if event['kind'] == 'running':
            start = idx
    return events[start:]


def job_projection(store, job_data, *, running_count=0):
    job_id = job_data['id']
    events = store.events(job_id)
    pr_urls, branch, task_prs = _job_prs_and_branch(store, job_data, events)
    state = job_data['state']
    live = controller_present(store.home, job_id)
    merged_urls = {
        e['detail'] for e in events if e['kind'] in ('merged', 'task_pr_merged') and e.get('detail')
    }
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
        status = 'review'
        progress = f'Vérifié · {len(pr_urls)} PR' if pr_urls else 'Candidat vérifié'
    elif state == 'approved':
        status = 'review'
        progress = 'Candidat approuvé'
    elif state == 'pr_opened':
        status = 'review'
        progress = 'PR ouverte'
    elif state == 'failed':
        status = 'in_progress'
        needs_attention = True
        error = _clean_text(job_data.get('feedback'), limit=360) or 'Demande en échec'
    else:
        status = 'in_progress'
        progress = state

    return {
        'status': status,
        'progress': progress,
        'pr_urls': pr_urls,
        'branch': branch,
        'needs_attention': needs_attention,
        'error': error,
        'terminal_or_review': state in ('verified', 'approved', 'pr_opened', 'merged', 'failed', 'clarify'),
    }


def _apply_projection(ticket, job_data, projection, *, force_status=None):
    before = json.dumps(ticket, sort_keys=True, ensure_ascii=False)
    desired_status = force_status or projection['status']
    if ticket.get('status') == 'done' and projection['terminal_or_review'] and force_status is None:
        desired_status = 'done'

    ticket['status'] = desired_status
    ticket['job_id'] = job_data['id']
    if not ticket.get('project_name') and job_data.get('project'):
        ticket['project_name'] = job_data['project']
    repo = (job_data.get('profile') or {}).get('repo')
    if not ticket.get('project_path') and repo:
        ticket['project_path'] = repo

    _set_optional(ticket, 'progress', projection['progress'])
    urls = projection['pr_urls']
    _set_optional(ticket, 'pr_url', urls[0] if urls else None)
    _set_optional(ticket, 'pr_urls', urls if urls else None)
    _set_optional(ticket, 'branch', projection['branch'])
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
        before = _serialize_board(doc)
        tickets = doc['tickets']
        ticket_id = link['ticket_id'] if link else None
        _, ticket = _find_ticket(tickets, ticket_id=ticket_id, job_id=job_id)
        if ticket is not None:
            if link is None:
                _save_link(store, job_id, ticket.get('id') or str(uuid.uuid4()).upper(), 'kanban')
            projection = job_projection(store, job_data)
            _apply_projection(ticket, job_data, projection)
        elif link is None and create_if_missing:
            new_id = str(uuid.uuid4()).upper()
            tickets.append(_build_ticket_for_job(store, job_data, new_id))
            _save_link(store, job_id, new_id, 'sf')
        else:
            return False

        if _serialize_board(doc) != before:
            write_board(path, doc)
            return True
    return False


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
                'SELECT DISTINCT job FROM task_outputs WHERE url=?',
                (pr_url,),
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


def sync_board(factory, *, kanban_file=None, launch=True, max_parallel=None, trigger_status=None, launcher=None):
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
    launched = []
    errors = []
    to_launch = []
    feedback_error_ids = set()

    with _board_lock(store):
        _SYNCING.active = True
        try:
            doc = read_board(path)
            before = _serialize_board(doc)
            tickets = doc['tickets']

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
                ticket['job_id'] = job_id
                ticket.pop('needs_attention', None)
                ticket.pop('error', None)
                if not ticket.get('project_name'):
                    ticket['project_name'] = project
                ticket['updated_at'] = _utc_now()
                submitted.append({'ticket_id': ticket_id, 'job_id': job_id, 'project': project})

            # Step B: Detect user-driven feedback (Review changes / clarify reply) and drag-to-Todo retries
            for ticket in tickets:
                if not isinstance(ticket, dict):
                    continue
                job_id = ticket.get('job_id')
                if not job_id:
                    continue
                if job_id in feedback_error_ids:
                    continue
                try:
                    job_data = store.job(job_id)
                except FactoryError:
                    continue
                live = controller_present(store.home, job_id)
                raw_feedback = str(ticket.get('review_feedback') or '').strip()
                if raw_feedback:
                    ticket.pop('review_feedback', None)
                    ticket['updated_at'] = _utc_now()
                    if live:
                        message = 'Exécution déjà en cours — réessayer une fois terminée.'
                        ticket['needs_attention'] = True
                        ticket['error'] = message
                        feedback_error_ids.add(job_id)
                        errors.append({'ticket_id': ticket.get('id'), 'job_id': job_id, 'error': message})
                        continue
                    try:
                        if job_data['state'] == 'clarify':
                            factory.answer(job_id, raw_feedback)
                            revised.append(job_id)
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
                if _needs_resume_from_kanban(ticket, job_data, live):
                    if job_data['state'] == 'failed':
                        try:
                            factory.resume(job_id)
                            resumed.append(job_id)
                        except FactoryError as exc:
                            errors.append({'ticket_id': ticket.get('id'), 'job_id': job_id, 'error': str(exc)})
                    else:
                        store.record(
                            job_id,
                            'resumed',
                            'Reprise demandée depuis le Kanban.',
                            state='retry',
                            feedback='Tentative interrompue. Examiner le candidat disponible.',
                        )
                        resumed.append(job_id)

            # Step C & D: Sync ticket status + schedule runnable jobs up to max_parallel
            running_ids = set(_running_controllers(store))
            running_count = len(running_ids)
            resumed_set = set(resumed) | set(revised)

            for ticket in tickets:
                if not isinstance(ticket, dict):
                    continue
                job_id = ticket.get('job_id')
                if not job_id:
                    continue
                if job_id in feedback_error_ids:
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
                should_launch = (
                    launch
                    and job_id not in to_launch
                    and (
                        job_id in resumed_set
                        or _should_auto_dispatch(ticket, job_data, link, live)
                    )
                )

                if should_launch and running_count < limit:
                    running_count += 1
                    to_launch.append(job_id)
                    projection = job_projection(store, job_data, running_count=running_count)
                    projection['status'] = 'in_progress'
                    projection['progress'] = 'Démarrage…'
                    projection['needs_attention'] = False
                    projection['error'] = None
                    _apply_projection(ticket, job_data, projection, force_status='in_progress')
                elif should_launch and running_count >= limit:
                    projection = job_projection(store, job_data, running_count=running_count)
                    projection['status'] = 'todo'
                    projection['progress'] = f'En file ({running_count} en cours)'
                    projection['needs_attention'] = False
                    projection['error'] = None
                    _apply_projection(ticket, job_data, projection, force_status='todo')
                else:
                    projection = job_projection(store, job_data, running_count=running_count)
                    _apply_projection(ticket, job_data, projection)

            after = _serialize_board(doc)
            wrote = after != before
            if wrote:
                write_board(path, doc)
        finally:
            _SYNCING.active = False

    if launcher is None:
        from . import desk_tasks

        def spawn(jid):
            return desk_tasks.launch(store, 'run', jid)
    else:
        spawn = launcher
    for job_id in to_launch:
        spawn(job_id)
        launched.append(job_id)

    return {
        'kanban_file': str(path),
        'submitted': submitted,
        'resumed': resumed,
        'revised': revised,
        'launched': launched,
        'errors': errors,
        'wrote': wrote,
    }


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
        if result['submitted'] or result['launched'] or result['resumed'] or result['revised'] or result['errors']:
            print(json.dumps(result, ensure_ascii=False), flush=True)
        if once:
            return result
        time.sleep(interval)
