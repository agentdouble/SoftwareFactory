import re
import uuid
from pathlib import Path

from .branches import DEV
from .process import git
from .progress import run_with_progress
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
    from .compose import compose

    try:
        repo = choose_repo()
        if repo is None:
            return 0
        profiles = {name: factory.store.profile(name)['branch'] for name in factory.store.projects_for_repo(repo)}
        default = re.sub(r'[^A-Za-z0-9._-]+', '-', repo.name).strip('-._')[:80] or 'projet'
        source = 'manual:' + uuid.uuid4().hex

        def submit(name, text):
            if not profiles and name not in factory.store.projects_for_repo(repo):
                factory.register(name, repo, replace=False)
            return factory.submit(name, text, source)

        job = compose(profiles, submit, default_name=default, branch=DEV)
    except EOFError:
        return 0
    if not job:
        return 0
    print(f'Demande {job} en cours.', flush=True)
    while True:
        result = run_with_progress(factory, job)
        if result['state'] != 'clarify':
            break
        project = result['project']

        def answer(_name, text):
            factory.answer(job, text)
            return job

        try:
            question = result['plan']['question'] or next(e['detail'] for e in reversed(result['events'])
                                                          if e['kind'] == 'question')
            answered = compose({project: result['profile']['branch']}, answer, question=question)
        except EOFError:
            answered = None
        if not answered:
            print(f'Pour reprendre : sfactory answer {job} "Ta réponse" puis sfactory run {job}')
            return 0
        print('Réponse enregistrée. Le coordinateur reprend.', flush=True)
    print(f'État : {result["state"]}')
    if result['state'] == 'verified':
        print(f'Commit vérifié : {result["candidate"]}')
    elif result['feedback']:
        print(result['feedback'])
    print(f'Détails : sfactory status {job}')
    return int(result['state'] == 'failed')
