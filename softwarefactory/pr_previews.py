import json
import re
import subprocess
import tempfile
from fnmatch import fnmatchcase
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath

from . import native_previews, preview_assets
from .checks import sandbox_check
from .design.browser import capture
from .github_evidence import api
from .process import git
from .sandbox_env import (
    LOCKFILES,
    NODE_DIRS as AUTO_WEB_DIRS,
    cleanup_node_modules,
    local_node_modules,
    materialize_node_modules,
)
from .time_budget import deadline_for
from .storage import FactoryError


VISUAL_SUFFIXES = set('.html .htm .css .scss .sass .less .vue .svelte .astro .jsx .tsx .hbs .twig .erb .qml'.split())
ASSET_SUFFIXES = set('.js .mjs .ts .png .jpg .jpeg .webp .avif .gif .svg .woff .woff2 .ttf .otf .json'.split())
UI_DIRS = set('web www frontend client ui components layouts pages public assets screens styles templates'.split())
NON_UI_DIRS = set('test tests __tests__ checks docs coverage e2e fixtures __snapshots__ .github node_modules scripts api server backend'.split())
RENDERER_VERSION = 2


class RenderError(FactoryError):
    pass


class AutoWebUnavailable(FactoryError):
    pass


def frontend(path):
    file = PurePosixPath(path.lower())
    parts = set(file.parts[:-1])
    if parts & NON_UI_DIRS:
        return False
    if re.search(r'\.(test|spec|config|d)\.', file.name) or file.name in ('package.json', 'package-lock.json', 'tsconfig.json'):
        return False
    if file.suffix in VISUAL_SUFFIXES:
        return True
    if file.suffix in ASSET_SUFFIXES and parts & UI_DIRS:
        return True
    return (file.parent in (PurePosixPath('.'), PurePosixPath('src'))
            and file.stem in ('app', 'main', 'client') and file.suffix in ('.js', '.mjs', '.ts'))


def views_for(paths, policy):
    views = (policy or {}).get('views', [])
    changed = any(frontend(path) for path in paths)
    selected = []
    for view in views:
        patterns = view.get('paths')
        if not patterns and changed:
            selected.append(view)
        elif patterns and any(fnmatchcase(path, pattern) for path in paths for pattern in patterns):
            selected.append(view)
    return selected or (views if changed else []), changed


def revision(info, slug, head=None):
    if (info['base']['repo']['full_name'].casefold() != slug.casefold()
            or (head and info['head']['sha'] != head)):
        raise FactoryError('la PR a changé de dépôt ou de tête')
    if info['merged']:
        return info['merge_commit_sha']
    if info['state'] != 'open':
        raise FactoryError('la PR a été fermée sans fusion')
    return info['head']['sha']


AUTO_OUT_DIRS = ('dist', 'build', 'out', '.output/public')
_JS_SCRIPT_TYPES = frozenset({
    'module',
    'text/javascript',
    'application/javascript',
    'text/ecmascript',
    'application/ecmascript',
})
_UNBUILT_SCRIPT_SUFFIXES = ('.jsx', '.tsx', '.ts', '.mts', '.cts', '.vue', '.svelte')
_HTML_COMMENT_RE = re.compile(r'<!--.*?-->', re.DOTALL)


class _UnbuiltScriptDetector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.unbuilt = False

    def handle_starttag(self, tag, attrs):
        if self.unbuilt or tag != 'script':
            return
        attr_map = {}
        for key, value in attrs:
            if key not in attr_map:
                attr_map[key] = value
        script_type = (attr_map.get('type') or '').split(';', 1)[0].strip().lower()
        if script_type and script_type not in _JS_SCRIPT_TYPES:
            return
        src = (attr_map.get('src') or '').strip().lower()
        if not src or src.startswith(('http://', 'https://', '//', 'data:')):
            return
        clean_path = re.split(r'[?#]', src, maxsplit=1)[0]
        if clean_path.endswith(_UNBUILT_SCRIPT_SUFFIXES):
            self.unbuilt = True


def _is_unbuilt_html(html: str) -> bool:
    stripped = _HTML_COMMENT_RE.sub('', html)
    if '%PUBLIC_URL%' in stripped:
        return True
    parser = _UnbuiltScriptDetector()
    parser.feed(stripped)
    parser.close()
    return parser.unbuilt


