import json
import os
import re
import shutil
import time

from . import agy_profile
from .agents import SCHEMAS, WRITE_ROLES, CommandAgent
from .process import execute, git
from .storage import FactoryError

_MODEL_EFFORT_RE = re.compile(r'-(?:minimal|low|medium|high|xhigh|max)$', re.IGNORECASE)

DIFF_NOISE_EXCLUDES = (
    ':(exclude)package-lock.json',
    ':(exclude)pnpm-lock.yaml',
    ':(exclude)yarn.lock',
    ':(exclude)bun.lock',
    ':(exclude)bun.lockb',
    ':(exclude)uv.lock',
    ':(exclude)poetry.lock',
    ':(exclude)Cargo.lock',
    ':(exclude)go.sum',
    ':(exclude)*.png',
    ':(exclude)*.jpg',
    ':(exclude)*.jpeg',
    ':(exclude)*.gif',
    ':(exclude)*.webp',
    ':(exclude)*.ico',
    ':(exclude)*.svg',
    ':(exclude)*.woff',
    ':(exclude)*.woff2',
    ':(exclude)*.map',
)


def _model_has_effort(model):
    return bool(model and (match := _MODEL_EFFORT_RE.search(model)) and match.start() > 0)


def _without_effort(command):
    index = command.index('--effort')
    return command[:index] + command[index + 2:]


def filtered_diff(bare, base, candidate):
    stat = git(bare, 'diff', '--stat', '--no-ext-diff', '--no-color', base, candidate)
    body = git(bare, 'diff', '--no-ext-diff', '--no-textconv', '--no-color', base, candidate, '--', '.', *DIFF_NOISE_EXCLUDES)
    if stat and body:
        return f'# Diff summary\n{stat}\n\n{body}\n'
    return (body or stat) + ('\n' if (body or stat) else '')


def review_evidence(output, bare, base, candidate, proofs, *, previous_sha=None):
    folder = (output / 'evidence').resolve()
    folder.mkdir(parents=True)
    patch = folder / 'changes.patch'
    patch.write_text(filtered_diff(bare, base, candidate), encoding='utf-8')
    if previous_sha and previous_sha not in (base, candidate):
        try:
            inc = filtered_diff(bare, previous_sha, candidate)
        except FactoryError:
            inc = ''
        if inc.strip():
            (folder / 'incremental.patch').write_text(inc, encoding='utf-8')
    rows = []
    for index, row in enumerate(proofs):
        source_log = row.get('log')
        if not source_log:
            rows.append(dict(row))
            continue
        log = folder / f'proof-{index + 1}.log'
        shutil.copyfile(source_log, log)
        rows.append(dict(row, log=str(log)))
    return patch, rows


HEADLESS_GUIDANCE = (
    'Runtime constraints: headless sandboxed SoftwareFactory session inside the assigned checkout. '
    'Skip personal host-sync instructions (such as work-sync), never pass BypassSandbox=true on run_command, '
    'never call update_steps, invoke_subagent, define_subagent, run_workflow, swarm, schedule, search_web, or browser tools, '
    'and never push or access external services.'
)

GOAL_GUIDANCE = (
    'Goal completion protocol: before emitting <!-- GOAL_COMPLETE -->, verify every task validation criterion '
    'against real edits/output and run any listed verify_commands inside this checkout, staying strictly within '
    'the assigned files. If a check or requirement is blocked by an out-of-scope file, missing external service, '
    'or sandbox restriction you cannot fix inside your assigned files, stop looping, report the blocker clearly, '
    'and emit <!-- GOAL_CANCELLED -->.'
)

GOAL_ROLES = frozenset({'worker'})
DEFAULT_GOAL_TIMEOUT_SECONDS = 1500
_GOAL_MARKER_RE = re.compile(r'\s*<!--\s*GOAL_(?:COMPLETE|CANCELLED)\s*-->\s*')
_KNOWN_SLASH_COMMANDS = (
    'add-dir', 'agents', 'agy-customizations', 'antigravity-guide', 'artifact',
    'boost', 'branch', 'browser', 'btw', 'changelog', 'clear', 'codesearch',
    'compact', 'config', 'context', 'copy', 'credits', 'cs', 'diff', 'effort',
    'exit', 'feedback', 'fork', 'goal', 'grill-me', 'help', 'hooks', 'keybindings',
    'learn', 'logout', 'mcp', 'model', 'new', 'plan', 'quit', 'schedule', 'search',
    'settings', 'swarm', 'tasks', 'teamwork', 'usage',
)
_SLASH_CMD_RE = re.compile(
    r'(?P<prefix>^|\s)(?P<token>/(?:' + '|'.join(re.escape(c) for c in _KNOWN_SLASH_COMMANDS) + r'))(?=$|\s|[,;:.!?)\]}])',
    re.IGNORECASE | re.MULTILINE,
)


def _goal_mode():
    raw = os.environ.get('SF_AGY_WORKER_GOAL', 'always').strip().lower()
    if raw in ('0', 'off', 'false', 'no'):
        return 'off'
    if raw == 'repair':
        return 'repair'
    return 'always'


def _should_use_goal(role, schema, *, goal=None, is_repair=False):
    if schema or role not in GOAL_ROLES or goal is False:
        return False
    mode = _goal_mode()
    if mode == 'off':
        return False
    if goal is True:
        return True
    if mode == 'repair':
        return bool(is_repair)
    return True


def _goal_timeout_seconds(deadline):
    if deadline is not None:
        return max(1, int(deadline - time.monotonic()))
    raw = os.environ.get('SF_AGY_GOAL_TIMEOUT', '').strip()
    if raw:
        try:
            parsed = int(raw)
            if parsed > 0:
                return parsed
        except ValueError:
            pass
    return DEFAULT_GOAL_TIMEOUT_SECONDS


