import re
from pathlib import Path

from .process import git
from .storage import FactoryError


DEV = 'dev'
PROD = 'prod'
DEFAULT_SF_BRANCH = 'sf'

FORBIDDEN_TARGET_BRANCHES = frozenset({'prod', 'main', 'master', 'head'})
FORBIDDEN_TARGET_PREFIXES = (
    'factory/',
    'sf-task/',
    'sf-unblock/',
    'gitops-',
    'sfactory-previews/',
)
_BAD_BRANCH_CHARS = re.compile(r'[\x00-\x1f\x7f ~^:?*\[\\]')


def normalize_target_branch(branch, *, default=DEV):
    if branch is None:
        if default is None:
            raise FactoryError('Nom de branche cible requis.')
        return default
    name = str(branch).strip()
    if not name:
        raise FactoryError('Nom de branche cible requis.')
    if name.startswith('refs/'):
        raise FactoryError(f'Nom de branche invalide : {name}')
    if (
        name == '@'
        or name.startswith(('/', '.', '-'))
        or name.endswith(('/', '.'))
        or '//' in name
        or '..' in name
        or '@{' in name
        or _BAD_BRANCH_CHARS.search(name)
    ):
        raise FactoryError(f'Nom de branche Git invalide : {name}')
    segments = name.split('/')
    for seg in segments:
        if not seg or seg.startswith('.') or seg.endswith('.lock'):
            raise FactoryError(f'Nom de branche Git invalide : {name}')
    lower = name.casefold()
    if lower in FORBIDDEN_TARGET_BRANCHES:
        raise FactoryError('La branche cible de SoftwareFactory ne peut pas être prod, main ou master.')
    if any(lower.startswith(prefix) for prefix in FORBIDDEN_TARGET_PREFIXES):
        raise FactoryError(f'Nom de branche réservé par SoftwareFactory : {name}')
    return name


def is_mergeable_base_branch(branch):
    if not isinstance(branch, str) or not branch.strip():
        return False
    try:
        normalize_target_branch(branch, default=None)
        return True
    except FactoryError:
        return False


def local_heads(repo):
    refs = git(repo, 'for-each-ref', '--format=%(refname:strip=2) %(objectname)', 'refs/heads')
    return dict(line.split() for line in refs.splitlines() if line.strip())


def remote_heads(repo, url, extra=()):
    branches = []
    seen = set()
    for b in (DEV, PROD, 'main', 'master', *extra):
        if b and b not in seen:
            seen.add(b)
            branches.append(b)
    refs = git(repo, 'ls-remote', url, 'HEAD', *(f'refs/heads/{b}' for b in branches))
    return {
        ref.removeprefix('refs/heads/'): sha
        for sha, ref in (line.split() for line in refs.splitlines() if line.strip())
    }


def development_base(repo, branch=DEV):
    target = normalize_target_branch(branch)
    local = local_heads(repo)
    url = git(repo, 'remote', 'get-url', '--push', 'origin') if 'origin' in git(repo, 'remote').splitlines() else ''
    extra = (target,) if target != DEV else ()
    remote = remote_heads(repo, url, extra=extra) if url else {}
    baseline = (
        remote.get('HEAD')
        or remote.get('main')
        or remote.get('master')
        or local.get('main')
        or local.get('master')
        or git(repo, 'rev-parse', '--verify', 'HEAD^{commit}')
    )
    production = remote.get(PROD) or local.get(PROD) or baseline
    development = remote.get(DEV) or local.get(DEV) or production
    tips = {PROD: production, DEV: development}
    if target != DEV:
        target_sha = remote.get(target) or local.get(target) or development
        tips[target] = target_sha
    else:
        target_sha = development
    if url:
        missing = (set(tips.values()) & set(remote.values())) - set(local.values())
        if missing:
            git(repo, 'fetch', '--no-tags', '--no-write-fetch-head', url, *sorted(missing))
        new = [b for b in tips if b not in remote]
        if new:
            try:
                git(
                    repo,
                    'push',
                    '--atomic',
                    *(f'--force-with-lease=refs/heads/{b}:' for b in new),
                    url,
                    *(f'{tips[b]}:refs/heads/{b}' for b in new),
                )
            except FactoryError:
                current = remote_heads(repo, url, extra=extra)
                if any(current.get(b) != tips[b] for b in new):
                    raise
    for b, sha in tips.items():
        if b not in local:
            try:
                git(repo, 'branch', '--no-track', b, sha)
            except FactoryError:
                if b not in local_heads(repo):
                    raise
    return target_sha


