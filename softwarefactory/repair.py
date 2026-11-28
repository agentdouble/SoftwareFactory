import json

from .proofs import ProofFailure
from .storage import FactoryError


class RepairNeeded(FactoryError):
    def __init__(self, tasks, reason):
        self.tasks = tasks
        super().__init__(reason)


def request_repair(error, plan, diagnose):
    if isinstance(error, ProofFailure):
        if any(r['stage'] == 'baseline' for r in error.failures):
            raise error
        if all(r['state'] == 'failed' and r['owner'] for r in error.failures):
            raise RepairNeeded(sorted({r['owner'] for r in error.failures}), str(error))
    prompt = ('Diagnose the verification failure in this checkout. Inspect the code, plan and failure. '
              'Return only the task IDs whose allowed files need repair. For an environmental or '
              'untestable failure, return no tasks and explain the blocker. Do not edit files.\n'
              + json.dumps(plan, ensure_ascii=False) + '\n' + str(error))
    try:
        decision = diagnose(prompt)
    except (FactoryError, ValueError, OSError) as exc:
        raise RepairNeeded([], f'{error}\nDiagnostic indisponible: {exc}') from exc
    known = {task['id'] for task in plan['tasks']}
    if not isinstance(decision, dict) or not isinstance(decision.get('tasks'), list):
        raise RepairNeeded([], f'{error}\nDiagnostic invalide')
    tasks = decision['tasks']
    reason = decision.get('reason')
    if not isinstance(reason, str) or not reason.strip() or not all(isinstance(t, str) and t in known for t in tasks):
        raise RepairNeeded([], f'{error}\nDiagnostic de correction invalide')
    raise RepairNeeded(sorted(set(tasks)), f'{error}\n{reason}')


def route_revision(feedback, plan, task_prs, route):
    known = {task['id'] for task in plan['tasks']}
    summary = {
        'tasks': [
            {'id': t['id'], 'instructions': t['instructions'], 'files': t['files'], 'depends_on': t['depends_on']}
            for t in plan['tasks']
        ],
        'criteria': plan.get('criteria', []),
        'proofs': [
            {'id': p['id'], 'criterion': p['criterion'], 'owner': p['owner'], 'expected': p['expected']}
            for p in plan.get('proofs', [])
        ],
        'open_prs': [{'task': p['task'], 'url': p['url'], 'state': p['state']} for p in task_prs],
    }
    prompt = (
        'Route this human PR revision request on the current candidate checkout. '
        'Inspect the code, existing plan, criteria, frozen proofs and requested change. '
        'Choose targeted task repair (replan: false, non-empty tasks) ONLY when the requested change fits strictly '
        'inside the existing allowed files of those tasks AND does not contradict any existing criterion or frozen proof expected value. '
        'Choose replan: true (tasks: []) if the change requires editing files outside existing task files, adds or alters '
        'acceptance criteria, or would change what an existing frozen proof expects. '
        'Return a short reason in French. Do not edit files.\n'
        'Plan:\n' + json.dumps(summary, ensure_ascii=False) + '\nRequested revision:\n' + feedback
    )
    decision = route(prompt)
    if (
        not isinstance(decision, dict)
        or not isinstance(decision.get('replan'), bool)
        or not isinstance(decision.get('tasks'), list)
        or not isinstance(decision.get('reason'), str)
        or not decision['reason'].strip()
    ):
        raise FactoryError('Routage de révision invalide.')
    tasks = decision['tasks']
    if not all(isinstance(t, str) and t in known for t in tasks):
        raise FactoryError('Tâche inconnue dans le routage de révision.')
    if decision['replan'] or not tasks:
        return {'replan': True, 'tasks': [], 'reason': decision['reason'].strip()}
    return {'replan': False, 'tasks': sorted(set(tasks)), 'reason': decision['reason'].strip()}