def _neutralize_slash_commands(text):
    return _SLASH_CMD_RE.sub(lambda m: f"{m.group('prefix')}`{m.group('token')}`", text)


def _strip_goal_markers(text):
    if not _GOAL_MARKER_RE.search(text):
        return text
    cleaned = _GOAL_MARKER_RE.sub('\n', text).strip()
    return cleaned or 'Terminé'

COORDINATOR_DENIED_COMMANDS = (
    'command(regex:.*\\bgo\\b[^\\n]*\\b(test|build|run|vet)\\b.*)',
    'command(regex:.*\\b(npm|pnpm|yarn|bun)\\s+(test|run|ci|install|build)\\b.*)',
    'command(regex:.*\\b(npx|vitest|jest|playwright|pytest|unittest)\\b.*)',
    'command(regex:.*\\b(swift|cargo)\\s+(test|build|run)\\b.*)',
    'command(regex:.*\\bpython3?\\b[^\\n]*\\s-c\\b.*)',
    'command(regex:.*\\bnode\\b[^\\n]*\\s(-e|--eval|--input-type)\\b.*)',
)

READONLY_EXEC_DENIED_ROLES = frozenset({
    'coordinator',
    'reviewer',
    'merge-reviewer',
    'ideator',
    'idea-refiner',
    'diagnostician',
    'revision-router',
    'screenshot-locator',
    'design-reviewer',
})


class Agy(CommandAgent):
    def environment(self):
        return None

    def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model, *,
               on_spawn=None, images=(), extra_env=None, goal=None, is_repair=False):
        output.mkdir(parents=True, exist_ok=True)
        log = output / 'agent.log'
        schema = SCHEMAS.get(role)
        use_goal = _should_use_goal(role, schema, goal=goal, is_repair=is_repair)
        command = ['agy', '--sandbox']
        if use_goal:
            command.extend(['--print-timeout', f'{_goal_timeout_seconds(deadline)}s'])
        else:
            command.append('--disable-slash-commands')
        command.extend(['--input-format', 'stream-json', '--output-format', 'stream-json'])
        include_effort = bool(self.effort and not _model_has_effort(model))
        if include_effort:
            command.extend(['--effort', self.effort])
        allow = ['read_file(*)']
        deny = [
            'mcp(*)',
            'read_url(*)',
            'execute_url(*)',
            'unsandboxed(*)',
            'command(git push)',
            'command(gh)',
            'command(regex:.*work-sync.*)',
        ]
        if role in WRITE_ROLES:
            command.extend(['--mode', 'accept-edits'])
        else:
            deny.append('write_file(*)')
        if role in READONLY_EXEC_DENIED_ROLES:
            deny.extend(COORDINATOR_DENIED_COMMANDS)
        elif role in ('coordinator-repair', 'reviewer-repair'):
            deny.append('command(*)')
        if images:
            folder = (output / 'evidence').resolve()
            folder.mkdir(exist_ok=True)
            paths = []
            for i, source in enumerate(images, 1):
                image = folder / f'{i}.png'
                shutil.copyfile(source, image)
                paths.append(str(image))
            prompt += '\nInspect these images in order using the file viewer:\n' + '\n'.join(paths)
        evidence = (output / 'evidence').resolve()
        if evidence.is_dir():
            command.extend(['--add-dir', str(evidence)])
            deny.append(f'write_file({evidence})')
        settings = {
            'agentMode': '',
            'allowNonWorkspaceAccess': False,
            'enableTerminalSandbox': True,
            'toolPermission': 'proceed-in-sandbox',
            'permissions': {'allow': allow, 'deny': deny},
        }
        command.extend(['--settings', json.dumps(settings)])
        if model:
            command.extend(['--model', model])
        if schema:
            command.extend(['--json-schema', json.dumps(schema)])
        if use_goal:
            content = f'/goal {_neutralize_slash_commands(prompt)}\n{HEADLESS_GUIDANCE}\n{GOAL_GUIDANCE}'
        else:
            content = prompt + '\n' + HEADLESS_GUIDANCE
        message = {'event': 'user', 'message': {'content': content}}
        payload = json.dumps(message) + '\n'
        env = self.environment()
        if extra_env:
            merged = dict(os.environ if env is None else env)
            merged.update(extra_env)
            env = merged
        try:
            execute(command, cwd, log, deadline, lock_fd, payload, env=env, on_spawn=on_spawn)
        except FactoryError as exc:
            if not ('--model' in command and '--effort' in command and 'conflicts with --effort' in str(exc).lower()):
                raise
            execute(_without_effort(command), cwd, log, deadline, lock_fd, payload, env=env, on_spawn=on_spawn)
        result = None
        with log.open() as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get('event') == 'result':
                    result = event.get('result')
        if not isinstance(result, dict):
            raise FactoryError(f'{role}: résultat agy absent · {log}')
        if result.get('status') != 'SUCCESS':
            detail = result.get('error') or result.get('status') or 'statut absent'
            raise FactoryError(f'{role}: agy · {detail} · {log}')
        answer = result.get('structured_output') if schema else result.get('response')
        if not schema and isinstance(answer, str) and use_goal:
            answer = _strip_goal_markers(answer)
        if not isinstance(answer, dict if schema else str) or (not schema and not answer.strip()):
            denied = ', '.join(str(item.get('action')) for item in result.get('denied_actions', []) if isinstance(item, dict))
            detail = f' · permission refusée : {denied}' if denied else ''
            raise FactoryError(f'{role}: réponse agy incomplète{detail} · {log}')
        (output / 'message.txt').write_text(json.dumps(answer, ensure_ascii=False) if schema else answer)
        return answer


class Agy2(Agy):
    def environment(self):
        return agy_profile.environment()
