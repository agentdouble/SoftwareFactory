import json
from datetime import datetime, timezone
from pathlib import Path

from . import auto_merge, ideas
from .storage import FactoryError

KEY_FULL_AUTO_PROJECTS = 'full_auto_projects'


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


def _load_projects_map(store):
    raw = _setting(store, KEY_FULL_AUTO_PROJECTS)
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
                'prev_ideas_enabled': bool(entry.get('prev_ideas_enabled', False)),
                'prev_auto_merge_explicit': bool(entry.get('prev_auto_merge_explicit', False)),
            }
        else:
            cleaned[key] = {
                'enabled_at': '',
                'repo': '',
                'prev_ideas_enabled': False,
                'prev_auto_merge_explicit': False,
            }
    return cleaned


def _save_projects_map(store, mapping):
    if not mapping:
        _set_setting(store, KEY_FULL_AUTO_PROJECTS, None)
    else:
        _set_setting(
            store,
            KEY_FULL_AUTO_PROJECTS,
            json.dumps(mapping, ensure_ascii=False, sort_keys=True),
        )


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


def status(store):
    projects = _load_projects_map(store)
    return {
        'projects': {
            name: {'enabled_at': entry['enabled_at'], 'repo': entry['repo']}
            for name, entry in sorted(projects.items(), key=lambda item: item[0].casefold())
        },
    }


def info(store, project=None, *, repo=None):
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


def _sync_or_dispatch(factory, *, dispatch=False, sync_kanban=True):
    from . import kanban

    if dispatch:
        kanban.dispatch_next(factory)
    elif sync_kanban and kanban.configured_file(factory.store) is not None:
        try:
            kanban.sync_board(factory, launch=False)
        except Exception:
            pass


def enable_project(factory, target, *, dispatch=True, sync_kanban=True):
    store = factory.store
    name = auto_merge.resolve_project_name(store, target)
    profile = store.profile(name)
    repo = _norm_path(profile.get('repo')) or ''
    projects = _load_projects_map(store)
    existing_key = _match_project_key(projects, name)
    existing_entry = projects.pop(existing_key, None) if existing_key else None

    if existing_entry is not None:
        prev_ideas_enabled = bool(existing_entry.get('prev_ideas_enabled', False))
        prev_auto_merge_explicit = bool(existing_entry.get('prev_auto_merge_explicit', False))
    else:
        prev_ideas_enabled = bool(ideas.policy_from_profile(name, profile)['enabled'])
        prev_auto_merge_explicit = bool(
            auto_merge._match_project_key(auto_merge._load_projects_map(store), name)
        )

    projects[name] = {
        'enabled_at': _utc_now(),
        'repo': repo,
        'prev_ideas_enabled': prev_ideas_enabled,
        'prev_auto_merge_explicit': prev_auto_merge_explicit,
    }
    _save_projects_map(store, projects)

    if not ideas.policy_from_profile(name, profile)['enabled']:
        ideas.policy(store, name, enabled=True)
    auto_merge.enable_project(factory, name, dispatch=False, sync_kanban=False)

    _sync_or_dispatch(factory, dispatch=dispatch, sync_kanban=sync_kanban)
    return {
        'enabled': True,
        'project': name,
        'ideas_enabled': True,
        'auto_merge_enabled': True,
        'status': status(store),
    }


def disable_project(factory, target, *, restore_policies=True, sync_kanban=True):
    store = factory.store
    try:
        name = auto_merge.resolve_project_name(store, target)
    except FactoryError:
        projects = _load_projects_map(store)
        key = _match_project_key(projects, target)
        if key is None:
            raise
        name = key
    projects = _load_projects_map(store)
    key = _match_project_key(projects, name)
    entry = projects.pop(key, None) if key is not None else None
    was_enabled = entry is not None
    if was_enabled:
        _save_projects_map(store, projects)
        if restore_policies:
            if not entry.get('prev_ideas_enabled', False):
                try:
                    ideas.policy(store, key, enabled=False)
                except FactoryError:
                    pass
            if not entry.get('prev_auto_merge_explicit', False):
                try:
                    auto_merge.disable_project(factory, key, sync_kanban=False)
                except FactoryError:
                    pass
    _sync_or_dispatch(factory, dispatch=False, sync_kanban=sync_kanban)
    return {
        'enabled': False,
        'project': key or name,
        'was_enabled': was_enabled,
        'status': status(store),
    }
