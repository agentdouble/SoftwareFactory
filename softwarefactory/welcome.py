import re
import shlex
import uuid
from pathlib import Path

from .dashboard import PORT, listening, local_url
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


def choose_project(factory, repo):
    names = factory.store.projects_for_repo(repo)
    if len(names) == 1:
        return names[0]
    if names:
        print('Projets enregistrés pour ce dépôt :', ', '.join(names))
        while name := input('Nom du projet (Entrée pour quitter) : ').strip():
            if name in names:
                return name
            print('Choisis un nom dans la liste.')
        return None

    default = re.sub(r'[^A-Za-z0-9._-]+', '-', repo.name).strip('-._')[:80] or 'projet'
    name = input(f'Nom du nouveau projet [{default}] : ').strip() or default
    factory.register(name, repo, replace=False)
    return name


def read_message(label):
    print(f'{label} · Termine par un point seul sur une ligne pour envoyer (Entrée au début pour quitter).')
    lines = []
    while True:
        try:
            line = input('> ')
        except EOFError:
            print()
            break
        if line == '.' or (not lines and not line.strip()):
            break
        lines.append(line)
    return '\n'.join(lines).strip()


def welcome(factory):
    print('SoftwareFactory')
    try:
        repo = choose_repo()
        if repo is None:
            return 0
        print(f'Dépôt : {repo}')
        project = choose_project(factory, repo)
        if project is None:
            return 0
        print(f'Projet : {project} · branche {factory.store.profile(project)["branch"]}')
        request = read_message('Ta demande')
    except EOFError:
        print()
        return 0
    if not request:
        return 0
    job = factory.submit(project, request, 'manual:' + uuid.uuid4().hex)
    print(f'Demande {job} en cours.', flush=True)
    view = local_url(PORT, job) if listening(factory.store) else shlex.join(
        ['sfactory', '--home', str(factory.store.home), 'watch', job])
    print(f'Vue des agents : {view}', flush=True)
    while True:
        result = run_with_progress(factory, job)
        if result['state'] != 'clarify':
            break
        print(f'Le coordinateur attend ta réponse.\n{result["plan"]["question"]}')
        answer = read_message('Ta réponse')
        if not answer:
            print(f'Pour reprendre : sfactory answer {job} "Ta réponse" puis sfactory run {job}')
            return 0
        factory.answer(job, answer)
        print('Réponse enregistrée. Le coordinateur reprend.', flush=True)
    print(f'État : {result["state"]}')
    if result['state'] == 'verified':
        print(f'Commit vérifié : {result["candidate"]}')
    elif result['feedback']:
        print(result['feedback'])
    print(f'Détails : sfactory status {job}')
    return int(result['state'] == 'failed')
