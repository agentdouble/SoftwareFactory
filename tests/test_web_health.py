import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from softwarefactory import Factory, FactoryError, web_health
from softwarefactory.design.policy import configure
from softwarefactory.process import git


class WebHealthTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'dev')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        (self.repo / 'index.html').write_text('<!doctype html><main><h1>Accueil</h1></main>\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')

    def _prepare_checkout(self, html_files, *, remove=()):
        for name in remove:
            git(self.repo, 'rm', '-f', name)
        for name, content in html_files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content)
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'change')
        sha = git(self.repo, 'rev-parse', 'HEAD')
        bare = self.root / f'bare-{sha[:8]}.git'
        git(self.root, 'clone', '--bare', self.repo, bare)
        checkout = self.root / f'checkout-{sha[:8]}'
        git(bare, 'worktree', 'add', '--detach', checkout, sha)
        self.addCleanup(lambda: git(bare, 'worktree', 'remove', '--force', checkout))
        return bare, checkout, sha

    def _run_health(self, html_files, *, explore=False, policy=None, require_web=False, remove=()):
        bare, checkout, sha = self._prepare_checkout(html_files, remove=remove)
        profile = {'repo': str(self.repo)}
        if policy:
            profile['design'] = policy
        folder = self.root / f'health-{sha[:8]}'
        with (self.root / 'lock').open('a') as lock:
            return web_health.inspect_checkout(
                profile, bare, checkout, sha, folder, None, lock.fileno(),
                explore=explore, require_web=require_web,
            )

    def test_catches_uncaught_js_exception_and_console_error(self):
        report = self._run_health({
            'index.html': (
                '<!doctype html><main><h1>App</h1></main>'
                '<script>console.error("API cassée"); missingFunctionCall();</script>'
            ),
        })
        self.assertEqual('failed', report['state'])
        joined = '\n'.join(report['errors'])
        self.assertIn('exception JS non gérée', joined)
        self.assertIn('console.error', joined)
        self.assertIn('API cassée', joined)

    def test_catches_http_500_broken_image_and_mobile_overflow(self):
        report = self._run_health({
            'index.html': (
                '<!doctype html><style>body{margin:0}.wide{width:900px;height:40px;background:#000}</style>'
                '<main><h1>Boutique</h1><div id="banner" class="wide">Trop large</div>'
                '<img src="/missing-logo.png" alt="logo" width="40" height="40"></main>'
                '<script>fetch("/api/items").catch(()=>{});</script>'
            ),
        }, policy={
            'mounts': {'/': '.'},
            'fixtures': {'/api/items': {'status': 500, 'json': {'error': 'boom'}}},
            'views': [{'id': 'home', 'path': '/', 'ready': 'h1'}],
        })
        self.assertEqual('failed', report['state'])
        joined = '\n'.join(report['errors'])
        self.assertIn('HTTP 500', joined)
        self.assertIn('image cassée', joined)
        self.assertIn('débordement horizontal', joined)
        self.assertIn('390 px', joined)

    def test_below_the_fold_lazy_images_load_valid_and_catch_broken(self):
        buf = io.BytesIO()
        Image.new('RGB', (80, 80), (34, 139, 34)).save(buf, format='PNG')
        valid_png = buf.getvalue()
        valid_report = self._run_health({
            'avatars/scene.png': valid_png,
            'index.html': (
                '<!doctype html><style>body{margin:0}.spacer{height:9500px}</style>'
                '<main><h1>Accueil</h1><div class="spacer"></div>'
                '<img src="/avatars/scene.png" alt="scène" width="80" height="80" loading="lazy"></main>'
            ),
        })
        self.assertEqual('passed', valid_report['state'], valid_report['errors'])
        self.assertEqual([], valid_report['errors'])

        broken_report = self._run_health({
            'index.html': (
                '<!doctype html><style>body{margin:0}.spacer{height:9500px}</style>'
                '<main><h1>Accueil</h1><div class="spacer"></div>'
                '<img src="/avatars/missing-lazy.png" alt="manquant" width="80" height="80" loading="lazy"></main>'
            ),
        })
        self.assertEqual('failed', broken_report['state'])
        joined = '\n'.join(broken_report['errors'])
        self.assertIn('image cassée', joined)
        self.assertIn('/avatars/missing-lazy.png', joined)
        self.assertIn('HTTP 404', joined)

    def test_opacity_zero_lazy_image_revealed_after_raf_passes_web_health(self):
        buf = io.BytesIO()
        Image.new('RGB', (80, 80), (65, 105, 225)).save(buf, format='PNG')
        valid_png = buf.getvalue()
        report = self._run_health({
            'avatars/fade.png': valid_png,
            'index.html': (
                '<!doctype html><style>body{margin:0}.spacer{height:9500px}#fade{opacity:0}</style>'
                '<main><h1>Accueil</h1><div class="spacer"></div>'
                '<img id="fade" src="/avatars/fade.png" alt="fade" width="80" height="80" loading="lazy">'
                '<img src="/avatars/hidden-missing.png" alt="caché" width="80" height="80" loading="lazy" style="display:none">'
                '<img src="/avatars/invisible-missing.png" alt="invisible" width="80" height="80" loading="lazy" style="visibility:hidden">'
                '</main>'
                '<script>requestAnimationFrame(() => requestAnimationFrame(() => {'
                'document.getElementById("fade").style.opacity = "1";'
                '}));</script>'
            ),
        })
        self.assertEqual('passed', report['state'], report['errors'])
        self.assertEqual([], report['errors'])

    def test_dynamically_appended_images_on_raf_pass_when_valid_and_fail_when_missing(self):
        buf = io.BytesIO()
        Image.new('RGB', (80, 80), (220, 120, 40)).save(buf, format='PNG')
        valid_png = buf.getvalue()
        valid_report = self._run_health({
            'avatars/dynamic.png': valid_png,
            'index.html': (
                '<!doctype html><style>body{margin:0}.spacer{height:9500px}</style>'
                '<main><h1>Accueil</h1><div class="spacer"></div><div id="slot"></div></main>'
                '<script>requestAnimationFrame(() => requestAnimationFrame(() => {'
                'const img = document.createElement("img");'
                'img.src = "/avatars/dynamic.png"; img.alt = "dynamique"; img.width = 80; img.height = 80;'
                'img.loading = "lazy"; document.getElementById("slot").appendChild(img);'
                '}));</script>'
            ),
        })
        self.assertEqual('passed', valid_report['state'], valid_report['errors'])
        self.assertEqual([], valid_report['errors'])

        broken_report = self._run_health({
            'index.html': (
                '<!doctype html><style>body{margin:0}.spacer{height:9500px}</style>'
                '<main><h1>Accueil</h1><div class="spacer"></div><div id="slot"></div></main>'
                '<script>requestAnimationFrame(() => requestAnimationFrame(() => {'
                'const img = document.createElement("img");'
                'img.src = "/avatars/missing-dynamic.png"; img.alt = "manquant"; img.width = 80; img.height = 80;'
                'img.loading = "lazy"; document.getElementById("slot").appendChild(img);'
                '}));</script>'
            ),
        })
        self.assertEqual('failed', broken_report['state'])
        joined = '\n'.join(broken_report['errors'])
        self.assertIn('image cassée', joined)
        self.assertIn('/avatars/missing-dynamic.png', joined)
        self.assertIn('HTTP 404', joined)

    def test_settle_loop_breaks_early_retries_unsettled_and_bounds_passes(self):
        from softwarefactory.design import browser

        class FakePage:
            def __init__(self, settle_results, unsettled_results):
                self.settle_results = list(settle_results)
                self.unsettled_results = list(unsettled_results)
                self.settle_calls = 0
                self.unsettled_calls = 0

            def wait_for_function(self, expr):
                self.waited = expr

            def evaluate(self, script):
                if script == browser.SETTLE_IMAGES_SCRIPT:
                    self.settle_calls += 1
                    return self.settle_results.pop(0)
                if script == browser.HAS_UNSETTLED_IMAGES_SCRIPT:
                    self.unsettled_calls += 1
                    return self.unsettled_results.pop(0)
                return None

        fast = FakePage([{'pending': 0, 'timedOut': False}], [False])
        browser._settle(fast)
        self.assertEqual(1, fast.settle_calls)
        self.assertEqual(1, fast.unsettled_calls)

        delayed = FakePage(
            [{'pending': 0, 'timedOut': False}, {'pending': 1, 'timedOut': False}, {'pending': 0, 'timedOut': False}],
            [True],
        )
        browser._settle(delayed)
        self.assertEqual(3, delayed.settle_calls)
        self.assertEqual(1, delayed.unsettled_calls)

        timed_out = FakePage([{'pending': 1, 'timedOut': True}], [])
        browser._settle(timed_out)
        self.assertEqual(1, timed_out.settle_calls)
        self.assertEqual(0, timed_out.unsettled_calls)

    def test_catches_failed_app_origin_request_cleanly(self):
        report = self._run_health({
            'index.html': (
                '<!doctype html><main><h1>App</h1></main>'
                '<script>fetch("/api/unconfigured", {method:"POST"}).catch(()=>{});</script>'
            ),
        })
        self.assertEqual('failed', report['state'])
        self.assertIn('requête échouée', '\n'.join(report['errors']))
        self.assertIn('POST /api/unconfigured', '\n'.join(report['errors']))

    def test_external_stylesheets_and_requests_are_aborted_without_crashing_route_handler(self):
        from softwarefactory.design import browser
        import inspect

        report = self._run_health({
            'index.html': (
                '<!doctype html>'
                '<head><link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter"></head>'
                '<body><main><h1>Contact</h1></main>'
                '<script>fetch("https://external.example.invalid/ping").catch(()=>{});</script>'
                '<script src="/app.js"></script></body>'
            ),
            'app.js': 'fetch("https://external.example.invalid/from-bundle").catch(()=>{});\n',
        })
        self.assertEqual('passed', report['state'], report['errors'])
        self.assertEqual([], report['errors'])

        class FakeRoute:
            def __init__(self, url):
                self.request = type('Req', (), {'url': url, 'method': 'GET'})()
                self.aborted = False

            def abort(self):
                self.aborted = True

        route = FakeRoute('https://fonts.googleapis.com/css2?family=Inter')
        browser.serve(route, self.repo, {'mounts': {'/': '.'}}, aborted_external=route.request)
        self.assertTrue(route.aborted)
        self.assertIsNotNone(inspect.signature(browser._render_view_width))

    def test_interactive_actions_and_post_fixtures_verify_real_flows(self):
        html = (
            '<!doctype html><main><h1>Tâches</h1>'
            '<input id="title"><button id="save">Enregistrer</button><p id="status">Prêt</p></main>'
            '<script>document.getElementById("save").addEventListener("click", async () => {'
            'const res = await fetch("/api/tasks", {method:"POST", body:document.getElementById("title").value});'
            'const data = await res.json();'
            'document.getElementById("status").textContent = data.saved;'
            '});</script>'
        )
        ok_policy = {
            'mounts': {'/': '.'},
            'fixtures': {'POST /api/tasks': {'saved': 'Sauvegardé'}},
            'views': [{
                'id': 'tasks', 'path': '/', 'ready': 'h1',
                'actions': [
                    {'fill': ['#title', 'Acheter du lait']},
                    {'click': '#save'},
                    {'assert_text': ['#status', 'Sauvegardé']},
                ],
            }],
        }
        report = self._run_health({'index.html': html}, policy=ok_policy)
        self.assertEqual('passed', report['state'], report['errors'])

        bad_policy = json.loads(json.dumps(ok_policy))
        bad_policy['views'][0]['actions'][-1] = {'assert_text': ['#status', 'Autre']}
        failed = self._run_health({'index.html': html + '<!-- v2 -->'}, policy=bad_policy)
        self.assertEqual('failed', failed['state'])
        self.assertIn('texte attendu', '\n'.join(failed['errors']))

    def test_explore_mode_discovers_crashing_linked_subpage(self):
        report = self._run_health({
            'index.html': '<!doctype html><main><h1>Accueil</h1><a href="/broken.html">Détails</a></main>',
            'broken.html': '<!doctype html><main><h1>Détails</h1></main><script>boomUndefined();</script>',
        }, explore=True)
        self.assertEqual('failed', report['state'])
        self.assertIn('boomUndefined', '\n'.join(report['errors']))

    def test_automatic_web_health_blocks_and_repairs_frontend_crash_without_design_config(self):
        class FrontendTeam:
            def __init__(self):
                self.writes = 0

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                if role == 'coordinator':
                    return dict(
                        question='',
                        criteria=['La page affiche Panier'],
                        tasks=[dict(id='ui', instructions='Mettre Panier', files=['index.html'], depends_on=[], visual=True)],
                        proofs=[dict(
                            id='panier',
                            criterion='La page affiche Panier',
                            owner='ui',
                            command=[sys.executable, '-c',
                                     "from pathlib import Path; print('SFACTORY_OBSERVED', 'Panier' in Path('index.html').read_text())"],
                            test_files=[],
                            steps=['Lire index.html'],
                            expected='True',
                            baseline=None,
                        )],
                        recreated_journeys=[],
                        checks=[['true']],
                    )
                if role == 'worker':
                    self.writes += 1
                    if self.writes == 1:
                        (cwd / 'index.html').write_text(
                            '<!doctype html><main><h1>Panier</h1></main><script>crashOnMount();</script>'
                        )
                    else:
                        (cwd / 'index.html').write_text('<!doctype html><main><h1>Panier</h1></main>')
                    return 'ok'
                if role == 'diagnostician':
                    return dict(tasks=['ui'], reason='Corriger l’exception JS au chargement')
                return dict(results=[dict(criterion='La page affiche Panier', passed=True, evidence='ok')], findings=[])

        team = FrontendTeam()
        factory = Factory(self.root / 'state', team)
        factory.register('shop', self.repo, attempts=2)
        result = factory.run(factory.submit('shop', 'Afficher le panier', 'web-1'))
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(2, team.writes)
        self.assertEqual(['failed', 'passed'], [r['state'] for r in result['web_health']])

    def test_design_gate_also_catches_js_runtime_bug_even_with_valid_font(self):
        class DesignCrashTeam:
            def __init__(self):
                self.writes = 0

            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                if role == 'coordinator':
                    return dict(
                        question='',
                        criteria=['Affiche Factures'],
                        tasks=[dict(id='ui', instructions='Factures', files=['index.html'], depends_on=[])],
                        proofs=[dict(
                            id='f', criterion='Affiche Factures', owner='ui', baseline=None, expected='True',
                            command=[sys.executable, '-c', "from pathlib import Path; print('SFACTORY_OBSERVED', 'Factures' in Path('index.html').read_text())"],
                            test_files=[], steps=['Vérifier Factures'],
                        )],
                        recreated_journeys=[], checks=[['true']],
                    )
                if role == 'worker':
                    self.writes += 1
                    script = '<script>throw new Error("crash design")</script>' if self.writes == 1 else ''
                    (cwd / 'index.html').write_text(f'<style>body{{font-family:sans-serif}}</style><main><h1>Factures</h1></main>{script}')
                    return 'ok'
                if role == 'design-reviewer':
                    data = json.loads(prompt.split('\n')[-1])['texts']
                    return dict(copy=[dict(id=k, decision='useful', reason='utile') for k in data], visualIssues=[])
                if role == 'diagnostician':
                    return dict(tasks=['ui'], reason='Corriger crash JS')
                return dict(results=[dict(criterion='Affiche Factures', passed=True, evidence='ok')], findings=[])

        team = DesignCrashTeam()
        factory = Factory(self.root / 'state-design', team)
        factory.register('boutique', self.repo, attempts=2)
        spec = self.root / 'design.json'
        spec.write_text(json.dumps({'views': [{'id': 'factures', 'path': '/', 'ready': 'h1'}]}))
        configure(factory.store, 'boutique', factory.store.profile('boutique'), spec)
        result = factory.run(factory.submit('boutique', 'Factures', 'd-1'))
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(2, team.writes)
        self.assertIn('crash design', '\n'.join(result['design'][0]['errors']))

    def test_multi_target_vite_build_skips_when_optional_and_fails_when_required(self):
        bare, checkout, sha = self._prepare_checkout({
            'web/package.json': json.dumps({'name': 'marcelina', 'scripts': {'build': 'vite build'}}),
            'web/package-lock.json': '{"name":"marcelina","lockfileVersion":3}\n',
            'web/index.html': '<div id="root"></div><script type="module" src="/src/main.jsx"></script>',
            'web/src/main.jsx': 'export const mounted = true;\n',
        }, remove=('index.html',))
        seen_commands = []

        def fake_sandbox(work, cmd, log, deadline, fd):
            seen_commands.append(cmd)
            if 'build' in cmd:
                for target in ('legacy', 'storefront'):
                    out = work / 'web' / 'dist' / target
                    out.mkdir(parents=True, exist_ok=True)
                    (out / 'index.html').write_text(f'<main><h1>{target}</h1></main>')

        profile = {'repo': str(self.repo)}
        optional_folder = self.root / 'health-multi-optional'
        required_folder = self.root / 'health-multi-required'
        with (
            (self.root / 'lock').open('a') as lock,
            patch('softwarefactory.pr_previews.sandbox_check', side_effect=fake_sandbox),
            patch('softwarefactory.web_health.capture') as mock_capture,
        ):
            skipped = web_health.inspect_checkout(
                profile, bare, checkout, sha, optional_folder, None, lock.fileno(), require_web=False
            )
            failed = web_health.inspect_checkout(
                profile, bare, checkout, sha, required_folder, None, lock.fileno(), require_web=True
            )

        mock_capture.assert_not_called()
        expected_pair = [
            ['npm', '--prefix', 'web', 'ci', '--offline'],
            ['npm', '--prefix', 'web', 'run', 'build'],
        ]
        self.assertEqual(expected_pair + expected_pair, seen_commands)
        self.assertEqual('skipped', skipped['state'])
        self.assertEqual([], skipped['errors'])
        self.assertEqual([], skipped['findings'])
        self.assertIn('web/dist/legacy/index.html', skipped['reason'])
        self.assertIn('web/dist/storefront/index.html', skipped['reason'])
        written = json.loads((optional_folder / 'report.json').read_text())
        self.assertEqual('skipped', written['state'])
        self.assertEqual(skipped['reason'], written['reason'])

        self.assertEqual('failed', failed['state'])
        self.assertEqual(1, len(failed['errors']))
        self.assertIn('web/dist/legacy/index.html', failed['errors'][0])
        self.assertIn('web/dist/storefront/index.html', failed['errors'][0])
        self.assertEqual(1, len(failed['findings']))
        self.assertEqual('ui-runtime', failed['findings'][0]['category'])

    def test_ssr_next_build_without_index_html_skips_when_optional(self):
        seen_commands = []

        def fake_sandbox(work, cmd, log, deadline, fd):
            seen_commands.append(cmd)
            if 'build' in cmd:
                next_dir = work / '.next' / 'server'
                next_dir.mkdir(parents=True, exist_ok=True)
                (next_dir / 'app.js').write_text('module.exports = {};\n')

        with (
            patch('softwarefactory.pr_previews.sandbox_check', side_effect=fake_sandbox),
            patch('softwarefactory.web_health.capture') as mock_capture,
        ):
            report = self._run_health({
                'package.json': json.dumps({'name': 'next-app', 'scripts': {'build': 'next build'}}),
                'package-lock.json': '{"name":"next-app","lockfileVersion":3}\n',
                'pages/index.tsx': 'export default function Home() { return null; }\n',
            }, remove=('index.html',), require_web=False)

        mock_capture.assert_not_called()
        self.assertEqual([['npm', 'ci', '--offline'], ['npm', 'run', 'build']], seen_commands)
        self.assertEqual('skipped', report['state'])
        self.assertEqual([], report['errors'])
        self.assertEqual([], report['findings'])
        self.assertIn('sf design configure', report['reason'])

    def test_failing_build_still_fails_when_web_is_optional(self):
        def fake_sandbox(work, cmd, log, deadline, fd):
            if 'build' in cmd:
                raise FactoryError('vite build failed')

        with patch('softwarefactory.pr_previews.sandbox_check', side_effect=fake_sandbox):
            report = self._run_health({
                'web/package.json': json.dumps({'name': 'broken', 'scripts': {'build': 'vite build'}}),
                'web/package-lock.json': '{"name":"broken","lockfileVersion":3}\n',
                'web/index.html': '<div id="root"></div><script type="module" src="/src/main.jsx"></script>',
            }, remove=('index.html',), require_web=False)

        self.assertEqual('failed', report['state'])
        self.assertIn('vite build failed', '\n'.join(report['errors']))
        self.assertEqual(1, len(report['findings']))
        self.assertEqual('ui-runtime', report['findings'][0]['category'])

    def test_unbuilt_index_without_build_script_skips_when_optional_and_fails_when_required(self):
        bare, checkout, sha = self._prepare_checkout({
            'index.html': '<div id="root"></div><script type="module" src="/src/main.jsx"></script>',
        })
        self.assertFalse(web_health.can_auto_render(bare, checkout, sha))
        profile = {'repo': str(self.repo)}
        with (
            (self.root / 'lock').open('a') as lock,
            patch('softwarefactory.web_health.capture') as mock_capture,
        ):
            skipped = web_health.inspect_checkout(
                profile, bare, checkout, sha, self.root / 'health-unbuilt-opt', None, lock.fileno(), require_web=False
            )
            failed = web_health.inspect_checkout(
                profile, bare, checkout, sha, self.root / 'health-unbuilt-req', None, lock.fileno(), require_web=True
            )

        mock_capture.assert_not_called()
        self.assertEqual('skipped', skipped['state'])
        self.assertEqual([], skipped['errors'])
        self.assertEqual([], skipped['findings'])
        self.assertTrue(skipped['reason'])
        self.assertEqual('failed', failed['state'])
        self.assertTrue(failed['errors'])


if __name__ == '__main__':
    unittest.main()
