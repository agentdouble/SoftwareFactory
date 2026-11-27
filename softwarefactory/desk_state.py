import json
import re
import uuid

from . import desk_tasks, merge_queue, providers
from .github import origin
from .monitor import controller_present
from .storage import FactoryError
from .terminal import STATES
from .time_budget import can_resume_timeout


class Desk:
    def __init__(self, factory, repo):
        self.factory, self.store, self.repo = factory, factory.store, repo
        self.projects = self.store.projects_for_repo(repo)
        name = re.sub(r'[^A-Za-z0-9._-]+', '-', repo.name).strip('-._')[:80] or 'projet'
        self.project = self.projects[0] if self.projects else name
        self.slug = origin(repo)[1]
        self.prs = []
        self.queue = merge_queue.entries(self.store, self.slug) if self.slug else []
        self.job = None
        self.choose(self.project)
        if self.slug and any(r['state'] in ('queued', 'working') for r in self.queue):
            desk_tasks.launch(self.store, 'merge', repo, self.slug)

    def jobs(self):
        with self.store.connection() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT id, request, state FROM jobs WHERE project=? AND json_extract(profile,'$.repo')=? ORDER BY rowid DESC",
                    (self.project, str(self.repo)),
                )
            ]

    def choose(self, name):
        self.project = name
        active = ('queued', 'running', 'retry', 'clarify', 'design_resume', 'verify_resume')
        self.job = next((j['id'] for j in self.jobs() if j['state'] in active), None)

    def message(self, text):
        if self.job:
            job = self.store.job(self.job)
            if job['state'] == 'clarify':
                self.factory.answer(self.job, text)
                desk_tasks.launch(self.store, 'run', self.job)
            else:
                self.store.record(self.job, 'chat_user', text)
                desk_tasks.launch(self.store, 'chat', self.job)
            return
        if self.project not in self.store.projects_for_repo(self.repo):
            self.factory.register(self.project, self.repo, replace=False)
            self.projects = self.store.projects_for_repo(self.repo)
        self.job = self.factory.submit(self.project, text, 'manual:' + uuid.uuid4().hex)
        desk_tasks.launch(self.store, 'run', self.job)

    def resume(self, feedback=''):
        job = self.store.job(self.job) if self.job else None
        if not job:
            raise FactoryError('Aucune exécution à reprendre.')
        if job['state'] == 'failed' and not can_resume_timeout(job):
            self.factory.resume(self.job, feedback)
        elif (job['state'] not in ('queued', 'running', 'retry', 'design_resume', 'verify_resume')
              and not can_resume_timeout(job)):
            raise FactoryError('Aucune exécution à reprendre.')
        if not controller_present(self.store.home, self.job):
            desk_tasks.launch(self.store, 'run', self.job)

    def enqueue(self, prs, mode):
        reviewer = providers.role_config(self.store, 'reviewer')
        merge_queue.enqueue(
            self.store,
            self.slug,
            prs,
            mode,
            reviewer['provider'],
            self.project,
            effort=reviewer['effort'],
            model=reviewer['model'],
        )
        self.queue = merge_queue.entries(self.store, self.slug)
        desk_tasks.launch(self.store, 'merge', self.repo, self.slug)

    def transcript(self):
        if not self.job:
            return '', 'Nouvelle demande'
        job = self.store.job(self.job)
        lines = ['Toi · ' + job['request']]
        for event in self.store.events(self.job):
            kind, detail = event['kind'], event['detail']
            if kind == 'question':
                lines.append('Coordinateur · ' + detail)
            elif kind in ('answer', 'chat_user'):
                lines.append('Toi · ' + detail)
            elif kind == 'chat_reply':
                lines.append('Coordinateur · ' + json.loads(detail)['text'])
            elif kind == 'planned' and job['plan']:
                lines.append('Coordinateur · ' + '\n'.join(job['plan'].get('criteria', [])))
            elif kind == 'resumed':
                lines.append('Reprise · ' + detail)
            elif kind == 'verified':
                lines.append('Candidat vérifié · ' + detail[:8])
        if job['state'] == 'failed' and job['feedback']:
            lines.append('Échec · ' + job['feedback'])
        return '\n\n'.join(lines), STATES.get(job['state'], job['state'])

    def agent_files(self):
        logs = list(merge_queue.directory(self.store, self.slug).glob('pr-*/*/agent.log')) if self.slug else []
        if self.job:
            root = self.store.directory(self.job)
            for pattern in (
                'attempt-*/*/agent.log',
                'attempt-*/design/review-*/agent.log',
                'pr-*/design/review-*/agent.log',
                'chat-*/agent.log',
            ):
                logs.extend(root.glob(pattern))
        return sorted(logs, key=lambda p: p.stat().st_mtime, reverse=True)


def agent_name(log):
    name, parent = log.parent.name, log.parent.parent.name
    if parent.startswith('pr-'):
        return 'Fusion · PR #' + parent[3:]
    if name.startswith('chat-'):
        return 'Conversation · ' + name[5:]
    attempt = next((p.name.split('-')[1] for p in log.parents if p.name.startswith('attempt-')), '')
    return name + (f' · tentative {attempt}' if attempt else '')


def agent_text(log):
    message = log.with_name('message.txt')
    path = message if message.is_file() else log
    with path.open('rb') as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - 12000))
        data = stream.read().decode(errors='replace')
    return ''.join(c if c.isprintable() or c in '\n\t' else ' ' for c in data)
