import fcntl
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from softwarefactory import Factory
from softwarefactory.checks import (
    DEFAULT_CHECK_TIMEOUT,
    _effective_check_deadline,
    _infer_job_id,
    _infer_store_home,
    _repo_check_lock,
    _sandbox_exec_path,
    _sbpl_quote,
    _seatbelt_profile,
    run_checks,
    sandbox_check,
)
from softwarefactory.process import (
    _collect_descendants,
    _failure_excerpt,
    _log_tail,
    _protected_pids_and_pgids,
    _snapshot_process_table,
    execute,
    failure_excerpt_text,
    git,
    has_active_repo_sandbox_check,
    reap_checkout_processes,
    reap_inactive_repo_processes,
    reap_stale_job_processes,
)
from softwarefactory.storage import FactoryError, Store
from softwarefactory.sandbox_env import (
    base_env,
    canonical_repo_root,
    command_uses_node,
    local_node_modules,
    normalize_command,
    prepared_sandbox,
    worker_cache_env,
)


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

    def test_normalize_command_expands_node_test_directories_and_preserves_other_arguments(self):
        tests_dir = self.repo / 'sandbox' / 'tests'
        (tests_dir / 'nested').mkdir(parents=True)
        (tests_dir / 'node_modules' / 'pkg').mkdir(parents=True)
        (tests_dir / '.hidden').mkdir(parents=True)
        (self.repo / 'sandbox' / 'empty').mkdir(parents=True)
        (self.repo / 'sandbox' / 'spec').mkdir(parents=True)
        outside = self.root / 'outside-tests'
        outside.mkdir()

        for rel in (
            'sandbox/tests/b.test.mjs',
            'sandbox/tests/a.spec.ts',
            'sandbox/tests/nested/test-c.cjs',
            'sandbox/tests/nested/test.js',
            'sandbox/tests/nested/sub.test.mts',
            'sandbox/tests/nested/sub.spec.cts',
            'sandbox/tests/helper.mjs',
            'sandbox/tests/.secret.test.mjs',
            'sandbox/tests/node_modules/pkg/ignored.test.mjs',
            'sandbox/tests/.hidden/ignored.test.mjs',
            'sandbox/empty/helper.mjs',
            'sandbox/spec/flagval.test.mjs',
        ):
            (self.repo / rel).write_text('// fixture\n')
        (outside / 'external.test.mjs').write_text('// outside\n')

        expected_files = [
            'sandbox/tests/a.spec.ts',
            'sandbox/tests/b.test.mjs',
            'sandbox/tests/nested/sub.spec.cts',
            'sandbox/tests/nested/sub.test.mts',
            'sandbox/tests/nested/test-c.cjs',
            'sandbox/tests/nested/test.js',
        ]

        # Without checkout, command is left untouched for backward compatibility.
        self.assertEqual(['node', '--test', 'sandbox/tests'], normalize_command(['node', '--test', 'sandbox/tests']))

        # Bare directory is expanded into sorted relative POSIX paths of matching test files.
        self.assertEqual(
            ['node', '--test', *expected_files],
            normalize_command(['node', '--test', 'sandbox/tests'], checkout=self.repo),
        )
        self.assertEqual(
            ['env', 'NODE_ENV=test', '/usr/local/bin/node', '--test', '--', *expected_files],
            normalize_command(
                ['env', 'NODE_ENV=test', '/usr/local/bin/node', '--test', '--', 'sandbox/tests'],
                checkout=self.repo,
            ),
        )

        # Explicit files, globs, empty directories, missing paths, and paths outside checkout stay untouched.
        for cmd in (
            ['node', '--test', 'sandbox/tests/b.test.mjs'],
            ['node', '--test', 'sandbox/tests/*.test.mjs'],
            ['node', '--test', 'sandbox/empty'],
            ['node', '--test', 'sandbox/missing'],
            ['node', '--test', '../outside-tests'],
            ['node', 'sandbox/tests'],
            ['node', 'script.mjs', '--test', 'sandbox/tests'],
            ['node', '--', '--test', 'sandbox/tests'],
        ):
            self.assertEqual(cmd, normalize_command(cmd, checkout=self.repo))

        # Option flags and values of value-taking flags are never expanded, even if they name a test directory.
        flagged = [
            'node',
            '--test',
            '--test-name-pattern', 'sandbox/spec',
            '--test-reporter', 'sandbox/spec',
            '--test-reporter-destination', 'sandbox/spec',
            '--test-shard', '1/2',
            '--test-timeout', '5000',
            '--test-concurrency', '2',
            '-r', 'sandbox/spec',
            '--require', 'sandbox/spec',
            '--import', 'sandbox/spec',
            '--loader', 'sandbox/spec',
            '--conditions', 'sandbox/spec',
            '-C', 'sandbox/spec',
            '--env-file', 'sandbox/spec',
            '--test-reporter=spec',
            'sandbox/tests',
        ]
        self.assertEqual(
            [*flagged[:-1], *expected_files],
            normalize_command(flagged, checkout=self.repo),
        )

    def test_sandbox_check_normalizes_node_test_directory_with_checkout(self):
        tests_dir = self.repo / 'sandbox' / 'tests'
        tests_dir.mkdir(parents=True)
        (tests_dir / 'mistral.test.mjs').write_text("import test from 'node:test';\ntest('mistral', () => {});\n")
        (tests_dir / 'voix-mistral.test.mjs').write_text("import test from 'node:test';\ntest('voix', () => {});\n")

        captured = []
        log = self.root / 'node-dir-dispatch.log'
        with (self.root / 'lock').open('a') as lock:
            with (
                patch('softwarefactory.checks.execute', side_effect=lambda cmd, *a, **kw: captured.append(list(cmd))),
                patch('softwarefactory.checks._sandbox_exec_path', return_value='/usr/bin/sandbox-exec'),
            ):
                sandbox_check(self.repo, ['node', '--test', 'sandbox/tests'], log, None, lock.fileno())
        self.assertEqual(
            ['--', 'node', '--test', 'sandbox/tests/mistral.test.mjs', 'sandbox/tests/voix-mistral.test.mjs'],
            captured[0][3:],
        )

        if shutil.which('node'):
            run_log = self.root / 'node-dir-real.log'
            normalized = normalize_command(['node', '--test', 'sandbox/tests'], checkout=self.repo)
            with (self.root / 'lock').open('a') as lock:
                execute(normalized, self.repo, run_log, None, lock.fileno())
            output = run_log.read_text()
            self.assertIn('pass 2', output)
            self.assertIn('fail 0', output)

    def test_normalize_command_rewrites_npm_and_npx_prefix_exec_and_rebases_paths(self):
        frontend = self.repo / 'frontend'
        (frontend / 'src' / 'components' / 'formations').mkdir(parents=True)
        (frontend / 'scripts').mkdir(parents=True)
        (frontend / 'src' / 'App.test.tsx').write_text('// test\n')
        (frontend / 'src' / 'components' / 'formations' / 'FormationMediaCover.test.tsx').write_text('// test\n')
        (frontend / 'vitest.config.ts').write_text('export default {};\n')
        (frontend / 'scripts' / 'check.mjs').write_text('// check\n')
        (frontend / 'run-local.sh').write_text('#!/bin/sh\nexit 0\n')
        (self.repo / '-dashpkg').mkdir()
        (self.repo / 'scripts').mkdir()
        (self.repo / 'scripts' / 'root-only.mjs').write_text('// root\n')
        (self.repo / 'scripts' / 'root-vitest.config.ts').write_text('export default {};\n')
        # Root entries with the same names as runner subcommands / non-path flag values must not trigger false aborts.
        (self.repo / 'run').mkdir()
        (self.repo / 'json').write_text('{}\n')
        outside = self.root / 'outside-dir'
        outside.mkdir()

        # Backward compatibility when checkout=None.
        raw_vitest = [
            'npm', '--prefix', 'frontend', 'exec', '--',
            'vitest', 'run', 'src/components/formations/FormationMediaCover.test.tsx',
        ]
        self.assertEqual(raw_vitest, normalize_command(raw_vitest))

        # Rewrites across npm/npx prefix flag spellings, subcommands, -c/--call, leading env, and extra flags.
        rewrites = [
            (
                raw_vitest,
                ['env', '-C', 'frontend', 'npm', 'exec', '--',
                 'vitest', 'run', 'src/components/formations/FormationMediaCover.test.tsx'],
            ),
            (
                ['npm', '--prefix=frontend', 'exec', '--', 'vitest', 'run', 'src/App.test.tsx'],
                ['env', '-C', 'frontend', 'npm', 'exec', '--', 'vitest', 'run', 'src/App.test.tsx'],
            ),
            (
                ['npm', '-C', 'frontend', 'exec', '--', 'vitest', 'run', 'src/App.test.tsx'],
                ['env', '-C', 'frontend', 'npm', 'exec', '--', 'vitest', 'run', 'src/App.test.tsx'],
            ),
            (
                ['npm', '--prefix', 'frontend', 'x', '--', 'vitest', 'run', 'src/App.test.tsx'],
                ['env', '-C', 'frontend', 'npm', 'x', '--', 'vitest', 'run', 'src/App.test.tsx'],
            ),
            (
                ['npm', 'exec', '--prefix', 'frontend', '--', 'vitest', 'run', 'src/App.test.tsx'],
                ['env', '-C', 'frontend', 'npm', 'exec', '--', 'vitest', 'run', 'src/App.test.tsx'],
            ),
            (
                ['npx', '--prefix', 'frontend', 'vitest', 'run', 'src/App.test.tsx'],
                ['env', '-C', 'frontend', 'npx', 'vitest', 'run', 'src/App.test.tsx'],
            ),
            (
                ['npx', '--prefix=frontend', '--', 'vitest', 'run', 'src/App.test.tsx'],
                ['env', '-C', 'frontend', 'npx', '--', 'vitest', 'run', 'src/App.test.tsx'],
            ),
            (
                ['npm', '--prefix', 'frontend', 'exec', '-c', 'vitest run'],
                ['env', '-C', 'frontend', 'npm', 'exec', '-c', 'vitest run'],
            ),
            (
                ['npm', '--prefix', 'frontend', 'exec', '--call=vitest run'],
                ['env', '-C', 'frontend', 'npm', 'exec', '--call=vitest run'],
            ),
            (
                ['env', 'CI=1', 'npm', '--prefix', 'frontend', 'exec', '--', 'vitest', 'run', 'src/App.test.tsx'],
                ['env', '-C', 'frontend', 'env', 'CI=1', 'npm', 'exec', '--', 'vitest', 'run', 'src/App.test.tsx'],
            ),
            (
                ['/opt/homebrew/bin/npm', '--cache', '/tmp/npm-cache', '--prefix', 'frontend',
                 'exec', '-p', 'vitest', '--', 'vitest', 'run', 'src/App.test.tsx'],
                ['env', '-C', 'frontend', '/opt/homebrew/bin/npm', '--cache', '/tmp/npm-cache',
                 'exec', '-p', 'vitest', '--', 'vitest', 'run', 'src/App.test.tsx'],
            ),
            (
                ['npm', '--prefix', str(frontend), 'exec', '--', 'vitest', 'run', 'src/App.test.tsx'],
                ['env', '-C', 'frontend', 'npm', 'exec', '--', 'vitest', 'run', 'src/App.test.tsx'],
            ),
            (
                ['npm', '--prefix', '-dashpkg', 'exec', '--', 'vitest', 'run'],
                ['env', '-C', './-dashpkg', 'npm', 'exec', '--', 'vitest', 'run'],
            ),
            # Rebasing repo-root-relative paths pointing inside target_dir while preserving target_dir-relative paths
            # and non-path pattern/reporter/environment flags.
            (
                [
                    'npm', '--prefix', 'frontend', 'exec', '--',
                    'vitest', 'run',
                    'frontend/src/App.test.tsx',
                    'src/components/formations/FormationMediaCover.test.tsx',
                    '--config=frontend/vitest.config.ts',
                    '--root', 'frontend',
                    '-t', 'frontend',
                    '--testNamePattern=frontend',
                    '-g', 'scripts',
                    '--grep=scripts',
                    '--reporter', 'json',
                    '--reporter=json',
                    '--environment', 'scripts',
                    '--mode', 'scripts',
                ],
                [
                    'env', '-C', 'frontend', 'npm', 'exec', '--',
                    'vitest', 'run',
                    'src/App.test.tsx',
                    'src/components/formations/FormationMediaCover.test.tsx',
                    '--config=vitest.config.ts',
                    '--root', '.',
                    '-t', 'frontend',
                    '--testNamePattern=frontend',
                    '-g', 'scripts',
                    '--grep=scripts',
                    '--reporter', 'json',
                    '--reporter=json',
                    '--environment', 'scripts',
                    '--mode', 'scripts',
                ],
            ),
            (
                ['npm', '--prefix', 'frontend', 'exec', '--', 'frontend/scripts/check.mjs', 'frontend/src/App.test.tsx'],
                ['env', '-C', 'frontend', 'npm', 'exec', '--', 'scripts/check.mjs', 'src/App.test.tsx'],
            ),
            (
                ['npm', '--prefix', 'frontend', 'exec', '--', './frontend/run-local.sh'],
                ['env', '-C', 'frontend', 'npm', 'exec', '--', './run-local.sh'],
            ),
        ]
        for original, expected in rewrites:
            rewritten = normalize_command(original, checkout=self.repo)
            self.assertEqual(expected, rewritten, f'mismatch for {original!r}')
            self.assertTrue(command_uses_node(rewritten), f'command_uses_node should stay True for {rewritten!r}')

        # Cases that must be preserved untouched.
        preserved = [
            ['npm', '--prefix', 'frontend', 'run', 'test'],
            ['npm', '--prefix', 'frontend', 'test'],
            ['npm', '--prefix', 'frontend', 'ci'],
            ['npm', '--prefix', 'frontend', 'install'],
            ['npm', 'exec', '--', 'vitest', 'run', '--prefix', 'frontend'],
            ['npm', 'exec', '--', 'vitest', 'run', '-C', 'frontend'],
            ['npx', 'vitest', 'run', '--prefix', 'frontend'],
            ['npm', '--prefix', '.', 'exec', '--', 'vitest', 'run'],
            ['npm', '--prefix', 'missing-dir', 'exec', '--', 'vitest', 'run'],
            ['npm', '--prefix', '../outside-dir', 'exec', '--', 'vitest', 'run'],
            ['npm', '--prefix', 'frontend', '-w', 'web', 'exec', '--', 'vitest', 'run'],
            ['npm', '--prefix', 'frontend', '--workspace', 'web', 'exec', '--', 'vitest', 'run'],
            ['npm', '--prefix', 'frontend', '--workspace=web', 'exec', '--', 'vitest', 'run'],
            ['npm', '--prefix', 'frontend', '--workspaces', 'exec', '--', 'vitest', 'run'],
            ['npm', '--prefix', 'frontend', 'exec', '-w', 'web', '--', 'vitest', 'run'],
            ['npx', '--prefix', 'frontend', '--workspace=web', 'vitest', 'run'],
            ['env', '-C', 'frontend', 'npm', '--prefix', 'frontend', 'exec', '--', 'vitest', 'run'],
            ['env', '-Cfrontend', 'npm', '--prefix', 'frontend', 'exec', '--', 'vitest', 'run'],
            ['env', '--chdir', 'frontend', 'npm', '--prefix', 'frontend', 'exec', '--', 'vitest', 'run'],
            ['env', '--chdir=frontend', 'npm', '--prefix', 'frontend', 'exec', '--', 'vitest', 'run'],
            ['./bin/npm', '--prefix', 'frontend', 'exec', '--', 'vitest', 'run'],
            ['npm', '--prefix', 'frontend', 'exec', '--', 'node', 'scripts/root-only.mjs'],
            ['npm', '--prefix', 'frontend', 'exec', '--', 'scripts/root-only.mjs'],
            ['npm', '--prefix', 'frontend', 'exec', '--', 'vitest', 'run', '--config=scripts/root-vitest.config.ts'],
            ['npm', '--', '--prefix', 'frontend', 'exec', 'vitest'],
        ]
        for cmd in preserved:
            self.assertEqual(cmd, normalize_command(cmd, checkout=self.repo), f'should preserve {cmd!r}')

    def test_sandbox_check_executes_npm_prefix_exec_inside_prefix_directory(self):
        frontend = self.repo / 'frontend'
        bin_dir = frontend / 'node_modules' / '.bin'
        (frontend / 'src').mkdir(parents=True)
        bin_dir.mkdir(parents=True)
        (frontend / 'package.json').write_text(json.dumps({'name': 'demo-frontend', 'version': '1.0.0'}) + '\n')
        (frontend / 'vitest.config.ts').write_text('export default { test: { environment: "jsdom" } };\n')
        (frontend / 'src' / 'App.test.tsx').write_text('// test\n')
        probe_bin = bin_dir / 'print-cwd'
        probe_bin.write_text(
            '#!/bin/sh\n'
            'echo "PROBE_PWD=$(pwd)"\n'
            'if [ -f vitest.config.ts ]; then echo "PROBE_CONFIG=found"; else echo "PROBE_CONFIG=missing"; fi\n'
            'echo "PROBE_ARGS=$*"\n'
        )
        probe_bin.chmod(0o755)

        check = ['npm', '--prefix', 'frontend', 'exec', '--', 'print-cwd', 'frontend/src/App.test.tsx']
        captured = []
        dispatch_log = self.root / 'npm-prefix-dispatch.log'
        with (self.root / 'lock').open('a') as lock:
            with (
                patch('softwarefactory.checks.execute', side_effect=lambda cmd, *a, **kw: captured.append(list(cmd))),
                patch('softwarefactory.checks._sandbox_exec_path', return_value='/usr/bin/sandbox-exec'),
            ):
                sandbox_check(self.repo, check, dispatch_log, None, lock.fileno())
        self.assertEqual(
            ['--', 'env', '-C', 'frontend', 'npm', 'exec', '--', 'print-cwd', 'src/App.test.tsx'],
            captured[0][3:],
        )

        if shutil.which('npm'):
            run_log = self.root / 'npm-prefix-real.log'
            normalized = normalize_command(check, checkout=self.repo)
            with prepared_sandbox(self.repo) as env, (self.root / 'lock').open('a') as lock:
                execute(normalized, self.repo, run_log, None, lock.fileno(), env=env)
            output = run_log.read_text()
            self.assertIn(f'PROBE_PWD={frontend.resolve()}', output)
            self.assertIn('PROBE_CONFIG=found', output)
            self.assertIn('PROBE_ARGS=src/App.test.tsx', output)

        if shutil.which('npx'):
            npx_log = self.root / 'npx-prefix-real.log'
            npx_normalized = normalize_command(
                ['npx', '--prefix', 'frontend', 'print-cwd', 'frontend/src/App.test.tsx'],
                checkout=self.repo,
            )
            with prepared_sandbox(self.repo) as env, (self.root / 'lock').open('a') as lock:
                execute(npx_normalized, self.repo, npx_log, None, lock.fileno(), env=env)
            npx_output = npx_log.read_text()
            self.assertIn(f'PROBE_PWD={frontend.resolve()}', npx_output)
            self.assertIn('PROBE_CONFIG=found', npx_output)
            self.assertIn('PROBE_ARGS=src/App.test.tsx', npx_output)

    def test_base_env_preserves_go_module_cache_vars(self):
        with patch.dict(
            os.environ,
            {
                'PATH': '/usr/bin',
                'HOME': '/tmp/home',
                'GOPATH': '/custom/gopath',
                'GOMODCACHE': '/custom/gomodcache',
                'UNRELATED_SECRET': 'should-not-leak',
            },
            clear=True,
        ):
            env = base_env()
            self.assertEqual('/custom/gopath', env['GOPATH'])
            self.assertEqual('/custom/gomodcache', env['GOMODCACHE'])
            self.assertNotIn('UNRELATED_SECRET', env)
            with prepared_sandbox(self.repo) as sandbox_env:
                self.assertEqual('/custom/gopath', sandbox_env['GOPATH'])
                self.assertEqual('/custom/gomodcache', sandbox_env['GOMODCACHE'])
                self.assertEqual('off', sandbox_env['GOTELEMETRY'])
                for key in ('GOCACHE', 'GOTMPDIR'):
                    go_dir = Path(sandbox_env[key])
                    self.assertTrue(go_dir.is_dir())
                    self.assertTrue(go_dir.resolve().is_relative_to(self.repo.resolve()))
                    (go_dir / 'probe').write_text('ok')
            self.assertEqual([], list(self.repo.glob('.sfactory-sandbox-*')))

        with patch.dict(os.environ, {'PATH': '/usr/bin'}, clear=True):
            env = base_env()
            self.assertNotIn('GOPATH', env)
            self.assertNotIn('GOMODCACHE', env)

    def test_base_env_preserves_cargo_rustup_vars_and_appends_existing_cargo_bin(self):
        custom_cargo = self.root / 'custom-cargo'
        custom_cargo_bin = custom_cargo / 'bin'
        custom_cargo_bin.mkdir(parents=True)
        custom_rustup = self.root / 'custom-rustup'

        with patch.dict(
            os.environ,
            {
                'PATH': '/usr/bin:/bin',
                'HOME': str(self.root / 'empty-home'),
                'CARGO_HOME': str(custom_cargo),
                'RUSTUP_HOME': str(custom_rustup),
            },
            clear=True,
        ):
            env = base_env()
            self.assertEqual(str(custom_cargo), env['CARGO_HOME'])
            self.assertEqual(str(custom_rustup), env['RUSTUP_HOME'])
            self.assertEqual(
                ['/usr/bin', '/bin', str(custom_cargo_bin)],
                env['PATH'].split(os.pathsep),
            )

        # Already present in PATH (even with trailing slash) -> never duplicated
        with patch.dict(
            os.environ,
            {
                'PATH': f'/usr/bin{os.pathsep}{custom_cargo_bin}/',
                'CARGO_HOME': str(custom_cargo),
            },
            clear=True,
        ):
            env = base_env()
            self.assertEqual(f'/usr/bin{os.pathsep}{custom_cargo_bin}/', env['PATH'])

        # Falls back to HOME/.cargo/bin when CARGO_HOME is unset
        fake_home = self.root / 'home-with-cargo'
        home_cargo_bin = fake_home / '.cargo' / 'bin'
        home_cargo_bin.mkdir(parents=True)
        with patch.dict(
            os.environ,
            {
                'PATH': '/usr/bin',
                'HOME': str(fake_home),
            },
            clear=True,
        ):
            env = base_env()
            self.assertNotIn('CARGO_HOME', env)
            self.assertNotIn('RUSTUP_HOME', env)
            self.assertEqual(['/usr/bin', str(home_cargo_bin)], env['PATH'].split(os.pathsep))

        # Skips non-existent Cargo bin directories
        missing_cargo = self.root / 'missing-cargo'
        with patch.dict(
            os.environ,
            {
                'PATH': '/usr/bin',
                'CARGO_HOME': str(missing_cargo),
            },
            clear=True,
        ):
            env = base_env()
            self.assertEqual(str(missing_cargo), env['CARGO_HOME'])
            self.assertEqual('/usr/bin', env['PATH'])

        with patch.dict(os.environ, {'PATH': '/usr/bin'}, clear=True):
            env = base_env()
            self.assertNotIn('CARGO_HOME', env)
            self.assertNotIn('RUSTUP_HOME', env)
            self.assertEqual('/usr/bin', env['PATH'])

    def test_prepared_sandbox_exposes_writable_cargo_home_overlay_and_offline_mode(self):
        fake_home = self.root / 'cargo-fake-home'
        host_cargo = fake_home / '.cargo'
        (host_cargo / 'registry' / 'cache').mkdir(parents=True)
        (host_cargo / 'registry' / 'cache' / 'demo.crate').write_text('crate-bytes')
        (host_cargo / 'git' / 'db').mkdir(parents=True)
        (host_cargo / 'git' / 'db' / 'repo').write_text('git-data')
        (host_cargo / 'bin').mkdir(parents=True)
        (host_cargo / 'bin' / 'cargo').write_text('#!/bin/sh\n')
        (host_cargo / 'config.toml').write_text('[net]\noffline = true\n')
        host_global_cache = host_cargo / '.global-cache'
        host_global_cache.write_text('original-global-cache')
        host_pkg_cache = host_cargo / '.package-cache'
        host_pkg_cache.write_text('host-pkg-lock')
        host_pkg_mutate = host_cargo / '.package-cache-mutate'
        host_pkg_mutate.write_text('host-mutate-lock')

        with patch.dict(
            os.environ,
            {
                'PATH': '/usr/bin',
                'HOME': str(fake_home),
            },
            clear=True,
        ):
            with prepared_sandbox(self.repo) as sandbox_env:
                self.assertEqual('true', sandbox_env['CARGO_NET_OFFLINE'])
                self.assertNotIn('CARGO_TARGET_DIR', sandbox_env)
                self.assertIn(str(host_cargo / 'bin'), sandbox_env['PATH'].split(os.pathsep))
                cargo_home = Path(sandbox_env['CARGO_HOME'])
                self.assertTrue(cargo_home.is_dir())
                self.assertTrue(cargo_home.resolve().is_relative_to(self.repo.resolve()))

                for name in ('registry', 'git', 'bin', 'config.toml'):
                    entry = cargo_home / name
                    self.assertTrue(entry.is_symlink(), f'{name} should be symlinked')
                    self.assertEqual((host_cargo / name).resolve(), entry.resolve())
                self.assertEqual('crate-bytes', (cargo_home / 'registry' / 'cache' / 'demo.crate').read_text())

                sandbox_global = cargo_home / '.global-cache'
                self.assertTrue(sandbox_global.is_file())
                self.assertFalse(sandbox_global.is_symlink())
                self.assertEqual('original-global-cache', sandbox_global.read_text())
                sandbox_global.write_text('mutated-in-sandbox')

                # Lockfiles must NOT be symlinked so Cargo can create/lock them in scratch
                for lock_name in ('.package-cache', '.package-cache-mutate'):
                    lock_path = cargo_home / lock_name
                    self.assertFalse(lock_path.exists())
                    self.assertFalse(lock_path.is_symlink())
                    lock_path.write_text('sandbox-lock')

            # Scratch cleaned up and host ~/.cargo untouched
            self.assertFalse(cargo_home.exists())
            self.assertEqual([], list(self.repo.glob('.sfactory-sandbox-*')))
            self.assertEqual('original-global-cache', host_global_cache.read_text())
            self.assertEqual('host-pkg-lock', host_pkg_cache.read_text())
            self.assertEqual('host-mutate-lock', host_pkg_mutate.read_text())
            self.assertEqual('crate-bytes', (host_cargo / 'registry' / 'cache' / 'demo.crate').read_text())

            # worker_cache_env must NOT override CARGO_HOME or force CARGO_NET_OFFLINE
            with worker_cache_env() as worker_env:
                self.assertNotIn('CARGO_HOME', worker_env)
                self.assertNotIn('CARGO_NET_OFFLINE', worker_env)

            # OSError while building overlay cleans up cargo-home and degrades gracefully
            with patch('softwarefactory.sandbox_env.os.symlink', side_effect=OSError('symlink denied')):
                with prepared_sandbox(self.repo) as sandbox_env:
                    self.assertEqual('true', sandbox_env['CARGO_NET_OFFLINE'])
                    self.assertNotIn('CARGO_HOME', sandbox_env)
                    scratch_dirs = list(self.repo.glob('.sfactory-sandbox-*'))
                    self.assertEqual(1, len(scratch_dirs))
                    self.assertFalse((scratch_dirs[0] / 'cargo-home').exists())
            self.assertEqual([], list(self.repo.glob('.sfactory-sandbox-*')))

        # Missing host Cargo home leaves CARGO_HOME unset while still enforcing CARGO_NET_OFFLINE
        empty_home = self.root / 'no-cargo-home'
        empty_home.mkdir()
        with patch.dict(os.environ, {'PATH': '/usr/bin', 'HOME': str(empty_home)}, clear=True):
            with prepared_sandbox(self.repo) as sandbox_env:
                self.assertEqual('true', sandbox_env['CARGO_NET_OFFLINE'])
                self.assertNotIn('CARGO_HOME', sandbox_env)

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
                    'root = pathlib.Path.cwd().resolve(); '
                    'paths = [os.environ["CLANG_MODULE_CACHE_PATH"], os.environ["SWIFTPM_MODULECACHE_OVERRIDE"], '
                    'os.environ["SWIFT_PACKAGE_CACHE_PATH"], os.environ["XDG_CACHE_HOME"], '
                    'os.environ["GOCACHE"], os.environ["GOTMPDIR"]]; '
                    'assert os.environ["GOTELEMETRY"] == "off"; '
                    'assert all(pathlib.Path(p).is_dir() and pathlib.Path(p).resolve().is_relative_to(root) for p in paths); '
                    'pathlib.Path(paths[0], "probe.pcm").write_text("ok"); '
                    'pathlib.Path(os.environ["GOCACHE"], "probe").write_text("ok"); '
                    'pathlib.Path(os.environ["GOTMPDIR"], "probe").write_text("ok")',
                ],
                log,
                None,
                lock.fileno(),
                repo=str(self.repo),
            )
        self.assertEqual([], list(self.repo.glob('.sfactory-sandbox-*')))
        self.assertEqual('', git(self.repo, 'status', '--porcelain'))

    @unittest.skipUnless(shutil.which('go'), 'go requis')
    def test_sandbox_check_runs_go_test_with_writable_gocache(self):
        (self.repo / 'go.mod').write_text('module example.com/sfcheck\n\ngo 1.21\n')
        (self.repo / 'sample_test.go').write_text(
            'package sfcheck\n\n'
            'import (\n'
            '\t"os"\n'
            '\t"path/filepath"\n'
            '\t"strings"\n'
            '\t"testing"\n'
            ')\n\n'
            'func TestSample(t *testing.T) {\n'
            '\troot, err := os.Getwd()\n'
            '\tif err != nil {\n'
            '\t\tt.Fatal(err)\n'
            '\t}\n'
            '\tif resolved, err := filepath.EvalSymlinks(root); err == nil {\n'
            '\t\troot = resolved\n'
            '\t}\n'
            '\tfor _, key := range []string{"GOCACHE", "GOTMPDIR"} {\n'
            '\t\tdir := os.Getenv(key)\n'
            '\t\tif resolved, err := filepath.EvalSymlinks(dir); err == nil {\n'
            '\t\t\tdir = resolved\n'
            '\t\t}\n'
            '\t\tif dir == "" || !strings.HasPrefix(dir, root+string(filepath.Separator)) {\n'
            '\t\t\tt.Fatalf("%s=%q not isolated inside %q", key, dir, root)\n'
            '\t\t}\n'
            '\t}\n'
            '\tif got := os.Getenv("GOTELEMETRY"); got != "off" {\n'
            '\t\tt.Fatalf("GOTELEMETRY=%q, want off", got)\n'
            '\t}\n'
            '\tif 1+1 != 2 {\n'
            '\t\tt.Fatal("unexpected math")\n'
            '\t}\n'
            '}\n'
        )
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')
        log = self.root / 'go-test.log'
        with (self.root / 'lock').open('a') as lock:
            sandbox_check(
                self.repo,
                ['go', 'test', './...'],
                log,
                None,
                lock.fileno(),
                repo=str(self.repo),
            )
        output = log.read_text()
        self.assertIn('ok', output)
        self.assertIn('example.com/sfcheck', output)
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

    def test_seatbelt_profile_quotes_paths_protects_git_and_allows_loopback(self):
        self.assertEqual(r'"/tmp/a \"b\" \\c"', _sbpl_quote('/tmp/a "b" \\c'))
        special = self.root / 'repo "quoted" \\dir'
        special.mkdir()
        resolved = special.resolve()
        profile = _seatbelt_profile(special, {'TMPDIR': str(self.root)})

        self.assertIn('(version 1)', profile)
        self.assertIn('(allow default)', profile)
        self.assertIn('(deny file-write*)', profile)
        quoted_root = _sbpl_quote(resolved)
        quoted_git = _sbpl_quote(resolved / '.git')
        self.assertIn(f'(subpath {quoted_root})', profile)
        self.assertIn('(subpath "/tmp")', profile)
        self.assertIn('(subpath "/private/tmp")', profile)
        self.assertEqual(1, profile.count(f'(subpath {_sbpl_quote(self.root.resolve())})'))
        self.assertEqual(1, profile.count(f'(subpath {_sbpl_quote(Path(tempfile.gettempdir()).resolve())})'))
        dedup_profile = _seatbelt_profile(special, {'TMPDIR': tempfile.gettempdir()})
        self.assertEqual(1, dedup_profile.count(f'(subpath {_sbpl_quote(Path(tempfile.gettempdir()).resolve())})'))
        for device in ('/dev/null', '/dev/zero', '/dev/tty', '/dev/ptmx', '/dev/dtracehelper', '/dev/random', '/dev/urandom'):
            self.assertIn(f'(literal "{device}")', profile)
        self.assertIn('(regex #"^/dev/fd/")', profile)
        self.assertIn('(regex #"^/dev/ttys[0-9]+$")', profile)

        allow_write_idx = profile.index('(allow file-write*')
        deny_git_block = f'(deny file-write*\n  (literal {quoted_git})\n  (subpath {quoted_git})\n)'
        self.assertIn(deny_git_block, profile)
        deny_git_idx = profile.index(deny_git_block)
        self.assertGreater(deny_git_idx, allow_write_idx)
        for pty_rule in ('(literal "/dev/ptmx")', '(regex #"^/dev/ttys[0-9]+$")'):
            rule_idx = profile.index(pty_rule)
            self.assertGreater(rule_idx, allow_write_idx)
            self.assertLess(rule_idx, deny_git_idx)

        deny_net_idx = profile.index('(deny network*)')
        for rule in (
            '(allow system-socket (socket-domain AF_UNIX))',
            '(allow network-bind (local ip "*:*"))',
            '(allow network-inbound (local ip "localhost:*"))',
            '(allow network-outbound (local ip "localhost:*"))',
            '(deny network-outbound (remote ip))',
            '(allow network-outbound (remote ip "localhost:*"))',
            '(allow network-bind (local unix-socket))',
            '(allow network-inbound (local unix-socket))',
            '(allow network-outbound (remote unix-socket))',
        ):
            self.assertIn(rule, profile)
            self.assertGreater(profile.index(rule), deny_net_idx)
        self.assertLess(
            profile.index('(allow network-outbound (local ip "localhost:*"))'),
            profile.index('(deny network-outbound (remote ip))'),
        )
        self.assertLess(
            profile.index('(deny network-outbound (remote ip))'),
            profile.index('(allow network-outbound (remote ip "localhost:*"))'),
        )

    def test_seatbelt_profile_allows_pty_allocation_on_macos(self):
        sandbox_exec = _sandbox_exec_path()
        if sys.platform != 'darwin' or not sandbox_exec:
            self.skipTest('macOS sandbox-exec requis')
        profile = _seatbelt_profile(self.repo)
        script = (
            'import os, pty, select\n'
            'master, slave = pty.openpty()\n'
            'try:\n'
            '    name = os.ttyname(slave)\n'
            '    assert name.startswith("/dev/ttys"), name\n'
            '    os.write(slave, b"openpty-ok\\n")\n'
            '    r, _, _ = select.select([master], [], [], 2.0)\n'
            '    assert r, "timeout reading openpty"\n'
            '    assert b"openpty-ok" in os.read(master, 64)\n'
            'finally:\n'
            '    os.close(slave)\n'
            '    os.close(master)\n'
            'pid, fd = pty.fork()\n'
            'if pid == 0:\n'
            '    os.write(1, b"forkpty-ok\\n")\n'
            '    os._exit(0)\n'
            'try:\n'
            '    chunks = []\n'
            '    while True:\n'
            '        r, _, _ = select.select([fd], [], [], 2.0)\n'
            '        if not r:\n'
            '            break\n'
            '        try:\n'
            '            chunk = os.read(fd, 64)\n'
            '        except OSError:\n'
            '            break\n'
            '        if not chunk:\n'
            '            break\n'
            '        chunks.append(chunk)\n'
            '    _, status = os.waitpid(pid, 0)\n'
            '    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status\n'
            '    assert b"forkpty-ok" in b"".join(chunks), chunks\n'
            'finally:\n'
            '    os.close(fd)\n'
            'print("PTY_OK")\n'
        )
        result = subprocess.run(
            [sandbox_exec, '-p', profile, '--', sys.executable, '-c', script],
            cwd=self.repo,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if result.returncode != 0 and 'sandbox_apply: Operation not permitted' in result.stderr:
            self.skipTest('sandbox-exec imbriqué interdit dans cet environnement')
        self.assertEqual(0, result.returncode, result.stderr or result.stdout)
        self.assertIn('PTY_OK', result.stdout)

    def test_sandbox_check_dispatch_prefers_seatbelt_on_macos_and_sets_srt_local_binding(self):
        log = self.root / 'dispatch.log'
        with (self.root / 'lock').open('a') as lock:
            captured = []

            def fake_execute(command, cwd, logfile, deadline, lock_fd, env=None):
                entry = {'command': command, 'cwd': cwd, 'env': env}
                if command[0] == 'srt':
                    entry['srt_policy'] = json.loads(Path(command[2]).read_text())
                captured.append(entry)

            with patch('softwarefactory.checks.execute', side_effect=fake_execute):
                with patch('softwarefactory.checks._sandbox_exec_path', return_value='/usr/bin/sandbox-exec'), \
                        patch('softwarefactory.checks.shutil.which', return_value='/usr/local/bin/codex'):
                    sandbox_check(self.repo, ['go', 'test', './...'], log, None, lock.fileno())
                self.assertEqual('/usr/bin/sandbox-exec', captured[-1]['command'][0])
                self.assertEqual('-p', captured[-1]['command'][1])
                self.assertEqual(['--', 'go', 'test', './...'], captured[-1]['command'][3:])

                with patch('softwarefactory.checks._sandbox_exec_path', return_value=None), \
                        patch('softwarefactory.checks.shutil.which', side_effect=lambda name: '/usr/bin/codex' if name == 'codex' else None):
                    sandbox_check(self.repo, ['go', 'test', './...'], log, None, lock.fileno())
                self.assertEqual(['codex', 'sandbox', '-P', ':workspace', '-C', str(self.repo), '--', 'go', 'test', './...'],
                                 captured[-1]['command'])

                with patch('softwarefactory.checks._sandbox_exec_path', return_value=None), \
                        patch('softwarefactory.checks.shutil.which', side_effect=lambda name: '/usr/bin/srt' if name == 'srt' else None):
                    sandbox_check(self.repo, ['go', 'test', './...'], log, None, lock.fileno())
                self.assertEqual('srt', captured[-1]['command'][0])
                self.assertEqual(
                    {'allowedDomains': [], 'deniedDomains': [], 'allowLocalBinding': True},
                    captured[-1]['srt_policy']['network'],
                )
                self.assertEqual(['.git'], captured[-1]['srt_policy']['filesystem']['denyWrite'])

    def test_sandbox_check_allows_local_loopback_http_server(self):
        (self.repo / 'README.md').write_text('ok\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')
        log = self.root / 'loopback.log'
        script = (
            'import http.client, http.server, threading\n'
            'class Handler(http.server.BaseHTTPRequestHandler):\n'
            '    def do_GET(self):\n'
            '        payload = b"loopback-ok"\n'
            '        self.send_response(200)\n'
            '        self.send_header("Content-Length", str(len(payload)))\n'
            '        self.end_headers()\n'
            '        self.wfile.write(payload)\n'
            '    def log_message(self, *args):\n'
            '        pass\n'
            'server = http.server.HTTPServer(("127.0.0.1", 0), Handler)\n'
            'port = server.server_address[1]\n'
            'thread = threading.Thread(target=server.serve_forever, daemon=True)\n'
            'thread.start()\n'
            'try:\n'
            '    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)\n'
            '    conn.request("GET", "/ping")\n'
            '    resp = conn.getresponse()\n'
            '    body = resp.read()\n'
            '    conn.close()\n'
            '    assert resp.status == 200 and body == b"loopback-ok", (resp.status, body)\n'
            '    print("LOOPBACK_OK")\n'
            'finally:\n'
            '    server.shutdown()\n'
            '    server.server_close()\n'
            '    thread.join(timeout=5)\n'
        )
        with (self.root / 'lock').open('a') as lock:
            sandbox_check(self.repo, [sys.executable, '-c', script], log, None, lock.fileno(), repo=str(self.repo))
        self.assertIn('LOOPBACK_OK', log.read_text())

    def test_sandbox_check_denies_git_writes_and_external_network(self):
        (self.repo / 'README.md').write_text('ok\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')
        log = self.root / 'security.log'
        script = (
            'import errno, pathlib, socket, sys\n'
            'try:\n'
            '    pathlib.Path(".git/sf-probe").write_text("blocked")\n'
            'except PermissionError:\n'
            '    pass\n'
            'else:\n'
            '    raise AssertionError(".git write unexpectedly succeeded")\n'
            'sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n'
            'sock.settimeout(2.0)\n'
            'try:\n'
            '    sock.connect(("1.1.1.1", 80))\n'
            'except PermissionError:\n'
            '    pass\n'
            'except OSError as exc:\n'
            '    if sys.platform == "darwin" or exc.errno not in (errno.EPERM, errno.EACCES, errno.ENETUNREACH, errno.EHOSTUNREACH):\n'
            '        raise\n'
            'else:\n'
            '    raise AssertionError("external network connection unexpectedly succeeded")\n'
            'finally:\n'
            '    sock.close()\n'
            'print("SECURITY_OK")\n'
        )
        with (self.root / 'lock').open('a') as lock:
            sandbox_check(self.repo, [sys.executable, '-c', script], log, None, lock.fileno(), repo=str(self.repo))
        self.assertIn('SECURITY_OK', log.read_text())
        self.assertFalse((self.repo / '.git' / 'sf-probe').exists())

        checkout = self.root / 'checkout-ro-git'
        git(self.repo, 'worktree', 'add', '--detach', checkout, 'HEAD')
        self.addCleanup(lambda: git(self.repo, 'worktree', 'remove', '--force', checkout))
        worktree_log = self.root / 'worktree-git.log'
        worktree_script = (
            'import pathlib\n'
            'try:\n'
            '    pathlib.Path(".git").write_text("tampered")\n'
            'except PermissionError:\n'
            '    print("WORKTREE_GIT_DENIED")\n'
            'else:\n'
            '    raise AssertionError("worktree .git file write unexpectedly succeeded")\n'
        )
        with (self.root / 'lock').open('a') as lock:
            sandbox_check(checkout, [sys.executable, '-c', worktree_script], worktree_log, None, lock.fileno(), repo=str(self.repo))
        self.assertIn('WORKTREE_GIT_DENIED', worktree_log.read_text())
        self.assertTrue((checkout / '.git').read_text().startswith('gitdir:'))

    def test_effective_check_deadline_bounds_unbounded_checks_and_respects_tighter_deadline(self):
        import time

        now = time.monotonic()
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('SF_CHECK_TIMEOUT', None)
            bounded = _effective_check_deadline(None)
            self.assertIsNotNone(bounded)
            self.assertGreater(bounded, now + DEFAULT_CHECK_TIMEOUT - 5)
            self.assertLess(bounded, now + DEFAULT_CHECK_TIMEOUT + 5)

            tighter = now + 30
            self.assertEqual(tighter, _effective_check_deadline(tighter))

        with patch.dict(os.environ, {'SF_CHECK_TIMEOUT': '45'}):
            custom = _effective_check_deadline(None)
            self.assertIsNotNone(custom)
            self.assertGreater(custom, now + 40)
            self.assertLess(custom, now + 50)

    def test_sandbox_check_times_out_hung_process_group_and_surfaces_log_tail(self):
        import time

        pid_file = self.root / 'grandchild.pid'
        log = self.root / 'hung.log'
        script = (
            'import pathlib, subprocess, sys, time\n'
            f'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])\n'
            f'pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n'
            'print("HUNG_MARKER_BEFORE_SLEEP", flush=True)\n'
            'time.sleep(60)\n'
        )
        with (self.root / 'lock').open('a') as lock:
            with self.assertRaises(FactoryError) as ctx:
                sandbox_check(
                    self.repo,
                    [sys.executable, '-c', script],
                    log,
                    None,
                    lock.fileno(),
                    repo=str(self.repo),
                    check_timeout=0.6,
                )
        self.assertIn('temps maximal atteint (hung.log)', str(ctx.exception))
        self.assertIn('HUNG_MARKER_BEFORE_SLEEP', str(ctx.exception))
        self.assertTrue(pid_file.exists())
        grandchild_pid = int(pid_file.read_text().strip())
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        with self.assertRaises(ProcessLookupError):
            os.kill(grandchild_pid, 0)

    def test_execute_cleans_up_stray_background_child_after_normal_exit(self):
        import time

        pid_file = self.root / 'stray.pid'
        log = self.root / 'stray.log'
        script = (
            'import pathlib, subprocess, sys\n'
            'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])\n'
            f'pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n'
            'print("PARENT_DONE", flush=True)\n'
        )
        with (self.root / 'lock').open('a') as lock:
            execute([sys.executable, '-c', script], self.repo, log, time.monotonic() + 10, lock.fileno())
        self.assertIn('PARENT_DONE', log.read_text())
        stray_pid = int(pid_file.read_text().strip())
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                os.kill(stray_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        with self.assertRaises(ProcessLookupError):
            os.kill(stray_pid, 0)

    def test_prepared_sandbox_sets_writable_npm_config_logs_dir_inside_scratch(self):
        with prepared_sandbox(self.repo) as sandbox_env:
            npm_logs = Path(sandbox_env['npm_config_logs_dir'])
            self.assertTrue(npm_logs.is_dir())
            self.assertTrue(npm_logs.resolve().is_relative_to(self.repo.resolve()))
            self.assertTrue(any(part.startswith('.sfactory-sandbox-') for part in npm_logs.parts))
            (npm_logs / 'probe-debug.log').write_text('ok')
            self.assertTrue((npm_logs / 'probe-debug.log').is_file())
        self.assertFalse(npm_logs.exists())
        self.assertEqual([], list(self.repo.glob('.sfactory-sandbox-*')))

    def test_local_node_modules_reuses_matching_sibling_worker_worktree(self):
        (self.repo / 'frontend').mkdir()
        lock_v1 = json.dumps({'name': 'demo', 'lockfileVersion': 3, 'packages': {'': {'version': '1.0.0'}}}) + '\n'
        lock_v2 = json.dumps({'name': 'demo', 'lockfileVersion': 3, 'packages': {'': {'version': '2.0.0'}}}) + '\n'
        (self.repo / 'frontend' / 'package.json').write_text(json.dumps({'name': 'demo'}))
        (self.repo / 'frontend' / 'package-lock.json').write_text(lock_v1)
        (self.repo / '.gitignore').write_text('frontend/node_modules/\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')

        stale = self.repo / 'frontend' / 'node_modules' / 'old-pkg'
        stale.mkdir(parents=True)
        (stale / 'index.js').write_text('module.exports = "old";\n')

        attempt = self.root / 'attempt-1'
        attempt.mkdir()
        verify = attempt / 'verify'
        git(self.repo, 'worktree', 'add', '--detach', verify, 'HEAD')
        self.addCleanup(lambda: git(self.repo, 'worktree', 'remove', '--force', verify))
        (verify / 'frontend' / 'package-lock.json').write_text(lock_v2)

        # No sibling tree-* yet -> mismatched repo node_modules is never returned
        self.assertIsNone(local_node_modules(self.repo, verify, 'frontend', 'package-lock.json'))

        sibling = attempt / 'tree-frontend-vitest'
        (sibling / 'frontend' / 'node_modules' / 'vitest').mkdir(parents=True)
        (sibling / 'frontend' / 'node_modules' / 'vitest' / 'index.js').write_text('module.exports = "vitest";\n')
        (sibling / 'frontend' / 'node_modules' / '.vitest').mkdir(parents=True)
        (sibling / 'frontend' / 'node_modules' / '.vitest' / 'cache.json').write_text('{}')
        (sibling / 'frontend' / 'package-lock.json').write_text(lock_v2)

        expected_modules = sibling.resolve() / 'frontend' / 'node_modules'
        self.assertEqual(expected_modules, local_node_modules(self.repo, verify, 'frontend', 'package-lock.json'))

        # Proof checkout nested under attempt/proofs/<stage>/<id>/checkout also finds sibling tree-*
        proof_checkout = attempt / 'proofs' / 'candidate' / 'ui-proof' / 'checkout'
        (proof_checkout / 'frontend').mkdir(parents=True)
        (proof_checkout / 'frontend' / 'package-lock.json').write_text(lock_v2)
        self.assertEqual(expected_modules, local_node_modules(self.repo, proof_checkout, 'frontend', 'package-lock.json'))

        with prepared_sandbox(verify, repo=self.repo):
            self.assertTrue((verify / 'frontend' / 'node_modules' / 'vitest' / 'index.js').is_file())
            self.assertFalse((verify / 'frontend' / 'node_modules' / 'old-pkg').exists())
            self.assertFalse((verify / 'frontend' / 'node_modules' / '.vitest').exists())
        self.assertFalse((verify / 'frontend' / 'node_modules').exists())
        self.assertFalse((verify / 'frontend' / 'node_modules').is_symlink())

    def test_command_uses_node_recognizes_node_toolchains_and_skips_direct_installs(self):
        for cmd in (
            ['npm', '--prefix', 'frontend', 'run', 'build'],
            ['npm', '--prefix', 'frontend', 'test'],
            ['npx', 'vitest', 'run'],
            ['pnpm', '--dir', 'web', 'build'],
            ['yarn', '--cwd', 'frontend', 'test'],
            ['bun', 'test'],
            ['node', '--test', 'sandbox/tests/check-module.test.mjs'],
            ['vitest', 'run'],
            ['jest'],
            ['vite', 'build'],
            ['tsc', '-b'],
            ['make', 'test'],
            ['env', 'CI=1', 'npm', 'run', 'build'],
            ['sh', '-c', 'cd frontend && npm test'],
        ):
            self.assertTrue(command_uses_node(cmd), f'expected Node toolchain match for {cmd!r}')

        for cmd in (
            [],
            ['go', 'test', './...'],
            ['python3', '-m', 'unittest'],
            ['pytest'],
            ['swift', 'test'],
            ['npm', '--prefix', 'frontend', 'ci', '--offline'],
            ['pnpm', '--dir', 'web', 'install', '--frozen-lockfile'],
            ['yarn', 'install', '--frozen-lockfile'],
            ['bun', 'install', '--frozen-lockfile'],
            ['sh', '-c', 'pytest -q'],
        ):
            self.assertFalse(command_uses_node(cmd), f'unexpected Node toolchain match for {cmd!r}')

    def test_sandbox_check_lockfile_install_fallback_caches_materializes_and_cleans_up(self):
        (self.repo / 'frontend' / 'src').mkdir(parents=True)
        lock_v1 = json.dumps({'name': 'demo', 'lockfileVersion': 3, 'packages': {'': {'version': '1.0.0'}}}) + '\n'
        lock_v2 = json.dumps({'name': 'demo', 'lockfileVersion': 3, 'packages': {'': {'version': '2.0.0'}}}) + '\n'
        lock_v3 = json.dumps({'name': 'demo', 'lockfileVersion': 3, 'packages': {'': {'version': '3.0.0'}}}) + '\n'
        (self.repo / 'frontend' / 'package.json').write_text(json.dumps({'name': 'demo', 'scripts': {'build': 'tsc -b'}}))
        (self.repo / 'frontend' / 'package-lock.json').write_text(lock_v1)
        (self.repo / 'frontend' / 'src' / 'candidate-only.ts').write_text('export const secret = 1;\n')
        (self.repo / '.gitignore').write_text('frontend/node_modules/\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')

        # Source repo has stale node_modules for lock_v1
        stale = self.repo / 'frontend' / 'node_modules' / 'old-pkg'
        stale.mkdir(parents=True)
        (stale / 'index.js').write_text('module.exports = "stale";\n')

        attempt = self.root / 'attempt-1'
        attempt.mkdir()
        checkout = attempt / 'verify'
        git(self.repo, 'worktree', 'add', '--detach', checkout, 'HEAD')
        self.addCleanup(lambda: git(self.repo, 'worktree', 'remove', '--force', checkout))
        (checkout / 'frontend' / 'package-lock.json').write_text(lock_v2)
        git(checkout, 'add', 'frontend/package-lock.json')
        git(checkout, 'commit', '-m', 'update lockfile')
        candidate_sha = git(checkout, 'rev-parse', 'HEAD')

        install_calls = []

        def fake_installer(cmd, cwd, logfile, deadline, lock_fd, env=None):
            staging = Path(cwd)
            entries = sorted(p.name for p in staging.iterdir())
            install_calls.append({'cmd': list(cmd), 'entries': entries, 'env': dict(env or {})})
            # Isolated staging directory must contain only package.json and lockfile
            self.assertEqual(['package-lock.json', 'package.json'], entries)
            if '--offline' in cmd:
                raise FactoryError('npm a quitté avec le code 1: ENOTCACHED')
            if (staging / 'package-lock.json').read_text() == lock_v3:
                raise FactoryError('npm a quitté avec le code 1: invalid lockfile')
            bin_dir = staging / 'node_modules' / '.bin'
            bin_dir.mkdir(parents=True)
            (bin_dir / 'tsc').write_text('#!/bin/sh\nexit 0\n')
            vitest_dir = staging / 'node_modules' / 'vitest'
            vitest_dir.mkdir(parents=True)
            (vitest_dir / 'index.js').write_text('module.exports = "vitest-v2";\n')

        check_observations = []

        def fake_check_execute(cmd, cwd, logfile, deadline, lock_fd, env=None):
            root = Path(cwd)
            npm_logs = Path(env['npm_config_logs_dir'])
            self.assertTrue(npm_logs.is_dir())
            self.assertTrue(npm_logs.resolve().is_relative_to(root.resolve()))
            check_observations.append({
                'cmd': list(cmd),
                'has_tsc': (root / 'frontend' / 'node_modules' / '.bin' / 'tsc').is_file(),
                'has_vitest': (root / 'frontend' / 'node_modules' / 'vitest' / 'index.js').is_file(),
                'has_stale': (root / 'frontend' / 'node_modules' / 'old-pkg').exists(),
                'has_node_modules': (root / 'frontend' / 'node_modules').exists(),
            })
            Path(logfile).write_text('PASS\n')

        class DummyStore:
            def __init__(self):
                self.events = []

            def record(self, job, kind, detail):
                self.events.append((job, kind, detail))

        store = DummyStore()
        with (self.root / 'lock').open('a') as lock:
            with patch('softwarefactory.sandbox_env.execute', side_effect=fake_installer), \
                    patch('softwarefactory.checks.execute', side_effect=fake_check_execute), \
                    patch('softwarefactory.checks._sandbox_exec_path', return_value='/usr/bin/sandbox-exec'):
                reports = run_checks(
                    store,
                    'job-1',
                    candidate_sha,
                    [
                        ['npm', '--prefix', 'frontend', 'run', 'build'],
                        ['npm', '--prefix', 'frontend', 'test'],
                    ],
                    checkout,
                    attempt,
                    None,
                    lock.fileno(),
                    repo=str(self.repo),
                )

        self.assertEqual(2, len(reports))
        # First check tried offline then fell back to online; second check reused cached node_modules
        self.assertEqual(
            [
                ['npm', 'ci', '--offline', '--no-audit', '--no-fund', '--ignore-scripts'],
                ['npm', 'ci', '--no-audit', '--no-fund', '--ignore-scripts'],
            ],
            [call['cmd'] for call in install_calls],
        )
        self.assertEqual(2, len(check_observations))
        for obs in check_observations:
            self.assertTrue(obs['has_tsc'])
            self.assertTrue(obs['has_vitest'])
            self.assertFalse(obs['has_stale'])
        # Materialized node_modules and scratch must be cleaned up after exit
        self.assertFalse((checkout / 'frontend' / 'node_modules').exists())
        self.assertFalse((checkout / 'frontend' / 'node_modules').is_symlink())
        self.assertEqual([], list(checkout.glob('.sfactory-sandbox-*')))
        self.assertEqual('', git(checkout, 'diff', '--name-only', 'HEAD'))
        self.assertEqual('', git(checkout, 'status', '--porcelain'))
        self.assertTrue((attempt / '.sfactory-node-cache').is_dir())

        # When both offline and online install fail (e.g. invalid lockfile), leave node_modules absent
        (checkout / 'frontend' / 'package-lock.json').write_text(lock_v3)
        check_observations.clear()
        with (self.root / 'lock').open('a') as lock:
            with patch('softwarefactory.sandbox_env.execute', side_effect=fake_installer), \
                    patch('softwarefactory.checks.execute', side_effect=fake_check_execute), \
                    patch('softwarefactory.checks._sandbox_exec_path', return_value='/usr/bin/sandbox-exec'):
                sandbox_check(
                    checkout,
                    ['npm', '--prefix', 'frontend', 'run', 'build'],
                    attempt / 'check-invalid.log',
                    None,
                    lock.fileno(),
                    repo=str(self.repo),
                )
        self.assertEqual(1, len(check_observations))
        self.assertFalse(check_observations[0]['has_node_modules'])
        self.assertFalse(check_observations[0]['has_stale'])
        self.assertFalse((checkout / 'frontend' / 'node_modules').exists())

    def test_execute_surfaces_failure_excerpt_before_trailing_noise_and_preserves_short_logs(self):
        log = self.root / 'go-fail.log'
        script = (
            'import sys\n'
            'print("=== RUN   TestSendMessageRollbackFailureSurfacedIn502")\n'
            'print("--- FAIL: TestSendMessageRollbackFailureSurfacedIn502 (0.00s)")\n'
            'print("    capacity_test.go:2030: expected 502 error to surface rollback error")\n'
            'print("--- PASS: TestBrandPrepareExport (0.00s)", flush=True)\n'
            'for i in range(60):\n'
            '    print(f"2026/12/01 19:19:15 [relay conv-{i}] Pi SSE disconnected, reconnecting...", file=sys.stderr, flush=True)\n'
            'print("FAIL")\n'
            'print("FAIL\\tformable/backend/internal/api\\t20.104s")\n'
            'print("FAIL", flush=True)\n'
            'sys.exit(1)\n'
        )
        with (self.root / 'lock').open('a') as lock:
            with self.assertRaises(FactoryError) as ctx:
                execute([sys.executable, '-c', script], self.repo, log, None, lock.fileno())

        self.assertNotIn('--- FAIL:', _log_tail(log, limit=1200))
        message = str(ctx.exception)
        prefix = f'{sys.executable} a quitté avec le code 1: '
        self.assertTrue(message.startswith(prefix), message)
        body = message[len(prefix):]
        self.assertIn('--- FAIL: TestSendMessageRollbackFailureSurfacedIn502 (0.00s)', body)
        self.assertIn('capacity_test.go:2030: expected 502 error to surface rollback error', body)
        self.assertIn('FAIL\tformable/backend/internal/api\t20.104s', body)
        self.assertNotIn('--- PASS: TestBrandPrepareExport', body)
        self.assertLessEqual(len(body), 3600)

        short_log = self.root / 'short-fail.log'
        with (self.root / 'lock').open('a') as lock:
            with self.assertRaises(FactoryError) as short_ctx:
                execute(
                    [sys.executable, '-c', 'import sys; print("short failure output"); sys.exit(2)'],
                    self.repo,
                    short_log,
                    None,
                    lock.fileno(),
                )
        self.assertEqual(f'{sys.executable} a quitté avec le code 2: short failure output', str(short_ctx.exception))

        tail_only_log = self.root / 'tail-only.log'
        tail_only_log.write_text(
            ''.join(f'--- PASS: TestNoise{i:03d} (0.00s)\n' for i in range(80))
            + '--- FAIL: TestLate (0.00s)\n    late_test.go:12: boom\nFAIL\texample/pkg\t0.1s\n',
            encoding='utf-8',
        )
        self.assertEqual(_log_tail(tail_only_log, limit=1200), _failure_excerpt(tail_only_log, tail_limit=1200))

    def test_failure_excerpt_deduplicates_bounds_and_matches_multi_language_markers(self):
        dedup_log = self.root / 'dedup.log'
        repeated = 'ERROR timeout contacting backend\n    retrying in 10ms\n' * 30
        trailing_noise = ''.join(f'INFO noise line {i:03d} padding text here\n' for i in range(60))
        dedup_log.write_text(
            repeated
            + '--- FAIL: TestReal (0.00s)\n    real_test.go:42: got 500, want 200\n'
            + '--- PASS: TestAfter (0.00s)\n'
            + trailing_noise
            + 'FAIL\texample/pkg\t1.0s\n',
            encoding='utf-8',
        )
        excerpt = _failure_excerpt(dedup_log, tail_limit=1200, max_excerpt=2400)
        self.assertEqual(1, excerpt.count('ERROR timeout contacting backend'))
        self.assertIn('--- FAIL: TestReal (0.00s)', excerpt)
        self.assertIn('real_test.go:42: got 500, want 200', excerpt)
        self.assertIn('FAIL\texample/pkg\t1.0s', excerpt)
        self.assertLessEqual(len(excerpt), 3600)

        multi_log = self.root / 'multi.log'
        multi_log.write_text(
            'Traceback (most recent call last):\n'
            '  File "app.py", line 14, in run\n'
            '    assert False\n'
            'AssertionError: bad state\n'
            '=== RUN   TestNext\n'
            "Test Case '-[AuthTests testLogin]' failed (0.012 seconds).\n"
            '=== CONT  TestCont\n'
            'error[E0308]: mismatched types\n'
            '  --> src/lib.rs:9:5\n'
            '--- PASS: TestRustOk\n'
            '  × should render modal 12ms\n'
            '    AssertionError: expected visible\n'
            '--- PASS: TestDone\n'
            + trailing_noise,
            encoding='utf-8',
        )
        multi_excerpt = _failure_excerpt(multi_log, tail_limit=600, max_excerpt=1200)
        self.assertIn('Traceback (most recent call last):', multi_excerpt)
        self.assertIn('AssertionError: bad state', multi_excerpt)
        self.assertIn("Test Case '-[AuthTests testLogin]' failed", multi_excerpt)
        self.assertIn('error[E0308]: mismatched types', multi_excerpt)
        self.assertIn('× should render modal 12ms', multi_excerpt)
        self.assertLessEqual(len(multi_excerpt), 1800)

    def test_failure_excerpt_matches_node_test_tap_not_ok_and_spec_heavy_x(self):
        passing_suites = ''.join(
            f'# Subtest: sandbox/suite-{i:02d}\n'
            f'    ok 1 - passing case {i:02d} with extra output padding to exceed tail limit\n'
            f'      ---\n'
            f'      duration_ms: 1.5\n'
            f"      type: 'test'\n"
            f'      ...\n'
            f'    1..1\n'
            f'ok {i + 2} - sandbox/suite-{i:02d}\n'
            f'  ---\n'
            f'  duration_ms: 2.0\n'
            f"  type: 'suite'\n"
            f'  ...\n'
            for i in range(1, 25)
        )
        tap_log = (
            'TAP version 13\n'
            '# Subtest: sandbox/video-kit/mistral\n'
            '    # Subtest: aborts hung request\n'
            '    not ok 1 - aborts hung request\n'
            '      ---\n'
            '      duration_ms: 120.5\n'
            "      type: 'test'\n"
            "      location: '/work/sandbox/tests/mistral.test.mjs:42:5'\n"
            "      failureType: 'cancelledByParent'\n"
            "      error: 'test did not finish before its parent and was cancelled'\n"
            "      code: 'ERR_TEST_FAILURE'\n"
            '      ...\n'
            '    ok 2 - subsequent passing subtest\n'
            '      ---\n'
            '      duration_ms: 1.1\n'
            "      type: 'test'\n"
            '      ...\n'
            '    1..2\n'
            'not ok 1 - sandbox/video-kit/mistral\n'
            '  ---\n'
            '  duration_ms: 5000.1\n'
            "  type: 'suite'\n"
            "  failureType: 'subtestsFailed'\n"
            "  error: '1 subtest failed'\n"
            '  ...\n'
            'ok 2 - sandbox/video-kit/immediate-pass\n'
            '  ---\n'
            '  duration_ms: 1.0\n'
            "  type: 'suite'\n"
            '  ...\n'
            + passing_suites
            + '1..26\n'
            + '# tests 190\n'
            + '# suites 36\n'
            + '# pass 164\n'
            + '# fail 0\n'
            + '# cancelled 26\n'
            + '# duration_ms 23994.055713\n'
            + '##[error]Process completed with exit code 1.\n'
        )
        self.assertNotIn('not ok 1', tap_log[-1200:])

        excerpt = failure_excerpt_text(tap_log, tail_limit=1200, max_excerpt=2400)
        self.assertIn('not ok 1 - aborts hung request', excerpt)
        self.assertIn("failureType: 'cancelledByParent'", excerpt)
        self.assertIn("error: 'test did not finish before its parent and was cancelled'", excerpt)
        self.assertIn('not ok 1 - sandbox/video-kit/mistral', excerpt)
        self.assertIn("failureType: 'subtestsFailed'", excerpt)
        self.assertIn('# cancelled 26', excerpt)
        self.assertNotIn('ok 2 - subsequent passing subtest', excerpt)
        self.assertNotIn('ok 2 - sandbox/video-kit/immediate-pass', excerpt)
        self.assertLessEqual(len(excerpt), 3600)

        tap_file = self.root / 'node-tap.log'
        tap_file.write_text(tap_log, encoding='utf-8')
        file_excerpt = _failure_excerpt(tap_file, tail_limit=1200, max_excerpt=2400)
        self.assertIn('not ok 1 - aborts hung request', file_excerpt)
        self.assertIn("failureType: 'cancelledByParent'", file_excerpt)
        self.assertNotIn('ok 2 - subsequent passing subtest', file_excerpt)

        spec_noise = ''.join(f'✔ passing spec test {i:03d} extra padding text (1.0ms)\n' for i in range(60))
        spec_log = (
            '▶ sandbox/video-kit/mistral\n'
            '  ✖ retries on 429 (12.3ms)\n'
            "    'expected 3 retry attempts'\n"
            '✖ sandbox/tests/voix-mistral.test.mjs (28.8ms)\n'
            "  'test failed'\n"
            + spec_noise
            + 'ℹ tests 62\nℹ pass 60\nℹ fail 2\n'
        )
        self.assertNotIn('✖ retries on 429', spec_log[-600:])
        spec_excerpt = failure_excerpt_text(spec_log, tail_limit=600, max_excerpt=1200)
        self.assertIn('✖ retries on 429 (12.3ms)', spec_excerpt)
        self.assertIn("'expected 3 retry attempts'", spec_excerpt)
        self.assertIn('✖ sandbox/tests/voix-mistral.test.mjs (28.8ms)', spec_excerpt)
        self.assertIn('ℹ fail 2', spec_excerpt)

        benign_log = 'not okay is not a TAP marker\n' + spec_noise + 'final summary line\n'
        self.assertEqual(benign_log[-400:].strip(), failure_excerpt_text(benign_log, tail_limit=400, max_excerpt=800))

    def test_failure_excerpt_captures_go_test_v_pre_context_subtests_parallel_and_tail_boundary(self):
        trailing_noise = ''.join(
            f'2026/12/03 09:33:28 INFO http_request request_id=req-{i:03d} method=GET path=/api/conversations/conv-pg/messages status=200\n'
            for i in range(40)
        ) + (
            '--- PASS: TestPostgresConversationMessagesPaginationAPI (1.70s)\n'
            'PASS\n'
            'ok  \tformable/backend/internal/api\t12.502s\n'
            'FAIL\n'
            '##[error]Process completed with exit code 1.\n'
        )

        # 1. Realistic 'go test -v' ordering: assertions printed BEFORE '--- FAIL:'
        go_v_log = (
            '=== RUN   TestPassedBefore\n'
            '--- PASS: TestPassedBefore (0.00s)\n'
            '=== RUN   TestPostgresClientDomainsAndBrandReassignIntegration\n'
            '    tenant_safety_test.go:1475: client_domains = map[acme.dev:c1], want map[acme.dev:c1 vinci.fr:c1]\n'
            '    tenant_safety_test.go:1476: unexpected backfill row count\n'
            '--- FAIL: TestPostgresClientDomainsAndBrandReassignIntegration (0.35s)\n'
            'FAIL\n'
            'FAIL\tformable/backend/internal/store\t9.507s\n'
            + trailing_noise
        )
        self.assertNotIn('--- FAIL:', go_v_log[-1200:])
        text_excerpt = failure_excerpt_text(go_v_log, tail_limit=1200, max_excerpt=2400)
        go_v_file = self.root / 'go-v-fail.log'
        go_v_file.write_text(go_v_log, encoding='utf-8')
        file_excerpt = _failure_excerpt(go_v_file, tail_limit=1200, max_excerpt=2400)
        for excerpt in (text_excerpt, file_excerpt):
            self.assertIn('=== RUN   TestPostgresClientDomainsAndBrandReassignIntegration', excerpt)
            self.assertIn('tenant_safety_test.go:1475: client_domains = map[acme.dev:c1], want map[acme.dev:c1 vinci.fr:c1]', excerpt)
            self.assertIn('tenant_safety_test.go:1476: unexpected backfill row count', excerpt)
            self.assertIn('--- FAIL: TestPostgresClientDomainsAndBrandReassignIntegration (0.35s)', excerpt)
            self.assertIn('FAIL\tformable/backend/internal/store\t9.507s', excerpt)
            self.assertNotIn('TestPassedBefore', excerpt)
            self.assertLessEqual(len(excerpt), 3600)

        # 2. Failing subtests with parent '=== RUN', subtest '=== RUN', and '=== NAME'
        subtest_log = (
            '=== RUN   TestUnrelated\n'
            '--- PASS: TestUnrelated (0.00s)\n'
            '=== RUN   TestParent\n'
            '=== RUN   TestParent/sub\n'
            '    sub_test.go:42: expected status 409, got 200\n'
            '=== NAME  TestParent\n'
            '    parent_test.go:88: cleanup saw orphan row\n'
            '--- FAIL: TestParent (0.04s)\n'
            '    --- FAIL: TestParent/sub (0.02s)\n'
            'FAIL\n'
            'FAIL\texample/pkg\t0.050s\n'
            + trailing_noise
        )
        subtest_excerpt = failure_excerpt_text(subtest_log, tail_limit=1200, max_excerpt=2400)
        self.assertIn('=== RUN   TestParent', subtest_excerpt)
        self.assertIn('=== RUN   TestParent/sub', subtest_excerpt)
        self.assertIn('sub_test.go:42: expected status 409, got 200', subtest_excerpt)
        self.assertIn('=== NAME  TestParent', subtest_excerpt)
        self.assertIn('parent_test.go:88: cleanup saw orphan row', subtest_excerpt)
        self.assertIn('--- FAIL: TestParent (0.04s)', subtest_excerpt)
        self.assertIn('    --- FAIL: TestParent/sub (0.02s)', subtest_excerpt)
        self.assertNotIn('TestUnrelated', subtest_excerpt)

        # 3. Parallel '=== CONT' excludes unrelated '=== RUN OtherTest' and '--- PASS:' lines
        parallel_after_pass = (
            '=== RUN   TestParallelFail\n'
            '=== PAUSE TestParallelFail\n'
            '=== RUN   OtherTest\n'
            '    other_test.go:11: unrelated log line\n'
            '--- PASS: OtherTest (0.01s)\n'
            '=== CONT  TestParallelFail\n'
            '    parallel_test.go:77: parallel assertion failed\n'
            '--- FAIL: TestParallelFail (0.12s)\n'
            'FAIL\n'
            'FAIL\texample/parallel\t0.200s\n'
            + trailing_noise
        )
        par_excerpt = failure_excerpt_text(parallel_after_pass, tail_limit=1200, max_excerpt=2400)
        self.assertIn('=== CONT  TestParallelFail', par_excerpt)
        self.assertIn('parallel_test.go:77: parallel assertion failed', par_excerpt)
        self.assertIn('--- FAIL: TestParallelFail (0.12s)', par_excerpt)
        self.assertNotIn('OtherTest', par_excerpt)
        self.assertNotIn('other_test.go:11', par_excerpt)
        self.assertNotIn('=== PAUSE TestParallelFail', par_excerpt)

        parallel_after_run = (
            '=== RUN   OtherRunningTest\n'
            '=== CONT  TestParallelB\n'
            '    parallel_b_test.go:91: race mismatch\n'
            '--- FAIL: TestParallelB (0.08s)\n'
            'FAIL\n'
            + trailing_noise
        )
        par_run_excerpt = failure_excerpt_text(parallel_after_run, tail_limit=1200, max_excerpt=2400)
        self.assertIn('=== CONT  TestParallelB', par_run_excerpt)
        self.assertIn('parallel_b_test.go:91: race mismatch', par_run_excerpt)
        self.assertIn('--- FAIL: TestParallelB (0.08s)', par_run_excerpt)
        self.assertNotIn('OtherRunningTest', par_run_excerpt)

        # 4. Bounded lookback (>25 lines before '--- FAIL:') keeps only the 25 preceding lines
        many_pre_lines = ''.join(f'    verbose_test.go:10: pre-line-{i:02d}\n' for i in range(35))
        bounded_log = (
            '=== RUN   TestVerboseLogs\n'
            + many_pre_lines
            + '--- FAIL: TestVerboseLogs (0.20s)\n'
            + 'FAIL\n'
            + trailing_noise
        )
        bounded_excerpt = failure_excerpt_text(bounded_log, tail_limit=1200, max_excerpt=2400)
        self.assertIn('pre-line-34', bounded_excerpt)
        self.assertIn('pre-line-10', bounded_excerpt)
        self.assertNotIn('pre-line-09', bounded_excerpt)
        self.assertNotIn('pre-line-00', bounded_excerpt)
        self.assertNotIn('=== RUN   TestVerboseLogs', bounded_excerpt)

        # 5. Tail-boundary preservation when '--- FAIL:' lies inside tail but assertions precede tail
        tail_section = (
            '--- FAIL: TestBoundary (0.05s)\n'
            'FAIL\n'
            'FAIL\texample/boundary\t0.500s\n'
            '##[error]Process completed with exit code 1.\n'
        )
        boundary_log = (
            ''.join(f'--- PASS: TestEarly{i:03d} (0.00s)\n' for i in range(40))
            + '=== RUN   TestBoundary\n'
            + '    boundary_test.go:101: pre-tail assertion that would be lost at tail cut\n'
            + '    boundary_test.go:102: second pre-tail detail line\n'
            + tail_section
        )
        tail_limit = len(tail_section) + 10
        self.assertIn('--- FAIL: TestBoundary (0.05s)', boundary_log[-tail_limit:])
        self.assertNotIn('boundary_test.go:101', boundary_log[-tail_limit:])

        boundary_text_excerpt = failure_excerpt_text(boundary_log, tail_limit=tail_limit, max_excerpt=1200)
        boundary_file = self.root / 'go-boundary.log'
        boundary_file.write_text(boundary_log, encoding='utf-8')
        boundary_file_excerpt = _failure_excerpt(boundary_file, tail_limit=tail_limit, max_excerpt=1200)
        for excerpt in (boundary_text_excerpt, boundary_file_excerpt):
            self.assertIn('=== RUN   TestBoundary', excerpt)
            self.assertIn('boundary_test.go:101: pre-tail assertion that would be lost at tail cut', excerpt)
            self.assertIn('boundary_test.go:102: second pre-tail detail line', excerpt)
            self.assertIn('--- FAIL: TestBoundary (0.05s)', excerpt)
            self.assertNotIn('TestEarly039', excerpt)

        # Bare tail stays unchanged when the entire failing test (=== RUN + assertion + --- FAIL:) is already inside tail
        all_in_tail_log = (
            ''.join(f'--- PASS: TestEarly{i:03d} (0.00s)\n' for i in range(40))
            + '=== RUN   TestInTail\n'
            + '    intail_test.go:12: failure inside tail\n'
            + '--- FAIL: TestInTail (0.01s)\n'
        )
        self.assertEqual(
            all_in_tail_log[-400:].strip(),
            failure_excerpt_text(all_in_tail_log, tail_limit=400, max_excerpt=1200),
        )

    def test_failure_excerpt_captures_github_error_pre_context_and_tail_boundary(self):
        post_job_cleanup = ''.join(
            f'Post job cleanup step line {i:02d}: removing temporary runner artifact /work/tmp/{i:03d}\n'
            for i in range(40)
        ) + 'Complete job\n'

        # 1. Pre-tail scan: post-job cleanup pushes ##[error] before tail; pre-context up to ##[group] is preserved.
        pre_tail_log = (
            '##[group]Run actions/checkout\n'
            'Checking out ref e09603d0b5a0093b61d3ebdb80eac7aa50360936\n'
            '##[endgroup]\n'
            '##[group]Run bash ci/trivy-fs-scan.sh\n'
            'bash ci/trivy-fs-scan.sh\n'
            'shell: /usr/bin/bash -e {0}\n'
            '##[endgroup]\n'
            'backend/internal/api/audit_test.go (secrets)\n'
            '============================================\n'
            'HIGH: Anthropic API Key (anthropic-api-key)\n'
            'Total: 2 (HIGH: 2)\n'
            '##[error]Process completed with exit code 2.\n'
            '##[group]Post Run actions/checkout\n'
            + post_job_cleanup
        )
        self.assertNotIn('##[error]', pre_tail_log[-1200:])
        text_excerpt = failure_excerpt_text(pre_tail_log, tail_limit=1200, max_excerpt=2400)
        log_file = self.root / 'gh-pre-tail.log'
        log_file.write_text(pre_tail_log, encoding='utf-8')
        file_excerpt = _failure_excerpt(log_file, tail_limit=1200, max_excerpt=2400)
        for excerpt in (text_excerpt, file_excerpt):
            self.assertIn('##[group]Run bash ci/trivy-fs-scan.sh', excerpt)
            self.assertIn('backend/internal/api/audit_test.go (secrets)', excerpt)
            self.assertIn('HIGH: Anthropic API Key (anthropic-api-key)', excerpt)
            self.assertIn('Total: 2 (HIGH: 2)', excerpt)
            self.assertIn('##[error]Process completed with exit code 2.', excerpt)
            self.assertNotIn('##[group]Run actions/checkout', excerpt)
            self.assertNotIn('Checking out ref e09603d0b5a0093b61d3ebdb80eac7aa50360936', excerpt)
            self.assertLessEqual(len(excerpt), 3600)

        # 2. Bounded lookback (>15 lines before ##[error]) keeps at most 15 preceding lines.
        verbose_output = ''.join(f'trivy finding line {i:02d}\n' for i in range(25))
        bounded_log = (
            '##[group]Run bash ci/trivy-fs-scan.sh\n'
            + verbose_output
            + '##[error]Process completed with exit code 2.\n'
            + post_job_cleanup
        )
        bounded_excerpt = failure_excerpt_text(bounded_log, tail_limit=1200, max_excerpt=2400)
        self.assertIn('trivy finding line 24', bounded_excerpt)
        self.assertIn('trivy finding line 10', bounded_excerpt)
        self.assertNotIn('trivy finding line 09', bounded_excerpt)
        self.assertNotIn('##[group]Run bash ci/trivy-fs-scan.sh', bounded_excerpt)

        # 2b. Pre-context stops before a prior _CONTEXT_STOP line (does not bleed into an earlier passing test).
        stop_log = (
            '--- PASS: TestEarlierPassing (0.01s)\n'
            'npm audit found 1 high severity vulnerability\n'
            '##[error]Process completed with exit code 2.\n'
            + post_job_cleanup
        )
        stop_excerpt = failure_excerpt_text(stop_log, tail_limit=1200, max_excerpt=2400)
        self.assertIn('npm audit found 1 high severity vulnerability', stop_excerpt)
        self.assertIn('##[error]Process completed with exit code 2.', stop_excerpt)
        self.assertNotIn('TestEarlierPassing', stop_excerpt)

        # 3. Tail-boundary scan: ##[error] lies inside tail while failing command output precedes tail.
        tail_part = (
            'Total: 2 (HIGH: 2)\n'
            '##[error]Process completed with exit code 2.\n'
            '##[group]Post Run actions/checkout\n'
            'Cleaning up repository workspace...\n'
            'Complete job\n'
        )
        boundary_log = (
            ''.join(f'Earlier passing setup output line {i:02d} padding text here\n' for i in range(30))
            + '##[group]Run bash ci/trivy-fs-scan.sh\n'
            + 'backend/internal/api/audit_test.go (secrets)\n'
            + 'HIGH: Anthropic API Key (anthropic-api-key)\n'
            + tail_part
        )
        tail_limit = len(tail_part) + 5
        self.assertIn('##[error]Process completed with exit code 2.', boundary_log[-tail_limit:])
        self.assertNotIn('HIGH: Anthropic API Key', boundary_log[-tail_limit:])
        boundary_text = failure_excerpt_text(boundary_log, tail_limit=tail_limit, max_excerpt=1200)
        boundary_file = self.root / 'gh-boundary.log'
        boundary_file.write_text(boundary_log, encoding='utf-8')
        boundary_file_excerpt = _failure_excerpt(boundary_file, tail_limit=tail_limit, max_excerpt=1200)
        for excerpt in (boundary_text, boundary_file_excerpt):
            self.assertIn('##[group]Run bash ci/trivy-fs-scan.sh', excerpt)
            self.assertIn('backend/internal/api/audit_test.go (secrets)', excerpt)
            self.assertIn('HIGH: Anthropic API Key (anthropic-api-key)', excerpt)
            self.assertIn('##[error]Process completed with exit code 2.', excerpt)
            self.assertNotIn('Earlier passing setup output line 29', excerpt)

        # 4. Bare tail stays unchanged when ##[group] through ##[error] already fit inside tail.
        all_in_tail = (
            ''.join(f'Earlier setup line {i:02d} padding text\n' for i in range(30))
            + '##[group]Run bash ci/audit-npm.sh\n'
            + 'found 1 high severity vulnerability\n'
            + '##[error]Process completed with exit code 2.\n'
        )
        self.assertEqual(
            all_in_tail[-400:].strip(),
            failure_excerpt_text(all_in_tail, tail_limit=400, max_excerpt=1200),
        )

    def test_failure_excerpt_prioritizes_markers_over_verbose_pre_context_and_captures_data_race(self):
        trailing_noise = ''.join(
            f'2026/12/03 23:14:17 INFO http_request event=http_request method=GET path=/api/products/{i:03d} '
            f'status=200 duration_ms=3 bytes=224 request_id=req-{i:032d}\n'
            for i in range(30)
        ) + 'FAIL\nFAIL\tmarcelina/internal/shop\t147.066s\nFAIL\n'

        long_outbox = [
            f'2026/12/03 23:13:01 outbox delivery retry: outbox_id=cap-msg-{i:02d} attempts={i + 1} '
            f'permanent=false status=retry next_attempt_at=1796336041 err=dial tcp: connection reset by peer'
            for i in range(25)
        ]
        self.assertGreater(len('\n'.join(long_outbox)), 3500)

        # (a) Non-verbose `go test` with 25 long outbox lines (> max_excerpt) before `--- FAIL:` + assertion.
        non_verbose_log = (
            '\n'.join(long_outbox) + '\n'
            '--- FAIL: TestSaveProductVersionConflict (0.14s)\n'
            '    concurrency_test.go:184: expected version 3, got 2\n'
            + trailing_noise
        )
        self.assertNotIn('--- FAIL:', non_verbose_log[-1200:])
        nv_file = self.root / 'go-non-verbose-outbox.log'
        nv_file.write_text(non_verbose_log, encoding='utf-8')
        for excerpt in (
            failure_excerpt_text(non_verbose_log, tail_limit=1200, max_excerpt=2400),
            _failure_excerpt(nv_file, tail_limit=1200, max_excerpt=2400),
        ):
            self.assertIn('--- FAIL: TestSaveProductVersionConflict (0.14s)', excerpt)
            self.assertIn('concurrency_test.go:184: expected version 3, got 2', excerpt)
            self.assertIn('outbox_id=cap-msg-24', excerpt)
            self.assertNotIn('outbox_id=cap-msg-00', excerpt)
            self.assertTrue(excerpt.startswith('…\n'), excerpt[:40])
            self.assertLessEqual(len(excerpt), 3600)

        # (b) `go test -v` with long pre-context lines before assertion + `--- FAIL:`.
        verbose_log = (
            '=== RUN   TestVerboseProductConflict\n'
            + '\n'.join(long_outbox[:24]) + '\n'
            + '    shop_test.go:412: stale PUT returned 200, want 409\n'
            + '--- FAIL: TestVerboseProductConflict (0.21s)\n'
            + 'FAIL\n'
            + trailing_noise
        )
        v_excerpt = failure_excerpt_text(verbose_log, tail_limit=1200, max_excerpt=2400)
        self.assertIn('shop_test.go:412: stale PUT returned 200, want 409', v_excerpt)
        self.assertIn('--- FAIL: TestVerboseProductConflict (0.21s)', v_excerpt)
        self.assertNotIn('outbox_id=cap-msg-00', v_excerpt)
        self.assertLessEqual(len(v_excerpt), 3600)

        # Single oversized pre-context line keeps trailing tail with ellipsis when limit > 20;
        # oversized core keeps the `--- FAIL:` marker clipped from the end.
        single_long_pre = (
            '    prefix-' + ('x' * 500) + '-CRITICAL_ASSERTION_TAIL\n'
            '--- FAIL: TestSingleLongPre (0.01s)\n'
            '--- PASS: TestAfterSingle (0.00s)\n'
            + trailing_noise
        )
        single_pre_excerpt = failure_excerpt_text(single_long_pre, tail_limit=400, max_excerpt=250)
        self.assertIn('…', single_pre_excerpt)
        self.assertIn('CRITICAL_ASSERTION_TAIL', single_pre_excerpt)
        self.assertIn('--- FAIL: TestSingleLongPre (0.01s)', single_pre_excerpt)
        self.assertLessEqual(len(single_pre_excerpt), 650)

        huge_core_log = (
            '\n'.join(long_outbox[:5]) + '\n'
            '--- FAIL: TestHugeCore (0.02s)\n'
            '    core_test.go:9: ' + ('Z' * 600) + '\n'
            + trailing_noise
        )
        huge_core_excerpt = failure_excerpt_text(huge_core_log, tail_limit=400, max_excerpt=120)
        self.assertIn('--- FAIL: TestHugeCore (0.02s)', huge_core_excerpt)
        self.assertIn('…', huge_core_excerpt)
        self.assertLessEqual(len(huge_core_excerpt), 520)

        # (c) Two failing Go tests each preceded by long pre-context lines survive without starvation:
        # both with test delimiters (water-filled pre-context) and without delimiters (non-verbose cores).
        second_outbox = [line.replace('cap-msg-', 'second-msg-') for line in long_outbox]
        two_fail_delimited = (
            '\n'.join(long_outbox) + '\n'
            '--- FAIL: TestFirstFailure (0.10s)\n'
            '    first_test.go:11: first assertion boom\n'
            '--- PASS: TestBetween (0.00s)\n'
            + '\n'.join(second_outbox) + '\n'
            '--- FAIL: TestSecondFailure (0.20s)\n'
            '    second_test.go:22: second assertion boom\n'
            '--- PASS: TestAfterTwo (0.00s)\n'
            + trailing_noise
        )
        two_excerpt = failure_excerpt_text(two_fail_delimited, tail_limit=1200, max_excerpt=2400)
        self.assertIn('--- FAIL: TestFirstFailure (0.10s)', two_excerpt)
        self.assertIn('first_test.go:11: first assertion boom', two_excerpt)
        self.assertIn('outbox_id=cap-msg-24', two_excerpt)
        self.assertIn('--- FAIL: TestSecondFailure (0.20s)', two_excerpt)
        self.assertIn('second_test.go:22: second assertion boom', two_excerpt)
        self.assertIn('outbox_id=second-msg-24', two_excerpt)
        self.assertNotIn('outbox_id=cap-msg-00', two_excerpt)
        self.assertNotIn('outbox_id=second-msg-00', two_excerpt)
        self.assertLessEqual(len(two_excerpt), 3600)

        two_fail_non_verbose = (
            '\n'.join(long_outbox) + '\n'
            '--- FAIL: TestFirstNV (0.10s)\n'
            '    first_nv_test.go:11: first nv boom\n'
            + '\n'.join(second_outbox) + '\n'
            '--- FAIL: TestSecondNV (0.20s)\n'
            '    second_nv_test.go:22: second nv boom\n'
            + trailing_noise
        )
        two_nv_excerpt = failure_excerpt_text(two_fail_non_verbose, tail_limit=1200, max_excerpt=2400)
        self.assertIn('--- FAIL: TestFirstNV (0.10s)', two_nv_excerpt)
        self.assertIn('first_nv_test.go:11: first nv boom', two_nv_excerpt)
        self.assertIn('--- FAIL: TestSecondNV (0.20s)', two_nv_excerpt)
        self.assertIn('second_nv_test.go:22: second nv boom', two_nv_excerpt)
        self.assertLessEqual(len(two_nv_excerpt), 3600)

        # Short pre-context on second test stays untrimmed and leaves unused quota to the first test.
        uneven_two = (
            '\n'.join(long_outbox) + '\n'
            '--- FAIL: TestLongPre (0.10s)\n'
            '--- PASS: TestMid (0.00s)\n'
            '    short_test.go:5: short assertion\n'
            '--- FAIL: TestShortPre (0.01s)\n'
            '--- PASS: TestEnd (0.00s)\n'
            + trailing_noise
        )
        uneven_excerpt = failure_excerpt_text(uneven_two, tail_limit=1200, max_excerpt=2400)
        self.assertIn('    short_test.go:5: short assertion\n--- FAIL: TestShortPre (0.01s)', uneven_excerpt)
        self.assertIn('outbox_id=cap-msg-15', uneven_excerpt)
        self.assertIn('outbox_id=cap-msg-24', uneven_excerpt)
        self.assertNotIn('outbox_id=cap-msg-00', uneven_excerpt)
        self.assertLessEqual(len(uneven_excerpt), 3600)

        # Adjacent ranges use '\n...\n' (not '\n') when the second range's pre-context is trimmed.
        adj_log = (
            '--- FAIL: TestAdjFirst (0.01s)\n'
            '    adj_test.go:1: first\n'
            + ''.join(f'    detail line {i}\n' for i in range(9))
            + '\n'.join(long_outbox[:10]) + '\n'
            '--- FAIL: TestAdjSecond (0.02s)\n'
            '    adj_test.go:2: second\n'
            '--- PASS: TestAdjAfter (0.00s)\n'
            + trailing_noise
        )
        adj_excerpt = failure_excerpt_text(adj_log, tail_limit=600, max_excerpt=800)
        self.assertIn('--- FAIL: TestAdjFirst (0.01s)', adj_excerpt)
        self.assertIn('--- FAIL: TestAdjSecond (0.02s)', adj_excerpt)
        self.assertIn('    detail line 8\n...\n…\n', adj_excerpt)
        self.assertIn('outbox_id=cap-msg-09', adj_excerpt)
        self.assertNotIn('outbox_id=cap-msg-00', adj_excerpt)
        self.assertLessEqual(len(adj_excerpt), 1400)

        # (d) `##[error]` pre-context and tail-boundary pre-context keep trailing lines closest to marker/tail.
        gh_long_lines = [
            f'trivy scan verbose line {i:02d}: ' + ('p' * 180) + f' marker-gh-{i:02d}'
            for i in range(15)
        ]
        gh_cleanup = ''.join(f'Post job cleanup step {i:02d}: removing tmp/{i:02d}\n' for i in range(40))
        gh_log = (
            '\n'.join(gh_long_lines) + '\n'
            '##[error]Process completed with exit code 2.\n'
            + gh_cleanup
        )
        gh_excerpt = failure_excerpt_text(gh_log, tail_limit=1200, max_excerpt=1600)
        self.assertIn('marker-gh-14', gh_excerpt)
        self.assertNotIn('marker-gh-00', gh_excerpt)
        self.assertIn('##[error]Process completed with exit code 2.', gh_excerpt)
        self.assertTrue(gh_excerpt.startswith('…\n'), gh_excerpt[:40])
        self.assertLessEqual(len(gh_excerpt), 2800)

        gh_tail_part = '##[error]Process completed with exit code 2.\nComplete job\n'
        gh_boundary_log = '\n'.join(gh_long_lines) + '\n' + gh_tail_part
        gh_tail_limit = len(gh_tail_part) + 2
        gh_boundary_excerpt = failure_excerpt_text(gh_boundary_log, tail_limit=gh_tail_limit, max_excerpt=800)
        self.assertIn('marker-gh-14', gh_boundary_excerpt)
        self.assertNotIn('marker-gh-00', gh_boundary_excerpt)
        self.assertIn('##[error]Process completed with exit code 2.', gh_boundary_excerpt)
        self.assertTrue(gh_boundary_excerpt.startswith('…\n'), gh_boundary_excerpt[:40])
        self.assertLessEqual(len(gh_boundary_excerpt), 800 + gh_tail_limit)

        tail_part = (
            '--- FAIL: TestTailBoundaryLongPre (0.05s)\n'
            'FAIL\n'
            'FAIL\tmarcelina/internal/shop\t1.200s\n'
        )
        boundary_long_log = (
            '\n'.join(long_outbox[:24]) + '\n'
            '    boundary_test.go:99: closest assertion before tail cut\n'
            + tail_part
        )
        tail_limit = len(tail_part) + 2
        boundary_excerpt = failure_excerpt_text(boundary_long_log, tail_limit=tail_limit, max_excerpt=800)
        self.assertIn('boundary_test.go:99: closest assertion before tail cut', boundary_excerpt)
        self.assertIn('outbox_id=cap-msg-23', boundary_excerpt)
        self.assertNotIn('outbox_id=cap-msg-00', boundary_excerpt)
        self.assertIn('--- FAIL: TestTailBoundaryLongPre (0.05s)', boundary_excerpt)
        self.assertTrue(boundary_excerpt.startswith('…\n'), boundary_excerpt[:40])
        self.assertLessEqual(len(boundary_excerpt), 800 + tail_limit)

        # (e) `WARNING: DATA RACE` captures both Write/Read and Previous stack frames (>10 lines) alongside `--- FAIL:`.
        race_log = (
            '\n'.join(long_outbox) + '\n'
            '==================\n'
            'WARNING: DATA RACE\n'
            'Write at 0x00c0001a2b30 by goroutine 18:\n'
            '  marcelina/internal/shop.(*Store).saveProduct()\n'
            '      /work/internal/shop/store.go:214 +0x1a4\n'
            '  marcelina/internal/shop.(*Server).handleAdminProductPut()\n'
            '      /work/internal/shop/catalog.go:91 +0x8c\n'
            '  net/http.HandlerFunc.ServeHTTP()\n'
            '      /usr/local/go/src/net/http/server.go:2220 +0x44\n'
            '  marcelina/internal/shop.TestConcurrentSave.func1()\n'
            '      /work/internal/shop/concurrency_test.go:45 +0x58\n'
            '\n'
            'Previous read at 0x00c0001a2b30 by goroutine 17:\n'
            '  marcelina/internal/shop.(*Store).products()\n'
            '      /work/internal/shop/store.go:88 +0x90\n'
            '  marcelina/internal/shop.TestConcurrentSave()\n'
            '      /work/internal/shop/concurrency_test.go:52 +0x110\n'
            '\n'
            'Goroutine 18 (running) created at:\n'
            '  marcelina/internal/shop.TestConcurrentSave()\n'
            '      /work/internal/shop/concurrency_test.go:43 +0xec\n'
            '==================\n'
            '    testing.go:1399: race detected during execution of test\n'
            '--- FAIL: TestConcurrentSave (0.12s)\n'
            + trailing_noise
        )
        race_excerpt = failure_excerpt_text(race_log, tail_limit=1200, max_excerpt=2400)
        self.assertIn('WARNING: DATA RACE', race_excerpt)
        self.assertIn('Write at 0x00c0001a2b30 by goroutine 18:', race_excerpt)
        self.assertIn('/work/internal/shop/store.go:214 +0x1a4', race_excerpt)
        self.assertIn('Previous read at 0x00c0001a2b30 by goroutine 17:', race_excerpt)
        self.assertIn('/work/internal/shop/store.go:88 +0x90', race_excerpt)
        self.assertIn('--- FAIL: TestConcurrentSave (0.12s)', race_excerpt)
        self.assertNotIn('outbox_id=cap-msg-00', race_excerpt)
        self.assertLessEqual(len(race_excerpt), 3600)

        # `WARNING: DATA RACE` stops at '======' delimiter and does not swallow unrelated trailing lines.
        race_stop_log = (
            'WARNING: DATA RACE\n'
            'Read at 0x00c000001 by goroutine 5:\n'
            '  pkg.Reader()\n'
            '      /work/r.go:10 +0x10\n'
            'Previous write at 0x00c000001 by goroutine 4:\n'
            '  pkg.Writer()\n'
            '      /work/w.go:20 +0x20\n'
            '==================\n'
            'UNRELATED_AFTER_RACE_DELIMITER\n'
            + trailing_noise
        )
        race_stop_excerpt = failure_excerpt_text(race_stop_log, tail_limit=1200, max_excerpt=2400)
        self.assertIn('Previous write at 0x00c000001 by goroutine 4:', race_stop_excerpt)
        self.assertNotIn('UNRELATED_AFTER_RACE_DELIMITER', race_stop_excerpt)

    def test_run_checks_preserves_failure_excerpt_and_includes_command_summary(self):
        (self.repo / 'README.md').write_text('ok\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')
        sha = git(self.repo, 'rev-parse', 'HEAD')

        script = (
            'import sys\n'
            'print("--- FAIL: TestX (0.00s)")\n'
            'print("    sample_test.go:88: expected 200, got 500")\n'
            'print("--- PASS: TestOther (0.00s)")\n'
            'for i in range(60):\n'
            '    print(f"--- PASS: TestNoise{i:03d} (0.00s) extra log padding for tail truncation")\n'
            'print("FAIL\\texample/pkg\\t0.5s")\n'
            'sys.exit(1)\n'
        )
        check_cmd = [sys.executable, '-c', script]

        class DummyStore:
            def __init__(self):
                self.events = []

            def record(self, job, kind, detail):
                self.events.append((job, kind, detail))

        def direct_sandbox(checkout, check, log, deadline, lock_fd, *, repo=None, check_timeout=None):
            execute(list(check), checkout, log, deadline, lock_fd)

        folder = self.root / 'attempt-check'
        folder.mkdir()
        store = DummyStore()
        with (self.root / 'lock').open('a') as lock:
            with patch('softwarefactory.checks.sandbox_check', side_effect=direct_sandbox):
                with self.assertRaises(FactoryError) as ctx:
                    run_checks(store, 'job-1', sha, [check_cmd], self.repo, folder, None, lock.fileno(), repo=str(self.repo))

        message = str(ctx.exception)
        self.assertTrue(message.startswith(f'{sys.executable} a quitté avec le code 1: '), message)
        self.assertIn('[', message)
        self.assertIn('--- FAIL: TestX (0.00s)', message)
        self.assertIn('sample_test.go:88: expected 200, got 500', message)
        self.assertIn('FAIL\texample/pkg\t0.5s', message)

    def test_sandbox_sets_writable_pythonpycacheprefix_and_runs_py_compile(self):
        script = self.repo / 'sample.py'
        script.write_text('def answer():\n    return 42\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')

        with prepared_sandbox(self.repo) as sandbox_env:
            pycache = Path(sandbox_env['PYTHONPYCACHEPREFIX'])
            self.assertTrue(pycache.is_dir())
            self.assertTrue(pycache.resolve().is_relative_to(self.repo.resolve()))
        self.assertFalse(pycache.exists())

        with worker_cache_env() as worker_env:
            worker_pycache = Path(worker_env['PYTHONPYCACHEPREFIX'])
            self.assertTrue(worker_pycache.is_dir())
        self.assertFalse(worker_pycache.exists())

        py_cmd = '/usr/bin/python3' if Path('/usr/bin/python3').is_file() else sys.executable
        log = self.root / 'py_compile.log'
        with (self.root / 'lock').open('a') as lock:
            sandbox_check(
                self.repo,
                [py_cmd, '-m', 'py_compile', 'sample.py'],
                log,
                None,
                lock.fileno(),
                repo=str(self.repo),
            )
        self.assertEqual('', git(self.repo, 'status', '--porcelain'))
        self.assertFalse((self.repo / '__pycache__').exists())

    def test_sandbox_exposes_writable_cow_npm_cache_without_mutating_host_cache(self):
        fake_home = self.root / 'fake-home'
        host_cacache = fake_home / '.npm' / '_cacache'
        (host_cacache / 'content-v2' / 'sha512').mkdir(parents=True)
        (host_cacache / 'content-v2' / 'sha512' / 'blob').write_text('tarball-bytes')
        (host_cacache / 'index-v5' / 'aa').mkdir(parents=True)
        host_index_file = host_cacache / 'index-v5' / 'aa' / 'entry'
        host_index_file.write_text('original-index')

        with patch.dict(os.environ, {'HOME': str(fake_home)}, clear=False):
            os.environ.pop('npm_config_cache', None)
            os.environ.pop('NPM_CONFIG_CACHE', None)
            with prepared_sandbox(self.repo) as sandbox_env:
                npm_cache = Path(sandbox_env['npm_config_cache'])
                self.assertTrue(npm_cache.resolve().is_relative_to(self.repo.resolve()))
                content_link = npm_cache / '_cacache' / 'content-v2'
                self.assertTrue(content_link.is_symlink())
                self.assertEqual('tarball-bytes', (content_link / 'sha512' / 'blob').read_text())
                sandbox_index = npm_cache / '_cacache' / 'index-v5' / 'aa' / 'entry'
                self.assertFalse(sandbox_index.is_symlink())
                sandbox_index.write_text('compacted-in-sandbox')
                self.assertTrue((npm_cache / '_cacache' / 'tmp').is_dir())
            self.assertFalse(npm_cache.exists())
            self.assertEqual('original-index', host_index_file.read_text())
            self.assertEqual('tarball-bytes', (host_cacache / 'content-v2' / 'sha512' / 'blob').read_text())

            with worker_cache_env() as worker_env:
                worker_npm_cache = Path(worker_env['npm_config_cache'])
                self.assertTrue((worker_npm_cache / '_cacache' / 'content-v2').is_symlink())
                self.assertTrue((worker_npm_cache / '_cacache' / 'index-v5' / 'aa' / 'entry').is_file())
            self.assertFalse(worker_npm_cache.exists())
            self.assertEqual('tarball-bytes', (host_cacache / 'content-v2' / 'sha512' / 'blob').read_text())

        empty_home = self.root / 'empty-home'
        empty_home.mkdir()
        with patch.dict(os.environ, {'HOME': str(empty_home)}, clear=False):
            os.environ.pop('npm_config_cache', None)
            os.environ.pop('NPM_CONFIG_CACHE', None)
            with prepared_sandbox(self.repo) as sandbox_env:
                self.assertNotIn('npm_config_cache', sandbox_env)

    def test_sandbox_and_worker_expose_loopback_test_database_url_only(self):
        project_url = 'postgresql://marcelina_test:marcelina-test@127.0.0.1:5432/marcelina_test?sslmode=disable'
        env_url = 'postgres://env_test:pass@localhost:5432/env_test?sslmode=disable'
        remote_url = 'postgresql://prod:secret@db.example.com:5432/prod?sslmode=require'

        with patch.dict(os.environ, {'TEST_DATABASE_URL': env_url}, clear=False):
            with prepared_sandbox(self.repo, repo=self.repo) as sandbox_env:
                self.assertEqual(env_url, sandbox_env.get('TEST_DATABASE_URL'))
            with worker_cache_env(repo=self.repo) as worker_env:
                self.assertEqual(env_url, worker_env.get('TEST_DATABASE_URL'))

        # Non-loopback host must never be forwarded from os.environ or repo env files
        with patch.dict(os.environ, {'TEST_DATABASE_URL': remote_url}, clear=False):
            with prepared_sandbox(self.repo, repo=self.repo) as sandbox_env:
                self.assertNotIn('TEST_DATABASE_URL', sandbox_env)
            with worker_cache_env(repo=self.repo) as worker_env:
                self.assertNotIn('TEST_DATABASE_URL', worker_env)

        # Repo-local .env.test.local takes precedence over os.environ and works from detached worktrees
        (self.repo / '.env.test.local').write_text(f'export TEST_DATABASE_URL="{project_url}"\n', encoding='utf-8')
        checkout = self.root / 'detached-checkout'
        git(self.repo, 'commit', '--allow-empty', '-m', 'base')
        git(self.repo, 'worktree', 'add', '--detach', checkout, 'HEAD')
        self.addCleanup(lambda: git(self.repo, 'worktree', 'remove', '--force', checkout))

        with patch.dict(os.environ, {'TEST_DATABASE_URL': env_url}, clear=False):
            with prepared_sandbox(checkout, repo=checkout) as sandbox_env:
                self.assertEqual(project_url, sandbox_env.get('TEST_DATABASE_URL'))
            with worker_cache_env(repo=checkout) as worker_env:
                self.assertEqual(project_url, worker_env.get('TEST_DATABASE_URL'))

        # Non-loopback value in .env.test.local is rejected
        (self.repo / '.env.test.local').write_text(f'TEST_DATABASE_URL={remote_url}\n', encoding='utf-8')
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('TEST_DATABASE_URL', None)
            with prepared_sandbox(checkout, repo=self.repo) as sandbox_env:
                self.assertNotIn('TEST_DATABASE_URL', sandbox_env)

    def test_execute_terminate_tree_signals_detached_descendants_and_protects_ancestors(self):
        # Verify _snapshot_process_table passes -axww and degrades cleanly on EPERM.
        ps_calls = []

        def fake_ps_ok(cmd, **kwargs):
            ps_calls.append(list(cmd))
            long_cmd = '/runs/job/attempt-3/' + ('x' * 140) + '/exe/server --port 8096'
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=f'  1234   1200   1234 {long_cmd}\n  bad line\n  1235 1234 1235\n',
                stderr='',
            )

        with patch('softwarefactory.process.subprocess.run', side_effect=fake_ps_ok):
            parsed = _snapshot_process_table()
        self.assertEqual(['ps', '-axww', '-o', 'pid=,ppid=,pgid=,command='], ps_calls[0])
        self.assertEqual(2, len(parsed))
        self.assertGreater(len(parsed[0][3]), 140)
        self.assertEqual((1235, 1234, 1235, ''), parsed[1])

        with patch('softwarefactory.process.subprocess.run', side_effect=PermissionError('EPERM')):
            self.assertEqual([], _snapshot_process_table())

        # Deterministic tree: self=500 -> parent=400 -> grandparent=300 (protected), sibling=501, unrelated=900.
        # Root=1000 spawns child=1001, reparented pgid member=1002, detached grandchild=2000 -> 2001,
        # and a child 1005 that shares ancestor pgid=300 (must only be signaled by pid, never killpg 300).
        initial_rows = [
            (1, 0, 1, '/sbin/launchd'),
            (300, 1, 300, 'zsh'),
            (400, 300, 300, 'python3 -m unittest'),
            (500, 400, 500, 'sf worker'),
            (501, 400, 500, 'sf sibling'),
            (900, 1, 900, 'postgres'),
            (1000, 500, 1000, 'sandbox-exec npm test'),
            (1001, 1000, 1000, 'node playwright'),
            (1002, 1, 1000, 'reparented-same-pgid'),
            (1005, 1001, 300, 'child-in-protected-pgid'),
            (2000, 1001, 2000, 'sh -c go run ./cmd/server'),
            (2001, 2000, 2000, 'server'),
        ]
        # During SIGTERM grace, 1001 exits, 2000 gets reparented to PID 1 and spawns detached helper 2002.
        after_rows = [
            (1, 0, 1, '/sbin/launchd'),
            (300, 1, 300, 'zsh'),
            (400, 300, 300, 'python3 -m unittest'),
            (500, 400, 500, 'sf worker'),
            (501, 400, 500, 'sf sibling'),
            (900, 1, 900, 'postgres'),
            (1002, 1, 1000, 'reparented-same-pgid'),
            (1005, 1, 300, 'child-in-protected-pgid'),
            (2000, 1, 2000, 'sh -c go run ./cmd/server'),
            (2001, 2000, 2000, 'server'),
            (2002, 2000, 2002, 'teardown-helper'),
        ]

        with patch('softwarefactory.process.os.getpid', return_value=500), \
                patch('softwarefactory.process.os.getpgrp', return_value=500):
            prot_pids, prot_pgids = _protected_pids_and_pgids(initial_rows)
            self.assertEqual({0, 1, 300, 400, 500}, prot_pids)
            self.assertEqual({0, 1, 300, 500}, prot_pgids)
            desc_pids, safe_pgids = _collect_descendants(1000, initial_rows)
            self.assertEqual({1001, 1002, 1005, 2000, 2001}, desc_pids)
            self.assertEqual({1000, 2000}, safe_pgids)

            # Cycle safety in ancestor walk.
            cycle_rows = [(500, 400, 500, 'a'), (400, 500, 400, 'b')]
            c_pids, c_pgids = _protected_pids_and_pgids(cycle_rows)
            self.assertEqual({0, 1, 400, 500}, c_pids)
            self.assertEqual({0, 1, 400, 500}, c_pgids)

        events = []
        alive = {1000, 1001, 1002, 1005, 2000, 2001, 2002}

        def fake_killpg(pgid, sig):
            events.append(('killpg', pgid, sig))
            if pgid == 1000 and sig == signal.SIGTERM:
                alive.discard(1000)
                alive.discard(1001)
            elif sig == signal.SIGKILL:
                for pid, group in ((1000, 1000), (1002, 1000), (2000, 2000), (2001, 2000), (2002, 2002)):
                    if group == pgid:
                        alive.discard(pid)

        def fake_kill(pid, sig):
            if sig == 0:
                if pid not in alive:
                    raise ProcessLookupError(pid)
                return
            events.append(('kill', pid, sig))
            if sig == signal.SIGKILL:
                alive.discard(pid)

        class FakeProcess:
            pid = 1000
            returncode = -signal.SIGKILL

            def communicate(self, input=None, timeout=None):
                raise subprocess.TimeoutExpired(['fake'], timeout or 1)

            def poll(self):
                return None if 1000 in alive else -signal.SIGTERM

            def wait(self, timeout=None):
                alive.discard(1000)
                return self.returncode

        log = self.root / 'mock-timeout.log'
        with (self.root / 'lock').open('a') as lock, \
                patch('softwarefactory.process.subprocess.Popen', return_value=FakeProcess()), \
                patch('softwarefactory.process._snapshot_process_table', side_effect=[initial_rows, after_rows]), \
                patch('softwarefactory.process.os.getpid', return_value=500), \
                patch('softwarefactory.process.os.getpgrp', return_value=500), \
                patch('softwarefactory.process.os.killpg', side_effect=fake_killpg), \
                patch('softwarefactory.process.os.kill', side_effect=fake_kill), \
                patch('softwarefactory.process._TERMINATE_GRACE_SECONDS', 0.01), \
                patch('softwarefactory.process._TERMINATE_POLL_INTERVAL', 0.0):
            with self.assertRaises(FactoryError) as ctx:
                execute(['fake'], self.repo, log, time.monotonic() + 5, lock.fileno())

        self.assertIn('temps maximal atteint (mock-timeout.log)', str(ctx.exception))
        # Protected and unrelated PIDs/PGIDs must never receive any signal.
        forbidden = {0, 1, 300, 400, 500, 501, 900}
        for kind, target, _ in events:
            self.assertNotIn(target, forbidden, f'unexpected {kind} on protected/unrelated target {target}: {events}')

        # SIGTERM precedes SIGKILL for detached and root PGIDs, and child 1005 is signaled by PID only.
        term_pg1000 = events.index(('killpg', 1000, signal.SIGTERM))
        term_pg2000 = events.index(('killpg', 2000, signal.SIGTERM))
        term_1005 = events.index(('kill', 1005, signal.SIGTERM))
        kill_pg1000 = events.index(('killpg', 1000, signal.SIGKILL))
        kill_pg2000 = events.index(('killpg', 2000, signal.SIGKILL))
        kill_pg2002 = events.index(('killpg', 2002, signal.SIGKILL))
        kill_1005 = events.index(('kill', 1005, signal.SIGKILL))
        self.assertLess(term_pg1000, kill_pg1000)
        self.assertLess(term_pg2000, kill_pg2000)
        self.assertLess(term_1005, kill_1005)
        self.assertLess(term_pg2000, kill_pg2002)
        self.assertIn(('kill', 2000, signal.SIGKILL), events)
        self.assertIn(('kill', 2001, signal.SIGKILL), events)
        self.assertIn(('kill', 2002, signal.SIGKILL), events)
        self.assertNotIn(('kill', 1001, signal.SIGKILL), events)

    def test_execute_cleans_up_detached_descendant_on_timeout(self):
        if not _snapshot_process_table():
            self.skipTest('ps indisponible dans cet environnement sandboxé')

        pid_file = self.root / 'detached-grandchild.pid'
        log = self.root / 'detached-timeout.log'
        script = (
            'import pathlib, signal, subprocess, sys, time\n'
            'child_code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"\n'
            'child = subprocess.Popen([sys.executable, "-c", child_code], start_new_session=True)\n'
            f'pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n'
            'print("DETACHED_READY", flush=True)\n'
            'time.sleep(60)\n'
        )

        def cleanup_grandchild():
            if pid_file.exists():
                try:
                    os.kill(int(pid_file.read_text().strip()), signal.SIGKILL)
                except (OSError, ValueError):
                    pass

        self.addCleanup(cleanup_grandchild)
        with (self.root / 'lock').open('a') as lock:
            with self.assertRaises(FactoryError) as ctx:
                execute([sys.executable, '-c', script], self.repo, log, time.monotonic() + 0.8, lock.fileno())
        self.assertIn('temps maximal atteint (detached-timeout.log)', str(ctx.exception))
        self.assertTrue(pid_file.exists())
        grandchild_pid = int(pid_file.read_text().strip())
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        with self.assertRaises(ProcessLookupError):
            os.kill(grandchild_pid, 0)

    def test_reap_stale_job_processes_matches_long_command_and_cwd_without_touching_protected(self):
        run_root = self.root / 'runs' / 'd2b58b17034e4187aae7ff1c20252310'
        excluded_dir = run_root / 'attempt-5-1'
        long_server_cmd = (
            f'{run_root}/attempt-3-1796332879369346000/verify/'
            '.sfactory-sandbox-9a8b7c6d/go-tmp/go-build12345678901234567890/b001/exe/server '
            '--addr 127.0.0.1:8096'
        )
        self.assertGreater(len(long_server_cmd), 120)

        rows = [
            (1, 0, 1, '/sbin/launchd'),
            (300, 1, 300, f'tail -f {run_root}/attempt-3-1796332879369346000/check-4.log'),
            (400, 300, 300, 'python3 -m softwarefactory'),
            (500, 400, 500, f'sf run {run_root}/attempt-3-1796332879369346000'),
            (501, 400, 500, 'sf sibling in own pgid'),
            # Detached Playwright webServer chain: only exe/server carries long GOTMPDIR argv[0].
            (2000, 1, 2000, 'sh -c go run ./cmd/server'),
            (2001, 2000, 2000, 'go run ./cmd/server'),
            (2002, 2001, 2000, long_server_cmd),
            # Relative command caught purely via lsof cwd.
            (3000, 1, 3000, 'node server.js'),
            (3001, 3000, 3001, 'chromium --headless'),
            # Excluded active attempt (must NOT be killed).
            (4000, 1, 4000, f'{excluded_dir}/verify/bin/server'),
            (4001, 1, 4001, 'node active.js'),
            # Prefix collision: attempt-5-10 must NOT be excluded by attempt-5-1.
            (5000, 1, 5000, f'{run_root}/attempt-5-10/verify/bin/server'),
            # Different root sharing a suffix must NOT be matched.
            (6000, 1, 6000, f'/backup{run_root}/attempt-3-999/verify/bin/server'),
        ]
        lsof_output = (
            f'p3000\nfcwd\nn{run_root}/attempt-2-111/verify\n'
            f'p4001\nfcwd\nn{excluded_dir}/verify\n'
            f'p500\nfcwd\nn{run_root}/attempt-3-1796332879369346000/verify\n'
            'p6000\nfcwd\nn/tmp\n'
        )
        lsof_calls = []

        def fake_lsof(cmd, **kwargs):
            lsof_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout=lsof_output, stderr='')

        # 2000/2001 exit on SIGTERM; 2002, 3000, 3001, 5000 ignore SIGTERM and require SIGKILL.
        alive = {2000, 2001, 2002, 3000, 3001, 5000}
        signals_sent = []

        def fake_killpg(pgid, sig):
            signals_sent.append(('killpg', pgid, sig))
            if pgid == 2000 and sig == signal.SIGTERM:
                alive.discard(2000)
                alive.discard(2001)
            elif sig == signal.SIGKILL:
                for pid, group in ((2002, 2000), (3000, 3000), (3001, 3001), (5000, 5000)):
                    if group == pgid:
                        alive.discard(pid)

        def fake_kill(pid, sig):
            if sig == 0:
                if pid not in alive:
                    raise ProcessLookupError(pid)
                return
            signals_sent.append(('kill', pid, sig))
            if sig == signal.SIGKILL:
                alive.discard(pid)

        with patch('softwarefactory.process._snapshot_process_table', return_value=rows), \
                patch('softwarefactory.process.sys.platform', 'darwin'), \
                patch('softwarefactory.process.shutil.which', return_value='/usr/sbin/lsof'), \
                patch('softwarefactory.process.subprocess.run', side_effect=fake_lsof), \
                patch('softwarefactory.process.os.getuid', return_value=501), \
                patch('softwarefactory.process.os.getpid', return_value=500), \
                patch('softwarefactory.process.os.getpgrp', return_value=500), \
                patch('softwarefactory.process.os.killpg', side_effect=fake_killpg), \
                patch('softwarefactory.process.os.kill', side_effect=fake_kill), \
                patch('softwarefactory.process._TERMINATE_POLL_INTERVAL', 0.0):
            reaped = reap_stale_job_processes(run_root, exclude_dirs=(excluded_dir,), grace=0.01)

        self.assertEqual(['/usr/sbin/lsof', '-a', '-u', '501', '-d', 'cwd', '-F', 'pn'], lsof_calls[0])
        self.assertEqual({2000, 2001, 2002, 3000, 3001, 5000}, reaped)
        for kind, target, _ in signals_sent:
            self.assertNotIn(target, {0, 1, 300, 400, 500, 501, 4000, 4001, 6000},
                             f'unexpected {kind} on protected/excluded target {target}: {signals_sent}')
        for pgid in (2000, 3000, 3001, 5000):
            self.assertLess(
                signals_sent.index(('killpg', pgid, signal.SIGTERM)),
                signals_sent.index(('killpg', pgid, signal.SIGKILL)),
            )
        self.assertNotIn(('kill', 2000, signal.SIGKILL), signals_sent)
        self.assertNotIn(('kill', 2001, signal.SIGKILL), signals_sent)
        self.assertIn(('kill', 2002, signal.SIGKILL), signals_sent)

        # Best-effort: never raises when process inspection fails.
        with patch('softwarefactory.process.subprocess.run', side_effect=PermissionError('denied')):
            self.assertEqual(set(), reap_stale_job_processes(run_root))

        # Verify engine._run_claimed reaps stale processes for the claimed job root before attempt_dir.mkdir().
        (self.repo / 'app.txt').write_text('ok\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-m', 'base')

        class StopTeam:
            def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model):
                return dict(question='Besoin de précision', criteria=[], tasks=[], proofs=[], recreated_journeys=[], checks=[])

        reap_calls = []
        factory = Factory(self.root / 'engine-state', StopTeam())
        factory.register('demo', self.repo, attempts=1)
        job_id = factory.submit('demo', 'Test reap hook', 'reap-1')
        expected_root = factory.store.directory(job_id)

        def record_reap(root_arg, **kwargs):
            reap_calls.append((Path(root_arg), list(Path(root_arg).glob('attempt-*'))))
            return set()

        with patch('softwarefactory.engine.reap_stale_job_processes', side_effect=record_reap):
            factory.run(job_id)
        self.assertEqual([(expected_root, [])], reap_calls)

        # Live detached orphan cleanup when ps is available outside nested sandboxes.
        if _snapshot_process_table():
            live_root = self.root / 'live-runs' / 'job-orphan'
            stale_dir = live_root / 'attempt-3-123' / 'verify'
            active_dir = live_root / 'attempt-5-456' / 'verify'
            stale_dir.mkdir(parents=True)
            active_dir.mkdir(parents=True)
            stale_proc = subprocess.Popen(
                [sys.executable, '-c', 'import time; time.sleep(60)', str(stale_dir / 'exe' / 'server')],
                cwd=stale_dir,
                start_new_session=True,
            )
            active_proc = subprocess.Popen(
                [sys.executable, '-c', 'import time; time.sleep(60)', str(active_dir / 'exe' / 'server')],
                cwd=active_dir,
                start_new_session=True,
            )

            def cleanup_live(proc):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2)
                except subprocess.SubprocessError:
                    pass

            self.addCleanup(cleanup_live, stale_proc)
            self.addCleanup(cleanup_live, active_proc)
            live_reaped = reap_stale_job_processes(live_root, exclude_dirs=(live_root / 'attempt-5-456',), grace=0.2)
            self.assertIn(stale_proc.pid, live_reaped)
            self.assertNotIn(active_proc.pid, live_reaped)
            stale_proc.wait(timeout=2)
            self.assertIsNone(active_proc.poll())

    def test_seatbelt_profile_allows_loopback_sendfile_and_blocks_external_on_macos(self):
        sandbox_exec = _sandbox_exec_path()
        if sys.platform != 'darwin' or not sandbox_exec:
            self.skipTest('macOS sandbox-exec requis')

        payload_file = self.repo / 'sendfile-payload.bin'
        payload_file.write_bytes(b'0123456789abcdef' * 256)
        profile = _seatbelt_profile(self.repo)
        script = (
            'import errno, os, pathlib, select, socket, threading\n'
            f'path = pathlib.Path({str(payload_file)!r})\n'
            'expected = path.read_bytes()\n'
            'assert len(expected) == 4096\n'
            'listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n'
            'listener.bind(("127.0.0.1", 0))\n'
            'listener.listen(1)\n'
            'port = listener.getsockname()[1]\n'
            'server_err = []\n'
            'sent_total = [0]\n'
            'def serve():\n'
            '    conn, _ = listener.accept()\n'
            '    try:\n'
            '        conn.setblocking(True)\n'
            '        with path.open("rb") as src:\n'
            '            offset = 0\n'
            '            total = len(expected)\n'
            '            while offset < total:\n'
            '                try:\n'
            '                    n = os.sendfile(conn.fileno(), src.fileno(), offset, total - offset)\n'
            '                except BlockingIOError:\n'
            '                    select.select([], [conn], [], 5.0)\n'
            '                    continue\n'
            '                except OSError as exc:\n'
            '                    server_err.append((exc.errno, exc.strerror))\n'
            '                    break\n'
            '                if n == 0:\n'
            '                    break\n'
            '                offset += n\n'
            '            sent_total[0] = offset\n'
            '    finally:\n'
            '        conn.close()\n'
            '        listener.close()\n'
            'thread = threading.Thread(target=serve, daemon=True)\n'
            'thread.start()\n'
            'client = socket.create_connection(("127.0.0.1", port), timeout=5.0)\n'
            'chunks = []\n'
            'try:\n'
            '    while True:\n'
            '        chunk = client.recv(4096)\n'
            '        if not chunk:\n'
            '            break\n'
            '        chunks.append(chunk)\n'
            'finally:\n'
            '    client.close()\n'
            'thread.join(timeout=5.0)\n'
            'received = b"".join(chunks)\n'
            'if server_err or received != expected:\n'
            '    raise AssertionError(\n'
            '        f"os.sendfile failed: err={server_err!r} sent={sent_total[0]} received={len(received)}/{len(expected)}"\n'
            '    )\n'
            'tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n'
            'tcp_sock.settimeout(2.0)\n'
            'try:\n'
            '    tcp_sock.connect(("1.1.1.1", 80))\n'
            'except PermissionError as exc:\n'
            '    assert exc.errno == errno.EPERM, f"expected EPERM on external TCP, got {exc.errno} ({exc})"\n'
            'else:\n'
            '    raise AssertionError("external TCP connect unexpectedly succeeded")\n'
            'finally:\n'
            '    tcp_sock.close()\n'
            'udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n'
            'udp_sock.settimeout(2.0)\n'
            'try:\n'
            '    udp_sock.sendto(b"x", ("1.1.1.1", 53))\n'
            'except PermissionError as exc:\n'
            '    assert exc.errno == errno.EPERM, f"expected EPERM on external UDP, got {exc.errno} ({exc})"\n'
            'else:\n'
            '    raise AssertionError("external UDP sendto unexpectedly succeeded")\n'
            'finally:\n'
            '    udp_sock.close()\n'
            'print("SENDFILE_AND_DENY_OK")\n'
        )
        result = subprocess.run(
            [sandbox_exec, '-p', profile, '--', sys.executable, '-c', script],
            cwd=self.repo,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if result.returncode != 0 and 'sandbox_apply: Operation not permitted' in result.stderr:
            self.skipTest('sandbox-exec imbriqué interdit dans cet environnement')
        self.assertEqual(0, result.returncode, result.stderr or result.stdout)
        self.assertIn('SENDFILE_AND_DENY_OK', result.stdout)

        if shutil.which('go'):
            go_dir = self.repo / 'sendfile-go-probe'
            go_dir.mkdir()
            (go_dir / 'go.mod').write_text('module example.com/sendfileprobe\n\ngo 1.21\n')
            (go_dir / 'asset.html').write_bytes(b'0123456789abcdef' * 256)
            (go_dir / 'main.go').write_text(
                'package main\n\n'
                'import (\n'
                '\t"bytes"\n'
                '\t"fmt"\n'
                '\t"io"\n'
                '\t"net"\n'
                '\t"net/http"\n'
                '\t"os"\n'
                ')\n\n'
                'func main() {\n'
                '\texpected, err := os.ReadFile("asset.html")\n'
                '\tif err != nil {\n'
                '\t\tfmt.Fprintf(os.Stderr, "read fixture: %v\\n", err)\n'
                '\t\tos.Exit(1)\n'
                '\t}\n'
                '\tln, err := net.Listen("tcp", "127.0.0.1:0")\n'
                '\tif err != nil {\n'
                '\t\tfmt.Fprintf(os.Stderr, "listen: %v\\n", err)\n'
                '\t\tos.Exit(1)\n'
                '\t}\n'
                '\tdefer ln.Close()\n'
                '\tsrv := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {\n'
                '\t\thttp.ServeFile(w, r, "asset.html")\n'
                '\t})}\n'
                '\tgo srv.Serve(ln)\n'
                '\tdefer srv.Close()\n'
                '\tclient := &http.Client{Transport: &http.Transport{DisableCompression: true}}\n'
                '\tresp, err := client.Get("http://" + ln.Addr().String() + "/asset.html")\n'
                '\tif err != nil {\n'
                '\t\tfmt.Fprintf(os.Stderr, "http get: %v\\n", err)\n'
                '\t\tos.Exit(1)\n'
                '\t}\n'
                '\tbody, readErr := io.ReadAll(resp.Body)\n'
                '\tresp.Body.Close()\n'
                '\tif readErr != nil || resp.StatusCode != 200 || !bytes.Equal(body, expected) {\n'
                '\t\tfmt.Fprintf(os.Stderr, "ServeFile failed: status=%d err=%v received=%d/%d\\n", '
                'resp.StatusCode, readErr, len(body), len(expected))\n'
                '\t\tos.Exit(1)\n'
                '\t}\n'
                '\tfmt.Println("GO_SERVEFILE_OK")\n'
                '}\n'
            )
            with prepared_sandbox(self.repo) as env:
                go_result = subprocess.run(
                    [sandbox_exec, '-p', _seatbelt_profile(self.repo, env), '--', 'go', 'run', '.'],
                    cwd=go_dir,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
            self.assertEqual(0, go_result.returncode, go_result.stderr or go_result.stdout)
            self.assertIn('GO_SERVEFILE_OK', go_result.stdout)

    def test_failure_excerpt_matches_playwright_ballot_x_and_timeout_preserves_first_failure(self):
        later_lines = ''.join(
            f'  \x1b[32m✓\x1b[39m  {i:2d} [desktop] › tests/storefront.spec.js:{i * 10}:3 › padding test output line {i:02d} (1.2s)\n'
            for i in range(2, 22)
        )
        pw_log = (
            'Running 22 tests using 1 worker\n'
            '  \x1b[31m✘\x1b[39m   1 [desktop] › tests/storefront.spec.js:42:3 › loads storefront homepage (30.0s)\n'
            '    Error: page.goto: net::ERR_CONTENT_LENGTH_MISMATCH at http://localhost:8096/\n'
            + later_lines
            + '  ✘  22 [mobile] › tests/storefront.spec.js:900:3 › TAIL_TEST_22_MARKER (30.0s)\n'
        )
        self.assertNotIn('loads storefront homepage', pw_log[-600:])
        excerpt = failure_excerpt_text(pw_log, tail_limit=600, max_excerpt=1200)
        self.assertIn('1 [desktop] › tests/storefront.spec.js:42:3 › loads storefront homepage (30.0s)', excerpt)
        self.assertIn('net::ERR_CONTENT_LENGTH_MISMATCH', excerpt)
        self.assertIn('TAIL_TEST_22_MARKER', excerpt)
        self.assertLessEqual(len(excerpt), 1800)

        log = self.root / 'pw-timeout.log'
        script = (
            'import sys, time\n'
            'print("Running 19 tests using 1 worker", flush=True)\n'
            'print("  \\u2718   1 [desktop] › tests/storefront.spec.js:42:3 › FIRST_PW_FAILURE (30.0s)", flush=True)\n'
            'print("    Error: net::ERR_CONTENT_LENGTH_MISMATCH", flush=True)\n'
            'for i in range(2, 20):\n'
            '    print(f"  -  {i:2d} [desktop] › tests/storefront.spec.js:{i*10}:3 › filler output line for tail truncation", flush=True)\n'
            'print("  \\u2718  19 [mobile] › tests/storefront.spec.js:999:3 › TAIL_PW_FAILURE (30.0s)", flush=True)\n'
            'time.sleep(60)\n'
        )
        with (self.root / 'lock').open('a') as lock:
            with self.assertRaises(FactoryError) as ctx:
                execute([sys.executable, '-c', script], self.repo, log, time.monotonic() + 0.5, lock.fileno())
        message = str(ctx.exception)
        prefix = 'temps maximal atteint (pw-timeout.log): '
        self.assertTrue(message.startswith(prefix), message)
        body = message[len(prefix):]
        self.assertIn('FIRST_PW_FAILURE', body)
        self.assertIn('net::ERR_CONTENT_LENGTH_MISMATCH', body)
        self.assertIn('TAIL_PW_FAILURE', body)
        self.assertNotIn('FIRST_PW_FAILURE', _log_tail(log, limit=600))
        self.assertLessEqual(len(body), 1800)

    def test_sandbox_check_serializes_per_canonical_repo_and_respects_deadline_and_timeout(self):
        git(self.repo, 'commit', '--allow-empty', '-m', 'base')
        worktree = self.root / 'repo-wt'
        git(self.repo, 'worktree', 'add', '--detach', worktree, 'HEAD')
        self.addCleanup(lambda: git(self.repo, 'worktree', 'remove', '--force', worktree))
        subdir = worktree / 'web'
        subdir.mkdir()

        plain_dir = self.root / 'not-a-git-repo'
        plain_dir.mkdir()
        self.assertEqual(self.repo.resolve(), canonical_repo_root(self.repo))
        self.assertEqual(self.repo.resolve(), canonical_repo_root(worktree))
        self.assertEqual(self.repo.resolve(), canonical_repo_root(subdir))
        self.assertEqual(plain_dir.resolve(), canonical_repo_root(plain_dir))

        other_repo = self.root / 'other-repo'
        other_repo.mkdir()
        git(other_repo, 'init', '-b', 'dev')
        git(other_repo, 'config', 'user.name', 'Test')
        git(other_repo, 'config', 'user.email', 'test@example.invalid')
        git(other_repo, 'commit', '--allow-empty', '-m', 'other-base')

        store = Store(self.root / 'state')
        job_log = store.home / 'runs' / 'job-alpha' / 'attempt-1' / 'check-1.log'
        merge_log = store.home / 'merge-runs' / 'org_repo' / 'pr-7' / '100' / 'check-1.log'
        qa_log = store.home / 'qa' / 'qa-123' / 'check-1.log'
        for path in (job_log, merge_log, qa_log):
            path.parent.mkdir(parents=True, exist_ok=True)
        self.assertEqual(store.home, _infer_store_home(job_log))
        self.assertEqual(store.home, _infer_store_home(merge_log))
        self.assertEqual(store.home, _infer_store_home(qa_log))
        self.assertIsNone(_infer_store_home(self.root / 'standalone.log'))
        self.assertEqual('job-alpha', _infer_job_id(store.home, job_log))
        self.assertIsNone(_infer_job_id(store.home, merge_log))

        # Re-entrancy on the same thread does not deadlock, only marks outer acquisition,
        # and keeps the lock file descriptor non-inheritable (close-on-exec).
        orig_os_open = os.open
        lock_inheritable = []

        def spy_open(path_arg, flags, mode=0o777, *args, **kwargs):
            fd = orig_os_open(path_arg, flags, mode, *args, **kwargs)
            if str(path_arg).endswith('.lock'):
                lock_inheritable.append(os.get_inheritable(fd))
            return fd

        with patch('softwarefactory.checks.os.open', side_effect=spy_open):
            with _repo_check_lock(self.repo, None, store_home=store.home) as outer:
                self.assertTrue(outer)
                with _repo_check_lock(worktree, None, store_home=store.home) as inner:
                    self.assertFalse(inner)
        self.assertEqual([False], lock_inheritable)

        # Fallback to tempfile.gettempdir() when /tmp lock directory cannot be created.
        orig_mkdir = Path.mkdir

        def fail_tmp_mkdir(path_obj, *args, **kwargs):
            if str(path_obj).startswith('/tmp/sfactory-check-locks-'):
                raise PermissionError('read-only /tmp')
            return orig_mkdir(path_obj, *args, **kwargs)

        fallback_tmp = self.root / 'fallback-tmp'
        fallback_tmp.mkdir()
        with patch.object(Path, 'mkdir', autospec=True, side_effect=fail_tmp_mkdir), \
                patch('softwarefactory.checks.tempfile.gettempdir', return_value=str(fallback_tmp)):
            with _repo_check_lock(self.repo, None, store_home=None) as acquired:
                self.assertTrue(acquired)
        self.assertTrue(any((fallback_tmp / f'sfactory-check-locks-{os.getuid()}').glob('*.lock')))

        # Two concurrent checks targeting the same canonical repo (main path + detached worktree)
        # must serialize, while a check for a different repo overlaps freely.
        first_entered = threading.Event()
        release_first = threading.Event()
        other_overlapped = threading.Event()
        state_guard = threading.Lock()
        active_same = 0
        max_same = 0
        timings = {}
        errors = []

        def fake_execute(command, cwd, logfile, deadline, lock_fd, env=None):
            nonlocal active_same, max_same
            tag = command[-1]
            if tag == 'other':
                if first_entered.is_set() and not release_first.is_set():
                    other_overlapped.set()
                return
            entered = time.monotonic()
            with state_guard:
                active_same += 1
                max_same = max(max_same, active_same)
                timings[tag] = (entered, deadline)
            try:
                if tag == 'first':
                    first_entered.set()
                    release_first.wait(timeout=5.0)
            finally:
                with state_guard:
                    active_same -= 1

        def run_one(tag, checkout_dir, repo_arg, log_path, *, deadline=None, check_timeout=None):
            try:
                with (self.root / f'{tag}.lock').open('a') as lock:
                    sandbox_check(
                        checkout_dir,
                        ['true', tag],
                        log_path,
                        deadline,
                        lock.fileno(),
                        repo=str(repo_arg),
                        check_timeout=check_timeout,
                    )
            except BaseException as exc:
                errors.append((tag, exc))

        with patch('softwarefactory.checks._sandbox_exec_path', return_value='/usr/bin/sandbox-exec'), \
                patch('softwarefactory.checks.execute', side_effect=fake_execute), \
                patch('softwarefactory.checks.reap_inactive_repo_processes', return_value=set()), \
                patch('softwarefactory.checks.reap_checkout_processes', return_value=set()), \
                patch('softwarefactory.checks._CHECK_LOCK_POLL_INTERVAL', 0.02):
            t1 = threading.Thread(target=run_one, args=('first', self.repo, self.repo, job_log))
            t1.start()
            self.assertTrue(first_entered.wait(timeout=3.0))

            # Unrelated repo runs concurrently without waiting on self.repo's lock.
            t_other = threading.Thread(target=run_one, args=('other', other_repo, other_repo, qa_log))
            t_other.start()
            t_other.join(timeout=3.0)
            self.assertTrue(other_overlapped.is_set(), 'different repositories should run concurrently')

            # Tight deadline while lock is held raises FactoryError('temps maximal atteint').
            with (self.root / 'timeout.lock').open('a') as lock:
                with self.assertRaises(FactoryError) as timeout_ctx:
                    sandbox_check(
                        worktree,
                        ['true', 'timed-out'],
                        merge_log,
                        time.monotonic() + 0.08,
                        lock.fileno(),
                        repo=str(worktree),
                    )
            self.assertEqual('temps maximal atteint', str(timeout_ctx.exception))
            self.assertNotIn('timed-out', timings)

            # Second check on detached worktree waits for first, and waiting does not shrink check_timeout.
            queued_at = time.monotonic()
            t2 = threading.Thread(
                target=run_one,
                args=('second', worktree, worktree, merge_log),
                kwargs={'check_timeout': 5.0},
            )
            t2.start()
            time.sleep(0.2)
            self.assertNotIn('second', timings)
            release_first.set()
            t1.join(timeout=3.0)
            t2.join(timeout=3.0)

        self.assertEqual([], errors)
        self.assertEqual(1, max_same)
        second_entered, second_deadline = timings['second']
        self.assertGreaterEqual(second_entered - queued_at, 0.18)
        self.assertGreaterEqual(second_deadline - second_entered, 4.7)

        # Cross-process flock exclusion on the same canonical repo lock file.
        digest = hashlib.sha256(str(self.repo.resolve()).encode('utf-8')).hexdigest()[:32]
        lock_file = store.home / 'check-locks' / f'{digest}.lock'
        ready_file = self.root / 'holder.ready'
        holder_script = (
            'import fcntl, pathlib, sys, time\n'
            'with open(sys.argv[1], "a+") as f:\n'
            '    fcntl.flock(f, fcntl.LOCK_EX)\n'
            '    pathlib.Path(sys.argv[2]).write_text("locked")\n'
            '    time.sleep(10)\n'
        )
        holder = subprocess.Popen([sys.executable, '-c', holder_script, str(lock_file), str(ready_file)])
        self.addCleanup(lambda: (holder.kill(), holder.wait(timeout=2)) if holder.poll() is None else None)
        wait_until = time.monotonic() + 3.0
        while not ready_file.exists() and time.monotonic() < wait_until:
            time.sleep(0.02)
        self.assertTrue(ready_file.exists())
        with patch('softwarefactory.checks._CHECK_LOCK_POLL_INTERVAL', 0.02):
            with self.assertRaises(FactoryError) as proc_ctx:
                with _repo_check_lock(worktree, time.monotonic() + 0.08, store_home=store.home):
                    pass
        self.assertEqual('temps maximal atteint', str(proc_ctx.exception))
        holder.terminate()
        holder.wait(timeout=2)

    def test_reap_checkout_processes_and_sandbox_check_cleanup_without_prefix_collision(self):
        verify = self.root / 'verify'
        verify_sibling = self.root / 'verify-2'
        verify.mkdir()
        verify_sibling.mkdir()

        rows = [
            (1, 0, 1, '/sbin/launchd'),
            (300, 1, 300, f'tail -f {verify}/check.log'),
            (400, 300, 300, 'python3 -m unittest'),
            (500, 400, 500, 'sf worker'),
            # Detached command path inside verify (long GOTMPDIR binary) + parent in same PGID.
            (2000, 1, 2000, 'sh -c go run ./cmd/server'),
            (2001, 2000, 2000, f'{verify}/.sfactory-sandbox-1/go-tmp/exe/server --port 8096'),
            # Exact checkout path at end of command and after '='.
            (2100, 1, 2100, f'tool --cwd={verify}'),
            # Relative command matched only via lsof cwd.
            (2200, 1, 2200, 'node server.js'),
            # Prefix collisions that MUST NOT be matched.
            (7000, 1, 7000, f'{verify_sibling}/.sfactory-sandbox-1/go-tmp/exe/server'),
            (7001, 1, 7001, f'{verify}_other/bin/server'),
            (7002, 1, 7002, f'{verify}.bak/bin/server'),
            (7003, 1, 7003, 'node sibling.js'),
        ]
        cwds = {
            2200: str(verify / 'web'),
            7003: str(verify_sibling / 'web'),
            500: str(verify),
        }
        alive = {2000, 2001, 2100, 2200}
        signals_sent = []

        def fake_killpg(pgid, sig):
            signals_sent.append(('killpg', pgid, sig))
            if sig == signal.SIGTERM and pgid == 2000:
                alive.discard(2000)
            elif sig == signal.SIGKILL:
                for pid, grp in ((2001, 2000), (2100, 2100), (2200, 2200)):
                    if grp == pgid:
                        alive.discard(pid)

        def fake_kill(pid, sig):
            if sig == 0:
                if pid not in alive:
                    raise ProcessLookupError(pid)
                return
            signals_sent.append(('kill', pid, sig))
            if sig == signal.SIGKILL:
                alive.discard(pid)

        with patch('softwarefactory.process._snapshot_process_table', return_value=rows), \
                patch('softwarefactory.process._snapshot_process_cwds', return_value=cwds), \
                patch('softwarefactory.process.os.getpid', return_value=500), \
                patch('softwarefactory.process.os.getpgrp', return_value=500), \
                patch('softwarefactory.process.os.killpg', side_effect=fake_killpg), \
                patch('softwarefactory.process.os.kill', side_effect=fake_kill), \
                patch('softwarefactory.process._TERMINATE_POLL_INTERVAL', 0.0):
            reaped = reap_checkout_processes(verify, grace=0.01)

        self.assertEqual({2000, 2001, 2100, 2200}, reaped)
        for kind, target, _ in signals_sent:
            self.assertNotIn(target, {0, 1, 300, 400, 500, 7000, 7001, 7002, 7003},
                             f'unexpected {kind} on {target}: {signals_sent}')

        with patch('softwarefactory.process._snapshot_process_table', side_effect=PermissionError('denied')):
            self.assertEqual(set(), reap_checkout_processes(verify))

        # Verify sandbox_check calls reap_checkout_processes on exit 0 and exit 1 BEFORE removing
        # .sfactory-sandbox-* and BEFORE releasing _repo_check_lock, and skips when checkout == repo.
        git(self.repo, 'commit', '--allow-empty', '-m', 'base')
        worktree = self.root / 'isolated-wt'
        git(self.repo, 'worktree', 'add', '--detach', worktree, 'HEAD')
        self.addCleanup(lambda: git(self.repo, 'worktree', 'remove', '--force', worktree))
        store = Store(self.root / 'cleanup-state')
        log = store.home / 'runs' / 'job-1' / 'attempt-1' / 'check-1.log'
        log.parent.mkdir(parents=True)
        digest = hashlib.sha256(str(self.repo.resolve()).encode('utf-8')).hexdigest()[:32]
        repo_lock_file = store.home / 'check-locks' / f'{digest}.lock'

        observations = []

        def record_reap(checkout_arg, **kwargs):
            scratch_dirs = list(Path(checkout_arg).glob('.sfactory-sandbox-*'))
            lock_held = False
            with repo_lock_file.open('r+') as probe:
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    lock_held = True
                else:
                    fcntl.flock(probe, fcntl.LOCK_UN)
            observations.append((Path(checkout_arg).resolve(), bool(scratch_dirs), lock_held))
            return set()

        with (self.root / 'job.lock').open('a') as lock, \
                patch('softwarefactory.checks._sandbox_exec_path', return_value='/usr/bin/sandbox-exec'), \
                patch('softwarefactory.checks.reap_inactive_repo_processes', return_value=set()), \
                patch('softwarefactory.checks.reap_checkout_processes', side_effect=record_reap):
            # Exit 0 on isolated worktree -> reaps while scratch exists and repo lock is held.
            with patch('softwarefactory.checks.execute', return_value=None):
                sandbox_check(worktree, ['true'], log, None, lock.fileno(), repo=str(self.repo))
            # Exit 1 (FactoryError) on isolated worktree -> still reaps and re-raises.
            with patch('softwarefactory.checks.execute', side_effect=FactoryError('code 1')):
                with self.assertRaises(FactoryError):
                    sandbox_check(worktree, ['false'], log, None, lock.fileno(), repo=str(self.repo))
            # checkout == repo -> MUST NOT reap.
            with patch('softwarefactory.checks.execute', return_value=None):
                sandbox_check(self.repo, ['true'], log, None, lock.fileno(), repo=str(self.repo))
            # checkout == canonical_repo_root(repo) (repo passed as worktree) -> MUST NOT reap.
            with patch('softwarefactory.checks.execute', return_value=None):
                sandbox_check(self.repo, ['true'], log, None, lock.fileno(), repo=str(worktree))
            # repo is None -> MUST NOT reap.
            with patch('softwarefactory.checks.execute', return_value=None):
                sandbox_check(worktree, ['true'], log, None, lock.fileno(), repo=None)
            # Failure before execute -> MUST NOT reap.
            with patch('softwarefactory.checks.command_uses_node', return_value=True), \
                    patch('softwarefactory.checks.ensure_node_modules', side_effect=FactoryError('install failed')):
                with self.assertRaises(FactoryError):
                    sandbox_check(worktree, ['npm', 'test'], log, None, lock.fileno(), repo=str(self.repo))

        self.assertEqual(
            [
                (worktree.resolve(), True, True),
                (worktree.resolve(), True, True),
            ],
            observations,
        )

        # Live detached-descendant cleanup across exit 0 and exit 1 without touching verify-2.
        if _snapshot_process_table():
            sibling_proc = subprocess.Popen(
                [sys.executable, '-c', 'import time; time.sleep(60)', str(verify_sibling / 'exe' / 'server')],
                cwd=verify_sibling,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

            def kill_proc(proc):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2)
                except subprocess.SubprocessError:
                    pass

            self.addCleanup(kill_proc, sibling_proc)

            def direct_execute(command, cwd, logfile, deadline, lock_fd, env=None):
                inner = command[command.index('--') + 1:]
                execute(inner, cwd, logfile, deadline, lock_fd, env=env)

            for exit_code in (0, 1):
                pid_file = self.root / f'detached-exit-{exit_code}.pid'
                spawn_script = (
                    'import pathlib, subprocess, sys\n'
                    'child = subprocess.Popen('
                    f'[sys.executable, "-c", "import time; time.sleep(60)", {str(verify / "exe" / "server")!r}], '
                    'stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, '
                    'start_new_session=True)\n'
                    f'pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n'
                    f'sys.exit({exit_code})\n'
                )

                def cleanup_pid(path=pid_file):
                    if path.exists():
                        try:
                            os.kill(int(path.read_text().strip()), signal.SIGKILL)
                        except (OSError, ValueError):
                            pass

                self.addCleanup(cleanup_pid)
                run_log = self.root / f'detached-exit-{exit_code}.log'
                with (self.root / 'live.lock').open('a') as lock, \
                        patch('softwarefactory.checks._sandbox_exec_path', return_value='/usr/bin/sandbox-exec'), \
                        patch('softwarefactory.checks.execute', side_effect=direct_execute):
                    if exit_code == 0:
                        sandbox_check(verify, [sys.executable, '-c', spawn_script], run_log, None, lock.fileno(), repo=str(self.repo))
                    else:
                        with self.assertRaises(FactoryError):
                            sandbox_check(verify, [sys.executable, '-c', spawn_script], run_log, None, lock.fileno(), repo=str(self.repo))
                child_pid = int(pid_file.read_text().strip())
                wait_deadline = time.monotonic() + 2.0
                while time.monotonic() < wait_deadline:
                    try:
                        os.kill(child_pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.05)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)
                self.assertIsNone(sibling_proc.poll(), 'verify-2 process must survive verify cleanup')

    def test_reap_inactive_repo_processes_reaps_sibling_orphans_and_respects_locks_and_fast_path(self):
        git(self.repo, 'commit', '--allow-empty', '-m', 'base')
        worktree = self.root / 'marcelina-wt'
        git(self.repo, 'worktree', 'add', '--detach', worktree, 'HEAD')
        self.addCleanup(lambda: git(self.repo, 'worktree', 'remove', '--force', worktree))

        other_repo = self.root / 'formable'
        other_repo.mkdir()
        git(other_repo, 'init', '-b', 'dev')
        git(other_repo, 'config', 'user.name', 'Test')
        git(other_repo, 'config', 'user.email', 'test@example.invalid')
        git(other_repo, 'commit', '--allow-empty', '-m', 'base')

        # Missing runs/ or factory.sqlite3 returns empty set cleanly.
        empty_home = self.root / 'empty-state'
        empty_home.mkdir()
        self.assertEqual(set(), reap_inactive_repo_processes(empty_home, self.repo))

        store = Store(self.root / 'state')
        self.assertEqual(set(), reap_inactive_repo_processes(store.home, self.repo))

        orphan_id = 'd2b58b17034e4187aae7ff1c20252310'
        wt_job_1 = 'wtjob111111111111111111111111111'
        wt_job_2 = 'wtjob222222222222222222222222222'
        active_id = 'active33333333333333333333333333'
        current_id = 'a89923a0045b469aa66105450b2c39b6'
        other_id = 'other444444444444444444444444444'
        missing_dir_id = 'missing5555555555555555555555555'

        with store.connection() as db:
            for jid, proj, repo_path in (
                (orphan_id, 'marcelina', str(self.repo)),
                (wt_job_1, 'marcelina-wt', str(worktree)),
                (wt_job_2, 'marcelina-wt', str(worktree)),
                (active_id, 'marcelina', str(self.repo)),
                (current_id, 'marcelina', str(self.repo)),
                (other_id, 'formable', str(other_repo)),
                (missing_dir_id, 'marcelina', str(self.repo)),
            ):
                db.execute(
                    'INSERT INTO jobs(id, project, source, request, profile, base, state) VALUES (?,?,?,?,?,?,?)',
                    (jid, proj, f'src-{jid}', 'req', json.dumps({'repo': repo_path}), 'deadbeef', 'failed'),
                )
        for jid in (orphan_id, wt_job_1, wt_job_2, active_id, current_id, other_id):
            (store.home / 'runs' / jid).mkdir(parents=True, exist_ok=True)

        # Fast path: when no process references runs/, neither SQLite nor flock is touched.
        idle_rows = [
            (1, 0, 1, '/sbin/launchd'),
            (500, 1, 500, 'sf worker'),
            (900, 1, 900, 'postgres -D /var/db'),
        ]
        with patch('softwarefactory.process._snapshot_process_table', return_value=idle_rows), \
                patch('softwarefactory.process._snapshot_process_cwds', return_value={900: '/var/db'}), \
                patch('softwarefactory.process.sqlite3.connect', side_effect=AssertionError('sqlite opened on fast path')), \
                patch('softwarefactory.process.fcntl.flock', side_effect=AssertionError('flock called on fast path')):
            self.assertEqual(set(), reap_inactive_repo_processes(store.home, self.repo))

        runs = store.home / 'runs'
        excluded_checkout = runs / orphan_id / 'attempt-9-999' / 'verify'
        rows = [
            (1, 0, 1, '/sbin/launchd'),
            (400, 1, 400, 'python3 -m unittest'),
            (500, 400, 500, 'sf worker'),
            # Leaked marcelina orphan server from attempt-3 of d2b58b17...
            (2000, 1, 2000, 'sh -c go run ./cmd/server'),
            (2001, 2000, 2000, 'go run ./cmd/server'),
            (2002, 2001, 2000, f'{runs}/{orphan_id}/attempt-3-1796332879369346000/verify/.sfactory-sandbox-1/go-tmp/b001/exe/server --port 8096'),
            # Leaked pr-* verification server caught via lsof cwd + child.
            (2100, 1, 2100, 'node server.js'),
            (2101, 2100, 2101, 'chromium --headless'),
            # Excluded checkout under orphan job must stay untouched.
            (2200, 1, 2200, f'{excluded_checkout}/bin/server'),
            # Two inactive sibling jobs sharing the same detached worktree path string.
            (2300, 1, 2300, f'{runs}/{wt_job_1}/attempt-1-100/verify/exe/server'),
            (2400, 1, 2400, f'{runs}/{wt_job_2}/pr-12-200/verify/exe/server'),
            # Active sibling holding runs/<active_id>/lock -> MUST NOT be killed.
            (3000, 1, 3000, f'{runs}/{active_id}/attempt-1-100/verify/exe/server'),
            # Current job in skip_jobs -> MUST NOT be killed or have lock created.
            (4000, 1, 4000, f'{runs}/{current_id}/attempt-2-200/verify/exe/server'),
            # Unrelated repo job -> MUST NOT be killed or have lock created.
            (5000, 1, 5000, f'{runs}/{other_id}/attempt-1-100/verify/exe/server'),
            # Job without existing runs/<id> directory -> MUST NOT create directory or lock.
            (6000, 1, 6000, f'{runs}/{missing_dir_id}/attempt-1-100/verify/exe/server'),
        ]
        cwds = {
            2100: f'{runs}/{orphan_id}/pr-42-999/verify',
        }

        alive = {2000, 2001, 2002, 2100, 2101, 2300, 2400}
        signals_sent = []
        snapshot_count = 0
        orphan_lock_held_on_rescan = []
        orig_canonical = canonical_repo_root
        canonical_calls = []

        def tracked_canonical(path_arg):
            canonical_calls.append(str(path_arg))
            return orig_canonical(path_arg)

        def fake_snapshot():
            nonlocal snapshot_count
            snapshot_count += 1
            if snapshot_count >= 2:
                lock_path = runs / orphan_id / 'lock'
                if lock_path.exists():
                    with lock_path.open('r+') as probe:
                        try:
                            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            orphan_lock_held_on_rescan.append(True)
                        else:
                            fcntl.flock(probe, fcntl.LOCK_UN)
            return rows

        def fake_killpg(pgid, sig):
            signals_sent.append(('killpg', pgid, sig))
            if sig == signal.SIGTERM:
                for pid, grp in ((2000, 2000), (2001, 2000), (2300, 2300), (2400, 2400)):
                    if grp == pgid:
                        alive.discard(pid)
            elif sig == signal.SIGKILL:
                for pid, grp in ((2002, 2000), (2100, 2100), (2101, 2101)):
                    if grp == pgid:
                        alive.discard(pid)

        def fake_kill(pid, sig):
            if sig == 0:
                if pid not in alive:
                    raise ProcessLookupError(pid)
                return
            signals_sent.append(('kill', pid, sig))
            if sig == signal.SIGKILL:
                alive.discard(pid)

        with store.claim(active_id):
            with patch('softwarefactory.process._snapshot_process_table', side_effect=fake_snapshot), \
                    patch('softwarefactory.process._snapshot_process_cwds', return_value=cwds), \
                    patch('softwarefactory.sandbox_env.canonical_repo_root', side_effect=tracked_canonical), \
                    patch('softwarefactory.process.os.getpid', return_value=500), \
                    patch('softwarefactory.process.os.getpgrp', return_value=500), \
                    patch('softwarefactory.process.os.killpg', side_effect=fake_killpg), \
                    patch('softwarefactory.process.os.kill', side_effect=fake_kill), \
                    patch('softwarefactory.process._TERMINATE_POLL_INTERVAL', 0.0):
                reaped = reap_inactive_repo_processes(
                    store.home,
                    self.repo,
                    exclude_dirs=(excluded_checkout,),
                    skip_jobs=(current_id,),
                    grace=0.01,
                )

        self.assertEqual({2000, 2001, 2002, 2100, 2101, 2300, 2400}, reaped)
        for kind, target, _ in signals_sent:
            self.assertNotIn(target, {0, 1, 400, 500, 2200, 3000, 4000, 5000, 6000},
                             f'unexpected {kind} on {target}: {signals_sent}')
        self.assertTrue(orphan_lock_held_on_rescan, 'rescan should happen while holding sibling job lock')
        # Sibling lock is released afterwards.
        with store.claim(orphan_id):
            pass
        # Skipped / unrelated / missing-dir jobs never had lock files or dirs created.
        self.assertFalse((runs / current_id / 'lock').exists())
        self.assertFalse((runs / other_id / 'lock').exists())
        self.assertFalse((runs / missing_dir_id).exists())
        # canonical_repo_root was called at most once per unique raw repo path string.
        self.assertEqual(len(canonical_calls), len(set(canonical_calls)), canonical_calls)
        self.assertEqual(1, canonical_calls.count(str(worktree)))

        # Verify sandbox_check wires store_home, exclude_dirs, and skip_jobs into reap_inactive_repo_processes.
        reap_invocations = []

        def capture_inactive(home_arg, repo_arg, *, exclude_dirs=(), skip_jobs=(), grace=1.0):
            reap_invocations.append((Path(home_arg), str(repo_arg), tuple(Path(d) for d in exclude_dirs), tuple(skip_jobs)))
            return set()

        current_checkout = runs / current_id / 'attempt-2' / 'verify'
        current_checkout.mkdir(parents=True)
        current_log = runs / current_id / 'attempt-2' / 'check-4.log'
        merge_log = store.home / 'merge-runs' / 'org_marcelina' / 'pr-5' / '1' / 'check-1.log'
        merge_log.parent.mkdir(parents=True)

        with (self.root / 'wire.lock').open('a') as lock, \
                patch('softwarefactory.checks._sandbox_exec_path', return_value='/usr/bin/sandbox-exec'), \
                patch('softwarefactory.checks.execute', return_value=None), \
                patch('softwarefactory.checks.reap_checkout_processes', return_value=set()), \
                patch('softwarefactory.checks.reap_inactive_repo_processes', side_effect=capture_inactive):
            sandbox_check(current_checkout, ['true'], current_log, None, lock.fileno(), repo=str(self.repo))
            sandbox_check(worktree, ['true'], merge_log, None, lock.fileno(), repo=str(self.repo))

        self.assertEqual(
            [
                (store.home, str(self.repo), (current_checkout,), (current_id,)),
                (store.home, str(self.repo), (worktree,), ()),
            ],
            reap_invocations,
        )

    def test_has_active_repo_sandbox_check_fast_path_filters_and_active_matches(self):
        import sqlite3

        git(self.repo, 'commit', '--allow-empty', '-m', 'base')
        worktree = self.root / 'marcelina-wt'
        git(self.repo, 'worktree', 'add', '--detach', worktree, 'HEAD')
        self.addCleanup(lambda: git(self.repo, 'worktree', 'remove', '--force', worktree))

        other_repo = self.root / 'formable'
        other_repo.mkdir()
        git(other_repo, 'init', '-b', 'dev')
        git(other_repo, 'config', 'user.name', 'Test')
        git(other_repo, 'config', 'user.email', 'test@example.invalid')
        git(other_repo, 'commit', '--allow-empty', '-m', 'base')

        # Missing factory.sqlite3 or empty jobs table returns False without inspecting processes.
        empty_home = self.root / 'empty-active-check'
        empty_home.mkdir()
        store = Store(self.root / 'active-check-state')
        with patch('softwarefactory.process._snapshot_process_table', side_effect=AssertionError('ps called')), \
                patch('softwarefactory.process._snapshot_process_cwds', side_effect=AssertionError('lsof called')):
            self.assertFalse(has_active_repo_sandbox_check(empty_home, self.repo))
            self.assertFalse(has_active_repo_sandbox_check(store.home, self.repo))

        sibling_id = '517f1e8c000000000000000000000001'
        wt_id = 'a89923a0000000000000000000000002'
        unlocked_id = 'd2b58b17000000000000000000000003'
        current_id = 'd79e5680000000000000000000000004'
        other_id = '38c32702000000000000000000000005'
        slug = 'Org/Marcelina'
        other_slug = 'Org/Formable'

        with store.connection() as db:
            for jid, proj, repo_path, origin_slug in (
                (sibling_id, 'marcelina', str(self.repo), slug),
                (wt_id, 'marcelina-wt', str(worktree), slug),
                (unlocked_id, 'marcelina', str(self.repo), slug),
                (current_id, 'marcelina', str(self.repo), slug),
                (other_id, 'formable', str(other_repo), other_slug),
            ):
                db.execute(
                    'INSERT INTO jobs(id, project, source, request, profile, base, state) VALUES (?,?,?,?,?,?,?)',
                    (
                        jid,
                        proj,
                        f'src-{jid}',
                        'req',
                        json.dumps({'repo': repo_path, 'github_origin': origin_slug}),
                        'deadbeef',
                        'running',
                    ),
                )

        runs = store.home / 'runs'
        sibling_integration = runs / sibling_id / 'pr-8-100' / 'integration'
        sibling_integration.mkdir(parents=True)
        # Non-directory .sfactory-sandbox-* file, symlinked dir, and nested node_modules dir must be ignored.
        (sibling_integration / '.sfactory-sandbox-file').write_text('not a dir')
        symlink_target = self.root / 'external-scratch'
        symlink_target.mkdir()
        (sibling_integration / '.sfactory-sandbox-link').symlink_to(symlink_target)
        (sibling_integration / 'node_modules' / '.sfactory-sandbox-nested').mkdir(parents=True)

        unlocked_verify = runs / unlocked_id / 'attempt-1-100' / 'verify'
        (unlocked_verify / '.sfactory-sandbox-unlocked').mkdir(parents=True)

        current_verify = runs / current_id / 'attempt-3-100' / 'verify'
        (current_verify / '.sfactory-sandbox-current').mkdir(parents=True)

        other_verify = runs / other_id / 'attempt-1-100' / 'verify'
        (other_verify / '.sfactory-sandbox-other').mkdir(parents=True)

        other_merge_dir = store.home / 'merge-runs' / hashlib.sha256(other_slug.casefold().encode()).hexdigest()
        other_merge_checkout = other_merge_dir / 'sfactory-merge-1' / 'checkout'
        (other_merge_checkout / '.sfactory-sandbox-other-merge').mkdir(parents=True)
        other_merge_lock = (other_merge_dir / 'lock').open('a')
        self.addCleanup(other_merge_lock.close)
        fcntl.flock(other_merge_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(lambda: fcntl.flock(other_merge_lock, fcntl.LOCK_UN))

        # Fast path: locked sibling has no real direct .sfactory-sandbox-* dir; unlocked / skip_jobs / other repo ignored;
        # no ps/lsof invocation and no lock file created for unlocked_id.
        with store.claim(sibling_id), store.claim(current_id), store.claim(other_id), \
                patch('softwarefactory.process._snapshot_process_table', side_effect=AssertionError('ps called')), \
                patch('softwarefactory.process._snapshot_process_cwds', side_effect=AssertionError('lsof called')):
            self.assertFalse(has_active_repo_sandbox_check(store.home, self.repo, skip_jobs=(current_id,)))
        self.assertFalse((runs / unlocked_id / 'lock').exists())

        # Create real .sfactory-sandbox-* in sibling pr-8-100/integration.
        (sibling_integration / '.sfactory-sandbox-live').mkdir()

        # Excluded checkout still hits fast path without calling ps/lsof.
        with store.claim(sibling_id), \
                patch('softwarefactory.process._snapshot_process_table', side_effect=AssertionError('ps called')), \
                patch('softwarefactory.process._snapshot_process_cwds', side_effect=AssertionError('lsof called')):
            self.assertFalse(
                has_active_repo_sandbox_check(
                    store.home,
                    self.repo,
                    exclude_dirs=(sibling_integration,),
                    skip_jobs=(current_id,),
                )
            )

        # Abandoned .sfactory-sandbox-* with no live unprotected process returns False.
        idle_rows = [
            (1, 0, 1, '/sbin/launchd'),
            (400, 1, 400, 'python3 -m unittest'),
            (500, 400, 500, f'sf worker {sibling_integration}'),
            (900, 1, 900, f'{unlocked_verify}/bin/server'),
        ]
        with store.claim(sibling_id), \
                patch('softwarefactory.process._snapshot_process_table', return_value=idle_rows), \
                patch('softwarefactory.process._snapshot_process_cwds', return_value={500: str(sibling_integration)}), \
                patch('softwarefactory.process.os.getpid', return_value=500), \
                patch('softwarefactory.process.os.getpgrp', return_value=500):
            self.assertFalse(has_active_repo_sandbox_check(store.home, self.repo, skip_jobs=(current_id,)))

        # Live matching process (cmdline and cwd) in locked sibling pr-*/integration returns True.
        cmd_rows = [
            *idle_rows,
            (20415, 1, 20415, f'{sibling_integration}/.sfactory-sandbox-live/go-tmp/b001/exe/server --port 8096'),
        ]
        with store.claim(sibling_id), \
                patch('softwarefactory.process._snapshot_process_table', return_value=cmd_rows), \
                patch('softwarefactory.process._snapshot_process_cwds', return_value={}), \
                patch('softwarefactory.process.os.getpid', return_value=500), \
                patch('softwarefactory.process.os.getpgrp', return_value=500):
            self.assertTrue(has_active_repo_sandbox_check(store.home, self.repo, skip_jobs=(current_id,)))

        with store.claim(sibling_id), \
                patch('softwarefactory.process._snapshot_process_table', return_value=[(1, 0, 1, '/sbin/launchd'), (20416, 1, 20416, 'node tests/run.mjs')]), \
                patch('softwarefactory.process._snapshot_process_cwds', return_value={20416: str(sibling_integration / 'web')}), \
                patch('softwarefactory.process.os.getpid', return_value=500), \
                patch('softwarefactory.process.os.getpgrp', return_value=500):
            self.assertTrue(has_active_repo_sandbox_check(store.home, self.repo, skip_jobs=(current_id,)))

        # Proof checkout under detached worktree sibling job also matches via canonical_repo_root.
        proof_checkout = runs / wt_id / 'attempt-1-200' / 'proofs' / 'candidate' / 'p1' / 'checkout'
        (proof_checkout / '.sfactory-sandbox-proof').mkdir(parents=True)
        with store.claim(wt_id), \
                patch('softwarefactory.process._snapshot_process_table', return_value=[(20500, 1, 20500, f'{proof_checkout}/bin/test')]), \
                patch('softwarefactory.process._snapshot_process_cwds', return_value={}), \
                patch('softwarefactory.process.os.getpid', return_value=500), \
                patch('softwarefactory.process.os.getpgrp', return_value=500):
            self.assertTrue(has_active_repo_sandbox_check(store.home, self.repo, skip_jobs=(current_id,)))

        # Locked merge-runs/<hash>/sfactory-*/checkout matches even when all same-repo jobs are in skip_jobs.
        merge_dir = store.home / 'merge-runs' / hashlib.sha256(slug.casefold().encode()).hexdigest()
        merge_checkout = merge_dir / 'sfactory-merge-abc' / 'checkout'
        (merge_checkout / '.sfactory-sandbox-merge').mkdir(parents=True)
        all_same_repo_jobs = (sibling_id, wt_id, unlocked_id, current_id)
        # Unlocked merge-dir -> fast path False.
        with patch('softwarefactory.process._snapshot_process_table', side_effect=AssertionError('ps called')), \
                patch('softwarefactory.process._snapshot_process_cwds', side_effect=AssertionError('lsof called')):
            self.assertFalse(has_active_repo_sandbox_check(store.home, self.repo, skip_jobs=all_same_repo_jobs))
        self.assertFalse((merge_dir / 'lock').exists())

        merge_lock = (merge_dir / 'lock').open('a')
        self.addCleanup(merge_lock.close)
        fcntl.flock(merge_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with patch('softwarefactory.process._snapshot_process_table', return_value=[(20600, 1, 20600, f'{merge_checkout}/bin/server')]), \
                    patch('softwarefactory.process._snapshot_process_cwds', return_value={}), \
                    patch('softwarefactory.process.os.getpid', return_value=500), \
                    patch('softwarefactory.process.os.getpgrp', return_value=500):
                self.assertTrue(has_active_repo_sandbox_check(store.home, self.repo, skip_jobs=all_same_repo_jobs))
                self.assertFalse(
                    has_active_repo_sandbox_check(
                        store.home,
                        self.repo,
                        exclude_dirs=(merge_checkout,),
                        skip_jobs=all_same_repo_jobs,
                    )
                )
        finally:
            fcntl.flock(merge_lock, fcntl.LOCK_UN)

        # Fail-open on unexpected exceptions.
        with patch('softwarefactory.process._read_job_repo_rows', side_effect=sqlite3.OperationalError('locked')):
            self.assertFalse(has_active_repo_sandbox_check(store.home, self.repo))

    def test_sandbox_check_waits_for_active_legacy_sandbox_and_times_out(self):
        git(self.repo, 'commit', '--allow-empty', '-m', 'base')
        store = Store(self.root / 'wait-state')
        current_id = 'd79e568048a842779177ebecd36ecc5e'
        checkout = store.home / 'runs' / current_id / 'attempt-3' / 'verify'
        checkout.mkdir(parents=True)
        log = store.home / 'runs' / current_id / 'attempt-3' / 'check-4.log'
        digest = hashlib.sha256(str(self.repo.resolve()).encode('utf-8')).hexdigest()[:32]
        repo_lock_file = store.home / 'check-locks' / f'{digest}.lock'

        events = []
        poll_results = iter([True, True, False])
        clock = [100.0]
        sleeps = []

        def fake_active(home_arg, repo_arg, *, exclude_dirs=(), skip_jobs=()):
            held = False
            with repo_lock_file.open('r+') as probe:
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    held = True
                else:
                    fcntl.flock(probe, fcntl.LOCK_UN)
            events.append(('poll', Path(home_arg), str(repo_arg), tuple(Path(d) for d in exclude_dirs), tuple(skip_jobs), held))
            return next(poll_results)

        def fake_sleep(delay):
            sleeps.append(delay)
            clock[0] += delay

        with (self.root / 'wait.lock').open('a') as lock, \
                patch('softwarefactory.checks._sandbox_exec_path', return_value='/usr/bin/sandbox-exec'), \
                patch('softwarefactory.checks._ACTIVE_SANDBOX_POLL_INTERVAL', 1.0), \
                patch('softwarefactory.checks.time.monotonic', side_effect=lambda: clock[0]), \
                patch('softwarefactory.checks.time.sleep', side_effect=fake_sleep), \
                patch('softwarefactory.checks.has_active_repo_sandbox_check', side_effect=fake_active), \
                patch('softwarefactory.checks.reap_inactive_repo_processes', side_effect=lambda *a, **kw: events.append(('reap',)) or set()), \
                patch('softwarefactory.checks.reap_checkout_processes', return_value=set()), \
                patch('softwarefactory.checks.execute', side_effect=lambda *a, **kw: events.append(('execute',))):
            sandbox_check(checkout, ['true'], log, clock[0] + 10.0, lock.fileno(), repo=str(self.repo))

        self.assertEqual([1.0, 1.0], sleeps)
        self.assertEqual(['poll', 'poll', 'poll', 'reap', 'execute'], [e[0] for e in events])
        self.assertEqual(
            (store.home, str(self.repo), (checkout,), (current_id,), True),
            events[0][1:],
        )

        # Deadline expiry raises FactoryError('temps maximal atteint') without reaping or executing.
        clock[0] = 200.0
        timeout_sleeps = []

        def fake_timeout_sleep(delay):
            timeout_sleeps.append(delay)
            clock[0] += delay

        with (self.root / 'wait.lock').open('a') as lock, \
                patch('softwarefactory.checks._ACTIVE_SANDBOX_POLL_INTERVAL', 1.0), \
                patch('softwarefactory.checks.time.monotonic', side_effect=lambda: clock[0]), \
                patch('softwarefactory.checks.time.sleep', side_effect=fake_timeout_sleep), \
                patch('softwarefactory.checks.has_active_repo_sandbox_check', return_value=True), \
                patch('softwarefactory.checks.reap_inactive_repo_processes', side_effect=AssertionError('reap must not run')), \
                patch('softwarefactory.checks.execute', side_effect=AssertionError('execute must not run')):
            with self.assertRaises(FactoryError) as ctx:
                sandbox_check(checkout, ['true'], log, 202.5, lock.fileno(), repo=str(self.repo))
        self.assertEqual('temps maximal atteint', str(ctx.exception))
        self.assertEqual([1.0, 1.0, 0.5], timeout_sleeps)

        # Unbounded deadline (None) polls with _ACTIVE_SANDBOX_POLL_INTERVAL until cleared.
        unbounded_sleeps = []
        unbounded_results = iter([True, False])
        with (self.root / 'wait.lock').open('a') as lock, \
                patch('softwarefactory.checks._sandbox_exec_path', return_value='/usr/bin/sandbox-exec'), \
                patch('softwarefactory.checks._ACTIVE_SANDBOX_POLL_INTERVAL', 1.0), \
                patch('softwarefactory.checks.time.sleep', side_effect=unbounded_sleeps.append), \
                patch('softwarefactory.checks.has_active_repo_sandbox_check', side_effect=lambda *a, **kw: next(unbounded_results)), \
                patch('softwarefactory.checks.reap_inactive_repo_processes', return_value=set()), \
                patch('softwarefactory.checks.reap_checkout_processes', return_value=set()), \
                patch('softwarefactory.checks.execute', return_value=None):
            sandbox_check(checkout, ['true'], log, None, lock.fileno(), repo=str(self.repo))
        self.assertEqual([1.0], unbounded_sleeps)


if __name__ == '__main__':
    unittest.main()
