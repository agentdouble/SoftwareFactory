import json
import re
import subprocess
import tempfile
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

from . import preview_assets
from .design.browser import capture
from .github_evidence import api
from .process import git
from .time_budget import deadline_for
from .storage import FactoryError


VISUAL_SUFFIXES = set('.html .htm .css .scss .sass .less .vue .svelte .astro .jsx .tsx .hbs .twig .erb .qml .xib .storyboard'.split())
ASSET_SUFFIXES = set('.js .mjs .ts .png .jpg .jpeg .webp .avif .gif .svg .woff .woff2 .ttf .otf .json'.split())
UI_DIRS = set('web www frontend client ui components layouts pages public assets screens styles templates'.split())
NON_UI_DIRS = set('test tests __tests__ checks docs coverage e2e fixtures __snapshots__ .github node_modules scripts api server backend'.split())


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
        raise FactoryError('configurer les vues avec sfactory design configure pour capturer cette interface')
    root = str(PurePosixPath(entry).parent)
    return dict(mounts={'/': root}, views=[dict(id='accueil', path='/', ready='body', require_content=True)])


def publish(profile, url, slug, number, *, expected_head=None, paths=None):
    repo = profile['repo']
    route = f'repos/{slug}/pulls/{number}'
    info = api(repo, route)
    sha = revision(info, slug, expected_head)
    if paths is None:
        files = api(repo, route + '/files?per_page=100', pages=True)
        paths = [row[k] for batch in files for row in batch for k in ('filename', 'previous_filename') if k in row]
    policy = profile.get('design')
    views, changed = views_for(paths, policy)
    if not views and (policy or not changed):
        body = info.get('body') or ''
        updated = preview_assets.replace_section(body, '')
        if updated != body:
            api(repo, route, {'body': updated}, method='PATCH')
        return dict(state='skipped', sha=sha)
    with tempfile.TemporaryDirectory(prefix='sfactory-preview-') as tmp:
        folder = Path(tmp).resolve()
        bare, checkout = folder / 'objects.git', folder / 'checkout'
        git(folder, 'init', '--bare', bare)
        git(bare, 'fetch', '--no-tags', '--no-write-fetch-head', url, sha)
        policy = dict(policy, views=views) if views else fallback_policy(bare, sha)
        git(bare, 'worktree', 'add', '--detach', checkout, sha)
        with (folder / 'lock').open('a') as lock:
            pages = capture(checkout, policy, folder, sha, deadline_for(profile), lock.fileno(),
                            screenshots_only=True)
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
    if last.get('head') == head and last.get('base') == base and last.get('state') in ('published', 'skipped'):
        return
    try:
        policy = job['profile'].get('design')
        paths = git(bare, 'diff', '--no-renames', '--name-only', '-z', base + '...' + head).split('\0')
        views, changed = views_for(paths, policy)
        if not views and (policy or not changed) and not last:
            return
        remote, current_slug = get_origin(job['profile']['repo'])
        if not current_slug or current_slug.casefold() != slug.casefold():
            raise FactoryError('origin a changé depuis la publication de la PR')
        match = re.fullmatch('https://github.com/' + re.escape(slug) + r'/pull/(\d+)/?', link, re.I)
        if not match:
            raise FactoryError('PR étrangère au dépôt du projet')
        result = publish(job['profile'], remote, slug, int(match[1]), paths=paths, expected_head=head)
    except (FactoryError, OSError, ValueError, subprocess.SubprocessError) as exc:
        result = dict(state='error', detail=str(exc))
    entry = dict(result, url=link, head=head, base=base)
    if last != entry:
        store.record(job['id'], 'pr_screenshots', json.dumps(entry, ensure_ascii=False))


def outcomes(store, job_id):
    with store.connection() as db:
        return [json.loads(r[0]) for r in db.execute(
            "SELECT detail FROM events WHERE job=? AND kind='pr_screenshots' ORDER BY seq", (job_id,))]
