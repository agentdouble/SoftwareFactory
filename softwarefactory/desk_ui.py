import asyncio
import time
import webbrowser

from prompt_toolkit.application import Application
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.bindings.focus import focus_next, focus_previous
from prompt_toolkit.layout import ConditionalContainer, Dimension, DynamicContainer, HSplit, Layout, VSplit, Window
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import Button, Frame, Label, RadioList, TextArea

from . import merge_queue, providers, pull_inbox
from .activity import activity_line, project_activity
from .desk_keyboard import message_keys, modified_keys
from .desk_state import agent_name, agent_text
from .storage import FactoryError


STYLE = Style.from_dict(
    {
        'brand': 'bold ansicyan',
        'frame.border': 'ansicyan',
        'frame.label': 'bold',
        'button.focused': 'reverse bold',
        'radio-selected': 'reverse',
    }
)


QUEUE_STATES = {'queued': 'en file', 'working': 'en cours', 'blocked': 'à revoir', 'merged': 'fusionnée'}
DEFAULT_MODEL = ''
CUSTOM_MODEL = '__custom__'
SETTINGS_BACK = {
    'settings-provider': 'settings',
    'settings-model': 'settings-provider',
    'settings-model-input': 'settings-model',
    'settings-effort': 'settings-model',
}


class Workspace:
    def __init__(self, desk):
        self.desk = desk
        self.page = 'chat'
        self.notice = ''
        self.state = ''
        self.activity = []
        self.pending = None
        self.known_logs = []
        self.choice = None
        self.lookup = {}
        self.editor = TextArea(multiline=True, height=Dimension(min=2, max=4), focus_on_click=True)
        self.transcript = TextArea(read_only=True, focusable=True, scrollbar=True, wrap_lines=True)
        self.view = None
        self.refresh_now = asyncio.Event()
        self.model_cache = {}
        self.loading_models = set()
        self.settings_role = 'coordinator'
        self.settings_provider = 'codex'
        self.settings_model = None
        self.model_input = None
        self._reload_preferences()
        self.keys = KeyBindings()
        self.keys.add('tab')(focus_next)
        self.keys.add('s-tab')(focus_previous)
        self.keys.add('c-c', eager=True)(lambda e: self.app.exit() if self.page == 'chat' else self.show('chat'))
        self.keys.add('escape', filter=Condition(lambda: self.page != 'chat'))(
            lambda e: self.show(SETTINGS_BACK.get(self.page, 'chat'))
        )
        self.keys.add('c-s')(lambda e: self.send() if self.page == 'chat' else self.apply_choice())
        message_keys(self.keys, self.editor, self.send)
        self.keys.add(
            'enter',
            filter=Condition(
                lambda: self.page != 'chat' and self.choice is not None and self.app.layout.has_focus(self.choice)
            ),
            eager=True,
        )(lambda e: self.apply_choice())
        body = HSplit(
            [
                Label(
                    lambda: f'SoftwareFactory  /  {desk.project}  ·  {providers.header_summary(self.roles)}',
                    style='class:brand',
                ),
                self.buttons(
                    [
                        ('Coordinateur', lambda: self.show('chat')),
                        ('PR', lambda: self.show('prs')),
                        ('Agents', lambda: self.show('agents')),
                        ('Réglages', lambda: self.show('settings')),
                    ]
                ),
                ConditionalContainer(
                    Label(self.activity_text, wrap_lines=False, style='ansicyan'),
                    Condition(lambda: bool(self.activity)),
                ),
                DynamicContainer(lambda: self.view),
                Label(lambda: self.notice),
                Label(
                    lambda: (
                        'Entrée envoyer · Maj+Entrée à la ligne · /new · /demandes · /projet · /settings · Ctrl+C quitter'
                        if self.page == 'chat'
                        else 'Tab naviguer · Échap retour'
                    )
                ),
            ]
        )
        self.show('chat', focus=False)
        self.app = Application(
            layout=Layout(body, focused_element=self.editor),
            key_bindings=self.keys,
            style=STYLE,
            mouse_support=True,
            full_screen=True,
        )

    def buttons(self, actions):
        return VSplit(
            [Button(text, handler=callback, width=len(text) + 4) for text, callback in actions] + [Window()]
        )

    def _reload_preferences(self):
        self.provider, self.efforts = providers.preferences(self.desk.store)
        self.provider_models = providers.provider_models(self.desk.store)
        self.roles = providers.role_preferences(self.desk.store)

    def _role_title(self):
        return 'Tous les rôles' if self.settings_role == 'all' else providers.ROLE_LABELS[self.settings_role]

    def _target_role_config(self, provider):
        key = 'coordinator' if self.settings_role == 'all' else self.settings_role
        cfg = self.roles[key]
        if cfg['provider'] == provider:
            return cfg['effort'], cfg['model']
        return self.efforts[provider], self.provider_models[provider]

    def _model_values(self, provider, current_model):
        values = [(DEFAULT_MODEL, 'Modèle par défaut'), (CUSTOM_MODEL, 'Modèle personnalisé…')]
        discovered = self.model_cache.get(provider)
        if discovered is None:
            if provider == 'agy':
                discovered = []
            else:
                discovered = providers.available_models(provider)
                self.model_cache[provider] = discovered
        seen = {DEFAULT_MODEL, CUSTOM_MODEL}
        if current_model and all(model_id != current_model for model_id, _ in discovered):
            values.append((current_model, f'{current_model} (actuel)'))
            seen.add(current_model)
        for model_id, label in discovered:
            if model_id not in seen:
                text = f'{label} · {model_id}' if label != model_id else model_id
                values.append((model_id, text))
                seen.add(model_id)
        return values

    def _accept_model_input(self, _buffer):
        self.apply_choice()
        return True

    async def load_models(self, provider):
        self.loading_models.add(provider)
        try:
            models = await asyncio.to_thread(providers.available_models, provider)
        except Exception:
            models = []
        finally:
            self.loading_models.discard(provider)
        self.model_cache[provider] = models
        if self.page == 'settings-model' and self.settings_provider == provider:
            selected = self.choice.current_value if self.choice else DEFAULT_MODEL
            self.show('settings-model', selected=selected)
            self.notice = ''
            self.app.invalidate()

    def show(self, page, focus=True, selected=None):
        self.page, self.choice, self.notice = page, None, ''
        self.lookup = {}
        target = self.editor
        if page == 'chat':
            compact = Label(lambda: self.pr_summary(), dont_extend_height=True)
            self.view = HSplit(
                [
                    Frame(self.transcript, title=lambda: 'Coordinateur · ' + self.state),
                    compact,
                    Frame(self.editor, title='Message'),
                    self.buttons([('Envoyer', self.send)]),
                ]
            )
        elif page == 'confirm':
            prs, mode = self.pending
            verb = 'Confier la fusion à l’agent' if mode == 'agent' else 'Fusionner'
            items = [
                f"#{pr['number']} · {pr['title']} · {pr['head'][:8]} → {pr['base']}"
                + (' · publier le brouillon' if pr['draft'] else '')
                for pr in prs
            ]
            target = Button('Confirmer', handler=self.confirm)
            self.view = Frame(
                HSplit(
                    [
                        TextArea(text='\n'.join(items), read_only=True, scrollbar=True),
                        VSplit([target, Button('Retour', handler=lambda: self.show('prs')), Window()]),
                    ]
                ),
                title=verb,
            )
        elif page == 'pr-detail':
            self.detail_view = TextArea(text='Chargement…', read_only=True, scrollbar=True)
            target = self.detail_view
            actions = [
                ('Fusionner', lambda: self.prepare('direct')),
                ('Confier à l’agent', lambda: self.prepare('agent')),
                ('GitHub', lambda: webbrowser.open(self.reading['url'])),
                ('Retour', lambda: self.show('prs')),
            ]
            self.view = Frame(
                HSplit([self.detail_view, self.buttons(actions)]), title=f"PR #{self.reading['number']}"
            )
        elif page == 'output':
            path = self.selected_log
            self.output = TextArea(text=agent_text(path), read_only=True, scrollbar=True)
            self.view = Frame(self.output, title=agent_name(path))
            target = self.output
        elif page == 'project-name':
            self.name = TextArea(
                text=self.desk.project, multiline=False, accept_handler=lambda _: self.apply_choice()
            )
            self.view = Frame(
                HSplit([self.name, self.buttons([('Valider', self.apply_choice)]), Window()]), title='Projet'
            )
            target = self.name
        elif page == 'settings-model-input':
            _, current_model = self._target_role_config(self.settings_provider)
            self.model_input = TextArea(
                text=current_model or '', multiline=False, accept_handler=self._accept_model_input
            )
            self.view = Frame(
                HSplit(
                    [
                        Label('Identifiant exact du modèle (vide = modèle par défaut)'),
                        self.model_input,
                        self.buttons([('Valider', self.apply_choice)]),
                        Window(),
                    ]
                ),
                title=f'Modèle personnalisé · {self._role_title()} · {providers.LABELS[self.settings_provider]}',
            )
            target = self.model_input
        else:
            if page == 'settings':
                self._reload_preferences()
                values = [
                    (role, f'{providers.ROLE_LABELS[role]} · {providers.format_config(self.roles[role])}')
                    for role in providers.ROLES
                ]
                values.append(('all', 'Tous les rôles · appliquer un réglage commun'))
                current = selected if selected is not None else self.settings_role
                title = 'Réglages des agents'
            elif page == 'settings-provider':
                self._reload_preferences()
                cfg = self.roles['coordinator' if self.settings_role == 'all' else self.settings_role]
                values = []
                for name, label in providers.LABELS.items():
                    effort, model = self._target_role_config(name)
                    suffix = f' · {model}' if model else ''
                    values.append((name, f'{label} · {effort}{suffix}'))
                current, title = cfg['provider'], f'Moteur · {self._role_title()}'
            elif page == 'settings-model':
                name = self.settings_provider
                _, current_model = self._target_role_config(name)
                values = self._model_values(name, current_model)
                valid = {item[0] for item in values}
                if selected is not None and selected in valid:
                    current = selected
                elif current_model and current_model in valid:
                    current = current_model
                else:
                    current = DEFAULT_MODEL
                title = f'Modèle · {self._role_title()} · {providers.LABELS[name]}'
                if name == 'agy' and name not in self.model_cache:
                    self.notice = 'Chargement des modèles Antigravity…'
                    if name not in self.loading_models and getattr(self, 'app', None) and self.app.is_running:
                        self.app.create_background_task(self.load_models(name))
            elif page == 'settings-effort':
                name = self.settings_provider
                current_effort, _ = self._target_role_config(name)
                values = [(level, level) for level in providers.EFFORTS[name]]
                model_label = self.settings_model or 'défaut'
                current = current_effort
                title = f'Effort · {self._role_title()} · {providers.LABELS[name]} · {model_label}'
            elif page == 'projects':
                values = [(p, p) for p in self.desk.projects]
                current, title = self.desk.project, 'Projet'
            elif page == 'jobs':
                values = [(j['id'], j['request'][:90]) for j in self.desk.jobs()]
                current, title = self.desk.job, 'Demandes'
            elif page == 'agents':
                files = self.desk.agent_files()
                self.known_logs = files
                values = [(p, agent_name(p)) for p in files]
                current, title = None, 'Sorties des agents'
            else:
                values = self.pr_values()
                current, title = selected, 'Pull requests'
            self.choice = RadioList(values or [(None, 'Aucun élément')], default=current, select_on_focus=True)
            target = self.choice
            if page == 'settings':
                controls = [('Configurer', self.apply_choice), ('Retour', lambda: self.show('chat'))]
            elif page == 'settings-effort':
                controls = [('Enregistrer', self.apply_choice)]
            else:
                controls = [('Choisir', self.apply_choice)]
            sections = [self.choice]
            if page == 'prs':
                controls = [
                    ('Examiner', self.open_pr),
                    ('Fusionner', lambda: self.prepare('direct')),
                    ('Confier à l’agent', lambda: self.prepare('agent')),
                    ('Actualiser', self.refresh_now.set),
                ]
                self.queue_view = TextArea(
                    text=self.queue_text(),
                    read_only=True,
                    scrollbar=True,
                    height=Dimension(min=1, preferred=3, max=8),
                )
                sections += [self.buttons(controls), Frame(self.queue_view, title='File de fusion')]
            else:
                sections.append(self.buttons(controls))
            self.view = Frame(HSplit([*sections, Window()]), title=title)
        if focus:
            self.app.layout.focus(target)
            self.app.invalidate()

    def pr_values(self):
        self.lookup = {pr['number']: pr for pr in self.desk.prs}
        return [
            (n, f"#{n} {p['title']} → {p['base']}" + (' · brouillon' if p['draft'] else ''))
            for n, p in self.lookup.items()
        ]

    def pr_summary(self):
        if self.desk.pr_error:
            return 'PR · ' + self.desk.pr_error
        prs = self.desk.prs
        if not prs:
            return 'PR · Aucune PR ouverte' if self.desk.slug else 'PR · Aucun dépôt GitHub associé'
        first = prs[0]
        title = first['title'] if len(first['title']) <= 44 else first['title'][:43] + '…'
        return f"PR à regarder ({len(prs)}) · #{first['number']} {title}"

    def queue_text(self):
        lines = [
            f"#{r['number']} · {QUEUE_STATES[r['state']]} · {r['detail'] or r['title']}" for r in self.desk.queue
        ]
        return '\n'.join(lines) or self.desk.pr_error or 'Aucune fusion demandée'

    def apply_choice(self):
        value = self.choice.current_value if self.choice else None
        if self.page == 'settings':
            self.settings_role = value
            self.show('settings-provider')
            return
        elif self.page == 'settings-provider':
            self.settings_provider = value
            self.show('settings-model')
            return
        elif self.page == 'settings-model':
            if value == CUSTOM_MODEL:
                self.show('settings-model-input')
                return
            self.settings_model = None if value == DEFAULT_MODEL else value
            self.show('settings-effort')
            return
        elif self.page == 'settings-model-input':
            try:
                self.settings_model = providers.normalize_model(self.model_input.text)
            except FactoryError as exc:
                self.notice = str(exc)
                return
            self.show('settings-effort')
            return
        elif self.page == 'settings-effort':
            role = None if self.settings_role == 'all' else self.settings_role
            providers.select(self.desk.store, self.settings_provider, value, self.settings_model, role=role)
            self._reload_preferences()
            summary = providers.format_config(
                {'provider': self.settings_provider, 'effort': value, 'model': self.settings_model}
            )
            saved_notice = f'Enregistré · {self._role_title()} · {summary}'
            self.update()
            self.show('settings', selected=self.settings_role)
            self.notice = saved_notice
            return
        elif self.page == 'projects':
            self.desk.choose(value)
        elif self.page == 'project-name':
            name = self.name.text.strip()
            if not name:
                return
            self.desk.choose(name)
        elif self.page == 'jobs' and value:
            self.desk.job = value
        elif self.page == 'agents' and value:
            self.selected_log = value
            self.show('output')
            return
        elif self.page == 'prs':
            self.open_pr()
            return
        else:
            return
        self.update()
        self.show('chat')

    def open_pr(self):
        pr = self.lookup.get(self.choice.current_value)
        if pr:
            self.reading = pr
            self.show('pr-detail')
            self.app.create_background_task(self.read_details(pr))

    async def read_details(self, pr):
        try:
            detail, text = await asyncio.to_thread(
                pull_inbox.details, self.desk.repo, self.desk.slug, pr['number']
            )
        except Exception as exc:
            detail, text = pr, str(exc)
        if self.page == 'pr-detail' and self.reading is pr:
            self.reading = detail
            self.detail_view.text = text
            self.app.invalidate()

    def prepare(self, mode):
        pr = self.reading if self.page == 'pr-detail' else self.lookup.get(self.choice.current_value)
        if not pr:
            return
        self.prepare_batch([pr], mode)

    def prepare_batch(self, prs, mode):
        if any(pr['base'] != 'dev' for pr in prs):
            self.notice = 'La fusion depuis SoftwareFactory cible dev.'
            return
        self.pending = [dict(pr) for pr in prs], mode
        self.show('confirm')

    def confirm(self):
        try:
            self.desk.enqueue(*self.pending)
        except (OSError, FactoryError) as exc:
            self.notice = str(exc)
            return
        self.pending = None
        self.show('prs')
        self.refresh_now.set()

    def send(self):
        text = self.editor.text
        draft, _, command = text.rpartition('\n')
        try:
            if command.split()[:1] in (['/merge'], ['/merge-agent']):
                action, *numbers = command.split()
                available = {str(pr['number']): pr for pr in self.desk.prs}
                numbers = list(dict.fromkeys(n.lstrip('#') for n in numbers))
                if not numbers or any(n not in available for n in numbers):
                    raise FactoryError(
                        'Indiquer les numéros de PR ouvertes du projet, par exemple /merge-agent 2 3.'
                    )
                self.prepare_batch(
                    [available[n] for n in numbers], 'agent' if action == '/merge-agent' else 'direct'
                )
                if self.page == 'confirm':
                    self.editor.text = draft
                    self.editor.buffer.cursor_position = len(draft)
            elif command.startswith('/'):
                commands = {
                    '/settings': 'settings',
                    '/prs': 'prs',
                    '/agents': 'agents',
                    '/demandes': 'jobs',
                    '/projet': 'projects' if self.desk.projects else 'project-name',
                    '/new': 'chat',
                    '/reprendre': 'chat',
                }
                if command.strip() not in commands:
                    self.notice = 'Commandes · ' + ' · '.join([*commands, '/merge N…', '/merge-agent N…'])
                    return
                command = command.strip()
                if command == '/new':
                    self.desk.job = None
                elif command == '/reprendre':
                    self.desk.resume()
                self.editor.text = draft
                self.editor.buffer.cursor_position = len(draft)
                self.update()
                self.show(commands[command])
            elif text.strip():
                self.desk.message(text.strip())
                self.editor.text = ''
                self.notice = ''
                self.update()
        except (FactoryError, OSError, ValueError) as exc:
            self.notice = str(exc)

    def activity_text(self):
        return activity_line(self.activity, self.app.output.get_size().columns, time.monotonic())

    def update(self):
        text, self.state = self.desk.transcript()
        if self.transcript.text != text:
            self.transcript.text = text
            self.transcript.buffer.cursor_position = len(text)
        if self.desk.slug:
            queue = merge_queue.entries(self.desk.store, self.desk.slug)
            if queue != self.desk.queue:
                self.desk.queue = queue
                self.refresh_now.set()
        self.activity = project_activity(self.desk)
        if self.page == 'prs' and self.queue_view.text != self.queue_text():
            self.queue_view.text = self.queue_text()
        if self.page == 'agents' and self.known_logs != self.desk.agent_files():
            self.show('agents')
        if self.page == 'output':
            text = agent_text(self.selected_log)
            if self.output.text != text:
                self.output.text = text
                self.output.buffer.cursor_position = len(text)

    async def github_updates(self):
        while self.desk.slug:
            self.refresh_now.clear()
            try:
                prs = await asyncio.to_thread(pull_inbox.list_open, self.desk.repo, self.desk.slug)
            except Exception as exc:
                self.desk.pr_error = str(exc)[:240]
            else:
                changed = prs != self.desk.prs
                self.desk.prs, self.desk.pr_error = prs, ''
                if changed and self.page == 'prs':
                    self.show('prs', selected=self.choice.current_value)
            self.app.invalidate()
            try:
                await asyncio.wait_for(self.refresh_now.wait(), timeout=20)
            except asyncio.TimeoutError:
                pass

    async def local_updates(self):
        while True:
            self.update()
            frames = 6 if self.activity else 1
            for _ in range(frames):
                self.app.invalidate()
                await asyncio.sleep(1 / frames)

    def run(self):
        def start():
            self.app.create_background_task(self.local_updates())
            self.app.create_background_task(self.github_updates())

        with modified_keys(self.app.output):
            self.app.run(pre_run=start)
        return 0
