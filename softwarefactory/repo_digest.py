import json
import re
import shutil
from collections import defaultdict
from pathlib import Path

from .impact import discover_test_files
from .process import git
from .storage import FactoryError

MAX_LISTED_FILES = 150
MAX_DIGEST_CHARS = 6500
MAX_COMPACT_COMMAND_CHARS = 240
MAX_INCONCLUSIVE_ARG_CHARS = 800

NOISE_FILENAMES = frozenset({
    'package-lock.json',
    'pnpm-lock.yaml',
    'yarn.lock',
    'bun.lock',
    'bun.lockb',
    'uv.lock',
    'poetry.lock',
    'cargo.lock',
    'gemfile.lock',
    'podfile.lock',
    'composer.lock',
    'go.sum',
    '.ds_store',
})

NOISE_SUFFIXES = frozenset({
    '.png', '.jpg', '.jpeg', '.gif', '.webp', '.ico', '.svg', '.bmp', '.tiff',
    '.woff', '.woff2', '.ttf', '.otf', '.eot',
    '.pdf', '.zip', '.tar', '.gz', '.bz2', '.xz', '.7z',
    '.mp4', '.mov', '.webm', '.mp3', '.wav', '.ogg',
    '.map', '.pyc', '.pyo', '.o', '.a', '.so', '.dylib', '.dll', '.exe',
    '.sqlite', '.sqlite3', '.db',
})

NOISE_DIRS = frozenset({
    'node_modules', 'dist', 'build', '.venv', 'venv', 'vendor', '__pycache__',
    '.git', '.next', '.turbo', '.cache', 'coverage', '.ruff_cache', 'pods', '.build',
})

MANIFEST_SUBDIRS = ('', 'frontend', 'web', 'client', 'app', 'backend', 'server', 'api')

TEST_PKG_PATTERNS = (
    'vitest', 'jest', 'mocha', 'ava', 'playwright', 'cypress', 'testing-library',
    'vite', 'next', 'typescript', 'eslint', 'biome', 'tsx', 'ts-node', 'storybook',
)

RUNTIMES = ('python3', 'uv', 'node', 'npm', 'pnpm', 'yarn', 'go', 'swift', 'cargo', 'pytest', 'rg')


def _is_noise_path(rel_path):
    parts = rel_path.split('/')
    if any(part.lower() in NOISE_DIRS for part in parts[:-1]):
        return True
    name = parts[-1].lower()
    if name in NOISE_FILENAMES:
        return True
    suffix = Path(name).suffix.lower()
    return suffix in NOISE_SUFFIXES


def _tracked_files(checkout):
    try:
        raw = git(checkout, 'ls-files')
    except (FactoryError, OSError):
        return []
    return [line for line in raw.splitlines() if line.strip()]


def _summarize_files(tracked):
    filtered = [path for path in tracked if not _is_noise_path(path)]
    if len(filtered) <= MAX_LISTED_FILES:
        summary = {'files': filtered}
        if len(tracked) != len(filtered):
            summary['total_tracked'] = len(tracked)
        return summary
    root_files = [path for path in filtered if '/' not in path][:40]
    buckets = defaultdict(list)
    for path in filtered:
        if '/' not in path:
            continue
        parts = path.split('/')
        prefix = '/'.join(parts[:2]) if len(parts) > 2 else parts[0]
        buckets[prefix].append(path)
    ordered = sorted(buckets.items(), key=lambda item: (-len(item[1]), item[0]))[:40]
    directories = {
        prefix: {'count': len(paths), 'sample': paths[:4]}
        for prefix, paths in ordered
    }
    return {
        'total_source_files': len(filtered),
        'total_tracked': len(tracked),
        'root_files': root_files,
        'directories': directories,
    }


def _read_text_limited(path, limit=24000):
    try:
        with path.open('r', encoding='utf-8', errors='replace') as stream:
            return stream.read(limit)
    except OSError:
        return ''


def _extract_package_json(path):
    raw = _read_text_limited(path, 64000)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    entry = {}
    scripts = data.get('scripts')
    if isinstance(scripts, dict) and scripts:
        entry['scripts'] = {str(k): str(v)[:140] for k, v in list(scripts.items())[:25]}
    tooling = []
    for section in ('devDependencies', 'dependencies'):
        deps = data.get(section)
        if not isinstance(deps, dict):
            continue
        for name in deps:
            low = str(name).lower()
            if any(pat in low for pat in TEST_PKG_PATTERNS) and name not in tooling:
                tooling.append(str(name))
    if tooling:
        entry['tooling'] = sorted(tooling)[:20]
    return entry or None


def _extract_go_mod(path):
    lines = []
    for line in _read_text_limited(path, 4000).splitlines():
        stripped = line.strip()
        if stripped.startswith(('module ', 'go ')):
            lines.append(stripped)
        if len(lines) >= 4:
            break
    return '\n'.join(lines) or None


def _extract_pyproject(path):
    lines = _read_text_limited(path, 16000).splitlines()
    picked = []
    keep = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith('['):
            low = stripped.lower()
            keep = any(
                key in low
                for key in ('[project]', '[project.scripts]', 'pytest', 'ruff', 'unittest', 'coverage')
            )
            if keep:
                picked.append(stripped)
            continue
        if keep and stripped and not stripped.startswith('#'):
            picked.append(stripped[:140])
            if len(picked) >= 24:
                break
    return '\n'.join(picked)[:900] or None


def _extract_package_swift(path):
    text = _read_text_limited(path, 16000)
    targets = re.findall(r'\.(?:executableTarget|testTarget|target)\(\s*name:\s*"([^"]+)"', text)
    if targets:
        return {'targets': targets[:20]}
    return None


