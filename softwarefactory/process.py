from bisect import bisect_left
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time

from .storage import FactoryError

_ANSI_ESCAPE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
_FAILURE_MARKER = re.compile(
    r'(?:'
    r'^\s*--- FAIL:'
    r'|^\s*WARNING: DATA RACE'
    r'|^\s*panic:'
    r'|^\s*FAIL\t'
    r'|^\s*FAILED '
    r'|^\s*ERROR '
    r'|Traceback \(most recent call last\):'
    r'|\bAssertionError\b'
    r'|Test Case .* failed'
    r'|error\[E'
    r'|^\s*[×✕✖✘] '
    r'|^\s*not ok\b'
    r'|^\s*##\[error\]'
    r')'
)
_CONTEXT_STOP = re.compile(r'^\s*(?:--- PASS:|=== RUN\b|=== CONT\b|ok \d+\b)')
_FAILURE_CONTEXT_LINES = 10
_GO_RACE_MARKER = re.compile(r'^\s*WARNING: DATA RACE')
_GO_RACE_STOP = re.compile(r'^\s*={6,}\s*$')
_GO_RACE_CONTEXT_LINES = 25
_GO_FAIL_MARKER = re.compile(r'^\s*--- FAIL:\s+(\S+)')
_GO_PRE_HEADER = re.compile(r'^\s*=== (?:RUN|CONT|NAME|PAUSE)\s+(\S+)')
_GO_PRE_STOP = re.compile(r'^\s*(?:--- PASS:|--- SKIP:|PASS\s*$|FAIL\s*$|FAIL\t|ok\s+\S)')
_GO_PRE_CONTEXT_LINES = 25
_GH_ERROR_MARKER = re.compile(r'^\s*##\[error\]')
_GH_ERROR_PRE_STOP = re.compile(r'^\s*##\[group\]')
_GH_ERROR_PRE_CONTEXT_LINES = 15


def git(cwd, *args, env=None, input_text=None):
    proc = subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', '-C', str(cwd), *map(str, args)],
                          capture_output=True, timeout=120, env=env, input=input_text.encode() if input_text is not None else None)
    if proc.returncode:
        raise FactoryError(proc.stderr.decode(errors='replace').strip() or f'git {args[0]}: échec')
    return proc.stdout.decode(errors='surrogateescape').rstrip('\n')


def _log_tail(logfile, limit=1200):
    try:
        with logfile.open('rb') as log:
            log.seek(max(0, logfile.stat().st_size - limit))
            return log.read().decode(errors='replace').strip()
    except OSError:
        return ''


def _leading_indent(line):
    return len(line) - len(line.lstrip(' \t'))


def _go_fail_pre_context_start(lines, index, min_start, test_name):
    start = index
    subtest_prefix = f'{test_name}/'
    for back in range(index - 1, min_start - 1, -1):
        clean_back = _ANSI_ESCAPE.sub('', lines[back])
        if _FAILURE_MARKER.search(clean_back) or _GO_PRE_STOP.search(clean_back):
            break
        hdr = _GO_PRE_HEADER.match(clean_back)
        if hdr:
            hdr_name = hdr.group(1)
            if hdr_name != test_name and not hdr_name.startswith(subtest_prefix):
                break
            start = back
            if hdr_name == test_name and clean_back.lstrip().startswith('=== RUN'):
                break
            continue
        start = back
    return start


def _gh_error_pre_context_start(lines, index, min_start):
    start = index
    for back in range(index - 1, min_start - 1, -1):
        clean_back = _ANSI_ESCAPE.sub('', lines[back])
        if _FAILURE_MARKER.search(clean_back) or _CONTEXT_STOP.search(clean_back):
            break
        start = back
        if _GH_ERROR_PRE_STOP.search(clean_back):
            break
    return start


def _water_fill_budgets(needs, pool):
    alloc = [0] * len(needs)
    remaining_pool = max(0, pool)
    pending = [idx for idx, need in enumerate(needs) if need > 0]
    while pending and remaining_pool > 0:
        share = remaining_pool // len(pending)
        if share == 0:
            for idx in pending[:remaining_pool]:
                alloc[idx] += 1
            break
        next_pending = []
        progressed = False
        for idx in pending:
            left = needs[idx] - alloc[idx]
            if left <= share:
                alloc[idx] += left
                remaining_pool -= left
                progressed = True
            else:
                next_pending.append(idx)
        if not progressed:
            rem = remaining_pool % len(pending)
            for pos, idx in enumerate(pending):
                alloc[idx] += share + (1 if pos < rem else 0)
            break
        pending = next_pending
    return alloc


def _trim_pre_context(pre_lines, limit):
    if not pre_lines:
        return '', False
    full = '\n'.join(pre_lines)
    if len(full) <= limit:
        return full, False
    if limit <= 0:
        return '', True
    prefix = '…\n'
    kept = []
    kept_len = len(prefix)
    for line in reversed(pre_lines):
        extra = len(line) + (1 if kept else 0)
        if kept_len + extra > limit:
            break
        kept.append(line)
        kept_len += extra
    if kept and any(line.strip() for line in kept):
        kept.reverse()
        return prefix + '\n'.join(kept), True
    if limit > 20:
        last_line = next((line for line in reversed(pre_lines) if line.strip()), '')
        tail_slice = last_line[-(limit - 1):].lstrip()
        if tail_slice:
            return '…' + tail_slice, True
    return '', True


