from .agents import Codex
from .claude import Claude
from .storage import FactoryError


ADAPTERS = {'codex': Codex, 'claude': Claude}
LABELS = {'codex': 'Codex', 'claude': 'Claude Code'}


def current(store):
    with store.connection() as db:
        row = db.execute("SELECT value FROM settings WHERE key='provider'").fetchone()
    return row[0] if row else 'codex'


def select(store, provider):
    if provider not in ADAPTERS:
        raise FactoryError('Choisir Codex ou Claude Code.')
    with store.connection() as db:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('provider',?)", (provider,))


def profile_for(store, profile):
    provider = current(store)
    model = profile.get('model') if profile.get('model_provider', 'codex') == provider else None
    return dict(profile, provider=provider, model=model)


def adapter(profile):
    name = profile.get('provider', 'codex')
    if name not in ADAPTERS:
        raise FactoryError(f'Moteur inconnu : {name}')
    return ADAPTERS[name]()
