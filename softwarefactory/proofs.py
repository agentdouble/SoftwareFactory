import json
import re
from pathlib import PurePosixPath

from .checks import sandbox_check, validate_checks
from .process import git
from .storage import FactoryError


MARKER = 'SFACTORY_OBSERVED '
MAX_PROOF_COMMAND_CHARS = 1500


class ProofFailure(FactoryError):
    def __init__(self, results):
        self.results = results
        self.failures = [row for row in results if row['state'] != 'passed']
        super().__init__('\n'.join(
            f"{r['id']} ({r['stage']}, {r['sha']}): {r['state']}, attendu {r['expected']!r}, "
            f"observé {r['observed']!r}. {r['detail']} Journal: {r['log']}" for r in self.failures))


def validate_proofs(plan, *, require_all=True, max_command_chars=None):
    proofs = plan.get('proofs')
    if not isinstance(proofs, list) or (require_all and not proofs):
        raise FactoryError('preuve exécutable requise pour chaque critère')
    owners = ['', *(task['id'] for task in plan['tasks'])]
    assigned = {path for task in plan['tasks'] for path in task['files']}
    covered = set()
    identifiers = set()
    for proof in proofs:
        if not isinstance(proof, dict) or 'baseline' not in proof:
            raise FactoryError('preuve invalide')
        identifier = proof.get('id')
        if not isinstance(identifier, str) or not re.fullmatch(r'[a-z][a-z0-9-]{0,47}', identifier) or identifier in identifiers:
            raise FactoryError('identifiant de preuve invalide ou dupliqué')
        if proof.get('criterion') not in plan['criteria'] or proof.get('owner') not in owners:
            raise FactoryError('critère ou tâche de preuve inconnu')
        expected = proof.get('expected')
        baseline = proof.get('baseline')
        for value in [expected] + ([] if baseline is None else [baseline]):
            if not isinstance(value, str) or not value or len(value) > 512 or len(value.splitlines()) != 1 or value != value.strip():
                raise FactoryError('observation attendue invalide')
        if baseline == expected:
            raise FactoryError('le symptôme de base doit différer du résultat attendu')
        validate_test_files(proof.get('test_files', []), assigned)
        steps = proof.get('steps', [proof['criterion']])
        if not isinstance(steps, list) or not steps or any(not isinstance(s, str) or not s.strip() for s in steps):
            raise FactoryError('étapes de parcours invalides')
        validate_checks([proof.get('command')])
        if max_command_chars is not None:
            cmd_len = sum(len(arg) for arg in proof['command'])
            if cmd_len > max_command_chars:
                raise FactoryError(
                    f"commande de preuve trop longue ({cmd_len} > {max_command_chars} car.) : "
                    "utiliser un test natif dans checks plutôt qu’un script inline"
                )
        identifiers.add(identifier)
        covered.add(proof['criterion'])
    if require_all and covered != set(plan['criteria']):
        raise FactoryError('critère sans preuve exécutable')


def validate_test_files(test_files, assigned):
    if not isinstance(test_files, list):
        raise FactoryError('liste de fichiers de test invalide')
    for path in test_files:
        if (not isinstance(path, str) or not path or PurePosixPath(path).is_absolute()
                or any(part in ('', '..', '.', '.git') for part in path.split('/'))
                or path in assigned or '\0' in path):
            raise FactoryError('fichier de test invalide ou modifiable par un worker')


def observation(log):
    value = None
    with log.open(errors='replace') as stream:
        for line in stream:
            if line.startswith(MARKER):
                if value is not None:
                    raise FactoryError('plusieurs observations pour une assertion')
                value = line[len(MARKER):].rstrip('\r\n')
                if not value or len(value) > 512:
                    raise FactoryError('observation vide ou trop longue')
    if value is None:
        raise FactoryError('aucune observation émise')
    return value


def measure(store, job, bare, folder, stage, sha, proof, deadline, lock_fd):
    directory = folder / 'proofs' / stage / proof['id']
    directory.mkdir(parents=True)
    checkout = directory / 'checkout'
    log = directory / 'output.log'
    expected = proof['baseline'] if stage == 'baseline' else proof['expected']
    row = dict(id=proof['id'], criterion=proof['criterion'], owner=proof['owner'], command=proof['command'],
               steps=proof.get('steps') or [proof['criterion']], stage=stage, sha=sha, expected=expected,
               observed=None, state='inconclusive', detail='', log=str(log), pins={})
    if stage in ('regression', 'merge-regression'):
        row['recreated'] = bool(proof.get('recreated_from'))
    try:
        git(bare, 'worktree', 'add', '--detach', checkout, sha)
        job_data = store.job(job)
        if proof.get('test_files'):
            base = job_data['base']
            for path in proof['test_files']:
                if stage in ('memory-base', 'regression', 'merge-regression'):
                    pinned = proof['pins'].get(path, '')
                else:
                    pinned = git(bare, '--literal-pathspecs', 'ls-tree', base, '--', path)
                actual = git(bare, '--literal-pathspecs', 'ls-tree', sha, '--', path)
                if not pinned.startswith(('100644 blob ', '100755 blob ')) or actual != pinned:
                    raise FactoryError(f'fichier de test absent, modifié ou non régulier: {path}')
                row['pins'][path] = actual
        sandbox_check(checkout, proof['command'], log, deadline, lock_fd, repo=job_data['profile'].get('repo'))
        if git(checkout, 'rev-parse', 'HEAD') != sha or git(checkout, 'diff', '--name-only', 'HEAD'):
            raise FactoryError('la preuve a modifié le candidat')
        row['observed'] = observation(log)
        row['state'] = 'passed' if row['observed'] == expected else 'failed'
    except (FactoryError, OSError) as exc:
        row['detail'] = str(exc)
    store.record(job, 'proof', json.dumps(row, ensure_ascii=False))
    return row


def run_proofs(store, job, bare, folder, stage, sha, proofs, deadline, lock_fd, *, regressions=()):
    results = [measure(store, job, bare, folder, stage, sha, proof, deadline, lock_fd) for proof in proofs
               if stage != 'baseline' or proof['baseline'] is not None]
    if regressions:
        replay_stage = {'candidate': 'regression', 'merge': 'merge-regression'}[stage]
        results.extend(measure(store, job, bare, folder, replay_stage, sha, proof, deadline, lock_fd)
                       for proof in regressions)
    if any(r['state'] != 'passed' for r in results):
        raise ProofFailure(results)
    return results


def retry_owners(events):
    for event in reversed(events):
        if event['kind'] == 'repair':
            payload = json.loads(event['detail'])
            if payload.get('replan'):
                return None
            return payload['tasks']
        if event['kind'] in ('planned', 'integrated', 'retry', 'interrupted', 'resumed', 'revision_requested'):
            break
    return None