def _unmounted_auto_output_error(app_root, checkout_root):
    nested_entries = []
    non_empty_dirs = []
    for out in AUTO_OUT_DIRS:
        raw_out = app_root / out
        if raw_out.is_symlink():
            continue
        if any((app_root / parent).is_symlink() for parent in PurePosixPath(out).parents if str(parent) != '.'):
            continue
        candidate = raw_out.resolve()
        if not candidate.is_relative_to(checkout_root) or not candidate.is_dir():
            continue
        try:
            children = [child for child in candidate.iterdir() if child.name != '.gitkeep']
        except OSError:
            continue
        if not children:
            continue
        non_empty_dirs.append(candidate.relative_to(checkout_root).as_posix())
        for child in children:
            if child.is_symlink() or not child.is_dir():
                continue
            if not child.resolve().is_relative_to(checkout_root):
                continue
            nested_index = child / 'index.html'
            if nested_index.is_symlink() or not nested_index.is_file():
                continue
            resolved_index = nested_index.resolve()
            if resolved_index.is_relative_to(checkout_root):
                nested_entries.append(resolved_index.relative_to(checkout_root).as_posix())
    if nested_entries:
        unique_entries = sorted(set(nested_entries))
        listed = ', '.join(unique_entries[:4])
        if len(unique_entries) > 4:
            listed += f' (+{len(unique_entries) - 4})'
        return (
            f'sorties HTML imbriquées sans index.html racine ({listed}) : '
            'prévoir .sfactory/capture ou configurer les vues avec sf design configure'
        )
    if non_empty_dirs:
        listed = ', '.join(dict.fromkeys(non_empty_dirs))
        return (
            f'dossier de build sans index.html racine ({listed}) : '
            'prévoir .sfactory/capture ou configurer les vues avec sf design configure'
        )
    return None


def _web_commands(manager, install_dir, app_dir):
    if manager == 'npm':
        install_prefix = ['--prefix', install_dir] if install_dir else []
        build_prefix = ['--prefix', app_dir] if app_dir else []
        return ['npm', *install_prefix, 'ci', '--offline'], ['npm', *build_prefix, 'run', 'build']
    if manager == 'pnpm':
        install_prefix = ['--dir', install_dir] if install_dir else []
        build_prefix = ['--dir', app_dir] if app_dir else []
        return ['pnpm', *install_prefix, 'install', '--frozen-lockfile', '--offline'], ['pnpm', *build_prefix, 'run', 'build']
    if manager == 'yarn':
        install_prefix = ['--cwd', install_dir] if install_dir else []
        build_prefix = ['--cwd', app_dir] if app_dir else []
        return ['yarn', *install_prefix, 'install', '--frozen-lockfile', '--offline'], ['yarn', *build_prefix, 'build']
    install_prefix = ['--cwd', install_dir] if install_dir else []
    build_prefix = ['--cwd', app_dir] if app_dir else []
    return ['bun', *install_prefix, 'install', '--frozen-lockfile', '--offline'], ['bun', *build_prefix, 'run', 'build']


def detect_web_build(checkout):
    root = checkout.resolve()
    for rel in AUTO_WEB_DIRS:
        app_path = (root / rel).resolve() if rel else root
        pkg = app_path / 'package.json'
        if not app_path.is_relative_to(root) or pkg.is_symlink() or not pkg.is_file():
            continue
        try:
            data = json.loads(pkg.read_text())
        except (OSError, ValueError, TypeError):
            continue
        scripts = data.get('scripts') if isinstance(data, dict) else None
        if not isinstance(scripts, dict) or not isinstance(scripts.get('build'), str) or not scripts['build'].strip():
            continue
        lock_name = manager = install_dir = None
        for candidate_dir in (rel, '') if rel else ('',):
            base_dir = (root / candidate_dir).resolve() if candidate_dir else root
            for filename, tool in LOCKFILES:
                candidate = base_dir / filename
                if candidate.is_file() and not candidate.is_symlink():
                    lock_name, manager, install_dir = filename, tool, candidate_dir
                    break
            if manager:
                break
        if not manager:
            continue
        install_cmd, build_cmd = _web_commands(manager, install_dir, rel)
        return dict(app_dir=rel, install_dir=install_dir, lockfile=lock_name,
                    install=install_cmd, build=build_cmd)
    return None


def _local_node_modules(profile, checkout, install_dir, lockfile):
    return local_node_modules(profile.get('repo'), checkout, install_dir, lockfile)


