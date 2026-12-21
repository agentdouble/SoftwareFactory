import os
import shutil
import sys
import threading
from datetime import datetime, timezone

from .monitor import snapshot

STATES = {'working': 'actif', 'done': 'terminé', 'error': 'échec', 'stopped': 'interrompu',
          'queued': 'en file', 'running': 'en cours', 'retry': 'nouvel essai', 'failed': 'échec',
          'verified': 'vérifiée', 'clarify': 'question en attente', 'approved': 'approuvée',
          'pr_opened': 'PR ouverte', 'merged': 'fusionnée', 'interrupted': 'interrompue',
          'cancelled': 'annulée', 'design_resume': 'reprise design', 'verify_resume': 'reprise vérification'}
ROLES = {'worker': 'Worker', 'coordinator': 'Coordinateur', 'reviewer': 'Vérificateur', 'diagnostician': 'Diagnostic',
         'revision-router': 'Révision', 'design-reviewer': 'Revue design', 'bug-hunter': 'Chasseur de bugs',
         'qa-auditor': 'Audit QA'}


def printable(value):
    return ' '.join(''.join(c if c.isprintable() else ' ' for c in str(value)).split())


def elapsed(agent):
    if not agent['start'] or (agent['state'] != 'working' and not agent['end']):
        return ''
    start = datetime.fromisoformat(agent['start'])
    end = datetime.fromisoformat(agent['end']) if agent['end'] else datetime.now(timezone.utc)
    minutes, seconds = divmod(int(max(0, (end - start).total_seconds())), 60)
    return f'{minutes}:{seconds:02}'


def frame(job):
    if not job:
        return ['SoftwareFactory · En attente d’une demande']
    lines = [f'SoftwareFactory · {job["project"]} · {job["id"][:8]} · {STATES.get(job["state"], job["state"])}']
    for run in job['runs'][-1:]:
        lines.append(f'Tentative {run["attempt"]}')
        agents = run['agents']
        for index, agent in enumerate(agents):
            branch = '└─' if index == len(agents) - 1 else '├─'
            name = ROLES[agent['role']] + (' · ' + agent['task'] if agent['task'] else '')
            pid = f' · PID {agent["pid"]}' if agent['pid'] else ''
            lines.append(f'{branch} {name}   {STATES[agent["state"]]} {elapsed(agent)}{pid}')
    job_pr = job.get('job_pr')
    if job_pr is not None:
        if job_pr.get('url') or job_pr.get('state') == 'error':
            url = job_pr.get('url') or ''
            number = url.rsplit('/', 1)[-1] if url else ''
            label = 'PR #' + number if number.isdecimal() else 'PR'
            lines.append(label)
            if url:
                lines.append(url)
            if job_pr.get('state') != 'opened':
                lines.append(job_pr.get('error') or 'Publication en cours')
    else:
        for publication in job.get('task_prs', []):
            if publication['state'] == 'pending' and not publication['url']:
                continue
            url = publication['url']
            number = url.rsplit('/', 1)[-1] if url else ''
            label = 'PR #' + number if number.isdecimal() else 'PR'
            lines.append(f'{label} · {publication["task"]}')
            if url:
                lines.append(url)
            if publication['state'] != 'opened':
                lines.append(publication['error'] or 'Publication en cours')
    if job['journal']:
        lines.append('› ' + job['journal'][0]['text'])
    return [printable(line) for line in lines]


def follow(store, job=None, *, stopped=None, stream=None):
    stream = stream or sys.stdout
    observing = stopped is None
    stop = threading.Event() if observing else stopped
    interactive = stream.isatty() and os.environ.get('TERM') != 'dumb'
    previous = None
    previous_frame = None
    try:
        if interactive:
            stream.write('\x1b[?1049h\x1b[?25l')
        while True:
            finished = stop.is_set()
            item = snapshot(store, job)['job']
            lines = frame(item)
            if interactive:
                size = shutil.get_terminal_size((100, 24))
                visible = [s[:max(1, size.columns - 1)] for s in lines[:max(1, size.lines - 1)]]
                if visible != previous_frame:
                    stream.write('\x1b[H\x1b[J' + '\n'.join(visible))
                    previous_frame = visible
            elif previous != lines:
                stream.write('\n'.join(lines) + '\n')
            stream.flush()
            previous = lines
            if finished or (observing and job and item['state'] not in ('queued', 'running', 'retry')):
                break
            stop.wait(0.5)
    finally:
        if interactive:
            stream.write('\x1b[?25h\x1b[?1049l')
            if previous:
                stream.write('\n'.join(previous) + '\n')
            stream.flush()
