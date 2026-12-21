import json
import sys
import tempfile
import unittest
import uuid
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from softwarefactory import Factory, kanban, merge_queue
from softwarefactory.cli import dispatch, parser
from softwarefactory.desk_state import Desk
from softwarefactory.desk_ui import Workspace
from softwarefactory.process import git
from softwarefactory.storage import FactoryError


def _init_repo(path: Path, files=None):
    path.mkdir(parents=True, exist_ok=True)
    git(path, 'init', '-b', 'main')
    for name, content in (files or {'app.txt': 'base\n'}).items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding='utf-8')
    git(path, 'add', '-A')
    git(
        path,
        '-c', 'user.name=Test',
        '-c', 'user.email=test@example.invalid',
        'commit', '-m', 'initial',
    )
    return path.resolve()


class _RevisionAgent:
    def __init__(self, *, mode='targeted'):
        self.mode = mode
        self.calls = []
        self.reviewer_prompts = []
        self.coordinator_prompts = []

    def invoke(self, role, prompt, checkout, output, deadline, lock_fd, model):
        output.mkdir(parents=True, exist_ok=True)
        self.calls.append((role, output.name))
        if role == 'coordinator':
            self.coordinator_prompts.append(prompt)
            if self.mode == 'targeted':
                return {
                    'question': '',
                    'criteria': ['Backend prêt', 'UI prête'],
                    'tasks': [
                        {
                            'id': 'backend',
                            'instructions': 'Écrire backend.txt',
                            'files': ['backend.txt'],
                            'depends_on': [],
                            'visual': False,
                        },
                        {
                            'id': 'ui',
                            'instructions': 'Écrire ui.txt',
                            'files': ['ui.txt'],
                            'depends_on': [],
                            'visual': False,
                        },
                    ],
                    'checks': [[sys.executable, '-B', '-c', "assert open('backend.txt').read().strip() == 'api-v1'"]],
                    'proofs': [
                        {
                            'id': 'proof-backend',
                            'criterion': 'Backend prêt',
                            'owner': 'backend',
                            'command': [sys.executable, '-B', '-c', "print('SFACTORY_OBSERVED ' + open('backend.txt').read().strip())"],
                            'test_files': [],
                            'expected': 'api-v1',
                            'baseline': None,
                            'steps': ['Lire backend.txt'],
                        },
                        {
                            'id': 'proof-ui',
                            'criterion': 'UI prête',
                            'owner': 'ui',
                            'command': [sys.executable, '-B', '-c', "print('SFACTORY_OBSERVED ' + open('ui.txt').read().strip().split(':')[0])"],
                            'test_files': [],
                            'expected': 'btn',
                            'baseline': None,
                            'steps': ['Lire ui.txt'],
                        },
                    ],
                    'recreated_journeys': [],
                }
            # Replan mode
            if 'Utiliser v2' in prompt:
                return {
                    'question': '',
                    'criteria': ['app.txt vaut v2', 'notes.txt présent'],
                    'tasks': [
                        {
                            'id': 'update-app',
                            'instructions': 'Passer app.txt à v2 et créer notes.txt',
                            'files': ['app.txt', 'notes.txt'],
                            'depends_on': [],
                            'visual': False,
                        }
                    ],
                    'checks': [[sys.executable, '-B', '-c', "assert open('app.txt').read().strip() == 'v2'"]],
                    'proofs': [
                        {
                            'id': 'proof-v2',
                            'criterion': 'app.txt vaut v2',
                            'owner': 'update-app',
                            'command': [sys.executable, '-B', '-c', "print('SFACTORY_OBSERVED ' + open('app.txt').read().strip())"],
                            'test_files': [],
                            'expected': 'v2',
                            'baseline': None,
                            'steps': ['Lire app.txt'],
                        },
                        {
                            'id': 'proof-notes',
                            'criterion': 'notes.txt présent',
                            'owner': 'update-app',
                            'command': [sys.executable, '-B', '-c', "print('SFACTORY_OBSERVED ' + open('notes.txt').read().strip())"],
                            'test_files': [],
                            'expected': 'ok',
                            'baseline': None,
                            'steps': ['Lire notes.txt'],
                        },
                    ],
                    'recreated_journeys': [],
                }
            return {
                'question': '',
                'criteria': ['app.txt vaut v1'],
                'tasks': [
                    {
                        'id': 'update-app',
                        'instructions': 'Passer app.txt à v1',
                        'files': ['app.txt'],
                        'depends_on': [],
                        'visual': False,
                    }
                ],
                'checks': [[sys.executable, '-B', '-c', "assert open('app.txt').read().strip() == 'v1'"]],
                'proofs': [
                    {
                        'id': 'proof-v1',
                        'criterion': 'app.txt vaut v1',
                        'owner': 'update-app',
                        'command': [sys.executable, '-B', '-c', "print('SFACTORY_OBSERVED ' + open('app.txt').read().strip())"],
                        'test_files': [],
                        'expected': 'v1',
                        'baseline': None,
                        'steps': ['Lire app.txt'],
                    }
                ],
                'recreated_journeys': [],
            }
        if role == 'revision-router':
            if self.mode == 'targeted':
                return {'tasks': ['ui'], 'replan': False, 'reason': 'Seul ui.txt est concerné.'}
            return {'tasks': [], 'replan': True, 'reason': 'Nouveau fichier notes.txt et nouvelle valeur attendue v2.'}
        if role == 'worker':
            if output.name == 'worker-backend':
                (checkout / 'backend.txt').write_text('api-v1\n', encoding='utf-8')
                return 'ok'
            if output.name == 'worker-ui':
                value = 'btn:droite\n' if 'droite' in prompt else 'btn:gauche\n'
                (checkout / 'ui.txt').write_text(value, encoding='utf-8')
                return 'ok'
            if output.name == 'worker-update-app':
                if 'Utiliser v2' in prompt:
                    (checkout / 'app.txt').write_text('v2\n', encoding='utf-8')
                    (checkout / 'notes.txt').write_text('ok\n', encoding='utf-8')
                else:
                    (checkout / 'app.txt').write_text('v1\n', encoding='utf-8')
                return 'ok'
        if role == 'reviewer':
            self.reviewer_prompts.append(prompt)
            criteria = json.loads(prompt.split('\nCriteria: ', 1)[1].split('\n', 1)[0])
            return {
                'results': [{'criterion': c, 'passed': True, 'evidence': 'vérifié'} for c in criteria],
                'findings': [],
            }
        raise AssertionError(f'rôle inattendu: {role}')


