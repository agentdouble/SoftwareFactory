from contextlib import contextmanager

from prompt_toolkit.filters import has_focus
from prompt_toolkit.output.vt100 import Vt100_Output


def message_keys(keys, editor, send):
    focused = has_focus(editor)

    @keys.add('enter', filter=focused, eager=True)
    def enter(event):
        if event.key_sequence[-1].data == '\x1b[27;2;13~':
            event.current_buffer.insert_text('\n')
        else:
            send()

    @keys.add('escape', '[', '1', '3', ';', '2', 'u', filter=focused)
    @keys.add('escape', 'enter', filter=focused)
    @keys.add('c-j', filter=focused)
    def newline(event):
        event.current_buffer.insert_text('\n')


@contextmanager
def modified_keys(output):
    if not isinstance(output, Vt100_Output):
        yield
        return
    output.write_raw('\x1b[>4;1m')
    output.flush()
    try:
        yield
    finally:
        output.write_raw('\x1b[>4m')
        output.flush()
