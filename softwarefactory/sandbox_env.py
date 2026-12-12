from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from urllib.parse import urlparse

from .process import execute, git
from .storage import FactoryError


NODE_DIRS = ('', 'frontend', 'web', 'client', 'app')
NODE_MODULES_CACHE_DIRS = frozenset({'.vite', '.vite-temp', '.vitest', '.cache', '.tmp'})
NODE_TOOLS = frozenset({
    'npm', 'npx', 'pnpm', 'yarn', 'bun', 'node',
    'vitest', 'jest', 'vite', 'tsc', 'make',
})
_SHELL_EXECUTABLES = frozenset({'sh', 'bash', 'zsh', 'dash'})
_INSTALL_SUBCOMMANDS = frozenset({'ci', 'install', 'i'})
_PM_VALUE_FLAGS = frozenset({
    '--prefix', '--dir', '--cwd', '-C', '--config', '--loglevel', '--registry',
    '--cache', '--userconfig', '--globalconfig',
})
_NPM_VALUE_FLAGS = frozenset({
    '--cache',
    '--loglevel',
    '--registry',
    '--config',
    '--userconfig',
    '--globalconfig',
    '--logs-dir',
    '--location',
    '--script-shell',
    '--shell',
    '--cafile',
    '--node-options',
})
_NPM_EXEC_VALUE_FLAGS = _NPM_VALUE_FLAGS | frozenset({'-p', '--package', '-c', '--call'})
_JS_SUBCOMMAND_RUNNERS = frozenset({
    'vitest',
    'playwright',
    'cypress',
    'next',
    'nuxt',
    'astro',
    'prisma',
    'drizzle-kit',
    'storybook',
    'svelte-kit',
    'remix',
    'react-router',
})
_NON_PATH_VALUE_FLAGS = frozenset({
    '-t',
    '--testNamePattern',
    '-g',
    '--grep',
    '--reporter',
    '--env',
    '--environment',
    '--mode',
})
_NODE_TEST_VALUE_FLAGS = frozenset({
    '--test-name-pattern',
    '--test-skip-pattern',
    '--test-reporter',
    '--test-reporter-destination',
    '--test-shard',
    '--test-timeout',
    '--test-concurrency',
    '--test-rerun-failures',
    '--test-coverage-include',
    '--test-coverage-exclude',
    '--test-coverage-branches',
    '--test-coverage-functions',
    '--test-coverage-lines',
    '--test-global-setup',
    '-r',
    '--require',
    '--import',
    '--loader',
    '--experimental-loader',
    '--conditions',
    '-C',
    '--env-file',
    '--env-file-if-exists',
    '--input-type',
    '--watch-path',
    '-e',
    '--eval',
    '-p',
    '--print',
})
_NODE_TEST_FILE_RE = re.compile(
    r'^(?:[^.].*\.(?:test|spec)|test-.*|test)\.(?:js|mjs|cjs|ts|mts|cts)$'
)
_NODE_TOOL_RE = re.compile(
    r'(?:^|[\s/;&|(`"\'])(?:npm|npx|pnpm|yarn|bun|node|vitest|jest|vite|tsc|make)(?=$|[\s;&|)`"\'])'
)
LOCKFILES = (
    ('package-lock.json', 'npm'),
    ('npm-shrinkwrap.json', 'npm'),
    ('pnpm-lock.yaml', 'pnpm'),
    ('yarn.lock', 'yarn'),
    ('bun.lock', 'bun'),
    ('bun.lockb', 'bun'),
)


def _sibling_worktrees(checkout_root):
    search_parents = [checkout_root.parent]
    if len(checkout_root.parents) >= 4 and checkout_root.parents[2].name == 'proofs':
        search_parents.append(checkout_root.parents[3])
    siblings = []
    seen = {checkout_root}
    for parent in search_parents:
        try:
            if not parent.is_dir():
                continue
            entries = sorted(parent.glob('tree-*'))
        except OSError:
            continue
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
                resolved = entry.resolve()
            except OSError:
                continue
            if resolved not in seen:
                seen.add(resolved)
                siblings.append(resolved)
    return siblings


