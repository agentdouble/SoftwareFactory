import json
from pathlib import Path

from playwright.sync_api import Error as BrowserError

from .design.browser import capture
from .pr_previews import AutoWebUnavailable, auto_web_policy, detect_web_build, fallback_policy, frontend
from .process import git
from .storage import FactoryError


def runtime_issues(pages, *, require_content=False):
    errors = []
    findings = []
    for page in pages:
        runtime = page.get('runtime') or {}
        if not runtime:
            continue
        width = page.get('width', '?')
        view = page.get('view', 'vue')
        prefix = f'{view} ({width} px)'
        for msg in runtime.get('page_errors', []):
            text = f'{prefix} · exception JS non gérée : {msg}'
            errors.append(text)
            findings.append(dict(severity='high', category='ui-runtime', file=view,
                                 title=f'Exception JS sur {prefix}', detail=msg,
                                 reproduction=f'Ouvrir la vue {view} à {width} px'))
        for msg in runtime.get('console_errors', []):
            text = f'{prefix} · console.error : {msg}'
            errors.append(text)
            findings.append(dict(severity='high', category='ui-runtime', file=view,
                                 title=f'Erreur console sur {prefix}', detail=msg,
                                 reproduction=f'Ouvrir la vue {view} à {width} px'))
        for item in runtime.get('http_errors', []):
            detail = f"{item.get('method', 'GET')} {item.get('url', '')} → HTTP {item.get('status')}"
            errors.append(f'{prefix} · erreur HTTP : {detail}')
            findings.append(dict(severity='high', category='ui-runtime', file=view,
                                 title=f'Erreur HTTP {item.get("status")} sur {prefix}', detail=detail,
                                 reproduction=f'Ouvrir la vue {view} à {width} px'))
        for item in runtime.get('request_failures', []):
            detail = f"{item.get('method', 'GET')} {item.get('url', '')} · {item.get('error', 'échec')}"
            errors.append(f'{prefix} · requête échouée : {detail}')
            findings.append(dict(severity='high', category='ui-runtime', file=view,
                                 title=f'Requête échouée sur {prefix}', detail=detail,
                                 reproduction=f'Ouvrir la vue {view} à {width} px'))
        for msg in runtime.get('action_errors', []):
            errors.append(f'{prefix} · {msg}')
            findings.append(dict(severity='high', category='ui-runtime', file=view,
                                 title=f'Interaction échouée sur {prefix}', detail=msg,
                                 reproduction=f'Rejouer les actions de {view} à {width} px'))
        for img in runtime.get('broken_images', []):
            src = img.get('src') or '(sans src)'
            errors.append(f'{prefix} · image cassée : {src}')
            findings.append(dict(severity='medium', category='ui-runtime', file=view,
                                 title=f'Image cassée sur {prefix}', detail=src,
                                 reproduction=f'Ouvrir la vue {view} à {width} px'))
        overflow_px = runtime.get('overflow_px', 0) or 0
        if overflow_px > 1:
            offenders = ', '.join(
                f"{o.get('tag', '?')}{'#' + o['id'] if o.get('id') else ''}"
                for o in runtime.get('overflowing', [])[:3]
            )
            detail = f'+{overflow_px} px' + (f' ({offenders})' if offenders else '')
            errors.append(f'{prefix} · débordement horizontal {detail}')
            findings.append(dict(severity='high', category='ui-runtime', file=view,
                                 title=f'Débordement horizontal sur {prefix}', detail=detail,
                                 reproduction=f'Ouvrir la vue {view} à {width} px'))
        if require_content and runtime.get('has_content') is False:
            errors.append(f'{prefix} · rendu vide')
            findings.append(dict(severity='critical', category='ui-runtime', file=view,
                                 title=f'Page vide sur {prefix}', detail='Aucun contenu visible rendu',
                                 reproduction=f'Ouvrir la vue {view} à {width} px'))
        for step in runtime.get('explored', []):
            target = step.get('target', '?')
            if step.get('error'):
                errors.append(f'{prefix} · exploration {step.get("kind")} {target} : {step["error"]}')
                findings.append(dict(severity='high', category='ui-runtime', file=view,
                                     title=f'Erreur en explorant {target} ({width} px)',
                                     detail=step['error'],
                                     reproduction=f'Ouvrir {view} à {width} px puis {step.get("kind")} {target}'))
            elif step.get('status', 200) >= 400:
                errors.append(f'{prefix} · lien cassé {target} → HTTP {step["status"]}')
                findings.append(dict(severity='high', category='ui-runtime', file=view,
                                     title=f'Lien cassé {target} ({width} px)',
                                     detail=f'HTTP {step["status"]}',
                                     reproduction=f'Cliquer sur {target} depuis {view}'))
            else:
                step_health = step.get('health') or {}
                step_overflow = step_health.get('overflowPx', 0) or 0
                if step_overflow > 1:
                    errors.append(f'{prefix} · débordement horizontal (+{step_overflow} px) après {step.get("kind")} {target}')
                    findings.append(dict(severity='medium', category='ui-runtime', file=view,
                                         title=f'Débordement après {target} ({width} px)',
                                         detail=f'+{step_overflow} px',
                                         reproduction=f'Ouvrir {view} à {width} px puis {step.get("kind")} {target}'))
    return errors, findings


