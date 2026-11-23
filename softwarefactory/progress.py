import os
import sys
import threading
import time

from .events import event_message
from .terminal import follow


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
    stopped = threading.Event()
    if os.environ.get('TERM') == 'dumb':
        history = factory.store.events(job)
        cursor = history[-1]['seq'] if history else 0
        reporter = threading.Thread(target=report_progress, args=(factory.store, job, cursor, stopped, sys.stderr))
    else:
        reporter = threading.Thread(target=follow, args=(factory.store, job),
                                    kwargs={'stopped': stopped, 'stream': sys.stderr})
    reporter.start()
    try:
        return factory.run(job)
    finally:
        stopped.set()
        reporter.join()