def canonical_repo_root(repo):
    raw = Path(repo).expanduser()
    try:
        repo_path = raw.resolve()
    except OSError:
        return raw
    try:
        common_text = git(repo_path, 'rev-parse', '--git-common-dir').strip()
        if common_text:
            common = Path(common_text)
            common = (repo_path / common).resolve() if not common.is_absolute() else common.resolve()
            if common.name == '.git':
                return common.parent
    except (FactoryError, OSError):
        pass
    return repo_path


def local_node_modules(repo, checkout, install_dir, lockfile):
    if not lockfile or not checkout:
        return None
    checkout_root = Path(checkout).resolve()
    candidates = []
    if repo:
        repo_path = Path(repo).expanduser().resolve()
        candidates.append(repo_path)
        canonical = canonical_repo_root(repo_path)
        if canonical not in candidates:
            candidates.append(canonical)
    for sibling in _sibling_worktrees(checkout_root):
        if sibling not in candidates:
            candidates.append(sibling)
    target_lock = (checkout_root / install_dir / lockfile) if install_dir else (checkout_root / lockfile)
    try:
        expected = target_lock.read_bytes()
    except OSError:
        return None
    for base in candidates:
        source_dir = (base / install_dir) if install_dir else base
        source_lock = source_dir / lockfile
        modules = source_dir / 'node_modules'
        try:
            if modules.is_dir() and source_lock.is_file() and source_lock.read_bytes() == expected:
                return modules
        except OSError:
            continue
    return None


def materialize_node_modules(source, dest):
    source_path = Path(source).resolve()
    dest_path = Path(dest)
    cleanup_node_modules(dest_path)
    dest_path.mkdir(parents=True, exist_ok=True)
    try:
        for entry in source_path.iterdir():
            if entry.name in NODE_MODULES_CACHE_DIRS:
                continue
            os.symlink(entry, dest_path / entry.name)
    except Exception:
        cleanup_node_modules(dest_path)
        raise
    return dest_path


def cleanup_node_modules(dest):
    dest_path = Path(dest)
    if dest_path.is_symlink():
        dest_path.unlink(missing_ok=True)
    elif dest_path.is_dir():
        shutil.rmtree(dest_path, ignore_errors=True)


def _hydrate_node_modules(checkout, repo):
    root = Path(checkout).resolve()
    hydrated = []
    seen = set()
    for rel in NODE_DIRS:
        app_dir = (root / rel).resolve() if rel else root
        if not app_dir.is_relative_to(root) or not app_dir.is_dir():
            continue
        dest = app_dir / 'node_modules'
        if dest in seen or dest.exists() or dest.is_symlink():
            continue
        for filename, _tool in LOCKFILES:
            lock_path = app_dir / filename
            if not lock_path.is_file() or lock_path.is_symlink():
                continue
            source = local_node_modules(repo, root, rel, filename)
            if source is not None:
                materialize_node_modules(source, dest)
                hydrated.append(dest)
                seen.add(dest)
                break
    return hydrated


def _first_pm_subcommand(args):
    idx = 0
    while idx < len(args):
        token = args[idx]
        if token == '--':
            return None
        if token in _PM_VALUE_FLAGS:
            idx += 2
            continue
        if token.startswith('-'):
            idx += 1
            continue
        return token
    return None


def command_uses_node(command):
    if not command:
        return False
    args = [str(arg) for arg in command]
    idx = 0
    while idx < len(args) and Path(args[idx]).name.lower() == 'env':
        idx += 1
        while idx < len(args):
            token = args[idx]
            if token == '--':
                idx += 1
                break
            if token in ('-u', '-C', '-S', '--chdir', '--unset', '--split-string'):
                idx += 2
                continue
            if token.startswith('-') or '=' in token:
                idx += 1
                continue
            break
    if idx >= len(args):
        return False
    exe = Path(args[idx]).name.lower()
    if exe in NODE_TOOLS:
        if exe in ('npm', 'pnpm', 'yarn', 'bun'):
            sub = _first_pm_subcommand(args[idx + 1:])
            if sub in _INSTALL_SUBCOMMANDS:
                return False
        return True
    if exe in _SHELL_EXECUTABLES:
        rest = args[idx + 1:]
        for pos, token in enumerate(rest):
            if token.startswith('-') and not token.startswith('--') and 'c' in token[1:]:
                if pos + 1 < len(rest):
                    return bool(_NODE_TOOL_RE.search(rest[pos + 1]))
                break
    return False


