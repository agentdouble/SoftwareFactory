import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import auto_merge, kanban, pause
from .storage import FactoryError

LABEL = 'com.agentdouble.softwarefactory-kanban'
SYSTEMD_UNIT_PREFIX = 'softwarefactory-kanban'
DEFAULT_PLIST_DIR = Path.home() / 'Library/LaunchAgents'
DEFAULT_SYSTEMD_DIR = Path.home() / '.config/systemd/user'
DEFAULT_LOG_DIR = Path.home() / 'Library/Logs'
DEFAULT_LINUX_LOG_DIR = Path.home() / '.local/state/softwarefactory/logs'
ESSENTIAL_PATH_DIRS = (
    str(Path.home() / '.local/bin'),
    str(Path.home() / '.gemini/antigravity-cli/bin'),
    str(Path.home() / '.cargo/bin'),
    '/opt/homebrew/bin',
    '/opt/homebrew/sbin',
    '/usr/local/bin',
    '/usr/bin',
    '/bin',
    '/usr/sbin',
    '/sbin',
)
_SYSTEMD_ENV_RE = re.compile(r'^Environment=(.+)$')


def _is_linux():
    return sys.platform.startswith('linux')


def default_log_dir():
    return DEFAULT_LINUX_LOG_DIR if _is_linux() else DEFAULT_LOG_DIR


def plist_path(plist_dir=None):
    return (Path(plist_dir) if plist_dir is not None else DEFAULT_PLIST_DIR) / f'{LABEL}.plist'


def systemd_unit_paths(unit_dir=None):
    base = Path(unit_dir) if unit_dir is not None else DEFAULT_SYSTEMD_DIR
    return {
        'service': base / f'{SYSTEMD_UNIT_PREFIX}.service',
        'path': base / f'{SYSTEMD_UNIT_PREFIX}.path',
        'timer': base / f'{SYSTEMD_UNIT_PREFIX}.timer',
    }


def resolve_executable(sf_bin=None):
    if sf_bin:
        return str(Path(sf_bin).expanduser())
    for candidate in (
        Path.home() / '.local/bin/sf',
        shutil.which('sf'),
        shutil.which('sfactory'),
    ):
        if candidate:
            path = Path(candidate)
            if path.exists():
                return str(path)
    return sys.executable


def merged_path(current_path=None):
    raw = os.environ.get('PATH', '') if current_path is None else current_path
    parts = [p for p in raw.split(':') if p]
    ordered = []
    seen = set()
    for entry in (*parts, *ESSENTIAL_PATH_DIRS):
        if entry and entry not in seen:
            seen.add(entry)
            ordered.append(entry)
    return ':'.join(ordered)


