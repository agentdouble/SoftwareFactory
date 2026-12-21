import fcntl
import hashlib

from .branches import DEV, is_mergeable_base_branch
from .storage import FactoryError


def directory(store, slug):
    key = hashlib.sha256(slug.casefold().encode()).hexdigest()
    return store.home / 'merge-runs' / key


def entries(store, slug):
    with store.connection() as db:
        return [
            dict(row)
            for row in db.execute('SELECT * FROM merge_queue WHERE slug=? ORDER BY seq', (slug.casefold(),))
        ]


def enqueue(store, slug, prs, mode, provider, project, *, effort='high', model=None):
    if mode not in ('direct', 'agent') or not prs or any(not is_mergeable_base_branch(pr.get('base')) for pr in prs):
        raise FactoryError('La fusion depuis SoftwareFactory ne peut pas cibler prod, main ou master.')
    slug = slug.casefold()
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        for pr in prs:
            row = db.execute(
                'SELECT * FROM merge_queue WHERE slug=? AND number=?', (slug, pr['number'])
            ).fetchone()
            if row and row['state'] != 'blocked':
                continue
            base = str(pr.get('base') or DEV).strip() or DEV
            values = (slug, pr['number'], pr['title'], pr['head'], mode, provider, project, effort, model or '', base)
            db.execute(
                """INSERT INTO merge_queue(slug,number,title,head,mode,provider,project,effort,model,base) VALUES(?,?,?,?,?,?,?,?,?,?)
                          ON CONFLICT(slug,number) DO UPDATE SET head=excluded.head, mode=excluded.mode,
                          title=excluded.title, provider=excluded.provider, effort=excluded.effort,
                          model=excluded.model, project=excluded.project, base=excluded.base, state='queued', detail=''""",
                values,
            )


def update_head(store, seq, head):
    if not seq or not head:
        return
    with store.connection() as db:
        db.execute('UPDATE merge_queue SET head=? WHERE seq=?', (head, seq))


def _next_pending_row(db, store, slug):
    from . import pause

    rows = db.execute(
        """SELECT * FROM merge_queue WHERE slug=? AND state IN ('queued','working')
                        ORDER BY seq""",
        (slug.casefold(),),
    ).fetchall()
    return next(
        (r for r in rows if not pause.is_pr_paused(store, r['slug'], r['number'], project=r['project'])),
        None,
    )


def has_pending(store, slug):
    with store.connection() as db:
        return _next_pending_row(db, store, slug) is not None


def drain(store, slug, merge, *, max_items=None):
    if max_items is not None and max_items <= 0:
        return 0
    root = directory(store, slug)
    root.mkdir(parents=True, exist_ok=True)
    processed = 0
    with (root / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        while True:
            if max_items is not None and processed >= max_items:
                return processed
            with store.connection() as db:
                row = _next_pending_row(db, store, slug)
                if row is None:
                    return processed
                db.execute("UPDATE merge_queue SET state='working' WHERE seq=?", (row['seq'],))
            try:
                detail = merge(dict(row), lock.fileno())
                state = 'merged'
            except Exception as exc:
                state, detail = 'blocked', str(exc)
            with store.connection() as db:
                db.execute('UPDATE merge_queue SET state=?,detail=? WHERE seq=?', (state, detail, row['seq']))
            processed += 1


def cancel_prs(store, slug, numbers):
    if not slug or not numbers:
        return []
    slug = slug.casefold()
    targets = sorted({int(n) for n in numbers})
    placeholders = ','.join('?' for _ in targets)
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        rows = db.execute(
            f'SELECT number, state FROM merge_queue WHERE slug=? AND number IN ({placeholders})',
            (slug, *targets),
        ).fetchall()
        working = [row['number'] for row in rows if row['state'] == 'working']
        if working:
            joined = ', '.join(f'#{n}' for n in working)
            raise FactoryError(f'Fusion en cours pour {joined}. Attendre la fin avant de modifier.')
        cancelled = [row['number'] for row in rows if row['state'] in ('queued', 'blocked')]
        if cancelled:
            c_placeholders = ','.join('?' for _ in cancelled)
            db.execute(
                f"DELETE FROM merge_queue WHERE slug=? AND number IN ({c_placeholders}) AND state IN ('queued','blocked')",
                (slug, *cancelled),
            )
    return cancelled
