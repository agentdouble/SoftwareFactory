import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .process import git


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
