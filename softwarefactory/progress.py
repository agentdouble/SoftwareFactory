import json
import shlex
import sys
import threading
import time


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


def report_progress(store, job, cursor, stopped, stream, interval=0.5, heartbeat=10):
    started = last_output = time.monotonic()
    while True:
        finished = stopped.wait(interval)
        now = time.monotonic()
        elapsed = int(now - started)
        for event in store.events(job, after=cursor):
            cursor = event['seq']
            message = event_message(event)
            if message:
                print(f'[{elapsed} s] {message}', file=stream, flush=True)
                last_output = now
        if finished:
            return
        if now - last_output >= heartbeat:
            print(f'[{elapsed} s] Traitement en cours…', file=stream, flush=True)
            last_output = now


def run_with_progress(factory, job):
    if not sys.stderr.isatty():
        return factory.run(job)
    history = factory.store.events(job)
    cursor = history[-1]['seq'] if history else 0
    stopped = threading.Event()
    reporter = threading.Thread(target=report_progress, args=(factory.store, job, cursor, stopped, sys.stderr))
    reporter.start()
    try:
        return factory.run(job)
    finally:
        stopped.set()
        reporter.join()
