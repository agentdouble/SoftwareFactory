import json
import os
import re
import sys
import tempfile
from pathlib import Path, PurePosixPath

from PIL import Image, ImageStat

from . import providers
from .checks import sandbox_check
from .process import git
from .storage import FactoryError


HOOK = '.sfactory/capture'
IDENT = r'[A-Za-z_][A-Za-z0-9_]*'
SLUG = r'[a-z0-9][a-z0-9-]{0,62}'
SWIFT_UI = re.compile(r'\b(?:NS(?:View|Window|Panel|Button|Menu|TableView|StackView|Control|Toolbar)\w*|SwiftUI\.\w+|some\s+View)\b')


def appkit_files(paths):
    return [p for p in paths if p.lower().endswith(('.swift', '.xib', '.storyboard')) and not p.endswith('Tests.swift')
            and not any(part.endswith('Tests') or part.lower() in ('tests', 'uitests', 'fixtures')
                        for part in PurePosixPath(p).parts[:-1])]


def appkit_change(bare, revisions, paths):
    for path in appkit_files(paths):
        if path.lower().endswith(('.xib', '.storyboard')):
            return True
        for sha in filter(None, revisions):
            entry = git(bare, '--literal-pathspecs', 'ls-tree', sha, '--', path)
            if not entry.startswith(('100644 blob ', '100755 blob ')):
                continue
            source = git(bare, 'cat-file', 'blob', entry.split(None, 2)[2].split('\t', 1)[0])
            if re.search(r'\bimport\s+(AppKit|Cocoa|SwiftUI)\b', source) and SWIFT_UI.search(source):
                return True
    return False


def images(folder):
    if folder.is_symlink() or not folder.is_dir():
        raise FactoryError('dossier de capture invalide')
    pages = []
    for path in sorted(folder.glob('*.png')):
        if path.is_symlink() or not path.is_file() or not re.fullmatch(SLUG, path.stem):
            raise FactoryError('capture PNG invalide : ' + path.name)
        with Image.open(path) as img:
            if img.format != 'PNG' or img.width * img.height > 40_000_000:
                raise FactoryError('format de capture invalide : ' + path.name)
            rgba = img.convert('RGBA')
            visible = Image.new('RGB', img.size, 'white')
            visible.paste(rgba, mask=rgba.getchannel('A'))
            if max(ImageStat.Stat(visible).stddev) < 1:
                raise FactoryError('capture vide : ' + path.name)
            pages.append(dict(view=path.stem, width=img.width, image=str(path)))
    if not pages:
        raise FactoryError('le parcours n’a produit aucune capture PNG')
    return pages


def instrument(source, plan, image):
    test = plan['test']
    if not re.fullmatch(IDENT + '/test' + IDENT, test):
        raise FactoryError('parcours XCTest invalide')
    view = plan['view']
    if not re.fullmatch(IDENT + r'(?:\.' + IDENT + ')*', view):
        raise FactoryError('vue AppKit invalide')
    name = test.split('/')[1]
    lines = source.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if re.search(r'\bfunc\s+' + name + r'\s*\(', line)]
    if len(starts) != 1:
        raise FactoryError('méthode XCTest introuvable ou ambiguë : ' + name)
    start = starts[0] + 1
    stop = next((i for i in range(start, len(lines)) if re.search(r'^\s*(?:private\s+)?func\s+', lines[i])), len(lines))
    anchor = plan['before'].strip()
    matches = [i for i in range(start, stop) if anchor and lines[i].strip() == anchor]
    if len(matches) != 1:
        raise FactoryError('point de capture absent ou ambigu dans ' + test)
    i, = matches
    indent = lines[i][:len(lines[i]) - len(lines[i].lstrip())]
    lines.insert(i, f'{indent}sfactorySnapshot({view}, {json.dumps(str(image), ensure_ascii=False)})\n')
    helper = Path(__file__).with_name('snapshot.swift').read_text()
    return ''.join(lines) + '\n' + helper


