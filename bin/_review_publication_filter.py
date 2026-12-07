"""Check findings against the exact diff handed to the review leg."""
import ast
import os
import copy
import json
import re
from _review_findings import parse_findings, findings_block
from _review_result import VERDICT_LINE_RE


def git_path(value):
    if value.startswith('"'):
        return os.fsdecode(ast.literal_eval('b' + value))
    return value


def changed_locations(diff):
    files = {}
    current = None
    before = after = 0
    in_hunk = False
    for line in diff.split('\n'):
        if line.startswith('diff --git '):
            current = None
            in_hunk = False
            header = line[len('diff --git '):]
            # Git quotes C escapes, but leaves spaces unquoted. Identical
            # paths cover empty additions/deletions; rename metadata follows.
            if header.startswith('"'):
                match = re.match(r'("(?:[^"\\]|\\.)*") (.+)$', header)
                if match:
                    old, new = map(git_path, match.groups())
                    current = (old[2:], new[2:])
            else:
                for i in range(len(header)):
                    if header[i:i+3] == ' b/' and header[2:i] == header[i+3:]:
                        current = (header[2:i], header[i+3:])
                        break
            if current:
                files[current] = dict(old=set(), new=set())
        elif not in_hunk and line.startswith('new file mode ') and current:
            entry = files.pop(current)
            current = ('/dev/null', current[1])
            files[current] = entry
        elif not in_hunk and line.startswith('deleted file mode ') and current:
            entry = files.pop(current)
            current = (current[0], '/dev/null')
            files[current] = entry
        elif not in_hunk and line.startswith('rename from '):
            old = git_path(line[len('rename from '):])
        elif not in_hunk and line.startswith('rename to '):
            new = git_path(line[len('rename to '):])
            current = (old, new)
            files.setdefault(current, dict(old=set(), new=set()))
        elif not in_hunk and line.startswith('--- '):
            old = git_path(line[4:].split('\t', 1)[0]).removeprefix('a/')
        elif not in_hunk and line.startswith('+++ '):
            new = git_path(line[4:].split('\t', 1)[0]).removeprefix('b/')
            current = (old, new)
            files.setdefault(current, dict(old=set(), new=set()))
        elif line.startswith('@@ '):
            match = re.match(r'@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@', line)
            if match:
                before, after = map(int, match.groups())
                in_hunk = True
        elif in_hunk and current:
            if line.startswith('-'):
                files[current]['old'].add(before)
                before += 1
            elif line.startswith('+'):
                files[current]['new'].add(after)
                after += 1
            elif line.startswith(' '):
                before += 1
                after += 1
    return files


def cause_in_diff(cause, files):
    if not isinstance(cause, dict):
        return False
    kind, path = cause.get('kind'), cause.get('path')
    for (old, new), lines in files.items():
        if kind == 'added_file' and old == '/dev/null' and path == new:
            return True
        if kind == 'deleted_file' and new == '/dev/null' and path == old:
            return True
        if kind == 'renamed_file' and old != new and path == new and cause.get('old_path') == old:
            return True
        if kind in ('old_lines', 'new_lines'):
            side = 'old' if kind == 'old_lines' else 'new'
            if path != (old if side == 'old' else new):
                continue
            start, end = cause.get('line_start'), cause.get('line_end')
            if type(start) is int and type(end) is int and 0 < start <= end:
                if any(start <= number <= end for number in lines[side]):
                    return True
    return False


def filter_report(report, verdict, diff):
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
    files = changed_locations(diff)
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
            + '\n\nConclusion: ' + verdict + '\n```aiwork-findings\n'
            + json.dumps(dict(version=1, findings=findings), ensure_ascii=False) + '\n```\n'), verdict
