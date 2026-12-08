from pathlib import Path
import re

from .process import git
from .storage import FactoryError

_CODE_TEST_SUFFIXES = frozenset({
    '.py', '.go', '.js', '.jsx', '.ts', '.tsx', '.mjs', '.cjs', '.swift', '.rs', '.rb', '.php', '.java', '.kt',
})
_JS_TS_SUFFIXES = ('.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs')
_TEST_DIR_NAMES = frozenset({'tests', 'test', '__tests__', 'spec', 'specs', 'e2e', 'integration'})
_MAX_SCAN_TEST_FILES = 80
_MAX_SCAN_BYTES = 24000
_MIN_STEM_LEN = 3
_GENERIC_STEMS = frozenset({
    'index', 'main', 'app', 'mod', 'init', '__init__', 'types', 'utils', 'util', 'helpers',
    'helper', 'common', 'config', 'constants', 'styles', 'style', 'page', 'layout', 'route',
})


def _tracked_files(checkout):
    try:
        raw = git(checkout, 'ls-files')
    except (FactoryError, OSError):
        return []
    return [line.strip() for line in raw.splitlines() if line.strip()]


def is_test_file(rel_path):
    path = Path(rel_path)
    suffix = path.suffix.lower()
    if suffix not in _CODE_TEST_SUFFIXES:
        return False
    name = path.name.lower()
    parts = [p.lower() for p in path.parts[:-1]]
    if (
        name.startswith('test_')
        or name.endswith('_test.py')
        or name.endswith('_test.go')
        or name.endswith('_test.rs')
        or name.endswith('tests.swift')
        or name.endswith('test.swift')
        or '.test.' in name
        or '.spec.' in name
        or '_spec.' in name
    ):
        return True
    if any(part in _TEST_DIR_NAMES for part in parts):
        if name in ('conftest.py', 'setup.py', 'setup.ts', 'setup.js', 'helpers.py', 'helpers.ts', 'helpers.js'):
            return False
        return True
    return False


def _test_priority(rel_path):
    low = rel_path.lower()
    if '.spec.' in low or 'e2e' in low or 'storefront' in low or 'integration' in low:
        return (0, rel_path)
    if low.startswith(('tests/', 'test/', 'web/tests/', 'frontend/tests/')):
        return (1, rel_path)
    return (2, rel_path)


def discover_test_files(tracked, *, limit=40):
    found = [p for p in tracked if is_test_file(p)]
    found.sort(key=_test_priority)
    return found[:limit]


def companion_unit_tests(source_files, tracked):
    tracked_set = set(tracked)
    candidates = []
    seen = set()

    def add(path):
        if path in tracked_set and path not in seen and path not in source_files:
            seen.add(path)
            candidates.append(path)

    for rel in source_files:
        if is_test_file(rel):
            continue
        p = Path(rel)
        parent = p.parent.as_posix()
        prefix = '' if parent in ('', '.') else parent + '/'
        stem = p.stem
        suffix = p.suffix.lower()
        if not stem or stem == '__init__':
            continue
        if suffix == '.go':
            add(f'{prefix}{stem}_test.go')
        elif suffix == '.py':
            add(f'{prefix}test_{stem}.py')
            add(f'{prefix}{stem}_test.py')
            add(f'tests/test_{stem}.py')
            add(f'tests/{stem}_test.py')
            if prefix:
                add(f'{prefix}tests/test_{stem}.py')
        elif suffix in _JS_TS_SUFFIXES:
            for ext in _JS_TS_SUFFIXES:
                add(f'{prefix}{stem}.test{ext}')
                add(f'{prefix}{stem}.spec{ext}')
                add(f'{prefix}__tests__/{stem}.test{ext}')
                add(f'{prefix}__tests__/{stem}.spec{ext}')
        elif suffix == '.swift':
            target_names = {f'{stem}Tests.swift', f'{stem}Test.swift'}
            matches = [t for t in tracked if Path(t).name in target_names and is_test_file(t)]
            if len(matches) == 1:
                add(matches[0])
        elif suffix == '.rs':
            add(f'{prefix}{stem}_test.rs')
            add(f'tests/{stem}.rs')
    return candidates


