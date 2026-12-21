from difflib import SequenceMatcher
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
            'visual': {'type': 'boolean'}, 'hints': array(STRING),
            'validation_criteria': array(STRING), 'verify_commands': array(array(STRING))})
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
        if 'validation_criteria' in task:
            task_criteria = task['validation_criteria']
            if not isinstance(task_criteria, list) or not all(isinstance(c, str) and c.strip() for c in task_criteria):
                raise FactoryError('critères de validation de tâche invalides')
        if 'verify_commands' in task:
            verify_commands = task['verify_commands']
            if not isinstance(verify_commands, list):
                raise FactoryError('commandes de validation de tâche invalides')
            for cmd in verify_commands:
                if (
                    not isinstance(cmd, list)
                    or not cmd
                    or not all(isinstance(arg, str) and arg and '\0' not in arg for arg in cmd)
                    or not cmd[0].strip()
                ):
                    raise FactoryError('commandes de validation de tâche invalides')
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
    '\u00ab': '"',
    '\u00bb': '"',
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
    '\u2026': '...',
})
_SURROGATE_PAIR_RE = re.compile(
    r'\\u([dD][89aAbB][0-9a-fA-F]{2})\\u([dD][c-fC-F][0-9a-fA-F]{2})'
)
_UNICODE_ESCAPE_RE = re.compile(r'\\u([0-9a-fA-F]{4})')
_FRENCH_OPEN_QUOTE_SPACE_RE = re.compile(r'«\s+')
_FRENCH_CLOSE_QUOTE_SPACE_RE = re.compile(r'\s+»')
_FRENCH_PUNCT_SPACE_RE = re.compile(r'\s+([:;?!])')
_MARKDOWN_DELIM_RE = re.compile(r'[`*_]+')
_LEADING_INDEX_RE = re.compile(
    r'^(?:(?:\[\s*\d+\s*\]|\(\s*\d+\s*\)|\d+\s*[.):-])|[-*•])\s+'
)


def _decode_unicode_escapes(text):
    if '\\u' not in text:
        return text
    text = _SURROGATE_PAIR_RE.sub(
        lambda m: chr(0x10000 + ((int(m.group(1), 16) - 0xD800) << 10) + (int(m.group(2), 16) - 0xDC00)),
        text,
    )
    return _UNICODE_ESCAPE_RE.sub(
        lambda m: m.group(0) if 0xD800 <= (cp := int(m.group(1), 16)) <= 0xDFFF else chr(cp),
        text,
    )


def _normalize_criterion(text):
    normalized = unicodedata.normalize('NFKC', _decode_unicode_escapes(text))
    normalized = _FRENCH_OPEN_QUOTE_SPACE_RE.sub('«', normalized)
    normalized = _FRENCH_CLOSE_QUOTE_SPACE_RE.sub('»', normalized)
    normalized = _FRENCH_PUNCT_SPACE_RE.sub(r'\1', normalized)
    normalized = normalized.translate(_CRITERION_TRANSLATION)
    normalized = ' '.join(normalized.split())
    while True:
        stripped = _LEADING_INDEX_RE.sub('', normalized)
        if not stripped or stripped == normalized:
            break
        normalized = stripped
    normalized = normalized.rstrip('.;: \t')
    return normalized.casefold()


def _loose_criterion(text):
    normalized = _normalize_criterion(text)
    decomposed = ''.join(
        ch for ch in unicodedata.normalize('NFD', normalized)
        if unicodedata.category(ch) != 'Mn'
    )
    without_markdown = _MARKDOWN_DELIM_RE.sub('', decomposed)
    alnum_spaced = ''.join(ch if ch.isalnum() else ' ' for ch in without_markdown)
    return ' '.join(alnum_spaced.split())


def _is_truncated_prefix_text(prefix, target):
    if not prefix or not target or len(prefix) >= len(target):
        return False
    if not target.startswith(prefix):
        return False
    return len(prefix) >= 24 or (len(prefix) >= 12 and len(prefix) * 2 >= len(target))