def _existing_env_vars(target_plist):
    if not target_plist or not Path(target_plist).is_file():
        return {}
    try:
        data = plistlib.loads(Path(target_plist).read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        return {}
    env = data.get('EnvironmentVariables')
    if not isinstance(env, dict):
        return {}
    return {str(k): str(v) for k, v in env.items() if k and v is not None}


def _systemd_quote(value):
    escaped = str(value).replace('\\', '\\\\').replace('"', '\\"')
    return f'"{escaped}"'


def _systemd_unquote(raw):
    text = raw.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        inner = text[1:-1]
        return inner.replace('\\"', '"').replace('\\\\', '\\')
    return text


def _existing_systemd_env_vars(service_path):
    if not service_path or not Path(service_path).is_file():
        return {}
    try:
        lines = Path(service_path).read_text(encoding='utf-8').splitlines()
    except OSError:
        return {}
    env = {}
    for line in lines:
        match = _SYSTEMD_ENV_RE.match(line.strip())
        if not match:
            continue
        assignment = _systemd_unquote(match.group(1))
        if '=' in assignment:
            key, value = assignment.split('=', 1)
            if key:
                env[key] = value
    return env


def _build_program_and_env(store_home, *, sf_bin=None, path_env=None, extra_env=None):
    executable = resolve_executable(sf_bin)
    program = [executable]
    if Path(executable).name.startswith('python'):
        program.extend(['-m', 'softwarefactory.cli'])
    program.extend(['--home', str(Path(store_home).expanduser().resolve()), 'kanban', 'sync', '--quiet'])

    env_vars = {}
    if isinstance(extra_env, dict):
        for key, value in extra_env.items():
            if key and value is not None:
                env_vars[str(key)] = str(value)
    if os.environ.get('AGY_CLI_FORCE_FILE_TOKEN_STORAGE'):
        env_vars['AGY_CLI_FORCE_FILE_TOKEN_STORAGE'] = str(os.environ['AGY_CLI_FORCE_FILE_TOKEN_STORAGE'])
    env_vars['HOME'] = str(Path.home())
    env_vars['PATH'] = merged_path(path_env)
    return program, env_vars


def build_plist(
    store_home,
    kanban_file,
    *,
    sf_bin=None,
    log_dir=None,
    throttle_interval=2,
    start_interval=30,
    path_env=None,
    extra_env=None,
):
    logs = Path(log_dir) if log_dir is not None else DEFAULT_LOG_DIR
    kanban_path = Path(kanban_file).expanduser().resolve()
    program, env_vars = _build_program_and_env(
        store_home,
        sf_bin=sf_bin,
        path_env=path_env,
        extra_env=extra_env,
    )

    watch_paths = []
    for candidate in (str(kanban_path.parent), str(kanban_path)):
        if candidate not in watch_paths:
            watch_paths.append(candidate)

    return {
        'Label': LABEL,
        'ProgramArguments': program,
        'WatchPaths': watch_paths,
        'ThrottleInterval': int(throttle_interval),
        'StartInterval': int(start_interval),
        'RunAtLoad': True,
        'AbandonProcessGroup': True,
        'ProcessType': 'Standard',
        'EnvironmentVariables': env_vars,
        'StandardOutPath': str(logs / 'softwarefactory-kanban.log'),
        'StandardErrorPath': str(logs / 'softwarefactory-kanban-error.log'),
    }


def build_systemd_units(
    store_home,
    kanban_file,
    *,
    sf_bin=None,
    log_dir=None,
    start_interval=30,
    path_env=None,
    extra_env=None,
):
    logs = Path(log_dir) if log_dir is not None else DEFAULT_LINUX_LOG_DIR
    kanban_path = Path(kanban_file).expanduser().resolve()
    program, env_vars = _build_program_and_env(
        store_home,
        sf_bin=sf_bin,
        path_env=path_env,
        extra_env=extra_env,
    )
    exec_start = ' '.join(_systemd_quote(arg) for arg in program)
    env_lines = [
        f'Environment={_systemd_quote(f"{key}={env_vars[key]}")}'
        for key in sorted(env_vars.keys())
    ]
    service_unit = '\n'.join([
        '[Unit]',
        'Description=SoftwareFactory Kanban Sync',
        'StartLimitIntervalSec=0',
        '',
        '[Service]',
        'Type=oneshot',
        'KillMode=process',
        *env_lines,
        f'ExecStart={exec_start}',
        f'StandardOutput=append:{logs / "softwarefactory-kanban.log"}',
        f'StandardError=append:{logs / "softwarefactory-kanban-error.log"}',
        '',
    ])
    path_unit = '\n'.join([
        '[Unit]',
        'Description=Watch SoftwareFactory Mimpli Kanban board',
        '',
        '[Path]',
        f'PathModified={kanban_path}',
        f'Unit={SYSTEMD_UNIT_PREFIX}.service',
        '',
        '[Install]',
        'WantedBy=default.target',
        '',
    ])
    timer_unit = '\n'.join([
        '[Unit]',
        'Description=Periodic SoftwareFactory Kanban Sync',
        '',
        '[Timer]',
        'OnBootSec=5s',
        f'OnUnitActiveSec={int(start_interval)}s',
        'AccuracySec=1s',
        f'Unit={SYSTEMD_UNIT_PREFIX}.service',
        '',
        '[Install]',
        'WantedBy=timers.target',
        '',
    ])
    return {
        'service': service_unit,
        'path': path_unit,
        'timer': timer_unit,
        'watch_paths': [str(kanban_path)],
    }


def _launchctl_domain():
    return f'gui/{os.getuid()}'


def _launchctl(*args, check=False):
    proc = subprocess.run(['launchctl', *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f'launchctl {" ".join(args)} a échoué'
        raise FactoryError(detail)
    return proc


def _systemctl(*args, check=False):
    env = os.environ.copy()
    if not env.get('XDG_RUNTIME_DIR'):
        candidate = f'/run/user/{os.getuid()}'
        if Path(candidate).is_dir():
            env['XDG_RUNTIME_DIR'] = candidate
    if not env.get('DBUS_SESSION_BUS_ADDRESS') and env.get('XDG_RUNTIME_DIR'):
        bus = Path(env['XDG_RUNTIME_DIR']) / 'bus'
        if bus.exists():
            env['DBUS_SESSION_BUS_ADDRESS'] = f'unix:path={bus}'
    proc = subprocess.run(['systemctl', '--user', *args], capture_output=True, text=True, env=env)
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f'systemctl --user {" ".join(args)} a échoué'
        raise FactoryError(detail)
    return proc


def is_loaded():
    if sys.platform == 'darwin':
        proc = _launchctl('print', f'{_launchctl_domain()}/{LABEL}')
        return proc.returncode == 0
    if _is_linux():
        for unit in (f'{SYSTEMD_UNIT_PREFIX}.timer', f'{SYSTEMD_UNIT_PREFIX}.path'):
            proc = _systemctl('is-active', unit)
            if proc.returncode == 0 and proc.stdout.strip() == 'active':
                return True
        return False
    return False


def _atomic_write_text(path, content):
    tmp = path.with_name(f'.{path.name}.tmp')
    tmp.write_text(content, encoding='utf-8')
    os.replace(tmp, path)


def _install_systemd(
    store,
    cfg,
    target_board,
    *,
    sf_bin=None,
    unit_dir=None,
    log_dir=None,
    load=True,
):
    logs = Path(log_dir) if log_dir is not None else DEFAULT_LINUX_LOG_DIR
    logs.mkdir(parents=True, exist_ok=True)
    units = systemd_unit_paths(unit_dir)
    units['service'].parent.mkdir(parents=True, exist_ok=True)

    preserved_env = _existing_systemd_env_vars(units['service'])
    rendered = build_systemd_units(
        store.home,
        target_board,
        sf_bin=sf_bin,
        log_dir=logs,
        extra_env=preserved_env,
    )
    for key in ('service', 'path', 'timer'):
        _atomic_write_text(units[key], rendered[key])

    loaded = False
    if load:
        _systemctl('daemon-reload', check=True)
        _systemctl(
            'enable', '--now',
            f'{SYSTEMD_UNIT_PREFIX}.path',
            f'{SYSTEMD_UNIT_PREFIX}.timer',
            check=True,
        )
        _systemctl('start', '--no-block', f'{SYSTEMD_UNIT_PREFIX}.service')
        loaded = is_loaded()

    return {
        **cfg,
        'label': SYSTEMD_UNIT_PREFIX,
        'backend': 'systemd',
        'plist': str(units['service']),
        'units': {k: str(v) for k, v in units.items()},
        'loaded': loaded,
        'watch_paths': rendered['watch_paths'],
    }


def install(
    store,
    kanban_file=None,
    *,
    max_parallel=None,
    trigger_status=None,
    sf_bin=None,
    plist_dir=None,
    log_dir=None,
    load=True,
):
    cfg = kanban.configure(
        store,
        kanban_file=kanban_file,
        max_parallel=max_parallel,
        trigger_status=trigger_status,
    )
    target_board = Path(cfg['kanban_file'])
    if not target_board.exists():
        kanban.write_board(target_board, {'version': 1, 'tickets': []})

    if _is_linux():
        return _install_systemd(
            store,
            cfg,
            target_board,
            sf_bin=sf_bin,
            unit_dir=plist_dir,
            log_dir=log_dir,
            load=load,
        )

    logs = Path(log_dir) if log_dir is not None else DEFAULT_LOG_DIR
    logs.mkdir(parents=True, exist_ok=True)
    target_plist = plist_path(plist_dir)
    target_plist.parent.mkdir(parents=True, exist_ok=True)

    preserved_env = _existing_env_vars(target_plist)
    payload = build_plist(
        store.home,
        target_board,
        sf_bin=sf_bin,
        log_dir=logs,
        extra_env=preserved_env,
    )
    tmp = target_plist.with_suffix('.plist.tmp')
    tmp.write_bytes(plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True))
    os.replace(tmp, target_plist)

    loaded = False
    if load:
        if sys.platform != 'darwin':
            raise FactoryError('service Kanban non pris en charge sur cette plateforme ; utiliser sf kanban watch')
        domain = _launchctl_domain()
        _launchctl('bootout', f'{domain}/{LABEL}')
        _launchctl('bootstrap', domain, str(target_plist), check=True)
        loaded = is_loaded()

    return {
        **cfg,
        'label': LABEL,
        'backend': 'launchd',
        'plist': str(target_plist),
        'loaded': loaded,
        'watch_paths': payload['WatchPaths'],
    }


def uninstall(store, *, plist_dir=None, unload=True, keep_sync=False, stop_processes=None):
    if _is_linux():
        units = systemd_unit_paths(plist_dir)
        if unload:
            _systemctl(
                'disable', '--now',
                f'{SYSTEMD_UNIT_PREFIX}.path',
                f'{SYSTEMD_UNIT_PREFIX}.timer',
            )
            _systemctl('stop', f'{SYSTEMD_UNIT_PREFIX}.service')
        should_stop = unload if stop_processes is None else bool(stop_processes)
        stopped = (
            pause.stop_active(store, all_projects=True, reason='Service SoftwareFactory désinstallé.', kill_processes=True)
            if should_stop
            else {'stopped_pids': [], 'paused_jobs': [], 'requeued_merges': []}
        )
        removed = False
        for path in units.values():
            if path.exists():
                path.unlink()
                removed = True
        if unload and removed:
            _systemctl('daemon-reload')
        cfg = kanban.config(store) if keep_sync else kanban.disable(store)
        return {
            **cfg,
            'label': SYSTEMD_UNIT_PREFIX,
            'backend': 'systemd',
            'plist': str(units['service']),
            'removed': removed,
            'loaded': is_loaded() if unload else False,
            **stopped,
        }

    target_plist = plist_path(plist_dir)
    if unload and sys.platform == 'darwin':
        _launchctl('bootout', f'{_launchctl_domain()}/{LABEL}')
    should_stop = unload if stop_processes is None else bool(stop_processes)
    stopped = (
        pause.stop_active(store, all_projects=True, reason='LaunchAgent SoftwareFactory désinstallé.', kill_processes=True)
        if should_stop
        else {'stopped_pids': [], 'paused_jobs': [], 'requeued_merges': []}
    )
    removed = False
    if target_plist.exists():
        target_plist.unlink()
        removed = True
    cfg = kanban.config(store) if keep_sync else kanban.disable(store)
    return {
        **cfg,
        'label': LABEL,
        'backend': 'launchd',
        'plist': str(target_plist),
        'removed': removed,
        'loaded': is_loaded() if unload else False,
        **stopped,
    }


def stop(store, *, plist_dir=None, kill_processes=True, reason=''):
    if sys.platform == 'darwin':
        _launchctl('bootout', f'{_launchctl_domain()}/{LABEL}')
    elif _is_linux():
        _systemctl(
            'disable', '--now',
            f'{SYSTEMD_UNIT_PREFIX}.path',
            f'{SYSTEMD_UNIT_PREFIX}.timer',
        )
        _systemctl('stop', f'{SYSTEMD_UNIT_PREFIX}.service')
    stopped = pause.stop_active(
        store,
        all_projects=True,
        reason=str(reason or '').strip() or 'Service SoftwareFactory arrêté.',
        kill_processes=bool(kill_processes),
    )
    return {
        **service_status(store, plist_dir=plist_dir),
        **stopped,
    }


def start(
    store,
    *,
    plist_dir=None,
    kanban_file=None,
    max_parallel=None,
    trigger_status=None,
    sf_bin=None,
    log_dir=None,
    kickstart=True,
):
    if _is_linux():
        units = systemd_unit_paths(plist_dir)
        if not (units['service'].is_file() and units['path'].is_file() and units['timer'].is_file()):
            install(
                store,
                kanban_file=kanban_file,
                max_parallel=max_parallel,
                trigger_status=trigger_status,
                sf_bin=sf_bin,
                plist_dir=plist_dir,
                log_dir=log_dir,
                load=True,
            )
            return service_status(store, plist_dir=plist_dir)
        cfg = kanban.config(store)
        if not cfg.get('enabled'):
            kanban.configure(
                store,
                kanban_file=kanban_file or cfg.get('kanban_file') or None,
                max_parallel=max_parallel if max_parallel is not None else cfg.get('max_parallel'),
                trigger_status=trigger_status or cfg.get('trigger_status'),
            )
        _systemctl('daemon-reload', check=True)
        _systemctl(
            'enable', '--now',
            f'{SYSTEMD_UNIT_PREFIX}.path',
            f'{SYSTEMD_UNIT_PREFIX}.timer',
            check=True,
        )
        if kickstart:
            _systemctl('start', '--no-block', f'{SYSTEMD_UNIT_PREFIX}.service')
        return service_status(store, plist_dir=plist_dir)

    if sys.platform != 'darwin':
        raise FactoryError('service Kanban non pris en charge sur cette plateforme ; utiliser sf kanban watch')
    target_plist = plist_path(plist_dir)
    domain = _launchctl_domain()
    service = f'{domain}/{LABEL}'
    if not target_plist.is_file():
        install(
            store,
            kanban_file=kanban_file,
            max_parallel=max_parallel,
            trigger_status=trigger_status,
            sf_bin=sf_bin,
            plist_dir=plist_dir,
            log_dir=log_dir,
            load=True,
        )
    else:
        cfg = kanban.config(store)
        if not cfg.get('enabled'):
            kanban.configure(
                store,
                kanban_file=kanban_file or cfg.get('kanban_file') or None,
                max_parallel=max_parallel if max_parallel is not None else cfg.get('max_parallel'),
                trigger_status=trigger_status or cfg.get('trigger_status'),
            )
        if not is_loaded():
            _launchctl('bootstrap', domain, str(target_plist), check=True)
    if kickstart:
        _launchctl('kickstart', service)
    return service_status(store, plist_dir=plist_dir)


launch = start


def restart(store, *, plist_dir=None, kill=False):
    if _is_linux():
        units = systemd_unit_paths(plist_dir)
        if not units['service'].is_file():
            raise FactoryError("Le service SoftwareFactory n'est pas installé ; lancer sf kanban install.")
        _systemctl('daemon-reload', check=True)
        _systemctl(
            'enable', '--now',
            f'{SYSTEMD_UNIT_PREFIX}.path',
            f'{SYSTEMD_UNIT_PREFIX}.timer',
            check=True,
        )
        _systemctl('restart', f'{SYSTEMD_UNIT_PREFIX}.path', f'{SYSTEMD_UNIT_PREFIX}.timer', check=True)
        action = 'restart' if kill else 'start'
        _systemctl(action, '--no-block', f'{SYSTEMD_UNIT_PREFIX}.service', check=True)
        return service_status(store, plist_dir=plist_dir)

    if sys.platform != 'darwin':
        raise FactoryError('service Kanban non pris en charge sur cette plateforme ; utiliser sf kanban watch')
    target_plist = plist_path(plist_dir)
    domain = _launchctl_domain()
    service = f'{domain}/{LABEL}'
    if is_loaded():
        args = ['kickstart', '-k', service] if kill else ['kickstart', service]
        _launchctl(*args, check=True)
    elif target_plist.is_file():
        _launchctl('bootstrap', domain, str(target_plist), check=True)
        _launchctl('kickstart', service)
    else:
        raise FactoryError("Le LaunchAgent SoftwareFactory n'est pas installé ; lancer sf kanban install.")
    return service_status(store, plist_dir=plist_dir)


def service_status(store, *, plist_dir=None):
    cfg = kanban.config(store)
    if _is_linux():
        units = systemd_unit_paths(plist_dir)
        target_path = units['service']
        installed = units['service'].is_file() and units['path'].is_file() and units['timer'].is_file()
        label = SYSTEMD_UNIT_PREFIX
        backend = 'systemd'
    else:
        target_path = plist_path(plist_dir)
        installed = target_path.is_file()
        label = LABEL
        backend = 'launchd'
    with store.connection() as db:
        links = db.execute('SELECT count(*) FROM kanban_links').fetchone()[0]
    tickets = 0
    if cfg['kanban_file'] and Path(cfg['kanban_file']).is_file():
        try:
            tickets = len(kanban.read_board(cfg['kanban_file'])['tickets'])
        except FactoryError:
            tickets = -1
    pause_state = pause.status(store)
    auto_state = auto_merge.status(store)
    return {
        **cfg,
        'label': label,
        'backend': backend,
        'plist': str(target_path),
        'plist_installed': installed,
        'loaded': is_loaded(),
        'linked_jobs': links,
        'tickets': tickets,
        'paused_all': pause_state['paused_all'],
        'paused_projects': sorted(pause_state['projects'].keys(), key=str.casefold),
        'paused_jobs': sorted(pause_state['jobs'].keys()),
        'auto_merge_all': auto_state['enabled_all'],
        'auto_merge_projects': sorted(auto_state['projects'].keys(), key=str.casefold),
    }