def _reference_patterns(source_files):
    patterns = []
    seen = set()
    for rel in source_files:
        if is_test_file(rel):
            continue
        p = Path(rel)
        stem = p.stem
        no_ext = p.with_suffix('').as_posix()
        for token in (no_ext, rel):
            if len(token) >= 5 and token not in seen:
                seen.add(token)
                patterns.append(re.compile(re.escape(token)))
        if len(stem) >= _MIN_STEM_LEN and stem.lower() not in _GENERIC_STEMS:
            key = f'stem:{stem}'
            if key not in seen:
                seen.add(key)
                patterns.append(re.compile(rf'(?<![A-Za-z0-9_]){re.escape(stem)}(?![A-Za-z0-9_])'))
    return patterns


def _read_bounded(path):
    try:
        with path.open('r', encoding='utf-8', errors='replace') as stream:
            return stream.read(_MAX_SCAN_BYTES)
    except OSError:
        return ''


def find_related_tests(checkout, task_files, *, tracked=None, limit=10):
    root = Path(checkout)
    all_tracked = list(tracked) if tracked is not None else _tracked_files(root)
    assigned = set(task_files)
    source_files = [f for f in task_files if not is_test_file(f)]
    if not source_files:
        return {'companions': [], 'related': []}

    companions = companion_unit_tests(source_files, all_tracked)
    related = []
    seen = set(assigned) | set(companions)

    # 1. Same Go package *_test.go files (often share package internals and break together)
    go_dirs = {Path(f).parent.as_posix() for f in source_files if f.endswith('.go')}
    if go_dirs:
        for path in sorted(all_tracked):
            if path in seen or not path.endswith('_test.go'):
                continue
            if Path(path).parent.as_posix() in go_dirs:
                seen.add(path)
                related.append(path)
                if len(related) >= limit:
                    return {'companions': companions, 'related': related[:limit]}

    # 2. Static reference scan across tracked test files (prioritizing spec/e2e/integration)
    patterns = _reference_patterns(source_files)
    if patterns:
        test_pool = [p for p in discover_test_files(all_tracked, limit=_MAX_SCAN_TEST_FILES) if p not in seen]
        for rel_test in test_pool:
            text = _read_bounded(root / rel_test)
            if not text:
                continue
            if any(pat.search(text) for pat in patterns):
                seen.add(rel_test)
                related.append(rel_test)
                if len(related) >= limit:
                    break

    return {'companions': companions, 'related': related[:limit]}


def _is_protected(path, protected):
    return any(path == p or path.startswith(p.rstrip('/') + '/') for p in protected)


def augment_plan_with_companion_tests(plan, checkout, protected):
    """Add uncontested 1-to-1 companion unit tests to task.files when omitted by the coordinator.

    Returns a dict mapping task_id -> list of auto-added companion test paths.
    Never modifies protected paths, proof-pinned test_files, or files owned by any other task.
    """
    tasks = plan.get('tasks') or []
    if not tasks:
        return {}
    tracked = _tracked_files(checkout)
    if not tracked:
        return {}
    pinned = set()
    for group in (plan.get('proofs') or (), plan.get('regressions') or ()):
        for item in group:
            if isinstance(item, dict):
                for path in item.get('test_files') or ():
                    if isinstance(path, str) and path:
                        pinned.add(path)
    claimed = {path for task in tasks for path in (task.get('files') or ())}
    added = {}
    for task in tasks:
        task_files = list(task.get('files') or ())
        candidates = companion_unit_tests(task_files, tracked)
        extras = []
        for path in candidates:
            if path in claimed or path in pinned or _is_protected(path, protected):
                continue
            claimed.add(path)
            task['files'].append(path)
            extras.append(path)
        if extras:
            added[task['id']] = extras
    return added
