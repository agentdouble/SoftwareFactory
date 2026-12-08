import hashlib
import json
import tempfile
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import usage
from .agents import CATEGORIES, SEVERITIES
from .branches import DEV, development_base
from .bug_hunt import verify_repro
from .checks import validate_checks
from .process import git
from .project_memory import catalog, repository
from .storage import FactoryError


SEVERITY_RANK = {'critical': 4, 'high': 3, 'medium': 2, 'low': 1}
AUTO_GUARDRAIL_SEVERITIES = frozenset({'critical', 'high'})
BUG_STATUSES = ('open', 'fixing', 'fixed', 'wontfix')


def _compact_text(text, limit=160):
    cleaned = ' '.join(str(text or '').split()).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + '…'


def auto_guardrail(item):
    severity = str(item.get('severity') or '').strip().lower()
    if severity not in AUTO_GUARDRAIL_SEVERITIES:
        return ''
    category = str(item.get('category') or 'logic').strip()
    title = _compact_text(item.get('title') or '', 110)
    file_path = str(item.get('file') or '').strip()
    detail = _compact_text(item.get('detail') or item.get('observed') or '', 120)
    if not title:
        return ''
    loc = f' ({file_path})' if file_path else ''
    summary = f'[{category}] {title}{loc}'
    if detail and detail.casefold() not in title.casefold():
        summary = f'{summary} — {detail}'
    return _compact_text(summary, 220)


def _utc_now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def fingerprint(project, category, title, file=''):
    normalized = [
        project.casefold().strip(),
        category.casefold().strip(),
        ' '.join(title.casefold().split()),
        file.strip(),
    ]
    return hashlib.sha256(json.dumps(normalized, ensure_ascii=False).encode()).hexdigest()[:24]


def _row_to_dict(row):
    data = dict(row)
    data['escaped'] = bool(data['escaped'])
    data['repro_command'] = json.loads(data['repro_command']) if data.get('repro_command') else None
    return data


