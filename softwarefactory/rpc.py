import json
import shlex
import sys
import uuid
from pathlib import Path

from . import (
    allocation,
    auto_merge,
    branches,
    bugs,
    desk_tasks,
    full_auto,
    ideas,
    issues,
    kanban,
    kanban_launchd,
    merge_queue,
    pause,
    providers,
    qa,
    unblocker,
)
from .design import gate as design_gate
from .design import policy as design_policy
from .monitor import controller_present
from .process import git
from .project_memory import catalog as memory_catalog
from .storage import FactoryError

SCHEMA_VERSION = 1


def _read_params(args):
    raw = getattr(args, 'params', None)
    if raw:
        data = json.loads(raw)
    elif getattr(args, 'stdin', False):
        text = sys.stdin.read().strip()
        data = json.loads(text) if text else {}
    else:
        data = {}
    if not isinstance(data, dict):
        raise FactoryError('Les paramètres RPC doivent être un objet JSON.')
    return data


def _sf_version_info(store):
    repo = unblocker.resolve_sf_repo(store)
    commit = ''
    branch = ''
    if repo is not None:
        try:
            commit = git(repo, 'rev-parse', '--short', 'HEAD')
            branch = git(repo, 'rev-parse', '--abbrev-ref', 'HEAD')
        except FactoryError:
            pass
    return {
        'commit': commit,
        'branch': branch,
        'repo': str(repo) if repo is not None else '',
    }


def _tail_file(path, max_lines=12, max_chars=2400):
    target = Path(path)
    if not target.is_file():
        return ''
    try:
        lines = target.read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return ''
    tail = '\n'.join(lines[-max_lines:]).strip()
    if len(tail) > max_chars:
        return tail[-max_chars:]
    return tail


def _job_title_and_preview(raw_request):
    text = str(raw_request or '').strip()
    if not text:
        return ('Sans titre', '')
    if text.startswith('{'):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                title = str(obj.get('title') or '').strip()
                req = str(obj.get('request') or '').strip()
                if title:
                    return (title[:140], (req or title)[:280])
                if req:
                    first = req.splitlines()[0].strip()
                    return (first[:140], req[:280])
        except ValueError:
            pass
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    first = lines[0] if lines else text
    return (first[:140], text[:280])


def _merge_queue_all(store, limit=40):
    with store.connection() as db:
        rows = db.execute(
            'SELECT * FROM merge_queue ORDER BY seq DESC LIMIT ?',
            (max(1, int(limit)),),
        ).fetchall()
    return [dict(row) for row in rows]


def _job_summaries(store, *, project=None, limit=60):
    params = []
    where = ''
    if project:
        where = ' WHERE project=?'
        params.append(project)
    params.append(max(1, int(limit)))
    with store.connection() as db:
        rows = db.execute(
            f'SELECT id, project, source, request, state, attempt, candidate, feedback FROM jobs{where} '
            'ORDER BY rowid DESC LIMIT ?',
            tuple(params),
        ).fetchall()
        job_ids = [r['id'] for r in rows]
        last_events = {}
        pr_urls_map = {}
        usage_map = {}
        if job_ids:
            placeholders = ','.join('?' for _ in job_ids)
            for ev in db.execute(
                f'SELECT e.job, e.kind, e.time FROM events e '
                f'INNER JOIN (SELECT job, MAX(seq) AS max_seq FROM events WHERE job IN ({placeholders}) GROUP BY job) m '
                'ON e.job = m.job AND e.seq = m.max_seq',
                tuple(job_ids),
            ).fetchall():
                last_events[ev['job']] = {'kind': ev['kind'], 'time': ev['time']}
            for pr in db.execute(
                f'SELECT job, url FROM task_outputs WHERE job IN ({placeholders}) AND url IS NOT NULL AND url != "" ORDER BY rowid',
                tuple(job_ids),
            ).fetchall():
                urls = pr_urls_map.setdefault(pr['job'], [])
                if pr['url'] not in urls:
                    urls.append(pr['url'])
            for pr in db.execute(
                f'SELECT job, url FROM job_prs WHERE job IN ({placeholders}) AND url IS NOT NULL AND url != ""',
                tuple(job_ids),
            ).fetchall():
                urls = pr_urls_map.setdefault(pr['job'], [])
                if pr['url'] not in urls:
                    urls.append(pr['url'])
            for row in db.execute(
                f'SELECT job_id, COALESCE(SUM(cost_usd), 0) AS cost_usd, '
                f'COALESCE(SUM(input_tokens + output_tokens + cache_read_tokens + cache_creation_tokens), 0) AS tokens '
                f'FROM agent_usage WHERE job_id IN ({placeholders}) GROUP BY job_id',
                tuple(job_ids),
            ).fetchall():
                usage_map[row['job_id']] = {
                    'cost_usd': round(float(row['cost_usd'] or 0.0), 4),
                    'total_tokens': int(row['tokens'] or 0),
                }

    items = []
    for row in rows:
        job_id = row['id']
        title, preview = _job_title_and_preview(row['request'])
        ev = last_events.get(job_id) or {}
        u = usage_map.get(job_id) or {'cost_usd': 0.0, 'total_tokens': 0}
        items.append({
            'id': job_id,
            'project': row['project'],
            'source': row['source'],
            'state': row['state'],
            'attempt': int(row['attempt'] or 0),
            'title': title,
            'request_preview': preview,
            'candidate': row['candidate'] or '',
            'feedback': (row['feedback'] or '').strip(),
            'is_live': bool(row['state'] == 'running' and controller_present(store.home, job_id)),
            'paused': bool(pause.is_job_paused(store, job_id)),
            'pr_urls': pr_urls_map.get(job_id, []),
            'last_event_kind': ev.get('kind', ''),
            'last_event_time': ev.get('time', ''),
            'cost_usd': u['cost_usd'],
            'total_tokens': u['total_tokens'],
        })
    return items


