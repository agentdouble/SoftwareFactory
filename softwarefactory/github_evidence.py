import json
import subprocess

from .storage import FactoryError


def api(repo, path, payload=None, *, pages=False, method=None):
    args = ['gh', 'api', path]
    if method:
        args.extend(['--method', method])
    if pages:
        args.extend(['--paginate', '--slurp'])
    if payload is not None:
        args.extend(['--input', '-'])
    process = subprocess.run(args, cwd=repo, text=True, input=json.dumps(payload) if payload is not None else None,
                             capture_output=True, timeout=120)
    if process.returncode:
        raise FactoryError(process.stderr.strip() or 'publication GitHub impossible')
    return json.loads(process.stdout)


def commit_status(repo, slug, sha, state, report=None):
    payload = dict(state=state, context='SoftwareFactory/proofs', description='Tests sur le commit de fusion')
    if report:
        payload['target_url'] = report
    api(repo, f'repos/{slug}/statuses/{sha}', payload)


def publish_report(repo, slug, job, revision, state, rows, check_state):
    sha = revision['merge']
    summary = [f"SoftwareFactory · {state}", f"Intégration `{sha}`", f"Base `{revision['base']}`",
               f"Tête `{revision['head']}`", f"Demande `{job}`"]
    for row in rows:
        summary.append(f"- {row['criterion']} · `{row['id']}` · {row['state']}")
    summary.append(f"Contrôles d’intégration · {check_state}.")
    summary.append(f"Commandes, observations et journaux disponibles avec `sfactory status {job}`.")
    body = '\n\n'.join(summary)
    path = f"repos/{slug}/issues/{revision['number']}/comments"
    author = api(repo, 'user')['login']
    for page in api(repo, path, pages=True):
        for comment in page:
            if comment['user']['login'] == author and comment['body'] == body:
                return comment['html_url']
    return api(repo, path, {'body': body})['html_url']
