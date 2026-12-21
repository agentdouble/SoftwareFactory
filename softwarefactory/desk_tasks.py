import fcntl
import json
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from . import merge_queue, pause, providers, pull_inbox, usage
from .engine import Factory
from .monitor import lock_held
from .process import git
from .storage import FactoryError
from .time_budget import deadline_for


def _handle_sigterm(_signum, _frame):
    raise KeyboardInterrupt()


def launch(store, action, *args):
    command = [sys.executable, '-m', 'softwarefactory.desk_tasks', str(store.home), action, *map(str, args)]
    return subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def discuss(store, key):
    root = store.directory(key)
    with (root / 'conversation.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        events = store.events(key)
        answered = {json.loads(e['detail'])['reply_to'] for e in events if e['kind'] == 'chat_reply'}
        for event in events:
            if event['kind'] != 'chat_user' or event['seq'] in answered:
                continue
            job = store.job(key)
            profile = job['profile']
            context = dict(
                request=job['request'],
                state=job['state'],
                plan=job['plan'],
                feedback=job['feedback'],
                job_pr=store.job_pr(key),
                prs=store.task_prs(key),
            )
            history = [
                e['detail'] if e['kind'] == 'chat_user' else json.loads(e['detail'])['text']
                for e in store.events(key)
                if e['kind'] in ('chat_user', 'chat_reply')
                and (
                    e['seq'] < event['seq']
                    or (e['kind'] == 'chat_reply' and json.loads(e['detail'])['reply_to'] < event['seq'])
                )
            ]
            prompt = (
                'Tu es le coordinateur SoftwareFactory. Réponds en français à la question de suivi sur cette demande. '
                'Consulte le dépôt si utile. Le contrôleur applique les modifications par une nouvelle demande '
                'et traite séparément les confirmations de fusion. Ne prétends jamais les avoir exécutées.\n'
                + json.dumps(context, ensure_ascii=False)
                + '\n'
                + '\n'.join(history[-12:])
                + '\n'
                + event['detail']
            )
            try:
                bare = root / 'objects.git'
                source = bare if bare.exists() else job['profile']['repo']
                sha = job['candidate'] or job['base']
                with tempfile.TemporaryDirectory(prefix='sfactory-chat-') as tmp:
                    tree = Path(tmp)
                    git(tree, 'init', '--quiet')
                    git(tree, 'fetch', '--no-tags', source, sha)
                    git(tree, 'checkout', '--detach', sha)
                    config = providers.for_role(profile, 'conversation')
                    chat_out = root / f"chat-{event['seq']}"
                    chat_status = 'done'
                    try:
                        response = providers.adapter(profile, 'conversation').invoke(
                            'conversation',
                            prompt,
                            tree,
                            chat_out,
                            deadline_for(profile),
                            lock.fileno(),
                            config['model'],
                        )
                    except Exception:
                        chat_status = 'error'
                        raise
                    finally:
                        usage.record_from_log(
                            store,
                            chat_out / 'agent.log',
                            scope='chat',
                            job_id=key,
                            project=job['project'],
                            role='conversation',
                            provider=config['provider'],
                            model=config['model'] or '',
                            effort=config['effort'],
                            status=chat_status,
                        )
            except Exception as exc:
                response = f'Réponse indisponible · {exc}'
            store.record(
                key, 'chat_reply', json.dumps(dict(reply_to=event['seq'], text=response), ensure_ascii=False)
            )


def main(home, action, *args):
    if __name__ == '__main__':
        signal.signal(signal.SIGTERM, _handle_sigterm)
    factory = Factory(home)
    interrupted = False
    if action == 'run':
        from . import kanban
        from .storage import Busy

        try:
            job = factory.store.job(args[0])
            if not pause.is_paused(
                factory.store,
                job['project'],
                repo=(job.get('profile') or {}).get('repo'),
                job_id=args[0],
            ):
                factory.run(args[0])
        except (Busy, FactoryError):
            pass
        except KeyboardInterrupt:
            interrupted = True
        finally:
            if not interrupted:
                kanban.dispatch_next(factory)
    elif action == 'chat':
        discuss(factory.store, args[0])
    elif action == 'merge':
        from . import kanban

        repo, slug = args
        processed = 0
        try:
            processed = merge_queue.drain(
                factory.store,
                slug,
                lambda row, fd: pull_inbox.merge(factory.store, repo, row, fd),
                max_items=1,
            )
        except KeyboardInterrupt:
            interrupted = True
        finally:
            if not interrupted:
                dispatch_result = kanban.dispatch_next(factory)
                raw_launched = (
                    dispatch_result.get('merges_launched')
                    if isinstance(dispatch_result, dict)
                    else ()
                )
                launched_slugs = {str(item).casefold() for item in (raw_launched or ())}
                if (
                    processed > 0
                    and slug.casefold() not in launched_slugs
                    and merge_queue.has_pending(factory.store, slug)
                    and not lock_held(merge_queue.directory(factory.store, slug) / 'lock')
                ):
                    launch(factory.store, 'merge', repo, slug)
    elif action == 'ideas':
        from . import full_auto, ideas, kanban
        from .storage import Busy

        try:
            if not pause.is_paused(factory.store, args[0]):
                ideas.generate(factory, args[0])
        except (Busy, FactoryError):
            pass
        except KeyboardInterrupt:
            interrupted = True
        finally:
            if not interrupted and full_auto.is_enabled(factory.store, args[0]):
                kanban.dispatch_next(factory)
    elif action == 'refine_idea':
        from . import ideas, kanban
        from .storage import Busy

        try:
            ideas.refine_ticket(factory, args[0])
        except (Busy, FactoryError):
            pass
        except KeyboardInterrupt:
            interrupted = True
        finally:
            if not interrupted:
                kanban.dispatch_next(factory)
    elif action == 'qa':
        from . import kanban, qa
        from .storage import Busy

        created = False
        try:
            project = args[0]
            opts = {}
            if len(args) > 1 and args[1]:
                try:
                    parsed = json.loads(args[1])
                    if isinstance(parsed, dict):
                        opts = parsed
                except ValueError:
                    opts = {}
            if not pause.is_paused(factory.store, project):
                report = qa.run_audit(
                    factory,
                    project,
                    rev=opts.get('rev'),
                    static_only=bool(opts.get('static_only', False)),
                    explore=bool(opts.get('explore', True)),
                    create_jobs=bool(opts.get('create_jobs', False)),
                    create_kanban=bool(opts.get('create_kanban', False)),
                    create_issues=bool(opts.get('create_issues', False)),
                )
                created = bool(report.get('created_jobs') or report.get('kanban_tickets'))
        except (Busy, FactoryError):
            pass
        except KeyboardInterrupt:
            interrupted = True
        finally:
            if not interrupted and created:
                kanban.dispatch_next(factory)
    elif action == 'publish_pr':
        from . import kanban, task_prs

        try:
            job = factory.store.job(args[0])
            if not pause.is_paused(
                factory.store,
                job['project'],
                repo=(job.get('profile') or {}).get('repo'),
                job_id=args[0],
            ):
                task_prs.publish_pending(factory.store, args[0])
        except (FactoryError, OSError, ValueError):
            pass
        except KeyboardInterrupt:
            interrupted = True
        finally:
            if not interrupted:
                try:
                    kanban.sync_job(factory.store, args[0])
                except Exception:
                    pass
    elif action == 'unblock':
        from . import kanban, unblocker
        from .storage import Busy

        try:
            target_job = args[0] if args and args[0] else None
            opts = {}
            if len(args) > 1 and args[1]:
                try:
                    parsed = json.loads(args[1])
                    if isinstance(parsed, dict):
                        opts = parsed
                except ValueError:
                    opts = {}
            if target_job:
                try:
                    job = factory.store.job(target_job)
                except FactoryError:
                    job = None
                if job is not None and pause.is_paused(
                    factory.store,
                    job['project'],
                    repo=(job.get('profile') or {}).get('repo'),
                    job_id=target_job,
                ):
                    return
            elif pause.is_all_paused(factory.store):
                return
            unblocker.run(
                factory,
                job_id=target_job,
                force=bool(opts.get('force', False)),
                auto_fix_sf=False if opts.get('no_auto_fix_sf') else None,
                dispatch=False,
            )
        except (Busy, FactoryError):
            pass
        except KeyboardInterrupt:
            interrupted = True
        finally:
            if not interrupted:
                kanban.dispatch_next(factory)


if __name__ == '__main__':
    main(*sys.argv[1:])
