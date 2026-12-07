"""Versioned findings contract, prompt, and non-blocking report diagnostics.

Parsing records what the leg wrote without inferring missing fields. CAUSES
also owns each kind's matching semantics, invoked only by the publisher.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import tempfile


VERSION = 1
FENCE = 'aiwork-findings'
SEVERITIES = ('P1', 'P2', 'P3')
LOCATION = dict(path='仓库相对路径', line_start='正整数起始行号', line_end='正整数结束行号（含）')
def _line_cause(side):
    def matches(cause, change, lines):
        paths = {change.path}
        if change.status == 'R':
            paths.add(change.old_path)
        elif change.status == 'C' and side == 'old':
            paths = {change.old_path}
        start, end = cause.get('line_start'), cause.get('line_end')
        return (cause.get('path') in paths and type(start) is int and type(end) is int
                and 0 < start <= end and any(start <= line <= end for line in lines[side]))
    return matches


CAUSES = {
    'new_lines': ('新增或修改行，使用新文件行号；改名文件路径可写旧名或新名', LOCATION, _line_cause('new')),
    'old_lines': ('删除行或删除块，使用旧文件行号；改名文件路径可写旧名或新名', LOCATION, _line_cause('old')),
    'modified_file': ('本单改了这个已有文件，仅限本次 diff 没有文字行号（二进制内容或只改权限）；普通文本须写行号', dict(path=LOCATION['path']),
                      lambda c, ch, lines: ch.status in ('M', 'T') and c.get('path') == ch.path and not lines['old'] and not lines['new']),
    'added_file': ('本单新增文件', dict(path=LOCATION['path']),
                   lambda c, ch, lines: ch.status in ('A', 'C') and c.get('path') == ch.path),
    'deleted_file': ('本单删除文件', dict(path=LOCATION['path']),
                     lambda c, ch, lines: ch.status == 'D' and c.get('path') == ch.path),
    'renamed_file': ('本单改名文件，path 为新路径', dict(path=LOCATION['path'], old_path='旧仓库相对路径'),
                     lambda c, ch, lines: ch.status == 'R' and c.get('path') == ch.path and c.get('old_path') == ch.old_path),
}

# 兜底清单的补充字段由任务书和发布器共用；其余清单格式保持兼容。
FALLBACK_KINDS = {
    'interaction': '不同轮次的改动之间接不上',
    'regression': '此前修好的 P1 又坏了',
    'introduced': '按决定 A 确属本单引入的新 P1',
}


def fallback_requirement():
    return ('这是兜底全审：通读当前 head 的完整 PR 改动。只在以下三类情况给 P1；'
            '其余新发现按 P2 记，不开新一轮。每条 P1 在清单里另写 fallback_kind 和'
            '非空 fallback_evidence，说明跨轮次接不上、旧 P1 复发或本单新起因的具体证据。'
            'introduced 仍须按决定 A 填 cause；其他两类也保留清单的 cause 要求。\n'
            + json.dumps(FALLBACK_KINDS, ensure_ascii=False) + '\n')


FIELDS = dict(severity=' / '.join(SEVERITIES), location=LOCATION,
              trigger='非空文字：怎么触发', rule='非空文字：规矩文件及具体条款')
EXAMPLE = dict(version=VERSION, findings=[])


def requirement() -> str:
    return (
        '正文先按既有结论行要求收尾，随后在报告结尾独占附一个 ' + FENCE
        + ' 代码块（围栏顶格），只写 JSON，不写注释；块后不写其他内容。'
        f'根对象固定为 version={VERSION}、findings 数组；无发现也要写空数组。'
        '每条发现必填字段如下（不猜测、不省略）：\n'
        + json.dumps(FIELDS, ensure_ascii=False, indent=2)
        + '\n每条 P1 另须 cause：指出本单改动里引起问题的位置；kind 只能取下列键，'
        '并填写该种类列出的所有字段。P2 / P3 可省略 cause。\n'
        + json.dumps({kind: dict(meaning=meaning, fields=fields)
                      for kind, (meaning, fields, _matches) in CAUSES.items()}, ensure_ascii=False, indent=2)
        + '\n位置行号包含首尾，结束不得早于起始。下面是没有发现时的示例；有发现时用实际证据填数组：\n'
        + '```' + FENCE + '\n' + json.dumps(EXAMPLE, ensure_ascii=False, indent=2) + '\n```\n'
    )


def report_requirement(conclusion_requirement: str) -> str:
    """Scope the unchanged conclusion menu and append the report contract."""
    return ('以下原有结论行要求中的「结尾」指评审正文的结尾；'
            '完整报告的收尾格式见紧随其后的清单契约。\n'
            + conclusion_requirement + '\n\n' + requirement())


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def _path(value):
    return (_nonempty(value) and not PurePosixPath(value).is_absolute()
            and not re.match(r'^[A-Za-z]:', value) and '\\' not in value
            and all(part not in ('', '.', '..') for part in value.split('/')))


def findings_block(report: str):
    """Locate the terminal block used by parsing and publication rewriting."""
    return re.search(r'^```' + FENCE + r'\r?\n(.*?)\r?\n```[ \t]*\s*\Z', report, re.M | re.S)


def parse_findings(report: str) -> dict:
    parsed = dict(schema_version=VERSION, status='missing', findings=None, errors=[])

    def error(field, code):
        parsed['errors'].append(dict(field=field, code=code))

    # Require exactly one complete, terminal block. Other fences in the prose
    # are irrelevant; malformed/duplicated finding blocks are never guessed at.
    starts = list(re.finditer(r'^```' + FENCE + r'[^\n]*$', report, re.M))
    if not starts:
        error('report', 'missing')
        return parsed
    parsed['status'] = 'invalid'
    if len(starts) != 1:
        error('report', 'fence')
        return parsed
    match = findings_block(report)
    if match is None:
        error('report', 'fence')
        return parsed

    def unique_object(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError('duplicate key')
            value[key] = item
        return value

    def reject_constant(value):
        raise ValueError('non-JSON constant')

    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError('non-finite number')
        return number

    try:
        value = json.loads(match[1], object_pairs_hook=unique_object,
                           parse_constant=reject_constant, parse_float=finite_float)
    except (ValueError, RecursionError):
        error('report', 'json')
        return parsed
    if (not isinstance(value, dict) or set(value) != {'version', 'findings'}
            or type(value['version']) is not int or value['version'] != VERSION
            or not isinstance(value['findings'], list)):
        error('report', 'schema')
        return parsed
    parsed['findings'] = value['findings']

    def fields(obj, definition, prefix):
        if not isinstance(obj, dict):
            error(prefix, 'type')
            return False
        for key in definition:
            if key not in obj:
                error(prefix + '.' + key, 'missing')
        return True

    def position(obj, definition, prefix):
        if not fields(obj, definition, prefix):
            return
        for key in definition:
            if key not in obj:
                continue
            item = obj[key]
            valid = (_path(item) if key in ('path', 'old_path')
                     else type(item) is int and item > 0)
            if not valid:
                error(prefix + '.' + key, 'value')
        start, end = obj.get('line_start'), obj.get('line_end')
        if type(start) is int and type(end) is int and end < start:
            error(prefix + '.line_end', 'range')

    for index, item in enumerate(value['findings']):
        prefix = f'findings[{index}]'
        if not fields(item, FIELDS, prefix):
            continue
        if 'severity' in item and item['severity'] not in SEVERITIES:
            error(prefix + '.severity', 'value')
        for key in ('trigger', 'rule'):
            if key in item and not _nonempty(item[key]):
                error(prefix + '.' + key, 'value')
        if 'location' in item:
            position(item['location'], LOCATION, prefix + '.location')
        if 'cause' not in item:
            if item.get('severity') == 'P1':
                error(prefix + '.cause', 'missing')
        elif fields(item['cause'], {'kind': None}, prefix + '.cause'):
            kind = item['cause'].get('kind')
            if not isinstance(kind, str) or kind not in CAUSES:
                if 'kind' in item['cause']:
                    error(prefix + '.cause.kind', 'value')
            else:
                position(item['cause'], CAUSES[kind][1], prefix + '.cause')
    parsed['status'] = 'incomplete' if parsed['errors'] else 'ok'
    return parsed


def sidecar_path(result: Path) -> Path:
    return result.with_suffix('.findings.json')


def save_findings(result: Path, report: Path | None) -> None:
    """The winning terminal writer records data; consumers verify both digests."""
    raw = report.read_bytes() if report is not None and report.is_file() else None
    try:
        value = parse_findings(raw.decode('utf-8') if raw is not None else '')
    except UnicodeError:
        value = dict(schema_version=VERSION, status='invalid', findings=None,
                     errors=[dict(field='report', code='encoding')])
    digest = lambda data: 'sha256:' + hashlib.sha256(data).hexdigest()
    value.update(result_sha256=digest(result.read_bytes()),
                 report_sha256=digest(raw) if raw is not None else None)
    try:
        payload = json.dumps(value, ensure_ascii=True, allow_nan=False, indent=2)
    except (ValueError, RecursionError):
        value.update(status='invalid', findings=None,
                     errors=[dict(field='report', code='json')])
        payload = json.dumps(value, ensure_ascii=True, indent=2)
    target = sidecar_path(result)
    temporary = target.with_name('.' + target.name + '.' + secrets.token_hex(8))
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(payload + '\n')
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def archive_findings(result: Path, report: Path, destination: Path, context: dict) -> None:
    """Retain data before checkout deletion, even on PASS.

    result.json keeps its original evidence locator; it is an archival record,
    not a source for recomputing coverage after that locator disappears.
    """
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not sidecar_path(result).is_file():
        context = dict(context, findings_sidecar='missing')
    with tempfile.TemporaryDirectory(prefix='.findings-', dir=destination.parent) as temporary:
        stage = Path(temporary) / 'record'
        stage.mkdir(mode=0o700)
        for source, name in ((result, 'result.json'),
                             (sidecar_path(result), 'result.findings.json'), (report, 'report.md')):
            if name == 'result.json' or source.is_file():
                shutil.copyfile(source, stage / name)
                (stage / name).chmod(0o600)
        (stage / 'context.json').write_text(json.dumps(context, ensure_ascii=True) + '\n')
        (stage / 'context.json').chmod(0o600)
        os.rename(stage, destination)
