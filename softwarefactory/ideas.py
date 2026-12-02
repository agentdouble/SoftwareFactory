import copy
import fcntl
import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import bugs, kanban, pause, providers, usage
from .branches import development_base
from .monitor import lock_held
from .process import git
from .project_memory import repository
from .repo_digest import build_repo_digest
from .storage import Busy, FactoryError
from .time_budget import deadline_for

DEFAULT_MAX_IDEAS = 4
MIN_MAX_IDEAS = 1
MAX_MAX_IDEAS = 20
AUTO_COOLDOWN_SECONDS = 300
SAME_SHA_COOLDOWN_SECONDS = 1800
DOC_CANDIDATES = ('SPEC.md', 'PRD.md', 'ROADMAP.md', 'README.md')
KEY_REFINE_ERRORS = 'idea_refine_errors'
REFINING_PROGRESS = 'Idéateur · ajuste l’idée…'
DESCRIPTION_FORMAT_INSTRUCTION = (
    'Format EVERY `description` in two parts separated by a blank line:\n'
    '1. First paragraph (1 to 3 short, natural French sentences): start directly with a very simple, '
    'accessible, non-technical sentence explaining concretely what changes for the user or product and why '
    'it matters, so the reader understands the idea immediately. Do not add a heading or prefix like '
    '"Résumé :" or "En bref :", and use ZERO technical jargon in this first paragraph (no file paths, '
    'code symbols, API routes, SQL/table/component names, acronyms, or backticks).\n'
    '2. Second part (following paragraph(s) or bullet list after a blank line): enter into the full '
    'concrete, actionable technical specification grounded in the real codebase (files, routes, data model, '
    'edge cases, observable expected behavior) ready to be executed directly as a SoftwareFactory task.\n'
)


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


def _norm_path(raw):
    text = str(raw or '').strip()
    if not text:
        return None
    try:
        return str(Path(text).expanduser().resolve())
    except OSError:
        return text


def _norm_text(raw):
    return re.sub(r'[^a-z0-9]+', ' ', str(raw or '').casefold()).strip()


def _project_lock_path(store, project):
    key = hashlib.sha256(str(project).casefold().encode()).hexdigest()[:16]
    folder = store.home / 'ideas'
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f'{key}.lock'


def is_running(store, project):
    return lock_held(_project_lock_path(store, project))


def policy_from_profile(project, profile):
    raw = profile.get('ideas') if isinstance(profile, dict) else None
    data = raw if isinstance(raw, dict) else {}
    enabled = bool(data.get('enabled', False))
    try:
        max_ideas = int(data.get('max_ideas', DEFAULT_MAX_IDEAS))
    except (TypeError, ValueError):
        max_ideas = DEFAULT_MAX_IDEAS
    max_ideas = max(MIN_MAX_IDEAS, min(MAX_MAX_IDEAS, max_ideas))
    guidance = str(data.get('guidance') or '').strip()
    return {
        'project': project,
        'enabled': enabled,
        'max_ideas': max_ideas,
        'guidance': guidance,
    }


def policy(store, project, *, enabled=None, max_ideas=None, guidance=None):
    profile = store.profile(project)
    current = policy_from_profile(project, profile)
    changed = False
    if enabled is not None:
        current['enabled'] = bool(enabled)
        changed = True
    if max_ideas is not None:
        try:
            parsed = int(max_ideas)
        except (TypeError, ValueError) as exc:
            raise FactoryError('Le nombre maximal d’idées doit être un entier.') from exc
        if not MIN_MAX_IDEAS <= parsed <= MAX_MAX_IDEAS:
            raise FactoryError(f'Le nombre maximal d’idées doit être entre {MIN_MAX_IDEAS} et {MAX_MAX_IDEAS}.')
        current['max_ideas'] = parsed
        changed = True
    if guidance is not None:
        current['guidance'] = str(guidance).strip()
        changed = True
    if changed:
        profile['ideas'] = {
            'enabled': current['enabled'],
            'max_ideas': current['max_ideas'],
            'guidance': current['guidance'],
        }
        store.register(project, profile, replace=True)
    return current


