import hashlib
import json
import re
from io import BytesIO
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile

from PIL import Image, ImageOps

from ..checks import validate_checks
from ..project_memory import repository
from ..storage import FactoryError


WIDTHS = (390, 1440)
HEIGHT = 920


def slug(value):
    return isinstance(value, str) and re.fullmatch('[a-z][a-z0-9-]{0,47}', value)


def get(store, project, profile, kind, key=''):
    with store.connection() as db:
        row = db.execute('SELECT value FROM design_memory WHERE project=? AND repository=? AND kind=? AND key=?',
                         (project, repository(profile), kind, key)).fetchone()
    return json.loads(row[0]) if row else None


def put(store, project, profile, kind, key, value):
    with store.connection() as db:
        db.execute('INSERT OR REPLACE INTO design_memory VALUES (?,?,?,?,?)',
                   (project, repository(profile), kind, key, json.dumps(value, ensure_ascii=False)))


def image_asset(store, path):
    with Image.open(path) as image:
        if image.format == 'PNG':
            image.verify()
            data = Path(path).read_bytes()
        else:
            output = BytesIO()
            ImageOps.exif_transpose(image).convert('RGBA').save(output, format='PNG')
            data = output.getvalue()
    root = store.home / 'design' / 'images'
    root.mkdir(parents=True, exist_ok=True)
    target = root / (hashlib.sha256(data).hexdigest() + '.png')
    if not target.exists():
        with NamedTemporaryFile(dir=root, delete=False) as temp:
            temp.write(data)
        Path(temp.name).replace(target)
    return str(target)


def local_url(value):
    if not isinstance(value, str) or not value.startswith('/') or value.startswith('//') or '\\' in value:
        raise FactoryError('chemin de vue local requis')


def fixture_key(value):
    if not isinstance(value, str) or not value.strip():
        raise FactoryError('chemin de fixture local requis')
    parts = value.split(' ', 1)
    if len(parts) == 2 and parts[0].upper() in ('GET', 'POST', 'PUT', 'PATCH', 'DELETE'):
        local_url(parts[1])
        return
    local_url(value)


def configure(store, project, profile, file):
    config = json.loads(file.read_text())
    if not isinstance(config, dict):
        raise FactoryError('profil design invalide')
    views = config.get('views')
    if not isinstance(views, list) or not views:
        raise FactoryError('au moins une vue design requise')
    seen = set()
    for view in views:
        if not isinstance(view, dict) or not slug(view.get('id')) or view['id'] in seen:
            raise FactoryError('identifiant de vue invalide ou dupliqué')
        seen.add(view['id'])
        local_url(view.get('path'))
        if not isinstance(view.get('ready'), str) or not view['ready'].strip():
            raise FactoryError('sélecteur visible requis pour identifier l’état de la vue')
        if not isinstance(view.get('forbidden', []), list):
            raise FactoryError('liste de textes interdits requise')
        if 'paths' in view and (not isinstance(view['paths'], list) or not view['paths']
                                or not all(isinstance(p, str) and p.strip() for p in view['paths'])):
            raise FactoryError('liste de chemins de front invalide')
        if 'actions' in view:
            actions = view['actions']
            valid_keys = {'click', 'fill', 'press', 'reload', 'wait', 'assert_text', 'assert_url'}
            if not isinstance(actions, list) or any(
                not isinstance(a, dict) or not set(a).intersection(valid_keys) for a in actions
            ):
                raise FactoryError('actions interactives de vue invalides')
        for rule in view.get('forbidden', []):
            if not isinstance(rule, dict) or not all(isinstance(rule.get(k), str) and rule[k].strip()
                                                     for k in ('text', 'within')):
                raise FactoryError('texte et sélecteur requis pour une interdiction')
    mounts = config.setdefault('mounts', {'/': '.'})
    if not isinstance(mounts, dict) or '/' not in mounts:
        raise FactoryError('racine de fichiers statiques requise')
    for prefix, path in mounts.items():
        local_url(prefix)
        if not prefix.endswith('/') or not isinstance(path, str) or PurePosixPath(path).is_absolute() or '..' in Path(path).parts:
            raise FactoryError('montage statique hors dépôt ou préfixe invalide')
    if not isinstance(config.get('fixtures', {}), dict) or not isinstance(config.get('references', []), list):
        raise FactoryError('fixtures ou références invalides')
    for path in config.get('fixtures', {}):
        fixture_key(path)
    validate_checks(config.get('build', []), required=False)
    if 'font' in config and (not isinstance(config['font'], str) or not config['font'].strip()):
        raise FactoryError('nom de famille typographique invalide')
    for ref in config.get('references', []):
        if not isinstance(ref, dict) or ref.get('kind') not in ('like', 'avoid') or not isinstance(ref.get('note'), str) or not ref['note'].strip():
            raise FactoryError('référence annotée attendue avec kind like ou avoid')
        if not isinstance(ref.get('image'), str):
            raise FactoryError('image de référence manquante')
        ref['image'] = image_asset(store, file.parent / ref['image'])
    put(store, project, profile, 'policy', '', config)
    return config


def view_key(view):
    return view['id'] + ' ' + view['path']


def settings(store, project, profile):
    policy = get(store, project, profile, 'policy')
    if policy:
        for view in policy['views']:
            view['baseline'] = get(store, project, profile, 'baseline', view_key(view))
    return policy
