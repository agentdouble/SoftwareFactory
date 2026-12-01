import hashlib
import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from .agents import Codex
from . import agy_profile
from .agy import Agy, Agy2
from .claude import Claude
from .storage import FactoryError

ADAPTERS = {'codex': Codex, 'claude': Claude, 'agy': Agy, 'agy2': Agy2}
AGY_PROVIDERS = frozenset({'agy', 'agy2'})
LABELS = {'codex': 'Codex', 'claude': 'Claude Code', 'agy': 'Antigravity (agy)', 'agy2': 'Antigravity 2 (agy2)'}
SHORT_LABELS = {'codex': 'Codex', 'claude': 'Claude', 'agy': 'Agy', 'agy2': 'Agy2'}
COMMON_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
EFFORTS = {'codex': (*COMMON_EFFORTS, 'ultra'), 'claude': COMMON_EFFORTS, 'agy': COMMON_EFFORTS, 'agy2': COMMON_EFFORTS}

ROLES = ('coordinator', 'worker', 'reviewer', 'bug-hunter', 'ideator', 'merger', 'unblocker')
ROLE_LABELS = {
    'coordinator': 'Coordinateur',
    'worker': 'Builder',
    'reviewer': 'Reviewer',
    'bug-hunter': 'Chasseur de bugs',
    'ideator': 'Idées',
    'merger': 'Mergeur',
    'unblocker': 'Débloqueur',
}
ROLE_SHORT_LABELS = {
    'coordinator': 'Coord',
    'worker': 'Builder',
    'reviewer': 'Rev',
    'bug-hunter': 'Bugs',
    'ideator': 'Idées',
    'merger': 'Merge',
    'unblocker': 'Débloq',
}
ROLE_GROUPS = {
    'coordinator': 'coordinator',
    'coordinator-repair': 'coordinator',
    'conversation': 'coordinator',
    'worker': 'worker',
    'reviewer': 'reviewer',
    'reviewer-repair': 'reviewer',
    'design-reviewer': 'reviewer',
    'diagnostician': 'reviewer',
    'revision-router': 'reviewer',
    'screenshot-locator': 'reviewer',
    'bug-hunter': 'bug-hunter',
    'qa-auditor': 'bug-hunter',
    'ideator': 'ideator',
    'idea-refiner': 'ideator',
    'merger': 'merger',
    'merge-reviewer': 'merger',
    'merge-resolver': 'merger',
    'unblocker': 'unblocker',
    'unblocker-fixer': 'unblocker',
}
ROLE_FALLBACKS = {
    'bug-hunter': 'reviewer',
    'ideator': 'coordinator',
    'merger': 'reviewer',
    'unblocker': 'coordinator',
}
CLAUDE_MODELS = (
    ('opus', 'Opus'),
    ('sonnet', 'Sonnet'),
    ('haiku', 'Haiku'),
)
_UNSET = object()


def role_group(role):
    if role is None:
        return None
    return ROLE_GROUPS.get(role, 'coordinator')


def validate_role(role):
    if role not in ROLES:
        raise FactoryError(f'Rôle inconnu : {role}')


def normalize_model(model):
    if model is None:
        return None
    if not isinstance(model, str):
        raise FactoryError('Modèle invalide')
    cleaned = model.strip()
    if not cleaned:
        return None
    if cleaned.startswith('-') or any(c.isspace() or not c.isprintable() for c in cleaned):
        raise FactoryError(f'Modèle invalide : {model!r}')
    return cleaned


def validate(provider, effort, model=None):
    if provider not in ADAPTERS:
        raise FactoryError(f'Moteur inconnu : {provider}')
    if effort not in EFFORTS[provider]:
        raise FactoryError(f'Effort inconnu pour {LABELS[provider]} : {effort}')
    normalize_model(model)


def _raw_settings(store):
    with store.connection() as db:
        return dict(
            db.execute(
                "SELECT key,value FROM settings WHERE key='provider' "
                "OR key LIKE 'effort:%' OR key LIKE 'model:%' OR key LIKE 'role:%'"
            )
        )


def preferences(store):
    values = _raw_settings(store)
    return values.get('provider', 'codex'), {name: values.get('effort:' + name, 'high') for name in ADAPTERS}


def provider_models(store):
    values = _raw_settings(store)
    return {name: normalize_model(values.get('model:' + name)) for name in ADAPTERS}


def role_preferences(store):
    values = _raw_settings(store)
    default_provider = values.get('provider', 'codex')
    result = {}
    for role in ROLES:
        raw = values.get('role:' + role)
        if raw:
            entry = json.loads(raw)
            provider = entry.get('provider', default_provider)
            effort = entry.get('effort', values.get('effort:' + provider, 'high'))
            model = normalize_model(entry.get('model'))
        elif role in ROLE_FALLBACKS and ROLE_FALLBACKS[role] in result:
            fallback = result[ROLE_FALLBACKS[role]]
            provider = fallback['provider']
            effort = fallback['effort']
            model = fallback['model']
        else:
            provider = default_provider
            effort = values.get('effort:' + provider, 'high')
            model = normalize_model(values.get('model:' + provider))
        validate(provider, effort, model)
        result[role] = {'provider': provider, 'effort': effort, 'model': model}
    return result


