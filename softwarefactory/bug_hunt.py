import json
from pathlib import Path

from .agents import BLOCKING_SEVERITIES, validate_findings
from .checks import sandbox_check, validate_checks
from .process import git
from .storage import FactoryError


BUG_MARKER = 'SFACTORY_BUG_REPRODUCED '


def _repro_marker(log):
    with log.open(errors='replace') as stream:
        for line in stream:
            if line.startswith(BUG_MARKER):
                return line[len(BUG_MARKER):].strip()[:400]
    return None


def verify_repro(bare, sha, folder, index, command, deadline, lock_fd, *, repo=None):
    validate_checks([command])
    directory = Path(folder) / f'repro-{index}'
    directory.mkdir(parents=True, exist_ok=True)
    checkout = directory / 'checkout'
    log = directory / 'output.log'
    reproduced = False
    evidence = ''
    try:
        git(bare, 'worktree', 'add', '--detach', checkout, sha)
        try:
            sandbox_check(checkout, command, log, deadline, lock_fd, repo=repo)
        except FactoryError as exc:
            marker = _repro_marker(log) if log.is_file() else None
            reproduced = True
            evidence = marker or str(exc)[:400]
        else:
            marker = _repro_marker(log) if log.is_file() else None
            if marker:
                reproduced = True
                evidence = marker
            else:
                evidence = 'la commande de reproduction a réussi sans reproduire de défaut'
    finally:
        if checkout.exists():
            git(bare, 'worktree', 'remove', '--force', checkout)
    return dict(reproduced=reproduced, evidence=evidence, log=str(log), command=list(command))


def evaluate_findings(raw_findings, bare, sha, folder, deadline, lock_fd, *, repo=None):
    findings = validate_findings(raw_findings, allow_probe=True)
    evaluated = []
    blocking = []
    unconfirmed = []
    for index, finding in enumerate(findings, 1):
        item = dict(finding)
        probe = item.get('repro_command') or []
        if probe:
            probe_result = verify_repro(bare, sha, folder, index, probe, deadline, lock_fd, repo=repo)
            item['reproduced'] = probe_result['reproduced']
            item['repro_evidence'] = probe_result['evidence']
            item['repro_log'] = probe_result['log']
            if probe_result['reproduced']:
                item['status'] = 'confirmed'
                blocking.append(item)
            else:
                item['status'] = 'unconfirmed'
                unconfirmed.append(item)
        else:
            item['reproduced'] = None
            item['status'] = 'blocking' if item['severity'] in BLOCKING_SEVERITIES else 'advisory'
            if item['severity'] in BLOCKING_SEVERITIES:
                blocking.append(item)
        evaluated.append(item)
    return evaluated, blocking, unconfirmed


def format_findings(findings):
    lines = []
    for item in findings:
        loc = f" ({item['file']})" if item.get('file') else ''
        proof = ''
        if item.get('reproduced') is True:
            proof = f" [reproduit: {item.get('repro_evidence', '')}]"
        elif item.get('reproduction'):
            proof = f" · repro: {item['reproduction']}"
        lines.append(f"- [{item['severity']}/{item['category']}] {item['title']}{loc}: {item['detail']}{proof}")
    return '\n'.join(lines)


def hunt_candidate(store, job, bare, sha, folder, deadline, lock_fd, invoke_fn,
                   *, web_report=None, guardrails=()):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    checkout = folder / 'checkout'
    profile = job['profile']
    try:
        git(bare, 'worktree', 'add', '--detach', checkout, sha)
        patch = git(bare, 'diff', '--no-ext-diff', '--no-color', job['base'], sha)
        changed = list(filter(None, git(bare, 'diff', '--no-renames', '--name-only', '-z', job['base'], sha).split('\0')))
        payload = {
            'request': job['request'],
            'changed_files': changed,
            'criteria': (job.get('plan') or {}).get('criteria', []),
            'web_health': {k: web_report.get(k) for k in ('state', 'errors')} if web_report else None,
            'past_guardrails': list(guardrails),
        }
        prompt = (
            'Act as an adversarial QA Engineer & Bug Hunter. Your ONLY goal is to find real bugs, regressions, '
            'edge cases, unhandled errors, race conditions, broken contracts, security flaws, UI runtime defects '
            'or missing durable regression tests in this candidate commit. Do NOT repeat style nitpicks or criteria '
            'already proven clean. Inspect the diff and the actual codebase in this read-only checkout.\n'
            'Return JSON matching the schema with a short French summary and findings.\n'
            'Whenever a bug can be demonstrated programmatically from this checkout, supply repro_command as a '
            'standalone argv list (for example ["python3", "-B", "-c", "..."]) that EXITS NON-ZERO or prints '
            '"SFACTORY_BUG_REPRODUCED <observed detail>" while the bug exists, and exits 0 silently once fixed. '
            'The controller will execute repro_command in a clean sandbox to confirm the bug. Leave repro_command '
            'empty [] only for bugs that cannot be executed locally (e.g. concurrency/security design flaws).\n'
            'Context:\n' + json.dumps(payload, ensure_ascii=False) + '\nDiff:\n' + patch[:80000]
        )
        raw = invoke_fn('bug-hunter', prompt, checkout, folder / 'agent')
        if not isinstance(raw, dict) or not isinstance(raw.get('summary'), str):
            raise FactoryError('rapport bug-hunter invalide')
        evaluated, blocking, unconfirmed = evaluate_findings(
            raw.get('findings', []), bare, sha, folder, deadline, lock_fd, repo=profile.get('repo')
        )
    finally:
        if checkout.exists():
            git(bare, 'worktree', 'remove', '--force', checkout)
    report = dict(
        sha=sha,
        state='failed' if blocking else 'passed',
        summary=raw['summary'].strip(),
        findings=evaluated,
        blocking=blocking,
        unconfirmed=unconfirmed,
        report=str(folder / 'report.json'),
    )
    (folder / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    store.record(job['id'], 'bug_hunt', json.dumps(report, ensure_ascii=False))
    return report


def detail(report):
    header = f"Chasse aux bugs ({report['sha'][:8]}) · {report.get('summary', '')}".strip()
    return header + '\n' + format_findings(report.get('blocking', []))
