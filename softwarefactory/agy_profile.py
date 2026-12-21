"""Second Antigravity login (agy2) sharing conversations and history with agy.

agy keeps its OAuth token in the macOS keychain under a fixed account, looked up
through HOME. agy2 runs agy with its own HOME and file-based token storage, so
the login stays separate; agy's permissions are copied at each launch, while the conversation data points to the main
~/.gemini through symlinks: resume and history work across both accounts.
"""
import json
import os
import shutil
import sys
from pathlib import Path

SHARED_DATA = (
    'conversations',
    'brain',
    'annotations',
    'implicit',
    'presence',
    'history.jsonl',
    'conversation_summaries.db',
    'jetbox_summaries_proto.pb',
)
SHARED_GEMINI = ('GEMINI.md',)
SHARED_CONFIG = ('config.json', 'mcp_config.json', 'skills.json', 'projects')
SHARED_HOME = (
    '.gitconfig', '.ssh', '.zshrc', '.zprofile', '.zshenv',
    '.work-environment', '.local/bin',
    '.config/work-environment', '.config/gh', '.config/git', '.config/uv',
)
PERMISSION_KEYS = ('permissions', 'toolPermission', 'allowNonWorkspaceAccess')


def main_home():
    return Path(os.environ.get('SF_AGY_MAIN_HOME') or Path.home()).expanduser()


def profile_home():
    return Path(os.environ.get('SF_AGY2_HOME') or main_home() / '.agy2').expanduser()


def _link(target, link):
    if link.is_symlink():
        if Path(os.readlink(link)) == target:
            return
        link.unlink()
    elif link.exists():
        return
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)


def _read_json(path):
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def sync_permissions(source, target):
    main = _read_json(source)
    if not main:
        return
    current = _read_json(target)
    merged = dict(current)
    for key in PERMISSION_KEYS:
        if key in main:
            merged[key] = main[key]
    trusted = [*current.get('trustedWorkspaces', []), *main.get('trustedWorkspaces', [])]
    if trusted:
        merged['trustedWorkspaces'] = list(dict.fromkeys(t for t in trusted if isinstance(t, str)))
    if merged != current:
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(target.name + '.tmp')
        temp.write_text(json.dumps(merged, indent=2) + '\n')
        temp.chmod(0o600)
        temp.replace(target)


def prepare(home=None, main=None):
    home = Path(home) if home else profile_home()
    main = Path(main) if main else main_home()
    source = main / '.gemini'
    data = source / 'antigravity-cli'
    for name in ('conversations', 'brain', 'annotations', 'implicit', 'presence'):
        (data / name).mkdir(parents=True, exist_ok=True)
    (data / 'history.jsonl').touch(exist_ok=True)
    target = home / '.gemini'
    for name in SHARED_DATA:
        if (data / name).exists():
            _link(data / name, target / 'antigravity-cli' / name)
    for name in SHARED_GEMINI:
        if (source / name).exists():
            _link(source / name, target / name)
    for name in SHARED_CONFIG:
        if (source / 'config' / name).exists():
            _link(source / 'config' / name, target / 'config' / name)
    sync_permissions(data / 'settings.json', target / 'antigravity-cli' / 'settings.json')
    for name in SHARED_HOME:
        if (main / name).exists():
            _link(main / name, home / name)
    return home


def environment(base=None):
    env = dict(os.environ if base is None else base)
    env['HOME'] = str(prepare())
    env['AGY_CLI_FORCE_FILE_TOKEN_STORAGE'] = '1'
    return env


def executable():
    found = shutil.which('agy')
    if not found:
        raise SystemExit('agy introuvable dans le PATH')
    return found


def main():
    env = environment()
    agy = executable()
    os.execve(agy, [agy, *sys.argv[1:]], env)