def _projects_summary(store):
    active_states = {'queued', 'running', 'retry', 'design_resume', 'verify_resume'}
    jobs_total = {}
    jobs_active = {}
    bugs_open = {}
    with store.connection() as db:
        for row in db.execute('SELECT project, state FROM jobs').fetchall():
            proj = row['project']
            jobs_total[proj] = jobs_total.get(proj, 0) + 1
            if row['state'] in active_states:
                jobs_active[proj] = jobs_active.get(proj, 0) + 1
        for row in db.execute("SELECT project, count(*) AS cnt FROM bugs WHERE status IN ('open', 'fixing') GROUP BY project").fetchall():
            bugs_open[row['project']] = int(row['cnt'])

    pause_state = pause.status(store)
    auto_state = auto_merge.status(store)
    full_auto_state = full_auto.status(store)
    paused_names = {k.casefold() for k in pause_state['projects']}
    auto_names = {k.casefold() for k in auto_state['projects']}
    full_auto_names = {k.casefold() for k in full_auto_state['projects']}
    issues_policies = issues.policy(store)['projects']

    result = []
    for name, profile in store.list_projects():
        idea_pol = ideas.policy_from_profile(name, profile)
        journeys_count = 0
        try:
            journeys, _ = memory_catalog(store, name, profile)
            journeys_count = len(journeys)
        except FactoryError:
            journeys_count = 0
        design_cfg = design_policy.settings(store, name, profile)
        current_branch = str(profile.get('branch') or branches.DEV)
        branch_info = branches.list_candidate_branches(
            profile.get('repo'),
            current=current_branch,
            include_remote=False,
        )
        result.append({
            'name': name,
            'repo': str(profile.get('repo') or ''),
            'branch': current_branch,
            'available_branches': branch_info['branches'],
            'ideas': {
                'enabled': bool(idea_pol['enabled']),
                'max_ideas': int(idea_pol['max_ideas']),
                'guidance': str(idea_pol['guidance'] or ''),
            },
            'issues': issues_policies.get(name, dict(issues.DEFAULT_POLICY)),
            'bug_hunt': bool(profile.get('bug_hunt', False)),
            'web_health': bool(profile.get('web_health', True)),
            'auto_merge': bool(auto_state['enabled_all'] or name.casefold() in auto_names),
            'auto_merge_explicit': bool(name.casefold() in auto_names),
            'full_auto': bool(name.casefold() in full_auto_names),
            'paused': bool(pause_state['paused_all'] or name.casefold() in paused_names),
            'paused_explicit': bool(name.casefold() in paused_names),
            'design_configured': bool(design_cfg),
            'jobs_total': jobs_total.get(name, 0),
            'jobs_active': jobs_active.get(name, 0),
            'bugs_open': bugs_open.get(name, 0),
            'memory_journeys': journeys_count,
        })
    result.sort(key=lambda item: item['name'].casefold())
    return result