def enabled_projects(store):
    result = []
    for name, profile in store.list_projects():
        cfg = policy_from_profile(name, profile)
        if cfg['enabled']:
            result.append((name, profile, cfg))
    return result


def project_tickets(tickets, repo_path, project_name=None):
    target_path = _norm_path(repo_path)
    target_name = str(project_name or '').strip().casefold()
    matched = []
    for ticket in tickets:
        if not isinstance(ticket, dict):
            continue
        t_path = _norm_path(ticket.get('project_path'))
        if target_path and t_path and t_path == target_path:
            matched.append(ticket)
            continue
        if not t_path and target_name and str(ticket.get('project_name') or '').strip().casefold() == target_name:
            matched.append(ticket)
    return matched


def count_pending_ideas(tickets, repo_path, project_name=None):
    return sum(1 for t in project_tickets(tickets, repo_path, project_name) if str(t.get('status') or '') == 'ideas')


def last_run(store, project):
    with store.connection() as db:
        row = db.execute(
            'SELECT * FROM idea_runs WHERE project=? ORDER BY rowid DESC LIMIT 1',
            (project,),
        ).fetchone()
    return dict(row) if row else None


def list_runs(store, project=None):
    where = ' WHERE project=?' if project else ''
    params = (project,) if project else ()
    with store.connection() as db:
        rows = db.execute(f'SELECT * FROM idea_runs{where} ORDER BY rowid DESC LIMIT 50', params).fetchall()
    return [dict(row) for row in rows]


def should_auto_generate(store, project, profile, tickets, *, now=None):
    cfg = policy_from_profile(project, profile)
    if not cfg['enabled']:
        return False
    repo = profile.get('repo')
    if pause.is_paused(store, project, repo=repo):
        return False
    if not repo or not Path(repo).is_dir():
        return False
    if count_pending_ideas(tickets, repo, project) > 0:
        return False
    if is_running(store, project):
        return False
    recent = last_run(store, project)
    if recent is not None:
        finished_at = _parse_utc(recent.get('created_at'))
        current_now = now or datetime.now(timezone.utc)
        if finished_at is not None:
            age = (current_now - finished_at).total_seconds()
            created_count = int(recent.get('created_count') or 0)
            if age < AUTO_COOLDOWN_SECONDS and (
                recent.get('state') != 'ok' or (created_count == 0 and not recent.get('sha'))
            ):
                return False
            if (
                age < SAME_SHA_COOLDOWN_SECONDS
                and recent.get('state') == 'ok'
                and created_count == 0
                and recent.get('sha')
            ):
                try:
                    target_rev = profile.get('branch') or development_base(repo)
                    current_sha = git(repo, 'rev-parse', target_rev)
                except (FactoryError, OSError):
                    current_sha = ''
                if current_sha and current_sha == recent.get('sha'):
                    return False
    return True


def _read_docs(checkout):
    docs = {}
    for name in DOC_CANDIDATES:
        path = checkout / name
        if path.is_file():
            try:
                content = path.read_text(encoding='utf-8', errors='replace').strip()
            except OSError:
                continue
            if content:
                docs[name] = content[:4500]
    return docs


def _invoke_ideator(factory, profile, prompt, checkout, output, deadline, lock_fd, *, project='', role='ideator'):
    config = providers.for_role(profile, role)
    agent = factory.agent if factory.agent is not None else providers.adapter(profile, role)
    status = 'done'
    try:
        return agent.invoke(role, prompt, checkout, output, deadline, lock_fd, config['model'])
    except Exception:
        status = 'error'
        raise
    finally:
        usage.record_from_log(
            factory.store,
            Path(output) / 'agent.log',
            scope='ideas',
            project=project,
            role=role,
            provider=config['provider'],
            model=config['model'] or '',
            effort=config['effort'],
            status=status,
        )


