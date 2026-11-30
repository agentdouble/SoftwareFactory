import os
import signal
import subprocess
import time

from .storage import FactoryError


def git(cwd, *args, env=None, input_text=None):
    proc = subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', '-C', str(cwd), *map(str, args)],
                          capture_output=True, timeout=120, env=env, input=input_text.encode() if input_text is not None else None)
    if proc.returncode:
        raise FactoryError(proc.stderr.decode(errors='replace').strip() or f'git {args[0]}: échec')
    return proc.stdout.decode(errors='surrogateescape').rstrip('\n')


def _log_tail(logfile, limit=1200):
    try:
        with logfile.open('rb') as log:
            log.seek(max(0, logfile.stat().st_size - limit))
            return log.read().decode(errors='replace').strip()
    except OSError:
        return ''


def _kill_process_group(pid):
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def execute(command, cwd, logfile, deadline, lock_fd, prompt=None, env=None, *, on_spawn=None):
    timeout = deadline - time.monotonic() if deadline is not None else None
    if timeout is not None and timeout <= 0:
        raise FactoryError('temps maximal atteint')
    with logfile.open('wb') as log:
        process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE, stdout=log,
                                   stderr=subprocess.STDOUT, start_new_session=True,
                                   pass_fds=(lock_fd,), env=env)
        try:
            if on_spawn:
                on_spawn(process.pid)
            process.communicate(prompt.encode() if prompt else None, timeout=timeout)
        except BaseException as exc:
            _kill_process_group(process.pid)
            process.wait()
            if isinstance(exc, subprocess.TimeoutExpired):
                log.flush()
                tail = _log_tail(logfile, limit=600)
                detail = f'temps maximal atteint ({logfile.name}): {tail}' if tail else f'temps maximal atteint ({logfile.name})'
                raise FactoryError(detail) from exc
            raise
        finally:
            _kill_process_group(process.pid)
    if process.returncode:
        tail = _log_tail(logfile, limit=1200)
        raise FactoryError(f'{command[0]} a quitté avec le code {process.returncode}: {tail}')