def overview(factory, params):
    store = factory.store
    project = (params.get('project') or '').strip() or None
    job_limit = int(params.get('job_limit', 60))
    svc = kanban_launchd.service_status(store)
    svc['error_log_tail'] = _tail_file(kanban_launchd.default_log_dir() / 'softwarefactory-kanban-error.log')
    alloc = {**allocation.current(store), **allocation.live_usage(store)}
    return {
        'schema_version': SCHEMA_VERSION,
        'version': _sf_version_info(store),
        'sf_home': str(store.home),
        'bug_severities': list(bugs.SEVERITIES) if hasattr(bugs, 'SEVERITIES') else ['critical', 'high', 'medium', 'low'],
        'bug_categories': list(bugs.CATEGORIES) if hasattr(bugs, 'CATEGORIES') else [
            'logic', 'edge-case', 'regression', 'error-handling',
            'concurrency', 'security', 'ui-runtime', 'missing-test', 'contract',
        ],
        'service': svc,
        'pause': pause.status(store),
        'auto_merge': auto_merge.status(store),
        'full_auto': full_auto.status(store),
        'allocation': alloc,
        'roles': providers.role_preferences(store),
        'unblock_policy': unblocker.policy(store),
        'qa_auto_policy': qa.auto_policy(store),
        'issues_policy': issues.policy(store),
        'projects': _projects_summary(store),
        'jobs': _job_summaries(store, project=project, limit=job_limit),
        'merge_queue': _merge_queue_all(store, limit=40),
        'unblock_runs': unblocker.list_runs(store, limit=30),
        'qa_runs': qa.list_runs(store, project=project)[:30],
        'bugs': bugs.list_bugs(store, project=project, status='all')[:60],
        'metrics': bugs.metrics(store, project=project),
    }


def _handle_service(factory, action, params):
    store = factory.store
    if action == 'status':
        svc = kanban_launchd.service_status(store)
        svc['error_log_tail'] = _tail_file(kanban_launchd.default_log_dir() / 'softwarefactory-kanban-error.log')
        return svc
    if action == 'sync':
        return kanban.sync_board(
            factory,
            kanban_file=params.get('kanban_file'),
            launch=not bool(params.get('no_launch', False)),
        )
    if action == 'restart':
        return kanban_launchd.restart(store, kill=bool(params.get('kill', False)))
    if action == 'stop':
        return kanban_launchd.stop(
            store,
            kill_processes=bool(params.get('kill_processes', True)),
            reason=str(params.get('reason') or ''),
        )
    if action in ('start', 'launch'):
        return kanban_launchd.start(
            store,
            kanban_file=params.get('kanban_file'),
            max_parallel=params.get('max_parallel'),
            trigger_status=params.get('trigger_status'),
            kickstart=bool(params.get('kickstart', True)),
        )
    if action == 'install':
        return kanban_launchd.install(
            store,
            kanban_file=params.get('kanban_file'),
            max_parallel=params.get('max_parallel'),
            trigger_status=params.get('trigger_status'),
        )
    if action == 'uninstall':
        return kanban_launchd.uninstall(store, keep_sync=bool(params.get('keep_sync', False)))
    raise FactoryError(f'action service inconnue : {action}')


