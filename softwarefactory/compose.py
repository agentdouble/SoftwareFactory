from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.bindings.focus import focus_next, focus_previous
from prompt_toolkit.layout import ConditionalContainer, Dimension, HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.containers import VerticalAlign
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import Box, Button, Frame, Label, RadioList, TextArea

from .storage import FactoryError


STYLE = Style.from_dict({
    'brand': 'bold',
    'frame.border': 'ansicyan',
    'frame.label': 'bold',
    'button': 'bg:ansicyan fg:ansiblack bold',
    'button.focused': 'bg:ansiwhite fg:ansiblack bold',
    'error': 'ansired bold',
    'field': 'underline',
})


def compose(profiles, accept, *, default_name='', branch='', question=''):
    selected = next(iter(profiles), default_name)
    title = 'Ta réponse' if question else 'Nouvelle demande'
    editor = TextArea(multiline=True, wrap_lines=True, focus_on_click=True,
                      height=Dimension(min=2, preferred=5, max=8))
    error = Label('', style='class:error')
    project_field = None
    choices = None
    header = [('class:brand', 'SoftwareFactory')]
    fields = []
    if not profiles:
        if branch:
            header.append(('', '  /  ' + branch))
        project_field = TextArea(text=default_name, multiline=False, focus_on_click=True, style='class:field')
        fields.append(VSplit([Label('Projet', dont_extend_width=True), project_field], padding=1))
    elif len(profiles) == 1:
        header.append(('', f'  /  {selected} · {profiles[selected]}'))
    else:
        choices = RadioList([(name, f'{name} · {target}') for name, target in profiles.items()],
                            select_on_focus=True)
        fields.append(Frame(choices, title='Projet', height=Dimension(min=3, max=5)))
    if question:
        fields.append(Label(question))

    def clear_error(_):
        error.text = ''

    editor.buffer.on_text_changed += clear_error
    if project_field:
        project_field.buffer.on_text_changed += clear_error

    def send():
        app = get_app()
        if app.is_done:
            return
        text = editor.text.strip()
        if not text:
            error.text = 'Saisis une réponse.' if question else 'Saisis une demande.'
            app.layout.focus(editor)
            return
        name = selected
        if project_field:
            name = project_field.text.strip()
        elif choices:
            name = choices.current_value
        try:
            result = accept(name, text)
        except FactoryError as exc:
            error.text = str(exc)
            app.layout.focus(project_field or editor)
            return
        app.exit(result=result)

    button = Button('Valider', handler=send, left_symbol='[', right_symbol=']')
    keys = KeyBindings()
    keys.add('tab')(focus_next)
    keys.add('s-tab')(focus_previous)

    @keys.add('c-s')
    def submit(event):
        send()

    @keys.add('c-c', eager=True)
    def cancel(event):
        event.app.exit()

    body = HSplit([
        Label(header),
        *fields,
        Frame(editor, title=title),
        ConditionalContainer(error, Condition(lambda: bool(error.text))),
        VSplit([button, Window()], padding=1),
        Label('Ctrl+S pour valider · Ctrl+C pour quitter'),
    ], align=VerticalAlign.TOP)
    layout = Layout(Box(body, padding=0, padding_left=1, padding_right=1), focused_element=editor)
    return Application(layout=layout, key_bindings=keys, style=STYLE, mouse_support=True,
                       full_screen=True).run()
