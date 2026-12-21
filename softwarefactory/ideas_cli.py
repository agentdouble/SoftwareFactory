from . import ideas
from .storage import FactoryError


def commands(subparsers):
    root = subparsers.add_parser('ideas', help='configurer et lancer l’agent de proposition d’idées par projet')
    sub = root.add_subparsers(dest='ideas_command', required=True)

    pol = sub.add_parser('policy', help='activer/désactiver et orienter les idées proposées pour un projet')
    pol.add_argument('project')
    toggle = pol.add_mutually_exclusive_group()
    toggle.add_argument('--on', action='store_true', help='activer la proposition automatique d’idées')
    toggle.add_argument('--off', action='store_true', help='désactiver la proposition automatique d’idées')
    pol.add_argument('--max', dest='max_ideas', type=int, help='nombre maximal d’idées en attente (4 par défaut)')
    guide = pol.add_mutually_exclusive_group()
    guide.add_argument('--guidance', help='principe / direction libre que l’agent d’idées doit suivre')
    guide.add_argument('--clear-guidance', action='store_true', help='effacer la direction configurée')

    run = sub.add_parser('run', help='générer immédiatement des idées pour un projet dans Mimpli Kanban')
    run.add_argument('project')
    run.add_argument('--count', type=int, help='nombre maximal d’idées à viser pour ce passage')
    run.add_argument('--force', action='store_true', help='générer même si la colonne Idées agent contient déjà des cartes')
    run.add_argument('--kanban-file', help='chemin du fichier kanban.json cible')

    ls = sub.add_parser('list', help='lister l’historique des générations d’idées')
    ls.add_argument('project', nargs='?')

    refine = sub.add_parser('refine', help='ajuster une carte Idées agent selon la dernière réponse utilisateur')
    refine.add_argument('ticket_id', help='identifiant de la carte Kanban')
    refine.add_argument('--force', action='store_true', help='forcer même si le projet ou la carte est en pause')
    refine.add_argument('--kanban-file', help='chemin du fichier kanban.json cible')


def dispatch(factory, args):
    cmd = args.ideas_command
    if cmd == 'policy':
        enabled = True if args.on else (False if args.off else None)
        guidance = '' if args.clear_guidance else args.guidance
        return ideas.policy(
            factory.store,
            args.project,
            enabled=enabled,
            max_ideas=args.max_ideas,
            guidance=guidance,
        )
    if cmd == 'run':
        return ideas.generate(
            factory,
            args.project,
            kanban_file=args.kanban_file,
            count=args.count,
            force=args.force,
        )
    if cmd == 'list':
        return {'runs': ideas.list_runs(factory.store, project=args.project)}
    if cmd == 'refine':
        return ideas.refine_ticket(
            factory,
            args.ticket_id,
            kanban_file=args.kanban_file,
            force=args.force,
        )
    raise FactoryError(f'sous-commande ideas inconnue : {cmd}')
