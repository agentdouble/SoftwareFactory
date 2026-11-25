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
        self.provider, self.efforts = providers.preferences(desk.store)
        self.keys = KeyBindings()
        self.keys.add('tab')(focus_next)
        self.keys.add('s-tab')(focus_previous)
        self.keys.add('c-c', eager=True)(lambda e: self.app.exit() if self.page == 'chat' else self.show('chat'))
        self.keys.add('escape', filter=Condition(lambda: self.page != 'chat'))(
            lambda e: self.show('settings' if self.page == 'effort' else 'chat')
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
                    lambda: f'SoftwareFactory  /  {desk.project}  ·  {providers.LABELS[self.provider]}',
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
        else:
            if page == 'settings':
                self.provider, self.efforts = providers.preferences(self.desk.store)
                values = [(name, f'{label} · {self.efforts[name]}') for name, label in providers.LABELS.items()]
                current, title = self.provider, 'Moteur des prochaines demandes'
            elif page == 'effort':
                name = self.settings_provider
                values = [(level, level) for level in providers.EFFORTS[name]]
                current, title = self.efforts[name], f'Effort de raisonnement · {providers.LABELS[name]}'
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
            controls = [('Enregistrer' if page == 'effort' else 'Choisir', self.apply_choice)]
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
            self.settings_provider = value
            self.show('effort')
            return
        elif self.page == 'effort':
            providers.select(self.desk.store, self.settings_provider, value)
            self.provider = self.settings_provider
            self.efforts[self.provider] = value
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
