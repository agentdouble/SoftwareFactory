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
DESTRUCTIVE_RE = re.compile(
    r'\b(delete|remove|destroy|reset|logout|sign ?out|supprimer|effacer|déconnexion|deconnexion|vider)\b',
    re.IGNORECASE,
)
RUNTIME_HEALTH_SCRIPT = """() => {
  const viewportWidth = window.innerWidth;
  const scrollWidth = Math.round(document.documentElement.scrollWidth);
  const overflowPx = Math.max(0, Math.round(scrollWidth - viewportWidth));
  const overflowing = [];
  if (overflowPx > 1 && document.body) {
    for (const el of document.body.querySelectorAll('*')) {
      if (!(el instanceof HTMLElement) || !el.checkVisibility({opacityProperty: true, visibilityProperty: true})) continue;
      const rect = el.getBoundingClientRect();
      if (rect.right > viewportWidth + 1.5 && rect.width > 0 && rect.height > 0) {
        overflowing.push({
          tag: el.localName,
          id: el.id || '',
          cls: typeof el.className === 'string' ? el.className.slice(0, 60) : '',
          right: Math.round(rect.right),
          width: Math.round(rect.width),
        });
        if (overflowing.length >= 5) break;
      }
    }
  }
  const brokenImages = [];
  for (const img of document.querySelectorAll('img')) {
    if (!img.checkVisibility({opacityProperty: true, visibilityProperty: true})) continue;
    if (!img.complete || img.naturalWidth === 0) {
      brokenImages.push({src: img.getAttribute('src') || '', alt: img.getAttribute('alt') || ''});
    }
  }
  const hasContent = Boolean(
    (document.body && document.body.innerText.trim()) ||
    [...document.querySelectorAll('img, svg, canvas, video, input, button, select, textarea')]
      .some(el => el.getBoundingClientRect().width && el.getBoundingClientRect().height)
  );
  return {viewportWidth, scrollWidth, overflowPx, overflowing, brokenImages, hasContent};
}"""
SETTLE_IMAGES_SCRIPT = """async () => {
  const pending = [];
  let loadingCount = 0;
  for (const img of document.querySelectorAll('img')) {
    if (!img.checkVisibility({opacityProperty: false, visibilityProperty: true})) continue;
    const picture = img.closest('picture');
    const hasPictureSource = Boolean(
      picture &&
      [...picture.querySelectorAll('source[srcset]')].some(s => (s.getAttribute('srcset') || '').trim())
    );
    const hasSource = Boolean(
      (img.getAttribute('src') || '').trim() ||
      (img.getAttribute('srcset') || '').trim() ||
      img.currentSrc ||
      hasPictureSource
    );
    if (!hasSource) continue;
    if (!img.complete) {
      loadingCount += 1;
      pending.push(new Promise(resolve => {
        let settled = false;
        const cleanup = () => {
          img.removeEventListener('load', onLoad);
          img.removeEventListener('error', finish);
        };
        const finish = () => {
          if (settled) return;
          settled = true;
          cleanup();
          resolve();
        };
        const onLoad = () => {
          if (settled) return;
          cleanup();
          if (img.naturalWidth > 0 && typeof img.decode === 'function') {
            img.decode().catch(() => {}).finally(finish);
          } else {
            finish();
          }
        };
        img.addEventListener('load', onLoad, {once: true});
        img.addEventListener('error', finish, {once: true});
        if (img.loading === 'lazy' || (img.getAttribute('loading') || '').toLowerCase() === 'lazy') {
          img.loading = 'eager';
        }
        if (img.complete) {
          onLoad();
        }
      }));
    } else if (img.naturalWidth > 0 && typeof img.decode === 'function') {
      pending.push(img.decode().catch(() => {}));
    }
  }
  if (!pending.length) return {pending: 0, timedOut: false};
  let timedOut = false;
  let timer = null;
  try {
    await Promise.race([
      Promise.all(pending),
      new Promise(resolve => {
        timer = setTimeout(() => {
          timedOut = true;
          resolve();
        }, 5000);
      }),
    ]);
  } finally {
    if (timer !== null) clearTimeout(timer);
  }
  return {pending: loadingCount, timedOut};
}"""
HAS_UNSETTLED_IMAGES_SCRIPT = """() => {
  for (const img of document.querySelectorAll('img')) {
    if (!img.checkVisibility({opacityProperty: false, visibilityProperty: true})) continue;
    const picture = img.closest('picture');
    const hasPictureSource = Boolean(
      picture &&
      [...picture.querySelectorAll('source[srcset]')].some(s => (s.getAttribute('srcset') || '').trim())
    );
    const hasSource = Boolean(
      (img.getAttribute('src') || '').trim() ||
      (img.getAttribute('srcset') || '').trim() ||
      img.currentSrc ||
      hasPictureSource
    );
    if (!hasSource) continue;
    if (!img.complete) return true;
  }
  return false;
}"""
MAX_SETTLE_IMAGE_PASSES = 3
EXPLORE_TARGETS_SCRIPT = """() => {
  const links = [];
  const seenHref = new Set();
  for (const a of document.querySelectorAll('a[href]')) {
    if (!a.checkVisibility({opacityProperty: true, visibilityProperty: true})) continue;
    const href = a.getAttribute('href') || '';
    if (!href || href.startsWith('mailto:') || href.startsWith('tel:') || href.startsWith('javascript:')) continue;
    try {
      const resolved = new URL(href, location.href);
      if (resolved.origin !== location.origin) continue;
      const target = resolved.pathname + resolved.search + resolved.hash;
      const current = location.pathname + location.search + location.hash;
      if (target === current || seenHref.has(target)) continue;
      seenHref.add(target);
      links.push({href: target, text: (a.innerText || a.getAttribute('aria-label') || '').trim().slice(0, 80)});
    } catch {}
    if (links.length >= 6) break;
  }
  const controls = [];
  for (const btn of document.querySelectorAll('button, [role="tab"], [role="button"]')) {
    if (!btn.checkVisibility({opacityProperty: true, visibilityProperty: true})) continue;
    if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') continue;
    const text = (btn.innerText || btn.getAttribute('aria-label') || '').trim().slice(0, 80);
    let selector = '';
    if (btn.id) {
      selector = '#' + CSS.escape(btn.id);
    } else {
      const idx = [...document.querySelectorAll('button, [role="tab"], [role="button"]')].indexOf(btn);
      if (idx >= 0) selector = `(button, [role="tab"], [role="button"]) >> nth=${idx}`;
    }
    controls.push({text, type: btn.getAttribute('type') || '', id: btn.id || '', index: controls.length});
    if (controls.length >= 6) break;
  }
  return {links, controls};
}"""