def _handle_job(factory, action, params):
    store = factory.store
    if action == 'list':
        return {
            'jobs': _job_summaries(
                store,
                project=(params.get('project') or '').strip() or None,
                limit=int(params.get('limit', 60)),
            )
        }
    if action == 'detail':
        job_id = str(params.get('job_id') or '').strip()
        if not job_id:
            raise FactoryError('job_id requis.')
        detail = factory.status(job_id)
        detail['is_live'] = bool(detail.get('state') == 'running' and controller_present(store.home, job_id))
        detail['paused'] = bool(pause.is_job_paused(store, job_id))
        detail['unblock_runs'] = unblocker.list_runs(store, job_id=job_id, limit=20)
        return detail
    if action == 'submit':
        project = str(params.get('project') or '').strip()
        request = str(params.get('request') or '').strip()
        if not project or not request:
            raise FactoryError('project et request sont requis.')
        source = str(params.get('source') or f'mimpli-sf:{uuid.uuid4().hex}')
        case_key = params.get('case_key')
        job_id = factory.submit(project, request, source=source, case_key=case_key)
        launched = False
        if bool(params.get('run', True)) and not pause.is_paused(store, project, job_id=job_id):
            desk_tasks.launch(store, 'run', job_id)
            launched = True
        return {'id': job_id, 'launched': launched, 'state': store.job(job_id)['state']}
    if action == 'run':
        job_id = str(params.get('job_id') or '').strip()
        if not job_id:
            raise FactoryError('job_id requis.')
        if bool(params.get('resume', False)):
            factory.resume(job_id)
        if bool(params.get('async', True)):
            desk_tasks.launch(store, 'run', job_id)
            return {'id': job_id, 'launched': True}
        return factory.run(job_id)
    if action == 'resume':
        job_id = str(params.get('job_id') or '').strip()
        if not job_id:
            raise FactoryError('job_id requis.')
        feedback = str(params.get('feedback') or '')
        factory.resume(job_id, feedback)
        launched = False
        if bool(params.get('run', True)):
            desk_tasks.launch(store, 'run', job_id)
            launched = True
        return {'id': job_id, 'launched': launched, 'state': store.job(job_id)['state']}
    if action == 'revise':
        job_id = str(params.get('job_id') or '').strip()
        feedback = str(params.get('feedback') or '').strip()
        if not job_id or not feedback:
            raise FactoryError('job_id et feedback sont requis.')
        factory.revise(job_id, feedback)
        launched = False
        if bool(params.get('run', True)):
            desk_tasks.launch(store, 'run', job_id)
            launched = True
        return {'id': job_id, 'launched': launched, 'state': store.job(job_id)['state']}
    if action == 'answer':
        job_id = str(params.get('job_id') or '').strip()
        text = str(params.get('text') or '').strip()
        if not job_id or not text:
            raise FactoryError('job_id et text sont requis.')
        factory.answer(job_id, text)
        launched = False
        if bool(params.get('run', True)):
            desk_tasks.launch(store, 'run', job_id)
            launched = True
        return {'id': job_id, 'launched': launched, 'state': store.job(job_id)['state']}
    raise FactoryError(f'action job inconnue : {action}')