def _install_commands(manager):
    if manager == 'npm':
        return (
            ['npm', 'ci', '--offline', '--no-audit', '--no-fund', '--ignore-scripts'],
            ['npm', 'ci', '--no-audit', '--no-fund', '--ignore-scripts'],
        )
    if manager == 'pnpm':
        return (
            ['pnpm', 'install', '--frozen-lockfile', '--offline', '--ignore-scripts'],
            ['pnpm', 'install', '--frozen-lockfile', '--ignore-scripts'],
        )
    if manager == 'yarn':
        return (
            ['yarn', 'install', '--frozen-lockfile', '--offline', '--ignore-scripts'],
            ['yarn', 'install', '--frozen-lockfile', '--ignore-scripts'],
        )
    if manager == 'bun':
        return (
            ['bun', 'install', '--frozen-lockfile', '--offline', '--ignore-scripts'],
            ['bun', 'install', '--frozen-lockfile', '--ignore-scripts'],
        )
    return ()


def _lockfile_cache_key(manager, lockfile, lock_bytes):
    digest = hashlib.sha256()
    digest.update(manager.encode('utf-8'))
    digest.update(b'\0')
    digest.update(lockfile.encode('utf-8'))
    digest.update(b'\0')
    digest.update(lock_bytes)
    return f'{manager}-{digest.hexdigest()[:24]}'


def _node_cache_root(checkout, *, repo=None):
    checkout_root = Path(checkout).resolve()
    if len(checkout_root.parents) >= 4 and checkout_root.parents[2].name == 'proofs':
        preferred = checkout_root.parents[3] / '.sfactory-node-cache'
    elif repo is not None and checkout_root == Path(repo).resolve():
        preferred = Path(tempfile.gettempdir()) / 'sfactory-node-cache'
    else:
        preferred = checkout_root.parent / '.sfactory-node-cache'
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        return preferred
    except OSError:
        fallback = Path(tempfile.gettempdir()) / 'sfactory-node-cache'
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


@contextmanager
def _lock_fd_context(lock_fd):
    if lock_fd is not None:
        yield lock_fd
        return
    with open(os.devnull, 'rb') as handle:
        yield handle.fileno()


def install_lockfile_node_modules(app_dir, lockfile, manager, *, cache_root, deadline=None, lock_fd=None):
    app_path = Path(app_dir).resolve()
    pkg_path = app_path / 'package.json'
    lock_path = app_path / lockfile
    if not pkg_path.is_file() or pkg_path.is_symlink() or not lock_path.is_file() or lock_path.is_symlink():
        return None
    commands = _install_commands(manager)
    if not commands:
        return None
    try:
        lock_bytes = lock_path.read_bytes()
    except OSError:
        return None
    cache_dir = Path(cache_root).resolve()
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    key = _lockfile_cache_key(manager, lockfile, lock_bytes)
    cached_entry = cache_dir / key
    cached_modules = cached_entry / 'node_modules'
    if cached_modules.is_dir():
        return cached_modules

    staging = None
    meta_dir = None
    try:
        staging = Path(tempfile.mkdtemp(prefix=f'.staging-{key}-', dir=cache_dir))
        meta_dir = Path(tempfile.mkdtemp(prefix=f'.meta-{key}-', dir=cache_dir))
        shutil.copy2(pkg_path, staging / 'package.json')
        shutil.copy2(lock_path, staging / lockfile)
        logs_dir = meta_dir / 'npm-logs'
        logs_dir.mkdir(parents=True, exist_ok=True)
        install_env = base_env()
        install_env['npm_config_logs_dir'] = str(logs_dir)
        install_env['npm_config_update_notifier'] = 'false'
        install_log = meta_dir / 'install.log'

        installed = False
        with _lock_fd_context(lock_fd) as active_fd:
            for cmd in commands:
                if deadline is not None and time.monotonic() >= deadline:
                    break
                try:
                    execute(cmd, staging, install_log, deadline, active_fd, env=install_env)
                    if (staging / 'node_modules').is_dir():
                        installed = True
                        break
                except (FactoryError, OSError):
                    cleanup_node_modules(staging / 'node_modules')
                    continue
        if not installed:
            return None
        try:
            staging.rename(cached_entry)
            staging = None
        except OSError:
            if not cached_modules.is_dir():
                shutil.rmtree(cached_entry, ignore_errors=True)
                staging.rename(cached_entry)
                staging = None
        return cached_modules if cached_modules.is_dir() else None
    except OSError:
        return None
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        if meta_dir is not None:
            shutil.rmtree(meta_dir, ignore_errors=True)


