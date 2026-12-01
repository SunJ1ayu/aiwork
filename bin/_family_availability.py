"""家族暂不可用登记：只存固定字段，派活前先查，没额度的家不派。

防的是 #200 里那种情况：额度用完是可预见、会反复出现的，派出去再失败既浪费一轮
又让流程卡着等。公开只报「某家暂不可用、预计何时恢复」这类固定字段；账号、报错
原文和失败原因不写出去（业主 2026-11-25 决定）。
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys

from _aiwork_config import data_path

STATE = '暂不可用'
UNKNOWN = '未知'
# 没给出恢复时间时，多久之后允许下一轮重新试派：转瞬的 429 不该把一家压到天级，
# 真用完额度的家到点试派再失败会带着新的观察时刻续上。
RECHECK_SECONDS = 6 * 3600
DATE_FMT = '%Y-%m-%dT%H:%M:%SZ'
FAMILY_RE = re.compile(r'[a-z][a-z0-9-]{0,31}')
TIMESTAMP_RE = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z')

# 只从我们自己的诊断原文里读恢复时间：不从报错猜、不把任意天数当恢复时间。
# 英文要带重置类提示词（resets in / try again in / available in …）；
# 中文按「约 N 天」「N 小时后」这类写法。
ABSOLUTE_RE = re.compile(
    r'\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})(?:[T ](\d{1,2}):(\d{2})(?::(\d{2}))?)?')
EN_CUE = r'(?:in|after|within|reset[sd]*|retry|again|wait|unlock|available)'
EN_RELATIVE_RE = re.compile(
    EN_CUE + r'[^\d]{0,16}(\d+)\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|weeks?)',
    re.IGNORECASE)
ZH_RELATIVE_RE = re.compile(r'(\d+)\s*(?:个)?\s*(秒|分钟|小时|天|周|个月)\s*(?:后)?')
UNIT_SECONDS = {
    'sec': 1, 'second': 1, '秒': 1,
    'min': 60, 'minute': 60, '分钟': 60,
    'hr': 3600, 'hour': 3600, '小时': 3600,
    'day': 86400, '天': 86400,
    'week': 604800, '周': 604800,
    '个月': 30 * 86400,
}


def default_directory() -> Path:
    return data_path('family-availability')


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime) -> str:
    return value.strftime(DATE_FMT)


def _parse_timestamp(value) -> datetime | None:
    if not isinstance(value, str) or not TIMESTAMP_RE.fullmatch(value):
        return None
    try:
        parsed = datetime.strptime(value, DATE_FMT)
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if iso(parsed.replace(tzinfo=timezone.utc)) == value else None


def _unit_seconds(raw: str) -> int:
    key = raw.lower().rstrip('s') if raw.isascii() else raw
    return UNIT_SECONDS[key]


def parse_recovery(text, now: datetime) -> str | None:
    """从诊断原文里读出预计恢复时间；读不出来就是「未知」，不猜。"""
    if not isinstance(text, str) or not text:
        return None
    for match in ABSOLUTE_RE.finditer(text):
        year, month, day, hour, minute, second = (
            int(match.group(1)), int(match.group(2)), int(match.group(3)),
            int(match.group(4) or 0), int(match.group(5) or 0), int(match.group(6) or 0))
        try:
            return iso(datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc))
        except ValueError:
            continue
    for pattern in (EN_RELATIVE_RE, ZH_RELATIVE_RE):
        match = pattern.search(text)
        if match:
            return iso(now + timedelta(seconds=_unit_seconds(match.group(2)) * int(match.group(1))))
    return None


def public_entry(entry):
    """固定字段投影：值不合格式就整条不发，多余字段不跟着走。"""
    if not isinstance(entry, dict):
        return None
    family = entry.get('family')
    if not isinstance(family, str) or not FAMILY_RE.fullmatch(family):
        return None
    if entry.get('state') != STATE:
        return None
    since = entry.get('since')
    if _parse_timestamp(since) is None:
        return None
    recovery = entry.get('expected_recovery')
    if recovery != UNKNOWN and _parse_timestamp(recovery) is None:
        return None
    return {'family': family, 'state': STATE, 'since': since, 'expected_recovery': recovery}


def _check_family(family) -> None:
    if not isinstance(family, str) or not FAMILY_RE.fullmatch(family):
        raise ValueError('invalid family name')


def _load(path: Path) -> dict:
    entry = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(entry, dict):
        raise ValueError('malformed availability entry')
    if public_entry(entry) is None:
        raise ValueError('malformed availability entry')
    if entry.get('family') != path.stem:
        raise ValueError('malformed availability entry')
    if _parse_timestamp(entry.get('last_seen')) is None:
        raise ValueError('malformed availability entry')
    return entry


def _lapsed(entry: dict, now: datetime) -> bool:
    recovery = entry['expected_recovery']
    if recovery != UNKNOWN:
        return _parse_timestamp(recovery) <= now
    return _parse_timestamp(entry['last_seen']) + timedelta(seconds=RECHECK_SECONDS) <= now


def mark(directory: Path, family: str, *, now: datetime,
         expected_recovery: str = UNKNOWN) -> dict:
    _check_family(family)
    if expected_recovery != UNKNOWN and _parse_timestamp(expected_recovery) is None:
        raise ValueError('invalid expected recovery time')
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f'{family}.json'
    current = _load(path) if path.is_file() else None
    if current is not None and not _lapsed(current, now):
        # 同一次故障：起始时间不动；只有新读出的恢复时间才更新，观察时刻刷新。
        entry = dict(current, last_seen=iso(now))
        if expected_recovery != UNKNOWN:
            entry['expected_recovery'] = expected_recovery
    else:
        entry = {'family': family, 'state': STATE, 'since': iso(now),
                 'expected_recovery': expected_recovery, 'last_seen': iso(now)}
    path.write_text(json.dumps(entry, ensure_ascii=False) + '\n', encoding='utf-8')
    return entry


def clear(directory: Path, family: str) -> None:
    _check_family(family)
    path = Path(directory) / f'{family}.json'
    if path.is_file():
        path.unlink()


def active(directory: Path, *, now: datetime) -> list:
    """仍在生效的登记，按固定字段投影；文件读不动就不放行（fail-closed）。"""
    directory = Path(directory)
    if not directory.is_dir():
        return []
    live = []
    for path in sorted(directory.glob('*.json')):
        entry = _load(path)
        if not _lapsed(entry, now):
            live.append(public_entry(entry))
    live.sort(key=lambda item: item['family'])
    return live


def learn(directory: Path, result: dict, *, diagnostic: str = '',
          now: datetime | None = None):
    """按腿的交卷结果登记：额度/限流记一家，交卷清一家，别的失败不动。"""
    now = now or utcnow()
    # 旧格式和替身的腿结果可能没有 family / failure_kind：认不出就不动登记。
    family = result.get('family')
    kind = result.get('failure_kind')
    if not family or not kind:
        return None
    if kind == 'none':
        clear(directory, family)
        return None
    if kind in ('quota', 'rate_limit'):
        return mark(directory, family, now=now,
                    expected_recovery=parse_recovery(diagnostic, now) or UNKNOWN)
    return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split('\n', 1)[1])
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('show')
    write = commands.add_parser('mark')
    write.add_argument('--family', required=True)
    write.add_argument('--expected-recovery', required=True,
                       # help 由 argparse 按 % 展开，日期格式里的 % 要写成 %%。
                       help=f'ISO（{DATE_FMT.replace("%", "%%")}）或「{UNKNOWN}」')
    drop = commands.add_parser('clear')
    drop.add_argument('--family', required=True)
    args = parser.parse_args(argv)
    try:
        directory = default_directory()
        if args.command == 'show':
            print(json.dumps(active(directory, now=utcnow()), ensure_ascii=False, indent=2))
        elif args.command == 'mark':
            mark(directory, args.family, now=utcnow(),
                 expected_recovery=args.expected_recovery)
        else:
            clear(directory, args.family)
    except (ValueError, OSError) as exc:
        print(f'family-availability: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
