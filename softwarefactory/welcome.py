from pathlib import Path

from .process import git
from .storage import FactoryError


def choose_repo():
    directory = Path.cwd()
    while True:
        try:
            root = Path(git(directory, 'rev-parse', '--show-toplevel')).resolve()
        except FactoryError:
            print(f'Aucun dépôt Git trouvé dans {directory}.')
        else:
            try:
                git(root, 'rev-parse', '--verify', 'HEAD^{commit}')
                return root
            except FactoryError:
                print(f'Le dépôt {root} a besoin d’un premier commit.')
        path = input('Chemin d’un dépôt Git (Entrée pour quitter) : ').strip()
        if not path:
            return None
        directory = Path(path).expanduser()


def welcome(factory):
    from .desk_state import Desk
    from .desk_ui import Workspace

    try:
        repo = choose_repo()
        return Workspace(Desk(factory, repo)).run() if repo else 0
    except EOFError:
        return 0
