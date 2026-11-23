import sys
import threading

from .terminal import follow


def run_with_progress(factory, job):
    if not sys.stderr.isatty():
        return factory.run(job)
    stopped = threading.Event()
    reporter = threading.Thread(target=follow, args=(factory.store, job),
                                kwargs={'stopped': stopped, 'stream': sys.stderr})
    reporter.start()
    try:
        return factory.run(job)
    finally:
        stopped.set()
        reporter.join()
