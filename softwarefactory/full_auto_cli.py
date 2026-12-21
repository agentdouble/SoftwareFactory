from . import branches, full_auto
from .storage import FactoryError


def commands(parent):
    fa = parent.add_parser(
        'full-auto',
        help='activer/désactiver le mode full-auto (idées → tâche → PR → merge auto) par projet',
    )
    fa.add_argument('project', nargs='?', help='nom du projet (ou ".") ; vide = consulter l’état')
    fa.add_argument('--off', action='store_true', help='désactiver le mode full-auto')
    fa.add_argument(
        '--branch',
        help='définir/créer en même temps la branche cible du projet (ex. sf ou dev ; prod/main interdites)',
    )
    fa.add_argument(
        '--keep-policies',
        action='store_true',
        help='avec --off, ne pas restaurer les réglages idées / auto-merge précédents',
    )
    fa.add_argument(
        '--no-dispatch',
        action='store_true',
        help='activer sans lancer immédiatement la boucle Kanban',
    )

    br = parent.add_parser(
        'branch',
        help='consulter ou définir la branche cible des PR/merges par projet (dev par défaut, sf, etc.)',
    )
    br.add_argument('project', nargs='?', help='nom du projet (ou ".") ; vide = lister tous les projets')
    br.add_argument('target', nargs='?', help='branche cible à sélectionner ou créer depuis dev (ex. sf, dev)')
    br.add_argument('--remote', action='store_true', help='inclure les branches distantes dans la liste')


def dispatch(factory, args):
    if args.command == 'full-auto':
        if not args.project:
            if args.off or args.branch:
                raise FactoryError('Nom de projet requis.')
            return full_auto.status(factory.store)
        if args.off:
            return full_auto.disable_project(
                factory,
                args.project,
                restore_policies=not args.keep_policies,
            )
        branch_result = None
        if args.branch:
            branch_result = branches.set_project_branch(factory.store, args.project, args.branch)
        res = full_auto.enable_project(factory, args.project, dispatch=not args.no_dispatch)
        if branch_result is not None:
            res['branch'] = branch_result
        return res

    if args.command == 'branch':
        store = factory.store
        if not args.project:
            return {
                'projects': [
                    {
                        'project': name,
                        'branch': str(profile.get('branch') or branches.DEV),
                        'repo': str(profile.get('repo') or ''),
                    }
                    for name, profile in store.list_projects()
                ]
            }
        if args.target:
            return branches.set_project_branch(store, args.project, args.target)
        name = branches._resolve_project_name(store, args.project)
        profile = store.profile(name)
        info = branches.list_candidate_branches(
            profile.get('repo'),
            current=profile.get('branch') or branches.DEV,
            include_remote=bool(args.remote),
        )
        return {'project': name, **info}

    return None
