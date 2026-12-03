import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from softwarefactory import FactoryError
from softwarefactory import native_previews, pr_previews, preview_assets
from softwarefactory.process import git


def _has_macos_xctest():
    if sys.platform != 'darwin':
        return False
    try:
        return subprocess.run(
            ['xcrun', '--find', 'xctest'],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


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

    def commit_files(self, files):
        for name, source in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source)
            if name == native_previews.HOOK:
                path.chmod(0o755)
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'interface')
        git(self.repo, 'push', self.remote, 'feature')
        self.info['base']['sha'] = self.head
        self.head = self.info['head']['sha'] = git(self.repo, 'rev-parse', 'HEAD')
        self.files = [[dict(filename=name) for name in files]]

    @unittest.skipUnless(_has_macos_xctest(), 'AppKit/XCTest requiert macOS avec Xcode')
    def test_swiftpm_journey_publishes_the_view_from_the_pr(self):
        journey = 'Tests/ShopTests/CartJourneyTests.swift'
        self.commit_files({'Package.swift': """// swift-tools-version: 5.9
import PackageDescription
let package = Package(name: "Shop", platforms: [.macOS(.v13)], targets: [
    .target(name: "Shop"), .testTarget(name: "ShopTests", dependencies: ["Shop"])
])
""", 'Sources/Shop/CartView.swift': """import AppKit
public class CartView: NSView {
    public override func draw(_ dirtyRect: NSRect) {
        NSColor.red.setFill()
        NSRect(x: 10, y: 10, width: 40, height: 40).fill()
    }
}
""", journey: """import AppKit
import XCTest
import Shop
final class CartJourneyTests: XCTestCase {
    @MainActor func testCart() {
        _ = NSApplication.shared
        let view = CartView(frame: NSRect(x: 0, y: 0, width: 160, height: 80))
        XCTAssertEqual(view.bounds.width, 160)
    }
}
"""})
        plan = dict(file=journey, test='CartJourneyTests/testCart', view='view',
                    before='XCTAssertEqual(view.bounds.width, 160)', name='cart')
        self.profile['timeout'] = None
        with patch('softwarefactory.native_previews.providers.adapter') as adapter:
            adapter.return_value.invoke.return_value = plan
            result = self.publish()
        self.assertEqual('screenshot-locator', adapter.return_value.invoke.call_args.args[0])
        self.assertEqual((self.head, 1), (result['sha'], result['images']))
        name = git(self.remote, 'ls-tree', '--name-only', result['assets'])
        data = subprocess.check_output(['git', '-C', self.remote, 'show', result['assets'] + ':' + name])
        with Image.open(io.BytesIO(data)) as img:
            self.assertEqual(img.width, img.height * 2)
            self.assertEqual(f'cart-{img.width}.png', name)
            self.assertEqual((255, 255), img.convert('RGBA').getchannel('A').getextrema())
            colors = img.convert('RGB').getcolors(img.width * img.height)
            self.assertGreater(sum(n for n, (r, g, b) in colors if r > 220 and g < 60 and b < 60), 1000)
        self.assertIn(name + '?raw=true', self.info['body'])

    def test_custom_capture_receives_changed_paths_and_must_produce_a_visible_image(self):
        hook = '#!/bin/sh\nset -eu\ntest "$2" = ".sfactory/capture"\ncp fixture.png "$1/cart.png"\n'
        img = Image.new('RGB', (100, 60), 'white')
        img.paste('blue', (10, 10, 20, 20))
        img.save(self.repo / 'fixture.png')
        self.commit_files({native_previews.HOOK: hook, 'Sources/Screen.kt': 'package shop'})
        self.assertEqual('published', self.publish()['state'])
        self.assertIn('cart-100.png', self.info['body'])
        self.commit_files({native_previews.HOOK: '#!/bin/sh\nexit 0\n'})
        with self.assertRaisesRegex(pr_previews.RenderError, 'aucune capture PNG'):
            self.publish()
        self.assertEqual(1, len(self.patches))

    def test_project_capture_hook_hydrates_local_node_modules_without_dirtying_checkout(self):
        img = Image.new('RGB', (100, 60), 'white')
        img.paste('green', (10, 10, 20, 20))
        img.save(self.repo / 'fixture.png')
        hook = (
            '#!/bin/sh\n'
            'set -eu\n'
            'test -f frontend/node_modules/demo-helper/index.js\n'
            'grep -q "studio-ok" frontend/node_modules/demo-helper/index.js\n'
            'cp fixture.png "$1/studio.png"\n'
        )
        self.commit_files({
            '.gitignore': 'frontend/node_modules/\n',
            'frontend/package.json': json.dumps({'name': 'studio'}),
            'frontend/package-lock.json': '{"name":"studio","lockfileVersion":3}\n',
            native_previews.HOOK: hook,
        })
        helper = self.repo / 'frontend' / 'node_modules' / 'demo-helper'
        helper.mkdir(parents=True)
        (helper / 'index.js').write_text("exports.status = 'studio-ok';\n")

        seen = []
        real_sandbox = native_previews.sandbox_check

        def spy_sandbox(checkout, check, log, deadline, lock_fd, *, repo=None):
            seen.append((checkout, repo))
            real_sandbox(checkout, check, log, deadline, lock_fd, repo=repo)
            self.assertFalse((checkout / 'frontend' / 'node_modules').exists())
            self.assertFalse((checkout / 'frontend' / 'node_modules').is_symlink())
            self.assertEqual('', git(checkout, 'diff', '--name-only', 'HEAD'))

        with patch('softwarefactory.native_previews.sandbox_check', side_effect=spy_sandbox):
            result = self.publish()

        self.assertEqual('published', result['state'])
        self.assertEqual(1, len(seen))
        self.assertEqual(str(self.repo), seen[0][1])
        self.assertIn('studio-100.png', self.info['body'])

    def test_numeric_prefixed_capture_names_publish_while_invalid_names_are_rejected(self):
        img = Image.new('RGB', (100, 60), 'white')
        img.paste('purple', (10, 10, 30, 30))

        with tempfile.TemporaryDirectory() as tmp:
            valid_dir = Path(tmp) / 'valid'
            valid_dir.mkdir()
            img.save(valid_dir / '01-studio-controls-bar.png')
            pages = native_previews.images(valid_dir)
            self.assertEqual([('01-studio-controls-bar', 100)], [(p['view'], p['width']) for p in pages])

            for idx, bad_name in enumerate(('-bad.png', 'Bad.png', 'bad name.png', '01.bad.png')):
                bad_dir = Path(tmp) / f'bad-{idx}'
                bad_dir.mkdir()
                img.save(bad_dir / bad_name)
                with self.assertRaisesRegex(FactoryError, 'capture PNG invalide'):
                    native_previews.images(bad_dir)

            for bad_view in ('-bad', 'Bad'):
                with self.assertRaisesRegex(FactoryError, 'nom de capture invalide'):
                    preview_assets.publish(
                        self.remote,
                        self.remote,
                        2,
                        [dict(view=bad_view, width=100, image=str(valid_dir / '01-studio-controls-bar.png'))],
                    )

        img.save(self.repo / 'fixture.png')
        hook = (
            '#!/bin/sh\n'
            'set -eu\n'
            'cp fixture.png "$1/01-studio-controls-bar.png"\n'
            'cp fixture.png "$1/02-studio-avatar-popover.png"\n'
        )
        self.commit_files({native_previews.HOOK: hook})
        result = self.publish()
        self.assertEqual('published', result['state'])
        self.assertEqual(2, result['images'])
        published = git(self.remote, 'ls-tree', '--name-only', result['assets']).splitlines()
        self.assertEqual(['01-studio-controls-bar-100.png', '02-studio-avatar-popover-100.png'], published)
        for name in published:
            self.assertIn(name + '?raw=true', self.info['body'])

    def test_swift_backend_and_tests_do_not_trigger_capture_but_deleted_views_do(self):
        view = 'Sources/Shop/Cart.swift'
        self.commit_files({view: 'import AppKit\nfinal class Cart: NSView {}',
                           'Sources/Shop/Ledger.swift': 'import Foundation\nclass Ledger {}',
                           'ShopTests/ViewTests.swift': 'import AppKit\nclass Fake: NSView {}'})
        before = self.head
        self.files = [[dict(filename='Sources/Shop/Ledger.swift'), dict(filename='ShopTests/ViewTests.swift')]]
        self.assertEqual('skipped', self.publish()['state'])
        (self.repo / view).unlink()
        self.commit_files({})
        self.assertTrue(native_previews.appkit_change(self.remote, (self.head, before), [view]))

    def test_uniform_or_transparent_project_images_are_rejected(self):
        for color in ((12, 34, 56, 255), (0, 0, 0, 0)):
            Image.new('RGBA', (60, 80), color).save(self.repo / 'blank.png')
            with self.assertRaisesRegex(FactoryError, 'capture vide'):
                native_previews.images(self.repo)

    def test_replayed_job_upgrades_old_previews_once(self):
        link = 'https://github.com/test/app/pull/2'
        history = [dict(url=link, base=self.base, head=self.head, state='published')]
        store = Mock()
        store.record.side_effect = lambda job, kind, data: history.append(json.loads(data))
        job = dict(id='job', profile=self.profile)
        with patch.object(pr_previews, 'outcomes', return_value=history), patch.object(
                pr_previews, 'publish', return_value=dict(state='published', images=2)) as publish:
            for _ in range(2):
                pr_previews.automatic(store, job, self.remote, lambda repo: (self.remote, 'test/app'),
                                      'test/app', link, self.base, self.head)
        publish.assert_called_once()
        self.assertEqual(pr_previews.RENDERER_VERSION, history[-1]['renderer_version'])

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

    def test_auto_web_build_detects_frontend_package_builds_dist_and_falls_back_to_local_node_modules(self):
        (self.repo / 'index.html').unlink()
        git(self.repo, 'rm', 'index.html')
        self.commit_files({
            'frontend/package.json': json.dumps({'name': 'web', 'scripts': {'build': 'vite build'}}),
            'frontend/package-lock.json': '{"name":"web","lockfileVersion":3}\n',
            'frontend/index.html': '<div id="root"></div><script type="module" src="/src/main.tsx"></script>',
            'frontend/src/main.tsx': 'export const app = 1;\n',
        })
        spec = pr_previews.detect_web_build(self.repo)
        self.assertEqual('frontend', spec['app_dir'])
        self.assertEqual(['npm', '--prefix', 'frontend', 'ci', '--offline'], spec['install'])
        self.assertEqual(['npm', '--prefix', 'frontend', 'run', 'build'], spec['build'])

        # Simulate cold offline npm cache with local node_modules present in the registered repo
        local_modules = self.repo / 'frontend' / 'node_modules'
        local_modules.mkdir()
        (local_modules / '.marker').write_text('ok')
        seen_commands = []

        def fake_sandbox(checkout, cmd, log, deadline, fd):
            seen_commands.append(cmd)
            if 'ci' in cmd:
                raise FactoryError('npm offline cache miss')
            self.assertTrue((checkout / 'frontend' / 'node_modules' / '.marker').is_file())
            dist = checkout / 'frontend' / 'dist'
            dist.mkdir(parents=True, exist_ok=True)
            (dist / 'index.html').write_text('<main><h1>Formable</h1><p>Landing marketing</p></main>')

        with patch('softwarefactory.pr_previews.sandbox_check', side_effect=fake_sandbox):
            result = self.publish()

        self.assertEqual('published', result['state'])
        self.assertEqual(2, result['images'])
        self.assertEqual(
            [['npm', '--prefix', 'frontend', 'ci', '--offline'], ['npm', '--prefix', 'frontend', 'run', 'build']],
            seen_commands,
        )
        self.assertIn('accueil-1440.png', self.info['body'])

    def test_spa_route_fallback_serves_index_without_hiding_missing_assets(self):
        from softwarefactory.design import browser

        (self.repo / 'dist').mkdir()
        (self.repo / 'dist' / 'index.html').write_text('<main><h1>Studio</h1></main>')
        policy = {'mounts': {'/': 'dist'}, 'spa': True}

        class FakeRoute:
            def __init__(self, url):
                self.request = type('Req', (), {'url': url, 'method': 'GET'})()
                self.result = None

            def fulfill(self, **kwargs):
                self.result = kwargs

            def abort(self):
                self.result = {'aborted': True}

        spa_route = FakeRoute('http://sfactory.test/studio')
        browser.serve(spa_route, self.repo, policy)
        self.assertEqual(self.repo.resolve() / 'dist' / 'index.html', spa_route.result['path'])

        missing_js = FakeRoute('http://sfactory.test/assets/missing.js')
        browser.serve(missing_js, self.repo, policy)
        self.assertEqual(404, missing_js.result['status'])

    def test_multi_target_build_raises_auto_web_unavailable_and_skips_capture(self):
        git(self.repo, 'rm', 'index.html')
        self.commit_files({
            'web/package.json': json.dumps({'name': 'shop-web', 'scripts': {'build': 'vite build'}}),
            'web/package-lock.json': '{"name":"shop-web","lockfileVersion":3}\n',
            'web/index.html': '<div id="root"></div><script type="module" src="/src/main.jsx"></script>',
            'web/src/main.jsx': 'export const app = 1;\n',
        })

        def fake_sandbox(checkout, cmd, log, deadline, fd):
            if 'build' in cmd:
                for target in ('legacy', 'storefront'):
                    out = checkout / 'web' / 'dist' / target
                    out.mkdir(parents=True, exist_ok=True)
                    (out / 'index.html').write_text(f'<main><h1>{target}</h1></main>')

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            checkout = folder / 'checkout'
            git(self.remote, 'worktree', 'add', '--detach', checkout, self.head)
            try:
                with (folder / 'lock').open('a') as lock, patch(
                    'softwarefactory.pr_previews.sandbox_check', side_effect=fake_sandbox
                ):
                    with self.assertRaises(pr_previews.AutoWebUnavailable) as ctx:
                        pr_previews.auto_web_policy(
                            self.profile, self.remote, checkout, folder, self.head, None, lock.fileno()
                        )
            finally:
                git(self.remote, 'worktree', 'remove', '--force', checkout)

        message = str(ctx.exception)
        self.assertIn('web/dist/legacy/index.html', message)
        self.assertIn('web/dist/storefront/index.html', message)
        self.assertIn('sf design configure', message)
        self.assertIn('.sfactory/capture', message)

        with (
            patch('softwarefactory.pr_previews.sandbox_check', side_effect=fake_sandbox),
            patch('softwarefactory.pr_previews.capture') as mock_capture,
        ):
            with self.assertRaises(pr_previews.RenderError) as publish_ctx:
                self.publish()
        mock_capture.assert_not_called()
        self.assertIn('web/dist/legacy/index.html', str(publish_ctx.exception))
        self.assertIn('web/dist/storefront/index.html', str(publish_ctx.exception))
        self.assertEqual([], self.patches)

    def test_multi_target_build_caps_listed_nested_outputs_to_four(self):
        git(self.repo, 'rm', 'index.html')
        self.commit_files({
            'web/package.json': json.dumps({'name': 'multi', 'scripts': {'build': 'vite build'}}),
            'web/package-lock.json': '{"name":"multi","lockfileVersion":3}\n',
        })

        def fake_sandbox(checkout, cmd, log, deadline, fd):
            if 'build' in cmd:
                for target in ('app5', 'app1', 'app4', 'app2', 'app3'):
                    out = checkout / 'web' / 'dist' / target
                    out.mkdir(parents=True, exist_ok=True)
                    (out / 'index.html').write_text('<main>ok</main>')

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            checkout = folder / 'checkout'
            git(self.remote, 'worktree', 'add', '--detach', checkout, self.head)
            try:
                with (folder / 'lock').open('a') as lock, patch(
                    'softwarefactory.pr_previews.sandbox_check', side_effect=fake_sandbox
                ):
                    with self.assertRaises(pr_previews.AutoWebUnavailable) as ctx:
                        pr_previews.auto_web_policy(
                            self.profile, self.remote, checkout, folder, self.head, None, lock.fileno()
                        )
            finally:
                git(self.remote, 'worktree', 'remove', '--force', checkout)

        message = str(ctx.exception)
        for target in ('app1', 'app2', 'app3', 'app4'):
            self.assertIn(f'web/dist/{target}/index.html', message)
        self.assertNotIn('web/dist/app5/index.html', message)
        self.assertIn('(+1)', message)

    def test_non_empty_dist_without_root_index_raises_auto_web_unavailable_for_plain_js_template(self):
        git(self.repo, 'rm', 'index.html')
        self.commit_files({
            'web/package.json': json.dumps({'name': 'lib-web', 'scripts': {'build': 'vite build'}}),
            'web/package-lock.json': '{"name":"lib-web","lockfileVersion":3}\n',
            'web/index.html': '<div id="root"></div><script type="module" src="/src/main.js"></script>',
            'web/src/main.js': 'export const app = 1;\n',
        })

        def fake_sandbox(checkout, cmd, log, deadline, fd):
            if 'build' in cmd:
                out = checkout / 'web' / 'dist'
                out.mkdir(parents=True, exist_ok=True)
                (out / 'index.js').write_text('export default 1;\n')

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            checkout = folder / 'checkout'
            git(self.remote, 'worktree', 'add', '--detach', checkout, self.head)
            try:
                with (folder / 'lock').open('a') as lock, patch(
                    'softwarefactory.pr_previews.sandbox_check', side_effect=fake_sandbox
                ):
                    with self.assertRaises(pr_previews.AutoWebUnavailable) as ctx:
                        pr_previews.auto_web_policy(
                            self.profile, self.remote, checkout, folder, self.head, None, lock.fileno()
                        )
            finally:
                git(self.remote, 'worktree', 'remove', '--force', checkout)

        self.assertIn('web/dist', str(ctx.exception))
        self.assertIn('sf design configure', str(ctx.exception))
        self.assertIn('.sfactory/capture', str(ctx.exception))

    def test_fallback_policy_rejects_unbuilt_html_and_allows_browser_ready_scripts(self):
        unbuilt_samples = (
            '<div id="root"></div><script type="module" src="/src/main.tsx"></script>',
            '<div id="root"></div><script type="module" src="/src/main.tsx?v=1"></script>',
            '<div id="root"></div><script src="/src/main.JSX#entry"></script>',
            '<div id="root"></div><script type="text/javascript; charset=utf-8" src="./app.ts"></script>',
            '<div id="root"></div><script type="application/javascript" src="./app.mts"></script>',
            '<div id="root"></div><script type="application/ecmascript" src="./app.cts"></script>',
            '<div id="root"></div><script type="text/ecmascript" src="./App.vue"></script>',
            '<div id="root"></div><script type="module" src="./App.svelte"></script>',
            '<link rel="icon" href="%PUBLIC_URL%/favicon.ico"><div id="root"></div>',
        )
        for sample in unbuilt_samples:
            with self.subTest(unbuilt=sample):
                self.commit_files({'index.html': sample})
                with self.assertRaises(pr_previews.AutoWebUnavailable) as ctx:
                    pr_previews.fallback_policy(self.remote, self.head)
                self.assertIn('configurer le build', str(ctx.exception))
                self.assertIn('sf design configure', str(ctx.exception))

        allowed_samples = (
            '<main><h1>OK</h1></main><script src="/missing-build.js"></script>',
            '<!-- <script type="module" src="/src/main.tsx"></script> %PUBLIC_URL% --><main>OK</main>',
            '<main>OK</main><script type="module" src="https://cdn.example.invalid/main.tsx"></script>',
            '<main>OK</main><script src="http://cdn.example.invalid/main.jsx"></script>',
            '<main>OK</main><script src="//cdn.example.invalid/main.ts"></script>',
            '<main>OK</main><script src="data:text/javascript,void(0)//.tsx"></script>',
            '<main>OK</main><script type="text/babel" src="/app.jsx"></script>',
            '<main>OK</main><script type="text/jsx" src="/app.jsx"></script>',
            '<main>OK</main><script type="application/json" src="/data.ts"></script>',
            '<main>OK</main><script type="application/ld+json" src="/schema.ts"></script>',
            '<main>OK</main><script type="importmap" src="/map.ts"></script>',
            '<main>OK</main><script type="text/template" src="/tpl.vue"></script>',
            '<main>OK</main><script type="text/plain" src="/raw.svelte"></script>',
        )
        for sample in allowed_samples:
            with self.subTest(allowed=sample):
                self.commit_files({'index.html': sample})
                policy = pr_previews.fallback_policy(self.remote, self.head)
                self.assertEqual({'/': '.'}, policy['mounts'])

        git(self.repo, 'rm', 'index.html')
        self.commit_files({'README.md': 'no html\n'})
        with self.assertRaisesRegex(
            pr_previews.AutoWebUnavailable,
            r'^prévoir \.sfactory/capture ou une vue web rendue avec sf design configure$',
        ):
            pr_previews.fallback_policy(self.remote, self.head)

    def test_in_place_build_without_auto_out_dir_falls_back_to_browser_ready_index(self):
        self.commit_files({
            'package.json': json.dumps({'name': 'inplace', 'scripts': {'build': 'esbuild app.js'}}),
            'package-lock.json': '{"name":"inplace","lockfileVersion":3}\n',
            'index.html': '<main><h1>Statique</h1></main><script src="/bundle.js"></script>',
        })

        def fake_sandbox(checkout, cmd, log, deadline, fd):
            if 'build' in cmd:
                (checkout / 'bundle.js').write_text('console.log("ok");\n')
                empty_dist = checkout / 'dist'
                empty_dist.mkdir(exist_ok=True)
                (empty_dist / '.gitkeep').write_text('')

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            checkout = folder / 'checkout'
            git(self.remote, 'worktree', 'add', '--detach', checkout, self.head)
            try:
                with (folder / 'lock').open('a') as lock, patch(
                    'softwarefactory.pr_previews.sandbox_check', side_effect=fake_sandbox
                ):
                    policy = pr_previews.auto_web_policy(
                        self.profile, self.remote, checkout, folder, self.head, None, lock.fileno()
                    )
            finally:
                git(self.remote, 'worktree', 'remove', '--force', checkout)

        self.assertEqual({'/': '.'}, policy['mounts'])
        self.assertNotIn('spa', policy)