def record_bug(
    store,
    project,
    profile,
    *,
    source,
    severity,
    category,
    title,
    observed='',
    expected='',
    file='',
    reproduction='',
    repro_command=None,
    escaped=False,
    status='open',
    job_id='',
    qa_run_id='',
    sha='',
    guardrail='',
):
    if severity not in SEVERITIES:
        raise FactoryError(f'sévérité invalide : {severity}')
    if category not in CATEGORIES:
        raise FactoryError(f'catégorie invalide : {category}')
    if status not in BUG_STATUSES:
        raise FactoryError(f'statut de bug invalide : {status}')
    clean_title = ' '.join(str(title).split()).strip()
    if not clean_title:
        raise FactoryError('titre de bug requis')
    if repro_command is not None:
        validate_checks([repro_command])
    repo_id = repository(profile)
    fp = fingerprint(project, category, clean_title, file)
    encoded_cmd = json.dumps(list(repro_command), ensure_ascii=False) if repro_command else None
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        existing = db.execute(
            """SELECT * FROM bugs WHERE project=? AND repository=? AND fingerprint=? AND status IN ('open','fixing')
               ORDER BY rowid DESC LIMIT 1""",
            (project, repo_id, fp),
        ).fetchone()
        if existing:
            best_sev = (
                severity if SEVERITY_RANK[severity] > SEVERITY_RANK[existing['severity']] else existing['severity']
            )
            merged_escaped = 1 if (escaped or existing['escaped']) else 0
            merged_status = status if status != 'open' else existing['status']
            db.execute(
                """UPDATE bugs SET severity=?, observed=COALESCE(NULLIF(?,''), observed),
                   expected=COALESCE(NULLIF(?,''), expected),
                   reproduction=COALESCE(NULLIF(?,''), reproduction),
                   repro_command=COALESCE(?, repro_command),
                   escaped=?, status=?,
                   job_id=COALESCE(NULLIF(?,''), job_id),
                   qa_run_id=COALESCE(NULLIF(?,''), qa_run_id),
                   sha=COALESCE(NULLIF(?,''), sha),
                   guardrail=COALESCE(NULLIF(?,''), guardrail)
                   WHERE id=?""",
                (
                    best_sev, observed, expected, reproduction, encoded_cmd,
                    merged_escaped, merged_status, job_id, qa_run_id, sha, guardrail,
                    existing['id'],
                ),
            )
            row = db.execute('SELECT * FROM bugs WHERE id=?', (existing['id'],)).fetchone()
            return _row_to_dict(row)
        bug_id = 'bug-' + uuid.uuid4().hex[:12]
        resolved_at = _utc_now() if status in ('fixed', 'wontfix') else None
        db.execute(
            """INSERT INTO bugs(
                id, fingerprint, project, repository, source, severity, category, title,
                observed, expected, file, reproduction, repro_command, escaped, status,
                job_id, qa_run_id, sha, guardrail, resolved_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                bug_id, fp, project, repo_id, source, severity, category, clean_title,
                observed, expected, file.strip(), reproduction, encoded_cmd,
                1 if escaped else 0, status, job_id, qa_run_id, sha, guardrail.strip(), resolved_at,
            ),
        )
        row = db.execute('SELECT * FROM bugs WHERE id=?', (bug_id,)).fetchone()
        return _row_to_dict(row)


def get_bug(store, bug_id):
    with store.connection() as db:
        row = db.execute('SELECT * FROM bugs WHERE id=?', (bug_id,)).fetchone()
    if row is None:
        raise FactoryError(f'bug inconnu : {bug_id}')
    return _row_to_dict(row)


def list_bugs(store, project=None, *, status='open'):
    clauses = []
    params = []
    if project:
        clauses.append('project=?')
        params.append(project)
    if status and status != 'all':
        if status not in BUG_STATUSES:
            raise FactoryError(f'statut de bug invalide : {status}')
        clauses.append('status=?')
        params.append(status)
    where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
    with store.connection() as db:
        rows = db.execute(f'SELECT * FROM bugs{where} ORDER BY rowid DESC', params).fetchall()
    return [_row_to_dict(row) for row in rows]


def resolve_bug(store, bug_id, *, status='fixed', guardrail=None, sha=None):
    if status not in ('fixed', 'wontfix'):
        raise FactoryError(f'statut de résolution invalide : {status}')
    current = get_bug(store, bug_id)
    new_guardrail = current['guardrail'] if guardrail is None else guardrail.strip()
    new_sha = current['sha'] if sha is None else sha
    with store.connection() as db:
        db.execute(
            'UPDATE bugs SET status=?, guardrail=?, sha=?, resolved_at=? WHERE id=?',
            (status, new_guardrail, new_sha, _utc_now(), bug_id),
        )
        row = db.execute('SELECT * FROM bugs WHERE id=?', (bug_id,)).fetchone()
    return _row_to_dict(row)


def resolve_bugs_for_job(store, job_id, sha):
    with store.connection() as db:
        db.execute(
            "UPDATE bugs SET status='fixed', sha=?, resolved_at=? WHERE job_id=? AND status IN ('open','fixing')",
            (sha, _utc_now(), job_id),
        )


def _guardrail_entry(row, *, guardrail_override=None, title_override=None):
    return {
        'id': row['id'],
        'severity': row['severity'],
        'category': row['category'],
        'title': title_override or row['title'],
        'observed': _compact_text(row['observed'], 240),
        'file': row['file'],
        'guardrail': guardrail_override if guardrail_override is not None else row['guardrail'],
        'escaped': bool(row['escaped']),
        'status': row['status'],
    }


def project_guardrails(store, project, profile, *, limit=15):
    repo_id = repository(profile)
    with store.connection() as db:
        primary = db.execute(
            """SELECT id, fingerprint, severity, category, title, observed, file, guardrail, escaped, status
               FROM bugs WHERE project=? AND repository=?
               AND (guardrail != '' OR escaped = 1 OR status = 'open')
               ORDER BY escaped DESC,
                        CASE severity WHEN 'critical' THEN 4 WHEN 'high' THEN 3 WHEN 'medium' THEN 2 ELSE 1 END DESC,
                        rowid DESC LIMIT ?""",
            (project, repo_id, limit),
        ).fetchall()
        learned_high = []
        medium_rows = []
        if len(primary) < limit:
            learned_high = db.execute(
                """SELECT id, fingerprint, severity, category, title, observed, file, guardrail, escaped, status
                   FROM bugs WHERE project=? AND repository=?
                   AND guardrail = '' AND escaped = 0 AND status = 'fixed'
                   AND severity IN ('critical', 'high')
                   ORDER BY CASE severity WHEN 'critical' THEN 2 ELSE 1 END DESC, rowid DESC LIMIT 40""",
                (project, repo_id),
            ).fetchall()
            medium_rows = db.execute(
                """SELECT id, fingerprint, severity, category, title, observed, file, guardrail, escaped, status
                   FROM bugs WHERE project=? AND repository=?
                   AND guardrail = '' AND escaped = 0 AND status = 'fixed'
                   AND severity = 'medium'
                   ORDER BY rowid DESC LIMIT 120""",
                (project, repo_id),
            ).fetchall()

    results = []
    seen_fp = set()
    seen_cat_file = set()
    for row in primary:
        fp = row['fingerprint']
        if fp in seen_fp:
            continue
        seen_fp.add(fp)
        if row['file']:
            seen_cat_file.add((row['category'], row['file']))
        results.append(_guardrail_entry(row))
        if len(results) >= limit:
            return results

    for row in learned_high:
        fp = row['fingerprint']
        if fp in seen_fp:
            continue
        synthesized = auto_guardrail(dict(row))
        if not synthesized:
            continue
        seen_fp.add(fp)
        if row['file']:
            seen_cat_file.add((row['category'], row['file']))
        results.append(_guardrail_entry(row, guardrail_override=synthesized))
        if len(results) >= limit:
            return results

    grouped = {}
    for row in medium_rows:
        file_key = str(row['file'] or '').strip()
        if not file_key:
            continue
        key = (row['category'], file_key)
        if key in seen_cat_file:
            continue
        grouped.setdefault(key, []).append(row)

    recurring = sorted(
        ((key, rows) for key, rows in grouped.items() if len(rows) >= 2),
        key=lambda item: (-len(item[1]), item[0]),
    )
    for (category, file_key), rows in recurring:
        latest = rows[0]
        if latest['fingerprint'] in seen_fp:
            continue
        seen_fp.add(latest['fingerprint'])
        count = len(rows)
        short_title = _compact_text(latest['title'], 110)
        rule = _compact_text(f'[{category}] Motif récurrent ({count}×) dans {file_key} : {short_title}', 220)
        results.append(
            _guardrail_entry(
                latest,
                guardrail_override=rule,
                title_override=f'{short_title} ({count}×)',
            )
        )
        if len(results) >= limit:
            break
    return results


def record_caught_findings(store, job, sha, source, findings):
    recorded = []
    for item in findings:
        guardrail = str(item.get('guardrail') or '').strip() or auto_guardrail(item)
        bug = record_bug(
            store,
            job['project'],
            job['profile'],
            source=source,
            severity=item.get('severity', 'high'),
            category=item.get('category', 'logic'),
            title=item.get('title', 'Défaut détecté'),
            observed=item.get('detail', ''),
            file=item.get('file', ''),
            reproduction=item.get('reproduction', ''),
            repro_command=item.get('repro_command') or None,
            escaped=False,
            status='fixing',
            job_id=job['id'],
            sha=sha,
            guardrail=guardrail,
        )
        recorded.append(bug)
    return recorded


def format_bug_request(bug, repro_check=None):
    lines = [
        f"[BUG {bug['id']} · {bug['severity']}/{bug['category']}] {bug['title']}",
        f"Comportement observé : {bug['observed'] or bug['title']}",
        f"Comportement attendu : {bug['expected'] or 'Corriger le défaut sans régression.'}",
    ]
    if bug.get('file'):
        lines.append(f"Zone suspecte : {bug['file']}")
    if bug.get('reproduction'):
        lines.append(f"Étapes de reproduction : {bug['reproduction']}")
    if bug.get('repro_command'):
        lines.append(f"Commande de reproduction : {json.dumps(bug['repro_command'], ensure_ascii=False)}")
    if repro_check:
        state = 'confirmée sur la base' if repro_check['reproduced'] else 'non confirmée automatiquement'
        lines.append(f"Vérification reproduction ({state}) : {repro_check.get('evidence', '')}")
    if bug.get('guardrail'):
        lines.append(f"Garde-fou à pérenniser : {bug['guardrail']}")
    lines.append(
        'Exigence : fournir une preuve avec baseline reproduisant le symptôme sur le commit de base '
        'puis la valeur corrigée, ET ajouter un test automatisé durable dans la suite du dépôt.'
    )
    return '\n'.join(lines)


def report_bug(
    factory,
    project,
    title,
    *,
    observed='',
    expected='',
    severity='high',
    category='logic',
    file='',
    reproduction='',
    repro_command=None,
    escaped=True,
    guardrail='',
    verify_repro_on_base=True,
    submit_job=True,
    run_job=False,
):
    profile = factory.store.profile(project)
    base = development_base(profile['repo'], profile.get('branch') or DEV)
    repro_check = None
    if repro_command and verify_repro_on_base:
        validate_checks([repro_command])
        with tempfile.TemporaryDirectory(prefix='sfactory-bug-repro-') as tmp:
            root = Path(tmp)
            bare = root / 'objects.git'
            git(root, 'init', '--bare', str(bare))
            git(bare, 'fetch', '--no-tags', profile['repo'], base)
            with (root / 'lock').open('a') as lock:
                repro_check = verify_repro(
                    bare, base, root, 1, repro_command, None, lock.fileno(), repo=profile.get('repo')
                )
    bug = record_bug(
        factory.store,
        project,
        profile,
        source='human' if escaped else 'internal',
        severity=severity,
        category=category,
        title=title,
        observed=observed or title,
        expected=expected,
        file=file,
        reproduction=reproduction,
        repro_command=repro_command,
        escaped=escaped,
        status='fixing' if submit_job else 'open',
        sha=base,
        guardrail=guardrail,
    )
    result = {'bug': bug, 'repro_check': repro_check}
    if submit_job:
        request = format_bug_request(bug, repro_check)
        job_id = factory.submit(project, request, source=f"bug:{bug['id']}", case_key=f"bug:{bug['fingerprint']}")
        with factory.store.connection() as db:
            db.execute("UPDATE bugs SET job_id=?, status='fixing' WHERE id=?", (job_id, bug['id']))
        bug = get_bug(factory.store, bug['id'])
        result['bug'] = bug
        result['job_id'] = job_id
        if run_job:
            result['job'] = factory.run(job_id)
            result['bug'] = get_bug(factory.store, bug['id'])
    return result


def metrics(store, project=None):
    params = (project,) if project else ()
    where_jobs = ' WHERE project=?' if project else ''
    where_bugs = ' WHERE project=?' if project else ''
    with store.connection() as db:
        job_rows = db.execute(f'SELECT id, project, state, attempt FROM jobs{where_jobs}', params).fetchall()
        if project:
            events = db.execute(
                'SELECT e.job, e.kind, e.detail FROM events e JOIN jobs j ON j.id=e.job WHERE j.project=?',
                params,
            ).fetchall()
        else:
            events = db.execute('SELECT job, kind, detail FROM events').fetchall()
        bug_rows = db.execute(f'SELECT * FROM bugs{where_bugs}', params).fetchall()
        qa_rows = db.execute(f'SELECT state FROM qa_runs{where_jobs}', params).fetchall()
        projects = [r['name'] for r in db.execute(
            'SELECT name FROM projects' + (' WHERE name=?' if project else ''), params
        ).fetchall()]

    state_counts = Counter(r['state'] for r in job_rows)
    repaired_jobs = {e['job'] for e in events if e['kind'] == 'repair'}
    verified_states = {'verified', 'approved', 'pr_opened', 'merged'}
    verified_jobs = [r for r in job_rows if r['state'] in verified_states]
    verified_first_try = sum(1 for r in verified_jobs if r['attempt'] <= 1 and r['id'] not in repaired_jobs)
    repaired_then_verified = sum(1 for r in verified_jobs if r['id'] in repaired_jobs or r['attempt'] > 1)

    proof_states = Counter()
    baseline_runs = 0
    regression_runs = 0
    regressions_caught = 0
    web_health_states = Counter()
    bug_hunt_states = Counter()
    confirmed_repros = 0
    for event in events:
        kind = event['kind']
        if kind == 'proof':
            row = json.loads(event['detail'])
            proof_states[row.get('state', 'unknown')] += 1
            if row.get('stage') == 'baseline':
                baseline_runs += 1
            if row.get('stage') in ('regression', 'merge-regression'):
                regression_runs += 1
                if row.get('state') == 'failed':
                    regressions_caught += 1
        elif kind == 'web_health':
            row = json.loads(event['detail'])
            web_health_states[row.get('state', 'unknown')] += 1
        elif kind == 'bug_hunt':
            row = json.loads(event['detail'])
            bug_hunt_states[row.get('state', 'unknown')] += 1
            confirmed_repros += sum(1 for f in row.get('findings', []) if f.get('reproduced') is True)

    total_proofs = sum(proof_states.values())
    inconclusive = proof_states['inconclusive']
    caught = sum(1 for b in bug_rows if not b['escaped'])
    escaped = sum(1 for b in bug_rows if b['escaped'])
    total_bugs = len(bug_rows)
    detection_rate = round(100.0 * caught / total_bugs, 1) if total_bugs else None

    journeys_count = 0
    for name in projects:
        try:
            prof = store.profile(name)
            journeys, _ = catalog(store, name, prof)
            journeys_count += len(journeys)
        except FactoryError:
            continue

    qa_counts = Counter(r['state'] for r in qa_rows)
    return {
        'project': project or 'all',
        'jobs': {
            'total': len(job_rows),
            'verified': len(verified_jobs),
            'verified_first_try': verified_first_try,
            'repaired_then_verified': repaired_then_verified,
            'failed': state_counts['failed'],
            'clarify': state_counts['clarify'],
            'active': sum(state_counts[s] for s in ('queued', 'running', 'retry', 'design_resume', 'verify_resume')),
        },
        'proofs': {
            'total': total_proofs,
            'passed': proof_states['passed'],
            'failed': proof_states['failed'],
            'inconclusive': inconclusive,
            'inconclusive_rate': round(100.0 * inconclusive / total_proofs, 1) if total_proofs else 0.0,
            'baseline_runs': baseline_runs,
            'regression_runs': regression_runs,
            'regressions_caught': regressions_caught,
        },
        'web_health': {
            'runs': sum(web_health_states.values()),
            'passed': web_health_states['passed'],
            'failed': web_health_states['failed'],
            'skipped': web_health_states['skipped'],
        },
        'bug_hunt': {
            'runs': sum(bug_hunt_states.values()),
            'passed': bug_hunt_states['passed'],
            'failed': bug_hunt_states['failed'],
            'confirmed_repros': confirmed_repros,
        },
        'qa_runs': {
            'total': len(qa_rows),
            'clean': qa_counts['passed'],
            'issues_found': qa_counts['failed'],
        },
        'bugs': {
            'total': total_bugs,
            'caught_by_sf': caught,
            'escaped_to_human': escaped,
            'detection_rate': detection_rate,
            'open': sum(1 for b in bug_rows if b['status'] in ('open', 'fixing')),
            'fixed': sum(1 for b in bug_rows if b['status'] == 'fixed'),
            'guardrails_count': sum(1 for b in bug_rows if b['guardrail']),
            'by_severity': dict(Counter(b['severity'] for b in bug_rows)),
            'by_category': dict(Counter(b['category'] for b in bug_rows)),
        },
        'project_memory_journeys': journeys_count,
        'usage': usage.summary(store, project=project),
    }
