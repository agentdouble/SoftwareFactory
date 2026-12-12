from pathlib import Path

from . import kanban, kanban_launchd


def commands(parent):
    cmd = parent.add_parser('kanban', help='relier SoftwareFactory au Kanban intégré de Mimpli')
    sub = cmd.add_subparsers(dest='kanban_action', required=True)

    sub.add_parser('status', help='consulter l’état du pont Kanban et du LaunchAgent')

    sync = sub.add_parser('sync', help='synchroniser le Kanban une fois et lancer les tickets prêts')
    sync.add_argument('--file', type=Path, help='fichier kanban.json de Mimpli')
    sync.add_argument('--max-parallel', type=int, help='nombre maximal de demandes simultanées')
    sync.add_argument('--trigger', choices=kanban.TRIGGER_STATUSES, help='colonne déclencheuse')
    sync.add_argument('--no-launch', action='store_true', help='synchroniser sans lancer de workers')
    sync.add_argument('--quiet', action='store_true', help='ne rien afficher quand aucun changement n’a lieu')

    watch = sub.add_parser('watch', help='surveiller kanban.json en boucle au premier plan')
    watch.add_argument('--file', type=Path, help='fichier kanban.json de Mimpli')
    watch.add_argument('--max-parallel', type=int, help='nombre maximal de demandes simultanées')
    watch.add_argument('--trigger', choices=kanban.TRIGGER_STATUSES, help='colonne déclencheuse')
    watch.add_argument('--interval', type=float, default=1.5, help='intervalle en secondes')
    watch.add_argument('--once', action='store_true', help='exécuter un seul passage')

    install = sub.add_parser('install', help='activer la synchro bidirectionnelle et le LaunchAgent WatchPaths')
    install.add_argument('--file', type=Path, help='fichier kanban.json de Mimpli')
    install.add_argument('--max-parallel', type=int, default=kanban.DEFAULT_MAX_PARALLEL)
    install.add_argument('--trigger', choices=kanban.TRIGGER_STATUSES, default=kanban.DEFAULT_TRIGGER_STATUS)

    uninstall = sub.add_parser('uninstall', help='retirer le LaunchAgent et désactiver la synchro')
    uninstall.add_argument('--keep-sync', action='store_true', help='conserver la synchro sf → Kanban active')

    enable = sub.add_parser('enable', help='activer la synchro bidirectionnelle sans installer le LaunchAgent')
    enable.add_argument('--file', type=Path, help='fichier kanban.json de Mimpli')
    enable.add_argument('--max-parallel', type=int, default=kanban.DEFAULT_MAX_PARALLEL)
    enable.add_argument('--trigger', choices=kanban.TRIGGER_STATUSES, default=kanban.DEFAULT_TRIGGER_STATUS)

    sub.add_parser('disable', help='désactiver la synchro sf ↔ Kanban')

    stop_cmd = sub.add_parser('stop', help='arrêter le LaunchAgent et les workers actifs sans désinstaller')
    stop_cmd.add_argument('--no-kill', action='store_true', help='décharger le LaunchAgent sans interrompre les workers en cours')

    start_cmd = sub.add_parser('start', aliases=['launch'], help='démarrer le LaunchAgent SoftwareFactory')
    start_cmd.add_argument('--file', type=Path, help='fichier kanban.json de Mimpli (si installation nécessaire)')
    start_cmd.add_argument('--no-kickstart', action='store_true', help='charger le LaunchAgent sans déclencher une synchro immédiate')


def dispatch(factory, args):
    action = args.kanban_action
    if action == 'status':
        return kanban_launchd.service_status(factory.store)
    if action == 'sync':
        result = kanban.sync_board(
            factory,
            kanban_file=args.file,
            launch=not args.no_launch,
            max_parallel=args.max_parallel,
            trigger_status=args.trigger,
        )
        if args.quiet and not (
            result['submitted'] or result['resumed'] or result['launched'] or result['errors'] or result['wrote']
        ):
            return None
        return result
    if action == 'watch':
        return kanban.watch_board(
            factory,
            kanban_file=args.file,
            interval=args.interval,
            max_parallel=args.max_parallel,
            trigger_status=args.trigger,
            once=args.once,
        )
    if action == 'install':
        return kanban_launchd.install(
            factory.store,
            kanban_file=args.file,
            max_parallel=args.max_parallel,
            trigger_status=args.trigger,
        )
    if action == 'uninstall':
        return kanban_launchd.uninstall(factory.store, keep_sync=args.keep_sync)
    if action == 'enable':
        return kanban.configure(
            factory.store,
            kanban_file=args.file,
            max_parallel=args.max_parallel,
            trigger_status=args.trigger,
        )
    if action == 'disable':
        return kanban.disable(factory.store)
    if action == 'stop':
        return kanban_launchd.stop(factory.store, kill_processes=not args.no_kill)
    if action in ('start', 'launch'):
        return kanban_launchd.start(
            factory.store,
            kanban_file=args.file,
            kickstart=not args.no_kickstart,
        )
    return None
