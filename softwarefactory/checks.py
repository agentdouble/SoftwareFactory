from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from tempfile import NamedTemporaryFile
import threading
import time

from .process import (
    execute,
    git,
    has_active_repo_sandbox_check,
    reap_checkout_processes,
    reap_inactive_repo_processes,
)
from .sandbox_env import (
    canonical_repo_root,
    cleanup_node_modules,
    command_uses_node,
    ensure_node_modules,
    normalize_command,
    prepared_sandbox,
)
from .storage import FactoryError

DEFAULT_CHECK_TIMEOUT = 600
_STORE_HOME_SUBDIRS = frozenset({'runs', 'merge-runs', 'qa'})
_CHECK_LOCK_POLL_INTERVAL = 0.2
_ACTIVE_SANDBOX_POLL_INTERVAL = 1.0
_ACTIVE_CHECK_LOCKS = threading.local()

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


_SAFE_WRITE_DEVICES = (
    '/dev/null',
    '/dev/zero',
    '/dev/tty',
    '/dev/ptmx',
    '/dev/dtracehelper',
    '/dev/random',
    '/dev/urandom',
)


def _sbpl_quote(value):
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"') + '"'


def _seatbelt_profile(checkout, env=None):
    root = Path(checkout).resolve()
    candidates = [root, Path('/tmp'), Path('/private/tmp')]
    tmpdir = env.get('TMPDIR') if env else None
    if tmpdir:
        candidates.append(Path(tmpdir).resolve())
    candidates.append(Path(tempfile.gettempdir()).resolve())
    writable_roots = []
    seen = set()
    for candidate in candidates:
        text = str(candidate)
        if text not in seen:
            seen.add(text)
            writable_roots.append(text)
    write_rules = [f'  (subpath {_sbpl_quote(path)})' for path in writable_roots]
    write_rules.extend(f'  (literal {_sbpl_quote(device)})' for device in _SAFE_WRITE_DEVICES)
    write_rules.append('  (regex #"^/dev/fd/")')
    write_rules.append('  (regex #"^/dev/ttys[0-9]+$")')
    git_path = _sbpl_quote(root / '.git')
    return '\n'.join([
        '(version 1)',
        '(allow default)',
        '(deny file-write*)',
        '(allow file-write*',
        *write_rules,
        ')',
        '(deny file-write*',
        f'  (literal {git_path})',
        f'  (subpath {git_path})',
        ')',
        '(deny network*)',
        '(allow system-socket (socket-domain AF_UNIX))',
        '(allow network-bind (local ip "*:*"))',
        '(allow network-inbound (local ip "localhost:*"))',
        # Order matters in SBPL (last-match-wins) and avoids a libsandbox subsumption bug:
        # allow local loopback for addressless sendfile(2) (mac_socket_check_send(..., NULL)),
        # then deny any explicit remote IP so unbound sockets (0.0.0.0:0) cannot connect out,
        # then re-allow explicit loopback remotes.
        '(allow network-outbound (local ip "localhost:*"))',
        '(deny network-outbound (remote ip))',
        '(allow network-outbound (remote ip "localhost:*"))',
        '(allow network-bind (local unix-socket))',
        '(allow network-inbound (local unix-socket))',
        '(allow network-outbound (remote unix-socket))',
    ])


def _sandbox_exec_path():
    if sys.platform != 'darwin':
        return None
    default = Path('/usr/bin/sandbox-exec')
    if default.is_file() and os.access(default, os.X_OK):
        return str(default)
    return shutil.which('sandbox-exec')


def _effective_check_deadline(deadline, *, timeout=None):
    limit = timeout
    if limit is None:
        raw = os.environ.get('SF_CHECK_TIMEOUT', '').strip()
        if raw:
            try:
                parsed = float(raw)
                if parsed > 0:
                    limit = parsed
            except ValueError:
                limit = None
    if limit is None:
        limit = DEFAULT_CHECK_TIMEOUT
    if limit <= 0:
        return deadline
    cap = time.monotonic() + limit
    return cap if deadline is None else min(deadline, cap)


