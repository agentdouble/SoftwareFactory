import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from softwarefactory import FactoryError
from softwarefactory import pr_previews, preview_assets
from softwarefactory.process import git


class PreviewTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'dev')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        git(self.repo, 'commit', '--allow-empty', '-m', 'base')
        self.base = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'switch', '-c', 'feature')
        (self.repo / 'index.html').write_text('<main><h1>Panier</h1></main>')
        git(self.repo, 'add', 'index.html')
        git(self.repo, 'commit', '-m', 'panier')
        self.head = git(self.repo, 'rev-parse', 'HEAD')
        self.remote = root / 'origin.git'
        git(root, 'clone', '--bare', self.repo, self.remote)
        self.profile = dict(repo=str(self.repo), timeout=60)
        self.info = dict(base=dict(repo=dict(full_name='test/app')), head=dict(sha=self.head),
                         state='open', merged=False, body='Description de la tâche.')
        self.files = [[dict(filename='backend/cart.py')], [dict(filename='index.html')]]
        self.patches = []
        self.on_read = None
        self.enterContext(patch('softwarefactory.pr_previews.api', side_effect=self.api))

    def api(self, repo, route, payload=None, *, pages=False, method=None):
        if pages:
            self.assertEqual('repos/test/app/pulls/2/files?per_page=100', route)
            return self.files
        self.assertEqual('repos/test/app/pulls/2', route)
        if method:
            self.assertEqual('PATCH', method)
            self.info['body'] = payload['body']
            self.patches.append(payload['body'])
        elif self.on_read:
            self.on_read()
        return {**self.info, 'head': dict(self.info['head'])}

    def publish(self):
        return pr_previews.publish(self.profile, self.remote, 'test/app', 2)

    def test_static_capture_publishes_real_pngs_and_preserves_human_edits(self):
        with patch('softwarefactory.pr_previews.capture', wraps=pr_previews.capture) as capture:
            def edited_during_capture():
                if capture.called:
                    self.info['body'] = 'Description modifiée pendant la capture.'
            self.on_read = edited_during_capture
            result = self.publish()
        self.on_read = None
        ref = 'sfactory-previews/pr-2'
        self.assertEqual(result['assets'], git(self.remote, 'rev-parse', ref))
        self.assertEqual(self.head, result['sha'])
        self.assertEqual(self.base, git(self.remote, 'rev-parse', 'dev'))
        self.assertEqual(self.head, git(self.remote, 'rev-parse', 'feature'))
        self.assertEqual(['accueil-1440.png', 'accueil-390.png'], git(self.remote, 'ls-tree', '--name-only', ref).splitlines())
        for width in (390, 1440):
            name = f'accueil-{width}.png'
            content = subprocess.check_output(['git', '-C', self.remote, 'show', ref + ':' + name])
            with Image.open(io.BytesIO(content)) as image:
                self.assertEqual(('PNG', width), (image.format, image.width))
                image.verify()
            self.assertIn(f'../blob/{result["assets"]}/{name}?raw=true', self.info['body'])
        self.assertTrue(self.info['body'].startswith('Description modifiée pendant la capture.'))
        self.info['body'] += '\n\nTexte ajouté après les captures.'
        self.assertEqual(result, self.publish())
        self.assertEqual(1, len(self.patches))
        self.files = [[dict(filename='server.js')]]
        self.assertEqual('skipped', self.publish()['state'])
        self.assertNotIn(preview_assets.START, self.info['body'])
        self.assertIn('Texte ajouté après les captures.', self.info['body'])

    def test_merged_pr_uses_merge_commit_even_when_head_has_another_page(self):
        (self.repo / 'index.html').write_text('<main><h1 id="merged">Panier fusionné</h1></main>')
        git(self.repo, 'commit', '-am', 'merge result')
        merged = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'push', self.remote, merged + ':refs/heads/dev')
        self.profile['design'] = dict(mounts={'/': '.'}, views=[dict(id='panier', ready='#merged', path='/')])
        self.info.update(merged=True, state='closed', merge_commit_sha=merged)
        self.files = [[dict(filename='archive/template.txt', previous_filename='web/cart.tsx')]]
        self.assertEqual(merged, self.publish()['sha'])
        self.assertIn('Version fusionnée', self.info['body'])
        self.assertIn(merged, self.info['body'])

    def test_new_head_during_capture_never_attaches_old_images(self):
        with patch('softwarefactory.pr_previews.capture', wraps=pr_previews.capture) as capture:
            def moved_during_capture():
                if capture.called:
                    self.info['head'] = dict(sha=self.base)
            self.on_read = moved_during_capture
            with self.assertRaisesRegex(FactoryError, 'changé'):
                self.publish()
        self.assertEqual([], self.patches)

    def test_backend_only_does_not_capture_or_create_an_asset_branch(self):
        self.files = [[dict(filename=name) for name in ('server.js', 'web/api/cart.ts', 'tests/component.tsx',
                                                       'web/app.test.tsx', 'frontend/vite.config.ts')]]
        with patch('softwarefactory.pr_previews.capture') as capture:
            self.assertEqual('skipped', self.publish()['state'])
        capture.assert_not_called()
        self.assertEqual('', git(self.remote, 'ls-remote', '--heads', self.remote, 'sfactory-previews/*'))
        self.assertEqual([], self.patches)

    def test_view_paths_cover_custom_templates_and_shared_styles(self):
        cart = dict(id='cart', paths=['shop/cart/*'])
        orders = dict(id='orders', paths=['shop/orders/*'])
        policy = dict(views=[cart, orders])
        self.assertEqual(([cart], False), pr_previews.views_for(['shop/cart/cart.py'], policy))
        self.assertEqual(([cart, orders], True), pr_previews.views_for(['shared/theme.css'], policy))
        self.assertEqual(([], False), pr_previews.views_for(['README.md'], policy))

    def test_unbuilt_page_does_not_publish_a_blank_screenshot(self):
        (self.repo / 'index.html').write_text('<div id="root"></div><script src="/missing-build.js"></script>')
        git(self.repo, 'commit', '-am', 'unbuilt shell')
        self.info['head']['sha'] = git(self.repo, 'rev-parse', 'HEAD')
        git(self.repo, 'push', self.remote, 'feature')
        with self.assertRaisesRegex(FactoryError, 'configurer le build'):
            self.publish()
        self.assertEqual([], self.patches)

    def test_existing_human_branch_is_preserved(self):
        ref = 'refs/heads/sfactory-previews/pr-2'
        git(self.remote, 'update-ref', ref, self.base)
        with self.assertRaisesRegex(FactoryError, 'branche de captures déjà utilisée'):
            self.publish()
        self.assertEqual(self.base, git(self.remote, 'rev-parse', ref))
        self.assertEqual([], self.patches)

    def test_ambiguous_section_is_preserved(self):
        for body in (preview_assets.START, preview_assets.END + preview_assets.START, preview_assets.END * 2):
            with self.assertRaisesRegex(FactoryError, 'ambiguë'):
                preview_assets.replace_section(body, 'capture')
