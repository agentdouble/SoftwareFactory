import fcntl
import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path


class FactoryError(Exception):
    pass


class Busy(FactoryError):
    pass


class Store:
    def __init__(self, home):
        self.home = Path(home).expanduser().resolve()
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS design_memory(
                    project TEXT NOT NULL, repository TEXT NOT NULL, kind TEXT NOT NULL,
                    key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(project,repository,kind,key)
                );
                CREATE TABLE IF NOT EXISTS merge_queue(
                    seq INTEGER PRIMARY KEY, slug TEXT NOT NULL, number INTEGER NOT NULL, title TEXT NOT NULL,
                    head TEXT NOT NULL, mode TEXT NOT NULL, provider TEXT NOT NULL, project TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued', detail TEXT NOT NULL DEFAULT '', UNIQUE(slug,number)
                );
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS projects(name TEXT PRIMARY KEY, profile TEXT NOT NULL);
                UPDATE projects SET profile=json_set(profile,'$.branch','dev','$.production_branch','prod')
                    WHERE json_extract(profile,'$.production_branch') IS NULL;
                CREATE TABLE IF NOT EXISTS jobs(
                    id TEXT PRIMARY KEY, project TEXT NOT NULL, source TEXT NOT NULL,
                    request TEXT NOT NULL, profile TEXT NOT NULL, base TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued', attempt INTEGER NOT NULL DEFAULT 0,
                    plan TEXT, candidate TEXT, feedback TEXT NOT NULL DEFAULT '',
                    elapsed REAL NOT NULL DEFAULT 0, UNIQUE(project, source)
                );
                CREATE INDEX IF NOT EXISTS jobs_project ON jobs(project);
                CREATE TABLE IF NOT EXISTS signals(
                    project TEXT NOT NULL, source TEXT NOT NULL, request TEXT NOT NULL,
                    case_key TEXT, job TEXT NOT NULL, PRIMARY KEY(project, source)
                );
                CREATE INDEX IF NOT EXISTS signals_case ON signals(project, case_key);
                INSERT OR IGNORE INTO signals(project,source,request,job) SELECT project,source,request,id FROM jobs;
                CREATE TABLE IF NOT EXISTS events(
                    seq INTEGER PRIMARY KEY, job TEXT NOT NULL,
                    time TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    kind TEXT NOT NULL, detail TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_job_seq ON events(job,seq);
                CREATE TABLE IF NOT EXISTS task_outputs(
                    seq INTEGER PRIMARY KEY, job TEXT NOT NULL, task TEXT NOT NULL, wave TEXT NOT NULL,
                    source TEXT NOT NULL, head TEXT, base_sha TEXT, base_ref TEXT, slug TEXT,
                    state TEXT NOT NULL DEFAULT 'pending', url TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
                    UNIQUE(job,task,source)
                );
                CREATE TABLE IF NOT EXISTS job_prs(
                    job TEXT PRIMARY KEY,
                    branch TEXT NOT NULL,
                    base_sha TEXT NOT NULL,
                    base_ref TEXT NOT NULL,
                    slug TEXT NOT NULL DEFAULT '',
                    head TEXT NOT NULL DEFAULT '',
                    candidate TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL DEFAULT 'pending',
                    url TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS kanban_links(
                    job TEXT PRIMARY KEY, ticket_id TEXT UNIQUE NOT NULL, origin TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS kanban_errors(
                    ticket_id TEXT PRIMARY KEY, project_path TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS github_issues(
                    project TEXT NOT NULL,
                    slug TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL DEFAULT '',
                    author TEXT NOT NULL DEFAULT '',
                    job_id TEXT NOT NULL DEFAULT '',
                    ticket_id TEXT NOT NULL DEFAULT '',
                    pr_url TEXT NOT NULL DEFAULT '',
                    commented_pr_url TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL DEFAULT 'imported',
                    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    updated_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    PRIMARY KEY(slug, number)
                );
                CREATE INDEX IF NOT EXISTS github_issues_job ON github_issues(job_id);
                CREATE TABLE IF NOT EXISTS bugs(
                    id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    project TEXT NOT NULL,
                    repository TEXT NOT NULL,
                    source TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    category TEXT NOT NULL,
                    title TEXT NOT NULL,
                    observed TEXT NOT NULL DEFAULT '',
                    expected TEXT NOT NULL DEFAULT '',
                    file TEXT NOT NULL DEFAULT '',
                    reproduction TEXT NOT NULL DEFAULT '',
                    repro_command TEXT,
                    escaped INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'open',
                    job_id TEXT NOT NULL DEFAULT '',
                    qa_run_id TEXT NOT NULL DEFAULT '',
                    sha TEXT NOT NULL DEFAULT '',
                    guardrail TEXT NOT NULL DEFAULT '',
                    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    resolved_at TEXT
                );
                CREATE INDEX IF NOT EXISTS bugs_project ON bugs(project, status);
                CREATE INDEX IF NOT EXISTS bugs_fingerprint ON bugs(project, repository, fingerprint);
                CREATE TABLE IF NOT EXISTS qa_runs(
                    id TEXT PRIMARY KEY,
                    project TEXT NOT NULL,
                    repository TEXT NOT NULL,
                    rev TEXT NOT NULL,
                    sha TEXT NOT NULL,
                    state TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    report_path TEXT NOT NULL,
                    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                );
                CREATE INDEX IF NOT EXISTS qa_runs_project ON qa_runs(project, created_at);
                CREATE TABLE IF NOT EXISTS idea_runs(
                    id TEXT PRIMARY KEY,
                    project TEXT NOT NULL,
                    repository TEXT NOT NULL,
                    sha TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_count INTEGER NOT NULL DEFAULT 0,
                    summary TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                );
                CREATE INDEX IF NOT EXISTS idea_runs_project ON idea_runs(project, created_at);
                CREATE TABLE IF NOT EXISTS unblock_runs(
                    id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL DEFAULT '',
                    project TEXT NOT NULL DEFAULT '',
                    kind TEXT NOT NULL DEFAULT '',
                    fingerprint TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT '',
                    action TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    sf_commit TEXT NOT NULL DEFAULT '',
                    sf_branch TEXT NOT NULL DEFAULT '',
                    resumed_jobs TEXT NOT NULL DEFAULT '[]',
                    error TEXT NOT NULL DEFAULT '',
                    report_path TEXT NOT NULL DEFAULT '',
                    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                );
                CREATE INDEX IF NOT EXISTS unblock_runs_job ON unblock_runs(job_id, created_at);
                CREATE INDEX IF NOT EXISTS unblock_runs_fp ON unblock_runs(fingerprint, created_at);
                CREATE TABLE IF NOT EXISTS agent_usage(
                    seq INTEGER PRIMARY KEY,
                    created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                    scope TEXT NOT NULL DEFAULT 'job',
                    job_id TEXT NOT NULL DEFAULT '',
                    project TEXT NOT NULL DEFAULT '',
                    role TEXT NOT NULL,
                    task TEXT NOT NULL DEFAULT '',
                    provider TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    effort TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ok',
                    turns INTEGER NOT NULL DEFAULT 0,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    thinking_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
                    duration_seconds REAL NOT NULL DEFAULT 0,
                    cost_usd REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS agent_usage_job ON agent_usage(job_id, seq);
                CREATE INDEX IF NOT EXISTS agent_usage_project ON agent_usage(project, seq);
            """)
            db.execute('BEGIN IMMEDIATE')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(merge_queue)')}
            if 'effort' not in columns:
                db.execute("ALTER TABLE merge_queue ADD COLUMN effort TEXT NOT NULL DEFAULT 'high'")
            if 'model' not in columns:
                db.execute("ALTER TABLE merge_queue ADD COLUMN model TEXT NOT NULL DEFAULT ''")
            if 'base' not in columns:
                db.execute("ALTER TABLE merge_queue ADD COLUMN base TEXT NOT NULL DEFAULT 'dev'")
            unblock_columns = {row['name'] for row in db.execute('PRAGMA table_info(unblock_runs)')}
            if 'kind' not in unblock_columns:
                db.execute("ALTER TABLE unblock_runs ADD COLUMN kind TEXT NOT NULL DEFAULT ''")
            job_prs_columns = {row['name'] for row in db.execute('PRAGMA table_info(job_prs)')}
            if 'candidate' not in job_prs_columns:
                db.execute("ALTER TABLE job_prs ADD COLUMN candidate TEXT NOT NULL DEFAULT ''")

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.home / 'factory.sqlite3', timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def projects_for_repo(self, repo):
        with self.connection() as db:
            return [row[0] for row in db.execute(
                "SELECT name FROM projects WHERE json_extract(profile,'$.repo')=? ORDER BY name", (str(repo),))]

    def list_projects(self):
        with self.connection() as db:
            return [
                (row['name'], json.loads(row['profile']))
                for row in db.execute('SELECT name, profile FROM projects ORDER BY name')
            ]

    def check_available(self, name):
        with self.connection() as db:
            if db.execute('SELECT 1 FROM projects WHERE name=?', (name,)).fetchone():
                raise FactoryError(f'le nom de projet {name!r} est déjà utilisé')

    def register(self, name, profile, replace=True):
        with self.connection() as db:
            if replace:
                db.execute('INSERT OR REPLACE INTO projects VALUES (?,?)', (name, json.dumps(profile)))
            elif not db.execute('INSERT OR IGNORE INTO projects VALUES (?,?)', (name, json.dumps(profile))).rowcount:
                raise FactoryError(f'le nom de projet {name!r} est déjà utilisé')

    def profile(self, name):
        with self.connection() as db:
            row = db.execute('SELECT profile FROM projects WHERE name=?', (name,)).fetchone()
        if row is None:
            raise FactoryError(f'projet inconnu: {name}')
        return json.loads(row[0])

    def replay(self, project, source, request):
        with self.connection() as db:
            row = db.execute('SELECT job,request FROM signals WHERE project=? AND source=?', (project, source)).fetchone()
        if row and row['request'] != request:
            raise FactoryError('cet identifiant source désigne déjà une demande différente')
        return row['job'] if row else None

    def submit(self, project, source, request, profile, base, case_key=None):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = db.execute('SELECT job,request FROM signals WHERE project=? AND source=?',
                                  (project, source)).fetchone()
            if existing:
                if existing['request'] != request:
                    raise FactoryError('cet identifiant source désigne déjà une demande différente')
                return existing['job']
            encoded = json.dumps(profile)
            candidates = [encoded]
            if case_key:
                roles = profile.get('roles')
                uniform = isinstance(roles, dict) and all(
                    roles.get(role) == {
                        'provider': profile.get('provider', 'codex'),
                        'effort': profile.get('effort', 'high'),
                        'model': profile.get('model'),
                    }
                    for role in ('coordinator', 'worker', 'reviewer', 'bug-hunter')
                    if role in roles
                )
                if uniform:
                    candidates.append(json.dumps({key: value for key, value in profile.items() if key != 'roles'}))
                if profile.get('effort') == 'high':
                    candidates.append(json.dumps({key: value for key, value in profile.items() if key != 'effort'}))
                    if uniform:
                        candidates.append(
                            json.dumps({key: value for key, value in profile.items() if key not in ('effort', 'roles')})
                        )
            placeholders = ','.join('?' for _ in candidates)
            related = db.execute(f"""
                SELECT j.id FROM signals s JOIN jobs j ON s.job=j.id
                WHERE s.project=? AND s.case_key=? AND j.base=? AND j.profile IN ({placeholders}) AND j.state='queued'
                ORDER BY j.rowid LIMIT 1
            """, (project, case_key, base, *candidates)).fetchone() if case_key else None
            job = related['id'] if related else uuid.uuid4().hex
            if not related:
                db.execute('INSERT INTO jobs(id,project,source,request,profile,base) VALUES (?,?,?,?,?,?)',
                           (job, project, source, request, encoded, base))
            db.execute('INSERT INTO signals VALUES (?,?,?,?,?)', (project, source, request, case_key, job))
            db.execute('INSERT INTO events(job,kind,detail) VALUES (?,?,?)',
                       (job, 'signal_attached' if related else 'queued', source))
        if not related and not str(source).startswith('mimpli:'):
            from . import kanban

            kanban.notify_job(self, job, kind='queued', create_if_missing=True)
        return job

    def signals(self, job):
        with self.connection() as db:
            return [dict(row) for row in db.execute(
                'SELECT source,request,case_key FROM signals WHERE job=? ORDER BY rowid', (job,))]

    def job(self, job):
        with self.connection() as db:
            row = db.execute('SELECT * FROM jobs WHERE id=?', (job,)).fetchone()
        if row is None:
            raise FactoryError(f'demande inconnue: {job}')
        data = dict(row)
        for key in ('profile', 'plan'):
            if data[key] is not None:
                data[key] = json.loads(data[key])
        return data

    def list(self):
        with self.connection() as db:
            rows = db.execute('SELECT id, project, source, state, attempt, candidate FROM jobs ORDER BY rowid')
            return [dict(row) for row in rows]

    def events(self, job, after=0):
        with self.connection() as db:
            return [dict(r) for r in db.execute(
                'SELECT seq,time,kind,detail FROM events WHERE job=? AND seq>? ORDER BY seq', (job, after))]

    def record(self, job, kind, detail='', **changes):
        with self.connection() as db:
            if changes:
                fields = ','.join(f'{key}=?' for key in changes)
                db.execute(f'UPDATE jobs SET {fields} WHERE id=?', (*changes.values(), job))
            db.execute('INSERT INTO events(job,kind,detail) VALUES (?,?,?)', (job, kind, detail))
        from . import kanban

        kanban.notify_job(self, job, kind=kind, state_changed='state' in changes)

    def finish_worker(self, job, task, wave, source, changed):
        with self.connection() as db:
            if changed:
                db.execute('INSERT OR IGNORE INTO task_outputs(job,task,wave,source) VALUES (?,?,?,?)',
                           (job, task, wave, source))
            detail = json.dumps([task, source, sorted(changed)])
            db.execute("INSERT INTO events(job,kind,detail) VALUES (?,'worker_finished',?)", (job, detail))
        from . import kanban

        kanban.notify_job(self, job, kind='worker_finished')

    def task_prs(self, job):
        with self.connection() as db:
            return latest_task_prs(db, job)

    def job_pr(self, job):
        with self.connection() as db:
            row = db.execute('SELECT * FROM job_prs WHERE job=?', (job,)).fetchone()
        return dict(row) if row else None

    def job_pr_numbers(self, job):
        numbers = set()
        with self.connection() as db:
            for row in db.execute('SELECT url FROM job_prs WHERE job=? AND url!=?', (job, '')):
                num = pr_number_from_url(row['url'])
                if num is not None:
                    numbers.add(num)
            for row in db.execute('SELECT url FROM task_outputs WHERE job=? AND url!=?', (job, '')):
                num = pr_number_from_url(row['url'])
                if num is not None:
                    numbers.add(num)
            for row in db.execute("SELECT detail FROM events WHERE job=? AND kind='pr_opened'", (job,)):
                num = pr_number_from_url(row['detail'])
                if num is not None:
                    numbers.add(num)
        return sorted(numbers)

    def find_job_by_pr(self, pr_number, *, slug=None, repo=None, project=None):
        target = int(pr_number)
        slug_cf = slug.casefold() if slug else None
        repo_str = str(Path(repo).resolve()) if repo else None
        candidates = []
        with self.connection() as db:
            jp_rows = db.execute(
                """SELECT p.job, p.url, p.slug, j.project, j.profile
                   FROM job_prs p JOIN jobs j ON p.job=j.id
                   WHERE p.url != '' ORDER BY p.rowid DESC"""
            ).fetchall()
            for row in jp_rows:
                if pr_number_from_url(row['url']) != target:
                    continue
                profile = json.loads(row['profile'])
                if project and row['project'] != project:
                    continue
                if repo_str and profile.get('repo') != repo_str:
                    continue
                row_slug = (row['slug'] or profile.get('github_origin') or '').casefold()
                if slug_cf and row_slug and row_slug != slug_cf:
                    continue
                if row['job'] not in candidates:
                    candidates.append(row['job'])
            rows = db.execute(
                """SELECT t.job, t.url, t.slug, j.project, j.profile
                   FROM task_outputs t JOIN jobs j ON t.job=j.id
                   WHERE t.url != '' ORDER BY t.seq DESC"""
            ).fetchall()
            for row in rows:
                if pr_number_from_url(row['url']) != target:
                    continue
                profile = json.loads(row['profile'])
                if project and row['project'] != project:
                    continue
                if repo_str and profile.get('repo') != repo_str:
                    continue
                row_slug = (row['slug'] or profile.get('github_origin') or '').casefold()
                if slug_cf and row_slug and row_slug != slug_cf:
                    continue
                if row['job'] not in candidates:
                    candidates.append(row['job'])
            ev_rows = db.execute(
                """SELECT e.job, e.detail, j.project, j.profile
                   FROM events e JOIN jobs j ON e.job=j.id
                   WHERE e.kind='pr_opened' ORDER BY e.seq DESC"""
            ).fetchall()
            for row in ev_rows:
                if pr_number_from_url(row['detail']) != target:
                    continue
                profile = json.loads(row['profile'])
                if project and row['project'] != project:
                    continue
                if repo_str and profile.get('repo') != repo_str:
                    continue
                row_slug = (profile.get('github_origin') or '').casefold()
                if slug_cf and row_slug and row_slug != slug_cf:
                    continue
                if row['job'] not in candidates:
                    candidates.append(row['job'])
        if not candidates:
            raise FactoryError(f'Aucune demande SoftwareFactory trouvée pour la PR #{target}.')
        if len(candidates) > 1 and not repo_str and not slug_cf and not project:
            raise FactoryError(f'Plusieurs projets ont une PR #{target}. Préciser --project ou l’identifiant de demande.')
        return candidates[0]

    def directory(self, job):
        self.job(job)
        path = self.home / 'runs' / job
        path.mkdir(parents=True, exist_ok=True)
        return path

    @contextmanager
    def claim(self, job):
        with (self.directory(job) / 'lock').open('a') as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Busy('demande déjà en cours') from exc
            yield handle.fileno()


def pr_number_from_url(url):
    match = re.search(r'/pull/(\d+)(?:/|$)', str(url or ''))
    return int(match[1]) if match else None


def latest_task_prs(db, job):
    return [dict(r) for r in db.execute("""
        SELECT task,state,head,url,error,base_ref FROM task_outputs WHERE seq IN
        (SELECT coalesce(min(CASE WHEN state!='opened' THEN seq END), max(seq))
         FROM task_outputs WHERE job=? GROUP BY task) ORDER BY seq
    """, (job,))]


def candidate_ready_for_verify(events):
    """Return True when the latest attempt already integrated a candidate without a subsequent repair/revision."""
    seen_integrated = False
    for ev in reversed(events):
        kind = ev.get('kind')
        if kind in ('repair', 'revision_requested', 'worker_started'):
            return False
        if kind == 'integrated':
            seen_integrated = True
            break
        if kind == 'running':
            break
    return seen_integrated
