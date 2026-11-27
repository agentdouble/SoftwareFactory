import shlex

from . import bugs
from .agents import CATEGORIES, SEVERITIES
from .progress import run_with_progress


def commands(subparsers):
    bug = subparsers.add_parser('bug', help='signaler, suivre et mesurer la détection de bugs')
    actions = bug.add_subparsers(dest='bug_command', required=True)

    report = actions.add_parser('report', help='signaler un bug (échappé par défaut) et lancer sa correction')
    report.add_argument('project')
    report.add_argument('title')
    report.add_argument('--observed', default='', help='symptôme observé')
    report.add_argument('--expected', default='', help='comportement attendu')
    report.add_argument('--severity', choices=list(SEVERITIES), default='high')
    report.add_argument('--category', choices=list(CATEGORIES), default='logic')
    report.add_argument('--file', default='', help='fichier ou zone concernée')
    report.add_argument('--reproduction', default='', help='étapes de reproduction')
    report.add_argument('--repro', help='commande shell de reproduction exécutable dans le sandbox')
    report.add_argument('--guardrail', default='', help='règle durable pour éviter cette classe de bugs')
    report.add_argument('--caught', action='store_true', help='enregistrer comme bug déjà attrapé en interne (non échappé)')
    report.add_argument('--no-verify-repro', action='store_true', help='ne pas exécuter --repro avant la soumission')
    report.add_argument('--no-job', action='store_true', help='enregistrer le bug sans créer de demande de correction')
    report.add_argument('--run', action='store_true', help='exécuter immédiatement la demande de correction')

    listing = actions.add_parser('list', help='lister les bugs enregistrés')
    listing.add_argument('project', nargs='?')
    listing.add_argument('--status', choices=[*bugs.BUG_STATUSES, 'all'], default='open')

    resolve = actions.add_parser('resolve', help='clore un bug et enregistrer un garde-fou durable')
    resolve.add_argument('bug_id')
    resolve.add_argument('--status', choices=['fixed', 'wontfix'], default='fixed')
    resolve.add_argument('--guardrail', help='garde-fou mémorisé pour les futures demandes du projet')

    m = actions.add_parser('metrics', help='mesurer le taux de détection de bugs et la fiabilité des tests')
    m.add_argument('project', nargs='?')

    top_metrics = subparsers.add_parser('metrics', help='mesurer la qualité et la détection de bugs')
    top_metrics.add_argument('project', nargs='?')


def dispatch(factory, args):
    if args.command == 'metrics':
        return bugs.metrics(factory.store, args.project)
    if args.bug_command == 'report':
        repro_cmd = shlex.split(args.repro) if args.repro else None
        result = bugs.report_bug(
            factory,
            args.project,
            args.title,
            observed=args.observed,
            expected=args.expected,
            severity=args.severity,
            category=args.category,
            file=args.file,
            reproduction=args.reproduction,
            repro_command=repro_cmd,
            escaped=not args.caught,
            guardrail=args.guardrail,
            verify_repro_on_base=not args.no_verify_repro,
            submit_job=not args.no_job,
            run_job=False,
        )
        if args.run and result.get('job_id'):
            result['job'] = run_with_progress(factory, result['job_id'])
            result['bug'] = bugs.get_bug(factory.store, result['bug']['id'])
        return result
    if args.bug_command == 'list':
        return bugs.list_bugs(factory.store, args.project, status=args.status)
    if args.bug_command == 'resolve':
        return bugs.resolve_bug(factory.store, args.bug_id, status=args.status, guardrail=args.guardrail)
    return bugs.metrics(factory.store, args.project)