def auto_web_policy(profile, bare, checkout, folder, sha, deadline, lock_fd):
    spec = detect_web_build(checkout)
    if spec is None:
        return fallback_policy(bare, sha)
    linked_modules = None
    try:
        try:
            sandbox_check(checkout, spec['install'], folder / 'auto-install.log', deadline, lock_fd)
        except FactoryError:
            source_modules = _local_node_modules(profile, checkout, spec['install_dir'], spec['lockfile'])
            if source_modules is None:
                raise
            dest = (checkout / spec['install_dir'] / 'node_modules') if spec['install_dir'] else (checkout / 'node_modules')
            materialize_node_modules(source_modules, dest)
            linked_modules = dest
        sandbox_check(checkout, spec['build'], folder / 'auto-build.log', deadline, lock_fd)
        if git(checkout, 'rev-parse', 'HEAD') != sha or git(checkout, 'diff', 'HEAD', '--name-only'):
            raise FactoryError('le build frontend automatique a modifié la version suivie du candidat')
    finally:
        if linked_modules:
            cleanup_node_modules(linked_modules)
    checkout_root = checkout.resolve()
    app_root = (checkout / spec['app_dir']).resolve() if spec['app_dir'] else checkout_root
    for out in AUTO_OUT_DIRS:
        candidate = (app_root / out).resolve()
        if candidate.is_relative_to(checkout_root) and (candidate / 'index.html').is_file():
            mount = str(PurePosixPath(spec['app_dir']) / out) if spec['app_dir'] else out
            return dict(mounts={'/': mount}, views=[dict(id='accueil', path='/', ready='body', require_content=True)],
                        spa=True)
    reason = _unmounted_auto_output_error(app_root, checkout_root)
    if reason:
        raise AutoWebUnavailable(reason)
    return fallback_policy(bare, sha)


def fallback_policy(bare, sha):
    entries = ('index.html', 'web/index.html', 'frontend/index.html', 'public/index.html')
    paths = git(bare, 'ls-tree', '-r', '--name-only', sha, '--', *entries).splitlines()
    entry = next((entry for entry in entries if entry in paths), None)
    if entry is None:
        raise AutoWebUnavailable('prévoir .sfactory/capture ou une vue web rendue avec sf design configure')
    try:
        content = git(bare, 'show', f'{sha}:{entry}')
    except FactoryError:
        content = ''
    if content and _is_unbuilt_html(content):
        raise AutoWebUnavailable(
            f'entrée HTML source non compilée ({entry}) : '
            'prévoir .sfactory/capture ou configurer le build avec sf design configure'
        )
    root = str(PurePosixPath(entry).parent)
    return dict(mounts={'/': root}, views=[dict(id='accueil', path='/', ready='body', require_content=True)])


def skipped(repo, route, slug, info, sha):
    if preview_assets.START in (info.get('body') or '') or preview_assets.END in (info.get('body') or ''):
        latest = api(repo, route)
        if revision(latest, slug, info['head']['sha']) != sha:
            raise FactoryError('la PR a changé pendant la capture')
        body = latest.get('body') or ''
        updated = preview_assets.replace_section(body, '')
        if updated != body:
            api(repo, route, {'body': updated}, method='PATCH')
    return dict(state='skipped', sha=sha)


def render(profile, paths, bare, checkout, folder, sha, native, views, web_changed):
    hook = git(checkout, '--literal-pathspecs', 'ls-files', '--', native_previews.HOOK)
    deadline = deadline_for(profile)
    pages = []
    with (folder / 'lock').open('a') as lock:
        if native or hook:
            pages = native_previews.capture(profile, paths, checkout, folder, deadline, lock.fileno(),
                                            project_hook=bool(hook))
        if not hook and (views or web_changed or not native):
            policy = profile.get('design')
            web_policy = (dict(policy, views=views or policy['views']) if policy
                          else auto_web_policy(profile, bare, checkout, folder, sha, deadline, lock.fileno()))
            pages.extend(capture(checkout, web_policy, folder, sha, deadline, lock.fileno(),
                                 screenshots_only=True, repo=profile.get('repo')))
    return pages