def ensure_node_modules(checkout, *, repo=None, command=None, deadline=None, lock_fd=None, cache_root=None):
    if command is not None and not command_uses_node(command):
        return []
    root = Path(checkout).resolve()
    if not root.is_dir():
        return []
    hydrated = []
    seen = set()
    resolved_cache = None
    try:
        for rel in NODE_DIRS:
            app_dir = (root / rel).resolve() if rel else root
            if not app_dir.is_relative_to(root) or not app_dir.is_dir():
                continue
            dest = app_dir / 'node_modules'
            if dest in seen or dest.exists() or dest.is_symlink():
                continue
            for filename, manager in LOCKFILES:
                lock_path = app_dir / filename
                if not lock_path.is_file() or lock_path.is_symlink():
                    continue
                source = local_node_modules(repo, root, rel, filename)
                if source is None:
                    if resolved_cache is None:
                        resolved_cache = Path(cache_root).resolve() if cache_root is not None else _node_cache_root(root, repo=repo)
                    source = install_lockfile_node_modules(
                        app_dir,
                        filename,
                        manager,
                        cache_root=resolved_cache,
                        deadline=deadline,
                        lock_fd=lock_fd,
                    )
                if source is not None:
                    materialize_node_modules(source, dest)
                    hydrated.append(dest)
                    seen.add(dest)
                break
    except Exception:
        for dest in hydrated:
            cleanup_node_modules(dest)
        raise
    return hydrated


def _node_exec_index(args):
    idx = 0
    while idx < len(args) and Path(args[idx]).name.lower() == 'env':
        idx += 1
        while idx < len(args):
            token = args[idx]
            if token == '--':
                idx += 1
                break
            if token in ('-u', '-S'):
                idx += 2
                continue
            if token == '-C':
                return None
            if token.startswith('-') or '=' in token:
                idx += 1
                continue
            break
    if idx < len(args) and Path(args[idx]).name.lower() == 'node':
        return idx
    return None


def _has_node_test_flag(args, start):
    idx = start
    while idx < len(args):
        token = args[idx]
        if token == '--':
            return False
        if token == '--test':
            return True
        if token in _NODE_TEST_VALUE_FLAGS:
            idx += 2
            continue
        if token.startswith('-'):
            idx += 1
            continue
        return False
    return False


def _discover_node_test_files(root, directory):
    discovered = []
    for current, dirnames, filenames in os.walk(directory):
        dirnames[:] = sorted(
            name for name in dirnames
            if name != 'node_modules' and not name.startswith('.')
        )
        current_path = Path(current)
        for filename in sorted(filenames):
            if filename.startswith('.') or not _NODE_TEST_FILE_RE.match(filename):
                continue
            file_path = current_path / filename
            try:
                if not file_path.is_file():
                    continue
                rel = file_path.relative_to(root).as_posix()
            except (OSError, ValueError):
                continue
            discovered.append(rel)
    return sorted(discovered)


