import json
import re
from pathlib import Path, PurePosixPath
from typing import Protocol

from .process import execute
from .storage import FactoryError


def obj(properties):
    return {'type': 'object', 'properties': properties, 'required': list(properties),
            'additionalProperties': False}


def array(items):
    return {'type': 'array', 'items': items}


STRING = {'type': 'string'}
TASK = obj({'id': STRING, 'instructions': STRING, 'files': array(STRING), 'depends_on': array(STRING),
            'visual': {'type': 'boolean'}})
PROOF = obj({'id': STRING, 'criterion': STRING, 'owner': STRING, 'command': array(STRING),
             'test_files': array(STRING), 'steps': array(STRING), 'expected': STRING,
             'baseline': {'type': ['string', 'null']}})
RECREATED_JOURNEY = obj({'journey': STRING, 'command': array(STRING), 'test_files': array(STRING)})
DESIGN_REVIEW = obj({'copy': array(obj({'id': STRING, 'decision': {'type': 'string', 'enum': [
    'useful', 'decorative', 'ambiguous']}, 'reason': STRING})), 'visualIssues': array(STRING)})
DIAGNOSIS = obj({'tasks': array(STRING), 'reason': STRING})
PLAN = obj({'question': STRING, 'criteria': array(STRING), 'tasks': array(TASK),
            'proofs': array(PROOF), 'recreated_journeys': array(RECREATED_JOURNEY), 'checks': array(array(STRING))})
REVIEW = obj({'results': array(obj({'criterion': STRING, 'passed': {'type': 'boolean'}, 'evidence': STRING}))})


SCHEMAS = {'screenshot-locator': obj({k: STRING for k in ('file', 'test', 'view', 'before', 'name')}),
           'coordinator': PLAN, 'reviewer': REVIEW, 'diagnostician': DIAGNOSIS, 'design-reviewer': DESIGN_REVIEW,
           'merge-reviewer': obj({'approve': {'type': 'boolean'}, 'reason': STRING, 'checks': array(array(STRING))})}


def validate_plan(plan, limit, protected):
    if not isinstance(plan, dict) or not isinstance(plan.get('question'), str):
        raise FactoryError('plan invalide')
    if plan['question'].strip():
        return
    criteria, tasks = plan.get('criteria'), plan.get('tasks')
    if not isinstance(criteria, list) or not criteria or not all(isinstance(c, str) and c.strip() for c in criteria):
        raise FactoryError('critères absents ou invalides')
    if len(set(criteria)) != len(criteria) or not isinstance(tasks, list) or not 1 <= len(tasks) <= limit:
        raise FactoryError('critères dupliqués ou nombre de tâches invalide')
    dependencies = {}
    for task in tasks:
        if not isinstance(task, dict):
            raise FactoryError('tâche invalide')
        if 'visual' in task and not isinstance(task['visual'], bool):
            raise FactoryError('indicateur de modification visuelle invalide')
        name = task.get('id')
        if not isinstance(name, str) or not re.fullmatch(r'[a-z][a-z0-9-]{0,31}', name) or name in dependencies:
            raise FactoryError('identifiant de tâche invalide ou dupliqué')
        if not isinstance(task.get('instructions'), str) or not task['instructions'].strip():
            raise FactoryError('instructions manquantes')
        if not isinstance(task.get('files'), list) or not task['files']:
            raise FactoryError('liste de fichiers requise')
        for path in task['files']:
            if not isinstance(path, str) or not path or PurePosixPath(path).is_absolute() or any(
                p in ('', '.', '..', '.git') for p in path.lower().split('/')
            ) or any(c in path for c in '\\*?[]\n\r\0') or any(
                path == p or path.startswith(p.rstrip('/') + '/') for p in protected
            ):
                raise FactoryError(f'fichier interdit: {path!r}')
        deps = task.get('depends_on')
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            raise FactoryError('dépendances invalides')
        dependencies[name] = set(deps)
    done = set()
    ancestors = {}
    owners = {}
    while len(done) < len(tasks):
        ready = [t for t in tasks if t['id'] not in done and dependencies[t['id']] <= done]
        if not ready:
            raise FactoryError('dépendance inconnue ou cycle')
        for task in ready:
            name = task['id']
            upstream = set(dependencies[name])
            for dep in dependencies[name]:
                upstream.update(ancestors[dep])
            ancestors[name] = upstream
            for path in set(task['files']):
                if owners.get(path, set()) - upstream:
                    raise FactoryError(f'écritures concurrentes sur {path}')
                owners.setdefault(path, set()).add(name)
            done.add(name)


def verdict(review, criteria):
    rows = review.get('results') if isinstance(review, dict) else None
    if not isinstance(rows, list) or len(rows) != len(criteria):
        raise FactoryError('revue incomplète')
    seen = set()
    failures = []
    for row in rows:
        if not isinstance(row, dict) or row.get('criterion') not in criteria or row['criterion'] in seen:
            raise FactoryError('résultat de revue sans critère unique')
        if type(row.get('passed')) is not bool or not isinstance(row.get('evidence'), str) or not row['evidence'].strip():
            raise FactoryError('preuve de revue manquante')
        seen.add(row['criterion'])
        if not row['passed']:
            failures.append(row['evidence'])
    if failures:
        raise FactoryError('revue en échec: ' + ' / '.join(failures))


class Agent(Protocol):
    def invoke(self, role: str, prompt: str, cwd: Path, output: Path, deadline: float | None,
               lock_fd: int, model: str | None) -> dict | str: ...


class CommandAgent:
    def __init__(self, effort='high'):
        self.effort = effort


class Codex(CommandAgent):
    def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model, *, on_spawn=None, images=()):
        output.mkdir(parents=True, exist_ok=True)
        message = output / 'message.txt'
        command = ['codex', '-a', 'never', 'exec', '--ignore-user-config', '--ephemeral',
                   '-c', f'model_reasoning_effort={json.dumps(self.effort)}',
                   '--sandbox', 'workspace-write' if role == 'worker' else 'read-only',
                   '--color', 'never', '--output-last-message', str(message)]
        for image in images:
            command.extend(['--image', str(image)])
        if model:
            command.extend(['--model', model])
        schema = SCHEMAS.get(role)
        if schema:
            schema_file = output / 'schema.json'
            schema_file.write_text(json.dumps(schema))
            command.extend(['--output-schema', str(schema_file)])
        execute([*command, '-'], cwd, output / 'agent.log', deadline, lock_fd, prompt, on_spawn=on_spawn)
        if not message.exists():
            raise FactoryError(f'{role}: réponse absente')
        result = message.read_text().strip()
        return json.loads(result) if schema else result
