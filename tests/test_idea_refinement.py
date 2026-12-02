import json
import tempfile
import unittest
from pathlib import Path

from softwarefactory import Factory, cli, ideas, kanban, pause, providers
from softwarefactory.process import git
from softwarefactory.storage import FactoryError


def _init_repo(root):
    repo = root / 'repo'
    repo.mkdir()
    git(repo, 'init', '-b', 'dev')
    git(repo, 'config', 'user.email', 'test@example.com')
    git(repo, 'config', 'user.name', 'Test')
    (repo / 'README.md').write_text('# Demo App\nUI settings panel.\n', encoding='utf-8')
    (repo / 'settings.ts').write_text('export const buttonColor = "blue";\n', encoding='utf-8')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'init')
    return repo.resolve()


class IdeaRefinementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.factory = Factory(self.root / 'home')
        self.store = self.factory.store
        self.repo = _init_repo(self.root)
        self.board = self.root / 'kanban.json'
        kanban.configure(self.store, self.board)
        self.factory.register('demo', self.repo)

    def _write_idea_card(self, ticket_id, title, description, replies=None, *, status='ideas', paused=False):
        ticket = {
            'id': ticket_id,
            'title': title,
            'description': description,
            'status': status,
            'project_name': 'demo',
            'project_path': str(self.repo),
            'created_at': '2026-12-01T20:00:00Z',
            'updated_at': '2026-12-01T20:00:00Z',
        }
        if replies is not None:
            ticket['replies'] = replies
        if paused:
            ticket['paused'] = True
        kanban.write_board(self.board, {'version': 1, 'tickets': [ticket]})
        return ticket

    def test_user_reply_on_idea_triggers_refiner_updates_card_and_supports_multi_turn(self):
        # Configure a dedicated ideator model to verify idea-refiner inherits it
        providers.select(self.store, 'claude', 'medium', 'sonnet-ideas', role='ideator')
        tid = '11111111-1111-1111-1111-111111111111'
        self._write_idea_card(
            tid,
            'Ajouter un bouton bleu dans Paramètres',
            'Afficher un bouton bleu dans le panneau Paramètres.',
            replies=[{'id': 'R-1', 'author': 'user', 'text': 'non il faut le rouge', 'created_at': '2026-12-01T20:01:00Z'}],
        )

        # Even with auto-replenish disabled, explicit user reply triggers refinement
        self.assertFalse(ideas.policy(self.store, 'demo')['enabled'])

        launched_refines = []
        res = kanban.sync_board(
            self.factory,
            launch=True,
            launcher=lambda _: None,
            refine_idea_launcher=launched_refines.append,
        )
        self.assertEqual([tid], launched_refines)
        self.assertEqual([tid], res['ideas_refined'])
        card_working = kanban.read_board(self.board)['tickets'][0]
        self.assertEqual(ideas.REFINING_PROGRESS, card_working.get('progress'))

        seen = []

        class _RefinerAgent:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                output.mkdir(parents=True, exist_ok=True)
                seen.append((role, model, prompt))
                if 'icône' in prompt:
                    return {
                        'title': 'Ajouter un bouton rouge avec icône dans Paramètres',
                        'description': 'Afficher un bouton rouge muni d’une icône dans le panneau Paramètres.',
                        'reply': 'Icône ajoutée sur le bouton rouge.',
                        'changed': True,
                    }
                return {
                    'title': 'Ajouter un bouton rouge dans Paramètres',
                    'description': 'Afficher un bouton rouge dans le panneau Paramètres.',
                    'reply': 'Modifié en rouge dans le titre et la description.',
                    'changed': True,
                }

        self.factory.agent = _RefinerAgent()
        report = ideas.refine_ticket(self.factory, tid)
        self.assertEqual('ok', report['state'])
        self.assertTrue(report['changed'])
        self.assertEqual('idea-refiner', seen[0][0])
        self.assertEqual('sonnet-ideas', seen[0][1])
        self.assertIn('non il faut le rouge', seen[0][2])
        self.assertIn(ideas.DESCRIPTION_FORMAT_INSTRUCTION, seen[0][2])

        card_after = kanban.read_board(self.board)['tickets'][0]
        self.assertEqual('Ajouter un bouton rouge dans Paramètres', card_after['title'])
        self.assertEqual('Afficher un bouton rouge dans le panneau Paramètres.', card_after['description'])
        self.assertIsNone(card_after.get('progress'))
        self.assertEqual(2, len(card_after['replies']))
        self.assertEqual('agent', card_after['replies'][-1]['author'])
        self.assertEqual('Agent · Modifié en rouge dans le titre et la description.', card_after['replies'][-1]['text'])

        # Next sync does NOT re-trigger refinement because latest reply is from agent
        launched_refines.clear()
        kanban.sync_board(self.factory, launch=True, launcher=lambda _: None, refine_idea_launcher=launched_refines.append)
        self.assertEqual([], launched_refines)

        # ticket_request uses the clean updated title + description without re-appending superseded reply
        req = kanban.ticket_request(card_after)
        self.assertIn('bouton rouge', req)
        self.assertNotIn('non il faut le rouge', req)
        self.assertNotIn('Précisions utilisateur', req)

        # Second turn: user replies again -> triggers a second refinement
        doc = kanban.read_board(self.board)
        doc['tickets'][0]['replies'].append({
            'id': 'R-2',
            'author': 'user',
            'text': 'ajoute aussi une icône',
            'created_at': '2026-12-01T20:05:00Z',
        })
        kanban.write_board(self.board, doc)

        # If dragged to todo BEFORE refinement, trailing unrefined user reply is still included in ticket_request
        self.assertIn('ajoute aussi une icône', kanban.ticket_request(doc['tickets'][0]))

        # Otherwise sync triggers refinement again
        kanban.sync_board(self.factory, launch=True, launcher=lambda _: None, refine_idea_launcher=launched_refines.append)
        self.assertEqual([tid], launched_refines)

        report2 = cli.dispatch(
            self.factory,
            cli.parser().parse_args(['--home', str(self.store.home), 'ideas', 'refine', tid]),
        )
        self.assertEqual('ok', report2['state'])
        card_turn2 = kanban.read_board(self.board)['tickets'][0]
        self.assertIn('avec icône', card_turn2['title'])
        self.assertEqual(4, len(card_turn2['replies']))
        self.assertEqual('agent', card_turn2['replies'][-1]['author'])

    def test_refinement_error_stops_auto_loop_until_new_user_reply(self):
        tid = '22222222-2222-2222-2222-222222222222'
        self._write_idea_card(
            tid,
            'Bouton bleu',
            'Description initiale',
            replies=[{'id': 'R-ERR-1', 'author': 'user', 'text': 'passe en vert', 'created_at': '2026-12-01T20:01:00Z'}],
        )

        class _BrokenAgent:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                raise FactoryError('quota temporairement épuisé')

        self.factory.agent = _BrokenAgent()
        with self.assertRaises(FactoryError):
            ideas.refine_ticket(self.factory, tid)

        card = kanban.read_board(self.board)['tickets'][0]
        self.assertTrue(card.get('needs_attention'))
        self.assertIn('quota temporairement épuisé', card.get('error') or '')
        self.assertIsNone(card.get('progress'))

        # Next sync must NOT loop on the failed reply
        launched = []
        kanban.sync_board(self.factory, launch=True, launcher=lambda _: None, refine_idea_launcher=launched.append)
        self.assertEqual([], launched)

        # New user reply clears the block and re-triggers refinement
        doc = kanban.read_board(self.board)
        doc['tickets'][0]['replies'].append({
            'id': 'R-ERR-2',
            'author': 'user',
            'text': 'réessaie stp',
            'created_at': '2026-12-01T20:02:00Z',
        })
        kanban.write_board(self.board, doc)
        kanban.sync_board(self.factory, launch=True, launcher=lambda _: None, refine_idea_launcher=launched.append)
        self.assertEqual([tid], launched)

    def test_refinement_skips_paused_and_does_not_overwrite_moved_ticket(self):
        tid = '33333333-3333-3333-3333-333333333333'
        self._write_idea_card(
            tid,
            'Idée en pause',
            'Desc',
            replies=[{'id': 'R-P', 'author': 'user', 'text': 'change ça', 'created_at': '2026-12-01T20:01:00Z'}],
            paused=True,
        )
        self.assertEqual([], ideas.pending_refinements(self.store, kanban.read_board(self.board)['tickets']))

        # Unpause ticket, pause project -> still skipped
        self._write_idea_card(
            tid,
            'Idée projet en pause',
            'Desc',
            replies=[{'id': 'R-P2', 'author': 'user', 'text': 'change ça', 'created_at': '2026-12-01T20:01:00Z'}],
        )
        pause.pause_project(self.factory, 'demo', stop=False, sync_kanban=False)
        self.assertEqual([], ideas.pending_refinements(self.store, kanban.read_board(self.board)['tickets']))
        pause.unpause_project(self.factory, 'demo', dispatch=False)

        # If ticket is moved to rejected mid-run, refine_ticket must NOT overwrite it
        board_path = self.board

        class _MovingDuringRunAgent:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                doc = json.loads(board_path.read_text(encoding='utf-8'))
                doc['tickets'][0]['status'] = 'rejected'
                kanban.write_board(board_path, doc)
                return {
                    'title': 'Nouveau titre qui ne doit pas écraser',
                    'description': 'Nouvelle desc',
                    'reply': 'Ok',
                    'changed': True,
                }

        self.factory.agent = _MovingDuringRunAgent()
        report = ideas.refine_ticket(self.factory, tid)
        self.assertEqual('skipped', report['state'])
        card = kanban.read_board(self.board)['tickets'][0]
        self.assertEqual('rejected', card['status'])
        self.assertEqual('Idée projet en pause', card['title'])


if __name__ == '__main__':
    unittest.main()
