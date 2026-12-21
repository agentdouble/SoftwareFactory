from . import unblocker
from .storage import FactoryError


def commands(subparsers):
    root = subparsers.add_parser('unblock', help='configurer et lancer l’agent Débloqueur pour les tâches en échec ou bloquées')
    sub = root.add_subparsers(dest='unblock_command', required=True)

    pol = sub.add_parser('policy', help='activer/désactiver et configurer l’agent Débloqueur')
    toggle = pol.add_mutually_exclusive_group()
    toggle.add_argument('--on', action='store_true', help='activer le Débloqueur automatique')
    toggle.add_argument('--off', action='store_true', help='désactiver le Débloqueur automatique')
    pol.add_argument('--auto-fix-sf', choices=['on', 'off'], help='autoriser le correctif automatique de SoftwareFactory en worktree isolé')
    pol.add_argument('--max-attempts', type=int, help='nombre maximal d’interventions automatiques par tâche/erreur (2 par défaut)')
    pol.add_argument('--cooldown', type=int, help='délai minimal en secondes entre deux interventions sur la même tâche (120 par défaut)')
    pol.add_argument('--max-parallel', type=int, help='nombre maximal de Débloqueurs simultanés (1 à 6, 1 par défaut)')
    pol.add_argument('--sf-repo', help='chemin explicite du dépôt Git SoftwareFactory (détecté automatiquement par défaut)')

    run_cmd = sub.add_parser('run', help='diagnostiquer et débloquer immédiatement une tâche (ou la prochaine tâche bloquée)')
    run_cmd.add_argument('job', nargs='?', help='identifiant de la demande à débloquer (omis = prochaine tâche bloquée)')
    run_cmd.add_argument('--force', action='store_true', help='ignorer le plafond anti-boucle et le cooldown')
    run_cmd.add_argument('--no-auto-fix-sf', action='store_true', help='ne pas modifier le code de SoftwareFactory sur ce passage')
    run_cmd.add_argument('--kanban-file', help='chemin du fichier kanban.json cible')

    ls = sub.add_parser('list', help='lister l’historique des interventions du Débloqueur')
    ls.add_argument('job', nargs='?', help='filtrer par identifiant de demande')

    show = sub.add_parser('show', help='afficher le rapport complet d’une intervention du Débloqueur')
    show.add_argument('run_id')


def dispatch(factory, args):
    cmd = args.unblock_command
    if cmd == 'policy':
        enabled = True if args.on else (False if args.off else None)
        auto_fix = None if args.auto_fix_sf is None else (args.auto_fix_sf == 'on')
        return unblocker.policy(
            factory.store,
            enabled=enabled,
            auto_fix_sf=auto_fix,
            max_attempts_per_job=args.max_attempts,
            cooldown_seconds=args.cooldown,
            sf_repo=args.sf_repo,
            max_parallel=args.max_parallel,
        )
    if cmd == 'run':
        return unblocker.run(
            factory,
            job_id=args.job,
            kanban_file=args.kanban_file,
            force=args.force,
            auto_fix_sf=False if args.no_auto_fix_sf else None,
        )
    if cmd == 'list':
        return {'runs': unblocker.list_runs(factory.store, job_id=args.job)}
    if cmd == 'show':
        return unblocker.get_run(factory.store, args.run_id)
    raise FactoryError(f'sous-commande unblock inconnue : {cmd}')
