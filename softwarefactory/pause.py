import json
import os
import shlex
import signal
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from . import merge_queue
from .github import origin as github_origin
from .monitor import controller_present, lock_held
from .process import git
from .storage import Busy, FactoryError

KEY_PAUSE_ALL = 'pause_all'
KEY_PAUSE_PROJECTS = 'pause_projects'
BACKGROUND_ACTIONS = frozenset({'run', 'merge', 'ideas', 'qa', 'unblock'})


def _utc_now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _norm_path(raw):
    text = str(raw or '').strip()
    if not text:
        return None
    try:
        return str(Path(text).expanduser().resolve())
    except OSError:
        return text


def _setting(store, key):
    with store.connection() as db:
        row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return row['value'] if row else None


def _set_setting(store, key, value):
    with store.connection() as db:
        if value is None:
            db.execute('DELETE FROM settings WHERE key=?', (key,))
        else:
            db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, value))


def _load_all_entry(store):
    raw = _setting(store, KEY_PAUSE_ALL)
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {'paused_at': '', 'reason': ''}
    except ValueError:
        return {'paused_at': '', 'reason': ''}


def _load_projects_map(store):
    raw = _setting(store, KEY_PAUSE_PROJECTS)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    cleaned = {}
    for name, entry in data.items():
        key = str(name or '').strip()
        if not key:
            continue
        if isinstance(entry, dict):
            cleaned[key] = {
                'paused_at': str(entry.get('paused_at') or ''),
                'reason': str(entry.get('reason') or ''),
                'repo': str(entry.get('repo') or ''),
            }
        else:
            cleaned[key] = {'paused_at': '', 'reason': '', 'repo': ''}
    return cleaned


def _save_projects_map(store, mapping):
    if not mapping:
        _set_setting(store, KEY_PAUSE_PROJECTS, None)
    else:
        _set_setting(store, KEY_PAUSE_PROJECTS, json.dumps(mapping, ensure_ascii=False, sort_keys=True))


def status(store):
    all_entry = _load_all_entry(store)
    projects = _load_projects_map(store)
    return {
        'paused_all': all_entry is not None,
        'all': all_entry,
        'projects': dict(sorted(projects.items(), key=lambda item: item[0].casefold())),
    }


def is_all_paused(store):
    return _load_all_entry(store) is not None


def _match_project_key(mapping, name):
    target = str(name or '').strip()
    if not target:
        return None
    if target in mapping:
        return target
    needle = target.casefold()
    for key in mapping:
        if key.casefold() == needle:
            return key
    return None


def resolve_project_name(store, target):
    raw = str(target or '').strip()
    if not raw:
        raise FactoryError('Nom de projet requis.')
    registered = [name for name, _ in store.list_projects()]
    if raw in registered:
        return raw
    needle = raw.casefold()
    for name in registered:
        if name.casefold() == needle:
            return name
    path = Path(raw).expanduser()
    if raw == '.' or path.is_dir():
        try:
            root = Path(git(path, 'rev-parse', '--show-toplevel')).resolve()
        except FactoryError:
            root = path.resolve()
        matched = store.projects_for_repo(root)
        if matched:
            return matched[0]
    paused_map = _load_projects_map(store)
    existing_paused = _match_project_key(paused_map, raw)
    if existing_paused:
        return existing_paused
    raise FactoryError(f'Projet inconnu : {raw}')


def pause_info(store, project=None, *, repo=None):
    all_entry = _load_all_entry(store)
    if all_entry is not None:
        return {
            'scope': 'all',
            'project': None,
            'paused_at': str(all_entry.get('paused_at') or ''),
            'reason': str(all_entry.get('reason') or ''),
        }
    projects = _load_projects_map(store)
    if not projects:
        return None
    if project:
        key = _match_project_key(projects, project)
        if key is not None:
            entry = projects[key]
            return {
                'scope': 'project',
                'project': key,
                'paused_at': entry['paused_at'],
                'reason': entry['reason'],
            }
    norm_repo = _norm_path(repo)
    if norm_repo:
        for name, entry in projects.items():
            entry_repo = _norm_path(entry.get('repo'))
            if entry_repo and entry_repo == norm_repo:
                return {
                    'scope': 'project',
                    'project': name,
                    'paused_at': entry['paused_at'],
                    'reason': entry['reason'],
                }
        for name, profile in store.list_projects():
            proj_repo = _norm_path((profile or {}).get('repo'))
            if proj_repo and proj_repo == norm_repo:
                key = _match_project_key(projects, name)
                if key is not None:
                    entry = projects[key]
                    return {
                        'scope': 'project',
                        'project': key,
                        'paused_at': entry['paused_at'],
                        'reason': entry['reason'],
                    }
    return None


