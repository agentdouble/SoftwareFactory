import fcntl
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from . import merge_queue, providers, pull_inbox
from .engine import Factory
from .process import git
from .time_budget import deadline_for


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
                    response = providers.adapter(profile, 'conversation').invoke(
                        'conversation',
                        prompt,
                        tree,
                        root / f"chat-{event['seq']}",
                        deadline_for(profile),
                        lock.fileno(),
                        config['model'],
                    )
            except Exception as exc:
                response = f'Réponse indisponible · {exc}'
            store.record(
                key, 'chat_reply', json.dumps(dict(reply_to=event['seq'], text=response), ensure_ascii=False)
            )


def main(home, action, *args):
    factory = Factory(home)
    if action == 'run':
        from . import kanban
        from .storage import Busy

        try:
            factory.run(args[0])
        except Busy:
            pass
        finally:
            kanban.dispatch_next(factory)
    elif action == 'chat':
        discuss(factory.store, args[0])
    elif action == 'merge':
        from . import kanban

        repo, slug = args
        try:
            merge_queue.drain(factory.store, slug, lambda row, fd: pull_inbox.merge(factory.store, repo, row, fd))
        finally:
            kanban.dispatch_next(factory)
    elif action == 'ideas':
        from . import ideas
        from .storage import Busy

        try:
            ideas.generate(factory, args[0])
        except Busy:
            pass
    elif action == 'qa':
        from . import qa

        qa.run_audit(factory, args[0], create_jobs=False)
    elif action == 'unblock':
        from . import kanban, unblocker
        from .storage import Busy

        try:
            unblocker.run(factory, job_id=args[0] if args else None, dispatch=False)
        except Busy:
            pass
        finally:
            kanban.dispatch_next(factory)


if __name__ == '__main__':
    main(*sys.argv[1:])
