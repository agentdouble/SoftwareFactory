import json
import re
import subprocess
import tempfile
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

from . import native_previews, preview_assets
from .design.browser import capture
from .github_evidence import api
from .process import git
from .time_budget import deadline_for
from .storage import FactoryError


VISUAL_SUFFIXES = set('.html .htm .css .scss .sass .less .vue .svelte .astro .jsx .tsx .hbs .twig .erb .qml'.split())
ASSET_SUFFIXES = set('.js .mjs .ts .png .jpg .jpeg .webp .avif .gif .svg .woff .woff2 .ttf .otf .json'.split())
UI_DIRS = set('web www frontend client ui components layouts pages public assets screens styles templates'.split())
NON_UI_DIRS = set('test tests __tests__ checks docs coverage e2e fixtures __snapshots__ .github node_modules scripts api server backend'.split())
RENDERER_VERSION = 2


class RenderError(FactoryError):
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


def fallback_policy(bare, sha):
    entries = ('index.html', 'web/index.html', 'frontend/index.html', 'public/index.html')
    paths = git(bare, 'ls-tree', '-r', '--name-only', sha, '--', *entries).splitlines()
    entry = next((entry for entry in entries if entry in paths), None)
    if entry is None:
        raise FactoryError('prévoir .sfactory/capture ou une vue web rendue avec sfactory design configure')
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
            web_policy = dict(policy, views=views or policy['views']) if policy else fallback_policy(bare, sha)
            pages.extend(capture(checkout, web_policy, folder, sha, deadline, lock.fileno(), screenshots_only=True))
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
