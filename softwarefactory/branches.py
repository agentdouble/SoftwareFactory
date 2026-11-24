from .process import git
from .storage import FactoryError


DEV = 'dev'
PROD = 'prod'


def local_heads(repo):
    refs = git(repo, 'for-each-ref', '--format=%(refname:strip=2) %(objectname)', 'refs/heads')
    return dict(line.split() for line in refs.splitlines())


def remote_heads(repo, url):
    refs = git(repo, 'ls-remote', url, 'HEAD', *(f'refs/heads/{b}' for b in (DEV, PROD, 'main', 'master')))
    return {ref.removeprefix('refs/heads/'): sha for sha, ref in (line.split() for line in refs.splitlines())}


def development_base(repo):
    local = local_heads(repo)
    url = git(repo, 'remote', 'get-url', '--push', 'origin') if 'origin' in git(repo, 'remote').splitlines() else ''
    remote = remote_heads(repo, url) if url else {}
    baseline = (remote.get('HEAD') or remote.get('main') or remote.get('master') or
                local.get('main') or local.get('master') or git(repo, 'rev-parse', '--verify', 'HEAD^{commit}'))
    production = remote.get(PROD) or local.get(PROD) or baseline
    development = remote.get(DEV) or local.get(DEV) or production
    tips = {PROD: production, DEV: development}
    if url:
        missing = (set(tips.values()) & set(remote.values())) - set(local.values())
        if missing:
            git(repo, 'fetch', '--no-tags', '--no-write-fetch-head', url, *sorted(missing))
        new = [branch for branch in tips if branch not in remote]
        if new:
            try:
                git(repo, 'push', '--atomic', *(f'--force-with-lease=refs/heads/{b}:' for b in new), url,
                    *(f'{tips[b]}:refs/heads/{b}' for b in new))
            except FactoryError:
                current = remote_heads(repo, url)
                if any(current.get(b) != tips[b] for b in new):
                    raise
    for branch, sha in tips.items():
        if branch not in local:
            try:
                git(repo, 'branch', '--no-track', branch, sha)
            except FactoryError:
                if branch not in local_heads(repo):
                    raise
    return development


def current_target(profile):
    if profile.get('production_branch') and 'origin' in git(profile['repo'], 'remote').splitlines():
        repo = profile['repo']
        url = git(repo, 'remote', 'get-url', '--push', 'origin')
        return remote_heads(repo, url).get(DEV)
    return git(profile['repo'], 'rev-parse', 'refs/heads/' + profile['branch'])