def _fixture_for(fixtures, method, path):
    method_key = f'{method.upper()} {path}'
    if method_key in fixtures:
        return True, fixtures[method_key]
    if method.upper() == 'GET' and path in fixtures:
        return True, fixtures[path]
    return False, None


def serve(route, checkout, policy, *, aborted_external=None):
    checkout = checkout.resolve()
    url = urlsplit(route.request.url)
    if url.netloc != 'sfactory.test' or url.scheme != 'http':
        if isinstance(aborted_external, set):
            aborted_external.add(route.request.url)
        return route.abort()
    path = unquote(url.path)
    method = route.request.method.upper()
    matched, payload = _fixture_for(policy.get('fixtures', {}), method, path)
    if matched:
        if isinstance(payload, dict) and set(payload) <= {'status', 'body', 'json', 'headers'} and 'status' in payload:
            status = int(payload['status'])
            headers = payload.get('headers') or {}
            if 'json' in payload:
                return route.fulfill(status=status, json=payload['json'], headers=headers)
            return route.fulfill(status=status, body=str(payload.get('body', '')), headers=headers)
        return route.fulfill(json=payload)
    if method != 'GET':
        return route.abort()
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
            ctype = mimetypes.guess_type(target)[0] or 'application/octet-stream'
            if ctype.startswith('text/') or ctype in ('application/javascript', 'application/json'):
                ctype += '; charset=utf-8'
            return route.fulfill(path=target, content_type=ctype)
        if policy.get('spa') and '.' not in PurePosixPath(path).name:
            fallback = (root / 'index.html').resolve()
            if fallback.is_relative_to(root) and fallback.is_file():
                return route.fulfill(path=fallback, content_type='text/html; charset=utf-8')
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


def _settle(page):
    page.wait_for_function("document.fonts.status === 'loaded'")
    page.evaluate('new Promise(ok => requestAnimationFrame(ok))')
    for pass_index in range(MAX_SETTLE_IMAGE_PASSES):
        settled = page.evaluate(SETTLE_IMAGES_SCRIPT)
        page.evaluate('new Promise(ok => requestAnimationFrame(() => requestAnimationFrame(ok)))')
        if settled.get('timedOut') or pass_index == MAX_SETTLE_IMAGE_PASSES - 1:
            break
        if not settled.get('pending') and not page.evaluate(HAS_UNSETTLED_IMAGES_SCRIPT):
            break