def _expand_node_test_directories(args, checkout):
    node_idx = _node_exec_index(args)
    if node_idx is None or not _has_node_test_flag(args, node_idx + 1):
        return args
    try:
        root = Path(checkout).resolve()
        if not root.is_dir():
            return args
    except OSError:
        return args

    expanded = list(args[:node_idx + 1])
    idx = node_idx + 1
    after_double_dash = False
    while idx < len(args):
        token = args[idx]
        if not after_double_dash:
            if token == '--':
                after_double_dash = True
                expanded.append(token)
                idx += 1
                continue
            if token in _NODE_TEST_VALUE_FLAGS:
                expanded.append(token)
                if idx + 1 < len(args):
                    expanded.append(args[idx + 1])
                idx += 2
                continue
            if token.startswith('-'):
                expanded.append(token)
                idx += 1
                continue
        replaced = False
        if token:
            try:
                token_path = Path(token)
                candidate = token_path.resolve() if token_path.is_absolute() else (root / token_path).resolve()
                if candidate.is_relative_to(root) and candidate.is_dir():
                    matches = _discover_node_test_files(root, candidate)
                    if matches:
                        expanded.extend(matches)
                        replaced = True
            except OSError:
                replaced = False
        if not replaced:
            expanded.append(token)
        idx += 1
    return expanded


def _env_sets_chdir(token):
    if token == '-C' or token == '--chdir' or token.startswith('--chdir='):
        return True
    if token.startswith('-') and not token.startswith('--') and len(token) > 1:
        for ch in token[1:]:
            if ch == 'C':
                return True
            if ch in ('u', 'S', 'P'):
                return False
    return False


def _skip_leading_env(args):
    idx = 0
    while idx < len(args) and Path(args[idx]).name.lower() == 'env':
        env_exe = args[idx]
        if '/' in env_exe and not Path(env_exe).is_absolute():
            return None
        idx += 1
        while idx < len(args):
            token = args[idx]
            if token == '--':
                idx += 1
                break
            if _env_sets_chdir(token):
                return None
            if token in ('-u', '-S', '-P', '--unset', '--split-string'):
                idx += 2
                continue
            if token.startswith('-') or '=' in token:
                idx += 1
                continue
            break
    return idx if idx < len(args) else None


def _is_workspace_flag(token):
    return (
        token in ('-w', '--workspace', '--workspaces', '-ws')
        or token.startswith('--workspace=')
        or token.startswith('--workspaces=')
    )


def _scan_npm_option_block(args, start, value_flags):
    kept = []
    prefix = None
    idx = start
    while idx < len(args):
        token = args[idx]
        if token == '--':
            return kept, prefix, idx, True
        if _is_workspace_flag(token):
            return None
        if token in ('--prefix', '-C'):
            if idx + 1 >= len(args):
                return None
            prefix = args[idx + 1]
            idx += 2
            continue
        if token.startswith('--prefix='):
            prefix = token.split('=', 1)[1]
            idx += 1
            continue
        if token in value_flags:
            if idx + 1 >= len(args):
                return None
            kept.append(token)
            kept.append(args[idx + 1])
            idx += 2
            continue
        if token.startswith('-'):
            kept.append(token)
            idx += 1
            continue
        return kept, prefix, idx, False
    return kept, prefix, idx, False


def _path_exists(path):
    try:
        return path.exists()
    except OSError:
        return False


def _rebase_exec_path(val, root, target_dir):
    if not val:
        return val
    val_path = Path(val)
    if val_path.is_absolute():
        return val
    if _path_exists(target_dir / val_path):
        return val
    if _path_exists(root / val_path):
        try:
            resolved = (root / val_path).resolve()
        except OSError:
            return val
        if resolved == target_dir:
            return '.'
        if resolved.is_relative_to(target_dir):
            return resolved.relative_to(target_dir).as_posix()
        return None
    return val