def _is_truncated_prefix(row_norm, row_loose, crit_norm, crit_loose):
    return (
        _is_truncated_prefix_text(row_norm.rstrip('.,;: \t'), crit_norm.rstrip('.,;: \t'))
        or _is_truncated_prefix_text(row_loose, crit_loose)
    )


def _match_by_key(remaining_rows, remaining_criteria, key_fn, seen, matched, duplicate_items):
    seen_keys = {key for c in seen if (key := key_fn(c))}
    by_crit_key = {}
    for crit in remaining_criteria:
        key = key_fn(crit)
        if key:
            by_crit_key.setdefault(key, []).append(crit)
    by_row_key = {}
    for idx, raw in remaining_rows:
        key = key_fn(raw)
        if key:
            by_row_key.setdefault(key, []).append((idx, raw))

    next_rows = []
    for idx, raw in remaining_rows:
        key = key_fn(raw)
        if not key:
            next_rows.append((idx, raw))
            continue
        crit_matches = by_crit_key.get(key, ())
        row_matches = by_row_key.get(key, ())
        if len(crit_matches) == 1 and len(row_matches) == 1:
            crit = crit_matches[0]
            matched[idx] = crit
            seen.add(crit)
            seen_keys.add(key)
        elif (len(crit_matches) == 1 and len(row_matches) > 1) or (not crit_matches and key in seen_keys):
            duplicate_items.append((idx, raw))
        else:
            next_rows.append((idx, raw))
    next_criteria = [c for c in remaining_criteria if c not in seen]
    return next_rows, next_criteria