def appkit_capture(profile, paths, checkout, output, scratch, deadline, fd):
    if sys.platform != 'darwin' or not (checkout / 'Package.swift').is_file():
        raise FactoryError(f'prévoir {HOOK} pour capturer cette interface sur cet hôte')
    prompt = (
        'Locate a real SwiftPM XCTest journey in this checkout exercising the interface changed by the PR. '
        'Return the tracked Tests/...swift file, the test as ClassName/testMethod, the name or dotted property '
        'of an existing in-scope NSWindow or NSView showing the changed feature, and one exact unique standalone '
        'source line in that test immediately BEFORE which to capture it. Choose a moment AFTER the interface '
        'contains its representative data and before it closes. Prefer the full feature window with selected '
        'details visible over a single control. Give the view a short lowercase kebab-case slug '
        'in name. Do not edit or invent code. If no such location exists return empty strings. Changed paths:\n'
        + json.dumps(paths, ensure_ascii=False))
    light_effort = providers.LIGHT_ROLE_EFFORTS['screenshot-locator']
    config = providers.for_role(profile, 'screenshot-locator', effort_override=light_effort)
    plan = providers.adapter(profile, 'screenshot-locator', effort_override=light_effort).invoke(
        'screenshot-locator', prompt, checkout, output / 'locator', deadline, fd, config['model']
    )
    if not isinstance(plan, dict) or not all(isinstance(plan.get(k), str) and plan[k].strip()
                                            for k in ('file', 'test', 'view', 'before', 'name')):
        raise FactoryError(f'aucun parcours AppKit capturable ; prévoir un test d’interface ou {HOOK}')
    path = checkout / plan['file']
    if (not path.resolve().is_relative_to(checkout / 'Tests') or path.suffix != '.swift' or path.resolve() != path
            or not path.is_file()
            or not git(checkout, '--literal-pathspecs', 'ls-files', '--', plan['file'])
            or not re.fullmatch(SLUG, plan['name'])):
        raise FactoryError('fichier de test ou nom de capture AppKit invalide')
    original = path.read_bytes()
    amended = instrument(original.decode(), plan, scratch / (plan['name'] + '.png'))
    cache = str(scratch / 'module-cache')
    test = plan['test']
    command = ['env', 'CLANG_MODULE_CACHE_PATH=' + cache, 'SWIFTPM_MODULECACHE_OVERRIDE=' + cache,
               'swift', 'test', '--disable-sandbox', '-j', '4', '--filter', r'\b' + test + '$']
    log = output / 'appkit-test.log'
    try:
        path.write_text(amended)
        sandbox_check(checkout, command, log, deadline, fd, repo=profile.get('repo'))
    finally:
        path.write_bytes(original)
    suite, method = test.split('/')
    if not re.search(r"Test Case '[^'\n]*\b" + suite + r'[ .]' + method + r"\]?' passed", log.read_text(errors='replace')):
        raise FactoryError('le parcours XCTest sélectionné n’a pas réussi : ' + test)


def capture(profile, paths, checkout, output, deadline, fd, *, project_hook):
    scratch = Path(tempfile.mkdtemp(prefix='.sfactory-preview-', dir=checkout))
    hook = checkout / HOOK
    if project_hook:
        if hook.resolve() != hook or not hook.is_file() or not os.access(hook, os.X_OK):
            raise FactoryError(f'{HOOK} doit être un fichier exécutable du dépôt')
        sandbox_check(checkout, [str(hook), str(scratch), *paths], output / 'project-capture.log', deadline, fd,
                      repo=profile.get('repo'))
    else:
        appkit_capture(profile, paths, checkout, output, scratch, deadline, fd)
    try:
        return images(scratch)
    except Image.DecompressionBombError as exc:
        raise FactoryError('capture PNG trop grande') from exc
