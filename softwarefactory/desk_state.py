from pathlib import Path
import json
import re
import uuid

from . import allocation, auto_merge, branches, bugs, desk_tasks, full_auto, ideas, kanban_launchd, merge_queue, pause, providers, qa, unblocker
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
        if (
            self.slug
            and any(r['state'] in ('queued', 'working') for r in self.queue)
            and not pause.is_paused(self.store, self.project, repo=repo)
        ):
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
                if not self.is_paused():
                    desk_tasks.launch(self.store, 'run', self.job)
            else:
                self.store.record(self.job, 'chat_user', text)
                desk_tasks.launch(self.store, 'chat', self.job)
            return
        if self.project not in self.store.projects_for_repo(self.repo):
            self.ensure_registered()
        self.job = self.factory.submit(self.project, text, 'manual:' + uuid.uuid4().hex)
        if not self.is_paused():
            desk_tasks.launch(self.store, 'run', self.job)

    def ensure_registered(self):
        resolved = self.repo.resolve()
        if self.project in self.store.projects_for_repo(self.repo) or self.project in self.store.projects_for_repo(resolved):
            return
        try:
            existing = self.store.profile(self.project)
        except FactoryError:
            existing = None
        if existing is not None:
            old_repo = str(existing.get('repo') or '').strip()
            old_origin = str(existing.get('github_origin') or '').strip().casefold()
            cur_origin = str(self.slug or '').strip().casefold()
            same_origin = (not old_origin and not cur_origin) or (old_origin and old_origin == cur_origin)
            if old_repo and not Path(old_repo).is_dir() and same_origin:
                updated = dict(existing, repo=str(self.repo.resolve()))
                if self.slug:
                    updated['github_origin'] = self.slug
                self.store.register(self.project, updated, replace=True)
                self.projects = self.store.projects_for_repo(self.repo)
                return
        self.factory.register(self.project, self.repo, replace=False)
        self.projects = self.store.projects_for_repo(self.repo)

    def report_bug(self, description):
        text = description.strip()
        if not text:
            raise FactoryError('Décrire le bug après /bug, par exemple /bug Le filtre se réinitialise au reload.')
        self.ensure_registered()
        result = bugs.report_bug(self.factory, self.project, text, observed=text, escaped=True, submit_job=True)
        self.job = result['job_id']
        if not self.is_paused():
            desk_tasks.launch(self.store, 'run', self.job)
        return result['bug']

    def start_qa(self):
        self.ensure_registered()
        pause.ensure_not_paused(self.store, self.project, repo=self.repo)
        desk_tasks.launch(self.store, 'qa', self.project)

    def pause_info(self):
        return pause.pause_info(self.store, self.project, repo=self.repo)

    def pause_status(self):
        return pause.status(self.store)

    def is_paused(self):
        return pause.is_paused(self.store, self.project, repo=self.repo)

    def pause_project(self, reason='', *, stop=True):
        self.ensure_registered()
        return pause.pause_project(self.factory, self.project, reason=reason, stop=stop)

    def unpause_project(self, *, dispatch=True):
        return pause.unpause_project(self.factory, self.project, dispatch=dispatch)

    def pause_all(self, reason='', *, stop=True):
        return pause.pause_all(self.factory, reason=reason, stop=stop)

    def unpause_all(self, *, dispatch=True):
        return pause.unpause_all(self.factory, dispatch=dispatch)

    def service_status(self):
        return kanban_launchd.service_status(self.store)

    def stop_service(self, *, kill_processes=True):
        return kanban_launchd.stop(self.store, kill_processes=kill_processes)

    def launch_service(self, *, kickstart=True):
        return kanban_launchd.start(self.store, kickstart=kickstart)

    def auto_merge_status(self):
        return auto_merge.status(self.store)

    def auto_merge_info(self):
        return auto_merge.info(self.store, self.project, repo=self.repo)

    def is_auto_merge(self):
        return auto_merge.is_enabled(self.store, self.project, repo=self.repo)

    def enable_auto_merge_project(self, *, dispatch=True):
        self.ensure_registered()
        return auto_merge.enable_project(self.factory, self.project, dispatch=dispatch)

    def disable_auto_merge_project(self):
        return auto_merge.disable_project(self.factory, self.project)

    def enable_auto_merge_all(self, *, dispatch=True):
        return auto_merge.enable_all(self.factory, dispatch=dispatch)

    def disable_auto_merge_all(self):
        return auto_merge.disable_all(self.factory, clear_projects=False)

    def target_branch(self):
        try:
            profile = self.store.profile(self.project)
        except FactoryError:
            return branches.DEV
        return str(profile.get('branch') or branches.DEV)

    def set_target_branch(self, branch):
        self.ensure_registered()
        return branches.set_project_branch(self.store, self.project, branch)

    def is_full_auto(self):
        return full_auto.is_enabled(self.store, self.project, repo=self.repo)

    def enable_full_auto_project(self, *, dispatch=True):
        self.ensure_registered()
        return full_auto.enable_project(self.factory, self.project, dispatch=dispatch)

    def disable_full_auto_project(self):
        return full_auto.disable_project(self.factory, self.project)

    def ideas_policy(self):
        try:
            return ideas.policy(self.store, self.project)
        except FactoryError:
            return {
                'project': self.project,
                'enabled': False,
                'max_ideas': ideas.DEFAULT_MAX_IDEAS,
                'guidance': '',
            }

    def save_ideas_policy(self, *, enabled=None, max_ideas=None, guidance=None):
        self.ensure_registered()
        return ideas.policy(
            self.store,
            self.project,
            enabled=enabled,
            max_ideas=max_ideas,
            guidance=guidance,
        )

    def start_ideas(self):
        self.ensure_registered()
        pause.ensure_not_paused(self.store, self.project, repo=self.repo)
        desk_tasks.launch(self.store, 'ideas', self.project)

    def unblock_policy(self):
        return unblocker.policy(self.store)

    def save_unblock_policy(self, *, enabled=None, auto_fix_sf=None, max_attempts_per_job=None, max_parallel=None):
        return unblocker.policy(
            self.store,
            enabled=enabled,
            auto_fix_sf=auto_fix_sf,
            max_attempts_per_job=max_attempts_per_job,
            max_parallel=max_parallel,
        )

    def allocation_config(self):
        return allocation.current(self.store)

    def allocation_usage(self):
        return allocation.live_usage(self.store)

    def save_allocation(self, *, tasks=None, tasks_per_project=None, workers=None, unblockers=None, dispatch=True):
        return allocation.configure(
            self.store,
            tasks=tasks,
            tasks_per_project=tasks_per_project,
            workers=workers,
            unblockers=unblockers,
            factory=self.factory,
            dispatch=dispatch,
        )

    def start_unblock(self, job_id=None):
        target = job_id
        if target is None and self.job:
            try:
                job = self.store.job(self.job)
                if job['state'] == 'failed' or (job['state'] == 'running' and not controller_present(self.store.home, self.job)):
                    target = self.job
            except FactoryError:
                target = None
        if target:
            desk_tasks.launch(self.store, 'unblock', target)
        else:
            desk_tasks.launch(self.store, 'unblock')
        return target

    def recent_unblock_runs(self):
        return unblocker.list_runs(self.store, limit=5)

    def qa_summary(self):
        runs = qa.list_runs(self.store, self.project)
        stats = bugs.metrics(self.store, self.project)
        rate = stats['bugs']['detection_rate']
        rate_str = f'{rate}%' if rate is not None else 'n/a'
        latest = f" · dernier QA: {runs[0]['state']} ({runs[0]['summary'][:60]})" if runs else ''
        return f"QA lancé sur {self.project} · détection bugs: {rate_str} · parcours mémoire: {stats['project_memory_journeys']}{latest}"

    def resume(self, feedback=''):
        pause.ensure_not_paused(self.store, self.project, repo=self.repo)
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

    def tracked_pr_numbers(self):
        numbers = []
        seen = set()
        for row in self.jobs():
            for num in self.store.job_pr_numbers(row['id']):
                if num not in seen:
                    seen.add(num)
                    numbers.append(num)
        return numbers

    def revise(self, raw_text):
        text = str(raw_text or '').strip()
        if not text:
            raise FactoryError('Décrire la modification après /modifier, par exemple /modifier #12 Aligner le bouton.')
        match = re.match(r'^#(\d+)(?:\s+(.*))?$', text, re.S)
        if match:
            pr_number, feedback = match[1], (match[2] or '').strip()
            if not feedback:
                raise FactoryError(f'Décrire la modification pour la PR #{pr_number}.')
            job_id = self.factory.resolve_job('#' + pr_number, repo=self.repo, project=self.project)
        else:
            if not self.job:
                raise FactoryError('Sélectionner une demande avec /demandes ou préciser #PR, ex. /modifier #12 …')
            job_id, feedback = self.job, text
        self.factory.revise(job_id, feedback)
        self.job = job_id
        if not self.is_paused() and not controller_present(self.store.home, job_id):
            desk_tasks.launch(self.store, 'run', job_id)
        return job_id, feedback

    def enqueue(self, prs, mode):
        merger = providers.role_config(self.store, 'merger')
        merge_queue.enqueue(
            self.store,
            self.slug,
            prs,
            mode,
            merger['provider'],
            self.project,
            effort=merger['effort'],
            model=merger['model'],
        )
        self.queue = merge_queue.entries(self.store, self.slug)
        if not self.is_paused():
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
            elif kind == 'paused':
                lines.append('Pause · ' + detail)
            elif kind == 'revision_requested':
                lines.append('Modification · ' + detail)
            elif kind == 'web_health':
                row = json.loads(detail)
                if row.get('state') == 'failed':
                    lines.append('Santé web · ' + ' / '.join(row.get('errors', [])[:3]))
            elif kind == 'bug_hunt':
                row = json.loads(detail)
                if row.get('blocking'):
                    titles = ', '.join(f['title'] for f in row['blocking'][:3])
                    lines.append(f"Chasse aux bugs · {len(row['blocking'])} bloquant(s) : {titles}")
            elif kind == 'review_findings':
                row = json.loads(detail)
                items = row.get('findings', [])
                if items:
                    titles = ', '.join(f"[{f['severity']}] {f['title']}" for f in items[:3])
                    lines.append(f"Bugs détectés en revue · {titles}")
            elif kind == 'verified':
                lines.append('Candidat vérifié · ' + detail[:8])
        if job['state'] == 'failed' and job['feedback']:
            lines.append('Échec · ' + job['feedback'])
        return '\n\n'.join(lines), STATES.get(job['state'], job['state'])

    def agent_files(self):
        logs = list(merge_queue.directory(self.store, self.slug).glob('pr-*/*/agent.log')) if self.slug else []
        qa_root = self.store.home / 'qa'
        if qa_root.is_dir():
            logs.extend(qa_root.glob('qa-*/agent/agent.log'))
        ideas_root = self.store.home / 'ideas'
        if ideas_root.is_dir():
            logs.extend(ideas_root.glob('ideas-*/agent/agent.log'))
        unblock_root = self.store.home / 'unblock'
        if unblock_root.is_dir():
            logs.extend(unblock_root.glob('unblock-*/*/agent.log'))
        if self.job:
            root = self.store.directory(self.job)
            for pattern in (
                'attempt-*/*/agent.log',
                'attempt-*/bug-hunt/agent/agent.log',
                'attempt-*/design/review-*/agent.log',
                'pr-*/design/review-*/agent.log',
                'chat-*/agent.log',
            ):
                logs.extend(root.glob(pattern))
        return sorted(logs, key=lambda p: p.stat().st_mtime, reverse=True)


def agent_name(log):
    name, parent = log.parent.name, log.parent.parent.name
    if parent.startswith('pr-'):
        prefix = 'Conflit · PR #' if name.startswith('conflict-') else 'Fusion · PR #'
        return prefix + parent[3:]
    if parent.startswith('qa-'):
        return 'Audit QA · ' + parent
    if parent.startswith('ideas-'):
        return 'Idées · ' + parent
    if parent.startswith('unblock-'):
        prefix = 'Débloqueur (fix SF) · ' if name == 'fixer-agent' else 'Débloqueur · '
        return prefix + parent
    if parent == 'bug-hunt':
        return 'Chasse aux bugs'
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
