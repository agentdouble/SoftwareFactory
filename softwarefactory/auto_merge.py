import json
from datetime import datetime, timezone
from pathlib import Path

from .process import git
from .storage import FactoryError

KEY_AUTO_MERGE_ALL = 'auto_merge_all'
KEY_AUTO_MERGE_PROJECTS = 'auto_merge_projects'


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
    raw = _setting(store, KEY_AUTO_MERGE_ALL)
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {'enabled_at': ''}
    except ValueError:
        return {'enabled_at': ''}


def _load_projects_map(store):
    raw = _setting(store, KEY_AUTO_MERGE_PROJECTS)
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
                'enabled_at': str(entry.get('enabled_at') or ''),
                'repo': str(entry.get('repo') or ''),
            }
        else:
            cleaned[key] = {'enabled_at': '', 'repo': ''}
    return cleaned


def _save_projects_map(store, mapping):
    if not mapping:
        _set_setting(store, KEY_AUTO_MERGE_PROJECTS, None)
    else:
        _set_setting(store, KEY_AUTO_MERGE_PROJECTS, json.dumps(mapping, ensure_ascii=False, sort_keys=True))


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
    enabled_map = _load_projects_map(store)
    existing = _match_project_key(enabled_map, raw)
    if existing:
        return existing
    raise FactoryError(f'Projet inconnu : {raw}')


def _resolve_or_name(store, name=None, *, repo=None):
    norm_repo = _norm_path(repo)
    if norm_repo:
        try:
            matched = store.projects_for_repo(norm_repo)
        except FactoryError:
            matched = []
        if matched:
            resolved = matched[0]
            try:
                repo_path = _norm_path((store.profile(resolved) or {}).get('repo')) or norm_repo
            except FactoryError:
                repo_path = norm_repo
            return resolved, repo_path
    if name:
        try:
            resolved = resolve_project_name(store, name)
            try:
                repo_path = _norm_path((store.profile(resolved) or {}).get('repo')) or norm_repo or ''
            except FactoryError:
                repo_path = norm_repo or ''
            return resolved, repo_path
        except FactoryError:
            return str(name).strip(), norm_repo or ''
    if norm_repo:
        return Path(norm_repo).name, norm_repo
    raise FactoryError('Nom de projet requis.')


def status(store):
    all_entry = _load_all_entry(store)
    projects = _load_projects_map(store)
    return {
        'enabled_all': all_entry is not None,
        'all': all_entry,
        'projects': dict(sorted(projects.items(), key=lambda item: item[0].casefold())),
    }


def is_all_enabled(store):
    return _load_all_entry(store) is not None


def info(store, project=None, *, repo=None):
    all_entry = _load_all_entry(store)
    if all_entry is not None:
        return {
            'scope': 'all',
            'project': None,
            'enabled_at': str(all_entry.get('enabled_at') or ''),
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
                'enabled_at': entry['enabled_at'],
            }
    norm_repo = _norm_path(repo)
    if norm_repo:
        for key, entry in projects.items():
            entry_repo = _norm_path(entry.get('repo'))
            if entry_repo and entry_repo == norm_repo:
                return {
                    'scope': 'project',
                    'project': key,
                    'enabled_at': entry['enabled_at'],
                }
        try:
            for registered_name in store.projects_for_repo(norm_repo):
                key = _match_project_key(projects, registered_name)
                if key is not None:
                    entry = projects[key]
                    return {
                        'scope': 'project',
                        'project': key,
                        'enabled_at': entry['enabled_at'],
                    }
        except FactoryError:
            pass
    return None


def is_enabled(store, project=None, *, repo=None):
    return info(store, project, repo=repo) is not None


def board_payload(store):
    st = status(store)
    projects = []
    seen = set()
    for name, entry in st['projects'].items():
        repo = _norm_path(entry.get('repo'))
        if not repo:
            try:
                repo = _norm_path((store.profile(name) or {}).get('repo'))
            except FactoryError:
                repo = None
        key = repo.casefold() if repo else name.casefold()
        if key in seen:
            continue
        seen.add(key)
        item = {'name': name}
        if repo:
            item['path'] = repo
        projects.append(item)
    projects.sort(key=lambda row: (row['name'].casefold(), row.get('path', '').casefold()))
    return {
        'all': bool(st['enabled_all']),
        'projects': projects,
    }


