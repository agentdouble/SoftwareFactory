import re
from pathlib import Path

from .process import git
from .storage import FactoryError


def publish(bare, url, number, pages):
    files = []
    for page in pages:
        name = f"{page['view']}-{page['width']}.png"
        if not re.fullmatch(r'[a-z0-9][a-z0-9-]*-[0-9]+\.png', name):
            raise FactoryError('nom de capture invalide')
        blob = git(bare, 'hash-object', '-w', '--', Path(page['image']))
        files.append(f'100644 blob {blob}\t{name}\n')
    if not files:
        raise FactoryError('aucune capture à publier')
    tree = git(bare, 'mktree', input_text=''.join(sorted(files)))
    ref = f'refs/heads/sfactory-previews/pr-{number}'
    message = f'SoftwareFactory screenshots for PR #{number}'
    listing = git(bare, 'ls-remote', '--heads', url, ref).split()
    parents = []
    if listing:
        parent = listing[0]
        git(bare, 'fetch', '--no-tags', '--no-write-fetch-head', url, ref)
        if git(bare, 'show', '-s', '--format=%s', parent) != message:
            raise FactoryError('branche de captures déjà utilisée: ' + ref)
        if git(bare, 'rev-parse', parent + '^{tree}') == tree:
            return parent
        parents = ['-p', parent]
    commit = git(bare, '-c', 'user.name=SoftwareFactory', '-c', 'user.email=agent@softwarefactory.local',
                 'commit-tree', tree, *parents, '-m', message)
    git(bare, 'push', url, commit + ':' + ref)
    return commit


START = '<!-- sfactory:screenshots:start -->'
END = '<!-- sfactory:screenshots:end -->'


def replace_section(body, section):
    if START not in body and END not in body:
        return body + ('\n\n' if body and section else '') + section
    if body.count(START) != 1 or body.count(END) != 1 or body.index(END) < body.index(START):
        raise FactoryError('section de captures GitHub ambiguë')
    return body[:body.index(START)] + section + body[body.index(END) + len(END):]


def description(body, pages, assets, sha, merged):
    lines = [START, '### Aperçu de l’interface', '', f"{'Version fusionnée' if merged else 'Version de la PR'} `{sha}`"]
    for page in pages:
        view, width = page['view'], page['width']
        link = f'../blob/{assets}/{view}-{width}.png?raw=true'
        lines.extend(['', f'**{view} · {width} px**', '', f'![{view} à {width} px]({link})'])
    return replace_section(body, '\n'.join([*lines, END]))
