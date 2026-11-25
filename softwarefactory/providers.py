from .agents import Codex
from .agy import Agy
from .claude import Claude
from .storage import FactoryError

ADAPTERS = {'codex': Codex, 'claude': Claude, 'agy': Agy}
LABELS = {'codex': 'Codex', 'claude': 'Claude Code', 'agy': 'Antigravity (agy)'}
COMMON_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
EFFORTS = {'codex': (*COMMON_EFFORTS, 'ultra'), 'claude': COMMON_EFFORTS, 'agy': COMMON_EFFORTS}


def preferences(store):
    with store.connection() as db:
        values = dict(db.execute("SELECT key,value FROM settings WHERE key='provider' OR key LIKE 'effort:%'"))
    return values.get('provider', 'codex'), {name: values.get('effort:' + name, 'high') for name in ADAPTERS}


def current(store):
    return preferences(store)[0]


def validate(provider, effort):
    if provider not in ADAPTERS:
        raise FactoryError(f'Moteur inconnu : {provider}')
    if effort not in EFFORTS[provider]:
        raise FactoryError(f'Effort inconnu pour {LABELS[provider]} : {effort}')


def select(store, provider, effort=None):
    validate(provider, 'high' if effort is None else effort)
    with store.connection() as db:
        db.execute("INSERT OR REPLACE INTO settings VALUES ('provider',?)", (provider,))
        if effort is not None:
            db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', ('effort:' + provider, effort))


def profile_for(store, profile):
    provider, efforts = preferences(store)
    model = profile.get('model') if profile.get('model_provider', 'codex') == provider else None
    return dict(profile, provider=provider, model=model, effort=efforts[provider])


def adapter(profile):
    provider = profile.get('provider', 'codex')
    effort = profile.get('effort', 'high')
    validate(provider, effort)
    return ADAPTERS[provider](effort)
