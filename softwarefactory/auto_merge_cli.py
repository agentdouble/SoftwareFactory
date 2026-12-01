from . import auto_merge
from .storage import FactoryError


def commands(parent):
    cmd = parent.add_parser(
        'auto-merge',
        help='activer/désactiver le merge automatique (In Progress → Merge sans Review humaine)',
    )
    cmd.add_argument('project', nargs='?', help='nom du projet (ou ".") ; vide = consulter l’état')
    cmd.add_argument('--all', action='store_true', dest='auto_all', help='appliquer globalement à tous les projets')
    cmd.add_argument('--off', action='store_true', help='désactiver le mode auto-merge')
    cmd.add_argument(
        '--no-dispatch',
        action='store_true',
        help='activer sans lancer immédiatement la bascule/file de fusion Kanban',
    )


def dispatch(factory, args):
    if args.command != 'auto-merge':
        return None
    if args.off:
        if args.auto_all:
            if args.project:
                raise FactoryError('Ne pas combiner --all avec un nom de projet.')
            return auto_merge.disable_all(factory, clear_projects=True)
        if args.project:
            return auto_merge.disable_project(factory, args.project)
        return auto_merge.disable_all(factory, clear_projects=True)
    if args.auto_all:
        if args.project:
            raise FactoryError('Ne pas combiner --all avec un nom de projet.')
        return auto_merge.enable_all(factory, dispatch=not args.no_dispatch)
    if args.project:
        return auto_merge.enable_project(factory, args.project, dispatch=not args.no_dispatch)
    return auto_merge.status(factory.store)
