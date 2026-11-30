import json

from .monitor import controller_present
from .storage import FactoryError

KEY_TASKS = 'kanban_max_parallel'
KEY_TASKS_PER_PROJECT = 'kanban_max_parallel_per_project'
KEY_WORKERS = 'worker_parallel'
KEY_UNBLOCKERS = 'unblock_max_parallel'

DEFAULT_TASKS = 2
MIN_TASKS = 1
MAX_TASKS = 20

DEFAULT_TASKS_PER_PROJECT = 0
MIN_TASKS_PER_PROJECT = 0
MAX_TASKS_PER_PROJECT = 20

DEFAULT_WORKERS = 2
MIN_WORKERS = 1
MAX_WORKERS = 12

DEFAULT_UNBLOCKERS = 1
MIN_UNBLOCKERS = 1
MAX_UNBLOCKERS = 6


def _setting(store, key):
    with store.connection() as db:
        row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return row['value'] if row else None


def _set_setting(store, key, value):
    with store.connection() as db:
        if value is None:
            db.execute('DELETE FROM settings WHERE key=?', (key,))
        else:
            db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, str(value)))


def _parse_bound(raw, label, low, high):
    try:
        parsed = int(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise FactoryError(f'{label} doit être un entier.') from exc
    if not low <= parsed <= high:
        raise FactoryError(f'{label} doit être compris entre {low} et {high}.')
    return parsed


def _read_int(store, key, default, low, high):
    raw = _setting(store, key)
    if raw is None:
        return default
    try:
        return max(low, min(high, int(raw)))
    except ValueError:
        return default


def default_workers(store):
    return _read_int(store, KEY_WORKERS, DEFAULT_WORKERS, MIN_WORKERS, MAX_WORKERS)


def has_worker_override(store):
    return _setting(store, KEY_WORKERS) is not None


def current(store):
    return {
        'tasks': _read_int(store, KEY_TASKS, DEFAULT_TASKS, MIN_TASKS, MAX_TASKS),
        'tasks_per_project': _read_int(
            store,
            KEY_TASKS_PER_PROJECT,
            DEFAULT_TASKS_PER_PROJECT,
            MIN_TASKS_PER_PROJECT,
            MAX_TASKS_PER_PROJECT,
        ),
        'workers': default_workers(store),
        'unblockers': _read_int(store, KEY_UNBLOCKERS, DEFAULT_UNBLOCKERS, MIN_UNBLOCKERS, MAX_UNBLOCKERS),
    }


def _apply_workers_to_store(store, workers):
    with store.connection() as db:
        projects = db.execute('SELECT name, profile FROM projects').fetchall()
        for row in projects:
            profile = json.loads(row['profile'])
            if profile.get('parallel') != workers:
                profile['parallel'] = workers
                db.execute('UPDATE projects SET profile=? WHERE name=?', (json.dumps(profile), row['name']))
        pending_jobs = db.execute(
            "SELECT id, profile FROM jobs WHERE state IN ('queued','retry','design_resume','verify_resume')"
        ).fetchall()
        for row in pending_jobs:
            profile = json.loads(row['profile'])
            if profile.get('parallel') != workers:
                profile['parallel'] = workers
                db.execute('UPDATE jobs SET profile=? WHERE id=?', (json.dumps(profile), row['id']))


def configure(
    store,
    *,
    tasks=None,
    tasks_per_project=None,
    workers=None,
    unblockers=None,
    factory=None,
    dispatch=False,
):
    if tasks is not None:
        parsed = _parse_bound(tasks, 'Le nombre de tâches en parallèle', MIN_TASKS, MAX_TASKS)
        _set_setting(store, KEY_TASKS, parsed)
    if tasks_per_project is not None:
        parsed = _parse_bound(
            tasks_per_project,
            'Le plafond de tâches par projet',
            MIN_TASKS_PER_PROJECT,
            MAX_TASKS_PER_PROJECT,
        )
        _set_setting(store, KEY_TASKS_PER_PROJECT, parsed)
    if workers is not None:
        parsed = _parse_bound(workers, 'Le nombre de workers par tâche', MIN_WORKERS, MAX_WORKERS)
        _set_setting(store, KEY_WORKERS, parsed)
        _apply_workers_to_store(store, parsed)
    if unblockers is not None:
        parsed = _parse_bound(
            unblockers,
            'Le nombre de débloqueurs en parallèle',
            MIN_UNBLOCKERS,
            MAX_UNBLOCKERS,
        )
        _set_setting(store, KEY_UNBLOCKERS, parsed)

    result = current(store)
    if dispatch and factory is not None:
        from . import kanban

        kanban.dispatch_next(factory)
    return result


def live_usage(store):
    from . import unblocker

    by_project = {}
    running_total = 0
    for row in store.list():
        if row['state'] == 'running' and controller_present(store.home, row['id']):
            running_total += 1
            proj = row['project']
            by_project[proj] = by_project.get(proj, 0) + 1
    active_unblockers = unblocker.active_runs(store)
    return {
        'tasks_running': running_total,
        'tasks_by_project': dict(sorted(by_project.items(), key=lambda item: item[0].casefold())),
        'unblockers_running': len(active_unblockers),
        'active_unblocker_jobs': [item.get('job_id') for item in active_unblockers if item.get('job_id')],
    }


def format_summary(cfg):
    t = cfg['tasks']
    per_proj = cfg['tasks_per_project']
    w = cfg['workers']
    u = cfg['unblockers']
    t_label = f"{t} tâche{'s' if t > 1 else ''}"
    if per_proj > 0:
        t_label += f' (max {per_proj}/projet)'
    w_label = f"{w} worker{'s' if w > 1 else ''}/tâche"
    u_label = f"{u} débloqueur{'s' if u > 1 else ''}"
    return f'{t_label} · {w_label} · {u_label}'