def _handle_policy(factory, target, params):
    store = factory.store
    if target == 'roles.set':
        role = params.get('role')
        if role == 'all':
            role = None
        provider = params.get('provider')
        effort = params.get('effort')
        if bool(params.get('default_model', False)):
            model = None
        elif 'model' in params:
            raw_model = params.get('model')
            model = None if raw_model in (None, '') else str(raw_model)
        else:
            model = providers._UNSET
        if role is None:
            provider = provider or providers.current(store)
            providers.select(store, provider, effort, model, role=None)
        else:
            provider = provider or providers.role_config(store, role)['provider']
            providers.select(store, provider, effort, model, role=role)
        return {'roles': providers.role_preferences(store)}
    if target == 'allocation.set':
        res = allocation.configure(
            store,
            tasks=params.get('tasks'),
            tasks_per_project=params.get('tasks_per_project'),
            workers=params.get('workers'),
            unblockers=params.get('unblockers'),
            factory=factory,
            dispatch=bool(params.get('dispatch', True)),
        )
        return {**res, **allocation.live_usage(store)}
    if target == 'ideas.set':
        project = str(params.get('project') or '').strip()
        if not project:
            raise FactoryError('project requis.')
        return ideas.policy(
            store,
            project,
            enabled=params.get('enabled'),
            max_ideas=params.get('max_ideas'),
            guidance=params.get('guidance'),
        )
    if target == 'unblock.set':
        return unblocker.policy(
            store,
            enabled=params.get('enabled'),
            auto_fix_sf=params.get('auto_fix_sf'),
            max_attempts_per_job=params.get('max_attempts_per_job'),
            cooldown_seconds=params.get('cooldown_seconds'),
            sf_repo=params.get('sf_repo'),
            max_parallel=params.get('max_parallel'),
        )
    if target == 'qa.set':
        project = str(params.get('project') or '').strip()
        if not project:
            raise FactoryError('project requis.')
        return qa.policy(
            store,
            project,
            enable_bug_hunt=params.get('bug_hunt'),
            enable_web_health=params.get('web_health'),
        )
    if target == 'qa_auto.set':
        return qa.auto_policy(
            store,
            enabled=params.get('enabled'),
            min_merges=params.get('min_merges'),
            cooldown_seconds=params.get('cooldown_seconds'),
            static_only=params.get('static_only'),
            explore=params.get('explore'),
            create_kanban=params.get('create_kanban'),
            max_parallel=params.get('max_parallel'),
            projects=params.get('projects'),
        )
    if target == 'issues.set':
        project = str(params.get('project') or '').strip()
        if not project:
            raise FactoryError('project requis.')
        return issues.set_policy(
            store,
            project,
            enabled=params.get('enabled'),
            label=params.get('label'),
            comment_on_pr=params.get('comment_on_pr'),
            poll_interval_seconds=params.get('poll_interval_seconds'),
            target_status=params.get('target_status'),
            max_per_sync=params.get('max_per_sync'),
        )
    if target == 'auto_merge.set':
        enabled = bool(params.get('enabled', False))
        scope_all = bool(params.get('all', False))
        project = (params.get('project') or '').strip() or None
        dispatch = bool(params.get('dispatch', True))
        if scope_all:
            if enabled:
                auto_merge.enable_all(factory, dispatch=dispatch)
            else:
                auto_merge.disable_all(factory, clear_projects=bool(params.get('clear_projects', False)))
        else:
            if not project:
                raise FactoryError('project ou all=true requis.')
            if enabled:
                auto_merge.enable_project(factory, project, dispatch=dispatch)
            else:
                auto_merge.disable_project(factory, project)
        return auto_merge.status(store)
    if target == 'full_auto.set':
        project = str(params.get('project') or '').strip()
        if not project:
            raise FactoryError('project requis.')
        enabled = bool(params.get('enabled', False))
        dispatch = bool(params.get('dispatch', True))
        branch_param = (params.get('branch') or '').strip() or None
        branch_result = None
        if branch_param:
            branch_result = branches.set_project_branch(store, project, branch_param)
        if enabled:
            res = full_auto.enable_project(factory, project, dispatch=dispatch)
        else:
            res = full_auto.disable_project(
                factory,
                project,
                restore_policies=bool(params.get('restore_policies', True)),
            )
        if branch_result is not None:
            res['branch'] = branch_result
        res['auto_merge'] = auto_merge.status(store)
        return res
    if target == 'branch.set':
        project = str(params.get('project') or '').strip()
        branch = str(params.get('branch') or '').strip()
        if not project or not branch:
            raise FactoryError('project et branch sont requis.')
        res = branches.set_project_branch(store, project, branch)
        profile = store.profile(res['project'])
        res['available_branches'] = branches.list_candidate_branches(
            profile.get('repo'),
            current=res['branch'],
            include_remote=False,
        )['branches']
        return res
    if target == 'branch.list':
        project = str(params.get('project') or '').strip()
        if not project:
            raise FactoryError('project requis.')
        name = branches._resolve_project_name(store, project)
        profile = store.profile(name)
        info = branches.list_candidate_branches(
            profile.get('repo'),
            current=profile.get('branch') or branches.DEV,
            include_remote=bool(params.get('include_remote', True)),
        )
        return {'project': name, **info}
    if target == 'pause.set':
        paused = bool(params.get('paused', False))
        scope_all = bool(params.get('all', False))
        project = (params.get('project') or '').strip() or None
        job_id = (params.get('job_id') or '').strip() or None
        reason = str(params.get('reason') or '')
        stop = bool(params.get('stop', True))
        if job_id:
            if paused:
                pause.pause_job(factory, job_id, reason=reason, stop=stop)
            else:
                pause.unpause_job(factory, job_id)
        elif scope_all:
            if paused:
                pause.pause_all(factory, reason=reason, stop=stop)
            else:
                pause.unpause_all(factory, clear_projects=bool(params.get('clear_projects', True)))
        else:
            if not project:
                raise FactoryError('project, job_id ou all=true requis.')
            if paused:
                pause.pause_project(factory, project, reason=reason, stop=stop)
            else:
                pause.unpause_project(factory, project)
        return pause.status(store)
    raise FactoryError(f'action policy inconnue : {target}')


