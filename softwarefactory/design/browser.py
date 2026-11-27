import json
import re
import sys
import mimetypes
import platform
import time
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from PIL import Image, ImageChops
from playwright.sync_api import Error as BrowserError, sync_playwright

from ..checks import sandbox_check
from ..process import execute, git
from ..storage import FactoryError
from .policy import HEIGHT, WIDTHS


ORIGIN = 'http://sfactory.test'
TEXT_SCRIPT = Path(__file__).with_name('text.js').read_text()


def serve(route, checkout, policy):
    checkout = checkout.resolve()
    url = urlsplit(route.request.url)
    if url.netloc != 'sfactory.test' or url.scheme != 'http' or route.request.method != 'GET':
        return route.abort()
    path = unquote(url.path)
    if path in policy.get('fixtures', {}):
        return route.fulfill(json=policy['fixtures'][path])
    for prefix, directory in sorted(policy['mounts'].items(), key=lambda pair: -len(pair[0])):
        if not path.startswith(prefix):
            continue
        root = (checkout / directory).resolve()
        target = root / path[len(prefix):]
        if target.is_dir():
            target = target / 'index.html'
        target = target.resolve()
        if not root.is_relative_to(checkout) or not target.is_relative_to(root) or '.git' in target.parts:
            return route.abort()
        if target.is_file():
            return route.fulfill(path=target, content_type=mimetypes.guess_type(target)[0] or 'application/octet-stream')
        if policy.get('spa') and '.' not in PurePosixPath(path).name:
            fallback = (root / 'index.html').resolve()
            if fallback.is_relative_to(root) and fallback.is_file():
                return route.fulfill(path=fallback, content_type='text/html')
    return route.fulfill(status=404, body='Not found')


def compare(actual, reference, output):
    with Image.open(actual) as left, Image.open(reference) as right:
        if left.size != right.size:
            return dict(changed=True, size=[left.size, right.size])
        delta = ImageChops.difference(left.convert('RGB'), right.convert('RGB'))
        if not delta.getbbox():
            return dict(changed=False)
        delta.save(output)
        return dict(changed=True, diff=str(output), bounds=delta.getbbox())


def family_name(actual, declared):
    if actual.casefold().startswith(declared.casefold() + ' '):
        style = actual[len(declared):].strip()
        if re.fullmatch(r'(?:(?:extra|semi|demi|ultra)?[ -]?(?:light|bold)|thin|regular|medium|black|heavy|book)'
                        r'(?:[ -]?(?:italic|oblique))?|italic|oblique', style, flags=re.IGNORECASE):
            return declared
    return actual


def rendered(page, view):
    rows = page.evaluate(TEXT_SCRIPT, view.get('forbidden', []))
    client = page.context.new_cdp_session(page)
    try:
        client.send('DOM.enable')
        client.send('CSS.enable')
        root = client.send('DOM.getDocument')['root']['nodeId']
        for row in rows:
            node = client.send('DOM.querySelector', dict(nodeId=root, selector=row['selector']))['nodeId']
            fonts = client.send('CSS.getPlatformFontsForNode', dict(nodeId=node))['fonts']
            row['faces'] = sorted({font['familyName'] for font in fonts if font['glyphCount']})
            row['fonts'] = sorted({family_name(face, row['declared']) for face in row['faces']})
    finally:
        client.detach()
    if not rows or not any(row['fonts'] for row in rows):
        raise FactoryError('aucun texte avec une police effectivement rendue sur la vue ' + view['id'])
    return rows


def capture(checkout, policy, folder, sha, deadline, lock_fd, *, screenshots_only=False):
    for index, command in enumerate(policy.get('build', [])):
        sandbox_check(checkout, command, folder / f'build-{index}.log', deadline, lock_fd)
    if git(checkout, 'rev-parse', 'HEAD') != sha or git(checkout, 'diff', 'HEAD', '--name-only'):
        raise FactoryError('le build design a modifié la version suivie du candidat')
    request = folder / 'render.json'
    result = folder / 'pages.json'
    request.write_text(json.dumps(dict(policy=policy, checkout=str(checkout), sha=sha, deadline=deadline,
                                       screenshots_only=screenshots_only)))
    execute([sys.executable, '-I', '-W', 'ignore::RuntimeWarning:runpy', '-m', 'softwarefactory.design.browser',
             str(request)], folder, folder / 'browser.log', deadline, lock_fd)
    pages = json.loads(result.read_text())
    result.unlink()
    request.unlink()
    return pages


def render_pages(checkout, policy, folder, sha, deadline, *, screenshots_only=False):
    pages = []
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except BrowserError:
            browser = playwright.chromium.launch(channel='chrome')
        for view in policy['views']:
            for width in WIDTHS:
                remaining = 20000 if deadline is None else int(1000 * (deadline - time.monotonic()))
                if remaining <= 0:
                    raise FactoryError('budget de capture design épuisé')
                context = browser.new_context(viewport=dict(width=width, height=HEIGHT), device_scale_factor=1,
                                              reduced_motion='reduce', service_workers='block', locale='fr-FR')
                try:
                    context.route('**/*', lambda route: serve(route, checkout, policy))
                    context.route_web_socket('**/*', lambda ws: ws.close())
                    page = context.new_page()
                    page.set_default_timeout(min(remaining, 20000))
                    response = page.goto(ORIGIN + view['path'])
                    if not response or not response.ok:
                        raise FactoryError('vue design indisponible: ' + view['path'])
                    static_preview = screenshots_only and view.get('require_content')
                    state = 'attached' if static_preview else 'visible'
                    page.locator(view['ready']).first.wait_for(state=state)
                    page.wait_for_function("document.fonts.status === 'loaded'")
                    page.evaluate('new Promise(ok => requestAnimationFrame(() => requestAnimationFrame(ok)))')
                    if static_preview and not page.evaluate("""() => document.body.innerText.trim() ||
                        [...document.querySelectorAll('img, svg, canvas, video, input, button, select, textarea')]
                            .some(element => element.getBoundingClientRect().width && element.getBoundingClientRect().height)"""):
                        raise FactoryError('vue vide, configurer le build et la vue avec sf design configure')
                    name = f"{view['id']}-{width}"
                    shot = folder / (name + '.png')
                    page.screenshot(path=shot, full_page=True, animations='disabled', caret='hide')
                    if screenshots_only:
                        pages.append(dict(view=view['id'], width=width, image=str(shot), sha=sha))
                        continue
                    rows = rendered(page, view)
                    data = dict(view=view['id'], width=width, image=str(shot), texts=rows, browser=browser.version,
                                platform=platform.system(), sha=sha)
                    baseline = (view.get('baseline') or {}).get(str(width))
                    if baseline:
                        data['comparison'] = compare(shot, baseline['image'], folder / (name + '-diff.png'))
                        data['reference'] = baseline['image']
                    data['fonts'] = sorted({font for row in rows for font in row['fonts']})
                    pages.append(data)
                finally:
                    context.close()
        browser.close()
    return pages


if __name__ == '__main__':
    request = Path(sys.argv[1])
    data = json.loads(request.read_text())
    pages = render_pages(Path(data['checkout']), data['policy'], request.parent, data['sha'], data['deadline'],
                         screenshots_only=data['screenshots_only'])
    request.with_name('pages.json').write_text(json.dumps(pages, ensure_ascii=False))