def _run_actions(page, actions):
    action_errors = []
    for index, action in enumerate(actions or (), 1):
        try:
            if 'click' in action:
                page.locator(action['click']).first.click()
            elif 'fill' in action:
                selector, value = action['fill']
                page.locator(selector).first.fill(str(value))
            elif 'press' in action:
                selector, key = action['press']
                page.locator(selector).first.press(str(key))
            elif action.get('reload'):
                response = page.reload()
                if not response or not response.ok:
                    action_errors.append(f'action {index} · reload a échoué')
            elif 'wait' in action:
                page.locator(action['wait']).first.wait_for(state='visible')
            elif 'assert_text' in action:
                selector, expected = action['assert_text']
                actual = page.locator(selector).first.inner_text()
                if str(expected) not in actual:
                    action_errors.append(f'action {index} · texte attendu {expected!r} absent dans {selector}')
            elif 'assert_url' in action:
                expected = str(action['assert_url'])
                if expected not in page.url:
                    action_errors.append(f'action {index} · URL attendue contenant {expected!r}, obtenue {page.url!r}')
            _settle(page)
        except BrowserError as exc:
            action_errors.append(f'action {index} · {str(exc).splitlines()[0][:240]}')
            break
    return action_errors


def _explore_page(page, base_path):
    discovered = page.evaluate(EXPLORE_TARGETS_SCRIPT)
    explored = []
    for link in discovered.get('links', [])[:4]:
        if DESTRUCTIVE_RE.search(link.get('text', '') + ' ' + link.get('href', '')):
            continue
        target = link['href']
        try:
            resp = page.goto(ORIGIN + target)
            _settle(page)
            health = page.evaluate(RUNTIME_HEALTH_SCRIPT)
            explored.append(dict(kind='link', target=target, status=resp.status if resp else 0, health=health))
        except BrowserError as exc:
            explored.append(dict(kind='link', target=target, error=str(exc).splitlines()[0][:240]))
    if explored:
        try:
            page.goto(ORIGIN + base_path)
            _settle(page)
        except BrowserError:
            return explored
    buttons = page.locator('button, [role="tab"], [role="button"]')
    for item in discovered.get('controls', [])[:4]:
        if item.get('type') == 'submit' or DESTRUCTIVE_RE.search(item.get('text', '')):
            continue
        try:
            control = buttons.nth(item['index'])
            if control.is_visible() and control.is_enabled():
                control.click(timeout=3000)
                _settle(page)
                health = page.evaluate(RUNTIME_HEALTH_SCRIPT)
                explored.append(dict(kind='click', target=item.get('text') or f"control#{item['index']}", health=health))
        except BrowserError as exc:
            explored.append(dict(kind='click', target=item.get('text') or f"control#{item['index']}",
                                 error=str(exc).splitlines()[0][:240]))
    return explored


def capture(checkout, policy, folder, sha, deadline, lock_fd, *, screenshots_only=False,
            runtime_only=False, explore=False, repo=None):
    for index, command in enumerate(policy.get('build', [])):
        sandbox_check(checkout, command, folder / f'build-{index}.log', deadline, lock_fd, repo=repo)
    if git(checkout, 'rev-parse', 'HEAD') != sha or git(checkout, 'diff', 'HEAD', '--name-only'):
        raise FactoryError('le build design a modifié la version suivie du candidat')
    request = folder / 'render.json'
    result = folder / 'pages.json'
    request.write_text(json.dumps(dict(policy=policy, checkout=str(checkout), sha=sha, deadline=deadline,
                                       screenshots_only=screenshots_only, runtime_only=runtime_only,
                                       explore=explore)))
    package_root = str(Path(__file__).resolve().parents[2])
    bootstrap = (
        'import runpy, sys; '
        'sys.path.insert(0, sys.argv.pop(1)); '
        'runpy.run_module("softwarefactory.design.browser", run_name="__main__", alter_sys=True)'
    )
    execute([sys.executable, '-B', '-I', '-W', 'ignore::RuntimeWarning:runpy', '-c', bootstrap,
             package_root, str(request)], folder, folder / 'browser.log', deadline, lock_fd)
    pages = json.loads(result.read_text())
    result.unlink()
    request.unlink()
    return pages