def _format_excerpt_entries(entries, excerpt_budget, sep):
    total_full = 0
    prev_end = None
    for entry in entries:
        joiner = '' if prev_end is None else ('\n' if prev_end == entry['start'] else sep)
        total_full += len(joiner) + len(entry['block'])
        prev_end = entry['end']

    if total_full <= excerpt_budget:
        chunks = []
        prev_end = None
        for entry in entries:
            joiner = '' if not chunks else ('\n' if prev_end == entry['start'] else sep)
            chunks.append(joiner + entry['block'])
            prev_end = entry['end']
        return ''.join(chunks).strip()

    core_total = sum(len(entry['core']) for entry in entries) + len(sep) * max(0, len(entries) - 1)
    pre_pool = max(0, excerpt_budget - core_total)
    pre_alloc = _water_fill_budgets([entry['pre_need'] for entry in entries], pre_pool)

    chunks = []
    used = 0
    prev_end = None
    for entry, pre_budget in zip(entries, pre_alloc):
        pre_lines = entry['pre_lines']
        core = entry['core']
        adjacent = bool(chunks) and prev_end == entry['start']
        joiner_untrimmed = '' if not chunks else ('\n' if adjacent else sep)
        joiner_trimmed = '' if not chunks else sep

        if not pre_lines:
            joiner = joiner_untrimmed
            pre_text = ''
        elif (
            entry['pre_need'] <= pre_budget
            and used + len(joiner_untrimmed) + len(entry['block']) <= excerpt_budget
        ):
            joiner = joiner_untrimmed
            pre_text = '\n'.join(pre_lines)
        else:
            joiner = joiner_trimmed
            remaining = excerpt_budget - used - len(joiner)
            nl_cost = 1 if core else 0
            pre_limit = min(pre_budget - nl_cost, remaining - len(core) - nl_cost)
            pre_text, pre_trimmed = _trim_pre_context(pre_lines, pre_limit)
            if not pre_trimmed:
                joiner = joiner_untrimmed

        remaining = excerpt_budget - used - len(joiner)
        fitted = (f'{pre_text}\n{core}' if core else pre_text) if pre_text else core
        if not fitted:
            continue
        if len(fitted) <= remaining:
            chunks.append(joiner + fitted)
            used += len(joiner) + len(fitted)
            prev_end = entry['end']
            continue
        if core and (remaining > 20 or not chunks):
            clipped = (core[:remaining - 1].rstrip() + '…') if remaining > 1 else core[:max(0, remaining)]
            if clipped:
                chunks.append(joiner + clipped)
                used += len(joiner) + len(clipped)
        break

    return ''.join(chunks).strip()


def _extract_failure_excerpt(text, tail, tail_char_start, *, tail_limit, max_excerpt):
    raw_lines = text.splitlines(keepends=True)
    lines = []
    line_starts = []
    offset = 0
    for raw_line in raw_lines:
        line_starts.append(offset)
        lines.append(raw_line.rstrip('\r\n'))
        offset += len(raw_line)

    ranges = []
    index = 0
    total_lines = len(lines)
    while index < total_lines and line_starts[index] < tail_char_start:
        start_clean = _ANSI_ESCAPE.sub('', lines[index])
        if not _FAILURE_MARKER.search(start_clean):
            index += 1
            continue
        start = index
        go_fail = _GO_FAIL_MARKER.match(start_clean)
        if go_fail:
            prev_end = ranges[-1][2] if ranges else 0
            min_start = max(prev_end, index - _GO_PRE_CONTEXT_LINES)
            start = _go_fail_pre_context_start(lines, index, min_start, go_fail.group(1))
        elif _GH_ERROR_MARKER.match(start_clean):
            prev_end = ranges[-1][2] if ranges else 0
            min_start = max(prev_end, index - _GH_ERROR_PRE_CONTEXT_LINES)
            start = _gh_error_pre_context_start(lines, index, min_start)
        start_indent = _leading_indent(start_clean)
        in_traceback = 'Traceback (most recent call last):' in start_clean
        in_go_race = bool(_GO_RACE_MARKER.match(start_clean))
        context_lines = _GO_RACE_CONTEXT_LINES if in_go_race else _FAILURE_CONTEXT_LINES
        end = min(total_lines, index + 1 + context_lines)
        cursor = index + 1
        while cursor < end:
            clean = _ANSI_ESCAPE.sub('', lines[cursor])
            if _CONTEXT_STOP.search(clean) or (in_go_race and _GO_RACE_STOP.search(clean)):
                end = cursor
                break
            if _FAILURE_MARKER.search(clean):
                if not in_go_race and line_starts[cursor] < tail_char_start and (
                    _leading_indent(clean) > start_indent
                    or (in_traceback and 'AssertionError' in clean)
                ):
                    end = min(total_lines, cursor + 1 + _FAILURE_CONTEXT_LINES)
                else:
                    end = cursor
                    break
            cursor += 1
        ranges.append((start, index, end))
        index = end

    first_tail_idx = bisect_left(line_starts, tail_char_start)
    if first_tail_idx < total_lines:
        prev_end = ranges[-1][2] if ranges else 0
        if prev_end < first_tail_idx:
            max_pre_context = max(_GO_PRE_CONTEXT_LINES, _GH_ERROR_PRE_CONTEXT_LINES)
            tail_scan_end = min(total_lines, first_tail_idx + max_pre_context)
            for idx in range(first_tail_idx, tail_scan_end):
                clean_tail = _ANSI_ESCAPE.sub('', lines[idx])
                go_fail = _GO_FAIL_MARKER.match(clean_tail)
                if go_fail:
                    min_start = max(prev_end, idx - _GO_PRE_CONTEXT_LINES)
                    if min_start < first_tail_idx:
                        pre_start = _go_fail_pre_context_start(lines, idx, min_start, go_fail.group(1))
                        if pre_start < first_tail_idx:
                            ranges.append((pre_start, first_tail_idx, first_tail_idx))
                            break
                elif _GH_ERROR_MARKER.match(clean_tail):
                    min_start = max(prev_end, idx - _GH_ERROR_PRE_CONTEXT_LINES)
                    if min_start < first_tail_idx:
                        pre_start = _gh_error_pre_context_start(lines, idx, min_start)
                        if pre_start < first_tail_idx:
                            ranges.append((pre_start, first_tail_idx, first_tail_idx))
                            break

    if not ranges:
        return tail

    sep = '\n...\n'
    max_total = max_excerpt + tail_limit
    if tail:
        excerpt_budget = min(max_excerpt, max(0, max_total - len(tail) - len(sep)))
    else:
        excerpt_budget = max_excerpt
    if excerpt_budget <= 0:
        return tail

    entries = []
    seen = set()
    for start, marker, end in ranges:
        start_idx = start
        end_idx = end
        while start_idx < end_idx and lines[start_idx] == '':
            start_idx += 1
        while end_idx > start_idx and lines[end_idx - 1] == '':
            end_idx -= 1
        if start_idx >= end_idx:
            continue
        block = '\n'.join(lines[start_idx:end_idx])
        key = block.strip()
        if not key or key in seen:
            continue
        seen.add(key)
        marker_idx = min(max(marker, start_idx), end_idx)
        pre_lines = lines[start_idx:marker_idx]
        core = '\n'.join(lines[marker_idx:end_idx])
        entries.append({
            'start': start,
            'end': end,
            'pre_lines': pre_lines,
            'core': core,
            'block': block,
            'pre_need': len(block) - len(core),
        })

    if not entries:
        return tail
    excerpt = _format_excerpt_entries(entries, excerpt_budget, sep)
    if not excerpt:
        return tail
    if not tail:
        return excerpt
    return f'{excerpt}{sep}{tail}'