def _extract_cargo_toml(path):
    lines = [
        line.strip()[:120]
        for line in _read_text_limited(path, 4000).splitlines()
        if line.strip() and not line.strip().startswith('#')
    ][:18]
    return '\n'.join(lines) or None


def _extract_makefile(path):
    targets = []
    for line in _read_text_limited(path, 12000).splitlines():
        match = re.match(r'^([A-Za-z0-9_.-]+)\s*:', line)
        if match and not match[1].startswith('.') and match[1] not in targets:
            targets.append(match[1])
            if len(targets) >= 25:
                break
    return {'targets': targets} if targets else None


def _extract_workflows(checkout):
    wf_dir = checkout / '.github' / 'workflows'
    if not wf_dir.is_dir():
        return None
    commands = []
    seen = set()
    files = sorted(list(wf_dir.glob('*.yml')) + list(wf_dir.glob('*.yaml')))[:4]
    for wf in files:
        for line in _read_text_limited(wf, 16000).splitlines():
            match = re.match(r'^\s*(?:-\s*)?run:\s*(.+)$', line)
            if not match:
                continue
            cmd = match[1].strip().strip('|>-').strip()
            if not cmd or cmd in seen:
                continue
            seen.add(cmd)
            commands.append(cmd[:120])
            if len(commands) >= 12:
                return commands
    return commands or None


def _collect_manifests(checkout):
    manifests = {}
    for sub in MANIFEST_SUBDIRS:
        base = checkout / sub if sub else checkout
        if not base.is_dir():
            continue
        prefix = (sub + '/') if sub else ''
        for filename, extractor in (
            ('package.json', _extract_package_json),
            ('go.mod', _extract_go_mod),
            ('pyproject.toml', _extract_pyproject),
            ('Package.swift', _extract_package_swift),
            ('Cargo.toml', _extract_cargo_toml),
            ('Makefile', _extract_makefile),
        ):
            target = base / filename
            if target.is_file():
                extracted = extractor(target)
                if extracted:
                    manifests[prefix + filename] = extracted
    ci_cmds = _extract_workflows(checkout)
    if ci_cmds:
        manifests['.github/workflows'] = ci_cmds
    return manifests


def _recent_commits(checkout):
    try:
        out = git(checkout, 'log', '-n', '5', '--oneline')
    except (FactoryError, OSError):
        return []
    return [line[:100] for line in out.splitlines() if line.strip()][:5]


def _trim_digest(digest):
    if len(json.dumps(digest, ensure_ascii=False)) <= MAX_DIGEST_CHARS:
        return digest
    if 'files' in digest and len(digest['files']) > 80:
        total = len(digest['files'])
        digest['files'] = digest['files'][:80]
        digest['files_truncated'] = total - 80
    if len(json.dumps(digest, ensure_ascii=False)) <= MAX_DIGEST_CHARS:
        return digest
    if 'directories' in digest and len(digest['directories']) > 20:
        digest['directories'] = dict(list(digest['directories'].items())[:20])
    if len(json.dumps(digest, ensure_ascii=False)) <= MAX_DIGEST_CHARS:
        return digest
    if 'test_files' in digest and len(digest['test_files']) > 15:
        digest['test_files'] = digest['test_files'][:15]
    if len(json.dumps(digest, ensure_ascii=False)) <= MAX_DIGEST_CHARS:
        return digest
    manifests = digest.get('manifests')
    if isinstance(manifests, dict) and len(manifests) > 4:
        digest['manifests'] = dict(list(manifests.items())[:4])
    return digest


def build_repo_digest(checkout):
    root = Path(checkout)
    tracked = _tracked_files(root)
    digest = _summarize_files(tracked)
    test_files = discover_test_files(tracked, limit=35)
    if test_files and 'files' not in digest:
        digest['test_files'] = test_files
    manifests = _collect_manifests(root)
    if manifests:
        digest['manifests'] = manifests
    runtimes = [tool for tool in RUNTIMES if shutil.which(tool)]
    if runtimes:
        digest['runtimes'] = runtimes
    commits = _recent_commits(root)
    if commits:
        digest['recent_commits'] = commits
    return _trim_digest(digest)


def compact_project_memory(memory):
    if not isinstance(memory, list):
        return []
    compacted = []
    for entry in memory:
        if not isinstance(entry, dict):
            continue
        item = {
            'id': entry.get('id', ''),
            'criterion': entry.get('criterion', ''),
            'steps': entry.get('steps') or [],
            'expected': entry.get('expected', ''),
            'test_files': entry.get('test_files') or [],
            'required': bool(entry.get('required', False)),
            'base_state': entry.get('base_state', ''),
        }
        if entry.get('base_observed') is not None:
            item['base_observed'] = entry.get('base_observed')
        detail = str(entry.get('base_detail') or '').strip()
        if detail:
            item['base_detail'] = detail[:240]
        command = entry.get('command')
        if isinstance(command, list) and command:
            total_len = sum(len(str(arg)) for arg in command)
            if total_len <= MAX_COMPACT_COMMAND_CHARS:
                item['command'] = command
            elif item['required'] and item['base_state'] == 'inconclusive':
                item['command'] = [
                    (arg[:MAX_INCONCLUSIVE_ARG_CHARS] + '...<truncated>')
                    if isinstance(arg, str) and len(arg) > MAX_INCONCLUSIVE_ARG_CHARS
                    else arg
                    for arg in command
                ]
            else:
                item['command_summary'] = f"{command[0]} ({total_len} chars, replayed automatically by controller)"
        compacted.append(item)
    return compacted
