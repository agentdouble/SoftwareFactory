from . import qa


def commands(subparsers):
    root = subparsers.add_parser('qa', help='auditer un projet et chasser les bugs de manière proactive')
    actions = root.add_subparsers(dest='qa_command', required=True)

    run = actions.add_parser('run', help='lancer un audit QA complet sur un projet (dev par défaut)')
    run.add_argument('project')
    run.add_argument('--rev', help='révision Git à auditer (par défaut branche de dev)')
    run.add_argument('--static-only', action='store_true', help='exécuter checks, mémoire et santé web sans agent QA')
    run.add_argument('--no-explore', action='store_true', help='désactiver le parcours interactif navigateur')
    run.add_argument('--create-jobs', action='store_true', help='créer automatiquement une demande SF par bug confirmé')
    run.add_argument('--create-kanban', action='store_true', help='pousser les demandes créées dans le Kanban Mimpli')
    run.add_argument('--create-issues', action='store_true', help='ouvrir des issues GitHub dédupliquées')

    listing = actions.add_parser('list', help='lister les campagnes QA précédentes')
    listing.add_argument('project', nargs='?')

    show = actions.add_parser('show', help='afficher le rapport détaillé d’un audit QA')
    show.add_argument('run_id')

    pol = actions.add_parser('policy', help='activer ou désactiver bug-hunt et santé web sur un projet')
    pol.add_argument('project')
    pol.add_argument('--bug-hunt', choices=['on', 'off'], help='activer la passe dédiée bug-hunter sur chaque demande')
    pol.add_argument('--web-health', choices=['on', 'off'], help='activer le contrôle runtime Chromium automatique')

    auto = actions.add_parser('auto', help='configurer les audits QA périodiques post-merge')
    auto.add_argument('--on', action='store_true', help='activer la QA automatique post-merge')
    auto.add_argument('--off', action='store_true', help='désactiver la QA automatique post-merge')
    auto.add_argument('--min-merges', type=int, help='nombre minimal de commits/merges entre deux audits QA')
    auto.add_argument('--cooldown', type=int, help='délai minimal en secondes entre deux audits QA d’un même projet')
    auto.add_argument('--max-parallel', type=int, help='nombre maximal d’audits QA simultanés')
    auto.add_argument('--static-only', action='store_true', help='limiter la QA auto aux checks + crawl navigateur')
    auto.add_argument('--full', action='store_true', help='activer aussi l’agent qa-auditor en QA auto')
    auto.add_argument('--create-kanban', action='store_true', help='créer automatiquement les tickets de fix dans le Kanban')
    auto.add_argument('--no-create-kanban', action='store_true', help='ne pas créer automatiquement de tickets Kanban')
    auto.add_argument('--projects', help='liste de projets séparés par des virgules (vide = tous)')


def dispatch(factory, args):
    if args.qa_command == 'run':
        return qa.run_audit(
            factory,
            args.project,
            rev=args.rev,
            static_only=args.static_only,
            explore=not args.no_explore,
            create_jobs=args.create_jobs,
            create_kanban=args.create_kanban,
            create_issues=args.create_issues,
        )
    if args.qa_command == 'list':
        return qa.list_runs(factory.store, args.project)
    if args.qa_command == 'show':
        return qa.show_run(factory.store, args.run_id)
    if args.qa_command == 'auto':
        enabled = True if args.on else (False if args.off else None)
        static_only = True if args.static_only else (False if args.full else None)
        create_kanban = True if args.create_kanban else (False if args.no_create_kanban else None)
        return qa.auto_policy(
            factory.store,
            enabled=enabled,
            min_merges=args.min_merges,
            cooldown_seconds=args.cooldown,
            max_parallel=args.max_parallel,
            static_only=static_only,
            create_kanban=create_kanban,
            projects=args.projects,
        )
    bh = None if args.bug_hunt is None else (args.bug_hunt == 'on')
    wh = None if args.web_health is None else (args.web_health == 'on')
    return qa.policy(factory.store, args.project, enable_bug_hunt=bh, enable_web_health=wh)
