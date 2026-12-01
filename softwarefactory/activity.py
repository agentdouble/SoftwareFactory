import json
from pathlib import Path

from prompt_toolkit.utils import get_cwidth

from . import merge_queue
from .monitor import agent_runs, controller_present, lock_held
from .terminal import printable


FRAMES = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
ROLES = {
    'coordinator': 'Coordinateur · prépare le plan',
    'coordinator-repair': 'Coordinateur · corrige le plan',
    'reviewer': 'Vérificateur · relit le candidat',
    'reviewer-repair': 'Vérificateur · corrige la revue',
    'design-reviewer': 'Revue design · examine les captures',
    'bug-hunter': 'Chasseur de bugs · tente de casser le candidat',
    'qa-auditor': 'Audit QA · explore le projet',
    'ideator': 'Agent Idées · prépare des propositions',
    'idea-refiner': 'Agent Idées · ajuste une idée',
    'merge-reviewer': 'Mergeur · vérifie la fusion',
    'merge-resolver': 'Mergeur · résout les conflits',
    'unblocker': 'Débloqueur · analyse le blocage',
    'unblocker-fixer': 'Débloqueur · corrige SoftwareFactory',
    'diagnostician': 'Diagnostic · analyse l’échec',
    'revision-router': 'Révision · cible les tâches à modifier',
}
PHASES = {
    'running': 'Préparation de la demande',
    'planned': 'Préparation des tâches',
    'worker_finished': 'Intégration des modifications',
    'integrated': 'Vérification du candidat',
    'check_passed': 'Vérification du candidat',
}


def run_activity(events, plan):
    runs = agent_runs(events, 'running', plan)
    if not runs:
        return []
    actions = []
    for agent in runs[-1]['agents']:
        if agent['state'] == 'working':
            role = agent['role']
            if role == 'worker':
                actions.append('Agent · ' + (agent['instructions'] or agent['task']))
            else:
                actions.append(ROLES.get(role, role))
    if actions:
        return actions
    for event in reversed(events):
        if event['kind'] == 'check_started':
            command = json.loads(event['detail'])[1]
            return ['Tests · ' + Path(command[0]).name]
        if event['kind'] in PHASES:
            return [PHASES[event['kind']]]
    return []


def project_activity(desk):
    store = desk.store
    actions = []
    if desk.job and lock_held(store.home / 'runs' / desk.job / 'conversation.lock'):
        actions.append('Coordinateur · prépare sa réponse')
    with store.connection() as db:
        jobs = db.execute(
            """SELECT id, plan FROM jobs WHERE state='running' AND project=? AND json_extract(profile,'$.repo')=?
                             ORDER BY id=? DESC, rowid""",
            (desk.project, str(desk.repo), desk.job),
        ).fetchall()
        for job, plan in jobs:
            if controller_present(store.home, job):
                events = db.execute(
                    """SELECT seq, kind, detail, time FROM events WHERE job=? AND seq >=
                                    (SELECT MAX(seq) FROM events WHERE job=? AND kind='running') ORDER BY seq""",
                    (job, job),
                ).fetchall()
                actions.extend(run_activity(events, json.loads(plan) if plan else None))
    for row in desk.queue:
        if row['state'] == 'working' and lock_held(merge_queue.directory(store, desk.slug) / 'lock'):
            actions.append(f"Fusion · PR #{row['number']}")
    qa_root = store.home / 'qa'
    if qa_root.is_dir():
        for qa_lock in qa_root.glob('qa-*/lock'):
            if lock_held(qa_lock):
                actions.append(ROLES['qa-auditor'])
                break
    ideas_root = store.home / 'ideas'
    if ideas_root.is_dir():
        for idea_lock in ideas_root.glob('*.lock'):
            if lock_held(idea_lock):
                actions.append(ROLES['ideator'])
                break
    from . import unblocker

    active_unblockers = unblocker.active_runs(store)
    if len(active_unblockers) == 1:
        actions.append(ROLES['unblocker'])
    elif len(active_unblockers) > 1:
        actions.append(f"Débloqueur · {len(active_unblockers)} actifs")
    return [printable(action) for action in actions]


def activity_line(actions, columns, now):
    if not actions or columns <= 0:
        return ''
    spinner = FRAMES[int(now * 6) % len(FRAMES)]
    if columns < 3:
        return spinner
    text = '   ·   '.join(actions)
    if len(actions) > 1 and get_cwidth(text) > columns - 2:
        index = int(now / 3) % len(actions)
        text = f'{index + 1}/{len(actions)} {actions[index]}'
    if get_cwidth(text) > columns - 2:
        width = 0
        for end, char in enumerate(text):
            width += get_cwidth(char)
            if width > columns - 3:
                text = text[:end] + '…'
                break
    return f'{spinner} {text}'