def role_config(store, role):
    group = role_group(role) or 'coordinator'
    return role_preferences(store)[group]


def current(store):
    return role_config(store, 'coordinator')['provider']


KEY_ROLES_UPDATED_AT = 'roles_updated_at'


def roles_signature(store):
    payload = json.dumps(role_preferences(store), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]


def roles_updated_at(store):
    with store.connection() as db:
        row = db.execute('SELECT value FROM settings WHERE key=?', (KEY_ROLES_UPDATED_AT,)).fetchone()
    return row['value'] if row else None


def select(store, provider, effort=None, model=_UNSET, *, role=None):
    if role is not None:
        validate_role(role)
    if provider not in ADAPTERS:
        raise FactoryError(f'Moteur inconnu : {provider}')
    _, efforts = preferences(store)
    models = provider_models(store)
    now_iso = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    if role is None:
        resolved_effort = efforts[provider] if effort is None else effort
        resolved_model = models[provider] if model is _UNSET else normalize_model(model)
        validate(provider, resolved_effort, resolved_model)
        with store.connection() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES ('provider',?)", (provider,))
            if effort is not None:
                db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', ('effort:' + provider, resolved_effort))
            if model is not _UNSET:
                if resolved_model is None:
                    db.execute('DELETE FROM settings WHERE key=?', ('model:' + provider,))
                else:
                    db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', ('model:' + provider, resolved_model))
            db.execute("DELETE FROM settings WHERE key LIKE 'role:%'")
            db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (KEY_ROLES_UPDATED_AT, now_iso))
        return
    existing = role_preferences(store)[role]
    resolved_effort = (
        (existing['effort'] if existing['provider'] == provider else efforts[provider])
        if effort is None
        else effort
    )
    resolved_model = (
        (existing['model'] if existing['provider'] == provider else models[provider])
        if model is _UNSET
        else normalize_model(model)
    )
    validate(provider, resolved_effort, resolved_model)
    payload = json.dumps({'provider': provider, 'effort': resolved_effort, 'model': resolved_model})
    with store.connection() as db:
        db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', ('role:' + role, payload))
        db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (KEY_ROLES_UPDATED_AT, now_iso))


def profile_for(store, profile):
    saved = role_preferences(store)
    project_model = normalize_model(profile.get('model'))
    project_provider = profile.get('model_provider', 'codex')
    roles = {}
    for role in ROLES:
        cfg = dict(saved[role])
        if cfg['model'] is None and project_provider == cfg['provider']:
            cfg['model'] = project_model
        roles[role] = cfg
    coordinator = roles['coordinator']
    return dict(
        profile,
        provider=coordinator['provider'],
        model=coordinator['model'],
        effort=coordinator['effort'],
        roles=roles,
    )


_AGY_EFFORT_FAMILIES = {
    'gemini-4-neon': ('low', 'medium', 'high', 'xhigh'),
    'gemini-4-hydrogen': ('low', 'medium', 'high', 'xhigh'),
    'gemini-4-carbon': ('low', 'medium', 'high'),
    'gemini-4-argon': ('low', 'medium', 'high'),
    'gemini-3.8-flash': ('low', 'medium', 'high'),
    'claude-opus-5-5': ('low', 'medium', 'high'),
    'claude-sonnet-5-5': ('low', 'medium', 'high'),
}
_AGY_MODEL_TIER_RE = re.compile(r'^(?P<base>.+)-(?P<tier>minimal|low|medium|high|xhigh|max)$', re.IGNORECASE)

LIGHT_ROLE_EFFORTS = {
    'coordinator-repair': 'low',
    'reviewer-repair': 'low',
    'revision-router': 'low',
    'screenshot-locator': 'low',
    'diagnostician': 'medium',
}


def effective_effort(provider, model, effort):
    if provider in AGY_PROVIDERS and model:
        match = _AGY_MODEL_TIER_RE.match(model)
        if match:
            tier = match.group('tier').lower()
            if tier in EFFORTS.get(provider, COMMON_EFFORTS):
                return tier
    return effort


def resolve_model_for_effort(provider, model, effort_override, *, role=None):
    if not effort_override or not model:
        return model
    if provider == 'claude' and role in LIGHT_ROLE_EFFORTS:
        low_model = str(model).strip().lower()
        if low_model == 'opus' or low_model.startswith('claude-opus'):
            return 'sonnet'
        return model
    if provider not in AGY_PROVIDERS:
        return model
    match = _AGY_MODEL_TIER_RE.match(model)
    if not match:
        return model
    base_raw = match.group('base')
    tiers = _AGY_EFFORT_FAMILIES.get(base_raw.lower())
    if not tiers:
        return model
    target = str(effort_override).lower()
    if target in tiers:
        return f'{base_raw}-{target}'
    if target in ('xhigh', 'max') and 'high' in tiers:
        return f'{base_raw}-high'
    return model


