import copy
import json

from .agents import validate_plan
from .proofs import ProofFailure
from .storage import FactoryError


class RepairNeeded(FactoryError):
    def __init__(self, tasks, reason, *, replan=False, expand_files=None):
        self.tasks = tasks
        self.replan = bool(replan)
        self.expand_files = dict(expand_files) if expand_files else {}
        super().__init__(reason)


def parse_file_expansions(raw, known_tasks):
    """Parse expand_files from schema list [{task, files}] or mapping {task: [files]}."""
    if raw is None:
        return {}
    expansions = {}
    if isinstance(raw, dict):
        items = raw.items()
    elif isinstance(raw, list):
        items = []
        for entry in raw:
            if not isinstance(entry, dict):
                raise FactoryError('extension de fichiers invalide')
            items.append((entry.get('task'), entry.get('files')))
    else:
        raise FactoryError('extension de fichiers invalide')
    for task_id, files in items:
        if not isinstance(task_id, str) or task_id not in known_tasks:
            raise FactoryError(f'tâche inconnue dans expand_files : {task_id!r}')
        if not isinstance(files, list) or not all(isinstance(f, str) and f.strip() for f in files):
            raise FactoryError('liste de fichiers invalide dans expand_files')
        cleaned = [f.strip() for f in files if f.strip()]
        if cleaned:
            existing = expansions.setdefault(task_id, [])
            for path in cleaned:
                if path not in existing:
                    existing.append(path)
    return expansions


def apply_file_expansions(plan, expansions, limit, protected):
    """Return a validated copy of plan with additional allowed files merged into existing tasks."""
    if not expansions:
        return plan
    updated = copy.deepcopy(plan)
    pinned = set()
    for group in (updated.get('proofs') or (), updated.get('regressions') or ()):
        for proof in group:
            if isinstance(proof, dict):
                for path in proof.get('test_files') or ():
                    if isinstance(path, str) and path:
                        pinned.add(path)
    by_id = {task['id']: task for task in updated.get('tasks', []) if isinstance(task, dict)}
    for task_id, extra_files in expansions.items():
        task = by_id.get(task_id)
        if task is None:
            raise FactoryError(f'tâche inconnue dans expand_files : {task_id!r}')
        for path in extra_files:
            if path in pinned:
                raise FactoryError(f'fichier épinglé par une preuve : {path!r}')
            if path not in task['files']:
                task['files'].append(path)
    validate_plan(updated, limit, protected)
    return updated


def request_repair(error, plan, diagnose):
    if isinstance(error, ProofFailure):
        if any(r['stage'] == 'baseline' for r in error.failures):
            raise error
        if all(r['state'] == 'failed' and r['owner'] for r in error.failures):
            raise RepairNeeded(sorted({r['owner'] for r in error.failures}), str(error))
    prompt = (
        'Diagnose the verification failure in this checkout. Inspect the code, plan and failure. '
        'Choose targeted task repair (replan: false, non-empty tasks) whenever fixing the failure or review finding '
        'can be handled by existing tasks:\n'
        '- If the fix fits strictly inside the existing allowed files of those tasks, set expand_files: [].\n'
        '- If the fix only requires adding a few extra files (such as a test file or helper module) to one or more '
        'existing tasks WITHOUT changing acceptance criteria, frozen proof expectations, planned check commands, '
        'or task decomposition, '
        'set replan: false, list those tasks in tasks, and return the extra files in '
        'expand_files: [{"task": "<task_id>", "files": ["path/to/file"]}]. Prefer expand_files over replan whenever possible.\n'
        '- Choose replan: true (tasks: [], expand_files: []) ONLY when acceptance criteria, frozen proofs, '
        'planned check commands (plan.checks), or task structure must change (for example, when a command in '
        'plan.checks is misconfigured or uses wrong flags, paths, or working directory).\n'
        '- Reserve replan: false with tasks: [], expand_files: [] ONLY for genuine external environmental or '
        'untestable blockers that replanning tasks or plan.checks cannot fix, and explain the blocker.\n'
        'Do not edit files.\n'
        + json.dumps(plan, ensure_ascii=False) + '\n' + str(error)
    )
    try:
        decision = diagnose(prompt)
    except (FactoryError, ValueError, OSError) as exc:
        raise RepairNeeded([], f'{error}\nDiagnostic indisponible: {exc}') from exc
    known = {task['id'] for task in plan['tasks']}
    if not isinstance(decision, dict) or not isinstance(decision.get('tasks'), list):
        raise RepairNeeded([], f'{error}\nDiagnostic invalide')
    replan = decision.get('replan', False)
    if not isinstance(replan, bool):
        raise RepairNeeded([], f'{error}\nDiagnostic de correction invalide')
    tasks = decision['tasks']
    reason = decision.get('reason')
    if not isinstance(reason, str) or not reason.strip() or not all(isinstance(t, str) and t in known for t in tasks):
        raise RepairNeeded([], f'{error}\nDiagnostic de correction invalide')
    try:
        expand_files = parse_file_expansions(decision.get('expand_files'), known)
    except FactoryError:
        raise RepairNeeded([], f'{error}\nDiagnostic de correction invalide') from None
    if replan:
        raise RepairNeeded([], f'{error}\n{reason}', replan=True)
    selected = sorted(set(tasks) | set(expand_files))
    raise RepairNeeded(selected, f'{error}\n{reason}', expand_files=expand_files)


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
        'Route this PR revision request on the current candidate checkout. '
        'Inspect the code, existing plan, criteria, frozen proofs and requested change.\n'
        '- Choose targeted task repair (replan: false, non-empty tasks, expand_files: []) when the requested change '
        'fits strictly inside the existing allowed files of those tasks AND does not contradict any existing criterion or frozen proof expected value.\n'
        '- If the change does not contradict existing criteria or frozen proofs and only needs adding a few extra files '
        'to existing tasks, choose replan: false, list those tasks in tasks, and put the extra repo-relative paths in '
        'expand_files: [{"task": "<task_id>", "files": ["path/to/file"]}]. Prefer expand_files over replan whenever possible.\n'
        '- Choose replan: true (tasks: [], expand_files: []) ONLY when acceptance criteria, frozen proof expectations, '
        'or task structure must change.\n'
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
    expand_files = parse_file_expansions(decision.get('expand_files'), known)
    if decision['replan'] or (not tasks and not expand_files):
        return {'replan': True, 'tasks': [], 'expand_files': {}, 'reason': decision['reason'].strip()}
    selected = sorted(set(tasks) | set(expand_files))
    return {
        'replan': False,
        'tasks': selected,
        'expand_files': expand_files,
        'reason': decision['reason'].strip(),
    }