def _handle_qa(factory, action, params):
    store = factory.store
    if action == 'list':
        project = (params.get('project') or '').strip() or None
        return {'runs': qa.list_runs(store, project=project)}
    if action == 'show':
        run_id = str(params.get('run_id') or '').strip()
        if not run_id:
            raise FactoryError('run_id requis.')
        return qa.show_run(store, run_id)
    if action == 'run':
        project = str(params.get('project') or '').strip()
        if not project:
            raise FactoryError('project requis.')
        store.profile(project)
        opts = {
            'rev': params.get('rev'),
            'static_only': bool(params.get('static_only', False)),
            'explore': bool(params.get('explore', True)),
            'create_jobs': bool(params.get('create_jobs', False)),
            'create_kanban': bool(params.get('create_kanban', False)),
            'create_issues': bool(params.get('create_issues', False)),
        }
        if bool(params.get('async', True)):
            desk_tasks.launch(store, 'qa', project, json.dumps(opts, ensure_ascii=False))
            return {'project': project, 'launched': True, 'options': opts}
        return qa.run_audit(factory, project, **opts)
    raise FactoryError(f'action qa inconnue : {action}')


def _handle_bugs(factory, action, params):
    store = factory.store
    if action == 'list':
        project = (params.get('project') or '').strip() or None
        status = str(params.get('status') or 'all')
        return {'bugs': bugs.list_bugs(store, project=project, status=status)}
    if action == 'report':
        project = str(params.get('project') or '').strip()
        title = str(params.get('title') or '').strip()
        if not project or not title:
            raise FactoryError('project et title sont requis.')
        repro_raw = str(params.get('repro') or '').strip()
        repro_cmd = shlex.split(repro_raw) if repro_raw else None
        result = bugs.report_bug(
            factory,
            project,
            title,
            observed=str(params.get('observed') or ''),
            expected=str(params.get('expected') or ''),
            severity=str(params.get('severity') or 'high'),
            category=str(params.get('category') or 'logic'),
            file=str(params.get('file') or ''),
            reproduction=str(params.get('reproduction') or ''),
            repro_command=repro_cmd,
            escaped=not bool(params.get('caught', False)),
            guardrail=str(params.get('guardrail') or ''),
            verify_repro_on_base=bool(params.get('verify_repro', False)),
            submit_job=bool(params.get('submit_job', True)),
            run_job=False,
        )
        if bool(params.get('run', True)) and result.get('job_id'):
            if not pause.is_paused(store, project, job_id=result['job_id']):
                desk_tasks.launch(store, 'run', result['job_id'])
                result['launched'] = True
        return result
    if action == 'resolve':
        bug_id = str(params.get('bug_id') or '').strip()
        if not bug_id:
            raise FactoryError('bug_id requis.')
        return bugs.resolve_bug(
            store,
            bug_id,
            status=str(params.get('status') or 'fixed'),
            guardrail=params.get('guardrail'),
        )
    raise FactoryError(f'action bugs inconnue : {action}')


def _handle_unblock(factory, action, params):
    store = factory.store
    if action == 'list':
        job_id = (params.get('job_id') or '').strip() or None
        limit = int(params.get('limit', 50))
        return {'runs': unblocker.list_runs(store, job_id=job_id, limit=limit)}
    if action == 'show':
        run_id = str(params.get('run_id') or '').strip()
        if not run_id:
            raise FactoryError('run_id requis.')
        return unblocker.get_run(store, run_id)
    if action == 'run':
        job_id = (params.get('job_id') or '').strip() or None
        opts = {
            'force': bool(params.get('force', False)),
            'no_auto_fix_sf': bool(params.get('no_auto_fix_sf', False)),
        }
        if bool(params.get('async', True)):
            desk_tasks.launch(store, 'unblock', job_id or '', json.dumps(opts, ensure_ascii=False))
            return {'job_id': job_id, 'launched': True}
        return unblocker.run(
            factory,
            job_id=job_id,
            force=opts['force'],
            auto_fix_sf=False if opts['no_auto_fix_sf'] else None,
        )
    raise FactoryError(f'action unblock inconnue : {action}')


def _handle_ideas(factory, action, params):
    store = factory.store
    if action == 'run':
        project = str(params.get('project') or '').strip()
        if not project:
            raise FactoryError('project requis.')
        if bool(params.get('async', False)):
            store.profile(project)
            desk_tasks.launch(store, 'ideas', project)
            return {'project': project, 'launched': True}
        return ideas.generate(
            factory,
            project,
            count=params.get('count'),
            force=bool(params.get('force', False)),
        )
    if action == 'list':
        project = (params.get('project') or '').strip() or None
        return {'runs': ideas.list_runs(store, project=project)}
    raise FactoryError(f'action ideas inconnue : {action}')


