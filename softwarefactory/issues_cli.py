from pathlib import Path

from . import issues
from .storage import FactoryError


def commands(parent):
    cmd = parent.add_parser(
        'issues',
        help='importer les issues GitHub dans SoftwareFactory et publier les PR de revue',
    )
    sub = cmd.add_subparsers(dest='issues_command', required=True)

    pol = sub.add_parser('policy', help='consulter ou configurer l’import d’issues GitHub par projet')
    pol.add_argument('project', nargs='?', help='nom du projet (ou ".") ; vide = tous les projets')
    toggle = pol.add_mutually_exclusive_group()
    toggle.add_argument('--on', action='store_true', help='activer la veille automatique des issues')
    toggle.add_argument('--off', action='store_true', help='désactiver la veille automatique des issues')
    label_group = pol.add_mutually_exclusive_group()
    label_group.add_argument('--label', help='label GitHub requis (ex: sf ou ready)')
    label_group.add_argument('--no-label', action='store_true', help='importer toutes les issues ouvertes sans label')
    comment_group = pol.add_mutually_exclusive_group()
    comment_group.add_argument('--comment-on-pr', action='store_true', help='commenter l’issue à l’ouverture de la PR')
    comment_group.add_argument('--no-comment', action='store_true', help='ne pas commenter l’issue GitHub')
    pol.add_argument('--target', choices=list(issues.TARGET_STATUSES), help='colonne Kanban cible (todo ou ideas)')
    pol.add_argument('--interval', type=int, help='intervalle minimum entre deux interrogations GitHub (secondes)')
    pol.add_argument('--max-per-sync', type=int, help='nombre maximal de nouvelles issues importées par passage')

    sync = sub.add_parser('sync', help='interroger immédiatement les issues GitHub et lancer les tâches')
    sync.add_argument('project', nargs='?', help='nom du projet (ou ".") ; vide = tous les projets activés')
    sync.add_argument('--force', action='store_true', help='ignorer le délai entre deux interrogations')
    sync.add_argument('--no-launch', action='store_true', help='importer sans lancer immédiatement les workers')
    sync.add_argument('--file', type=Path, help='fichier kanban.json cible')

    lst = sub.add_parser('list', help='lister les issues GitHub déjà suivies par SoftwareFactory')
    lst.add_argument('project', nargs='?', help='filtrer par projet')
    lst.add_argument('--limit', type=int, default=50, help='nombre maximal de résultats')


def dispatch(factory, args):
    if args.command != 'issues':
        return None
    store = factory.store
    sub = args.issues_command
    if sub == 'policy':
        updating = any((
            args.on,
            args.off,
            args.label is not None,
            args.no_label,
            args.comment_on_pr,
            args.no_comment,
            args.target is not None,
            args.interval is not None,
            args.max_per_sync is not None,
        ))
        if not updating:
            return issues.policy(store, args.project)
        if not args.project:
            raise FactoryError('Préciser un nom de projet (ou ".") pour modifier la politique issues.')
        enabled = True if args.on else (False if args.off else None)
        label = '' if args.no_label else args.label
        comment_on_pr = True if args.comment_on_pr else (False if args.no_comment else None)
        return issues.set_policy(
            store,
            args.project,
            enabled=enabled,
            label=label,
            comment_on_pr=comment_on_pr,
            poll_interval_seconds=args.interval,
            target_status=args.target,
            max_per_sync=args.max_per_sync,
        )
    if sub == 'sync':
        return issues.sync_now(
            factory,
            project=args.project,
            force=bool(args.force or args.project),
            launch=not args.no_launch,
            kanban_file=args.file,
        )
    if sub == 'list':
        return {'issues': issues.list_issues(store, project=args.project, limit=args.limit)}
    raise FactoryError(f'sous-commande issues inconnue : {sub}')
