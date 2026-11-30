from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import tempfile

from .process import git
from .storage import FactoryError


NODE_DIRS = ('', 'frontend', 'web', 'client', 'app')
NODE_MODULES_CACHE_DIRS = frozenset({'.vite', '.vite-temp', '.cache', '.tmp'})
LOCKFILES = (
    ('package-lock.json', 'npm'),
    ('npm-shrinkwrap.json', 'npm'),
    ('pnpm-lock.yaml', 'pnpm'),
    ('yarn.lock', 'yarn'),
    ('bun.lock', 'bun'),
    ('bun.lockb', 'bun'),
)


def local_node_modules(repo, checkout, install_dir, lockfile):
    if not repo or not lockfile:
        return None
    repo_path = Path(repo).resolve()
    candidates = [repo_path]
    try:
        common = Path(git(repo_path, 'rev-parse', '--git-common-dir'))
        common = (repo_path / common).resolve() if not common.is_absolute() else common.resolve()
        if common.name == '.git' and common.parent not in candidates:
            candidates.append(common.parent)
    except FactoryError:
        pass
    target_lock = (checkout / install_dir / lockfile) if install_dir else (checkout / lockfile)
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
    if not repo:
        return []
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


def normalize_command(command):
    args = list(command)
    if (
        len(args) >= 2
        and Path(args[0]).name == 'swift'
        and args[1] in ('test', 'build', 'run')
        and '--disable-sandbox' not in args
    ):
        args.insert(2, '--disable-sandbox')
    return args


def base_env():
    return {
        k: os.environ[k]
        for k in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TMPDIR', 'GOPATH', 'GOMODCACHE')
        if k in os.environ
    }


@contextmanager
def prepared_sandbox(checkout, *, repo=None):
    root = Path(checkout).resolve()
    env = base_env()
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    scratch = None
    linked = []
    try:
        if root.is_dir():
            scratch = Path(tempfile.mkdtemp(prefix='.sfactory-sandbox-', dir=root))
            clang_cache = scratch / 'clang-module-cache'
            swiftpm_cache = scratch / 'swiftpm-cache'
            xdg_cache = scratch / 'xdg-cache'
            go_cache = scratch / 'go-build'
            go_tmp = scratch / 'go-tmp'
            for folder in (clang_cache, swiftpm_cache, xdg_cache, go_cache, go_tmp):
                folder.mkdir(parents=True, exist_ok=True)
            env['CLANG_MODULE_CACHE_PATH'] = str(clang_cache)
            env['SWIFTPM_MODULECACHE_OVERRIDE'] = str(clang_cache)
            env['SWIFT_PACKAGE_CACHE_PATH'] = str(swiftpm_cache)
            env['XDG_CACHE_HOME'] = str(xdg_cache)
            env['GOCACHE'] = str(go_cache)
            env['GOTMPDIR'] = str(go_tmp)
            env['GOTELEMETRY'] = 'off'
            linked = _hydrate_node_modules(root, repo)
        yield env
    finally:
        for dest in linked:
            cleanup_node_modules(dest)
        if scratch is not None:
            shutil.rmtree(scratch, ignore_errors=True)


@contextmanager
def worker_cache_env():
    """Provide writable isolated build caches in /tmp for write-role agents without polluting the git worktree."""
    scratch = Path(tempfile.mkdtemp(prefix='sfactory-agent-cache-'))
    try:
        clang_cache = scratch / 'clang-module-cache'
        swiftpm_cache = scratch / 'swiftpm-cache'
        xdg_cache = scratch / 'xdg-cache'
        go_cache = scratch / 'go-build'
        go_tmp = scratch / 'go-tmp'
        for folder in (clang_cache, swiftpm_cache, xdg_cache, go_cache, go_tmp):
            folder.mkdir(parents=True, exist_ok=True)
        yield {
            'PYTHONDONTWRITEBYTECODE': '1',
            'CLANG_MODULE_CACHE_PATH': str(clang_cache),
            'SWIFTPM_MODULECACHE_OVERRIDE': str(clang_cache),
            'SWIFT_PACKAGE_CACHE_PATH': str(swiftpm_cache),
            'XDG_CACHE_HOME': str(xdg_cache),
            'GOCACHE': str(go_cache),
            'GOTMPDIR': str(go_tmp),
            'GOTELEMETRY': 'off',
        }
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
