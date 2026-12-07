"""Check findings against the exact diff handed to the review leg."""
import hashlib
import copy
import json
import re
from _review_findings import parse_findings, findings_block
from _review_result import VERDICT_LINE_RE
from _leg_session import diff_sections, ReviewError


def changed_locations(diff, changes):
    sections = diff_sections(diff)
    if len(sections) != len(changes):
        raise ValueError('diff sections do not match change records')
    files = []
    for change, section in zip(changes, sections):
        if change.diff_sha256 != hashlib.sha256(section.encode('utf-8')).hexdigest():
            raise ValueError('diff does not match the collected section')
        lines = dict(old=set(), new=set())
        before = after = 0
        remaining_old = remaining_new = 0
        for line in section.split('\n'):
            if line.startswith('@@ '):
                if remaining_old or remaining_new:
                    raise ValueError('truncated hunk')
                match = re.match(r'@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@', line)
                if not match:
                    raise ValueError('invalid hunk')
                before, old_count, after, new_count = match.groups()
                before, after = int(before), int(after)
                remaining_old = int(old_count) if old_count is not None else 1
                remaining_new = int(new_count) if new_count is not None else 1
            elif remaining_old or remaining_new:
                if line.startswith('-'):
                    lines['old'].add(before); before += 1; remaining_old -= 1
                elif line.startswith('+'):
                    lines['new'].add(after); after += 1; remaining_new -= 1
                elif line.startswith(' '):
                    before += 1; after += 1; remaining_old -= 1; remaining_new -= 1
                elif line != '\\ No newline at end of file':
                    raise ValueError('unexpected hunk line')
                if remaining_old < 0 or remaining_new < 0:
                    raise ValueError('invalid hunk counts')
        if remaining_old or remaining_new:
            raise ValueError('truncated hunk')
        if change.added is not None and (len(lines['new']) != change.added or len(lines['old']) != change.removed):
            raise ValueError('hunk and numstat counts disagree')
        if change.status == 'C' and change.copied_lines is not None:
            lines['new'] = range(1, change.copied_lines + 1)
        files.append((change, lines))
    return files


def cause_in_diff(cause, files):
    if not isinstance(cause, dict):
        return False
    kind, path = cause.get('kind'), cause.get('path')
    for change, lines in files:
        if kind == 'added_file' and change.status in ('A', 'C') and path == change.path:
            return True
        if kind == 'deleted_file' and change.status == 'D' and path == change.path:
            return True
        if kind == 'renamed_file' and change.status == 'R' and path == change.path and cause.get('old_path') == change.old_path:
            return True
        if kind == 'modified_file' and change.status in ('M', 'T') and path == change.path and not lines['old'] and not lines['new']:
            return True
        if kind in ('old_lines', 'new_lines'):
            side = 'old' if kind == 'old_lines' else 'new'
            expected = change.old_path if side == 'old' and change.status in ('R', 'C') else change.path
            if path != expected:
                continue
            start, end = cause.get('line_start'), cause.get('line_end')
            if type(start) is int and type(end) is int and 0 < start <= end:
                if any(start <= number <= end for number in lines[side]):
                    return True
    return False


def filter_report(report, verdict, diff, changes=()):
    parsed = parse_findings(report)
    # Missing cause is deliberately recoverable; other malformed fields retain
    # the original verdict instead of turning broken data into a passing vote.
    errors = parsed['errors']
    readable = parsed['status'] in ('ok', 'incomplete') and all(
        re.fullmatch(r'findings\[\d+\]\.cause', e['field']) and e['code'] == 'missing'
        for e in errors)
    if not readable:
        return report + '\n\n清单读不出，没核对。\n', verdict
    findings = copy.deepcopy(parsed['findings'])
    original_p1 = sum(f['severity'] == 'P1' for f in findings)
    try:
        files = changed_locations(diff, changes)
    except (ValueError, ReviewError):
        return report + '\n\n清单读不出，没核对。\n', verdict
    downgraded = []
    for index, finding in enumerate(findings):
        if finding['severity'] == 'P1' and not cause_in_diff(finding.get('cause'), files):
            downgraded.append(dict(index=index, original=finding.copy(),
                                   reason='未写起因' if 'cause' not in finding else '起因不在本单改动里'))
            finding['severity'] = 'P2'
    if not downgraded:
        return report, verdict
    if verdict == 'BLOCK' and original_p1 and not any(f['severity'] == 'P1' for f in findings):
        verdict = 'PASS'
    prose = report[:findings_block(report).start()]
    prose = '\n'.join(line for line in prose.splitlines() if not VERDICT_LINE_RE.fullmatch(line))
    details = '\n'.join('- ' + json.dumps(item, ensure_ascii=False) for item in downgraded)
    return (prose + '\n\n## 未指明本单起因、已按 P2 发布\n' + details
            + '\n\n```aiwork-publication-filter\n'
            + json.dumps(dict(version=1, downgraded=[item['index'] for item in downgraded]))
            + '\n```\n\nConclusion: ' + verdict + '\n```aiwork-findings\n'
            + json.dumps(dict(version=1, findings=findings), ensure_ascii=False) + '\n```\n'), verdict