def changed_frontend_paths(bare, base, sha, plan=None):
    try:
        raw = git(bare, 'diff', '--no-renames', '--name-only', '-z', base, sha)
    except FactoryError:
        try:
            raw = git(bare, 'diff', '--no-renames', '--name-only', '-z', sha + '^1', sha)
        except FactoryError:
            return []
    paths = list(filter(None, raw.split('\0')))
    ui = [path for path in paths if frontend(path)]
    if not ui and plan:
        visual_files = {f for task in plan.get('tasks', []) if task.get('visual') for f in task.get('files', [])}
        ui = [path for path in paths if path in visual_files]
    return ui


def can_auto_render(bare, checkout, sha):
    if detect_web_build(checkout) is not None:
        return True
    try:
        fallback_policy(bare, sha)
        return True
    except FactoryError:
        return False


def inspect_checkout(profile, bare, checkout, sha, folder, deadline, lock_fd, *, explore=False, require_web=False):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    report = dict(
        sha=sha,
        state='skipped',
        errors=[],
        findings=[],
        pages=[],
        captures=[],
        folder=str(folder),
        reason='',
    )
    policy = profile.get('design')
    try:
        if policy is None:
            if not can_auto_render(bare, checkout, sha):
                if require_web:
                    report['state'] = 'failed'
                    report['errors'].append('aucune entrée web statique ou buildable détectée')
                else:
                    report['reason'] = 'aucune entrée web statique ou buildable détectée'
                (folder / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
                return report
            try:
                policy = auto_web_policy(profile, bare, checkout, folder, sha, deadline, lock_fd)
            except AutoWebUnavailable as exc:
                if require_web:
                    raise
                report['reason'] = str(exc)
                (folder / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
                return report
        pages = capture(
            checkout, policy, folder, sha, deadline, lock_fd,
            runtime_only=True, explore=explore, repo=profile.get('repo'),
        )
        errors, findings = runtime_issues(pages, require_content=True)
        report['pages'] = pages
        report['captures'] = [p['image'] for p in pages if p.get('image')]
        report['errors'] = errors
        report['findings'] = findings
        report['state'] = 'failed' if errors else 'passed'
    except (FactoryError, BrowserError, OSError, ValueError) as exc:
        report['state'] = 'failed'
        report['errors'].append(str(exc))
        report['findings'].append(dict(
            severity='high', category='ui-runtime', file='web',
            title='Échec du rendu runtime web', detail=str(exc),
            reproduction='Construire et ouvrir la vue web dans Chromium',
        ))
    (folder / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    return report


def inspect_candidate(store, job, bare, sha, folder, deadline, lock_fd, *, stage='candidate', explore=False):
    profile = job['profile']
    if profile.get('web_health') is False or 'design' in profile:
        return None
    if not changed_frontend_paths(bare, job['base'], sha, job.get('plan')):
        return None
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    checkout = folder / 'checkout'
    try:
        git(bare, 'worktree', 'add', '--detach', checkout, sha)
        report = inspect_checkout(profile, bare, checkout, sha, folder, deadline, lock_fd, explore=explore)
        report['stage'] = stage
    finally:
        if checkout.exists():
            git(bare, 'worktree', 'remove', '--force', checkout)
    summary = dict(
        state=report['state'],
        sha=sha,
        stage=stage,
        errors=report['errors'],
        findings=report['findings'],
        captures=report['captures'],
        report=str(folder / 'report.json'),
        reason=report.get('reason', ''),
    )
    store.record(job['id'], 'web_health', json.dumps(summary, ensure_ascii=False))
    return report


def detail(report):
    lines = ['Contrôle runtime web en échec :']
    lines.extend('- ' + err for err in report.get('errors', []))
    lines.append(str(Path(report['folder']) / 'report.json'))
    return '\n'.join(lines)