def _ticket_summary(ticket):
    title = str(ticket.get('title') or '').strip()
    desc = str(ticket.get('description') or '').strip()
    summary = {'title': title, 'description': desc[:400], 'status': str(ticket.get('status') or '')}
    replies = kanban.ticket_replies(ticket)
    if replies:
        summary['user_replies'] = [r[:300] for r in replies[-5:]]
    return summary


def _dedupe_keys(tickets, recent_jobs):
    seen = set()
    for ticket in tickets:
        title = _norm_text(ticket.get('title'))
        if title:
            seen.add(title)
        desc = str(ticket.get('description') or '').strip()
        if title and desc:
            seen.add(_norm_text(f"{ticket.get('title')}\n\n{desc}"))
        full = _norm_text(kanban.ticket_request(ticket))
        if full:
            seen.add(full)
    for job in recent_jobs:
        title, _ = kanban.request_title_and_description(job.get('request') or '')
        norm = _norm_text(title)
        if norm:
            seen.add(norm)
    return seen


def _validate_ideas(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get('summary'), str) or not isinstance(raw.get('ideas'), list):
        raise FactoryError('réponse ideator invalide')
    items = []
    for row in raw['ideas']:
        if not isinstance(row, dict):
            continue
        title = kanban._clean_text(row.get('title'), limit=120) or ''
        description = str(row.get('description') or '').strip()
        rationale = str(row.get('rationale') or '').strip()
        if not title:
            continue
        if not description:
            description = rationale or title
        items.append({'title': title, 'description': description, 'rationale': rationale})
    return raw['summary'].strip(), items


def _record_run(store, run_id, project, profile, sha, state, created_count, summary, error=''):
    with store.connection() as db:
        db.execute(
            """INSERT INTO idea_runs(id, project, repository, sha, state, created_count, summary, error)
               VALUES (?,?,?,?,?,?,?,?)""",
            (run_id, project, repository(profile), sha, state, int(created_count), summary, error),
        )