def publish(profile, url, slug, number, *, expected_head=None, paths=None, visual=False):
    repo = profile['repo']
    route = f'repos/{slug}/pulls/{number}'
    info = api(repo, route)
    sha = revision(info, slug, expected_head)
    if paths is None:
        files = api(repo, route + '/files?per_page=100', pages=True)
        paths = [row[k] for batch in files for row in batch for k in ('filename', 'previous_filename') if k in row]
    policy = profile.get('design')
    views, changed = views_for(paths, policy)
    if not (views or changed or visual or native_previews.appkit_files(paths) or native_previews.HOOK in paths):
        return skipped(repo, route, slug, info, sha)
    with tempfile.TemporaryDirectory(prefix='sfactory-preview-') as tmp:
        folder = Path(tmp).resolve()
        bare, checkout = folder / 'objects.git', folder / 'checkout'
        git(folder, 'init', '--bare', bare)
        git(bare, 'fetch', '--no-tags', '--no-write-fetch-head', url, sha)
        base = info['base'].get('sha')
        native = native_previews.appkit_change(bare, (sha,), paths)
        if not native and base and native_previews.appkit_files(paths):
            git(bare, 'fetch', '--no-tags', '--no-write-fetch-head', url, base)
            native = native_previews.appkit_change(bare, (base,), paths)
        if not (views or changed or visual or native or native_previews.HOOK in paths):
            return skipped(repo, route, slug, info, sha)
        git(bare, 'worktree', 'add', '--detach', checkout, sha)
        try:
            pages = render(profile, paths, bare, checkout, folder, sha, native, views, changed)
        except (FactoryError, OSError, ValueError, subprocess.SubprocessError) as exc:
            raise RenderError(str(exc)) from exc
        if git(checkout, 'rev-parse', 'HEAD') != sha or git(checkout, 'diff', '--name-only', 'HEAD'):
            raise RenderError('le parcours de capture a modifié le code de la PR')
        assets = preview_assets.publish(bare, url, number, pages)
        latest = api(repo, route)
        if revision(latest, slug, info['head']['sha']) != sha:
            raise FactoryError('la PR a changé pendant la capture')
        body = latest.get('body') or ''
        updated = preview_assets.description(body, pages, assets, sha, latest['merged'])
        if body != updated:
            api(repo, route, {'body': updated}, method='PATCH')
        return dict(state='published', sha=sha, assets=assets, images=len(pages))


def automatic(store, job, bare, get_origin, slug, link, base, head):
    last = next((e for e in reversed(outcomes(store, job['id'])) if e['url'] == link), {})
    if (last.get('head') == head and last.get('base') == base and last.get('state') == 'published'
            and last.get('renderer_version') == RENDERER_VERSION):
        return
    number = None
    try:
        policy = job['profile'].get('design')
        paths = list(filter(None, git(bare, 'diff', '--no-renames', '--name-only', '-z', base + '...' + head).split('\0')))
        views, changed = views_for(paths, policy)
        visual = any(t.get('visual') and set(paths).intersection(t['files']) for t in (job.get('plan') or {}).get('tasks', []))
        applies = (views or changed or visual or native_previews.HOOK in paths
                   or native_previews.appkit_change(bare, (head, base), paths))
        if not applies and (not last or last.get('state') == 'skipped'):
            return
        remote, current_slug = get_origin(job['profile']['repo'])
        if not current_slug or current_slug.casefold() != slug.casefold():
            raise FactoryError('origin a changé depuis la publication de la PR')
        match = re.fullmatch('https://github.com/' + re.escape(slug) + r'/pull/(\d+)/?', link, re.I)
        if not match:
            raise FactoryError('PR étrangère au dépôt du projet')
        number = int(match[1])
        result = publish(job['profile'], remote, slug, number, paths=paths, expected_head=head, visual=visual)
    except (FactoryError, OSError, ValueError, subprocess.SubprocessError) as exc:
        result = dict(state='error', detail=str(exc), render_failed=isinstance(exc, RenderError))
        if number is not None:
            route = f'repos/{slug}/pulls/{number}'
            try:
                current = api(job['profile']['repo'], route)
                if current['state'] == 'open' and revision(current, slug, head) == head:
                    section = (preview_assets.START + '\n### Aperçu de l’interface\n\n'
                               + f'Capture en attente pour `{head}`. Le parcours de capture doit réussir.\n'
                               + preview_assets.END)
                    body = current.get('body') or ''
                    amended = preview_assets.replace_section(body, section)
                    if amended != body:
                        api(job['profile']['repo'], route, {'body': amended}, method='PATCH')
            except (FactoryError, OSError, ValueError, subprocess.SubprocessError) as notice_error:
                result['notice_error'] = str(notice_error)
    entry = dict(result, url=link, head=head, base=base, renderer_version=RENDERER_VERSION)
    if last != entry:
        store.record(job['id'], 'pr_screenshots', json.dumps(entry, ensure_ascii=False))


def outcomes(store, job_id):
    with store.connection() as db:
        return [json.loads(r[0]) for r in db.execute(
            "SELECT detail FROM events WHERE job=? AND kind='pr_screenshots' ORDER BY seq", (job_id,))]