def _rebase_exec_args(exec_args, root, target_dir):
    if not exec_args:
        return []
    rebased = []
    first = exec_args[0]
    runner = Path(first).name.lower()
    if '/' in first:
        new_first = _rebase_exec_path(first, root, target_dir)
        if new_first is None:
            return None
        if new_first != first and '/' not in new_first and new_first != '.':
            new_first = f'./{new_first}'
        rebased.append(new_first)
    else:
        rebased.append(first)

    idx = 1
    after_double_dash = False
    while idx < len(exec_args):
        token = exec_args[idx]
        if (
            idx == 1
            and runner in _JS_SUBCOMMAND_RUNNERS
            and token
            and not token.startswith('-')
            and '/' not in token
            and '.' not in token
        ):
            rebased.append(token)
            idx += 1
            continue
        if not after_double_dash:
            if token == '--':
                after_double_dash = True
                rebased.append(token)
                idx += 1
                continue
            if token in _NON_PATH_VALUE_FLAGS:
                rebased.append(token)
                if idx + 1 < len(exec_args):
                    rebased.append(exec_args[idx + 1])
                idx += 2
                continue
            if token.startswith('--') and '=' in token:
                flag, val = token.split('=', 1)
                if flag in _NON_PATH_VALUE_FLAGS:
                    rebased.append(token)
                else:
                    new_val = _rebase_exec_path(val, root, target_dir)
                    if new_val is None:
                        return None
                    rebased.append(f'{flag}={new_val}')
                idx += 1
                continue
            if token.startswith('-'):
                rebased.append(token)
                idx += 1
                continue
        new_token = _rebase_exec_path(token, root, target_dir)
        if new_token is None:
            return None
        if new_token != token and new_token.startswith('-') and not after_double_dash:
            new_token = f'./{new_token}'
        rebased.append(new_token)
        idx += 1
    return rebased


def _normalize_npm_prefix_exec(args, checkout):
    exe_idx = _skip_leading_env(args)
    if exe_idx is None:
        return args
    exe_token = args[exe_idx]
    exe = Path(exe_token).name.lower()
    if exe not in ('npm', 'npx'):
        return args
    if '/' in exe_token and not Path(exe_token).is_absolute():
        return args

    if exe == 'npm':
        pre = _scan_npm_option_block(args, exe_idx + 1, _NPM_VALUE_FLAGS)
        if pre is None:
            return args
        pre_kept, pre_prefix, sub_idx, stopped_on_dd = pre
        if stopped_on_dd or sub_idx >= len(args):
            return args
        subcmd = args[sub_idx]
        if subcmd not in ('exec', 'x'):
            return args
        post = _scan_npm_option_block(args, sub_idx + 1, _NPM_EXEC_VALUE_FLAGS)
        if post is None:
            return args
        post_kept, post_prefix, exec_idx, post_dd = post
        prefix_val = post_prefix if post_prefix is not None else pre_prefix
        npm_head = [*args[:exe_idx + 1], *pre_kept, subcmd, *post_kept]
    else:
        post = _scan_npm_option_block(args, exe_idx + 1, _NPM_EXEC_VALUE_FLAGS)
        if post is None:
            return args
        post_kept, post_prefix, exec_idx, post_dd = post
        prefix_val = post_prefix
        npm_head = [*args[:exe_idx + 1], *post_kept]

    if not prefix_val:
        return args

    try:
        root = Path(checkout).resolve()
        if not root.is_dir():
            return args
        prefix_path = Path(prefix_val)
        target_dir = prefix_path.resolve() if prefix_path.is_absolute() else (root / prefix_path).resolve()
        if not target_dir.is_dir() or not target_dir.is_relative_to(root) or target_dir == root:
            return args
    except OSError:
        return args

    if post_dd:
        npm_head.append('--')
        exec_args = args[exec_idx + 1:]
    else:
        exec_args = args[exec_idx:]

    rebased_exec_args = _rebase_exec_args(exec_args, root, target_dir)
    if rebased_exec_args is None:
        return args

    rel_prefix = target_dir.relative_to(root).as_posix()
    if rel_prefix.startswith('-'):
        rel_prefix = f'./{rel_prefix}'
    return ['env', '-C', rel_prefix, *npm_head, *rebased_exec_args]


