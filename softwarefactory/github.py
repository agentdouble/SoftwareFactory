import json
import os
import re
import subprocess

from .process import git
from .pr_previews import automatic as publish_preview
from .storage import FactoryError


def github_slug(url):
    match = re.fullmatch(r'(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([\w.-]+/[\w.-]+)', url)
    return match[1].removesuffix('.git') if match else None


def origin(repo):
    if 'origin' not in git(repo, 'remote').splitlines():
        return '', None
    url = git(repo, 'remote', 'get-url', '--push', 'origin')
    return url, github_slug(url)


def github_repo(repo):
    _, slug = origin(repo)
    if not slug:
        raise FactoryError('origin doit cibler un dépôt github.com identifiable')
    return slug


def gh(repo, *args, body=None):
    env = dict(os.environ, GH_PROMPT_DISABLED='1')
    proc = subprocess.run(['gh', 'pr', *args], cwd=repo, env=env, input=body, text=True,
                          capture_output=True, timeout=120)
    if proc.returncode:
        raise FactoryError(proc.stderr.strip() or 'échec de GitHub CLI')
    return proc.stdout.strip()


def deliver(factory, job):
    with factory.store.claim(job):
        data = factory.store.job(job)
        if data['state'] not in ('approved', 'pr_opened', 'merged'):
            raise FactoryError('approuver le candidat par SHA avant la publication')
        repo, target = data['profile']['repo'], data['profile']['branch']
        slug = github_repo(repo)
        branch = 'factory/' + job
        sha = data['candidate']
        found = json.loads(gh(repo, 'list', '--repo', slug, '--head', branch, '--base', target,
                              '--state', 'all', '--json', 'state,url,headRefOid,isCrossRepository'))
        for pr in found:
            if pr['isCrossRepository']:
                continue
            if pr['headRefOid'] != sha:
                raise FactoryError('la PR existante référence un autre candidat')
            if pr['state'] == 'CLOSED':
                raise FactoryError('la PR de cette demande a été fermée')
            state = 'merged' if pr['state'] == 'MERGED' else 'pr_opened'
            if state != data['state']:
                factory.store.record(job, state, pr['url'], state=state)
            publish_preview(factory.store, data, factory.store.directory(job) / 'objects.git',
                            origin, slug, pr['url'], data['base'], sha)
            return pr['url']
        if data['state'] != 'approved':
            raise FactoryError('PR enregistrée introuvable sur origin')
        if git(repo, 'rev-parse', 'refs/heads/' + branch) != sha:
            raise FactoryError('la branche approuvée a changé')
        if not data['profile'].get('production_branch') and git(repo, 'rev-parse', 'refs/heads/' + target) != data['base']:
            raise FactoryError('la base locale a avancé')
        push_url = git(repo, 'remote', 'get-url', '--push', 'origin')
        upstream = git(repo, 'ls-remote', '--heads', push_url, 'refs/heads/' + target).split()
        if not upstream or upstream[0] != data['base']:
            raise FactoryError('la base distante a changé')
        remote = git(repo, 'ls-remote', '--heads', push_url, 'refs/heads/' + branch).split()
        if remote and remote[0] != sha:
            raise FactoryError('la branche distante contient un autre candidat')
        if not remote:
            git(repo, 'push', 'origin', sha + ':refs/heads/' + branch)
        body = f'Candidat vérifié par SoftwareFactory.\n\nDemande `{job}`\n\nCommit `{sha}`\n'
        from . import issues

        closing_ref = issues.closing_reference_for_job(factory.store, job, slug=slug)
        if closing_ref:
            body += f'\n{closing_ref}\n'
        url = gh(repo, 'create', '--repo', slug, '--draft', '--head', branch, '--base', target,
                 '--title', 'SoftwareFactory · ' + data['request'].splitlines()[0][:120],
                 '--body-file', '-', body=body)
        factory.store.record(job, 'pr_opened', url, state='pr_opened')
        issues.notify_pr_opened(factory.store, job, url)
        publish_preview(factory.store, data, factory.store.directory(job) / 'objects.git',
                        origin, slug, url, data['base'], sha)
        return url
