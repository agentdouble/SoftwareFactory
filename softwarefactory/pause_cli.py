from pathlib import Path

from . import pause
from .storage import FactoryError


def commands(parent):
    p = parent.add_parser('pause', help='mettre en pause un projet, une tâche ou toute la factory (ou consulter l’état)')
    p.add_argument('project', nargs='?', help='nom du projet, identifiant de tâche (ou ".") ; vide = consulter l’état')
    p.add_argument('--all', action='store_true', dest='pause_all', help='mettre toute la factory en pause globale')
    p.add_argument('--reason', default='', help='motif affiché pour la pause')
    p.add_argument('--no-stop', action='store_true', help='ne pas interrompre les exécutions déjà en cours')
    p.add_argument('--off', action='store_true', help='reprendre (équivalent à sf unpause)')

    u = parent.add_parser('unpause', help='reprendre un projet, une tâche ou toute la factory après une pause')
    u.add_argument('project', nargs='?', help='nom du projet, identifiant de tâche (ou ".")')
    u.add_argument('--all', action='store_true', dest='unpause_all', help='lever la pause globale et toutes les pauses projets')
    u.add_argument('--include-jobs', action='store_true', help='avec --all, lever aussi les pauses par tâche')
    u.add_argument('--no-dispatch', action='store_true', help='lever la pause sans relancer immédiatement la file Kanban')


def _is_known_job(store, target):
    raw = str(target or '').strip()
    if not raw:
        return False
    if pause.is_job_paused(store, raw):
        return True
    try:
        store.job(raw)
        return True
    except FactoryError:
        return False


def dispatch(factory, args):
    if args.command == 'pause':
        if args.off:
            if args.pause_all:
                return pause.unpause_all(factory, dispatch=True)
            if args.project:
                if _is_known_job(factory.store, args.project):
                    return pause.unpause_job(factory, args.project, dispatch=True)
                return pause.unpause_project(factory, args.project, dispatch=True)
            return pause.unpause_all(factory, dispatch=True)
        if args.pause_all:
            if args.project:
                raise FactoryError('Ne pas combiner --all avec un nom de projet ou de tâche.')
            return pause.pause_all(factory, reason=args.reason, stop=not args.no_stop)
        if args.project:
            if _is_known_job(factory.store, args.project):
                return pause.pause_job(factory, args.project, reason=args.reason, stop=not args.no_stop)
            return pause.pause_project(factory, args.project, reason=args.reason, stop=not args.no_stop)
        return pause.status(factory.store)

    if args.command == 'unpause':
        if args.unpause_all:
            if args.project:
                raise FactoryError('Ne pas combiner --all avec un nom de projet ou de tâche.')
            return pause.unpause_all(factory, clear_jobs=args.include_jobs, dispatch=not args.no_dispatch)
        if args.project:
            if _is_known_job(factory.store, args.project):
                return pause.unpause_job(factory, args.project, dispatch=not args.no_dispatch)
            return pause.unpause_project(factory, args.project, dispatch=not args.no_dispatch)
        current = pause.status(factory.store)
        if current['paused_all']:
            return pause.unpause_all(factory, clear_projects=False, dispatch=not args.no_dispatch)
        try:
            cwd_project = pause.resolve_project_name(factory.store, str(Path.cwd()))
        except FactoryError:
            cwd_project = None
        if cwd_project and pause.is_paused(factory.store, cwd_project):
            return pause.unpause_project(factory, cwd_project, dispatch=not args.no_dispatch)
        if len(current['projects']) == 1 and not current['jobs']:
            only = next(iter(current['projects']))
            return pause.unpause_project(factory, only, dispatch=not args.no_dispatch)
        if len(current['jobs']) == 1 and not current['projects']:
            only_job = next(iter(current['jobs']))
            return pause.unpause_job(factory, only_job, dispatch=not args.no_dispatch)
        if current['projects'] or current['jobs']:
            names = ', '.join([*current['projects'], *current['jobs']])
            raise FactoryError(f'Préciser un projet ou une tâche à reprendre ({names}) ou utiliser --all.')
        return {'paused': False, 'was_paused': False, 'status': current}
    return None
