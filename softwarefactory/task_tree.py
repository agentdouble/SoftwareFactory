import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .process import git
from .storage import FactoryError


def task_tree(store, job, bare, row):
    plan = {t['id']: t for t in job['plan']['tasks']}
    included = set()
    pending = [row['task']]
    while pending:
        name = pending.pop()
        if name not in included:
            included.add(name)
            pending.extend(plan[name]['depends_on'])
    files = set()
    with store.connection() as db:
        outputs = db.execute('SELECT task,wave,source FROM task_outputs WHERE job=? AND seq<=?',
                             (job['id'], row['seq'])).fetchall()
    for task, wave, source in outputs:
        if task in included:
            changes = git(bare, 'diff', '--no-renames', '--name-only', '-z', wave, source)
            files.update(filter(None, changes.split('\0')))
    with TemporaryDirectory() as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / 'index'), GIT_WORK_TREE=tmp)
        git(bare, 'read-tree', job['base'], env=env)
        git(bare, '--literal-pathspecs', 'reset', '-q', row['source'], '--', *sorted(files), env=env)
        return git(bare, 'write-tree', env=env)


class RecoveryError(FactoryError):
    pass


def restore_worker(previous, checkout, bare):
    try:
        common = git(previous, 'rev-parse', '--path-format=absolute', '--git-common-dir')
        top = git(previous, 'rev-parse', '--show-toplevel')
        if Path(common).resolve() != bare.resolve() or Path(top).resolve() != previous.resolve():
            raise FactoryError('checkout étranger à la demande')
        with TemporaryDirectory() as tmp:
            env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / 'index'))
            git(previous, 'read-tree', 'HEAD', env=env)
            git(previous, 'add', '-A', env=env)
            snapshot = git(previous, 'write-tree', env=env)
        original = git(previous, 'rev-parse', 'HEAD')
        target = git(checkout, 'rev-parse', 'HEAD')
        if target == original:
            git(checkout, 'read-tree', '--reset', '-u', snapshot)
        else:
            changes = git(bare, 'commit-tree', snapshot, '-p', original, '-m', 'Reprise du worker')
            try:
                merged = git(bare, 'merge-tree', '--write-tree', '--merge-base=' + original, target, changes)
            except FactoryError as exc:
                msg = str(exc).lower()
                if 'merge-base' not in msg or (
                    'unknown option' not in msg and 'git merge-tree [--write-tree]' not in msg
                ):
                    raise
                # Git < 2.40 (e.g. Apple Git 2.39.5) lacks merge-tree --merge-base=.
                base_commit = git(bare, 'commit-tree', original + '^{tree}', '-m', 'Base de reprise')
                target_commit = git(bare, 'commit-tree', target + '^{tree}', '-p', base_commit, '-m', 'Cible de reprise')
                changes_commit = git(bare, 'commit-tree', snapshot, '-p', base_commit, '-m', 'Reprise du worker')
                merged = git(bare, 'merge-tree', '--write-tree', target_commit, changes_commit)
            git(checkout, 'read-tree', '--reset', '-u', merged.splitlines()[0].strip())
    except FactoryError as exc:
        raise RecoveryError(f'Reprise impossible depuis {previous} : {exc}') from exc
