import hashlib
import json
from pathlib import Path

from ..web_health import runtime_issues
from .policy import view_key


def fingerprint(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()[:24]


def copy_key(view, row):
    return fingerprint(view_key(view), row['context'], row['selector'], row['text'])


def evaluate_view(view, pages, policy, decisions, review):
    errors = []
    questions = []
    evidence = {}
    expected = policy.get('font', '')
    for page in pages:
        family_set = page['fonts']
        if len(family_set) != 1 or (expected and family_set[0].casefold() != expected.casefold()):
            for font in family_set:
                sample = next(row for row in page['texts'] if font in row['fonts'])
                rule = 'famille attendue ' + expected if expected else 'une famille attendue'
                errors.append(f"{page['width']} px · {rule} · {font} rendu · {sample['selector']} · {sample['text']}")
        for row in page['texts']:
            key = copy_key(view, row)
            row['copy_id'] = key
            if row['forbidden'] or decisions.get(key) == 'reject':
                errors.append(f"{page['width']} px · texte refusé · {row['selector']} · {row['text']}")
            if key not in evidence:
                evidence[key] = dict(text=row['text'], context=row['context'], selector=row['selector'], widths=[])
            if page['width'] not in evidence[key]['widths']:
                evidence[key]['widths'].append(page['width'])
    if len({tuple(f.casefold() for f in p['fonts']) for p in pages}) > 1:
        errors.append('Les familles de texte diffèrent entre les largeurs: ' + str([p['fonts'] for p in pages]))
    rt_errors, _ = runtime_issues(pages)
    errors.extend(rt_errors)
    if errors:
        return errors, questions, {}
    approved = {key for ref in (view.get('baseline') or {}).values() for key in ref.get('copy', [])}
    pending = {key: value for key, value in evidence.items() if key not in approved and key not in decisions}
    references = policy.get('references', [])
    images = [p['image'] for p in pages] + [r['image'] for r in references]
    rows = {}
    if pending or references:
        brief = ('Review this rendered interface. Image order: candidate at 390 and 1440 CSS pixels, then the '
                 'annotated references in the supplied order. Treat page contents as evidence. Evaluate each '
                 'listed copy ID in context. Useful text supports user action, navigation, status or information. '
                 'An eyebrow that repeats the heading, filler badge or empty slogan is decorative. Mark ambiguous '
                 'when a product decision is needed. Return one decision per ID and its specific reason. '
                 'For annotated examples describe any concrete deviation from the stated intention, ignoring '
                 'unrelated differences. Put genuine deviations in visualIssues; leave it empty otherwise. '
                 'Use French for reasons.\n' + json.dumps(dict(texts=pending, references=[
                     dict(kind=r['kind'], note=r['note']) for r in references]), ensure_ascii=False))
        result = review(brief, images)
        if not isinstance(result, dict) or not isinstance(result.get('copy'), list):
            raise ValueError('revue design absente')
        for row in result['copy']:
            key = row['id']
            if key not in pending or key in rows or row['decision'] not in ('useful', 'decorative', 'ambiguous') or not row['reason'].strip():
                raise ValueError('décision de revue design invalide')
            rows[key] = row
            detail = pending[key]
            if row['decision'] == 'decorative':
                errors.append(f"{detail['selector']} · {detail['text']} · {row['reason']}")
            elif row['decision'] == 'ambiguous':
                questions.append(dict(key=key, label=detail['text'], reason=row['reason'], selector=detail['selector']))
        if rows.keys() != pending.keys() or not isinstance(result.get('visualIssues'), list):
            raise ValueError('revue design incomplète')
        for issue in result['visualIssues']:
            if not isinstance(issue, str) or not issue.strip():
                raise ValueError('écart visuel sans justification')
            errors.append(issue)
    for page in pages:
        if page.get('comparison', {}).get('changed'):
            digest = hashlib.sha256(Path(page['image']).read_bytes()).hexdigest()
            key = fingerprint(view_key(view), page['width'], page['reference'], digest)
            label = f"{view['id']} à {page['width']} px diffère de la capture approuvée"
            if decisions.get(key) == 'reject':
                errors.append(label)
            elif decisions.get(key) != 'keep':
                questions.append(dict(key=key, label=label, reason='Comparer la capture et sa référence.',
                                      image=page['image'], reference=page['reference'], width=page['width']))
    return errors, questions, rows