def _infer_store_home(*paths):
    for raw in paths:
        if not raw:
            continue
        try:
            resolved = Path(raw).expanduser().resolve()
        except OSError:
            continue
        for parent in resolved.parents:
            if parent.name in _STORE_HOME_SUBDIRS and (parent.parent / 'factory.sqlite3').is_file():
                return parent.parent
    return None


def _infer_job_id(store_home, *paths):
    if store_home is None:
        return None
    try:
        runs_root = Path(store_home).expanduser().resolve() / 'runs'
    except OSError:
        return None
    for raw in paths:
        if not raw:
            continue
        try:
            rel = Path(raw).expanduser().resolve().relative_to(runs_root)
        except (OSError, ValueError):
            continue
        if rel.parts:
            return rel.parts[0]
    return None


def _check_lock_dirs(store_home=None):
    if store_home is not None:
        return (Path(store_home).expanduser().resolve() / 'check-locks',)
    uid = os.getuid()
    primary = Path('/tmp') / f'sfactory-check-locks-{uid}'
    fallback = Path(tempfile.gettempdir()) / f'sfactory-check-locks-{uid}'
    if fallback == primary:
        return (primary,)
    return (primary, fallback)


def _thread_check_lock_depths():
    depths = getattr(_ACTIVE_CHECK_LOCKS, 'depths', None)
    if depths is None:
        depths = {}
        _ACTIVE_CHECK_LOCKS.depths = depths
    return depths


def _find_held_lock_key(digest, depths, store_home=None):
    for folder in _check_lock_dirs(store_home=store_home):
        try:
            candidate_key = str((folder / f'{digest}.lock').resolve())
        except OSError:
            continue
        if depths.get(candidate_key, 0) > 0:
            return candidate_key
    return None


def _open_check_lock(digest, store_home=None):
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_CLOEXEC', 0)
    last_error = None
    for folder in _check_lock_dirs(store_home=store_home):
        try:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock_path = folder / f'{digest}.lock'
            lock_key = str(lock_path.resolve())
            fd = os.open(str(lock_path), flags, 0o600)
            try:
                os.set_inheritable(fd, False)
            except OSError:
                os.close(fd)
                raise
            return lock_key, fd
        except OSError as exc:
            last_error = exc
    raise last_error


@contextmanager
def _repo_check_lock(repo, deadline, *, store_home=None):
    if not repo:
        yield False
        return
    canonical = canonical_repo_root(repo)
    digest = hashlib.sha256(str(canonical).encode('utf-8', errors='surrogateescape')).hexdigest()[:32]
    depths = _thread_check_lock_depths()
    held_key = _find_held_lock_key(digest, depths, store_home=store_home)
    if held_key is not None:
        depths[held_key] += 1
        try:
            yield False
        finally:
            remaining_depth = depths.get(held_key, 1) - 1
            if remaining_depth > 0:
                depths[held_key] = remaining_depth
            else:
                depths.pop(held_key, None)
        return

    lock_key, fd = _open_check_lock(digest, store_home=store_home)
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError as exc:
                if deadline is None:
                    time.sleep(_CHECK_LOCK_POLL_INTERVAL)
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise FactoryError('temps maximal atteint') from exc
                time.sleep(min(_CHECK_LOCK_POLL_INTERVAL, remaining))
        depths[lock_key] = 1
        try:
            yield True
        finally:
            depths.pop(lock_key, None)
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def _is_isolated_checkout(checkout, repo):
    if not checkout or not repo:
        return False
    try:
        checkout_root = Path(checkout).expanduser().resolve()
        repo_root = Path(repo).expanduser().resolve()
    except OSError:
        return False
    if checkout_root == repo_root:
        return False
    return checkout_root != canonical_repo_root(repo)


