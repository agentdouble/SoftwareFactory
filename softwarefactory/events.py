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
        return f'Agent terminé · {json.loads(detail)[0]}'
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
    return None
