"""家族暂不可用登记：只存固定字段，派活前先查，没额度的家不派。

防的是 #200 里那种情况：额度用完是可预见、会反复出现的，派出去再失败既浪费一轮
又让流程卡着等。公开只报「某家暂不可用、预计何时恢复」这类固定字段；账号、报错
原文和失败原因不写出去（业主 2026-11-25 决定）。
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile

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
# 日期和时长都必须挨着「表示恢复」的说法才算数（resets in / try again in /
# back on … / 约 N 天 / N 小时后 …）：日志时间戳、裸日期、「N 天前」都不是恢复时间。
ABSOLUTE_RE = re.compile(
    r'\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})(?:[T ](\d{1,2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?)?'
    r'(Z|z|[+-]\d{2}:?\d{2})?')
EN_CUE = (r'resets?|resetting|retries|retry|again|wait|unlock|unlocks|available|back'
          r'|resume|reopen|restore[ds]?|recover(?:y|s|ed)?')
EN_PREP = r'at|on|by|until|till|from|around|about'
# 裸的 in / after / within 不是恢复提示词（否则「expire in 4 days」「Minimum 30 秒」
# 都会压住一家），它们只跟在提示词后面当介词。
EN_RELATIVE_RE = re.compile(
    r'\b(?:' + EN_CUE + r')\b(?:\s+(?:' + EN_PREP + r'|in|after|within))?\s+'
    r'(\d+)\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|weeks?)\b',
    re.IGNORECASE)
ZH_RELATIVE_RE = re.compile(r'(\d+)\s*(?:个)?\s*(秒|分钟|小时|天|周|个月)\s*(前|后)?')
_EN_CUE_BEFORE = re.compile(r'\b(?:' + EN_CUE + r')(?:\s+(?:' + EN_PREP + r'))?\s*$',
                            re.IGNORECASE)
_ZH_CUE_BEFORE = re.compile(r'(?:预计|大约|大概|估计|约|恢复|重置|重试|再试|可用|放回|回到|解锁)\s*$')
_ZH_CUE_AFTER = re.compile(r'^\s*(?:恢复|重置|重试|再试|可用|回来|解除|解锁)')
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


def _instant(match) -> datetime | None:
    """把日期匹配变成 UTC 时刻：带偏移的按时区换算，写坏的日期跳过。"""
    year, month, day, hour, minute, second = (
        int(match.group(1)), int(match.group(2)), int(match.group(3)),
        int(match.group(4) or 0), int(match.group(5) or 0), int(match.group(6) or 0))
    try:
        moment = datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    except ValueError:
        return None
    zone = match.group(7)
    if not zone or zone in ('Z', 'z'):
        return moment
    sign = 1 if zone[0] == '+' else -1
    digits = zone[1:].replace(':', '')
    return moment - sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:4]))


def _recovery_cue_around(text: str, match) -> bool:
    """日期只有挨着恢复说法才算恢复时间；日志时间戳、链接里的日期不算。"""
    before, after = text[:match.start()], text[match.end():]
    return bool(_EN_CUE_BEFORE.search(before) or _ZH_CUE_BEFORE.search(before)
                or _ZH_CUE_AFTER.match(after))


def _zh_direction_ok(text: str, match) -> bool:
    """中文相对式：「N 天前」是过去，不算恢复；「后」算；光杆数字要挨着恢复说法。"""
    direction = match.group(3)
    if direction == '前':
        return False
    if direction == '后':
        return True
    return bool(_ZH_CUE_BEFORE.search(text[:match.start()])
                or _ZH_CUE_AFTER.match(text[match.end():]))


def _relative_instant(match, now: datetime):
    """「N 单位后」换算成时刻；换算不了（时长溢出等）就跳过这条候选。"""
    try:
        return now + timedelta(seconds=_unit_seconds(match.group(2)) * int(match.group(1)))
    except (OverflowError, ValueError, OSError):
        return None


def parse_recovery(text, now: datetime) -> str | None:
    """从诊断原文里读出预计恢复时间；只认表示恢复的说法，读不出来就是「未知」，不猜。

    一句话里有多个候选时取最近的未来那个；都已过去同样按「未知」记。
    换算不了的候选跳过，不让异常往外冒。
    """
    if not isinstance(text, str) or not text:
        return None
    candidates = []
    for match in ABSOLUTE_RE.finditer(text):
        if not _recovery_cue_around(text, match):
            continue
        moment = _instant(match)
        if moment is not None:
            candidates.append(moment)
    for match in EN_RELATIVE_RE.finditer(text):
        moment = _relative_instant(match, now)
        if moment is not None:
            candidates.append(moment)
    for match in ZH_RELATIVE_RE.finditer(text):
        if _zh_direction_ok(text, match):
            moment = _relative_instant(match, now)
            if moment is not None:
                candidates.append(moment)
    future = [moment for moment in candidates if moment > now]
    return iso(min(future)) if future else None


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


def entry_family(entry):
    """从登记项认出家族名；认不出就是 None。公开投影另做，这里只决定派不派。"""
    if isinstance(entry, dict) and isinstance(entry.get('family'), str) and entry['family']:
        return entry['family']
    return None


def _check_family(family) -> None:
    if not isinstance(family, str) or not FAMILY_RE.fullmatch(family):
        raise ValueError('invalid family name')


def _load(path: Path) -> dict:
    # 报错带文件名不带目录：登记卡住时操作员要知道删哪个文件，又不写家目录。
    name = path.name
    try:
        entry = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        raise  # 文件已消失由调用方当「本来就没有」处理
    except ValueError as exc:
        raise ValueError(f'malformed availability entry: {name}') from exc
    if not isinstance(entry, dict):
        raise ValueError(f'malformed availability entry: {name}')
    if public_entry(entry) is None:
        raise ValueError(f'malformed availability entry: {name}')
    if entry.get('family') != path.stem:
        raise ValueError(f'malformed availability entry: {name}')
    if _parse_timestamp(entry.get('last_seen')) is None:
        raise ValueError(f'malformed availability entry: {name}')
    return entry


def _lapsed(entry: dict, now: datetime) -> bool:
    recovery = entry['expected_recovery']
    if recovery != UNKNOWN:
        return _parse_timestamp(recovery) <= now
    return _parse_timestamp(entry['last_seen']) + timedelta(seconds=RECHECK_SECONDS) <= now


def _write_entry(path: Path, entry: dict) -> None:
    # 先写同目录临时文件再原子替换：并发读永远不会看到半截条目（fail-closed）。
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix='.' + path.stem, suffix='.tmp')
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            json.dump(entry, stream, ensure_ascii=False)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def mark(directory: Path, family: str, *, now: datetime,
         expected_recovery: str = UNKNOWN) -> dict:
    _check_family(family)
    if expected_recovery != UNKNOWN and _parse_timestamp(expected_recovery) is None:
        raise ValueError('invalid expected recovery time')
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    # 登记目录和同仓库的运行目录一样只给自己看（0o700），已经松了的也收紧。
    os.chmod(directory, 0o700)
    path = directory / f'{family}.json'
    try:
        current = _load(path) if path.is_file() else None
    except FileNotFoundError:
        current = None  # 并发 clear 刚删掉：当它本来就没有
    if current is not None and not _lapsed(current, now):
        # 同一次故障：起始时间不动；只有新读出的恢复时间才更新，观察时刻刷新。
        entry = dict(current, last_seen=iso(now))
        if expected_recovery != UNKNOWN:
            entry['expected_recovery'] = expected_recovery
    else:
        entry = {'family': family, 'state': STATE, 'since': iso(now),
                 'expected_recovery': expected_recovery, 'last_seen': iso(now)}
    _write_entry(path, entry)
    return entry


def clear(directory: Path, family: str) -> None:
    _check_family(family)
    path = Path(directory) / f'{family}.json'
    if path.is_file():
        path.unlink()


def active(directory: Path, *, now: datetime) -> list:
    """仍在生效的登记，按固定字段投影；登记读不到就不放行（fail-closed）。

    目录还不存在是「没有登记」（首次运行照常跑）；路径不是目录、读不动都往外抛，
    让这一轮停下，不带病放行。
    """
    directory = Path(directory)
    try:
        with os.scandir(directory) as entries:
            names = sorted(entry.name for entry in entries if entry.name.endswith('.json'))
    except FileNotFoundError:
        return []
    live = []
    for name in names:
        try:
            entry = _load(directory / name)
        except FileNotFoundError:
            continue  # 并发 clear 删掉的条目当它已经不存在；读不动的仍然整轮不放行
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
    write.add_argument('--expected-recovery', default=UNKNOWN,
                       # help 由 argparse 按 % 展开，日期格式里的 % 要写成 %%。
                       help=f'ISO（{DATE_FMT.replace("%", "%%")}）或「{UNKNOWN}」，缺省「{UNKNOWN}」')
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
