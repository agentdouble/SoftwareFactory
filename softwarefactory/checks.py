import json
import re
import shutil
from tempfile import NamedTemporaryFile

from .process import execute, git
from .sandbox_env import normalize_command, prepared_sandbox
from .storage import FactoryError

_ZERO_TEST_PATTERNS = (
    re.compile(r'\bRan 0 tests\b'),
    re.compile(r'\bcollected 0 items\b'),
    re.compile(r'\bNo test files found\b', re.I),
    re.compile(r'\bExecuted 0 tests\b'),
    re.compile(r'\[no test files\]'),
    re.compile(r'\btesting: warning: no tests to run\b'),
)


def _zero_tests_warning(command, output_tail):
    cmd = ' '.join(command).lower()
    if not any(tok in cmd for tok in ('pytest', 'unittest', 'vitest', 'jest', 'go test', 'go -c', 'swift test', 'cargo test')):
        return None
    for pattern in _ZERO_TEST_PATTERNS:
        if pattern.search(output_tail):
            return 'zero_tests_detected'
    return None


def validate_checks(checks, *, required=True):
    if not isinstance(checks, (list, tuple)) or (required and not checks):
        raise FactoryError('le plan doit prévoir au moins une vérification exécutable')
    for command in checks:
        if not isinstance(command, (list, tuple)) or not command or not all(
            isinstance(arg, str) and arg and '\0' not in arg for arg in command
        ) or not command[0].strip():
            raise FactoryError('commande de vérification invalide')


def sandbox_check(checkout, check, log, deadline, lock_fd, *, repo=None):
    normalized = normalize_command(check)
    with prepared_sandbox(checkout, repo=repo) as env:
        if shutil.which('codex'):
            command = ['codex', 'sandbox', '-P', ':workspace', '-C', str(checkout), '--', *normalized]
            execute(command, checkout, log, deadline, lock_fd, env=env)
            return
        if not shutil.which('srt'):
            raise FactoryError('Installer le sandbox local @anthropic-ai/sandbox-runtime (srt) ou Codex CLI pour les tests.')
        policy = dict(network=dict(allowedDomains=[], deniedDomains=[]),
                      filesystem=dict(denyRead=[], allowWrite=[str(checkout.resolve())], denyWrite=['.git']))
        with NamedTemporaryFile(mode='w', dir=log.parent, suffix='.json') as settings:
            json.dump(policy, settings)
            settings.flush()
            execute(['srt', '--settings', settings.name, '--', *normalized], checkout, log, deadline, lock_fd, env=env)


def run_checks(store, job, sha, checks, checkout, folder, deadline, lock_fd, *, repo=None):
    reports = []
    target_repo = repo
    if target_repo is None and store is not None and job is not None:
        target_repo = store.job(job)['profile'].get('repo')
    for index, check in enumerate(checks, 1):
        log = folder / f'check-{index}.log'
        store.record(job, 'check_started', json.dumps([sha, check, str(log)]))
        sandbox_check(checkout, check, log, deadline, lock_fd, repo=target_repo)
        store.record(job, 'check_passed', json.dumps([sha, index, str(log)]))
        with log.open('rb') as stream:
            stream.seek(max(0, log.stat().st_size - 2048))
            tail = stream.read().decode(errors='replace')
            entry = {'command': check, 'output_tail': tail}
            warning = _zero_tests_warning(check, tail)
            if warning:
                entry['warning'] = warning
            reports.append(entry)
    if git(checkout, 'diff', '--name-only', 'HEAD') or git(checkout, 'rev-parse', 'HEAD') != sha:
        raise FactoryError('la vérification a modifié le candidat')
    return reports