def failure_excerpt_text(text, tail_limit=1500, max_excerpt=2500, max_scan=524288):
    if not text:
        return ''
    text = str(text)
    if max_scan and max_scan > 0:
        scan_limit = max(max_scan, tail_limit)
        if len(text) > scan_limit:
            text = text[-scan_limit:]
    tail_raw = text[-tail_limit:] if tail_limit > 0 else ''
    tail = tail_raw.strip()
    if len(text) <= tail_limit or max_excerpt <= 0:
        return tail
    tail_char_start = max(0, len(text) - len(tail_raw))
    return _extract_failure_excerpt(
        text,
        tail,
        tail_char_start,
        tail_limit=tail_limit,
        max_excerpt=max_excerpt,
    )


def _failure_excerpt(logfile, tail_limit=1200, max_excerpt=2400, max_scan=524288):
    path = Path(logfile)
    try:
        size = path.stat().st_size
        if size <= 0:
            return ''
        scan_limit = max(max_scan, tail_limit)
        with path.open('rb') as log:
            log.seek(max(0, size - scan_limit))
            raw = log.read()
    except OSError:
        return ''

    tail_raw = raw[-tail_limit:] if tail_limit > 0 else b''
    tail = tail_raw.decode(errors='replace').strip()
    if size <= tail_limit or max_excerpt <= 0:
        return tail

    text = raw.decode(errors='replace')
    tail_decoded = tail_raw.decode(errors='replace')
    tail_char_start = max(0, len(text) - len(tail_decoded))
    return _extract_failure_excerpt(
        text,
        tail,
        tail_char_start,
        tail_limit=tail_limit,
        max_excerpt=max_excerpt,
    )


_TERMINATE_GRACE_SECONDS = 1.0
_TERMINATE_POLL_INTERVAL = 0.05
_PROCESS_INSPECT_TIMEOUT = 5
_CMD_PREFIX_BOUNDARIES = set('"\':;,([{=/')
_CMD_SUFFIX_BOUNDARIES = set('"\':;,)]}/')