def normalize_command(command, *, checkout=None):
    args = list(command)
    if (
        len(args) >= 2
        and Path(args[0]).name == 'swift'
        and args[1] in ('test', 'build', 'run')
        and '--disable-sandbox' not in args
    ):
        args.insert(2, '--disable-sandbox')
        return args
    if checkout is not None:
        args = _expand_node_test_directories(args, checkout)
        args = _normalize_npm_prefix_exec(args, checkout)
    return args


_LOOPBACK_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1'})
_TEST_ENV_FILES = ('.env.test.local', '.env.test', '.env')


def _loopback_test_database_url(raw):
    text = str(raw or '').strip()
    if not text or any(ch in text for ch in ('\r', '\n', '\0')):
        return None
    try:
        parsed = urlparse(text)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ('postgres', 'postgresql'):
        return None
    host = (parsed.hostname or '').strip().lower()
    if host not in _LOOPBACK_HOSTS:
        return None
    return text


def _read_env_file_value(path, key):
    try:
        raw = Path(path).read_text(encoding='utf-8')
    except OSError:
        return None
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        if stripped.startswith('export '):
            stripped = stripped[7:].strip()
        if '=' not in stripped:
            continue
        name, val = stripped.split('=', 1)
        if name.strip() != key:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        return val
    return None


def resolve_test_database_url(repo=None):
    if repo:
        candidates = []
        try:
            repo_path = Path(repo).expanduser().resolve()
            candidates.append(repo_path)
            canonical = canonical_repo_root(repo_path)
            if canonical not in candidates:
                candidates.append(canonical)
        except OSError:
            candidates = []
        for base in candidates:
            for filename in _TEST_ENV_FILES:
                candidate_file = base / filename
                if not candidate_file.is_file():
                    continue
                val = _read_env_file_value(candidate_file, 'TEST_DATABASE_URL')
                safe = _loopback_test_database_url(val)
                if safe:
                    return safe
    return _loopback_test_database_url(os.environ.get('TEST_DATABASE_URL'))


_CARGO_READONLY_ENTRIES = ('registry', 'git', 'bin', 'config.toml', 'config')


def _host_cargo_home():
    raw = os.environ.get('CARGO_HOME')
    if raw:
        return Path(raw).expanduser()
    home = os.environ.get('HOME')
    if home:
        return Path(home).expanduser() / '.cargo'
    return None


def base_env():
    env = {
        k: os.environ[k]
        for k in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR', 'GOPATH', 'GOMODCACHE', 'CARGO_HOME', 'RUSTUP_HOME')
        if k in os.environ
    }
    cargo_home = _host_cargo_home()
    if cargo_home is not None:
        cargo_bin = cargo_home / 'bin'
        try:
            if cargo_bin.is_dir():
                cargo_bin_str = str(cargo_bin)
                current_path = env.get('PATH', '')
                path_parts = [p for p in current_path.split(os.pathsep) if p]
                if not any(os.path.normpath(p) == cargo_bin_str for p in path_parts):
                    env['PATH'] = f'{current_path}{os.pathsep}{cargo_bin_str}' if current_path else cargo_bin_str
        except OSError:
            pass
    safe_test_db = _loopback_test_database_url(os.environ.get('TEST_DATABASE_URL'))
    if safe_test_db:
        env['TEST_DATABASE_URL'] = safe_test_db
    return env


def _prepare_writable_cargo_home(scratch):
    host_cargo = _host_cargo_home()
    if host_cargo is None:
        return None
    cargo_home = scratch / 'cargo-home'
    try:
        if not host_cargo.is_dir():
            return None
        cargo_home.mkdir(parents=True, exist_ok=True)
        for name in _CARGO_READONLY_ENTRIES:
            src = host_cargo / name
            if src.exists():
                os.symlink(src.resolve(), cargo_home / name)
        global_cache = host_cargo / '.global-cache'
        if global_cache.is_file() and not global_cache.is_symlink():
            shutil.copy2(global_cache, cargo_home / '.global-cache')
        return str(cargo_home)
    except (OSError, shutil.Error):
        shutil.rmtree(cargo_home, ignore_errors=True)
        return None