def current_target(profile):
    branch = normalize_target_branch(profile.get('branch'))
    if profile.get('production_branch') and 'origin' in git(profile['repo'], 'remote').splitlines():
        repo = profile['repo']
        url = git(repo, 'remote', 'get-url', '--push', 'origin')
        return remote_heads(repo, url, extra=(branch,)).get(branch)
    return git(profile['repo'], 'rev-parse', 'refs/heads/' + branch)


def list_candidate_branches(repo, *, current=DEV, include_remote=False):
    current_branch = normalize_target_branch(current)
    existing = set()
    repo_path = Path(repo) if repo else None
    if repo_path and repo_path.is_dir():
        try:
            for name in local_heads(repo_path):
                if is_mergeable_base_branch(name):
                    existing.add(name)
        except FactoryError:
            pass
        if include_remote:
            try:
                if 'origin' in git(repo_path, 'remote').splitlines():
                    url = git(repo_path, 'remote', 'get-url', '--push', 'origin')
                    out = git(repo_path, 'ls-remote', '--heads', url)
                    for line in out.splitlines():
                        parts = line.split()
                        if len(parts) == 2 and parts[1].startswith('refs/heads/'):
                            name = parts[1].removeprefix('refs/heads/')
                            if is_mergeable_base_branch(name):
                                existing.add(name)
            except FactoryError:
                pass
    ordered = []
    for preferred in (DEV, DEFAULT_SF_BRANCH, current_branch):
        if preferred in existing and preferred not in ordered:
            ordered.append(preferred)
    for name in sorted(existing, key=str.casefold):
        if name not in ordered:
            ordered.append(name)
    if DEV not in ordered:
        ordered.insert(0, DEV)
    if current_branch not in ordered:
        ordered.append(current_branch)
    return {
        'current': current_branch,
        'branches': ordered,
        'existing': sorted(existing, key=str.casefold),
        'suggested': DEFAULT_SF_BRANCH,
    }


def _resolve_project_name(store, target):
    raw = str(target or '').strip()
    if not raw:
        raise FactoryError('Nom de projet requis.')
    registered = [name for name, _ in store.list_projects()]
    if raw in registered:
        return raw
    needle = raw.casefold()
    for name in registered:
        if name.casefold() == needle:
            return name
    path = Path(raw).expanduser()
    if raw == '.' or path.is_dir():
        try:
            root = Path(git(path, 'rev-parse', '--show-toplevel')).resolve()
        except FactoryError:
            root = path.resolve()
        matched = store.projects_for_repo(root)
        if matched:
            return matched[0]
    raise FactoryError(f'Projet inconnu : {raw}')


def set_project_branch(store, project, branch):
    name = _resolve_project_name(store, project)
    profile = store.profile(name)
    target = normalize_target_branch(branch, default=None)
    previous = str(profile.get('branch') or DEV)
    repo = profile.get('repo')
    if not repo or not Path(repo).is_dir():
        raise FactoryError(f'Dépôt introuvable pour {name} : {repo}')
    local_before = local_heads(repo)
    url = git(repo, 'remote', 'get-url', '--push', 'origin') if 'origin' in git(repo, 'remote').splitlines() else ''
    remote_before = remote_heads(repo, url, extra=(target,)) if url else {}
    existed = (target in local_before) or (target in remote_before)
    sha = development_base(repo, target)
    profile['branch'] = target
    profile.setdefault('production_branch', PROD)
    store.register(name, profile, replace=True)
    return {
        'project': name,
        'branch': target,
        'previous_branch': previous,
        'sha': sha,
        'created': not existed,
    }
