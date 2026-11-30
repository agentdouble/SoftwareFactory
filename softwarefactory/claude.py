import base64
import json
import os
from pathlib import Path

from .agents import SCHEMAS, WRITE_ROLES, CommandAgent
from .process import execute
from .storage import FactoryError


class Claude(CommandAgent):
    def invoke(self, role, prompt, cwd, output, deadline, lock_fd, model, *, on_spawn=None, images=(), extra_env=None):
        output.mkdir(parents=True, exist_ok=True)
        log = output / 'agent.log'
        worker = role in WRITE_ROLES
        if role in ('coordinator-repair', 'reviewer-repair'):
            tools = ''
        else:
            tools = 'Read,Glob,Grep,Edit,Write' if worker else 'Read,Glob,Grep'
        command = [
            'claude',
            '-p',
            '--restricted',
            '--strict-mcp-config',
            '--disable-slash-commands',
            '--no-session-persistence',
            '--setting-sources',
            'project',
            '--permission-prompts',
            'none',
            '--effort',
            self.effort,
            '--permission-mode',
            'acceptEdits' if worker else 'dontAsk',
            '--tools',
            tools,
            '--input-format',
            'stream-json',
            '--output-format',
            'stream-json',
            '--verbose',
        ]
        evidence = (output / 'evidence').resolve()
        if evidence.is_dir():
            command.extend(['--add-dir', str(evidence)])
        if model:
            command.extend(['--model', model])
        schema = SCHEMAS.get(role)
        if schema:
            command.extend(['--json-schema', json.dumps(schema)])
        blocks = [dict(type='text', text=prompt)]
        for path in images:
            data = base64.b64encode(Path(path).read_bytes()).decode('ascii')
            blocks.append(dict(type='image', source=dict(type='base64', media_type='image/png', data=data)))
        message = dict(type='user', message=dict(role='user', content=blocks))
        env = None
        if extra_env:
            env = dict(os.environ)
            env.update(extra_env)
        execute(command, cwd, log, deadline, lock_fd, json.dumps(message) + '\n', env=env, on_spawn=on_spawn)
        result = None
        with log.open() as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get('type') == 'result':
                    result = event
        if not result or result.get('is_error') or result.get('subtype') != 'success':
            raise FactoryError(f'{role}: Claude Code n’a pas terminé · {log}')
        answer = result.get('structured_output') if schema else result.get('result')
        if not isinstance(answer, dict if schema else str):
            raise FactoryError(f'{role}: réponse Claude Code incomplète · {log}')
        (output / 'message.txt').write_text(json.dumps(answer, ensure_ascii=False) if schema else answer)
        return answer
