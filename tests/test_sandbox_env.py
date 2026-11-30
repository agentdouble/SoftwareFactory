import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from softwarefactory import Factory
from softwarefactory.checks import sandbox_check
from softwarefactory.process import git
from softwarefactory.sandbox_env import local_node_modules, normalize_command, prepared_sandbox


class SandboxEnvTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'dev')
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')

    def test_normalize_command_disables_nested_swift_sandbox_once(self):
        self.assertEqual(['swift', 'test', '--disable-sandbox', '--filter', 'Foo'],
                         normalize_command(['swift', 'test', '--filter', 'Foo']))
        self.assertEqual(['swift', 'test', '--disable-sandbox'],
                         normalize_command(['swift', 'test', '--disable-sandbox']))
        self.assertEqual(['python3', '-m', 'unittest'], normalize_command(['python3', '-m', 'unittest']))

    def test_prepared_sandbox_injects_writable_caches_and_cleans_scratch(self):
        (self.repo / 'README.md').write_text('ok\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')
        log = self.root / 'env.log'
        with (self.root / 'lock').open('a') as lock:
            sandbox_check(
                self.repo,
                [
                    sys.executable, '-c',
                    'import os, pathlib; '
                    'paths = [os.environ["CLANG_MODULE_CACHE_PATH"], os.environ["SWIFTPM_MODULECACHE_OVERRIDE"], '
                    'os.environ["SWIFT_PACKAGE_CACHE_PATH"], os.environ["XDG_CACHE_HOME"]]; '
                    'assert all(pathlib.Path(p).is_dir() for p in paths); '
                    'pathlib.Path(paths[0], "probe.pcm").write_text("ok")',
                ],
                log,
                None,
                lock.fileno(),
                repo=str(self.repo),
            )
        self.assertEqual([], list(self.repo.glob('.sfactory-sandbox-*')))
        self.assertEqual('', git(self.repo, 'status', '--porcelain'))

    @unittest.skipUnless(shutil.which('node'), 'node requis')
    def test_node_modules_hydrated_in_isolated_proof_and_check_checkouts_only_when_lock_matches(self):
        (self.repo / 'web').mkdir()
        lock_content = json.dumps({'name': 'demo', 'lockfileVersion': 3}) + '\n'
        (self.repo / 'web' / 'package.json').write_text(json.dumps({'name': 'demo'}))
        (self.repo / 'web' / 'package-lock.json').write_text(lock_content)
        (self.repo / 'web' / 'app.cjs').write_text(
            "const helper = require('demo-helper');\nmodule.exports = helper.greet('SF');\n"
        )
        (self.repo / '.gitignore').write_text('web/node_modules/\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')

        # Local untracked node_modules lives only in source repo
        pkg = self.repo / 'web' / 'node_modules' / 'demo-helper'
        pkg.mkdir(parents=True)
        (pkg / 'index.js').write_text("exports.greet = (n) => 'bonjour-' + n;\n")

        # Isolated checkout (simulating proof/check worktree) has NO node_modules initially
        checkout = self.root / 'checkout'
        git(self.repo, 'worktree', 'add', '--detach', checkout, 'HEAD')
        self.addCleanup(lambda: git(self.repo, 'worktree', 'remove', '--force', checkout))
        self.assertFalse((checkout / 'web' / 'node_modules').exists())
        self.assertEqual(self.repo.resolve() / 'web' / 'node_modules',
                         local_node_modules(self.repo, checkout, 'web', 'package-lock.json'))

        log = self.root / 'node.log'
        with (self.root / 'lock').open('a') as lock:
            sandbox_check(
                checkout,
                ['node', '-e', "const v = require('./web/app.cjs'); console.log('SFACTORY_OBSERVED ' + v)"],
                log,
                None,
                lock.fileno(),
                repo=str(self.repo),
            )
        self.assertIn('SFACTORY_OBSERVED bonjour-SF', log.read_text())
        # Symlink & scratch must be completely cleaned up after sandbox exits
        self.assertFalse((checkout / 'web' / 'node_modules').exists())
        self.assertFalse((checkout / 'web' / 'node_modules').is_symlink())
        self.assertEqual('', git(checkout, 'diff', '--name-only', 'HEAD'))

        # If lockfile differs in checkout, never hydrate mismatched node_modules
        (checkout / 'web' / 'package-lock.json').write_text('{"different": true}\n')
        with prepared_sandbox(checkout, repo=self.repo):
            self.assertFalse((checkout / 'web' / 'node_modules').exists())

    @unittest.skipUnless(shutil.which('node'), 'node requis')
    def test_hydrated_node_modules_allows_writable_vite_cache_inside_sandbox_without_touching_source_repo(self):
        (self.repo / 'frontend').mkdir()
        lock_content = json.dumps({'name': 'demo', 'lockfileVersion': 3}) + '\n'
        (self.repo / 'frontend' / 'package.json').write_text(json.dumps({'name': 'demo'}))
        (self.repo / 'frontend' / 'package-lock.json').write_text(lock_content)
        (self.repo / '.gitignore').write_text('frontend/node_modules/\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')

        source_modules = self.repo / 'frontend' / 'node_modules'
        (source_modules / 'demo-helper').mkdir(parents=True)
        (source_modules / 'demo-helper' / 'index.js').write_text("exports.val = 'vite-ok';\n")
        # Pre-existing .vite-temp in source repo must NOT be symlinked into checkout
        (source_modules / '.vite-temp').mkdir(parents=True)
        (source_modules / '.vite-temp' / 'source-only.mjs').write_text('// source\n')

        checkout = self.root / 'checkout'
        git(self.repo, 'worktree', 'add', '--detach', checkout, 'HEAD')
        self.addCleanup(lambda: git(self.repo, 'worktree', 'remove', '--force', checkout))

        script = (
            "const fs = require('node:fs');"
            "const path = require('node:path');"
            "const helper = require('./frontend/node_modules/demo-helper');"
            "const tempDir = path.join('frontend', 'node_modules', '.vite-temp');"
            "fs.mkdirSync(tempDir, { recursive: true });"
            "fs.writeFileSync(path.join(tempDir, 'vite.config.ts.timestamp.mjs'), 'export default {};');"
            "console.log('SFACTORY_OBSERVED ' + helper.val + ':' + fs.existsSync(path.join(tempDir, 'source-only.mjs')));"
        )
        log = self.root / 'vite-cache.log'
        with (self.root / 'lock').open('a') as lock:
            sandbox_check(checkout, ['node', '-e', script], log, None, lock.fileno(), repo=str(self.repo))

        self.assertIn('SFACTORY_OBSERVED vite-ok:false', log.read_text())
        # Cleanup removes materialized node_modules and never mutates or deletes source repo node_modules
        self.assertFalse((checkout / 'frontend' / 'node_modules').exists())
        self.assertTrue((source_modules / 'demo-helper' / 'index.js').is_file())
        self.assertTrue((source_modules / '.vite-temp' / 'source-only.mjs').is_file())
        self.assertFalse((source_modules / '.vite-temp' / 'vite.config.ts.timestamp.mjs').exists())

    @unittest.skipUnless(shutil.which('node'), 'node requis')
    def test_factory_proof_uses_local_node_modules_without_inconclusive_failure(self):
        (self.repo / 'package.json').write_text(json.dumps({'name': 'demo'}))
        (self.repo / 'package-lock.json').write_text('{"lockfileVersion": 3}\n')
        (self.repo / 'index.cjs').write_text("const helper = require('demo-helper'); module.exports = helper.val;\n")
        (self.repo / '.gitignore').write_text('node_modules/\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')
        pkg = self.repo / 'node_modules' / 'demo-helper'
        pkg.mkdir(parents=True)
        (pkg / 'index.js').write_text("exports.val = 'ok';\n")

        class NodeTeam:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                if role == 'coordinator':
                    return dict(
                        question='',
                        criteria=['Le module retourne fixed'],
                        tasks=[dict(id='fix', instructions='Mettre à jour', files=['index.cjs'], depends_on=[])],
                        proofs=[dict(
                            id='node-proof',
                            criterion='Le module retourne fixed',
                            owner='fix',
                            command=['node', '-e', "console.log('SFACTORY_OBSERVED ' + require('./index.cjs'))"],
                            test_files=[],
                            steps=['Charger index.cjs avec node_modules local'],
                            expected='fixed',
                            baseline='ok',
                        )],
                        recreated_journeys=[],
                        checks=[['node', '-e', "if (require('./index.cjs') !== 'fixed') process.exit(1)"]],
                    )
                if role == 'worker':
                    (cwd / 'index.cjs').write_text(
                        "const helper = require('demo-helper'); module.exports = helper.val === 'ok' ? 'fixed' : 'bad';\n"
                    )
                    return 'ok'
                return dict(results=[dict(criterion='Le module retourne fixed', passed=True, evidence='ok')], findings=[])

        factory = Factory(self.root / 'state', NodeTeam())
        factory.register('node-app', self.repo, attempts=1)
        result = factory.run(factory.submit('node-app', 'Corriger la valeur', 'node-1'))
        self.assertEqual('verified', result['state'], result['feedback'])
        self.assertEqual(['passed', 'passed'], [p['state'] for p in result['proofs']])


if __name__ == '__main__':
    unittest.main()
