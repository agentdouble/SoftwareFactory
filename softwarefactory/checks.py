import json
import os
import shutil
from tempfile import NamedTemporaryFile

from .process import execute, git
from .storage import FactoryError


def validate_checks(checks, *, required=True):
    if not isinstance(checks, (list, tuple)) or (required and not checks):
        raise FactoryError('le plan doit prévoir au moins une vérification exécutable')
    for command in checks:
        if not isinstance(command, (list, tuple)) or not command or not all(
            isinstance(arg, str) and arg and '\0' not in arg for arg in command
        ) or not command[0].strip():
            raise FactoryError('commande de vérification invalide')


def sandbox_check(checkout, check, log, deadline, lock_fd):
    env = {k: os.environ[k] for k in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR') if k in os.environ}
    if shutil.which('codex'):
        command = ['codex', 'sandbox', '-P', ':workspace', '-C', str(checkout), '--', *check]
        execute(command, checkout, log, deadline, lock_fd, env=env)
        return
    if not shutil.which('srt'):
        raise FactoryError('Installer le sandbox local @anthropic-ai/sandbox-runtime (srt) ou Codex CLI pour les tests.')
    policy = dict(network=dict(allowedDomains=[], deniedDomains=[]),
                  filesystem=dict(denyRead=[], allowWrite=[str(checkout.resolve())], denyWrite=['.git']))
    with NamedTemporaryFile(mode='w', dir=log.parent, suffix='.json') as settings:
        json.dump(policy, settings)
        settings.flush()
        execute(['srt', '--settings', settings.name, '--', *check], checkout, log, deadline, lock_fd, env=env)


def run_checks(store, job, sha, checks, checkout, folder, deadline, lock_fd):
    reports = []
    for index, check in enumerate(checks, 1):
        log = folder / f'check-{index}.log'
        store.record(job, 'check_started', json.dumps([sha, check, str(log)]))
        sandbox_check(checkout, check, log, deadline, lock_fd)
        store.record(job, 'check_passed', json.dumps([sha, index, str(log)]))
        with log.open('rb') as stream:
            stream.seek(max(0, log.stat().st_size - 2048))
            reports.append({'command': check, 'output_tail': stream.read().decode(errors='replace')})
    if git(checkout, 'diff', '--name-only', 'HEAD') or git(checkout, 'rev-parse', 'HEAD') != sha:
        raise FactoryError('la vérification a modifié le candidat')
    return reports
