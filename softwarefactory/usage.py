import json
import re
from collections import defaultdict
from pathlib import Path

from .storage import FactoryError

_CODEX_INT_RE = re.compile(r'^[0-9][0-9,\s\u00a0\u202f._]*$')
_DIGITS_ONLY_RE = re.compile(r'[^0-9]')


def weighted_units(input_tokens, cache_read_tokens, output_tokens, cache_creation_tokens=0):
    """Relative cost units using typical LLM pricing ratios (1x in, 1.25x cache_write, 0.1x cache_read, 5x out)."""
    return round(
        float(input_tokens)
        + 1.25 * float(cache_creation_tokens)
        + 0.1 * float(cache_read_tokens)
        + 5.0 * float(output_tokens),
        1,
    )


def _parse_int(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _parse_float(value):
    try:
        return max(0.0, float(value or 0.0))
    except (TypeError, ValueError):
        return 0.0


def parse_agent_log(log_path, provider=''):
    path = Path(log_path)
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None
    if not text.strip():
        return None

    detected_provider = str(provider or '').strip()
    model = ''
    status = 'ok'
    turns = 0
    input_tokens = 0
    output_tokens = 0
    thinking_tokens = 0
    cache_read_tokens = 0
    cache_creation_tokens = 0
    duration_seconds = 0.0
    cost_usd = 0.0
    found_usage = False

    codex_header_bars = 0
    lines = text.splitlines()
    for idx, raw in enumerate(lines):
        line = raw.strip()
        if not line:
            continue
        if line == '--------':
            codex_header_bars += 1
            continue
        if line.startswith('{'):
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if 'event' in ev:
                if not detected_provider:
                    detected_provider = 'agy'
                et = ev.get('event')
                if et == 'init':
                    init_data = ev.get('init')
                    if isinstance(init_data, dict) and init_data.get('model'):
                        model = str(init_data['model'])
                elif et == 'step_update':
                    su = ev.get('step_update')
                    if (
                        isinstance(su, dict)
                        and su.get('step_type') == 'agent_response'
                        and su.get('state') == 'DONE'
                    ):
                        turns += 1
                elif et == 'result':
                    res = ev.get('result')
                    if isinstance(res, dict):
                        status = str(res.get('status') or 'ok').lower()
                        if res.get('model'):
                            model = str(res['model'])
                        duration_seconds = _parse_float(res.get('duration_seconds'))
                        cost_usd = _parse_float(res.get('total_cost_usd') or res.get('cost_usd'))
                        usage = res.get('usage')
                        if isinstance(usage, dict):
                            input_tokens = _parse_int(usage.get('input_tokens') or usage.get('prompt_tokens'))
                            output_tokens = _parse_int(usage.get('output_tokens') or usage.get('completion_tokens'))
                            thinking_tokens = _parse_int(
                                usage.get('thinking_tokens')
                                or usage.get('thoughts_tokens')
                                or usage.get('reasoning_tokens')
                            )
                            cache_read_tokens = _parse_int(
                                usage.get('cache_read_tokens')
                                or usage.get('cache_read_input_tokens')
                                or usage.get('cached_tokens')
                            )
                            cache_creation_tokens = _parse_int(
                                usage.get('cache_creation_input_tokens') or usage.get('cache_write_tokens')
                            )
                            found_usage = True
            elif 'type' in ev:
                t = ev.get('type')
                if t == 'system' and ev.get('subtype') == 'init':
                    if not detected_provider:
                        detected_provider = 'claude'
                    if ev.get('model'):
                        model = str(ev['model'])
                elif t == 'assistant':
                    if not detected_provider:
                        detected_provider = 'claude'
                    turns += 1
                elif t == 'result':
                    if not detected_provider:
                        detected_provider = 'claude'
                    status = 'error' if ev.get('is_error') else str(ev.get('subtype') or 'success').lower()
                    cost_usd = _parse_float(ev.get('total_cost_usd'))
                    duration_seconds = _parse_float(ev.get('duration_ms')) / 1000.0
                    turns = _parse_int(ev.get('num_turns')) or turns
                    mu = ev.get('modelUsage')
                    if isinstance(mu, dict) and mu and not model:
                        model = ','.join(str(k) for k in mu.keys())
                    usage = ev.get('usage')
                    if isinstance(usage, dict):
                        input_tokens = _parse_int(usage.get('input_tokens'))
                        output_tokens = _parse_int(usage.get('output_tokens'))
                        details = usage.get('output_tokens_details')
                        if isinstance(details, dict):
                            thinking_tokens = _parse_int(details.get('thinking_tokens'))
                        cache_read_tokens = _parse_int(usage.get('cache_read_input_tokens'))
                        cache_creation_tokens = _parse_int(usage.get('cache_creation_input_tokens'))
                        found_usage = True
        else:
            if line.startswith('model: ') and codex_header_bars < 2 and not model:
                if not detected_provider:
                    detected_provider = 'codex'
                candidate_model = line.split(':', 1)[1].strip()
                if candidate_model and not any(c in candidate_model for c in (',', ';', '(', ')')):
                    model = candidate_model
            elif line == 'tokens used' and idx + 1 < len(lines):
                raw_num = lines[idx + 1].strip()
                if _CODEX_INT_RE.match(raw_num):
                    if not detected_provider:
                        detected_provider = 'codex'
                    input_tokens = _parse_int(_DIGITS_ONLY_RE.sub('', raw_num))
                    found_usage = True

    if not found_usage and cost_usd <= 0 and duration_seconds <= 0 and turns <= 0:
        return None
    return {
        'provider': detected_provider,
        'model': model,
        'status': status,
        'turns': turns,
        'input_tokens': input_tokens,
        'output_tokens': output_tokens,
        'thinking_tokens': thinking_tokens,
        'cache_read_tokens': cache_read_tokens,
        'cache_creation_tokens': cache_creation_tokens,
        'duration_seconds': round(duration_seconds, 3),
        'cost_usd': round(cost_usd, 6),
    }


def record_from_log(
    store,
    log_path,
    *,
    scope='job',
    job_id='',
    project='',
    role='',
    task='',
    provider='',
    model='',
    effort='',
    status='',
):
    if store is None:
        return None
    parsed = parse_agent_log(log_path, provider=provider)
    if parsed is None:
        return None
    final_provider = str(provider or parsed['provider'] or '').strip()
    final_model = str(parsed['model'] or model or '').strip()
    final_status = str(status or parsed['status'] or 'ok').strip()
    try:
        with store.connection() as db:
            db.execute(
                """INSERT INTO agent_usage(
                       scope, job_id, project, role, task, provider, model, effort, status,
                       turns, input_tokens, output_tokens, thinking_tokens,
                       cache_read_tokens, cache_creation_tokens, duration_seconds, cost_usd
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    str(scope or 'job'),
                    str(job_id or ''),
                    str(project or ''),
                    str(role or ''),
                    str(task or ''),
                    final_provider,
                    final_model,
                    str(effort or ''),
                    final_status,
                    int(parsed['turns']),
                    int(parsed['input_tokens']),
                    int(parsed['output_tokens']),
                    int(parsed['thinking_tokens']),
                    int(parsed['cache_read_tokens']),
                    int(parsed['cache_creation_tokens']),
                    float(parsed['duration_seconds']),
                    float(parsed['cost_usd']),
                ),
            )
    except (FactoryError, OSError, Exception):
        return None
    return {
        **parsed,
        'scope': str(scope or 'job'),
        'job_id': str(job_id or ''),
        'project': str(project or ''),
        'role': str(role or ''),
        'task': str(task or ''),
        'provider': final_provider,
        'model': final_model,
        'effort': str(effort or ''),
        'status': final_status,
    }


def _empty_bucket():
    return {
        'calls': 0,
        'turns': 0,
        'input_tokens': 0,
        'output_tokens': 0,
        'thinking_tokens': 0,
        'cache_read_tokens': 0,
        'cache_creation_tokens': 0,
        'duration_seconds': 0.0,
        'cost_usd': 0.0,
        'weighted_units': 0.0,
    }


def _accumulate(bucket, row):
    in_t = int(row['input_tokens'] or 0)
    out_t = int(row['output_tokens'] or 0)
    th_t = int(row['thinking_tokens'] or 0)
    cr_t = int(row['cache_read_tokens'] or 0)
    cw_t = int(row['cache_creation_tokens'] or 0)
    bucket['calls'] += 1
    bucket['turns'] += int(row['turns'] or 0)
    bucket['input_tokens'] += in_t
    bucket['output_tokens'] += out_t
    bucket['thinking_tokens'] += th_t
    bucket['cache_read_tokens'] += cr_t
    bucket['cache_creation_tokens'] += cw_t
    bucket['duration_seconds'] = round(bucket['duration_seconds'] + float(row['duration_seconds'] or 0.0), 2)
    bucket['cost_usd'] = round(bucket['cost_usd'] + float(row['cost_usd'] or 0.0), 6)
    bucket['weighted_units'] = round(bucket['weighted_units'] + weighted_units(in_t, cr_t, out_t, cw_t), 1)


def _finalize_bucket(bucket):
    out_t = bucket['output_tokens']
    bucket['thinking_pct'] = round(100.0 * bucket['thinking_tokens'] / out_t, 1) if out_t else 0.0
    return bucket


def summary(store, *, project=None, job_id=None):
    clauses = []
    params = []
    if job_id:
        clauses.append('job_id=?')
        params.append(str(job_id))
    elif project:
        clauses.append('project=?')
        params.append(str(project))
    where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
    with store.connection() as db:
        rows = db.execute(f'SELECT * FROM agent_usage{where} ORDER BY seq', params).fetchall()

    totals = _empty_bucket()
    by_role = defaultdict(_empty_bucket)
    by_provider = defaultdict(_empty_bucket)
    for row in rows:
        _accumulate(totals, row)
        _accumulate(by_role[row['role'] or 'unknown'], row)
        _accumulate(by_provider[row['provider'] or 'unknown'], row)

    _finalize_bucket(totals)
    return {
        **totals,
        'by_role': {
            role: _finalize_bucket(bucket)
            for role, bucket in sorted(by_role.items(), key=lambda kv: -kv[1]['weighted_units'])
        },
        'by_provider': {
            prov: _finalize_bucket(bucket)
            for prov, bucket in sorted(by_provider.items(), key=lambda kv: -kv[1]['weighted_units'])
        },
    }
