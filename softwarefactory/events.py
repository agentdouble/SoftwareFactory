import json
import shlex


def event_message(event):
    kind, detail = event['kind'], event['detail']
    if kind == 'running':
        return f'Tentative {detail}'
    if kind == 'coordinator_started':
        return 'Le coordinateur analyse la demande et le dépôt.'
    if kind == 'planned':
        return f'Plan prêt · {detail}'
    if kind == 'worker_started':
        return f'Agent au travail · {detail}'
    if kind == 'worker_finished':
        task, _, files = json.loads(detail)
        return f'Agent terminé · {task}' + ('' if files else ' · aucun changement')
    if kind == 'integrated':
        return f'Candidat assemblé · {detail[:12]}'
    if kind == 'check_started':
        return f'Test en cours · {shlex.join(json.loads(detail)[1])}'
    if kind == 'check_passed':
        return f'Test {json.loads(detail)[1]} réussi.'
    if kind == 'review_started':
        return 'Le vérificateur relit le candidat et les résultats des tests.'
    if kind == 'retry':
        return f'Échec de la tentative · {detail}'
    if kind == 'proof':
        row = json.loads(detail)
        return f"Preuve · {row['id']} · {row['stage']} · {row['state']} · {row['sha'][:12]}"
    if kind == 'repair':
        payload = json.loads(detail)
        if payload.get('replan'):
            return 'Correction · replanification'
        return 'Correction · ' + ', '.join(payload['tasks'])
    if kind == 'pr_verification':
        result = json.loads(detail)
        return f"Vérification PR · {result['state']} · {result.get('report') or result['url']}"
    if kind == 'task_pr':
        pr = json.loads(detail)
        return f"PR · {pr['task']} · {pr['url'] if pr['state'] == 'opened' else pr['error']}"
    if kind == 'job_pr':
        pr = json.loads(detail)
        return f"PR · {pr['url'] if pr['state'] == 'opened' else pr['error']}"
    if kind == 'web_health':
        row = json.loads(detail)
        count = len(row.get('errors', []))
        suffix = f' · {count} erreur(s)' if count else ''
        return f"Santé web · {row['state']}{suffix}"
    if kind == 'bug_hunt':
        row = json.loads(detail)
        count = len(row.get('blocking', []))
        suffix = f' · {count} bug(s) bloquant(s)' if count else ''
        return f"Chasse aux bugs · {row['state']}{suffix}"
    if kind == 'review_findings':
        row = json.loads(detail)
        return f"Revue · {len(row.get('findings', []))} bug(s) signalé(s)"
    return None
