from . import allocation


def commands(parent):
    cmd = parent.add_parser(
        'allocation',
        help='consulter ou régler le nombre d’agents alloués (tâches, workers, débloqueurs)',
    )
    cmd.add_argument('--tasks', type=int, help='tâches en parallèle au total (1 à 20)')
    cmd.add_argument('--per-project', type=int, dest='tasks_per_project', help='tâches max par projet (0 = partagé librement)')
    cmd.add_argument('--workers', type=int, help='workers en parallèle par tâche (1 à 12)')
    cmd.add_argument('--unblockers', type=int, help='débloqueurs en parallèle (1 à 6)')
    cmd.add_argument('--no-dispatch', action='store_true', help='ne pas relancer la file Kanban immédiatement')


def dispatch(factory, args):
    updating = any(
        value is not None
        for value in (args.tasks, args.tasks_per_project, args.workers, args.unblockers)
    )
    if updating:
        cfg = allocation.configure(
            factory.store,
            tasks=args.tasks,
            tasks_per_project=args.tasks_per_project,
            workers=args.workers,
            unblockers=args.unblockers,
            factory=factory,
            dispatch=not args.no_dispatch,
        )
    else:
        cfg = allocation.current(factory.store)
    return {
        **cfg,
        'live': allocation.live_usage(factory.store),
    }
