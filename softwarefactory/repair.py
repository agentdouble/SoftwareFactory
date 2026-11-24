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
