import json
import uuid
from pathlib import Path

from .. import providers
from ..process import git
from ..time_budget import deadline_for
from ..pr_previews import publish as publish_preview
from ..project_memory import repository
from ..storage import FactoryError
from ..task_prs import origin
from .gate import accept_baseline, answer_question, decisions_for, inspect, summary
from .review import copy_key
from .policy import configure, settings


def commands(parent):
    design = parent.add_parser('design', help='vérifier les interfaces et gérer les références du projet')
    sub = design.add_subparsers(dest='design_action', required=True)
    sub.add_parser('show', help='voir les règles et références du projet').add_argument('project')
    config = sub.add_parser('configure')
    config.add_argument('project')
    config.add_argument('file', type=Path)
    screenshots = sub.add_parser('screenshots', help='ajouter les captures à la description d’une PR')
    screenshots.add_argument('project')
    screenshots.add_argument('--pr', type=int, required=True)
    check = sub.add_parser('check')
    check.add_argument('project')
    source = check.add_mutually_exclusive_group()
    source.add_argument('--rev', default='dev')
    source.add_argument('--job')
    baseline = sub.add_parser('baseline', help='approuver les captures d’une vue comme référence')
    baseline.add_argument('project')
    baseline.add_argument('report', type=Path)
    baseline.add_argument('view')
    decision = sub.add_parser('decide', help='mémoriser une décision sur une question de revue')
    decision.add_argument('project')
    decision.add_argument('report', type=Path)
    decision.add_argument('key')
    decision.add_argument('answer', choices=['garder', 'retirer'])


def dispatch(factory, args):
    store = factory.store
    profile = providers.profile_for(store, store.profile(args.project))
    remote, profile['github_origin'] = origin(profile['repo'])
    if args.design_action == 'configure':
        policy = configure(store, args.project, profile, args.file)
        return dict(project=args.project, views=[v['id'] for v in policy['views']])
    policy = settings(store, args.project, profile)
    if args.design_action == 'screenshots':
        if args.pr < 1 or not profile['github_origin']:
            raise FactoryError('numéro de PR positif et dépôt GitHub requis')
        if policy:
            profile['design'] = policy
        return publish_preview(profile, remote, profile['github_origin'], args.pr)
    if args.design_action == 'show':
        if policy:
            for view in policy['views']:
                view['decisions'] = decisions_for(store, dict(project=args.project, profile=profile), view)
        return policy or {}
    if not policy:
        raise FactoryError('configurer les vues avec sfactory design configure PROJET fichier.json')
    profile['design'] = policy
    job = dict(id=None, project=args.project, profile=profile)
    if args.design_action == 'check':
        repo = Path(profile['repo'])
        sha = args.rev
        if args.job:
            source = store.job(args.job)
            if source['project'] != args.project or repository(source['profile']) != repository(profile):
                raise FactoryError('demande étrangère au projet')
            if not source['candidate']:
                raise FactoryError('candidat pas encore assemblé')
            repo = store.directory(args.job) / 'objects.git'
            sha = source['candidate']
            job['id'] = source['id']
            profile.update(provider=source['profile'].get('provider', 'codex'), model=source['profile'].get('model'),
                           effort=source['profile'].get('effort', 'high'))
            if 'roles' in source['profile']:
                profile['roles'] = source['profile']['roles']
            else:
                profile.pop('roles', None)
        sha = git(repo, 'rev-parse', '--verify', '--end-of-options', sha + '^{commit}')
        folder = store.home / 'design' / 'runs' / uuid.uuid4().hex
        folder.mkdir(parents=True)
        bare = folder / 'objects.git'
        git(folder, 'init', '--bare', bare)
        git(bare, 'fetch', '--no-tags', repo, sha)
        with (folder / 'lock').open('a') as lock:
            report = inspect(store, job, bare, sha, folder / 'design', deadline_for(profile),
                             lock.fileno(), 'manual')
        return summary(report)
    path = args.report.resolve()
    if path.name != 'report.json' or not any(path.is_relative_to(p) for p in (store.home/'design'/'runs', store.home/'runs')):
        raise FactoryError('rapport local de cette installation requis')
    report = json.loads(path.read_text())
    if report.get('repository') != repository(profile) or report.get('project') != args.project:
        raise FactoryError('rapport étranger au projet')
    if args.design_action == 'decide':
        match = next((q for q in report['questions'] if q['key'] == args.key), None)
        if not match:
            for page in report['pages']:
                scene = next((v for v in policy['views'] if v['id'] == page['view']
                              and v['path'] == report['scopes'].get(page['view'])), None)
                if scene:
                    for row in page['texts']:
                        if copy_key(scene, row) == args.key:
                            match = dict(key=args.key, label=row['text'], reason='Décision explicite sur la capture',
                                         selector=row['selector'], scope=scene['id'] + ' ' + scene['path'])
                            break
                if match:
                    break
        if not match:
            raise FactoryError('texte ou question absent du rapport')
        answer_question(store, job, match, args.answer)
        return dict(project=args.project, decision=args.answer)
    scene = next((v for v in policy['views'] if v['id'] == args.view), None)
    if not scene or report['scopes'].get(args.view) != scene['path']:
        raise FactoryError('vue inconnue ou déplacée')
    return accept_baseline(store, args.project, profile, report, scene)
