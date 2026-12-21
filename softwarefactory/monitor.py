import fcntl
import json

from .events import event_message
from .storage import FactoryError, latest_task_prs


def lock_held(path):
    try:
        with path.open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        pass
    return False


def controller_present(home, job):
    return lock_held(home / 'runs' / job / 'lock')


def agent_runs(events, state, plan):
    tasks = {t['id']: t for t in (plan or {}).get('tasks', [])}
    runs = []
    nodes = {}

    def node(role, task='', start=None):
        key = (role, task)
        if key not in nodes:
            info = tasks.get(task, {})
            item = dict(role=role, task=task, state='working', start=start, end=None, pid=None,
                        depends=info.get('depends_on', []), instructions=info.get('instructions', ''))
            nodes[key] = item
            runs[-1]['agents'].append(item)
        return nodes[key]

    def stop_pending(when):
        for item in nodes.values():
            if item['state'] == 'working':
                item.update(state='stopped', end=when)

    for event in events:
        kind, detail, when = event['kind'], event['detail'], event['time']
        if kind == 'running':
            stop_pending(when)
            nodes = {}
            runs.append(dict(seq=event['seq'], attempt=detail, start=when, agents=[]))
        if not runs:
            continue
        if kind == 'coordinator_started':
            node('coordinator', start=when)
        elif kind == 'worker_started':
            node('worker', detail, when)
        elif kind == 'review_started':
            node('reviewer', start=when)
        elif kind in ('agent_spawned', 'agent_exited'):
            payload = json.loads(detail)
            item = node(payload['role'], payload['task'])
            if kind == 'agent_spawned':
                item.update(pid=payload['pid'], start=when, end=None, state='working')
            else:
                item.update(state=payload['state'], end=when)
        elif kind in ('question', 'planned', 'verified', 'worker_finished'):
            if kind == 'worker_finished':
                item = node('worker', json.loads(detail)[0])
            else:
                item = node('reviewer' if kind == 'verified' else 'coordinator')
            if item['state'] == 'working':
                item.update(state='done', end=when)
        elif kind in ('interrupted', 'retry', 'failed'):
            stop_pending(when)
    if state != 'running':
        stop_pending(None)
    return runs


NOTICES = {
    'queued': 'Demande en file', 'answer': 'Réponse reçue', 'verified': 'Candidat vérifié',
    'signal_attached': 'Demande associée', 'approved': 'Candidat approuvé', 'pr_opened': 'PR ouverte',
    'merged': 'PR fusionnée', 'interrupted': 'Tentative interrompue', 'failed': 'Demande en échec',
    'resumed': 'Demande reprise', 'paused': 'Projet mis en pause'
}


def journal(events):
    rows = []
    for event in reversed(events):
        kind = event['kind']
        if kind == 'agent_spawned':
            info = json.loads(event['detail'])
            text = f'Processus lancé · PID {info["pid"]}'
        elif kind == 'question':
            text = 'Question · ' + event['detail']
        else:
            text = NOTICES.get(kind) or event_message(event)
        if text:
            rows.append(dict(time=event['time'], kind=kind, text=text[:500]))
        if len(rows) == 60:
            break
    return rows


def snapshot(store, selected=None):
    with store.connection() as db:
        db.execute('BEGIN')
        jobs = [dict(row) for row in db.execute(
            'SELECT id, project, state, substr(request,1,95) AS title FROM jobs ORDER BY rowid DESC')]
        for job in jobs:
            if job['state'] == 'running' and not controller_present(store.home, job['id']):
                job['state'] = 'interrupted'
        if not jobs and not selected:
            return {'jobs': [], 'job': None}
        if not selected:
            selected = next((j['id'] for j in jobs if j['state'] == 'running'), jobs[0]['id'])
        item = next((j for j in jobs if j['id'] == selected), None)
        if item is None:
            raise FactoryError('Demande introuvable')
        row = db.execute('SELECT request, plan, substr(feedback,1,650) AS feedback FROM jobs WHERE id=?',
                         (selected,)).fetchone()
        events = [dict(e) for e in db.execute(
            'SELECT seq, time, kind, detail FROM events WHERE job=? ORDER BY seq', (selected,))]
        publications = latest_task_prs(db, selected)
        jp_row = db.execute('SELECT * FROM job_prs WHERE job=?', (selected,)).fetchone()
        job_pr = dict(jp_row) if jp_row else None
    plan = json.loads(row['plan']) if row['plan'] else {}
    runs = agent_runs(events, item['state'], plan)
    return {'jobs': jobs, 'job': {**item, 'request': row['request'], 'runs': runs, 'journal': journal(events),
                                  'feedback': row['feedback'], 'question': plan.get('question', ''),
                                  'task_prs': publications, 'job_pr': job_pr}}