def _handle_issues(factory, action, params):
    store = factory.store
    if action == 'list':
        project = (params.get('project') or '').strip() or None
        limit = int(params.get('limit', 50))
        return {'issues': issues.list_issues(store, project=project, limit=limit)}
    if action == 'sync':
        project = (params.get('project') or '').strip() or None
        return issues.sync_now(
            factory,
            project=project,
            force=bool(params.get('force', True)),
            launch=not bool(params.get('no_launch', False)),
        )
    raise FactoryError(f'action issues inconnue : {action}')


def _handle_memory(factory, params):
    project = str(params.get('project') or '').strip()
    if not project:
        raise FactoryError('project requis.')
    return {'project': project, 'journeys': factory.memory(project)}


def _handle_design(factory, params):
    project = str(params.get('project') or '').strip()
    if not project:
        raise FactoryError('project requis.')
    store = factory.store
    profile = providers.profile_for(store, store.profile(project))
    policy = design_policy.settings(store, project, profile)
    if policy:
        for view in policy.get('views', []):
            view['decisions'] = design_gate.decisions_for(store, dict(project=project, profile=profile), view)
    return {'project': project, 'configured': bool(policy), 'policy': policy or {}}


def _handle_merge_queue(factory, action, params):
    store = factory.store
    if action == 'list':
        return {'entries': _merge_queue_all(store, limit=int(params.get('limit', 40)))}
    if action == 'cancel':
        slug = str(params.get('slug') or '').strip()
        numbers = params.get('numbers') or []
        if not slug or not isinstance(numbers, list) or not numbers:
            raise FactoryError('slug et numbers sont requis.')
        cancelled = merge_queue.cancel_prs(store, slug, numbers)
        return {'slug': slug, 'cancelled': cancelled}
    raise FactoryError(f'action merge_queue inconnue : {action}')


def _handle_models(params):
    provider = str(params.get('provider') or 'all').strip()
    targets = list(providers.ADAPTERS) if provider == 'all' else [provider]
    for name in targets:
        if name not in providers.ADAPTERS:
            raise FactoryError(f'moteur inconnu : {name}')
    return {
        'models': {
            name: [{'id': model_id, 'label': label} for model_id, label in providers.available_models(name)]
            for name in targets
        }
    }


def invoke(factory, method, params=None):
    data = params if isinstance(params, dict) else {}
    if method == 'overview':
        return overview(factory, data)
    if method == 'metrics.summary':
        return bugs.metrics(factory.store, project=(data.get('project') or '').strip() or None)
    if method == 'models.list':
        return _handle_models(data)
    if method == 'memory.list':
        return _handle_memory(factory, data)
    if method == 'design.show':
        return _handle_design(factory, data)
    if method.startswith('service.'):
        return _handle_service(factory, method.split('.', 1)[1], data)
    if method.startswith('job.'):
        return _handle_job(factory, method.split('.', 1)[1], data)
    if method.startswith('policy.'):
        return _handle_policy(factory, method.split('.', 1)[1], data)
    if method.startswith('qa.'):
        return _handle_qa(factory, method.split('.', 1)[1], data)
    if method.startswith('bugs.'):
        return _handle_bugs(factory, method.split('.', 1)[1], data)
    if method.startswith('unblock.'):
        return _handle_unblock(factory, method.split('.', 1)[1], data)
    if method.startswith('ideas.'):
        return _handle_ideas(factory, method.split('.', 1)[1], data)
    if method.startswith('issues.'):
        return _handle_issues(factory, method.split('.', 1)[1], data)
    if method.startswith('merge_queue.'):
        return _handle_merge_queue(factory, method.split('.', 1)[1], data)
    raise FactoryError(f'méthode RPC inconnue : {method}')


def commands(parent):
    cmd = parent.add_parser('rpc', help='interface JSON structurée pour Mimpli et automatisations')
    cmd.add_argument('method', help='méthode RPC (ex: overview, job.detail, qa.run, bugs.report, policy.unblock.set)')
    cmd.add_argument('--params', help='objet JSON de paramètres')
    cmd.add_argument('--stdin', action='store_true', help='lire les paramètres JSON sur stdin')


def dispatch(factory, args):
    params = _read_params(args)
    payload = invoke(factory, args.method, params)
    return {
        'ok': True,
        'schema_version': SCHEMA_VERSION,
        'method': args.method,
        'data': payload,
    }