def _resolve_review_criteria(rows, criteria):
    if not isinstance(rows, list):
        return {}, list(criteria), [], []
    criteria_set = set(criteria)
    matched = {}
    seen = set()
    duplicate_items = []
    unmatched_items = []
    remaining_rows = []

    # Pass 1: exact match
    for idx, row in enumerate(rows):
        if not isinstance(row, dict) or not isinstance(row.get('criterion'), str):
            unmatched_items.append((idx, row.get('criterion') if isinstance(row, dict) else row))
            continue
        raw = row['criterion']
        if raw in criteria_set:
            if raw in seen:
                duplicate_items.append((idx, raw))
            else:
                matched[idx] = raw
                seen.add(raw)
        else:
            remaining_rows.append((idx, raw))

    remaining_criteria = [c for c in criteria if c not in seen]

    # Pass 2: normalized match (1-to-1 unique)
    if remaining_rows:
        remaining_rows, remaining_criteria = _match_by_key(
            remaining_rows, remaining_criteria, _normalize_criterion,
            seen, matched, duplicate_items,
        )

    # Pass 3: loose match (accent/markdown/punctuation-insensitive, 1-to-1 unique)
    if remaining_rows:
        remaining_rows, remaining_criteria = _match_by_key(
            remaining_rows, remaining_criteria, _loose_criterion,
            seen, matched, duplicate_items,
        )

    # Pass 4: unambiguous truncated prefix
    if remaining_rows and remaining_criteria:
        norm_by_crit = {c: _normalize_criterion(c) for c in criteria}
        loose_by_crit = {c: _loose_criterion(c) for c in criteria}
        remaining_criteria_set = set(remaining_criteria)
        row_candidates = {}
        crit_candidates = {}
        for idx, raw in remaining_rows:
            r_norm = _normalize_criterion(raw)
            r_loose = _loose_criterion(raw)
            hits_all = [
                c for c in criteria
                if _is_truncated_prefix(r_norm, r_loose, norm_by_crit[c], loose_by_crit[c])
            ]
            if len(hits_all) == 1 and hits_all[0] in remaining_criteria_set:
                target = hits_all[0]
                row_candidates[idx] = target
                crit_candidates.setdefault(target, []).append(idx)
            elif hits_all:
                for target in hits_all:
                    if target in remaining_criteria_set:
                        crit_candidates.setdefault(target, []).append(idx)
        for idx, target in row_candidates.items():
            if len(crit_candidates.get(target, ())) == 1:
                matched[idx] = target
                seen.add(target)
        remaining_rows = [(idx, raw) for idx, raw in remaining_rows if idx not in matched]
        remaining_criteria = [c for c in remaining_criteria if c not in seen]

    # Pass 5: unambiguous minor typo via SequenceMatcher on _loose_criterion
    if remaining_rows and remaining_criteria:
        loose_by_crit = {c: _loose_criterion(c) for c in criteria}
        loose_by_row = {idx: _loose_criterion(raw) for idx, raw in remaining_rows}
        seen_criteria = [c for c in criteria if c in seen]
        scores = {}
        for idx, _raw in remaining_rows:
            r_loose = loose_by_row[idx]
            if not r_loose:
                continue
            scores[idx] = {
                c: SequenceMatcher(None, r_loose, loose_by_crit[c]).ratio()
                for c in remaining_criteria
                if loose_by_crit[c]
            }
        best_crit_for_row = {}
        for idx, crit_scores in scores.items():
            if len(loose_by_row[idx]) < 12 or not crit_scores:
                continue
            ranked = sorted(crit_scores.items(), key=lambda kv: kv[1], reverse=True)
            top_crit, top_score = ranked[0]
            if len(loose_by_crit[top_crit]) < 12 or top_score < 0.86:
                continue
            second_remaining = ranked[1][1] if len(ranked) > 1 else 0.0
            best_seen = max(
                (
                    SequenceMatcher(None, loose_by_row[idx], loose_by_crit[sc]).ratio()
                    for sc in seen_criteria
                    if loose_by_crit[sc]
                ),
                default=0.0,
            )
            if top_score - max(second_remaining, best_seen) < 0.08:
                continue
            best_crit_for_row[idx] = top_crit

        best_row_for_crit = {}
        for c in remaining_criteria:
            if len(loose_by_crit[c]) < 12:
                continue
            row_scores = [(idx, scores[idx][c]) for idx in scores if c in scores[idx]]
            if not row_scores:
                continue
            ranked = sorted(row_scores, key=lambda kv: kv[1], reverse=True)
            top_idx, top_score = ranked[0]
            if len(loose_by_row[top_idx]) < 12 or top_score < 0.86:
                continue
            second_score = ranked[1][1] if len(ranked) > 1 else 0.0
            if top_score - second_score < 0.08:
                continue
            best_row_for_crit[c] = top_idx

        for idx, crit in best_crit_for_row.items():
            if best_row_for_crit.get(crit) == idx:
                matched[idx] = crit
                seen.add(crit)
        remaining_rows = [(idx, raw) for idx, raw in remaining_rows if idx not in matched]
        remaining_criteria = [c for c in remaining_criteria if c not in seen]

    unmatched_items.extend(remaining_rows)
    unmatched_items.sort(key=lambda item: item[0])
    duplicate_items.sort(key=lambda item: item[0])
    missing = [c for c in criteria if c not in seen]
    unmatched = [val for _idx, val in unmatched_items]
    duplicates = [val for _idx, val in duplicate_items]
    return matched, missing, unmatched, duplicates


def _match_review_criteria(rows, criteria):
    matched, missing, unmatched, duplicates = _resolve_review_criteria(rows, criteria)
    if missing or unmatched or duplicates or len(matched) != len(criteria) or len(matched) != len(rows):
        raise ReviewFormatError('résultat de revue sans critère unique')
    return matched


def canonicalize_review_criteria(review, criteria):
    if not isinstance(review, dict) or not isinstance(review.get('results'), list):
        return review, False
    rows = review['results']
    try:
        matched = _match_review_criteria(rows, criteria)
    except ReviewFormatError:
        return review, False
    if all(rows[idx]['criterion'] == matched[idx] for idx in range(len(rows))):
        return review, False
    canonical_rows = [{**row, 'criterion': matched[idx]} for idx, row in enumerate(rows)]
    return {**review, 'results': canonical_rows}, True


def describe_review_criteria_mismatch(rows, criteria):
    _matched, missing, unmatched, duplicates = _resolve_review_criteria(rows, criteria)
    return {'missing': missing, 'unmatched': unmatched, 'duplicates': duplicates}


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