def _sync_or_dispatch(factory, *, dispatch=False, sync_kanban=True):
    from . import kanban

    if dispatch:
        kanban.dispatch_next(factory)
    elif sync_kanban and kanban.configured_file(factory.store) is not None:
        try:
            kanban.sync_board(factory, launch=False)
        except Exception:
            pass


def enable_all(factory, *, dispatch=True, sync_kanban=True):
    store = factory.store
    entry = {'enabled_at': _utc_now()}
    _set_setting(store, KEY_AUTO_MERGE_ALL, json.dumps(entry, ensure_ascii=False))
    _sync_or_dispatch(factory, dispatch=dispatch, sync_kanban=sync_kanban)
    return {
        'enabled': True,
        'scope': 'all',
        'status': status(store),
    }


def disable_all(factory, *, clear_projects=True, sync_kanban=True):
    store = factory.store
    was_all = is_all_enabled(store)
    projects = _load_projects_map(store)
    _set_setting(store, KEY_AUTO_MERGE_ALL, None)
    cleared = []
    if clear_projects and projects:
        cleared = sorted(projects.keys(), key=str.casefold)
        _save_projects_map(store, {})
    _sync_or_dispatch(factory, dispatch=False, sync_kanban=sync_kanban)
    return {
        'enabled': False,
        'scope': 'all',
        'was_enabled': bool(was_all or cleared),
        'cleared_projects': cleared,
        'status': status(store),
    }


def enable_project(factory, target, *, dispatch=True, sync_kanban=True):
    store = factory.store
    name = resolve_project_name(store, target)
    repo = ''
    try:
        repo = _norm_path((store.profile(name) or {}).get('repo')) or ''
    except FactoryError:
        repo = ''
    projects = _load_projects_map(store)
    existing_key = _match_project_key(projects, name)
    if existing_key and existing_key != name:
        projects.pop(existing_key, None)
    projects[name] = {'enabled_at': _utc_now(), 'repo': repo}
    _save_projects_map(store, projects)
    _sync_or_dispatch(factory, dispatch=dispatch, sync_kanban=sync_kanban)
    return {
        'enabled': True,
        'scope': 'project',
        'project': name,
        'status': status(store),
    }


def disable_project(factory, target, *, sync_kanban=True):
    store = factory.store
    name = resolve_project_name(store, target)
    projects = _load_projects_map(store)
    key = _match_project_key(projects, name)
    was_enabled = key is not None
    if key is not None:
        projects.pop(key, None)
        _save_projects_map(store, projects)
    _sync_or_dispatch(factory, dispatch=False, sync_kanban=sync_kanban)
    return {
        'enabled': False,
        'scope': 'project',
        'project': key or name,
        'was_enabled': was_enabled,
        'still_enabled_globally': is_all_enabled(store),
        'status': status(store),
    }


def enable_project_ref(factory, name=None, *, repo=None, dispatch=False, sync_kanban=False):
    store = factory.store
    resolved_name, resolved_repo = _resolve_or_name(store, name, repo=repo)
    projects = _load_projects_map(store)
    existing_key = _match_project_key(projects, resolved_name)
    if existing_key and existing_key != resolved_name:
        projects.pop(existing_key, None)
    projects[resolved_name] = {'enabled_at': _utc_now(), 'repo': resolved_repo}
    _save_projects_map(store, projects)
    _sync_or_dispatch(factory, dispatch=dispatch, sync_kanban=sync_kanban)
    return {
        'enabled': True,
        'scope': 'project',
        'project': resolved_name,
        'status': status(store),
    }


def disable_project_ref(factory, name=None, *, repo=None, sync_kanban=False):
    store = factory.store
    norm_repo = _norm_path(repo)
    projects = _load_projects_map(store)
    removed = []
    if name:
        key = _match_project_key(projects, name)
        if key is not None:
            projects.pop(key, None)
            removed.append(key)
    if norm_repo:
        for key in list(projects):
            entry_repo = _norm_path(projects[key].get('repo'))
            if entry_repo and entry_repo == norm_repo:
                projects.pop(key, None)
                removed.append(key)
        try:
            for registered_name in store.projects_for_repo(norm_repo):
                key = _match_project_key(projects, registered_name)
                if key is not None:
                    projects.pop(key, None)
                    removed.append(key)
        except FactoryError:
            pass
    if removed:
        _save_projects_map(store, projects)
    _sync_or_dispatch(factory, dispatch=False, sync_kanban=sync_kanban)
    return {
        'enabled': False,
        'removed': removed,
        'status': status(store),
    }