def for_role(profile, role=None, *, effort_override=None):
    base_provider = profile.get('provider', 'codex')
    base_effort = profile.get('effort', 'high')
    base_model = normalize_model(profile.get('model'))
    group = role_group(role)
    roles = profile.get('roles')
    entry = roles.get(group) if isinstance(roles, dict) and group else None
    if entry is None and group in ROLE_FALLBACKS and isinstance(roles, dict):
        entry = roles.get(ROLE_FALLBACKS[group])
    if isinstance(entry, dict):
        provider = entry.get('provider', base_provider)
        effort = entry.get('effort', base_effort)
        model = (
            normalize_model(entry['model'])
            if 'model' in entry
            else (base_model if provider == base_provider else None)
        )
    else:
        provider, effort, model = base_provider, base_effort, base_model
    if effort_override:
        effort = effort_override
        model = resolve_model_for_effort(provider, model, effort_override, role=role)
    validate(provider, effort, model)
    return {'provider': provider, 'effort': effort, 'model': model}


def escalate_effort(provider, effort, *, model=None):
    current_effort = effective_effort(provider, model, effort)
    step_up = {'low': 'medium', 'medium': 'high'}
    candidate = step_up.get(current_effort, current_effort)
    allowed = EFFORTS.get(provider, COMMON_EFFORTS)
    return candidate if candidate in allowed else current_effort


def adapter(profile, role=None, *, effort_override=None):
    config = for_role(profile, role, effort_override=effort_override)
    effort = effort_override or config['effort']
    validate(config['provider'], effort, config['model'])
    return ADAPTERS[config['provider']](effort)


def format_config(config):
    return f"{LABELS[config['provider']]} · {config['effort']} · {config['model'] or 'défaut'}"


def header_summary(roles):
    first = roles['coordinator']
    present = [role for role in ROLES if role in roles]
    if all(roles[role] == first for role in present):
        return f"{LABELS[first['provider']]} · {first['model']}" if first['model'] else LABELS[first['provider']]
    parts = []
    for role in present:
        fallback = ROLE_FALLBACKS.get(role)
        if fallback and fallback in roles and roles[role] == roles[fallback]:
            continue
        cfg = roles[role]
        name = SHORT_LABELS[cfg['provider']]
        if cfg['model']:
            name = f"{name} ({cfg['model']})"
        parts.append(f'{ROLE_SHORT_LABELS[role]}: {name}')
    return ' · '.join(parts)


def available_models(provider):
    if provider not in ADAPTERS:
        raise FactoryError(f'Moteur inconnu : {provider}')
    if provider == 'codex':
        return _codex_models()
    if provider == 'claude':
        return _claude_models()
    return _agy_models(agy_profile.environment() if provider == 'agy2' else None)


def _codex_models():
    path = Path.home() / '.codex' / 'models_cache.json'
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError, TypeError):
        return []
    seen = set()
    rows = []
    for item in data.get('models', []) if isinstance(data, dict) else []:
        if not isinstance(item, dict) or item.get('visibility') != 'list':
            continue
        slug = item.get('slug')
        if not isinstance(slug, str) or slug in seen:
            continue
        try:
            slug = normalize_model(slug)
        except FactoryError:
            continue
        if not slug:
            continue
        seen.add(slug)
        label = item.get('display_name') if isinstance(item.get('display_name'), str) else slug
        rows.append((slug, label))
    return rows


def _claude_models():
    rows = list(CLAUDE_MODELS)
    seen = {model_id for model_id, _ in rows}
    path = Path.home() / '.claude' / 'settings.json'
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError, TypeError):
        return rows
    configured = data.get('model') if isinstance(data, dict) else None
    if isinstance(configured, str):
        try:
            cleaned = normalize_model(configured)
        except FactoryError:
            cleaned = None
        if cleaned and cleaned not in seen:
            rows.append((cleaned, cleaned))
    return rows


def _agy_models(env=None):
    try:
        proc = subprocess.run(['agy', 'models'], capture_output=True, text=True, timeout=5, env=env)
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    seen = set()
    rows = []
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        if '\t' in line:
            slug, label = line.split('\t', 1)
        else:
            parts = line.split(None, 1)
            slug, label = parts[0], parts[1] if len(parts) > 1 else parts[0]
        try:
            slug = normalize_model(slug)
        except FactoryError:
            continue
        if not slug or slug in seen:
            continue
        seen.add(slug)
        rows.append((slug, label.strip() or slug))
    return rows
