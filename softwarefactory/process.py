from bisect import bisect_left
import os
from pathlib import Path
import re
import signal
import subprocess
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
    r'|^\s*[×✕✖] '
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


def _kill_process_group(pid):
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def execute(command, cwd, logfile, deadline, lock_fd, prompt=None, env=None, *, on_spawn=None):
    timeout = deadline - time.monotonic() if deadline is not None else None
    if timeout is not None and timeout <= 0:
        raise FactoryError('temps maximal atteint')
    with logfile.open('wb') as log:
        process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.PIPE, stdout=log,
                                   stderr=subprocess.STDOUT, start_new_session=True,
                                   pass_fds=(lock_fd,), env=env)
        try:
            if on_spawn:
                on_spawn(process.pid)
            process.communicate(prompt.encode() if prompt else None, timeout=timeout)
        except BaseException as exc:
            _kill_process_group(process.pid)
            process.wait()
            if isinstance(exc, subprocess.TimeoutExpired):
                log.flush()
                tail = _log_tail(logfile, limit=600)
                detail = f'temps maximal atteint ({logfile.name}): {tail}' if tail else f'temps maximal atteint ({logfile.name})'
                raise FactoryError(detail) from exc
            raise
        finally:
            _kill_process_group(process.pid)
    if process.returncode:
        excerpt = _failure_excerpt(logfile, tail_limit=1200)
        raise FactoryError(f'{command[0]} a quitté avec le code {process.returncode}: {excerpt}')