def generate(factory, project, *, kanban_file=None, count=None, force=False):
    store = factory.store
    base_profile = store.profile(project)
    if not force:
        pause.ensure_not_paused(store, project, repo=base_profile.get('repo'))
    cfg = policy_from_profile(project, base_profile)
    profile = providers.profile_for(store, base_profile)
    repo = profile['repo']
    if not Path(repo).is_dir():
        raise FactoryError(f'dépôt introuvable : {repo}')
    board_path = kanban.configured_file(store, kanban_file) or kanban.DEFAULT_KANBAN_FILE.resolve()
    target_max = int(count) if count is not None else cfg['max_ideas']
    if not MIN_MAX_IDEAS <= target_max <= MAX_MAX_IDEAS:
        raise FactoryError(f'Le nombre d’idées doit être entre {MIN_MAX_IDEAS} et {MAX_MAX_IDEAS}.')

    lock_path = _project_lock_path(store, project)
    with lock_path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Busy(f'génération d’idées déjà en cours pour {project}') from exc
        lock_fd = lock.fileno()

        target_rev = profile.get('branch') or development_base(repo)
        sha = git(repo, 'rev-parse', target_rev)
        run_id = 'ideas-' + uuid.uuid4().hex[:12]
        run_dir = store.home / 'ideas' / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        bare = run_dir / 'objects.git'
        checkout = run_dir / 'checkout'
        deadline = deadline_for(profile)

        board_snapshot = kanban.read_board(board_path)
        proj_tickets = project_tickets(board_snapshot.get('tickets', []), repo, project)
        existing_ideas = [t for t in proj_tickets if str(t.get('status') or '') == 'ideas']
        rejected_ideas = [t for t in proj_tickets if str(t.get('status') or '') == 'rejected']
        other_tickets = [t for t in proj_tickets if str(t.get('status') or '') not in ('ideas', 'rejected')]
        needed = target_max if force else max(0, target_max - len(existing_ideas))
        if needed <= 0:
            summary = f'{len(existing_ideas)} idée(s) déjà en attente (plafond {target_max}).'
            _record_run(store, run_id, project, profile, sha, 'skipped', 0, summary)
            return {
                'id': run_id,
                'project': project,
                'sha': sha,
                'state': 'skipped',
                'summary': summary,
                'created': [],
                'skipped_duplicates': 0,
                'kanban_file': str(board_path),
            }

        with store.connection() as db:
            recent_jobs = [
                dict(row)
                for row in db.execute(
                    "SELECT id, request, state FROM jobs WHERE project=? ORDER BY rowid DESC LIMIT 25",
                    (project,),
                ).fetchall()
            ]
        open_bugs = bugs.list_bugs(store, project=project, status='open')[:15]

        try:
            git(run_dir, 'init', '--bare', str(bare))
            git(bare, 'fetch', '--no-tags', repo, sha)
            git(bare, 'worktree', 'add', '--detach', checkout, sha)
            try:
                repo_digest = build_repo_digest(checkout)
                recent_commits = git(checkout, 'log', '-n', '15', '--oneline')
                docs = _read_docs(checkout)
                context = {
                    'project': project,
                    'sha': sha[:12],
                    'requested_count': needed,
                    'guidance': cfg['guidance'],
                    'repo_digest': repo_digest,
                    'recent_commits': recent_commits[:8000],
                    'docs': docs,
                    'existing_ideas': [_ticket_summary(t) for t in existing_ideas],
                    'rejected_ideas_do_not_repropose': [_ticket_summary(t) for t in rejected_ideas],
                    'active_and_done_tickets': [_ticket_summary(t) for t in other_tickets[:30]],
                    'recent_jobs': [
                        {'state': j['state'], 'request': str(j['request'])[:240]}
                        for j in recent_jobs[:15]
                    ],
                    'open_bugs': [{'severity': b['severity'], 'title': b['title']} for b in open_bugs],
                }
                guidance_block = (
                    f"USER PRINCIPLE / FOCUS (MANDATORY — every proposed idea MUST follow this direction):\n{cfg['guidance']}\n\n"
                    if cfg['guidance']
                    else (
                        'No custom focus was specified: prioritize unmet requirements in project specs/docs if any, '
                        'otherwise high-impact product, reliability, or UX improvements grounded in the actual codebase.\n\n'
                    )
                )
                prompt = (
                    'Act as a Product & Engineering Idea Generator for SoftwareFactory inspecting this read-only '
                    f'repository at commit {sha[:12]}.\n'
                    + guidance_block
                    + 'Start from repo_digest and docs before opening files. Explore surgically using targeted search '
                    '(rg -n) and bounded line-range reads (typically 8-15 focused files max; never dump the whole codebase '
                    'or run builds/tests).\n'
                    + f'Propose up to {needed} concrete, independent, high-value tasks ready to be executed as '
                    'SoftwareFactory runs. Each idea must:\n'
                    '- be grounded in the real codebase (never invent non-existent files or unrelated products),\n'
                    '- have a concise, readable French title (max 90 chars) and a clear, actionable French description with observable expected behavior,\n'
                    '- be completable in a single PR without requiring external secrets or manual credentials,\n'
                    '- NEVER duplicate or closely resemble anything in existing_ideas, active_and_done_tickets, recent_jobs, '
                    'or rejected_ideas_do_not_repropose (the user explicitly rejected those ideas),\n'
                    '- respect any user_replies on rejected_ideas_do_not_repropose or existing_ideas '
                    '(they express explicit user preferences, constraints, or reasons for refusing an idea).\n'
                    + DESCRIPTION_FORMAT_INSTRUCTION
                    + 'Return JSON matching the schema with a short French summary and the ideas list (empty list if nothing genuinely valuable remains).\n'
                    'Project context:\n'
                    + json.dumps(context, ensure_ascii=False)
                )
                raw = _invoke_ideator(
                    factory, profile, prompt, checkout, run_dir / 'agent', deadline, lock_fd, project=project
                )
            finally:
                if checkout.exists():
                    git(bare, 'worktree', 'remove', '--force', checkout)
            agent_summary, candidates = _validate_ideas(raw)
        except Exception as exc:
            _record_run(store, run_id, project, profile, sha, 'failed', 0, '', str(exc))
            raise

        created = []
        skipped_duplicates = 0
        with kanban._board_lock(store):
            doc = kanban.read_board(board_path)
            base_doc = {**doc, 'tickets': [dict(t) if isinstance(t, dict) else t for t in doc['tickets']]}
            tickets = doc['tickets']
            current_proj = project_tickets(tickets, repo, project)
            current_ideas = [t for t in current_proj if str(t.get('status') or '') == 'ideas']
            remaining_slots = target_max if force else max(0, target_max - len(current_ideas))
            seen = _dedupe_keys(current_proj, recent_jobs)
            existing_project_id = next((t.get('project_id') for t in current_proj if t.get('project_id')), None)
            now = _utc_now()
            for item in candidates:
                if len(created) >= remaining_slots:
                    break
                key_title = _norm_text(item['title'])
                key_full = _norm_text(f"{item['title']}\n\n{item['description']}")
                if not key_title or key_title in seen or key_full in seen:
                    skipped_duplicates += 1
                    continue
                seen.add(key_title)
                seen.add(key_full)
                ticket = {
                    'id': str(uuid.uuid4()).upper(),
                    'title': item['title'],
                    'description': item['description'],
                    'status': 'ideas',
                    'project_name': project,
                    'project_path': str(Path(repo).expanduser().resolve()),
                    'created_at': now,
                    'updated_at': now,
                }
                if existing_project_id:
                    ticket['project_id'] = existing_project_id
                tickets.append(ticket)
                created.append(ticket)
            if created:
                kanban.commit_board(board_path, base_doc, doc)

        summary = agent_summary or f'{len(created)} idée(s) proposée(s) sur {sha[:8]}'
        report = {
            'id': run_id,
            'project': project,
            'sha': sha,
            'state': 'ok',
            'summary': summary,
            'guidance': cfg['guidance'],
            'created': created,
            'skipped_duplicates': skipped_duplicates,
            'kanban_file': str(board_path),
        }
        (run_dir / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
        _record_run(store, run_id, project, profile, sha, 'ok', len(created), summary)
        return report


def _ticket_lock_path(store, ticket_id):
    key = hashlib.sha256(str(ticket_id).strip().lower().encode()).hexdigest()[:16]
    folder = store.home / 'ideas'
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f'refine-{key}.lock'


def is_refining(store, ticket_id):
    if not str(ticket_id or '').strip():
        return False
    return lock_held(_ticket_lock_path(store, ticket_id))


def _structured_replies(ticket):
    raw = ticket.get('replies')
    entries = []
    if not isinstance(raw, list):
        return entries
    for entry in raw:
        if isinstance(entry, str):
            text = entry.strip()
            if text:
                entries.append({'id': '', 'author': 'user', 'text': text, 'created_at': ''})
        elif isinstance(entry, dict):
            text = str(entry.get('text') or '').strip()
            if not text:
                continue
            entries.append({
                'id': str(entry.get('id') or '').strip(),
                'author': str(entry.get('author') or 'user').strip().lower() or 'user',
                'text': text,
                'created_at': str(entry.get('created_at') or '').strip(),
            })
    return entries


def _reply_key(entry, index):
    if entry.get('id'):
        return f"id:{entry['id'].lower()}"
    digest = hashlib.sha256(entry['text'].encode('utf-8')).hexdigest()[:16]
    return f'idx:{index}:{digest}'


def _pending_user_reply(ticket):
    entries = _structured_replies(ticket)
    if not entries:
        return None, None
    last = entries[-1]
    if last['author'] == 'agent':
        return None, None
    return _reply_key(last, len(entries) - 1), last


def _load_refine_errors(store):
    with store.connection() as db:
        row = db.execute('SELECT value FROM settings WHERE key=?', (KEY_REFINE_ERRORS,)).fetchone()
    if not row or not row['value']:
        return {}
    try:
        parsed = json.loads(row['value'])
    except ValueError:
        return {}
    return {str(k).lower(): str(v) for k, v in parsed.items()} if isinstance(parsed, dict) else {}


def _save_refine_errors(store, mapping):
    with store.connection() as db:
        if not mapping:
            db.execute('DELETE FROM settings WHERE key=?', (KEY_REFINE_ERRORS,))
        else:
            db.execute(
                'INSERT OR REPLACE INTO settings VALUES (?,?)',
                (KEY_REFINE_ERRORS, json.dumps(mapping, ensure_ascii=False, sort_keys=True)),
            )


def _set_refine_error(store, ticket_id, reply_key):
    key = str(ticket_id or '').strip().lower()
    if not key:
        return
    mapping = _load_refine_errors(store)
    mapping[key] = str(reply_key or '')
    _save_refine_errors(store, mapping)


def _clear_refine_error(store, ticket_id):
    key = str(ticket_id or '').strip().lower()
    if not key:
        return
    mapping = _load_refine_errors(store)
    if key in mapping:
        mapping.pop(key, None)
        _save_refine_errors(store, mapping)


def pending_refinements(store, tickets):
    if pause.is_all_paused(store):
        return []
    failed = _load_refine_errors(store)
    result = []
    for ticket in tickets:
        if not isinstance(ticket, dict):
            continue
        if str(ticket.get('status') or '') != 'ideas':
            continue
        if ticket.get('job_id') or ticket.get('paused'):
            continue
        ticket_id = str(ticket.get('id') or '').strip()
        if not ticket_id:
            continue
        raw_path = str(ticket.get('project_path') or '').strip()
        if not raw_path or not Path(raw_path).expanduser().is_dir():
            continue
        if pause.is_paused(store, ticket.get('project_name'), repo=raw_path):
            continue
        if is_refining(store, ticket_id):
            continue
        reply_key, _ = _pending_user_reply(ticket)
        if not reply_key:
            continue
        if failed.get(ticket_id.lower()) == reply_key:
            continue
        result.append(ticket_id)
    return result


def _validate_refinement(raw, fallback_title, fallback_description):
    if not isinstance(raw, dict):
        raise FactoryError('réponse idea-refiner invalide')
    if not isinstance(raw.get('title'), str) or not isinstance(raw.get('description'), str):
        raise FactoryError('titre ou description idea-refiner invalide')
    if not isinstance(raw.get('reply'), str) or not isinstance(raw.get('changed'), bool):
        raise FactoryError('réponse ou indicateur idea-refiner invalide')
    title = kanban._clean_text(raw['title'], limit=120) or fallback_title
    description = raw['description'].strip() or fallback_description
    changed = bool(raw['changed'])
    reply = raw['reply'].strip() or (
        'Idée mise à jour selon ta demande.' if changed else 'Aucune modification nécessaire sur la carte.'
    )
    return {
        'title': title,
        'description': description,
        'reply': reply,
        'changed': changed,
    }


def _insert_agent_reply(ticket, target_reply_key, agent_reply):
    raw = ticket.get('replies')
    if not isinstance(raw, list):
        ticket['replies'] = [agent_reply]
        return
    insert_at = len(raw)
    logical_idx = 0
    for idx, entry in enumerate(raw):
        if isinstance(entry, str):
            text = entry.strip()
            if not text:
                continue
            normalized = {'id': '', 'author': 'user', 'text': text, 'created_at': ''}
        elif isinstance(entry, dict):
            text = str(entry.get('text') or '').strip()
            if not text:
                continue
            normalized = {
                'id': str(entry.get('id') or '').strip(),
                'author': str(entry.get('author') or 'user').strip().lower() or 'user',
                'text': text,
                'created_at': str(entry.get('created_at') or '').strip(),
            }
        else:
            continue
        if _reply_key(normalized, logical_idx) == target_reply_key:
            insert_at = idx + 1
        logical_idx += 1
    raw.insert(insert_at, agent_reply)


def refine_ticket(factory, ticket_id, *, kanban_file=None, force=False):
    store = factory.store
    tid = str(ticket_id or '').strip()
    if not tid:
        raise FactoryError('Identifiant de carte requis.')
    board_path = kanban.configured_file(store, kanban_file) or kanban.DEFAULT_KANBAN_FILE.resolve()
    if not board_path.exists():
        raise FactoryError(f'Fichier Kanban introuvable : {board_path}')

    lock_path = _ticket_lock_path(store, tid)
    with lock_path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Busy(f'ajustement d’idée déjà en cours pour {tid}') from exc
        lock_fd = lock.fileno()

        board_snapshot = kanban.read_board(board_path)
        _, ticket = kanban._find_ticket(board_snapshot.get('tickets', []), ticket_id=tid)
        if ticket is None:
            raise FactoryError(f'Carte Kanban introuvable : {tid}')
        if str(ticket.get('status') or '') != 'ideas' or ticket.get('job_id'):
            return {'ticket_id': tid, 'state': 'skipped', 'reason': 'not_pending_idea'}
        if not force and ticket.get('paused'):
            return {'ticket_id': tid, 'state': 'skipped', 'reason': 'paused'}
        reply_key, latest_reply = _pending_user_reply(ticket)
        if not reply_key or latest_reply is None:
            return {'ticket_id': tid, 'state': 'skipped', 'reason': 'no_pending_user_reply'}

        raw_path = str(ticket.get('project_path') or '').strip()
        if not raw_path:
            raise FactoryError('Projet introuvable sur la carte.')
        repo_root = kanban._resolve_git_repo(raw_path)
        project = kanban._ensure_project(factory, repo_root, preferred_name=ticket.get('project_name'))
        base_profile = store.profile(project)
        if not force:
            pause.ensure_not_paused(store, project, repo=base_profile.get('repo'))
        cfg = policy_from_profile(project, base_profile)
        profile = providers.profile_for(store, base_profile)
        repo = profile['repo']
        target_rev = profile.get('branch') or development_base(repo)
        sha = git(repo, 'rev-parse', target_rev)
        run_id = 'ideas-refine-' + uuid.uuid4().hex[:12]
        run_dir = store.home / 'ideas' / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        bare = run_dir / 'objects.git'
        checkout = run_dir / 'checkout'
        deadline = deadline_for(profile)

        current_title = str(ticket.get('title') or '').strip()
        current_description = str(ticket.get('description') or '').strip()
        conversation = [
            {'author': entry['author'], 'text': entry['text']}
            for entry in _structured_replies(ticket)
        ]

        try:
            git(run_dir, 'init', '--bare', str(bare))
            git(bare, 'fetch', '--no-tags', repo, sha)
            git(bare, 'worktree', 'add', '--detach', checkout, sha)
            try:
                repo_digest = build_repo_digest(checkout)
                docs = _read_docs(checkout)
                context = {
                    'project': project,
                    'sha': sha[:12],
                    'guidance': cfg['guidance'],
                    'card': {
                        'id': ticket.get('id'),
                        'title': current_title,
                        'description': current_description,
                    },
                    'conversation': conversation,
                    'latest_user_message': latest_reply['text'],
                    'repo_digest': repo_digest,
                    'docs': docs,
                }
                prompt = (
                    'Act as the Product & Engineering Idea Generator for SoftwareFactory discussing and refining '
                    f'an unlaunched Kanban idea card in this read-only repository at commit {sha[:12]}.\n'
                    'The user just replied on this idea card before launching it. Read the current card (title and '
                    'description) and the conversation thread carefully.\n'
                    'Rules:\n'
                    '- If the user asks to change, adjust, narrow, expand, or replace any part of the idea '
                    '(for example changing a color, behavior, scope, or technical approach), REWRITE `title` and '
                    '`description` directly so they cleanly reflect the new specification with zero leftover '
                    'contradictions from the old version, and set `changed: true`.\n'
                    '- Keep the updated card concrete, self-contained, grounded in the actual codebase, in clear '
                    'actionable French (`title` max 120 chars), ready to launch directly as a SoftwareFactory task.\n'
                    '- Whenever you rewrite `description`, follow this exact two-part structure:\n'
                    + DESCRIPTION_FORMAT_INSTRUCTION
                    + '- If the user is only asking a question or seeking clarification without requesting a change to '
                    'the card, keep `title` and `description` unchanged (`changed: false`) and answer clearly.\n'
                    '- Always write a concise, direct French `reply` addressed to the user summarizing what you '
                    'changed on the card (or answering their question).\n'
                    '- Only inspect repository files surgically when needed to verify paths or symbols; never run '
                    'builds or tests.\n'
                    'Return JSON matching the schema.\n\nContext:\n'
                    + json.dumps(context, ensure_ascii=False)
                )
                raw = _invoke_ideator(
                    factory,
                    profile,
                    prompt,
                    checkout,
                    run_dir / 'agent',
                    deadline,
                    lock_fd,
                    project=project,
                    role='idea-refiner',
                )
            finally:
                if checkout.exists():
                    git(bare, 'worktree', 'remove', '--force', checkout)
            refined = _validate_refinement(raw, current_title, current_description)
        except Exception as exc:
            _set_refine_error(store, tid, reply_key)
            err_msg = kanban._clean_text(f'Idéateur · {exc}', limit=360) or 'Idéateur · impossible de mettre à jour l’idée'
            with kanban._board_lock(store):
                doc = kanban.read_board(board_path)
                base_doc = copy.deepcopy(doc)
                _, live_ticket = kanban._find_ticket(doc.get('tickets', []), ticket_id=tid)
                if live_ticket is not None and str(live_ticket.get('status') or '') == 'ideas' and not live_ticket.get('job_id'):
                    if live_ticket.get('progress') == REFINING_PROGRESS:
                        live_ticket.pop('progress', None)
                    live_ticket['needs_attention'] = True
                    live_ticket['error'] = err_msg
                    live_ticket['updated_at'] = _utc_now()
                    kanban.commit_board(board_path, base_doc, doc)
            raise

        now = _utc_now()
        reply_text = refined['reply']
        display_reply = reply_text if reply_text.startswith('Agent ·') else f'Agent · {reply_text}'
        agent_reply = {
            'id': str(uuid.uuid4()).upper(),
            'author': 'agent',
            'text': display_reply,
            'created_at': now,
        }
        applied = False
        with kanban._board_lock(store):
            doc = kanban.read_board(board_path)
            base_doc = copy.deepcopy(doc)
            _, live_ticket = kanban._find_ticket(doc.get('tickets', []), ticket_id=tid)
            if live_ticket is not None and str(live_ticket.get('status') or '') == 'ideas' and not live_ticket.get('job_id'):
                live_ticket['title'] = refined['title']
                live_ticket['description'] = refined['description']
                _insert_agent_reply(live_ticket, reply_key, agent_reply)
                if live_ticket.get('progress') == REFINING_PROGRESS:
                    live_ticket.pop('progress', None)
                live_ticket.pop('needs_attention', None)
                live_ticket.pop('error', None)
                live_ticket['updated_at'] = now
                kanban.commit_board(board_path, base_doc, doc)
                applied = True
        _clear_refine_error(store, tid)

        report = {
            'id': run_id,
            'ticket_id': tid,
            'project': project,
            'sha': sha,
            'state': 'ok' if applied else 'skipped',
            'changed': refined['changed'],
            'title': refined['title'],
            'description': refined['description'],
            'reply': display_reply,
            'kanban_file': str(board_path),
        }
        (run_dir / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        return report
