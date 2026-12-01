import json
import os
import re
import unicodedata
from pathlib import Path, PurePosixPath
from typing import Protocol

from .process import execute
from .storage import FactoryError


class ReviewFormatError(FactoryError):
    pass


def obj(properties):
    return {'type': 'object', 'properties': properties, 'required': list(properties),
            'additionalProperties': False}


def array(items):
    return {'type': 'array', 'items': items}


STRING = {'type': 'string'}
SEVERITIES = ('critical', 'high', 'medium', 'low')
BLOCKING_SEVERITIES = frozenset({'critical', 'high'})
CATEGORIES = (
    'logic', 'edge-case', 'regression', 'error-handling',
    'concurrency', 'security', 'ui-runtime', 'missing-test', 'contract',
)
TASK = obj({'id': STRING, 'instructions': STRING, 'files': array(STRING), 'depends_on': array(STRING),
            'visual': {'type': 'boolean'}, 'hints': array(STRING)})
PROOF = obj({'id': STRING, 'criterion': STRING, 'owner': STRING, 'command': array(STRING),
             'test_files': array(STRING), 'steps': array(STRING), 'expected': STRING,
             'baseline': {'type': ['string', 'null']}})
RECREATED_JOURNEY = obj({'journey': STRING, 'command': array(STRING), 'test_files': array(STRING)})
DESIGN_REVIEW = obj({'copy': array(obj({'id': STRING, 'decision': {'type': 'string', 'enum': [
    'useful', 'decorative', 'ambiguous']}, 'reason': STRING})), 'visualIssues': array(STRING)})
FILE_EXPANSION = obj({'task': STRING, 'files': array(STRING)})
DIAGNOSIS = obj({
    'tasks': array(STRING),
    'expand_files': array(FILE_EXPANSION),
    'replan': {'type': 'boolean'},
    'reason': STRING,
})
REVISION_ROUTE = obj({
    'tasks': array(STRING),
    'expand_files': array(FILE_EXPANSION),
    'replan': {'type': 'boolean'},
    'reason': STRING,
})
FINDING = obj({
    'severity': {'type': 'string', 'enum': list(SEVERITIES)},
    'category': {'type': 'string', 'enum': list(CATEGORIES)},
    'file': STRING,
    'title': STRING,
    'detail': STRING,
    'reproduction': STRING,
})
BUG_FINDING = obj({
    'severity': {'type': 'string', 'enum': list(SEVERITIES)},
    'category': {'type': 'string', 'enum': list(CATEGORIES)},
    'file': STRING,
    'title': STRING,
    'detail': STRING,
    'reproduction': STRING,
    'repro_command': array(STRING),
})
PLAN = obj({'question': STRING, 'criteria': array(STRING), 'tasks': array(TASK),
            'proofs': array(PROOF), 'recreated_journeys': array(RECREATED_JOURNEY), 'checks': array(array(STRING))})
REVIEW = obj({
    'results': array(obj({'criterion': STRING, 'passed': {'type': 'boolean'}, 'evidence': STRING})),
    'findings': array(FINDING),
})
BUG_HUNT = obj({'summary': STRING, 'findings': array(BUG_FINDING)})
MERGE_REVIEW = obj({
    'approve': {'type': 'boolean'},
    'reason': STRING,
    'checks': array(array(STRING)),
    'findings': array(FINDING),
})
IDEA_ITEM = obj({
    'title': STRING,
    'description': STRING,
    'rationale': STRING,
})
IDEAS = obj({
    'summary': STRING,
    'ideas': array(IDEA_ITEM),
})
IDEA_REFINEMENT = obj({
    'title': STRING,
    'description': STRING,
    'reply': STRING,
    'changed': {'type': 'boolean'},
})
MERGE_CONFLICT = obj({
    'resolved': {'type': 'boolean'},
    'summary': STRING,
})
UNBLOCK_DIAGNOSIS = obj({
    'category': {'type': 'string', 'enum': ['sf_bug', 'transient', 'task_guidance', 'merge_blocked', 'needs_human']},
    'action': {'type': 'string', 'enum': ['fix_sf', 'resume_job', 'revise_job', 'requeue_merge', 'republish_pr', 'escalate_human']},
    'summary': STRING,
    'sf_fix_instructions': STRING,
    'sf_test_modules': array(STRING),
    'resume_feedback': STRING,
    'human_message': STRING,
    'related_job_ids': array(STRING),
})
UNBLOCK_SF_FIX = obj({
    'fixed': {'type': 'boolean'},
    'summary': STRING,
    'test_modules': array(STRING),
    'commit_message': STRING,
})

WRITE_ROLES = frozenset({'worker', 'merge-resolver', 'unblocker-fixer'})

SCHEMAS = {'screenshot-locator': obj({k: STRING for k in ('file', 'test', 'view', 'before', 'name')}),
           'coordinator': PLAN, 'coordinator-repair': PLAN, 'reviewer': REVIEW, 'reviewer-repair': REVIEW,
           'diagnostician': DIAGNOSIS, 'revision-router': REVISION_ROUTE, 'design-reviewer': DESIGN_REVIEW,
           'bug-hunter': BUG_HUNT, 'qa-auditor': BUG_HUNT, 'merge-reviewer': MERGE_REVIEW, 'ideator': IDEAS,
           'idea-refiner': IDEA_REFINEMENT,
           'merge-resolver': MERGE_CONFLICT, 'unblocker': UNBLOCK_DIAGNOSIS, 'unblocker-fixer': UNBLOCK_SF_FIX}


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
        if 'hints' in task and (not isinstance(task['hints'], list) or not all(isinstance(h, str) for h in task['hints'])):
            raise FactoryError('indices de tâche invalides')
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


