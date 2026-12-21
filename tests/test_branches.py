import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from softwarefactory import Factory, FactoryError
from softwarefactory.branches import current_target
from softwarefactory.process import git


class BranchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = root / 'repo'
        self.remote = root / 'remote'
        self.factory = Factory(root / 'state')
        git(root, 'init', '-b', 'main', self.repo)
        git(self.repo, 'config', 'user.name', 'Test')
        git(self.repo, 'config', 'user.email', 'test@example.invalid')
        git(self.repo, 'commit', '--allow-empty', '-m', 'base')
        self.base = git(self.repo, 'rev-parse', 'HEAD')
        git(root, 'clone', '--bare', self.repo, self.remote)
        git(self.repo, 'remote', 'add', 'origin', self.remote)

    def test_concurrent_setup_from_feature_checkout_and_remote_dev_advances(self):
        git(self.repo, 'switch', '-c', 'feature')
        git(self.repo, 'commit', '--allow-empty', '-m', 'local work')
        (self.repo / 'draft').write_text('brouillon')
        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(lambda name: self.factory.register(name, self.repo), ['a', 'b', 'c']))
        for name in ('dev', 'prod'):
            self.assertEqual(self.base, git(self.remote, 'rev-parse', name))
        first = self.factory.submit('a', 'Créer une vue', 'one')
        next_tip = git(self.repo, 'rev-parse', 'feature')
        git(self.repo, 'push', 'origin', 'feature:dev')
        second = self.factory.submit('a', 'Ajouter un filtre', 'two')
        self.assertEqual(self.base, self.factory.status(first)['base'])
        self.assertEqual(next_tip, self.factory.status(second)['base'])
        self.assertEqual(next_tip, current_target(self.factory.store.profile('a')))
        self.assertEqual(self.base, git(self.repo, 'rev-parse', 'dev'))
        self.assertEqual(self.base, git(self.remote, 'rev-parse', 'prod'))
        self.assertEqual('feature', git(self.repo, 'branch', '--show-current'))
        self.assertEqual('brouillon', (self.repo / 'draft').read_text())

    def test_legacy_project_migrates_while_existing_job_and_replay_keep_snapshot(self):
        profile = dict(repo=str(self.repo), branch='main', checks=[['true']], parallel=3, attempts=2,
                       max_tasks=5, timeout=100, protected=['old'], model='chosen')
        self.factory.store.register('app', profile)
        old = self.factory.store.submit('app', 'one', 'Déjà soumise', profile, self.base)
        factory = Factory(self.factory.store.home)
        self.assertEqual(old, factory.submit('app', 'Déjà soumise', 'one'))
        self.assertEqual(profile, factory.status(old)['profile'])
        job = factory.submit('app', 'Suivante', 'two')
        saved = factory.status(job)['profile']
        self.assertEqual(('dev', 'prod'), (saved['branch'], saved['production_branch']))
        for field in ('checks', 'parallel', 'attempts', 'max_tasks', 'timeout', 'protected', 'model'):
            self.assertEqual(profile[field], saved[field])
        with self.assertRaises(FactoryError):
            factory.register('app', self.repo, branch='prod')
        self.assertEqual('', git(self.repo, 'status', '--porcelain'))

    def test_remote_only_branches_supply_distinct_tips(self):
        upstream = self.repo.parent / 'upstream'
        git(self.repo.parent, 'clone', self.remote, upstream)
        git(upstream, 'switch', '-c', 'dev')
        git(upstream, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
            'commit', '--allow-empty', '-m', 'upstream only')
        git(upstream, 'push', 'origin', 'main:prod', 'dev')
        self.factory.register('app', self.repo)
        self.assertEqual(git(upstream, 'rev-parse', 'HEAD'), git(self.repo, 'rev-parse', 'dev'))
        self.assertEqual(self.base, git(self.repo, 'rev-parse', 'prod'))