def is_paused(store, project=None, *, repo=None):
    return pause_info(store, project, repo=repo) is not None


def paused_message(store, project=None, *, repo=None):
    info = pause_info(store, project, repo=repo)
    if info is None:
        return ''
    reason = info.get('reason') or ''
    suffix = f' ({reason})' if reason else ''
    if info['scope'] == 'all':
        return f'SoftwareFactory est en pause globale{suffix}. Lancer sf unpause --all pour reprendre.'
    name = info['project'] or project
    return f'Le projet {name} est en pause{suffix}. Lancer sf unpause {name} pour reprendre.'


def ensure_not_paused(store, project=None, *, repo=None):
    msg = paused_message(store, project, repo=repo)
    if msg:
        raise FactoryError(msg)


def _process_table():
    try:
        output = subprocess.check_output(['ps', '-axo', 'pid=,ppid=,command='], text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in output.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            rows.append((int(parts[0]), int(parts[1]), parts[2]))
        except ValueError:
            continue
    return rows


def _ancestor_pids(rows, pid):
    parent_by_pid = {row_pid: ppid for row_pid, ppid, _ in rows}
    seen = {pid}
    current = pid
    while current in parent_by_pid:
        parent = parent_by_pid[current]
        if parent <= 1 or parent in seen:
            break
        seen.add(parent)
        current = parent
    return seen


def _parse_desk_task(cmd, home_str):
    if 'softwarefactory.desk_tasks' not in cmd or home_str not in cmd:
        return None
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()
    try:
        idx = tokens.index('softwarefactory.desk_tasks')
    except ValueError:
        return None
    tail = tokens[idx + 1 :]
    if len(tail) < 2:
        return None
    task_home = _norm_path(tail[0])
    if task_home != home_str:
        return None
    return tail[1], tail[2:]


def _project_repo_and_slug(store, project):
    try:
        profile = store.profile(project)
    except FactoryError:
        return None, None
    repo = _norm_path(profile.get('repo'))
    slug = str(profile.get('github_origin') or '').strip().casefold() or None
    if not slug and repo and Path(repo).is_dir():
        try:
            _, detected = github_origin(Path(repo))
            slug = detected.casefold() if detected else None
        except FactoryError:
            slug = None
    return repo, slug


def _task_matches_scope(store, action, action_args, *, project=None, all_projects=False, target_repo=None, target_slug=None):
    if action not in BACKGROUND_ACTIONS:
        return False
    if all_projects:
        return True
    target_cf = str(project or '').casefold()
    if action == 'run' and action_args:
        try:
            return store.job(action_args[0])['project'].casefold() == target_cf
        except FactoryError:
            return False
    if action in ('ideas', 'qa') and action_args:
        return str(action_args[0]).casefold() == target_cf
    if action == 'merge' and len(action_args) >= 2:
        task_repo = _norm_path(action_args[0])
        task_slug = str(action_args[1]).strip().casefold()
        if target_repo and task_repo and task_repo == target_repo:
            return True
        if target_slug and task_slug and task_slug == target_slug:
            return True
        for row in merge_queue.entries(store, task_slug):
            if str(row.get('project') or '').casefold() == target_cf:
                return True
        return False
    if action == 'unblock':
        if action_args:
            try:
                return store.job(action_args[0])['project'].casefold() == target_cf
            except FactoryError:
                return False
        active_path = store.home / 'unblock' / 'active.json'
        if active_path.is_file():
            try:
                data = json.loads(active_path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                data = None
            if isinstance(data, dict):
                if str(data.get('project') or '').casefold() == target_cf:
                    return True
                active_job = data.get('job_id')
                if active_job:
                    try:
                        return store.job(active_job)['project'].casefold() == target_cf
                    except FactoryError:
                        return False
        return False
    return False


def _terminate_pids(root_pids, all_pids, *, timeout=1.5):
    stopped = []
    if not all_pids:
        return stopped
    ordered = [*sorted(root_pids), *sorted(all_pids - root_pids, reverse=True)]
    for pid in ordered:
        try:
            os.kill(pid, signal.SIGTERM)
            stopped.append(pid)
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.monotonic() + max(0.0, float(timeout))
    remaining = set(all_pids)
    while remaining and time.monotonic() < deadline:
        alive = set()
        for pid in remaining:
            try:
                os.kill(pid, 0)
                alive.add(pid)
            except ProcessLookupError:
                pass
            except PermissionError:
                pass
        remaining = alive
        if remaining:
            time.sleep(0.1)
    for pid in sorted(remaining, reverse=True):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    return stopped


def stop_active(store, *, project=None, all_projects=False, reason='', kill_processes=True):
    home_str = _norm_path(store.home)
    target_repo, target_slug = _project_repo_and_slug(store, project) if (project and not all_projects) else (None, None)
    stopped_pids = []
    signaled_run_jobs = set()
    if kill_processes:
        rows = _process_table()
        protected = _ancestor_pids(rows, os.getpid())
        roots = set()
        for pid, _ppid, cmd in rows:
            if pid in protected:
                continue
            parsed = _parse_desk_task(cmd, home_str)
            if not parsed:
                continue
            action, action_args = parsed
            if _task_matches_scope(
                store,
                action,
                action_args,
                project=project,
                all_projects=all_projects,
                target_repo=target_repo,
                target_slug=target_slug,
            ):
                roots.add(pid)
                if action == 'run' and action_args:
                    signaled_run_jobs.add(action_args[0])
        targets = set(roots)
        changed = True
        while changed:
            changed = False
            for pid, ppid, _cmd in rows:
                if ppid in targets and pid not in targets and pid not in protected:
                    targets.add(pid)
                    changed = True
        stopped_pids = _terminate_pids(roots, targets)

    target_cf = str(project or '').casefold()
    paused_jobs = []
    for row in store.list():
        is_signaled = row['id'] in signaled_run_jobs
        if row['state'] != 'running' and not (is_signaled and row['state'] == 'retry'):
            continue
        if not all_projects and str(row['project']).casefold() != target_cf:
            continue
        if controller_present(store.home, row['id']):
            continue
        try:
            with store.claim(row['id']):
                data = store.job(row['id'])
                if data['state'] != 'running' and not (is_signaled and data['state'] == 'retry'):
                    continue
                profile = dict(data['profile'])
                current_attempts = int(profile.get('attempts', 2))
                min_attempts = max(current_attempts, int(data['attempt']) + 1)
                profile['attempts'] = min_attempts
                events = store.events(row['id'])
                last_kind = next((e['kind'] for e in reversed(events) if e['kind'] != 'duration'), None)
                detail = str(reason or '').strip() or (
                    'SoftwareFactory mis en pause globale.' if all_projects else f'Projet {data["project"]} mis en pause.'
                )
                if data['state'] == 'running' or last_kind != 'paused' or current_attempts < min_attempts:
                    store.record(
                        row['id'],
                        'paused',
                        detail,
                        state='retry',
                        profile=json.dumps(profile),
                        feedback='Exécution mise en pause. Examiner le candidat disponible à la reprise.',
                    )
                paused_jobs.append(row['id'])
        except (Busy, FactoryError):
            continue

    requeued_merges = []
    with store.connection() as db:
        working_rows = db.execute("SELECT seq, slug, number, project FROM merge_queue WHERE state='working'").fetchall()
        for row in working_rows:
            if not all_projects and str(row['project']).casefold() != target_cf:
                continue
            if lock_held(merge_queue.directory(store, row['slug']) / 'lock'):
                continue
            db.execute("UPDATE merge_queue SET state='queued' WHERE seq=?", (row['seq'],))
            requeued_merges.append({'slug': row['slug'], 'number': row['number']})

    jobs_dir = store.home / 'unblock' / 'jobs'
    if jobs_dir.is_dir():
        for state_file in list(jobs_dir.glob('*.json')):
            lock_file = state_file.with_suffix('.lock')
            if lock_file.exists() and lock_held(lock_file):
                continue
            remove_job_state = all_projects
            if not remove_job_state:
                try:
                    data = json.loads(state_file.read_text(encoding='utf-8'))
                except (OSError, ValueError):
                    data = None
                if isinstance(data, dict):
                    if str(data.get('project') or '').casefold() == target_cf:
                        remove_job_state = True
                    elif data.get('job_id'):
                        try:
                            if store.job(data['job_id'])['project'].casefold() == target_cf:
                                remove_job_state = True
                        except FactoryError:
                            pass
            if remove_job_state:
                state_file.unlink(missing_ok=True)

    unblock_lock = store.home / 'unblock' / 'unblocker.lock'
    active_path = store.home / 'unblock' / 'active.json'
    if active_path.is_file() and not (unblock_lock.exists() and lock_held(unblock_lock)):
        remove_active = all_projects
        if not remove_active:
            try:
                data = json.loads(active_path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                data = None
            if isinstance(data, dict):
                if str(data.get('project') or '').casefold() == target_cf:
                    remove_active = True
                elif data.get('job_id'):
                    try:
                        if store.job(data['job_id'])['project'].casefold() == target_cf:
                            remove_active = True
                    except FactoryError:
                        pass
        if remove_active:
            active_path.unlink(missing_ok=True)

    return {
        'stopped_pids': stopped_pids,
        'paused_jobs': paused_jobs,
        'requeued_merges': requeued_merges,
    }


def _sync_board_if_configured(factory, *, launch=False):
    from . import kanban

    path = kanban.configured_file(factory.store)
    if path is None:
        return None
    try:
        return kanban.sync_board(factory, kanban_file=path, launch=launch)
    except Exception:
        return None


def _resolved_repo_for_project(store, name, fallback_repo=None):
    try:
        profile = store.profile(name)
        repo = _norm_path((profile or {}).get('repo'))
        if repo:
            return repo
    except FactoryError:
        pass
    return _norm_path(fallback_repo) or ''


def board_payload(store):
    st = status(store)
    items = []
    for name, entry in st['projects'].items():
        repo = _resolved_repo_for_project(store, name, entry.get('repo'))
        item = {'name': name}
        if repo:
            item['path'] = repo
        items.append(item)
    items.sort(key=lambda row: (row['name'].casefold(), row.get('path', '').casefold()))
    return {
        'all': bool(st['paused_all']),
        'projects': items,
    }


def _resolve_or_name(store, name=None, *, repo=None):
    norm_repo = _norm_path(repo)
    if norm_repo:
        try:
            return resolve_project_name(store, norm_repo), norm_repo
        except FactoryError:
            pass
    if name:
        try:
            resolved = resolve_project_name(store, name)
            return resolved, _resolved_repo_for_project(store, resolved, norm_repo)
        except FactoryError:
            return str(name).strip(), norm_repo or ''
    if norm_repo:
        return Path(norm_repo).name, norm_repo
    raise FactoryError('Nom de projet ou chemin requis.')


def pause_project_ref(factory, name=None, *, repo=None, reason='', stop=True, sync_kanban=True):
    store = factory.store
    resolved_name, resolved_repo = _resolve_or_name(store, name, repo=repo)
    cleaned_reason = str(reason or '').strip()
    projects = _load_projects_map(store)
    existing_key = _match_project_key(projects, resolved_name)
    if existing_key and existing_key != resolved_name:
        projects.pop(existing_key, None)
    projects[resolved_name] = {
        'paused_at': _utc_now(),
        'reason': cleaned_reason,
        'repo': resolved_repo,
    }
    _save_projects_map(store, projects)

    stopped = (
        stop_active(store, project=resolved_name, all_projects=False, reason=cleaned_reason)
        if stop
        else {'stopped_pids': [], 'paused_jobs': [], 'requeued_merges': []}
    )
    if sync_kanban:
        _sync_board_if_configured(factory, launch=False)
    return {
        'paused': True,
        'scope': 'project',
        'project': resolved_name,
        'reason': cleaned_reason,
        **stopped,
        'status': status(store),
    }


def unpause_project_ref(factory, name=None, *, repo=None, dispatch=True):
    store = factory.store
    projects = _load_projects_map(store)
    norm_repo = _norm_path(repo)
    key = None
    try:
        resolved_name, _ = _resolve_or_name(store, name, repo=repo)
        key = _match_project_key(projects, resolved_name)
    except FactoryError:
        resolved_name = str(name or '').strip()
    if key is None and norm_repo:
        for proj_name, entry in projects.items():
            entry_repo = _resolved_repo_for_project(store, proj_name, entry.get('repo'))
            if entry_repo and entry_repo == norm_repo:
                key = proj_name
                resolved_name = proj_name
                break
    was_paused = key is not None
    if key is not None:
        projects.pop(key, None)
        _save_projects_map(store, projects)
    dispatched = _sync_board_if_configured(factory, launch=True) if dispatch else None
    return {
        'paused': False,
        'scope': 'project',
        'project': resolved_name,
        'was_paused': was_paused,
        'still_paused_globally': is_all_paused(store),
        'dispatched': dispatched,
        'status': status(store),
    }


def pause_project(factory, project, *, reason='', stop=True, sync_kanban=True):
    store = factory.store
    name = resolve_project_name(store, project)
    cleaned_reason = str(reason or '').strip()
    projects = _load_projects_map(store)
    existing_key = _match_project_key(projects, name)
    if existing_key and existing_key != name:
        projects.pop(existing_key, None)
    projects[name] = {
        'paused_at': _utc_now(),
        'reason': cleaned_reason,
        'repo': _resolved_repo_for_project(store, name),
    }
    _save_projects_map(store, projects)

    stopped = (
        stop_active(store, project=name, all_projects=False, reason=cleaned_reason)
        if stop
        else {'stopped_pids': [], 'paused_jobs': [], 'requeued_merges': []}
    )
    if sync_kanban:
        _sync_board_if_configured(factory, launch=False)
    return {
        'paused': True,
        'scope': 'project',
        'project': name,
        'reason': cleaned_reason,
        **stopped,
        'status': status(store),
    }


def pause_all(factory, *, reason='', stop=True, sync_kanban=True):
    store = factory.store
    cleaned_reason = str(reason or '').strip()
    entry = {'paused_at': _utc_now(), 'reason': cleaned_reason}
    _set_setting(store, KEY_PAUSE_ALL, json.dumps(entry, ensure_ascii=False))

    stopped = (
        stop_active(store, all_projects=True, reason=cleaned_reason)
        if stop
        else {'stopped_pids': [], 'paused_jobs': [], 'requeued_merges': []}
    )
    if sync_kanban:
        _sync_board_if_configured(factory, launch=False)
    return {
        'paused': True,
        'scope': 'all',
        'project': None,
        'reason': cleaned_reason,
        **stopped,
        'status': status(store),
    }


def unpause_project(factory, project, *, dispatch=True):
    store = factory.store
    name = resolve_project_name(store, project)
    projects = _load_projects_map(store)
    key = _match_project_key(projects, name)
    was_paused = key is not None
    if key is not None:
        projects.pop(key, None)
        _save_projects_map(store, projects)
    dispatched = _sync_board_if_configured(factory, launch=True) if dispatch else None
    return {
        'paused': False,
        'scope': 'project',
        'project': name,
        'was_paused': was_paused,
        'still_paused_globally': is_all_paused(store),
        'dispatched': dispatched,
        'status': status(store),
    }


def unpause_all(factory, *, clear_projects=True, dispatch=True):
    store = factory.store
    was_all = is_all_paused(store)
    _set_setting(store, KEY_PAUSE_ALL, None)
    cleared_projects = []
    if clear_projects:
        projects = _load_projects_map(store)
        cleared_projects = sorted(projects.keys(), key=str.casefold)
        _save_projects_map(store, {})
    dispatched = _sync_board_if_configured(factory, launch=True) if dispatch else None
    return {
        'paused': False,
        'scope': 'all',
        'was_paused': was_all or bool(cleared_projects),
        'cleared_projects': cleared_projects,
        'dispatched': dispatched,
        'status': status(store),
    }