def _prepare_writable_npm_cache(scratch):
    raw = os.environ.get('npm_config_cache') or os.environ.get('NPM_CONFIG_CACHE')
    if raw:
        host_cache = Path(raw).expanduser()
    elif os.environ.get('HOME'):
        host_cache = Path(os.environ['HOME']) / '.npm'
    else:
        return None
    host_cacache = host_cache / '_cacache'
    host_content = host_cacache / 'content-v2'
    host_index = host_cacache / 'index-v5'
    try:
        if not (host_content.is_dir() and host_index.is_dir()):
            return None
        npm_cache = scratch / 'npm-cache'
        cacache = npm_cache / '_cacache'
        cacache.mkdir(parents=True, exist_ok=True)
        os.symlink(host_content.resolve(), cacache / 'content-v2')
        shutil.copytree(host_index, cacache / 'index-v5', dirs_exist_ok=True)
        (cacache / 'tmp').mkdir(parents=True, exist_ok=True)
        return str(npm_cache)
    except (OSError, shutil.Error):
        shutil.rmtree(scratch / 'npm-cache', ignore_errors=True)
        return None


def _populate_cache_dirs(scratch):
    clang_cache = scratch / 'clang-module-cache'
    swiftpm_cache = scratch / 'swiftpm-cache'
    xdg_cache = scratch / 'xdg-cache'
    go_cache = scratch / 'go-build'
    go_tmp = scratch / 'go-tmp'
    npm_logs = scratch / 'npm-logs'
    pycache = scratch / 'pycache'
    for folder in (clang_cache, swiftpm_cache, xdg_cache, go_cache, go_tmp, npm_logs, pycache):
        folder.mkdir(parents=True, exist_ok=True)
    result = {
        'PYTHONPYCACHEPREFIX': str(pycache),
        'CLANG_MODULE_CACHE_PATH': str(clang_cache),
        'SWIFTPM_MODULECACHE_OVERRIDE': str(clang_cache),
        'SWIFT_PACKAGE_CACHE_PATH': str(swiftpm_cache),
        'XDG_CACHE_HOME': str(xdg_cache),
        'GOCACHE': str(go_cache),
        'GOTMPDIR': str(go_tmp),
        'GOTELEMETRY': 'off',
        'npm_config_logs_dir': str(npm_logs),
    }
    npm_cache = _prepare_writable_npm_cache(scratch)
    if npm_cache:
        result['npm_config_cache'] = npm_cache
    return result


@contextmanager
def prepared_sandbox(checkout, *, repo=None):
    root = Path(checkout).resolve()
    env = base_env()
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env.setdefault('CARGO_NET_OFFLINE', 'true')
    test_db_url = resolve_test_database_url(repo)
    if test_db_url:
        env['TEST_DATABASE_URL'] = test_db_url
    scratch = None
    linked = []
    try:
        if root.is_dir():
            scratch = Path(tempfile.mkdtemp(prefix='.sfactory-sandbox-', dir=root))
            env.update(_populate_cache_dirs(scratch))
            cargo_home = _prepare_writable_cargo_home(scratch)
            if cargo_home:
                env['CARGO_HOME'] = cargo_home
            linked = _hydrate_node_modules(root, repo)
        yield env
    finally:
        for dest in linked:
            cleanup_node_modules(dest)
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)


@contextmanager
def worker_cache_env(repo=None):
    """Provide writable isolated build caches in /tmp for write-role agents without polluting the git worktree."""
    scratch = Path(tempfile.mkdtemp(prefix='sfactory-agent-cache-'))
    try:
        extra = {
            'PYTHONDONTWRITEBYTECODE': '1',
            **_populate_cache_dirs(scratch),
        }
        test_db_url = resolve_test_database_url(repo)
        if test_db_url:
            extra['TEST_DATABASE_URL'] = test_db_url
        yield extra
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