def sandbox_check(checkout, check, log, deadline, lock_fd, *, repo=None, check_timeout=None):
    normalized = normalize_command(check, checkout=checkout)
    store_home = _infer_store_home(log, checkout)
    with _repo_check_lock(repo, deadline, store_home=store_home) as acquired_outer:
        if acquired_outer and store_home is not None and repo:
            current_jobs = tuple(dict.fromkeys(
                job_id
                for path in (log, checkout)
                if (job_id := _infer_job_id(store_home, path))
            ))
            while has_active_repo_sandbox_check(
                store_home,
                repo,
                exclude_dirs=(checkout,),
                skip_jobs=current_jobs,
            ):
                if deadline is None:
                    time.sleep(_ACTIVE_SANDBOX_POLL_INTERVAL)
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise FactoryError('temps maximal atteint')
                time.sleep(min(_ACTIVE_SANDBOX_POLL_INTERVAL, remaining))
            reap_inactive_repo_processes(
                store_home,
                repo,
                exclude_dirs=(checkout,),
                skip_jobs=current_jobs,
            )
        effective_deadline = _effective_check_deadline(deadline, timeout=check_timeout)
        with prepared_sandbox(checkout, repo=repo) as env:
            extra_modules = []
            ran_execute = False
            try:
                if command_uses_node(normalized):
                    extra_modules = ensure_node_modules(
                        checkout,
                        repo=repo,
                        command=normalized,
                        deadline=effective_deadline,
                        lock_fd=lock_fd,
                    )
                sandbox_exec = _sandbox_exec_path()
                if sandbox_exec:
                    command = [sandbox_exec, '-p', _seatbelt_profile(checkout, env), '--', *normalized]
                    ran_execute = True
                    execute(command, checkout, log, effective_deadline, lock_fd, env=env)
                    return
                if shutil.which('codex'):
                    command = ['codex', 'sandbox', '-P', ':workspace', '-C', str(checkout), '--', *normalized]
                    ran_execute = True
                    execute(command, checkout, log, effective_deadline, lock_fd, env=env)
                    return
                if not shutil.which('srt'):
                    raise FactoryError('Installer le sandbox local @anthropic-ai/sandbox-runtime (srt) ou Codex CLI pour les tests.')
                policy = dict(network=dict(allowedDomains=[], deniedDomains=[], allowLocalBinding=True),
                              filesystem=dict(denyRead=[], allowWrite=[str(Path(checkout).resolve())], denyWrite=['.git']))
                with NamedTemporaryFile(mode='w', dir=log.parent, suffix='.json') as settings:
                    json.dump(policy, settings)
                    settings.flush()
                    ran_execute = True
                    execute(['srt', '--settings', settings.name, '--', *normalized], checkout, log, effective_deadline, lock_fd, env=env)
            finally:
                if ran_execute and repo and _is_isolated_checkout(checkout, repo):
                    reap_checkout_processes(checkout)
                for dest in extra_modules:
                    cleanup_node_modules(dest)


def _command_summary(check, limit=160):
    summary = ' '.join(' '.join(str(part) for part in check).split())
    if len(summary) > limit:
        return summary[:limit - 1].rstrip() + '…'
    return summary


def run_checks(store, job, sha, checks, checkout, folder, deadline, lock_fd, *, repo=None):
    reports = []
    target_repo = repo
    if target_repo is None and store is not None and job is not None:
        target_repo = store.job(job)['profile'].get('repo')
    for index, check in enumerate(checks, 1):
        log = folder / f'check-{index}.log'
        store.record(job, 'check_started', json.dumps([sha, check, str(log)]))
        try:
            sandbox_check(checkout, check, log, deadline, lock_fd, repo=target_repo)
        except FactoryError as exc:
            detail = str(exc)
            summary = _command_summary(check)
            if summary and summary not in detail:
                prefix, sep, rest = detail.partition(': ')
                if sep:
                    body = f'[{summary}]\n{rest}' if rest.strip() else f'[{summary}]'
                    raise FactoryError(f'{prefix}: {body}') from exc
                raise FactoryError(f'{detail}: [{summary}]') from exc
            raise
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
