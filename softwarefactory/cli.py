import argparse
import json
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import (
    allocation_cli,
    auto_merge_cli,
    bug_cli,
    full_auto_cli,
    ideas_cli,
    issues_cli,
    kanban_cli,
    kanban_launchd,
    pause,
    pause_cli,
    providers,
    qa_cli,
    rpc,
    unblock_cli,
)
from .branches import DEV
from .dashboard import PORT, serve
from .design import cli as design_cli
from .engine import Factory
from .github import deliver
from .pr_verification import verify_pull_requests
from .process import git
from .progress import run_with_progress
from .storage import Busy, FactoryError
from .terminal import follow
from .welcome import welcome


def parser():
    root = argparse.ArgumentParser(prog='sf', description="Coordination d'agents de développement")
    root.add_argument('--home', help='répertoire de travail persistant')
    commands = root.add_subparsers(dest='command')
    design_cli.commands(commands)
    kanban_cli.commands(commands)
    ideas_cli.commands(commands)
    issues_cli.commands(commands)
    unblock_cli.commands(commands)
    pause_cli.commands(commands)
    auto_merge_cli.commands(commands)
    full_auto_cli.commands(commands)
    allocation_cli.commands(commands)
    bug_cli.commands(commands)
    qa_cli.commands(commands)
    rpc.commands(commands)
    stop_cmd = commands.add_parser('stop', help='arrêter le service SoftwareFactory et tous les workers actifs')
    stop_cmd.add_argument('--no-kill', action='store_true', help='décharger le LaunchAgent sans interrompre les workers en cours')
    launch_cmd = commands.add_parser('launch', aliases=['start'], help='démarrer le service SoftwareFactory')
    launch_cmd.add_argument('--file', type=Path, help='fichier kanban.json de Mimpli (si installation nécessaire)')
    launch_cmd.add_argument('--no-kickstart', action='store_true', help='charger le LaunchAgent sans déclencher une synchro immédiate')
    init = commands.add_parser('init', help='enregistrer un dépôt et ses vérifications')
    init.add_argument('project')
    init.add_argument('--repo', default='.')
    init.add_argument('--branch', help=f'branche cible du projet ({DEV} par défaut ; ex. sf ; prod/main interdites)')
    init.add_argument('--check', action='append', default=[], help='imposer une commande de test (sinon choisie par le coordinateur), répétable')
    init.add_argument('--protect', action='append', default=[], help='chemin hors du périmètre des workers')
    init.add_argument('--parallel', type=int, default=2)
    init.add_argument('--attempts', type=int, default=2)
    init.add_argument('--timeout', type=int, help='limite de durée en secondes (par défaut, durée illimitée)')
    init.add_argument('--max-tasks', type=int, default=6)
    init.add_argument('--model', help='modèle du moteur sélectionné dans /settings')
    init.add_argument('--bug-hunt', action='store_true', help='activer une passe dédiée de chasse aux bugs avec reproduction sandbox')
    init.add_argument('--no-web-health', action='store_true', help='désactiver le contrôle runtime Chromium automatique')
    submit = commands.add_parser('submit', help='enregistrer une demande ou la traiter immédiatement')
    submit.add_argument('project')
    submit.add_argument('request')
    submit.add_argument('--source', help='identifiant stable pour le rejeu')
    submit.add_argument('--case', help='signature commune de reproduction pour grouper les demandes en file')
    submit.add_argument('--run', action='store_true')
    orch = commands.add_parser('import-orch', help='importer une tâche Orchestre par identifiant')
    orch.add_argument('project')
    orch.add_argument('task')
    orch.add_argument('--plan', type=Path, default=Path.home() / 'lab/orch/orchestre.yaml')
    run = commands.add_parser('run', help='traiter ou reprendre une demande')
    run.add_argument('job')
    run.add_argument('--resume', action='store_true', help='reprendre une demande en échec')
    resume = commands.add_parser('resume', help='reprendre une demande en échec ou interrompue')
    resume.add_argument('job')
    resume.add_argument('--feedback', default='', help='consigne supplémentaire pour relancer les workers')
    revise = commands.add_parser('revise', help='demander une modification sur une demande ou une PR')
    revise.add_argument('target', help='identifiant de demande ou numéro de PR (ex: #12)')
    revise.add_argument('feedback', help='modification demandée')
    revise.add_argument('--project', help='nom du projet si plusieurs dépôts partagent le même numéro de PR')
    revise.add_argument('--no-run', action='store_true', help='enregistrer la révision sans lancer immédiatement')
    status = commands.add_parser('status', help='consulter la file ou une demande et son historique')
    status.add_argument('job', nargs='?')
    memory = commands.add_parser('memory', help='consulter les parcours vérifiés du projet')
    memory.add_argument('project')
    watch = commands.add_parser('watch', help='voir les agents en direct dans le terminal')
    watch.add_argument('job', nargs='?')
    watch.add_argument('--web', action='store_true', help='ouvrir le tableau dans le navigateur')
    watch.add_argument('--port', type=int)
    watch.add_argument('--no-open', action='store_true', help='afficher le lien sans ouvrir le navigateur')
    answer = commands.add_parser('answer', help='répondre à la question du coordinateur')
    answer.add_argument('job')
    answer.add_argument('text')
    approve = commands.add_parser('approve', help='matérialiser le candidat vérifié sur une branche locale')
    approve.add_argument('job')
    approve.add_argument('sha')
    pr = commands.add_parser('pr', help='publier le candidat approuvé en PR draft ou retrouver sa PR')
    pr.add_argument('job')
    verify = commands.add_parser('verify-pr', help='rejouer les preuves sur le commit de fusion GitHub')
    verify.add_argument('job')
    verify.add_argument('--task')
    work = commands.add_parser('work', help='consommer les demandes persistées')
    work.add_argument('--once', action='store_true')
    work.add_argument('--interval', type=float, default=3)
    settings_cmd = commands.add_parser('settings', help='consulter ou régler le moteur, le modèle et l’effort par rôle')
    settings_cmd.add_argument('--role', choices=[*providers.ROLES, 'all'],
                              help='rôle à configurer : coordinator, worker, reviewer, bug-hunter, ideator, merger, unblocker ou all')
    settings_cmd.add_argument('--provider', choices=list(providers.ADAPTERS),
                              help='moteur à utiliser : codex, claude, agy ou agy2')
    settings_cmd.add_argument('--effort', help='niveau d’effort de raisonnement')
    model_group = settings_cmd.add_mutually_exclusive_group()
    model_group.add_argument('--model', help='modèle spécifique à utiliser')
    model_group.add_argument('--default-model', action='store_true', help='revenir au modèle par défaut du moteur')
    settings_cmd.add_argument('--list-models', nargs='?', const='all', choices=[*providers.ADAPTERS, 'all'],
                              help='lister les modèles détectés pour un moteur ou tous')
    return root