def _render_view_width(browser, checkout, policy, folder, sha, deadline, view, width, *,
                       screenshots_only=False, runtime_only=False, explore=False):
    remaining = 20000 if deadline is None else int(1000 * (deadline - time.monotonic()))
    if remaining <= 0:
        raise FactoryError('budget de capture design épuisé')
    context = browser.new_context(viewport=dict(width=width, height=HEIGHT), device_scale_factor=1,
                                  reduced_motion='reduce', service_workers='block', locale='fr-FR')
    try:
        aborted_external = set()
        page_errors = []
        console_errors = []
        http_errors = []
        request_failures = []

        def on_route(route):
            serve(route, checkout, policy, aborted_external=aborted_external)

        def on_page_error(exc):
            page_errors.append(str(exc)[:400])

        def on_console(msg):
            if msg.type != 'error':
                return
            location = (msg.location or {}).get('url', '')
            if location and not location.startswith(ORIGIN) and location in aborted_external:
                return
            text = msg.text[:400]
            if 'ERR_FAILED' in text and aborted_external and not location.startswith(ORIGIN):
                return
            console_errors.append(text)

        def on_response(resp):
            if resp.url.startswith(ORIGIN) and resp.status >= 400:
                http_errors.append(dict(url=resp.url[len(ORIGIN):], status=resp.status,
                                        method=resp.request.method))

        def on_request_failed(req):
            if req.url.startswith(ORIGIN):
                request_failures.append(dict(url=req.url[len(ORIGIN):], method=req.method,
                                             error=str(req.failure or 'failed')[:200]))

        context.route('**/*', on_route)
        context.route_web_socket('**/*', lambda ws: ws.close())
        page = context.new_page()
        page.on('pageerror', on_page_error)
        page.on('console', on_console)
        page.on('response', on_response)
        page.on('requestfailed', on_request_failed)
        page.set_default_timeout(min(remaining, 20000))
        response = page.goto(ORIGIN + view['path'])
        if not response or not response.ok:
            raise FactoryError('vue design indisponible: ' + view['path'])
        static_preview = (screenshots_only or runtime_only) and view.get('require_content')
        state = 'attached' if static_preview else 'visible'
        page.locator(view['ready']).first.wait_for(state=state)
        _settle(page)
        action_errors = _run_actions(page, view.get('actions'))
        dom_health = page.evaluate(RUNTIME_HEALTH_SCRIPT)
        if screenshots_only and view.get('require_content') and not dom_health['hasContent']:
            raise FactoryError('vue vide, configurer le build et la vue avec sf design configure')
        name = f"{view['id']}-{width}"
        shot = folder / (name + '.png')
        page.screenshot(path=shot, full_page=True, animations='disabled', caret='hide')
        explored = _explore_page(page, view['path']) if explore else []
        runtime = dict(
            page_errors=page_errors,
            console_errors=console_errors,
            http_errors=http_errors,
            request_failures=request_failures,
            action_errors=action_errors,
            broken_images=dom_health['brokenImages'],
            overflow_px=dom_health['overflowPx'],
            overflowing=dom_health['overflowing'],
            has_content=dom_health['hasContent'],
            explored=explored,
        )
        if screenshots_only or runtime_only:
            return dict(view=view['id'], width=width, image=str(shot), sha=sha, runtime=runtime)
        rows = rendered(page, view)
        data = dict(view=view['id'], width=width, image=str(shot), texts=rows, browser=browser.version,
                    platform=platform.system(), sha=sha, runtime=runtime)
        baseline = (view.get('baseline') or {}).get(str(width))
        if baseline:
            data['comparison'] = compare(shot, baseline['image'], folder / (name + '-diff.png'))
            data['reference'] = baseline['image']
        data['fonts'] = sorted({font for row in rows for font in row['fonts']})
        return data
    finally:
        context.close()


def render_pages(checkout, policy, folder, sha, deadline, *, screenshots_only=False,
                 runtime_only=False, explore=False):
    pages = []
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch()
        except BrowserError:
            browser = playwright.chromium.launch(channel='chrome')
        try:
            for view in policy['views']:
                for width in WIDTHS:
                    pages.append(_render_view_width(
                        browser, checkout, policy, folder, sha, deadline, view, width,
                        screenshots_only=screenshots_only, runtime_only=runtime_only, explore=explore,
                    ))
        finally:
            browser.close()
    return pages


if __name__ == '__main__':
    request = Path(sys.argv[1])
    data = json.loads(request.read_text())
    pages = render_pages(Path(data['checkout']), data['policy'], request.parent, data['sha'], data['deadline'],
                         screenshots_only=data.get('screenshots_only', False),
                         runtime_only=data.get('runtime_only', False),
                         explore=data.get('explore', False))
    request.with_name('pages.json').write_text(json.dumps(pages, ensure_ascii=False))