def _commit_on_dev(repo: Path, files: dict[str, str], message: str) -> str:
    git(repo, 'checkout', 'dev')
    for name, content in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding='utf-8')
    git(repo, 'add', '-A')
    git(
        repo,
        '-c', 'user.name=Test',
        '-c', 'user.email=test@example.invalid',
        'commit', '-m', message,
    )
    return git(repo, 'rev-parse', 'HEAD')


class _BaseSyncAgent:
    def __init__(self, *, mode='clean'):
        self.mode = mode
        self.calls = []
        self.worker_seen_metrics = []
        self.sync_prompts = []
        self.sync_saw_conflict_markers = False
        self.reviewer_prompts = []

    def invoke(self, role, prompt, checkout, output, deadline, lock_fd, model):
        output.mkdir(parents=True, exist_ok=True)
        self.calls.append((role, output.name))
        if role == 'coordinator':
            if self.mode == 'conflict':
                return {
                    'question': '',
                    'criteria': ['app.txt mis à jour'],
                    'tasks': [
                        {
                            'id': 'app',
                            'instructions': 'Mettre à jour app.txt',
                            'files': ['app.txt'],
                            'depends_on': [],
                            'visual': False,
                        }
                    ],
                    'checks': [[sys.executable, '-B', '-c', "assert 'candidate-' in open('app.txt').read()"]],
                    'proofs': [],
                    'recreated_journeys': [],
                }
            return {
                'question': '',
                'criteria': ['UI prête'],
                'tasks': [
                    {
                        'id': 'ui',
                        'instructions': 'Écrire ui.txt',
                        'files': ['ui.txt'],
                        'depends_on': [],
                        'visual': False,
                    }
                ],
                'checks': [[sys.executable, '-B', '-c', "assert open('ui.txt').read().strip().startswith('btn:')"]],
                'proofs': [],
                'recreated_journeys': [],
            }
        if role == 'revision-router':
            task = 'app' if self.mode == 'conflict' else 'ui'
            return {'tasks': [task], 'replan': False, 'reason': 'Mise à jour ciblée.'}
        if role == 'worker':
            if output.name == 'worker-base-sync':
                self.sync_prompts.append(prompt)
                conflicted_text = (checkout / 'app.txt').read_text(encoding='utf-8')
                self.sync_saw_conflict_markers = '<<<<<<<' in conflicted_text and '>>>>>>>' in conflicted_text
                (checkout / 'app.txt').write_text('dev-metrics\ncandidate-v1\n', encoding='utf-8')
                return 'ok'
            if output.name == 'worker-app':
                current = (checkout / 'app.txt').read_text(encoding='utf-8')
                if 'dev-metrics' in current:
                    (checkout / 'app.txt').write_text('dev-metrics\ncandidate-v2\n', encoding='utf-8')
                else:
                    (checkout / 'app.txt').write_text('candidate-v1\n', encoding='utf-8')
                return 'ok'
            if output.name == 'worker-ui':
                metrics_file = checkout / 'metrics.txt'
                self.worker_seen_metrics.append(metrics_file.read_text(encoding='utf-8').strip() if metrics_file.is_file() else None)
                if metrics_file.is_file() and 'withMetrics' in prompt:
                    (checkout / 'ui.txt').write_text('btn:gauche+metrics\n', encoding='utf-8')
                else:
                    (checkout / 'ui.txt').write_text('btn:gauche\n', encoding='utf-8')
                return 'ok'
        if role == 'reviewer':
            self.reviewer_prompts.append(prompt)
            criteria = json.loads(prompt.split('\nCriteria: ', 1)[1].split('\n', 1)[0])
            return {
                'results': [{'criterion': c, 'passed': True, 'evidence': 'vérifié'} for c in criteria],
                'findings': [],
            }
        raise AssertionError(f'rôle inattendu: {role}')


class RevisionWorkflowTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / 'sf-home'
        self.repo = _init_repo(self.root / 'repo', {'app.txt': 'base\n', 'backend.txt': '0\n', 'ui.txt': '0\n'})

    def test_targeted_revision_runs_only_affected_worker_and_updates_same_pr_branch(self):
        agent = _RevisionAgent(mode='targeted')
        factory = Factory(self.home, agent=agent)
        factory.register('demo', self.repo)
        job = factory.submit('demo', 'Créer backend et UI', 'manual:rev1')

        first = factory.run(job)
        self.assertEqual('verified', first['state'])
        first_sha = first['candidate']
        self.assertEqual('btn:gauche', git(self.home / 'runs' / job / 'objects.git', 'show', f'{first_sha}:ui.txt'))

        # Simulate open task PRs so we can verify PR resolution and merge_queue cancellation
        pr_ui = 'https://github.com/org/demo/pull/12'
        with factory.store.connection() as db:
            db.execute(
                "UPDATE task_outputs SET state='opened', url=?, slug='org/demo', head=?, base_sha=?, base_ref='dev' WHERE job=? AND task='ui'",
                (pr_ui, first_sha, first['base'], job),
            )
            db.execute("UPDATE jobs SET profile=json_set(profile,'$.github_origin','org/demo') WHERE id=?", (job,))
        merge_queue.enqueue(
            factory.store, 'org/demo',
            [{'number': 12, 'title': 'ui', 'head': first_sha, 'base': 'dev'}],
            'agent', 'codex', 'demo',
        )
        self.assertEqual(1, len(merge_queue.entries(factory.store, 'org/demo')))

        agent.calls.clear()
        factory.revise(job, 'Aligner le bouton à droite')
        self.assertEqual([], merge_queue.entries(factory.store, 'org/demo'))

        second = factory.run(job)
        self.assertEqual('verified', second['state'])
        self.assertNotEqual(first_sha, second['candidate'])
        self.assertEqual('btn:droite', git(self.home / 'runs' / job / 'objects.git', 'show', f"{second['candidate']}:ui.txt"))
        self.assertEqual('api-v1', git(self.home / 'runs' / job / 'objects.git', 'show', f"{second['candidate']}:backend.txt"))
        self.assertEqual(['Aligner le bouton à droite'], second['revisions'])

        # Router ran, ONLY worker-ui ran (worker-backend was NOT re-run), reviewer saw the revision
        roles = [r for r, _ in agent.calls]
        workers = [name for r, name in agent.calls if r == 'worker']
        self.assertIn('revision-router', roles)
        self.assertNotIn('coordinator', roles)
        self.assertEqual(['worker-ui'], workers)
        self.assertIn('Aligner le bouton à droite', agent.reviewer_prompts[-1])

    def test_replan_revision_updates_criteria_files_and_reuses_existing_task_id(self):
        agent = _RevisionAgent(mode='replan')
        factory = Factory(self.home, agent=agent)
        factory.register('demo', self.repo)
        job = factory.submit('demo', 'Mettre app.txt à v1', 'manual:rev2')

        first = factory.run(job)
        self.assertEqual('verified', first['state'])
        bare = self.home / 'runs' / job / 'objects.git'
        self.assertEqual('v1', git(bare, 'show', f"{first['candidate']}:app.txt"))

        factory.revise(job, 'Utiliser v2 et ajouter notes.txt')
        second = factory.run(job)
        self.assertEqual('verified', second['state'])
        self.assertEqual('v2', git(bare, 'show', f"{second['candidate']}:app.txt"))
        self.assertEqual('ok', git(bare, 'show', f"{second['candidate']}:notes.txt"))
        self.assertEqual(['update-app'], [t['id'] for t in second['plan']['tasks']])
        self.assertIn('previous_plan', agent.coordinator_prompts[-1])
        self.assertIn('Utiliser v2 et ajouter notes.txt', agent.coordinator_prompts[-1])

    def test_revise_guardrails_for_merged_clarify_and_working_merge(self):
        factory = Factory(self.home, agent=_RevisionAgent(mode='replan'))
        factory.register('demo', self.repo)
        job = factory.submit('demo', 'Demande test', 'manual:guard')
        factory.run(job)

        # Working merge in queue blocks revision
        with factory.store.connection() as db:
            db.execute("UPDATE task_outputs SET state='opened', url='https://github.com/org/demo/pull/9', slug='org/demo' WHERE job=?", (job,))
            db.execute("UPDATE jobs SET profile=json_set(profile,'$.github_origin','org/demo') WHERE id=?", (job,))
        merge_queue.enqueue(
            factory.store, 'org/demo',
            [{'number': 9, 'title': 't', 'head': 'a' * 40, 'base': 'dev'}],
            'agent', 'codex', 'demo',
        )
        with factory.store.connection() as db:
            db.execute("UPDATE merge_queue SET state='working' WHERE number=9")
        with self.assertRaisesRegex(FactoryError, 'Fusion en cours'):
            factory.revise(job, 'Changer texte')
        with factory.store.connection() as db:
            db.execute("DELETE FROM merge_queue")

        # Merged PR cannot be revised
        factory.store.record(job, 'task_pr_merged', 'https://github.com/org/demo/pull/9')
        with self.assertRaisesRegex(FactoryError, 'déjà fusionnée'):
            factory.revise(job, 'Trop tard')

        # Clarify job must be answered, not revised
        job2 = factory.submit('demo', 'Question en attente', 'manual:clarify')
        factory.store.record(job2, 'question', 'Couleur ?', state='clarify')
        with self.assertRaisesRegex(FactoryError, 'question est en attente'):
            factory.revise(job2, 'Bleu')

    def test_cli_revise_and_tui_modifier_resolve_pr_number_and_active_job(self):
        factory = Factory(self.home, agent=_RevisionAgent(mode='replan'))
        factory.register('demo', self.repo)
        job = factory.submit('demo', 'Ajouter bouton', 'manual:cli')
        factory.run(job)
        with factory.store.connection() as db:
            db.execute(
                "UPDATE task_outputs SET state='opened', url='https://github.com/org/demo/pull/42', slug='org/demo' WHERE job=?",
                (job,),
            )

        # CLI: sf revise #42 "..." --no-run
        args = parser().parse_args(['--home', str(self.home), 'revise', '#42', 'Mettre en vert', '--no-run'])
        with chdir(self.repo):
            res = dispatch(factory, args)
        self.assertEqual({'id': job, 'state': 'retry'}, res)
        self.assertEqual('Mettre en vert', factory.store.job(job)['feedback'])

        # Mark verified again and test TUI `/modifier #42 ...`
        factory.store.record(job, 'verified', factory.store.job(job)['candidate'], state='verified', feedback='')
        desk = Desk(factory, self.repo)
        self.assertIsNone(desk.job)
        with (
            patch('softwarefactory.desk_tasks.launch') as launch,
            create_pipe_input() as pipe,
            create_app_session(input=pipe, output=DummyOutput()),
        ):
            pipe.send_text('/modifier #42 Agrandir le bouton\r\x03')
            Workspace(desk).run()
        self.assertEqual(job, desk.job)
        launch.assert_called_once_with(factory.store, 'run', job)
        self.assertIn('Modification · Agrandir le bouton', desk.transcript()[0])

        # Mark verified again and test TUI `/modifier <note>` on active job without #PR
        factory.store.record(job, 'verified', factory.store.job(job)['candidate'], state='verified', feedback='')
        with (
            patch('softwarefactory.desk_tasks.launch') as launch,
            create_pipe_input() as pipe,
            create_app_session(input=pipe, output=DummyOutput()),
        ):
            pipe.send_text('/modifier Centrer le label\r\x03')
            Workspace(desk).run()
        launch.assert_called_once_with(factory.store, 'run', job)
        self.assertEqual('Centrer le label', factory.store.job(job)['feedback'])

    def test_kanban_review_feedback_handles_review_clarify_and_merged_cleanly(self):
        board = self.root / 'mimpli' / 'kanban.json'
        factory = Factory(self.home, agent=_RevisionAgent(mode='replan'))
        kanban.configure(factory.store, board)

        ticket_id = str(uuid.uuid4()).upper()
        kanban.write_board(board, {
            'version': 1,
            'tickets': [{
                'id': ticket_id,
                'title': 'Mettre app.txt à v1',
                'description': '',
                'status': 'todo',
                'project_path': str(self.repo),
                'project_name': 'demo',
                'created_at': '2026-11-28T00:00:00Z',
                'updated_at': '2026-11-28T00:00:00Z',
            }],
        })
        job_id = kanban.sync_board(factory, launcher=lambda _: None)['launched'][0]
        factory.run(job_id)
        tickets = kanban.read_board(board)['tickets']
        self.assertEqual('review', tickets[0]['status'])

        # 1. User submits review feedback from Mimpli Review card
        tickets[0]['review_feedback'] = 'Utiliser v2 et ajouter notes.txt'
        kanban.write_board(board, {'version': 1, 'tickets': tickets})
        launched = []
        res = kanban.sync_board(factory, launcher=launched.append)
        self.assertEqual([job_id], res['revised'])
        self.assertEqual([job_id], launched)

        updated = kanban.read_board(board)['tickets'][0]
        self.assertNotIn('review_feedback', updated)
        self.assertEqual('in_progress', updated['status'])
        self.assertNotIn('needs_attention', updated)

        # Running the job brings the card back to Review with the new candidate
        factory.run(job_id)
        after = kanban.read_board(board)['tickets'][0]
        self.assertEqual('review', after['status'])
        self.assertEqual('v2', git(self.home / 'runs' / job_id / 'objects.git', 'show', f"{factory.store.job(job_id)['candidate']}:app.txt"))

        # 2. Clarify card answered via review_feedback
        clarify_ticket_id = str(uuid.uuid4()).upper()
        job2 = factory.submit('demo', 'Choisir thème', f'mimpli:{clarify_ticket_id}')
        factory.store.record(job2, 'question', 'Sombre ou clair ?', state='clarify')
        tickets = kanban.read_board(board)['tickets']
        tickets.append({
            'id': clarify_ticket_id,
            'title': 'Choisir thème',
            'description': '',
            'status': 'in_progress',
            'project_path': str(self.repo),
            'job_id': job2,
            'needs_attention': True,
            'error': 'Sombre ou clair ?',
            'review_feedback': 'Sombre',
            'created_at': '2026-11-28T00:00:00Z',
            'updated_at': '2026-11-28T00:00:00Z',
        })
        kanban.write_board(board, {'version': 1, 'tickets': tickets})
        launched2 = []
        res2 = kanban.sync_board(factory, launcher=launched2.append)
        self.assertEqual([job2], res2['revised'])
        self.assertEqual([job2], launched2)
        self.assertEqual('queued', factory.store.job(job2)['state'])
        self.assertEqual(['Sombre'], [e['detail'] for e in factory.store.events(job2) if e['kind'] == 'answer'])
        card2 = next(t for t in kanban.read_board(board)['tickets'] if t['id'] == clarify_ticket_id)
        self.assertNotIn('review_feedback', card2)
        self.assertNotIn('needs_attention', card2)

        # 3. Merged card rejects review_feedback cleanly without crashing or looping
        factory.store.record(job_id, 'merged', 'https://github.com/org/demo/pull/1', state='merged')
        tickets = kanban.read_board(board)['tickets']
        tickets[0]['review_feedback'] = 'Trop tard'
        kanban.write_board(board, {'version': 1, 'tickets': tickets})
        res3 = kanban.sync_board(factory, launcher=lambda _: None)
        self.assertEqual([], res3['revised'])
        self.assertEqual(1, len(res3['errors']))
        card1 = kanban.read_board(board)['tickets'][0]
        self.assertNotIn('review_feedback', card1)
        self.assertTrue(card1['needs_attention'])
        self.assertIn('fusionnée', card1['error'])

    def test_revise_syncs_clean_dev_advance_and_keeps_diff_clean(self):
        agent = _BaseSyncAgent(mode='clean')
        factory = Factory(self.home, agent=agent)
        factory.register('demo', self.repo)
        job = factory.submit('demo', 'Créer UI', 'manual:sync-clean')

        first = factory.run(job)
        self.assertEqual('verified', first['state'])
        old_base = first['base']
        first_sha = first['candidate']
        bare = self.home / 'runs' / job / 'objects.git'

        new_dev = _commit_on_dev(self.repo, {'metrics.txt': 'withMetrics=enabled\n'}, 'add metrics on dev')
        self.assertNotEqual(old_base, new_dev)

        agent.calls.clear()
        factory.revise(job, 'Intégrer withMetrics dans ui.txt')
        second = factory.run(job)
        self.assertEqual('verified', second['state'])
        self.assertEqual(new_dev, second['base'])

        sync_events = [json.loads(e['detail']) for e in second['events'] if e['kind'] == 'base_synced']
        self.assertEqual(1, len(sync_events))
        self.assertEqual(old_base, sync_events[0]['old_base'])
        self.assertEqual(new_dev, sync_events[0]['new_base'])
        sync_sha = sync_events[0]['candidate']
        parents = git(bare, 'rev-list', '--parents', '-n', '1', sync_sha).split()[1:]
        self.assertEqual([first_sha, new_dev], parents)

        self.assertEqual([None, 'withMetrics=enabled'], agent.worker_seen_metrics)
        self.assertEqual('withMetrics=enabled', git(bare, 'show', f"{second['candidate']}:metrics.txt"))
        self.assertEqual('btn:gauche+metrics', git(bare, 'show', f"{second['candidate']}:ui.txt"))
        self.assertEqual(['ui.txt'], git(bare, 'diff', '--name-only', second['base'], second['candidate']).splitlines())
        self.assertNotIn('A prior review already inspected', agent.reviewer_prompts[-1])

    def test_revise_syncs_conflicting_dev_advance_via_conflict_worker(self):
        agent = _BaseSyncAgent(mode='conflict')
        factory = Factory(self.home, agent=agent)
        factory.register('demo', self.repo)
        job = factory.submit('demo', 'Mettre à jour app.txt', 'manual:sync-conflict')

        first = factory.run(job)
        self.assertEqual('verified', first['state'])
        first_sha = first['candidate']
        bare = self.home / 'runs' / job / 'objects.git'

        new_dev = _commit_on_dev(self.repo, {'app.txt': 'dev-metrics\n'}, 'conflicting dev update')

        agent.calls.clear()
        factory.revise(job, 'Conserver dev-metrics avec candidate-v2')
        second = factory.run(job)
        self.assertEqual('verified', second['state'])
        self.assertEqual(new_dev, second['base'])
        self.assertTrue(agent.sync_saw_conflict_markers)
        self.assertEqual(1, len(agent.sync_prompts))
        self.assertIn('app.txt', agent.sync_prompts[0])
        self.assertIn('Conserver dev-metrics avec candidate-v2', agent.sync_prompts[0])

        call_names = [name for _, name in agent.calls]
        self.assertIn('worker-base-sync', call_names)
        self.assertLess(call_names.index('worker-base-sync'), call_names.index('revision-router'))
        self.assertLess(call_names.index('revision-router'), call_names.index('worker-app'))

        sync_events = [json.loads(e['detail']) for e in second['events'] if e['kind'] == 'base_synced']
        self.assertEqual(1, len(sync_events))
        sync_sha = sync_events[0]['candidate']
        parents = git(bare, 'rev-list', '--parents', '-n', '1', sync_sha).split()[1:]
        self.assertEqual([first_sha, new_dev], parents)
        self.assertEqual('dev-metrics\ncandidate-v1', git(bare, 'show', f'{sync_sha}:app.txt'))
        self.assertEqual('dev-metrics\ncandidate-v2', git(bare, 'show', f"{second['candidate']}:app.txt"))
        self.assertFalse(any((self.home / 'runs' / job).glob('attempt-*/base-sync')))

    def test_resume_verify_only_on_failed_revision_syncs_dev_and_routes_revision(self):
        agent = _BaseSyncAgent(mode='clean')
        factory = Factory(self.home, agent=agent)
        factory.register('demo', self.repo)
        job = factory.submit('demo', 'Créer UI', 'manual:sync-verify-resume')

        first = factory.run(job)
        self.assertEqual('verified', first['state'])
        first_sha = first['candidate']
        bare = self.home / 'runs' / job / 'objects.git'

        factory.revise(job, 'Intégrer withMetrics dans ui.txt')
        factory.store.record(job, 'failed', 'revue en échec: withMetrics absent', state='failed', feedback='withMetrics absent')

        new_dev = _commit_on_dev(self.repo, {'metrics.txt': 'withMetrics=enabled\n'}, 'add metrics after failure')

        factory.resume(job, feedback='Base synchronisée sur le dernier dev', verify_only=True)
        self.assertEqual('verify_resume', factory.store.job(job)['state'])

        agent.calls.clear()
        resumed = factory.run(job)
        self.assertEqual('verified', resumed['state'])
        self.assertEqual(new_dev, resumed['base'])

        roles = [role for role, _ in agent.calls]
        workers = [name for role, name in agent.calls if role == 'worker']
        self.assertIn('revision-router', roles)
        self.assertEqual(['worker-ui'], workers)
        self.assertEqual('withMetrics=enabled', agent.worker_seen_metrics[-1])
        self.assertEqual('btn:gauche+metrics', git(bare, 'show', f"{resumed['candidate']}:ui.txt"))
        self.assertEqual(['ui.txt'], git(bare, 'diff', '--name-only', resumed['base'], resumed['candidate']).splitlines())
        self.assertNotIn('A prior review already inspected', agent.reviewer_prompts[-1])


if __name__ == '__main__':
    unittest.main()