def validate_findings(raw, *, allow_probe=False):
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise FactoryError('liste de bugs détectés invalide')
    findings = []
    for row in raw:
        if not isinstance(row, dict):
            raise FactoryError('signalement de bug invalide')
        severity = row.get('severity')
        category = row.get('category')
        title = row.get('title')
        detail = row.get('detail')
        file_path = row.get('file', '')
        reproduction = row.get('reproduction', '')
        if severity not in SEVERITIES or category not in CATEGORIES:
            raise FactoryError('sévérité ou catégorie de bug invalide')
        if not isinstance(title, str) or not title.strip() or not isinstance(detail, str) or not detail.strip():
            raise FactoryError('titre et détail requis pour chaque bug signalé')
        if not isinstance(file_path, str) or not isinstance(reproduction, str):
            raise FactoryError('fichier ou reproduction invalide pour un bug signalé')
        item = dict(
            severity=severity,
            category=category,
            file=file_path.strip(),
            title=title.strip(),
            detail=detail.strip(),
            reproduction=reproduction.strip(),
        )
        if allow_probe:
            probe = row.get('repro_command', [])
            if not isinstance(probe, list) or not all(isinstance(a, str) and a and '\0' not in a for a in probe):
                raise FactoryError('commande de reproduction de bug invalide')
            item['repro_command'] = list(probe)
        findings.append(item)
    return findings


_CRITERION_TRANSLATION = str.maketrans({
    '\u2018': "'",
    '\u2019': "'",
    '\u201a': "'",
    '\u201b': "'",
    '\u2032': "'",
    '\u02bc': "'",
    '\u201c': '"',
    '\u201d': '"',
    '\u201e': '"',
    '\u201f': '"',
    '\u2033': '"',
    '\u2010': '-',
    '\u2011': '-',
    '\u2012': '-',
    '\u2013': '-',
    '\u2014': '-',
    '\u2015': '-',
    '\u2212': '-',
})
_LEADING_INDEX_RE = re.compile(
    r'^(?:(?:\[\s*\d+\s*\]|\(\s*\d+\s*\)|\d+\s*[.):-])|[-*•])\s+'
)


def _normalize_criterion(text):
    normalized = unicodedata.normalize('NFKC', text).translate(_CRITERION_TRANSLATION)
    normalized = ' '.join(normalized.split())
    while True:
        stripped = _LEADING_INDEX_RE.sub('', normalized)
        if not stripped or stripped == normalized:
            break
        normalized = stripped
    normalized = normalized.rstrip('.; \t')
    return normalized.casefold()


def _match_review_criteria(rows, criteria):
    criteria_set = set(criteria)
    seen = set()
    unmatched_rows = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('criterion'), str):
            raise ReviewFormatError('résultat de revue sans critère unique')
        raw = row['criterion']
        if raw in criteria_set:
            if raw in seen:
                raise ReviewFormatError('résultat de revue sans critère unique')
            seen.add(raw)
        else:
            unmatched_rows.append(row)
    if unmatched_rows:
        by_norm = {}
        for criterion in criteria:
            if criterion in seen:
                continue
            key = _normalize_criterion(criterion)
            if key:
                by_norm.setdefault(key, []).append(criterion)
        for row in unmatched_rows:
            key = _normalize_criterion(row['criterion'])
            matches = by_norm.get(key, ())
            if len(matches) != 1 or matches[0] in seen:
                raise ReviewFormatError('résultat de revue sans critère unique')
            seen.add(matches[0])


def verdict(review, criteria):
    rows = review.get('results') if isinstance(review, dict) else None
    if not isinstance(rows, list) or len(rows) != len(criteria):
        raise ReviewFormatError('revue incomplète')
    _match_review_criteria(rows, criteria)
    failures = []
    for row in rows:
        if type(row.get('passed')) is not bool or not isinstance(row.get('evidence'), str) or not row['evidence'].strip():
            raise ReviewFormatError('preuve de revue manquante')
        if not row['passed']:
            failures.append(row['evidence'])
    try:
        findings = validate_findings(review.get('findings'))
    except FactoryError as exc:
        raise ReviewFormatError(str(exc)) from exc
    for finding in findings:
        if finding['severity'] in BLOCKING_SEVERITIES:
            loc = f" ({finding['file']})" if finding['file'] else ''
            repro = f" · repro: {finding['reproduction']}" if finding['reproduction'] else ''
            failures.append(
                f"[{finding['severity']}/{finding['category']}] {finding['title']}{loc}: {finding['detail']}{repro}"
            )
    if failures:
        raise FactoryError('revue en échec: ' + ' / '.join(failures))
    return findings


class Agent(Protocol):
    def invoke(self, role: str, prompt: str, cwd: Path, output: Path, deadline: float | None,
               lock_fd: int, model: str | None) -> dict | str: ...


class CommandAgent:
    def __init__(self, effort='high'):
        self.effort = effort


class Codex(CommandAgent):
    def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model, *, on_spawn=None, images=(), extra_env=None):
        output.mkdir(parents=True, exist_ok=True)
        message = output / 'message.txt'
        command = ['codex', '-a', 'never', 'exec', '--ignore-user-config', '--ephemeral',
                   '-c', f'model_reasoning_effort={json.dumps(self.effort)}',
                   '--sandbox', 'workspace-write' if role in WRITE_ROLES else 'read-only',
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
        env = None
        if extra_env:
            env = dict(os.environ)
            env.update(extra_env)
        execute([*command, '-'], cwd, output / 'agent.log', deadline, lock_fd, prompt, env=env, on_spawn=on_spawn)
        if not message.exists():
            raise FactoryError(f'{role}: réponse absente')
        result = message.read_text().strip()
        return json.loads(result) if schema else result