def import_orch(factory, args):
    import yaml
    plan = yaml.safe_load(args.plan.read_text()) or {}
    for project in plan.get('projects', []):
        if project.get('project_id') != args.project:
            continue
        for task in project.get('tasks', []):
            if task.get('id') == args.task:
                request = {'title': task.get('title'), 'request': task.get('source_request'),
                           'criteria': task.get('done_when', [])}
                if not request['title'] and not request['request']:
                    raise FactoryError('tâche sans demande')
                return factory.submit(args.project, json.dumps(request, ensure_ascii=False),
                                      'orch:' + args.project + '/' + args.task)
    raise FactoryError('tâche Orchestre introuvable')


def dispatch(factory, args):
    if args.command == 'design':
        return design_cli.dispatch(factory, args)
    if args.command == 'kanban':
        return kanban_cli.dispatch(factory, args)
    if args.command == 'ideas':
        return ideas_cli.dispatch(factory, args)
    if args.command == 'issues':
        return issues_cli.dispatch(factory, args)
    if args.command == 'unblock':
        return unblock_cli.dispatch(factory, args)
    if args.command in ('pause', 'unpause'):
        return pause_cli.dispatch(factory, args)
    if args.command == 'auto-merge':
        return auto_merge_cli.dispatch(factory, args)
    if args.command in ('full-auto', 'branch'):
        return full_auto_cli.dispatch(factory, args)
    if args.command == 'allocation':
        return allocation_cli.dispatch(factory, args)
    if args.command in ('bug', 'metrics'):
        return bug_cli.dispatch(factory, args)
    if args.command == 'qa':
        return qa_cli.dispatch(factory, args)
    if args.command == 'rpc':
        return rpc.dispatch(factory, args)
    if args.command == 'stop':
        return kanban_launchd.stop(factory.store, kill_processes=not args.no_kill)
    if args.command in ('launch', 'start'):
        return kanban_launchd.start(
            factory.store,
            kanban_file=args.file,
            kickstart=not args.no_kickstart,
        )
    if args.command == 'init':
        factory.register(args.project, args.repo, [shlex.split(c) for c in args.check], args.branch,
                         args.parallel, args.attempts, args.timeout, args.max_tasks, args.protect, args.model,
                         bug_hunt=args.bug_hunt, web_health=not args.no_web_health)
        return {'project': args.project}
    if args.command == 'submit':
        job = factory.submit(args.project, args.request, args.source or 'manual:' + uuid.uuid4().hex, args.case)
        return run_with_progress(factory, job) if args.run else {'id': job}
    if args.command == 'import-orch':
        return {'id': import_orch(factory, args)}
    if args.command == 'run':
        if args.resume:
            factory.resume(args.job)
        return run_with_progress(factory, args.job)
    if args.command == 'resume':
        factory.resume(args.job, args.feedback)
        return run_with_progress(factory, args.job)
    if args.command == 'revise':
        try:
            repo = git(Path.cwd(), 'rev-parse', '--show-toplevel')
        except FactoryError:
            repo = None
        job_id = factory.resolve_job(args.target, repo=repo, project=args.project)
        factory.revise(job_id, args.feedback)
        if args.no_run:
            return {'id': job_id, 'state': 'retry'}
        return run_with_progress(factory, job_id)
    if args.command == 'answer':
        factory.answer(args.job, args.text)
        return {'id': args.job, 'state': 'queued'}
    if args.command == 'pr':
        url = deliver(factory, args.job)
        with factory.store.claim(args.job) as lock_fd:
            results = verify_pull_requests(factory.store, factory.store.job(args.job), lock_fd)
        return {'url': url, 'pr_verifications': results}
    if args.command == 'verify-pr':
        with factory.store.claim(args.job) as lock_fd:
            results = verify_pull_requests(factory.store, factory.store.job(args.job), lock_fd, force=True, task=args.task)
        if not results:
            raise FactoryError('aucune PR éligible avec preuves pour cette demande et cette tâche')
        return {'state': 'verified' if all(r['state'] == 'passed' for r in results) else 'failed',
                'pr_verifications': results}
    if args.command == 'approve':
        return {'branch': factory.approve(args.job, args.sha), 'sha': args.sha}
    if args.command == 'memory':
        return factory.memory(args.project)
    if args.command == 'status':
        return factory.status(args.job) if args.job else factory.store.list()
    if args.command == 'watch':
        if args.web or args.no_open or args.port is not None:
            return serve(factory.store, args.job, PORT if args.port is None else args.port, sys.stdout.isatty() and not args.no_open)
        return follow(factory.store, args.job)
    if args.command == 'settings':
        updating = any((args.provider is not None, args.effort is not None, args.model is not None, args.default_model))
        if args.list_models is not None:
            if updating or args.role is not None:
                raise FactoryError('--list-models ne se combine pas avec une modification de réglage')
            targets = list(providers.ADAPTERS) if args.list_models == 'all' else [args.list_models]
            return {
                'models': {
                    name: [{'id': model_id, 'label': label} for model_id, label in providers.available_models(name)]
                    for name in targets
                }
            }
        if updating:
            role = None if args.role in (None, 'all') else args.role
            model = None if args.default_model else (providers._UNSET if args.model is None else args.model)
            if role is None:
                provider = args.provider or providers.current(factory.store)
                providers.select(factory.store, provider, args.effort, model, role=None)
            else:
                provider = args.provider or providers.role_config(factory.store, role)['provider']
                providers.select(factory.store, provider, args.effort, model, role=role)
        return {'roles': providers.role_preferences(factory.store)}
    if args.interval <= 0:
        raise FactoryError('--interval doit être positif')
    while True:
        for job in factory.store.list():
            if job['state'] in ('queued', 'running', 'retry', 'design_resume', 'verify_resume'):
                if pause.is_paused(factory.store, job['project'], job_id=job['id']):
                    continue
                try:
                    result = factory.run(job['id'])
                    print(json.dumps({'id': job['id'], 'state': result['state']}), flush=True)
                except Busy:
                    continue
        if args.once:
            return
        time.sleep(args.interval)


def main():
    root = parser()
    args = root.parse_args()
    try:
        if args.command is None:
            if sys.stdin.isatty() and sys.stdout.isatty():
                return welcome(Factory(args.home))
            root.print_help()
            return 0
        result = dispatch(Factory(args.home), args)
        if result is not None:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        read_only = (
            args.command == 'status'
            or (args.command == 'qa' and getattr(args, 'qa_command', None) == 'show')
            or (args.command == 'unblock' and getattr(args, 'unblock_command', None) == 'show')
        )
        if isinstance(result, dict) and result.get('state') in ('failed', 'inconclusive', 'question') and not read_only:
            return 1
        return 0
    except (FactoryError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