def _snapshot_process_table():
    try:
        proc = subprocess.run(
            ['ps', '-axww', '-o', 'pid=,ppid=,pgid=,command='],
            capture_output=True,
            text=True,
            errors='replace',
            timeout=_PROCESS_INSPECT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    rows = []
    for line in proc.stdout.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            pgid = int(parts[2])
        except ValueError:
            continue
        if pid <= 0:
            continue
        command = parts[3] if len(parts) > 3 else ''
        rows.append((pid, ppid, pgid, command))
    return rows


def _protected_pids_and_pgids(rows):
    parent_by_pid = {}
    pgid_by_pid = {}
    for pid, ppid, pgid, _ in rows:
        parent_by_pid[pid] = ppid
        pgid_by_pid[pid] = pgid
    protected_pids = {0, 1}
    protected_pgids = {0, 1}
    self_pid = os.getpid()
    protected_pids.add(self_pid)
    try:
        protected_pgids.add(os.getpgrp())
    except OSError:
        pass
    if self_pid not in parent_by_pid:
        try:
            parent_pid = os.getppid()
            if parent_pid > 0:
                protected_pids.add(parent_pid)
        except OSError:
            pass
    stack = list(protected_pids)
    while stack:
        current = stack.pop()
        pgid = pgid_by_pid.get(current)
        if pgid is not None and pgid > 0:
            protected_pgids.add(pgid)
        ppid = parent_by_pid.get(current)
        if ppid is not None and ppid > 1 and ppid not in protected_pids:
            protected_pids.add(ppid)
            stack.append(ppid)
    return protected_pids, protected_pgids


def _expand_process_tree(seed_pids, rows, *, seed_pgids=(), protected_pids=None, protected_pgids=None):
    if protected_pids is None or protected_pgids is None:
        base_pids, base_pgids = _protected_pids_and_pgids(rows)
        protected_pids = base_pids if protected_pids is None else (base_pids | set(protected_pids))
        protected_pgids = base_pgids if protected_pgids is None else (base_pgids | set(protected_pgids))

    children_by_ppid = {}
    pids_by_pgid = {}
    pgid_by_pid = {}
    for pid, ppid, pgid, _ in rows:
        if pid <= 1:
            continue
        children_by_ppid.setdefault(ppid, []).append(pid)
        pgid_by_pid[pid] = pgid
        if pgid > 1:
            pids_by_pgid.setdefault(pgid, []).append(pid)

    collected_pids = set()
    safe_pgids = set()
    queue = []

    def enqueue(pid):
        if pid > 1 and pid not in protected_pids and pid not in collected_pids:
            collected_pids.add(pid)
            queue.append(pid)

    for pid in seed_pids:
        enqueue(pid)
    for pgid in seed_pgids:
        if pgid > 1 and pgid not in protected_pgids:
            for member in pids_by_pgid.get(pgid, ()):
                enqueue(member)

    while queue:
        current = queue.pop()
        pgid = pgid_by_pid.get(current)
        if pgid is not None and pgid > 1 and pgid not in protected_pgids and pgid not in safe_pgids:
            safe_pgids.add(pgid)
            for member in pids_by_pgid.get(pgid, ()):
                enqueue(member)
        for child in children_by_ppid.get(current, ()):
            enqueue(child)

    return collected_pids, safe_pgids


def _collect_descendants(root_pid, rows):
    if root_pid <= 1:
        return set(), set()
    protected_pids, protected_pgids = _protected_pids_and_pgids(rows)
    if root_pid in protected_pids:
        return set(), set()
    collected_pids, _ = _expand_process_tree(
        (root_pid,),
        rows,
        seed_pgids=(root_pid,),
        protected_pids=protected_pids,
        protected_pgids=protected_pgids,
    )
    collected_pids.discard(root_pid)
    pgid_by_pid = {pid: pgid for pid, _, pgid, _ in rows}
    safe_pgids = {
        pgid_by_pid[pid]
        for pid in collected_pids
        if pgid_by_pid.get(pid, 0) > 1 and pgid_by_pid[pid] not in protected_pgids
    }
    return collected_pids, safe_pgids


def _signal_process_group(pgid, sig):
    if pgid <= 1:
        return False
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _signal_pid(pid, sig):
    if pid <= 1:
        return False
    try:
        os.kill(pid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _pid_alive(pid):
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _signal_tree(target_pids, safe_pgids, pgid_by_pid, sig, *, kill_all_pids=False):
    signaled_pgids = set()
    signaled_pids = set()
    for pgid in sorted(safe_pgids):
        if _signal_process_group(pgid, sig):
            signaled_pgids.add(pgid)
    for pid in sorted(target_pids):
        pgid = pgid_by_pid.get(pid)
        in_signaled_pgid = pgid in signaled_pgids
        if in_signaled_pgid and not kill_all_pids:
            signaled_pids.add(pid)
            continue
        if _signal_pid(pid, sig) or in_signaled_pgid:
            signaled_pids.add(pid)
    return signaled_pids


def _wait_for_exit(pids, grace, *, process=None):
    if grace <= 0:
        return
    deadline = time.monotonic() + grace
    while True:
        root_alive = process is not None and process.poll() is None
        if not root_alive and not any(_pid_alive(pid) for pid in pids):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(_TERMINATE_POLL_INTERVAL, remaining))


def _kill_process_group(pid, sig=signal.SIGKILL):
    _signal_process_group(pid, sig)


def _terminate_process_tree(process, tracked, *, grace=None):
    if grace is None:
        grace = _TERMINATE_GRACE_SECONDS
    rows = _snapshot_process_table()
    snap_prot_pids, snap_prot_pgids = _protected_pids_and_pgids(rows)
    tracked['protected_pids'] |= snap_prot_pids
    tracked['protected_pgids'] |= snap_prot_pgids
    tracked['pgid_by_pid'].update({pid: pgid for pid, _, pgid, _ in rows})
    desc_pids, safe_pgids = _collect_descendants(process.pid, rows)
    tracked['pids'] |= desc_pids
    tracked['pgids'] |= safe_pgids
    if process.pid > 1 and process.pid not in tracked['protected_pgids']:
        tracked['pgids'].add(process.pid)
        tracked['pgid_by_pid'].setdefault(process.pid, process.pid)

    term_pids = tracked['pids'] - tracked['protected_pids']
    term_pgids = tracked['pgids'] - tracked['protected_pgids']
    _signal_tree(term_pids, term_pgids, tracked['pgid_by_pid'], signal.SIGTERM)
    if process.pid > 1 and process.pid not in tracked['protected_pids'] and process.pid in tracked['protected_pgids']:
        _signal_pid(process.pid, signal.SIGTERM)

    _wait_for_exit(term_pids, grace, process=process)

    rows_after = _snapshot_process_table()
    if rows_after:
        after_prot_pids, after_prot_pgids = _protected_pids_and_pgids(rows_after)
        tracked['protected_pids'] |= after_prot_pids
        tracked['protected_pgids'] |= after_prot_pgids
        tracked['pgid_by_pid'].update({pid: pgid for pid, _, pgid, _ in rows_after})
        after_pids, after_pgids = _expand_process_tree(
            {process.pid} | tracked['pids'],
            rows_after,
            seed_pgids={process.pid} | tracked['pgids'],
            protected_pids=tracked['protected_pids'],
            protected_pgids=tracked['protected_pgids'],
        )
        after_pids.discard(process.pid)
        tracked['pids'] |= after_pids
        tracked['pgids'] |= after_pgids

    kill_pgids = tracked['pgids'] - tracked['protected_pgids']
    remaining_pids = {pid for pid in (tracked['pids'] - tracked['protected_pids']) if _pid_alive(pid)}
    _signal_tree(remaining_pids, kill_pgids, tracked['pgid_by_pid'], signal.SIGKILL, kill_all_pids=True)
    if process.pid > 1 and process.pid not in tracked['protected_pids'] and process.pid in tracked['protected_pgids']:
        _signal_pid(process.pid, signal.SIGKILL)
    tracked['sigkill_sent'] = True


def _normalized_roots(paths):
    seen = set()
    roots = []
    for raw in paths:
        if not raw:
            continue
        text = str(raw)
        candidates = [text.rstrip(os.sep), os.path.normpath(text).rstrip(os.sep)]
        try:
            candidates.append(str(Path(text).resolve()).rstrip(os.sep))
        except OSError:
            pass
        for item in candidates:
            if item and item not in seen:
                seen.add(item)
                roots.append(item)
    return tuple(sorted(roots, key=len, reverse=True))


def _is_cmd_prefix_boundary(command, index):
    if index <= 0:
        return True
    prev = command[index - 1]
    return prev.isspace() or prev in _CMD_PREFIX_BOUNDARIES or prev == os.sep


def _is_cmd_suffix_boundary(command, end):
    if end >= len(command):
        return True
    nxt = command[end]
    return nxt.isspace() or nxt in _CMD_SUFFIX_BOUNDARIES or nxt == os.sep


def _command_match_state(command, prefixes, excluded, *, exact_dirs=()):
    if not command:
        return False, False
    matchers = [(prefix, False) for prefix in prefixes]
    matchers.extend((directory, True) for directory in exact_dirs)
    if not matchers:
        return False, False
    if prefixes and exact_dirs:
        matchers.sort(key=lambda item: len(item[0]), reverse=True)
    has_stale = False
    has_excluded = False
    covered_spans = []
    for pattern, require_suffix in matchers:
        start = 0
        while True:
            idx = command.find(pattern, start)
            if idx < 0:
                break
            end = idx + len(pattern)
            start = idx + 1
            if not _is_cmd_prefix_boundary(command, idx):
                continue
            if require_suffix and not _is_cmd_suffix_boundary(command, end):
                continue
            if any(span_start <= idx and end <= span_end for span_start, span_end in covered_spans):
                continue
            covered_spans.append((idx, end))
            if any(
                command.startswith(ex, idx) and _is_cmd_suffix_boundary(command, idx + len(ex))
                for ex in excluded
            ):
                has_excluded = True
            else:
                has_stale = True
    return has_stale, has_excluded


def _path_match_state(path_text, prefixes, excluded, *, exact_dirs=()):
    if not path_text:
        return False, False
    cleaned = path_text.removesuffix(' (deleted)')
    norm = os.path.normpath(cleaned).rstrip(os.sep)
    matched = any(norm.startswith(prefix) for prefix in prefixes) or any(
        norm == directory or norm.startswith(directory + os.sep)
        for directory in exact_dirs
    )
    if not matched:
        return False, False
    if any(norm == ex or norm.startswith(ex + os.sep) for ex in excluded):
        return False, True
    return True, False


def _snapshot_process_cwds():
    cwds = {}
    if sys.platform.startswith('linux'):
        try:
            with os.scandir('/proc') as entries:
                for entry in entries:
                    if not entry.name.isdigit():
                        continue
                    pid = int(entry.name)
                    if pid <= 1:
                        continue
                    try:
                        cwds[pid] = os.readlink(os.path.join(entry.path, 'cwd'))
                    except OSError:
                        continue
        except OSError:
            return {}
        return cwds
    if sys.platform == 'darwin':
        lsof_bin = shutil.which('lsof')
        if not lsof_bin:
            return {}
        try:
            proc = subprocess.run(
                [lsof_bin, '-a', '-u', str(os.getuid()), '-d', 'cwd', '-F', 'pn'],
                capture_output=True,
                text=True,
                errors='replace',
                timeout=_PROCESS_INSPECT_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError):
            return {}
        if proc.returncode not in (0, 1) or not proc.stdout:
            return {}
        current_pid = None
        for line in proc.stdout.splitlines():
            if line.startswith('p'):
                try:
                    pid = int(line[1:])
                except ValueError:
                    current_pid = None
                else:
                    current_pid = pid if pid > 1 else None
            elif line.startswith('n') and current_pid is not None:
                cwds[current_pid] = line[1:]
        return cwds
    return {}


def _matching_process_flags(rows, cwds, *, prefixes=(), exact_dirs=(), excluded=()):
    stale_flags = {}
    for pid, _, _, command in rows:
        if pid <= 1:
            continue
        has_stale, has_excluded = _command_match_state(command, prefixes, excluded, exact_dirs=exact_dirs)
        if has_stale or has_excluded:
            prev_stale, prev_excluded = stale_flags.get(pid, (False, False))
            stale_flags[pid] = (prev_stale or has_stale, prev_excluded or has_excluded)

    for pid, cwd_path in cwds.items():
        if pid <= 1:
            continue
        has_stale, has_excluded = _path_match_state(cwd_path, prefixes, excluded, exact_dirs=exact_dirs)
        if has_stale or has_excluded:
            prev_stale, prev_excluded = stale_flags.get(pid, (False, False))
            stale_flags[pid] = (prev_stale or has_stale, prev_excluded or has_excluded)
    return stale_flags


def _reap_matching_processes(
    *,
    prefixes=(),
    exact_dirs=(),
    exclude_dirs=(),
    grace=_TERMINATE_GRACE_SECONDS,
    rows=None,
    cwds=None,
):
    if not prefixes and not exact_dirs:
        return set()
    excluded = _normalized_roots(exclude_dirs)
    if rows is None:
        rows = _snapshot_process_table()
    if cwds is None:
        cwds = _snapshot_process_cwds()

    stale_flags = _matching_process_flags(
        rows, cwds, prefixes=prefixes, exact_dirs=exact_dirs, excluded=excluded
    )
    stale_seeds = {pid for pid, (has_stale, _) in stale_flags.items() if has_stale}
    if not stale_seeds:
        return set()
    excluded_pids = {
        pid for pid, (has_stale, has_excluded) in stale_flags.items() if has_excluded and not has_stale
    }

    pgid_by_pid = {pid: pgid for pid, _, pgid, _ in rows}
    protected_pids, protected_pgids = _protected_pids_and_pgids(rows)
    protected_pids |= excluded_pids
    for pid in excluded_pids:
        pgid = pgid_by_pid.get(pid)
        if pgid is not None and pgid > 0:
            protected_pgids.add(pgid)

    target_pids, safe_pgids = _expand_process_tree(
        stale_seeds,
        rows,
        protected_pids=protected_pids,
        protected_pgids=protected_pgids,
    )
    if not target_pids and not safe_pgids:
        return set()

    reaped = _signal_tree(target_pids, safe_pgids, pgid_by_pid, signal.SIGTERM)
    _wait_for_exit(target_pids, grace)
    survivors = {pid for pid in target_pids if _pid_alive(pid)}
    if survivors:
        survivor_pgids = {
            pgid_by_pid[pid] for pid in survivors if pgid_by_pid.get(pid) in safe_pgids
        }
        reaped |= _signal_tree(survivors, survivor_pgids, pgid_by_pid, signal.SIGKILL, kill_all_pids=True)
    return reaped


def reap_stale_job_processes(run_root, *, exclude_dirs=(), grace=_TERMINATE_GRACE_SECONDS):
    try:
        roots = _normalized_roots((run_root,))
        if not roots:
            return set()
        prefixes = tuple(f'{root}{os.sep}attempt-' for root in roots)
        return _reap_matching_processes(prefixes=prefixes, exclude_dirs=exclude_dirs, grace=grace)
    except Exception:
        return set()


def reap_checkout_processes(checkout, *, grace=_TERMINATE_GRACE_SECONDS):
    try:
        exact_dirs = _normalized_roots((checkout,))
        if not exact_dirs:
            return set()
        return _reap_matching_processes(exact_dirs=exact_dirs, grace=grace)
    except Exception:
        return set()


def _read_job_repo_rows(db_path):
    db = sqlite3.connect(f'{db_path.as_uri()}?mode=ro', uri=True, timeout=2.0)
    try:
        return db.execute('SELECT id, profile FROM jobs ORDER BY id').fetchall()
    finally:
        db.close()


def _job_run_prefixes(raw_runs_dir, runs_dir, job_id):
    roots = _normalized_roots((raw_runs_dir / job_id, runs_dir / job_id))
    return tuple(
        f'{root}{os.sep}{kind}-'
        for root in roots
        for kind in ('attempt', 'pr')
    )


def _has_unprotected_stale_match(flags, protected_pids):
    return any(has_stale and pid not in protected_pids for pid, (has_stale, _) in flags.items())


def reap_inactive_repo_processes(
    store_home,
    repo,
    *,
    exclude_dirs=(),
    skip_jobs=(),
    grace=_TERMINATE_GRACE_SECONDS,
):
    try:
        if not store_home or not repo:
            return set()
        raw_home = Path(store_home).expanduser()
        home_path = raw_home.resolve()
        raw_runs_dir = raw_home / 'runs'
        runs_dir = home_path / 'runs'
        db_path = home_path / 'factory.sqlite3'
        if not runs_dir.is_dir() or not db_path.is_file():
            return set()

        rows = _snapshot_process_table()
        cwds = _snapshot_process_cwds()
        if not rows and not cwds:
            return set()

        runs_roots = _normalized_roots((raw_runs_dir, runs_dir))
        if not runs_roots:
            return set()
        runs_prefixes = tuple(f'{root}{os.sep}' for root in runs_roots)
        excluded = _normalized_roots(exclude_dirs)
        initial_protected_pids, _ = _protected_pids_and_pgids(rows)
        initial_flags = _matching_process_flags(rows, cwds, prefixes=runs_prefixes, excluded=excluded)
        if not _has_unprotected_stale_match(initial_flags, initial_protected_pids):
            return set()

        job_rows = _read_job_repo_rows(db_path)
        if not job_rows:
            return set()

        from .sandbox_env import canonical_repo_root

        skip_set = {str(job_id) for job_id in skip_jobs if job_id}
        target_repo = None
        repo_cache = {}
        reaped = set()

        for job_id, raw_profile in job_rows:
            if not isinstance(job_id, str) or not job_id or job_id in skip_set:
                continue
            if job_id in ('.', '..') or os.sep in job_id or (os.altsep and os.altsep in job_id):
                continue
            job_dir = runs_dir / job_id
            if job_dir.parent != runs_dir or not job_dir.is_dir():
                continue
            job_prefixes = _job_run_prefixes(raw_runs_dir, runs_dir, job_id)
            if not job_prefixes:
                continue
            matched_flags = _matching_process_flags(rows, cwds, prefixes=job_prefixes, excluded=excluded)
            if not _has_unprotected_stale_match(matched_flags, initial_protected_pids):
                continue
            try:
                profile = json.loads(raw_profile)
            except (TypeError, ValueError):
                continue
            if not isinstance(profile, dict):
                continue
            raw_repo = profile.get('repo')
            if not raw_repo:
                continue
            if target_repo is None:
                target_repo = canonical_repo_root(repo)
                repo_cache[str(repo)] = target_repo
            raw_repo_key = str(raw_repo)
            if raw_repo_key not in repo_cache:
                repo_cache[raw_repo_key] = canonical_repo_root(raw_repo_key)
            if repo_cache[raw_repo_key] != target_repo:
                continue

            lock_path = job_dir / 'lock'
            try:
                with lock_path.open('a') as handle:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    try:
                        reaped |= _reap_matching_processes(
                            prefixes=job_prefixes,
                            exclude_dirs=exclude_dirs,
                            grace=grace,
                        )
                    finally:
                        try:
                            fcntl.flock(handle, fcntl.LOCK_UN)
                        except OSError:
                            pass
            except OSError:
                continue
        return reaped
    except Exception:
        return set()


_SANDBOX_SCRATCH_PREFIX = '.sfactory-sandbox-'


def _lock_file_held(lock_path, lock_held_fn):
    try:
        return bool(lock_held_fn(lock_path))
    except OSError:
        return False


def _iter_subdirs(directory):
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        yield entry
                except OSError:
                    continue
    except OSError:
        return


def _has_sandbox_scratch_dir(checkout_dir):
    if os.path.islink(checkout_dir):
        return False
    return any(entry.name.startswith(_SANDBOX_SCRATCH_PREFIX) for entry in _iter_subdirs(checkout_dir))


def _is_excluded_path(path, excluded):
    if not excluded:
        return False
    norm = os.path.normpath(str(path)).rstrip(os.sep)
    _, has_excluded = _path_match_state(norm, (), excluded, exact_dirs=(norm,))
    return has_excluded


def _collect_run_sandbox_checkouts(job_dir, excluded):
    found = []
    for run_entry in _iter_subdirs(job_dir):
        if not run_entry.name.startswith(('attempt-', 'pr-')):
            continue
        for sub_entry in _iter_subdirs(run_entry.path):
            if sub_entry.name == 'proofs':
                for stage_entry in _iter_subdirs(sub_entry.path):
                    for proof_entry in _iter_subdirs(stage_entry.path):
                        checkout_path = os.path.join(proof_entry.path, 'checkout')
                        if not _is_excluded_path(checkout_path, excluded) and _has_sandbox_scratch_dir(checkout_path):
                            found.append(checkout_path)
                continue
            if not _is_excluded_path(sub_entry.path, excluded) and _has_sandbox_scratch_dir(sub_entry.path):
                found.append(sub_entry.path)
    return found


def _collect_merge_sandbox_checkouts(merge_dir, excluded):
    found = []
    for temp_entry in _iter_subdirs(merge_dir):
        if not temp_entry.name.startswith('sfactory-'):
            continue
        checkout_path = os.path.join(temp_entry.path, 'checkout')
        if not _is_excluded_path(checkout_path, excluded) and _has_sandbox_scratch_dir(checkout_path):
            found.append(checkout_path)
    return found


def has_active_repo_sandbox_check(store_home, repo, *, exclude_dirs=(), skip_jobs=()):
    try:
        if not store_home or not repo:
            return False
        raw_home = Path(store_home).expanduser()
        home_path = raw_home.resolve()
        db_path = home_path / 'factory.sqlite3'
        if not db_path.is_file():
            return False
        job_rows = _read_job_repo_rows(db_path)
        if not job_rows:
            return False

        from .monitor import lock_held
        from .sandbox_env import canonical_repo_root

        excluded = _normalized_roots(exclude_dirs)
        skip_set = {str(job_id) for job_id in skip_jobs if job_id}
        target_repo = None
        repo_cache = {}
        same_repo_jobs = []
        same_repo_slugs = set()

        for job_id, raw_profile in job_rows:
            try:
                profile = json.loads(raw_profile)
            except (TypeError, ValueError):
                continue
            if not isinstance(profile, dict):
                continue
            raw_repo = profile.get('repo')
            if not raw_repo:
                continue
            if target_repo is None:
                target_repo = canonical_repo_root(repo)
                repo_cache[str(repo)] = target_repo
            raw_repo_key = str(raw_repo)
            if raw_repo_key not in repo_cache:
                repo_cache[raw_repo_key] = canonical_repo_root(raw_repo_key)
            if repo_cache[raw_repo_key] != target_repo:
                continue
            raw_slug = profile.get('github_origin')
            if isinstance(raw_slug, str) and raw_slug.strip():
                same_repo_slugs.add(raw_slug.strip().casefold())
            if not isinstance(job_id, str) or not job_id or job_id in skip_set:
                continue
            if job_id in ('.', '..') or os.sep in job_id or (os.altsep and os.altsep in job_id):
                continue
            same_repo_jobs.append(job_id)

        candidate_checkouts = []
        runs_dir = home_path / 'runs'
        if runs_dir.is_dir():
            for job_id in same_repo_jobs:
                job_dir = runs_dir / job_id
                if job_dir.parent != runs_dir or not _lock_file_held(job_dir / 'lock', lock_held):
                    continue
                candidate_checkouts.extend(_collect_run_sandbox_checkouts(job_dir, excluded))

        merge_runs_dir = home_path / 'merge-runs'
        if merge_runs_dir.is_dir():
            for slug in sorted(same_repo_slugs):
                merge_dir = merge_runs_dir / hashlib.sha256(slug.encode()).hexdigest()
                if not _lock_file_held(merge_dir / 'lock', lock_held):
                    continue
                candidate_checkouts.extend(_collect_merge_sandbox_checkouts(merge_dir, excluded))

        if not candidate_checkouts:
            return False

        candidate_paths = []
        for checkout_path in candidate_checkouts:
            candidate_paths.append(checkout_path)
            if raw_home != home_path:
                try:
                    candidate_paths.append(raw_home / Path(checkout_path).relative_to(home_path))
                except ValueError:
                    pass
        exact_dirs = _normalized_roots(candidate_paths)
        if not exact_dirs:
            return False

        rows = _snapshot_process_table()
        cwds = _snapshot_process_cwds()
        if not rows and not cwds:
            return False
        protected_pids, _ = _protected_pids_and_pgids(rows)
        flags = _matching_process_flags(rows, cwds, exact_dirs=exact_dirs, excluded=excluded)
        return _has_unprotected_stale_match(flags, protected_pids)
    except Exception:
        return False


def execute(command, cwd, logfile, deadline, lock_fd, prompt=None, env=None, *, on_spawn=None):
    timeout = deadline - time.monotonic() if deadline is not None else None
    if timeout is not None and timeout <= 0:
        raise FactoryError('temps maximal atteint')
    with logfile.open('wb') as log:
        process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE, stdout=log,
                                   stderr=subprocess.STDOUT, start_new_session=True,
                                   pass_fds=(lock_fd,), env=env)
        tracked = {
            'pids': set(),
            'pgids': set(),
            'protected_pids': {0, 1, os.getpid()},
            'protected_pgids': {0, 1},
            'pgid_by_pid': {},
            'sigkill_sent': False,
        }
        try:
            if on_spawn:
                on_spawn(process.pid)
            process.communicate(prompt.encode() if prompt else None, timeout=timeout)
        except BaseException as exc:
            _terminate_process_tree(process, tracked)
            process.wait()
            if isinstance(exc, subprocess.TimeoutExpired):
                log.flush()
                excerpt = _failure_excerpt(logfile, tail_limit=600, max_excerpt=1200)
                detail = f'temps maximal atteint ({logfile.name}): {excerpt}' if excerpt else f'temps maximal atteint ({logfile.name})'
                raise FactoryError(detail) from exc
            raise
        finally:
            if process.pid not in tracked['protected_pgids']:
                _kill_process_group(process.pid)
            if tracked['pids'] or tracked['pgids']:
                kill_pids = tracked['pids'] - tracked['protected_pids']
                kill_pgids = (tracked['pgids'] - tracked['protected_pgids']) - {process.pid}
                if not tracked['sigkill_sent']:
                    _signal_tree(kill_pids, kill_pgids, tracked['pgid_by_pid'], signal.SIGKILL, kill_all_pids=True)
                else:
                    survivors = {pid for pid in kill_pids if _pid_alive(pid)}
                    if survivors:
                        _signal_tree(survivors, kill_pgids, tracked['pgid_by_pid'], signal.SIGKILL, kill_all_pids=True)
    if process.returncode:
        excerpt = _failure_excerpt(logfile, tail_limit=1200)
        raise FactoryError(f'{command[0]} a quitté avec le code {process.returncode}: {excerpt}')
