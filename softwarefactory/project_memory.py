import hashlib
import json

from .checks import validate_checks
from .process import git
from .proofs import measure, validate_test_files
from .storage import FactoryError


def repository(profile):
    slug = profile.get('github_origin')
    return 'github:' + slug.casefold() if slug else profile['repo']


def journey_id(proof):
    definition = [proof['command'], proof['expected'], sorted(proof.get('test_files', []))]
    digest = hashlib.sha256(json.dumps(definition, ensure_ascii=False).encode()).hexdigest()
    return 'journey-' + digest[:32]


def verified_proofs(db, project, profile):
    jobs = db.execute("""
        SELECT j.id,j.plan,j.profile,j.base,v.detail AS sha,v.seq FROM jobs j
        JOIN events v ON v.job=j.id AND v.kind='verified'
        WHERE j.project=? ORDER BY v.seq
    """, (project,))
    for job in jobs:
        if repository(json.loads(job['profile'])) != repository(profile):
            continue
        plan = json.loads(job['plan'] or '{}')
        definitions = {stage: {p['id']: p for p in plan.get(field, [])}
                       for stage, field in [('candidate', 'proofs'), ('regression', 'regressions')]}
        if not any(definitions.values()):
            continue
        replay_ids = {journey_id(p): p['id'] for p in definitions['regression'].values()}
        events = db.execute("""
            SELECT time,detail FROM events WHERE job=? AND kind='proof' AND seq BETWEEN
            (SELECT max(seq) FROM events WHERE job=? AND kind='integrated' AND seq<?) AND ?
            ORDER BY seq
        """, (job['id'], job['id'], job['seq'], job['seq']))
        for event in events:
            row = json.loads(event['detail'])
            proof = definitions.get(row['stage'], {}).get(row['id'])
            if (proof and row['sha'] == job['sha'] and row['state'] == 'passed'
                    and row['observed'] == row['expected'] == proof['expected']
                    and row['command'] == proof['command'] and row['criterion'] == proof['criterion']):
                recipe = journey_id(proof)
                yield job, proof, row, event['time'], replay_ids.get(recipe, recipe)


def verified_pins(store, job, proof, row):
    if 'pins' in row:
        return row['pins']
    bare = store.home / 'runs' / job['id'] / 'objects.git'
    try:
        return {path: git(bare, '--literal-pathspecs', 'ls-tree', row['sha'], '--', path)
                for path in proof.get('test_files', [])}
    except FactoryError:
        return {}


def catalog(store, project, profile):
    journeys = {}
    anchors = {}
    aliases = {}
    with store.connection() as db:
        db.execute('BEGIN')
        for job, proof, row, when, replay_id in verified_proofs(db, project, profile):
            historical = row['stage'] == 'regression'
            key = proof['id'] if historical else aliases.get(replay_id, replay_id)
            aliases[journey_id(proof)] = key
            source = dict(job=job['id'], sha=row['sha'], time=when, observed=row['observed'], log=row['log'])
            first = journeys[key]['first_verified'] if key in journeys else source
            journeys[key] = dict(id=key, criterion=proof['criterion'], expected=proof['expected'],
                                 steps=proof.get('steps') or [proof['criterion']], command=proof['command'],
                                 test_files=proof.get('test_files', []), pins=verified_pins(store, job, proof, row),
                                 first_verified=first, last_verified=source)
            anchors.setdefault(key, set()).add(row['sha'])
            if historical and proof.get('recreated_from'):
                anchors[key].add(job['base'])
        if journeys:
            events = db.execute("""
                SELECT j.base,j.profile,e.detail FROM jobs j JOIN events e ON e.job=j.id
                WHERE j.project=? AND e.kind='proof'
                AND json_extract(CASE WHEN e.kind='proof' THEN e.detail END,'$.stage')='memory-base'
            """, (project,))
            for event in events:
                row = json.loads(event['detail'])
                if (row['state'] == 'passed' and row['id'] in anchors
                        and repository(json.loads(event['profile'])) == repository(profile)):
                    anchors[row['id']].add(event['base'])
    return journeys, anchors


def inspect_base(store, job, bare, folder, deadline, lock_fd):
    journeys, anchors = catalog(store, job['project'], job['profile'])
    history = None
    snapshot = []
    for key, entry in journeys.items():
        proof = dict(entry, owner='', baseline=None)
        row = measure(store, job['id'], bare, folder, 'memory-base', job['base'], proof, deadline, lock_fd)
        required = row['state'] == 'passed'
        if not required:
            if history is None:
                history = set(git(bare, 'rev-list', job['base']).splitlines())
            required = not anchors[key].isdisjoint(history)
        snapshot.append(dict(proof, required=required, base_state=row['state'], base_detail=row['detail'],
                             base_observed=row['observed']))
    return snapshot


def freeze_regressions(plan, snapshot, store, job, bare, folder, deadline, lock_fd):
    by_id = {entry['id']: entry for entry in snapshot}
    replacements = plan.get('recreated_journeys', [])
    if not isinstance(replacements, list):
        raise FactoryError('liste de parcours recréés invalide')
    seen = set()
    assigned = {path for task in plan['tasks'] for path in task['files']}
    for replacement in replacements:
        key = replacement.get('journey') if isinstance(replacement, dict) else None
        if not isinstance(key, str) or key not in by_id or key in seen:
            raise FactoryError('identifiant de parcours à recréer inconnu ou dupliqué')
        entry = by_id[key]
        if entry['base_state'] != 'inconclusive' and assigned.isdisjoint(entry['test_files']):
            raise FactoryError('le parcours est déjà exécutable et son pilote est conservé')
        seen.add(key)
        command = replacement.get('command')
        files = replacement.get('test_files')
        validate_checks([command])
        validate_test_files(files, assigned)
        proof = dict(by_id[key], command=command, test_files=files)
        row = measure(store, job['id'], bare, folder, 'memory-recreation', job['base'], proof, deadline, lock_fd)
        if row['state'] != 'passed':
            if not entry['required']:
                continue
            raise FactoryError(f"parcours recréé {key} non confirmé sur la base: {row['observed']!r} {row['detail']}")
        by_id[key] = dict(proof, required=True, pins=row['pins'], recreated_from=entry['command'])
    return dict(plan, regressions=[proof for proof in by_id.values() if proof['required']],
                pending_journeys=[proof['id'] for proof in by_id.values() if not proof['required']])
