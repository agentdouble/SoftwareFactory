import asyncio
import time

from prompt_toolkit.application import Application
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.bindings.focus import focus_next, focus_previous
from prompt_toolkit.layout import ConditionalContainer, Dimension, DynamicContainer, HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.mouse_events import MouseEventType
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import Button, Frame, Label, RadioList, TextArea

from . import allocation, branches, merge_queue, providers, pull_inbox
from .activity import activity_line, project_activity
from .desk_keyboard import message_keys, modified_keys
from .desk_state import agent_name, agent_text
from .storage import FactoryError


STYLE = Style.from_dict(
    {
        'frame.border': 'ansicyan',
        'frame.label': 'bold',
        'button.focused': 'reverse bold',
        'radio-selected': 'reverse',
        'slash-selected': 'reverse bold',
        'slash-item': '',
        'hint': 'ansibrightblack',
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
SLASH_COMMANDS = (
    ('/settings', 'Configurer moteur, modèle et effort par rôle', False),
    ('/agents', 'Consulter les sorties des agents', False),
    ('/demandes', 'Retrouver les demandes précédentes', False),
    ('/projet', 'Changer ou renommer le projet courant', False),
    ('/new', 'Démarrer une nouvelle demande', False),
    ('/reprendre', 'Reprendre la demande en cours ou en échec', False),
    ('/merge-agent', 'Revue agent puis fusion sur la branche cible (ex: /merge-agent 2 3)', True),
    ('/modifier', 'Demander une modification sur une PR (ex: /modifier #12 …)', True),
    ('/qa', 'Lancer un audit QA proactif sur le projet', False),
    ('/ideas', 'Activer et orienter l’agent d’idées pour ce projet', False),
    ('/unblock', 'Configurer et lancer l’agent Débloqueur', False),
    ('/pause', 'Mettre en pause ou reprendre ce projet (ou toute la factory)', False),
    ('/stop', 'Arrêter le service SoftwareFactory et tous les workers actifs', False),
    ('/launch', 'Démarrer le service SoftwareFactory', False),
    ('/auto-merge', 'Activer ou couper le merge automatique (In Progress → Merge)', False),
    ('/full-auto', 'Activer ou couper le mode full-auto (idées → tâche → PR → merge)', True),
    ('/branche', 'Choisir ou créer la branche cible du projet (ex: /branche sf ou /branche dev)', True),
    ('/allocation', 'Régler le nombre d’agents alloués (tâches, workers, débloqueurs)', False),
    ('/bug', 'Signaler un bug échappé et lancer sa correction', True),
)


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
        self.editor = TextArea(multiline=True, height=Dimension(min=2, max=4), focus_on_click=True)
        self.transcript = TextArea(read_only=True, focusable=True, scrollbar=True, wrap_lines=True)
        self.slash_index = 0
        self.slash_dismissed = False
        self.editor.buffer.on_text_changed += self._on_editor_changed
        self.slash_menu = Window(content=FormattedTextControl(self._slash_menu_fragments), dont_extend_height=True)
        self.view = None
        self.loading_prs = False
        self.model_cache = {}
        self.loading_models = set()
        self.settings_role = 'coordinator'
        self.settings_provider = 'codex'
        self.settings_model = None
        self.model_input = None
        self.ideas_guidance = None
        self.ideas_max = None
        self.ideas_enabled = False
        self.unblock_enabled = False
        self.unblock_auto_fix = True
        self.alloc_tasks = None
        self.alloc_per_project = None
        self.alloc_workers = None
        self.alloc_unblockers = None
        self._reload_preferences()
        self.keys = KeyBindings()
        slash_active = Condition(lambda: self._slash_visible() and self.app.layout.has_focus(self.editor))
        self.keys.add('up', filter=slash_active, eager=True)(lambda e: self._move_slash(-1))
        self.keys.add('down', filter=slash_active, eager=True)(lambda e: self._move_slash(1))
        self.keys.add('tab', filter=slash_active, eager=True)(lambda e: self._complete_slash())
        self.keys.add('escape', filter=slash_active, eager=True)(lambda e: self._dismiss_slash())
        self.keys.add('tab', filter=~slash_active)(focus_next)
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
                ConditionalContainer(
                    Label(self.activity_text, wrap_lines=False, style='ansicyan'),
                    Condition(lambda: bool(self.activity)),
                ),
                DynamicContainer(lambda: self.view),
                ConditionalContainer(
                    Label(lambda: self.notice, dont_extend_height=True),
                    Condition(lambda: bool(self.notice)),
                ),
                Label(self._footer_text, wrap_lines=False, style='class:hint'),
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

    def _footer_text(self):
        if self.page != 'chat':
            return 'Tab naviguer · Échap retour'
        if self._slash_visible():
            return '↑↓ choisir · Tab compléter · Entrée lancer · Échap fermer'
        return '/ commandes · Entrée envoyer · Ctrl+C quitter'

    def _on_editor_changed(self, _buffer):
        self.slash_index = 0
        self.slash_dismissed = False

    def _slash_query(self):
        if self.page != 'chat' or self.slash_dismissed:
            return None
        doc = self.editor.buffer.document
        if doc.cursor_position_row != doc.line_count - 1:
            return None
        line = doc.current_line
        if not line.startswith('/') or any(c.isspace() for c in line):
            return None
        return line

    def _slash_matches(self):
        query = self._slash_query()
        if query is None:
            return []
        needle = query.casefold()
        if needle == '/':
            return list(SLASH_COMMANDS)
        return [item for item in SLASH_COMMANDS if item[0].startswith(needle)]

    def _slash_visible(self):
        return bool(self._slash_matches())

    def _move_slash(self, delta):
        matches = self._slash_matches()
        if matches:
            self.slash_index = (self.slash_index + delta) % len(matches)

    def _dismiss_slash(self):
        self.slash_dismissed = True

    def _replace_command_line(self, replacement):
        draft, sep, _ = self.editor.text.rpartition('\n')
        text = f'{draft}\n{replacement}' if sep else replacement
        self.editor.text = text
        self.editor.buffer.cursor_position = len(text)

    def _complete_slash(self):
        matches = self._slash_matches()
        if not matches:
            return
        cmd, _description, takes_args = matches[min(self.slash_index, len(matches) - 1)]
        self._replace_command_line(cmd + (' ' if takes_args else ''))
        if cmd == '/merge-agent':
            self._show_merge_hint()
        elif cmd == '/modifier':
            self.notice = self._format_modify_hint()
        elif cmd == '/bug':
            self.notice = 'Décrire le bug puis Entrée, par exemple /bug Le filtre disparaît au rechargement'

    def _format_modify_hint(self):
        numbers = self.desk.tracked_pr_numbers()
        if numbers:
            refs = ', '.join(f'#{n}' for n in numbers[:8])
            return f'PR suivies : {refs} · ex. /modifier #{numbers[0]} Aligner le bouton'
        if self.desk.job:
            return f'Modifier la demande {self.desk.job[:8]} · décrire le changement puis Entrée'
        return 'Sélectionner une demande (/demandes) ou viser une PR, ex. /modifier #12 …'

    def _format_merge_hint(self):
        target = self.desk.target_branch()
        eligible = [pr for pr in self.desk.prs if branches.is_mergeable_base_branch(pr.get('base'))]
        if eligible:
            numbers = ', '.join(f"#{pr['number']}" for pr in eligible[:8])
            return f'PR ouvertes éligibles ({target}) : {numbers} · saisir les numéros puis Entrée'
        if not self.desk.slug:
            return 'Aucun dépôt GitHub associé'
        return f'Indiquer les numéros de PR ciblant {target}, par exemple /merge-agent 2 3'

    def _show_merge_hint(self):
        self.notice = self._format_merge_hint()
        if self.desk.slug and not self.loading_prs and getattr(self, 'app', None) and self.app.is_running:
            self.app.create_background_task(self._refresh_merge_hint())

    async def _refresh_merge_hint(self):
        self.loading_prs = True
        try:
            self.desk.prs = await asyncio.to_thread(pull_inbox.list_open, self.desk.repo, self.desk.slug)
        except Exception as exc:
            if self.page == 'chat' and self.editor.text.rpartition('\n')[2].startswith('/merge-agent'):
                self.notice = str(exc)[:240]
        else:
            if self.page == 'chat' and self.editor.text.rpartition('\n')[2].startswith('/merge-agent'):
                self.notice = self._format_merge_hint()
        finally:
            self.loading_prs = False
            self.app.invalidate()

    def _activate_slash_selection(self):
        matches = self._slash_matches()
        if not matches:
            return
        cmd, _description, takes_args = matches[min(self.slash_index, len(matches) - 1)]
        if takes_args:
            self._replace_command_line(cmd + ' ')
            if cmd == '/merge-agent':
                self._show_merge_hint()
            elif cmd == '/modifier':
                self.notice = self._format_modify_hint()
            elif cmd == '/bug':
                self.notice = 'Décrire le bug puis Entrée, par exemple /bug Le filtre disparaît au rechargement'
            return
        draft, _, _ = self.editor.text.rpartition('\n')
        try:
            self._run_slash_command(cmd, draft)
        except (FactoryError, OSError, ValueError) as exc:
            self.notice = str(exc)

    def _slash_menu_fragments(self):
        matches = self._slash_matches()
        if not matches:
            return []
        selected = min(self.slash_index, len(matches) - 1)
        width = max(len(cmd) for cmd, _, _ in matches) + 2
        fragments = []
        for index, (cmd, description, _takes_args) in enumerate(matches):
            style = 'class:slash-selected' if index == selected else 'class:slash-item'
            prefix = '▸ ' if index == selected else '  '
            label = f'{prefix}{cmd.ljust(width)}{description}'
            if index < len(matches) - 1:
                label += '\n'

            def make_click(target_index):
                def on_click(mouse_event):
                    if mouse_event.event_type == MouseEventType.MOUSE_UP:
                        self.slash_index = target_index
                        self._activate_slash_selection()
                        return None
                    return NotImplemented

                return on_click

            fragments.append((style, label, make_click(index)))
        return fragments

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
            if provider in providers.AGY_PROVIDERS:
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
        target = self.editor
        if page == 'chat':
            def _chat_title():
                info = self.desk.pause_info()
                suffix = ' · EN PAUSE (globale)' if info and info['scope'] == 'all' else (' · EN PAUSE' if info else '')
                auto_info = self.desk.auto_merge_info()
                full_auto_on = self.desk.is_full_auto()
                target_branch = self.desk.target_branch()
                branch_suffix = f' · [{target_branch}]' if target_branch != branches.DEV else ''
                if full_auto_on:
                    auto_suffix = ' · FULL-AUTO'
                else:
                    auto_suffix = (
                        ' · AUTO-MERGE (global)'
                        if auto_info and auto_info['scope'] == 'all'
                        else (' · AUTO-MERGE' if auto_info else '')
                    )
                return f'Coordinateur · {self.state}{branch_suffix}{suffix}{auto_suffix}'

            self.view = HSplit(
                [
                    Frame(self.transcript, title=_chat_title),
                    Frame(self.editor, title='Message'),
                    ConditionalContainer(
                        Frame(self.slash_menu, title='Commandes'),
                        Condition(self._slash_visible),
                    ),
                ]
            )
        elif page == 'confirm':
            prs, _mode = self.pending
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
                        VSplit([target, Button('Retour', handler=lambda: self.show('chat')), Window()]),
                    ]
                ),
                title='Confier la fusion à l’agent',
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
        elif page == 'ideas':
            cfg = self.desk.ideas_policy()
            self.ideas_enabled = cfg['enabled']
            self.ideas_guidance = TextArea(
                text=cfg['guidance'],
                multiline=True,
                height=Dimension(min=4, max=8),
                focus_on_click=True,
            )
            self.ideas_max = TextArea(
                text=str(cfg['max_ideas']),
                multiline=False,
                focus_on_click=True,
            )
            state_label = 'Activé (relance à 0 idée)' if self.ideas_enabled else 'Désactivé'
            toggle_label = 'Désactiver' if self.ideas_enabled else 'Activer'
            self.view = Frame(
                HSplit(
                    [
                        Label(f'Statut · {state_label}'),
                        Frame(self.ideas_guidance, title='Principe / direction'),
                        Frame(self.ideas_max, title='Plafond d’idées'),
                        self.buttons(
                            [
                                (toggle_label, self.toggle_ideas),
                                ('Enregistrer', self.save_ideas),
                                ('Générer', self.generate_ideas),
                                ('Retour', lambda: self.show('chat')),
                            ]
                        ),
                        Window(),
                    ]
                ),
                title=f'Idées agent · {self.desk.project}',
            )
            target = self.ideas_guidance
        elif page == 'unblock':
            cfg = self.desk.unblock_policy()
            self.unblock_enabled = cfg['enabled']
            self.unblock_auto_fix = cfg['auto_fix_sf']
            runs = self.desk.recent_unblock_runs()
            latest = (
                f"Dernier passage · {runs[0]['state']} · {runs[0]['summary'][:90]}"
                if runs
                else 'Aucun passage enregistré'
            )
            state_label = 'Activé (auto sur échec / blocage)' if self.unblock_enabled else 'Désactivé'
            fix_label = 'Activé (worktree isolé + tests)' if self.unblock_auto_fix else 'Désactivé'
            toggle_btn = 'Désactiver' if self.unblock_enabled else 'Activer'
            fix_btn = 'Auto-fix SF : OFF' if self.unblock_auto_fix else 'Auto-fix SF : ON'
            btns = self.buttons(
                [
                    (toggle_btn, self.toggle_unblock),
                    (fix_btn, self.toggle_unblock_sf_fix),
                    ('Allocation', lambda: self.show('allocation')),
                    ('Débloquer maintenant', self.run_unblock_now),
                    ('Retour', lambda: self.show('chat')),
                ]
            )
            self.view = Frame(
                HSplit(
                    [
                        Label(f'Débloqueur · {state_label}'),
                        Label(f'Auto-fix SF · {fix_label}'),
                        Label(
                            f"Capacité · {cfg['max_parallel']} débloqueur(s) en parallèle · "
                            f"{cfg['max_attempts_per_job']} tentative(s)/blocage · cooldown {cfg['cooldown_seconds']}s"
                        ),
                        Label(latest),
                        btns,
                        Window(),
                    ]
                ),
                title='Débloqueur',
            )
            target = btns
        elif page == 'allocation':
            cfg = self.desk.allocation_config()
            usage = self.desk.allocation_usage()
            def accept(_buf):
                self.save_allocation()
                return True
            self.alloc_tasks = TextArea(
                text=str(cfg['tasks']), multiline=False, focus_on_click=True, accept_handler=accept
            )
            self.alloc_per_project = TextArea(
                text=str(cfg['tasks_per_project']), multiline=False, focus_on_click=True, accept_handler=accept
            )
            self.alloc_workers = TextArea(
                text=str(cfg['workers']), multiline=False, focus_on_click=True, accept_handler=accept
            )
            self.alloc_unblockers = TextArea(
                text=str(cfg['unblockers']), multiline=False, focus_on_click=True, accept_handler=accept
            )
            self.view = Frame(
                HSplit(
                    [
                        Label(
                            f"Actifs maintenant · {usage['tasks_running']}/{cfg['tasks']} tâche(s) · "
                            f"{usage['unblockers_running']}/{cfg['unblockers']} débloqueur(s)"
                        ),
                        Frame(self.alloc_tasks, title='Tâches en parallèle (total, 1–20)'),
                        Frame(self.alloc_per_project, title='Tâches max par projet (0 = partagé librement)'),
                        Frame(self.alloc_workers, title='Workers par tâche (1–12)'),
                        Frame(self.alloc_unblockers, title='Débloqueurs en parallèle (1–6)'),
                        self.buttons(
                            [
                                ('Enregistrer', self.save_allocation),
                                ('Retour', lambda: self.show('chat')),
                            ]
                        ),
                        Window(),
                    ]
                ),
                title='Allocation d’agents',
            )
            target = self.alloc_tasks
        elif page == 'pause':
            st = self.desk.pause_status()
            svc = self.desk.service_status()
            proj_paused = any(k.casefold() == self.desk.project.casefold() for k in st['projects'])
            all_paused = st['paused_all']
            svc_loaded = bool(svc.get('loaded'))
            proj_label = 'En pause' if proj_paused else ('En pause (globale)' if all_paused else 'Actif')
            all_label = 'En pause globale' if all_paused else 'Active'
            svc_label = 'Actif' if svc_loaded else ('Arrêté' if svc.get('plist_installed') else 'Non installé')
            others = [name for name in st['projects'] if name.casefold() != self.desk.project.casefold()]
            others_label = ', '.join(others) if others else 'Aucun'
            proj_btn = 'Reprendre ce projet' if proj_paused else 'Mettre ce projet en pause'
            all_btn = 'Lever pause globale' if all_paused else 'Pause globale'
            svc_btn = 'Stop SF' if svc_loaded else 'Launch SF'
            btns = self.buttons(
                [
                    (proj_btn, self.toggle_project_pause),
                    (all_btn, self.toggle_global_pause),
                    (svc_btn, self.toggle_service),
                    ('Retour', lambda: self.show('chat')),
                ]
            )
            self.view = Frame(
                HSplit(
                    [
                        Label(f'Service LaunchAgent · {svc_label}'),
                        Label(f'Projet {self.desk.project} · {proj_label}'),
                        Label(f'Factory globale · {all_label}'),
                        Label(f'Autres projets en pause · {others_label}'),
                        btns,
                        Window(),
                    ]
                ),
                title=f'Pause & Service · {self.desk.project}',
            )
            target = btns
        elif page == 'auto-merge':
            st = self.desk.auto_merge_status()
            proj_on = any(k.casefold() == self.desk.project.casefold() for k in st['projects'])
            all_on = st['enabled_all']
            proj_label = 'Activé' if proj_on else ('Activé (global)' if all_on else 'Désactivé')
            all_label = 'Activé globalement' if all_on else 'Désactivé'
            others = [name for name in st['projects'] if name.casefold() != self.desk.project.casefold()]
            others_label = ', '.join(others) if others else 'Aucun'
            proj_btn = 'Désactiver pour ce projet' if proj_on else 'Activer pour ce projet'
            all_btn = 'Désactiver globalement' if all_on else 'Activer globalement'
            btns = self.buttons(
                [
                    (proj_btn, self.toggle_project_auto_merge),
                    (all_btn, self.toggle_global_auto_merge),
                    ('Retour', lambda: self.show('chat')),
                ]
            )
            self.view = Frame(
                HSplit(
                    [
                        Label(f'Projet {self.desk.project} · {proj_label}'),
                        Label(f'Factory globale · {all_label}'),
                        Label(f'Autres projets en auto-merge · {others_label}'),
                        btns,
                        Window(),
                    ]
                ),
                title=f'Auto-merge · {self.desk.project}',
            )
            target = btns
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
                alloc = self.desk.allocation_config()
                values = [
                    (role, f'{providers.ROLE_LABELS[role]} · {providers.format_config(self.roles[role])}')
                    for role in providers.ROLES
                ]
                values.append(('all', 'Tous les rôles · appliquer un réglage commun'))
                values.append(('allocation', f'Allocation d’agents · {allocation.format_summary(alloc)}'))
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
                if name in providers.AGY_PROVIDERS and name not in self.model_cache:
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
                values = [(j['id'], f"[{j['state']}] {j['request'][:80]}") for j in self.desk.jobs()]
                current, title = self.desk.job, 'Demandes'
            else:
                files = self.desk.agent_files()
                self.known_logs = files
                values = [(p, agent_name(p)) for p in files]
                current, title = None, 'Sorties des agents'
            self.choice = RadioList(values or [(None, 'Aucun élément')], default=current, select_on_focus=True)
            target = self.choice
            if page == 'settings':
                controls = [('Configurer', self.apply_choice), ('Retour', lambda: self.show('chat'))]
            elif page == 'settings-effort':
                controls = [('Enregistrer', self.apply_choice)]
            else:
                controls = [('Choisir', self.apply_choice)]
            self.view = Frame(HSplit([self.choice, self.buttons(controls), Window()]), title=title)
        if focus:
            self.app.layout.focus(target)
            self.app.invalidate()

    def apply_choice(self):
        value = self.choice.current_value if self.choice else None
        if self.page == 'settings':
            if value == 'allocation':
                self.show('allocation')
                return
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
        elif self.page == 'ideas':
            self.save_ideas()
            return
        elif self.page == 'allocation':
            self.save_allocation()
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
        else:
            return
        self.update()
        self.show('chat')

    def prepare_batch(self, prs, mode='agent'):
        if any(not branches.is_mergeable_base_branch(pr.get('base')) for pr in prs):
            self.notice = 'La fusion depuis SoftwareFactory ne peut pas cibler prod, main ou master.'
            return
        self.pending = [dict(pr) for pr in prs], mode
        self.show('confirm')

    def confirm(self):
        prs, _mode = self.pending
        try:
            self.desk.enqueue(*self.pending)
        except (OSError, FactoryError) as exc:
            self.notice = str(exc)
            return
        self.pending = None
        self.show('chat')
        self.notice = 'Fusion agent en file · ' + ', '.join(f"#{pr['number']}" for pr in prs)

    def _save_ideas_fields(self, *, enabled=None):
        raw_max = (self.ideas_max.text if self.ideas_max else '').strip()
        max_ideas = int(raw_max) if raw_max else None
        guidance = self.ideas_guidance.text if self.ideas_guidance else ''
        return self.desk.save_ideas_policy(enabled=enabled, max_ideas=max_ideas, guidance=guidance)

    def save_ideas(self):
        try:
            cfg = self._save_ideas_fields()
        except (FactoryError, ValueError) as exc:
            self.notice = str(exc)
            return
        self.show('ideas')
        self.notice = f"Enregistré · {'activé' if cfg['enabled'] else 'désactivé'} · max {cfg['max_ideas']}"

    def toggle_ideas(self):
        try:
            cfg = self._save_ideas_fields(enabled=not self.ideas_enabled)
        except (FactoryError, ValueError) as exc:
            self.notice = str(exc)
            return
        self.show('ideas')
        self.notice = f"Idées agent {'activées' if cfg['enabled'] else 'désactivées'} pour {cfg['project']}"

    def generate_ideas(self):
        try:
            cfg = self._save_ideas_fields()
            self.desk.start_ideas()
        except (FactoryError, ValueError, OSError) as exc:
            self.notice = str(exc)
            return
        self.show('chat')
        self.notice = f"Génération d’idées lancée pour {cfg['project']}"

    def toggle_unblock(self):
        try:
            cfg = self.desk.save_unblock_policy(enabled=not self.unblock_enabled)
        except (FactoryError, ValueError) as exc:
            self.notice = str(exc)
            return
        self.show('unblock')
        self.notice = f"Débloqueur {'activé' if cfg['enabled'] else 'désactivé'}"

    def toggle_unblock_sf_fix(self):
        try:
            cfg = self.desk.save_unblock_policy(auto_fix_sf=not self.unblock_auto_fix)
        except (FactoryError, ValueError) as exc:
            self.notice = str(exc)
            return
        self.show('unblock')
        self.notice = f"Auto-fix SoftwareFactory {'activé' if cfg['auto_fix_sf'] else 'désactivé'}"

    def run_unblock_now(self):
        try:
            target = self.desk.start_unblock()
        except (FactoryError, OSError) as exc:
            self.notice = str(exc)
            return
        self.show('chat')
        self.notice = f'Débloqueur lancé ({target[:8]})' if target else 'Débloqueur lancé sur la file bloquée'

    def save_allocation(self):
        try:
            cfg = self.desk.save_allocation(
                tasks=(self.alloc_tasks.text if self.alloc_tasks else '').strip(),
                tasks_per_project=(self.alloc_per_project.text if self.alloc_per_project else '').strip(),
                workers=(self.alloc_workers.text if self.alloc_workers else '').strip(),
                unblockers=(self.alloc_unblockers.text if self.alloc_unblockers else '').strip(),
                dispatch=True,
            )
        except (FactoryError, ValueError, OSError) as exc:
            self.notice = str(exc)
            return
        self.update()
        self.show('allocation')
        self.notice = f'Enregistré · {allocation.format_summary(cfg)}'

    def toggle_project_pause(self):
        st = self.desk.pause_status()
        proj_paused = any(k.casefold() == self.desk.project.casefold() for k in st['projects'])
        try:
            if proj_paused:
                self.desk.unpause_project()
                msg = f'Projet {self.desk.project} repris'
            else:
                res = self.desk.pause_project()
                stopped = len(res.get('paused_jobs') or []) + len(res.get('stopped_pids') or [])
                suffix = f' · {stopped} arrêt(s)' if stopped else ''
                msg = f'Projet {self.desk.project} mis en pause{suffix}'
        except (FactoryError, OSError) as exc:
            self.notice = str(exc)
            return
        self.update()
        self.show('pause')
        self.notice = msg

    def toggle_global_pause(self):
        st = self.desk.pause_status()
        try:
            if st['paused_all']:
                self.desk.unpause_all()
                msg = 'Pause globale levée'
            else:
                self.desk.pause_all()
                msg = 'SoftwareFactory mis en pause globale'
        except (FactoryError, OSError) as exc:
            self.notice = str(exc)
            return
        self.update()
        self.show('pause')
        self.notice = msg

    def toggle_service(self):
        svc = self.desk.service_status()
        try:
            if svc.get('loaded'):
                res = self.desk.stop_service()
                stopped = len(res.get('stopped_pids') or [])
                suffix = f' · {stopped} processus arrêté(s)' if stopped else ''
                msg = f'Service SoftwareFactory arrêté{suffix}'
            else:
                self.desk.launch_service()
                msg = 'Service SoftwareFactory démarré'
        except (FactoryError, OSError) as exc:
            self.notice = str(exc)
            return
        self.update()
        self.show('pause')
        self.notice = msg

    def toggle_project_auto_merge(self):
        st = self.desk.auto_merge_status()
        proj_on = any(k.casefold() == self.desk.project.casefold() for k in st['projects'])
        try:
            if proj_on:
                self.desk.disable_auto_merge_project()
                msg = f'Auto-merge désactivé pour {self.desk.project}'
            else:
                self.desk.enable_auto_merge_project()
                msg = f'Auto-merge activé pour {self.desk.project}'
        except (FactoryError, OSError) as exc:
            self.notice = str(exc)
            return
        self.update()
        self.show('auto-merge')
        self.notice = msg

    def toggle_global_auto_merge(self):
        st = self.desk.auto_merge_status()
        try:
            if st['enabled_all']:
                self.desk.disable_auto_merge_all()
                msg = 'Auto-merge global désactivé'
            else:
                self.desk.enable_auto_merge_all()
                msg = 'Auto-merge activé globalement'
        except (FactoryError, OSError) as exc:
            self.notice = str(exc)
            return
        self.update()
        self.show('auto-merge')
        self.notice = msg

    def _run_slash_command(self, command, draft):
        commands = {
            '/settings': 'settings',
            '/agents': 'agents',
            '/demandes': 'jobs',
            '/projet': 'projects' if self.desk.projects else 'project-name',
            '/new': 'chat',
            '/reprendre': 'chat',
            '/qa': 'chat',
            '/ideas': 'ideas',
            '/unblock': 'unblock',
            '/pause': 'pause',
            '/auto-merge': 'auto-merge',
            '/allocation': 'allocation',
        }
        if command not in commands:
            self.notice = 'Commandes · ' + ' · '.join([*commands, '/merge-agent N…', '/modifier [#PR] <consigne>', '/bug <description>'])
            return
        notice = ''
        if command == '/new':
            self.desk.job = None
        elif command == '/reprendre':
            self.desk.resume()
        elif command == '/qa':
            self.desk.start_qa()
            notice = self.desk.qa_summary()
        self.editor.text = draft
        self.editor.buffer.cursor_position = len(draft)
        self.update()
        self.show(commands[command])
        if notice:
            self.notice = notice

    def send(self):
        if self._slash_visible():
            self._activate_slash_selection()
            return
        text = self.editor.text
        draft, _, command = text.rpartition('\n')
        try:
            if command.split()[:1] == ['/merge-agent']:
                _, *numbers = command.split()
                numbers = list(dict.fromkeys(n.lstrip('#') for n in numbers))
                if not numbers:
                    self._show_merge_hint()
                    return
                if not self.desk.slug:
                    raise FactoryError('Aucun dépôt GitHub associé à ce projet.')
                self.desk.prs = pull_inbox.list_open(self.desk.repo, self.desk.slug)
                available = {str(pr['number']): pr for pr in self.desk.prs}
                if any(n not in available for n in numbers):
                    raise FactoryError(
                        'Indiquer les numéros de PR ouvertes du projet, par exemple /merge-agent 2 3.'
                    )
                self.prepare_batch([available[n] for n in numbers], 'agent')
                if self.page == 'confirm':
                    self.editor.text = draft
                    self.editor.buffer.cursor_position = len(draft)
            elif command.split()[:1] == ['/modifier']:
                note = command.strip()[len('/modifier'):].strip()
                job_id, _ = self.desk.revise(note)
                self.editor.text = draft
                self.editor.buffer.cursor_position = len(draft)
                self.update()
                self.show('chat')
                self.notice = f'Modification enregistrée ({job_id[:8]}) · correction lancée'
            elif command.split()[:1] == ['/bug']:
                description = command.strip()[len('/bug'):].strip()
                bug = self.desk.report_bug(description)
                self.editor.text = draft
                self.editor.buffer.cursor_position = len(draft)
                self.update()
                self.show('chat')
                self.notice = f"Bug {bug['id']} enregistré · correction lancée"
            elif command.split()[:1] == ['/stop']:
                res = self.desk.stop_service()
                stopped = len(res.get('stopped_pids') or [])
                suffix = f' · {stopped} processus arrêté(s)' if stopped else ''
                self.editor.text = draft
                self.editor.buffer.cursor_position = len(draft)
                self.update()
                self.show('chat')
                self.notice = f'Service SoftwareFactory arrêté{suffix}'
            elif command.split()[:1] == ['/launch']:
                self.desk.launch_service()
                self.editor.text = draft
                self.editor.buffer.cursor_position = len(draft)
                self.update()
                self.show('chat')
                self.notice = 'Service SoftwareFactory démarré'
            elif command.split()[:1] == ['/pause'] and len(command.split()) > 1:
                tokens = command.split()[1:]
                mode = tokens[0].casefold()
                reason = ' '.join(tokens[1:]).strip()
                if mode in ('on', 'oui', '1'):
                    self.desk.pause_project(reason=reason)
                    msg = f'Projet {self.desk.project} mis en pause'
                elif mode in ('off', 'non', '0'):
                    self.desk.unpause_project()
                    msg = f'Projet {self.desk.project} repris'
                elif mode in ('all', 'global'):
                    self.desk.pause_all(reason=reason)
                    msg = 'SoftwareFactory mis en pause globale'
                else:
                    self.desk.pause_project(reason=' '.join(tokens).strip())
                    msg = f'Projet {self.desk.project} mis en pause'
                self.editor.text = draft
                self.editor.buffer.cursor_position = len(draft)
                self.update()
                self.show('chat')
                self.notice = msg
            elif command.split()[:1] == ['/auto-merge'] and len(command.split()) > 1:
                mode = command.split()[1].casefold()
                if mode in ('on', 'oui', '1'):
                    self.desk.enable_auto_merge_project()
                    msg = f'Auto-merge activé pour {self.desk.project}'
                elif mode in ('off', 'non', '0'):
                    self.desk.disable_auto_merge_project()
                    msg = f'Auto-merge désactivé pour {self.desk.project}'
                elif mode in ('all', 'global'):
                    self.desk.enable_auto_merge_all()
                    msg = 'Auto-merge activé globalement'
                else:
                    raise FactoryError('Usage : /auto-merge [on|off|all]')
                self.editor.text = draft
                self.editor.buffer.cursor_position = len(draft)
                self.update()
                self.show('chat')
                self.notice = msg
            elif command.split()[:1] == ['/full-auto']:
                tokens = command.split()[1:]
                mode = tokens[0].casefold() if tokens else ('off' if self.desk.is_full_auto() else 'on')
                if mode in ('on', 'oui', '1'):
                    self.desk.enable_full_auto_project()
                    msg = f'Full-auto activé pour {self.desk.project} (branche {self.desk.target_branch()})'
                elif mode in ('off', 'non', '0'):
                    self.desk.disable_full_auto_project()
                    msg = f'Full-auto désactivé pour {self.desk.project}'
                else:
                    raise FactoryError('Usage : /full-auto [on|off]')
                self.editor.text = draft
                self.editor.buffer.cursor_position = len(draft)
                self.update()
                self.show('chat')
                self.notice = msg
            elif command.split()[:1] == ['/branche']:
                tokens = command.split()[1:]
                if not tokens:
                    msg = f'Branche cible actuelle pour {self.desk.project} : {self.desk.target_branch()} (ex. /branche sf)'
                else:
                    res = self.desk.set_target_branch(tokens[0])
                    created = ' (créée depuis dev)' if res.get('created') else ''
                    msg = f"Branche cible de {self.desk.project} : {res['branch']}{created}"
                self.editor.text = draft
                self.editor.buffer.cursor_position = len(draft)
                self.update()
                self.show('chat')
                self.notice = msg
            elif command.split()[:1] == ['/reprendre']:
                note = command.strip()[len('/reprendre'):].strip()
                self.desk.resume(note)
                self.editor.text = draft
                self.editor.buffer.cursor_position = len(draft)
                self.update()
                self.show('chat')
            elif command.startswith('/'):
                self._run_slash_command(command.strip(), draft)
            elif text.strip():
                self.desk.message(text.strip())
                self.editor.text = ''
                self.notice = (
                    f'Demande enregistrée (projet {self.desk.project} en pause)'
                    if self.desk.is_paused()
                    else ''
                )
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
            previous = {r['number']: (r['state'], r['detail']) for r in self.desk.queue}
            queue = merge_queue.entries(self.desk.store, self.desk.slug)
            if queue != self.desk.queue:
                self.desk.queue = queue
                for row in queue:
                    if previous.get(row['number']) != (row['state'], row['detail']) and row['state'] in ('merged', 'blocked'):
                        self.notice = f"#{row['number']} · {QUEUE_STATES[row['state']]} · {row['detail'] or row['title']}"
        self.activity = project_activity(self.desk)
        if self.page == 'agents' and self.known_logs != self.desk.agent_files():
            self.show('agents')
        if self.page == 'output':
            text = agent_text(self.selected_log)
            if self.output.text != text:
                self.output.text = text
                self.output.buffer.cursor_position = len(text)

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

        with modified_keys(self.app.output):
            self.app.run(pre_run=start)
        return 0
