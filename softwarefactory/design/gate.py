import json
from pathlib import Path

from playwright.sync_api import Error as BrowserError

from ..providers import adapter, for_role
from ..project_memory import repository
from ..process import git
from ..storage import FactoryError
from .browser import capture
from .policy import image_asset, put, view_key
from .review import copy_key, evaluate_view


def inspect(store, job, bare, sha, folder, deadline, lock_fd, stage, reviewer=None):
    policy = job['profile']['design']
    folder.mkdir(parents=True)
    report = dict(project=job['project'], repository=repository(job['profile']),
                  scopes={v['id']: v['path'] for v in policy['views']}, job=job['id'], sha=sha, stage=stage, state='inconclusive',
                  folder=str(folder), pages=[], errors=[], questions=[], reviews={})
    checkout = folder / 'checkout'
    try:
        git(bare, 'worktree', 'add', '--detach', checkout, sha)
        report['pages'] = capture(checkout, policy, folder, sha, deadline, lock_fd, repo=job['profile'].get('repo'))
        families = {font.casefold() for page in report['pages'] for font in page['fonts']}
        if len(families) > 1:
            report['errors'].append('Familles rendues dans les vues du projet: ' + ', '.join(sorted(families)))
        for view in policy['views']:
            pages = [p for p in report['pages'] if p['view'] == view['id']]
            def review(prompt, images):
                output = folder / ('review-' + view['id'])
                if reviewer:
                    return reviewer(prompt, images, checkout, output)
                config = for_role(job['profile'], 'design-reviewer')
                return adapter(job['profile'], 'design-reviewer').invoke(
                    'design-reviewer', prompt, checkout, output, deadline, lock_fd, config['model'], images=images
                )
            decisions = {key: value['choice'] for key, value in decisions_for(store, job, view).items()}
            errors, questions, reviewed = evaluate_view(view, pages, policy, decisions, review)
            report['errors'].extend(view['id'] + ' · ' + error for error in errors)
            report['questions'].extend(dict(q, view=view['id'], scope=view_key(view)) for q in questions)
            report['reviews'][view['id']] = reviewed
        report['state'] = 'failed' if report['errors'] else 'question' if report['questions'] else 'passed'
    except (FactoryError, BrowserError, KeyError, TypeError, ValueError, OSError) as exc:
        report['errors'].append(str(exc))
    finally:
        if checkout.exists():
            git(bare, 'worktree', 'remove', '--force', checkout)
    (folder / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    return report


def decisions_for(store, job, view):
    with store.connection() as db:
        return {r['key']: json.loads(r['value']) for r in db.execute(
            'SELECT key,value FROM design_memory WHERE project=? AND repository=? AND kind=?',
            (job['project'], repository(job['profile']), 'decision:' + view_key(view)))}


def summary(report):
    return dict(state=report['state'], sha=report['sha'], stage=report['stage'], errors=report['errors'],
                questions=report['questions'], report=str(Path(report['folder']) / 'report.json'),
                captures=[p['image'] for p in report['pages']])


def detail(report):
    return '\n'.join(report['errors'] + [q['label'] + ' · ' + q['reason'] for q in report['questions']]
                     + [str(Path(report['folder']) / 'report.json')])


def accept_baseline(store, project, profile, report, view):
    if report['state'] not in ('passed', 'question') or report['project'] != project:
        raise FactoryError('rapport achevé de ce projet requis')
    if any(q['view'] == view['id'] and 'width' not in q for q in report['questions']):
        raise FactoryError('résoudre les textes ambigus avant de choisir une référence')
    data = {str(p['width']): dict(image=image_asset(store, p['image']), sha=report['sha'],
                                  copy=sorted({copy_key(view, r) for r in p['texts']}),
                                  browser=p['browser'], platform=p['platform'])
            for p in report['pages'] if p['view'] == view['id']}
    if set(data) != {'390', '1440'}:
        raise FactoryError('captures mobile et ordinateur requises')
    put(store, project, profile, 'baseline', view_key(view), data)
    return data


def answer_question(store, job, question, answer):
    choices = {'garder': 'keep', 'retirer': 'reject'}
    if answer.strip().casefold() not in choices:
        raise FactoryError('répondre « garder » ou « retirer » à la question design')
    put(store, job['project'], job['profile'], 'decision:' + question['scope'], question['key'],
        dict(choice=choices[answer.strip().casefold()], label=question['label'], reason=question['reason'],
             selector=question.get('selector')))
