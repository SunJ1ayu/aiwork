#!/usr/bin/env python3
"""家族暂不可用登记：只存固定字段、派活前先查，恢复按时间到点或交卷清除。"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _no_egress  # noqa: E402,F401

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / 'bin'
sys.path.insert(0, str(BIN))
spec = importlib.util.spec_from_file_location('family_availability', BIN / '_family_availability.py')
fa = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fa)

FIXED_KEYS = {'family', 'state', 'since', 'expected_recovery'}
T0 = datetime(2026, 11, 26, 12, 0, 0, tzinfo=timezone.utc)


def entry(**overrides):
    value = {'family': 'moonshot', 'state': '暂不可用',
             'since': fa.iso(T0), 'expected_recovery': '未知'}
    value.update(overrides)
    return value


class FixedFields(unittest.TestCase):
    def test_public_entry_projects_exactly_the_fixed_fields(self):
        projected = fa.public_entry(entry(last_seen=f'{fa.iso(T0)}', reason='/srv/private token: invalid'))
        self.assertIsNotNone(projected)
        self.assertEqual(set(projected), FIXED_KEYS)
        self.assertEqual(projected, {'family': 'moonshot', 'state': '暂不可用',
                                     'since': fa.iso(T0), 'expected_recovery': '未知'})

    def test_public_entry_drops_invalid_values_and_bad_names(self):
        self.assertIsNone(fa.public_entry(entry(family='/srv/fixture-user')))
        self.assertIsNone(fa.public_entry(entry(family='Moonshot')))
        self.assertIsNone(fa.public_entry(entry(since='11-26')))
        self.assertIsNone(fa.public_entry(entry(expected_recovery='unknown')))
        self.assertIsNone(fa.public_entry(entry(state='不可用')))
        self.assertIsNone(fa.public_entry({k: v for k, v in entry().items() if k != 'since'}))
        # 多余字段只是不跟着走，整条不算坏登记；坏日期才是坏登记。
        self.assertEqual(fa.public_entry(entry(failure_kind='quota')), entry())
        self.assertIsNone(fa.public_entry(entry(expected_recovery='2026-13-99T00:00:00Z')))

    def test_mark_stores_fixed_fields_plus_internal_clock_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            got = fa.mark(Path(tmp), 'moonshot', now=T0, expected_recovery='未知')
            self.assertEqual(fa.public_entry(got), entry())
            raw = json.loads((Path(tmp) / 'moonshot.json').read_text(encoding='utf-8'))
            self.assertEqual(set(raw), FIXED_KEYS | {'last_seen'})
            self.assertEqual(raw['last_seen'], fa.iso(T0))

    def test_family_names_are_validated_before_becoming_filenames(self):
        with tempfile.TemporaryDirectory() as tmp:
            for bad in ('../evil', 'a/b', '', 'A', 'x' * 40, '.hidden', 'x y'):
                with self.subTest(family=bad):
                    with self.assertRaises(ValueError):
                        fa.mark(Path(tmp), bad, now=T0, expected_recovery='未知')
            self.assertEqual(list(Path(tmp).iterdir()), [])


class RecoveryParsing(unittest.TestCase):
    def test_absolute_dates_stated_as_recovery(self):
        self.assertEqual(fa.parse_recovery('limit reached, back on 2026-12-08', T0),
                         '2026-12-08T00:00:00Z')
        self.assertEqual(fa.parse_recovery('resume at 2026-12-08T06:30:00', T0),
                         '2026-12-08T06:30:00Z')

    def test_log_timestamps_and_bare_dates_are_not_recovery_times(self):
        # 汇总核实记录的几种输入：日志时间戳、链接里的日期、裸日期都不表示恢复。
        self.assertEqual(fa.parse_recovery(
            '[2026-11-26T12:00:00Z] 429 usage limit reached; resets in 4 days', T0),
            fa.iso(T0 + timedelta(days=4)))
        self.assertEqual(fa.parse_recovery(
            '2026-11-26T11:59:59.123456Z ERROR …usage limit. try again in 4 days', T0),
            fa.iso(T0 + timedelta(days=4)))
        self.assertEqual(fa.parse_recovery(
            '2026-11-26T11:59:59Z 429; resets in 4 days', T0),
            fa.iso(T0 + timedelta(days=4)))
        self.assertEqual(fa.parse_recovery(
            '429; resets in 4 days. time: 2026-12-01T03:00:00Z',
            datetime(2026, 12, 1, 4, 0, 0, tzinfo=timezone.utc)),
            '2026-12-05T04:00:00Z')
        self.assertIsNone(fa.parse_recovery(
            '2026-12-01T03:00:00Z request failed with 429 rate_limit',
            datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)))
        self.assertIsNone(fa.parse_recovery(
            'rate limit hit; see https://example/2026-12-15 maintenance', T0))
        self.assertIsNone(fa.parse_recovery('2026/12/08 06:30', T0))
        self.assertEqual(fa.parse_recovery('resets in 4 days or 2026-12-08', T0),
                         fa.iso(T0 + timedelta(days=4)))

    def test_unrelated_in_phrases_do_not_suppress_a_family(self):
        # expire in …、Minimum … in … 都不是恢复说法：读不出就是「未知」。
        self.assertIsNone(fa.parse_recovery(
            'Warning: this token will expire in 4 days; 429 rate limit exceeded', T0))
        self.assertIsNone(fa.parse_recovery(
            'Minimum 30 seconds between requests; quota exceeded', T0))

    def test_past_direction_is_not_a_recovery_time(self):
        self.assertIsNone(fa.parse_recovery('额度 4 天前已用完', T0))
        self.assertIsNone(fa.parse_recovery('约 4 天前', T0))

    def test_timezone_offsets_are_converted_to_utc(self):
        self.assertEqual(fa.parse_recovery('resets at 2026-11-27T08:00:00+09:00', T0),
                         '2026-11-26T23:00:00Z')
        self.assertEqual(fa.parse_recovery('resume at 2026-12-08T06:30:00-05:00', T0),
                         '2026-12-08T11:30:00Z')

    def test_nearest_future_recovery_wins_and_past_only_means_unknown(self):
        self.assertEqual(fa.parse_recovery('resets in 4 days; try again in 2 days', T0),
                         fa.iso(T0 + timedelta(days=2)))
        self.assertIsNone(fa.parse_recovery('back on 2026-11-20', T0))

    def test_relative_english_needs_a_reset_cue(self):
        self.assertEqual(fa.parse_recovery('usage limit reached; resets in 4 days', T0),
                         fa.iso(T0 + timedelta(days=4)))
        self.assertEqual(fa.parse_recovery('Please try again in 5 hours', T0),
                         fa.iso(T0 + timedelta(hours=5)))
        self.assertEqual(fa.parse_recovery('retry in 30 seconds', T0),
                         fa.iso(T0 + timedelta(seconds=30)))
        self.assertEqual(fa.parse_recovery('weekly limit, available in 2 weeks', T0),
                         fa.iso(T0 + timedelta(weeks=2)))
        # 裸的天数不是恢复时间：正文或闲聊里「4 days」不算。
        self.assertIsNone(fa.parse_recovery('it was 4 days ago', T0))

    def test_relative_chinese_forms(self):
        self.assertEqual(fa.parse_recovery('约 4 天', T0), fa.iso(T0 + timedelta(days=4)))
        self.assertEqual(fa.parse_recovery('5 小时后恢复', T0), fa.iso(T0 + timedelta(hours=5)))
        self.assertEqual(fa.parse_recovery('额度用完，10 分钟后重试', T0),
                         fa.iso(T0 + timedelta(minutes=10)))
        self.assertEqual(fa.parse_recovery('约 2 周', T0), fa.iso(T0 + timedelta(weeks=2)))

    def test_unparseable_text_is_unknown(self):
        for text in ('', 'quota exceeded', 'balance low', 'resets later', '429'):
            with self.subTest(text=text):
                self.assertIsNone(fa.parse_recovery(text, T0))

    def test_huge_recovery_durations_read_as_unknown_without_raising(self):
        # 恢复时长大到换算溢出：读不出就是「未知」，不让异常往外冒穿到收尾。
        for text in ('429; try again in 99999999999 days',
                     'resets in 9999999999999999999999 weeks',
                     '99999999999 天后恢复'):
            with self.subTest(text=text):
                self.assertIsNone(fa.parse_recovery(text, T0))
        with tempfile.TemporaryDirectory() as tmp:
            got = fa.learn(Path(tmp), {'family': 'moonshot', 'failure_kind': 'quota'},
                           diagnostic='429; try again in 99999999999 days', now=T0)
            self.assertEqual(got['expected_recovery'], '未知')

class Lifecycle(unittest.TestCase):
    def test_entry_is_active_until_expected_recovery_then_lapses(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            fa.mark(directory, 'moonshot', now=T0,
                    expected_recovery=f'2026-11-30T00:00:00Z')
            self.assertEqual([e['family'] for e in fa.active(directory, now=T0)], ['moonshot'])
            just_before = datetime(2026, 11, 30, 0, 0, 0, tzinfo=timezone.utc) - timedelta(seconds=1)
            self.assertEqual([e['family'] for e in fa.active(directory, now=just_before)], ['moonshot'])
            after = datetime(2026, 11, 30, 0, 0, 1, tzinfo=timezone.utc)
            self.assertEqual(fa.active(directory, now=after), [])

    def test_unknown_recovery_lapses_after_the_recheck_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            fa.mark(directory, 'cursor', now=T0, expected_recovery='未知')
            within = T0 + timedelta(seconds=fa.RECHECK_SECONDS) - timedelta(seconds=1)
            self.assertEqual([e['family'] for e in fa.active(directory, now=within)], ['cursor'])
            past = T0 + timedelta(seconds=fa.RECHECK_SECONDS) + timedelta(seconds=1)
            self.assertEqual(fa.active(directory, now=past), [])

    def test_remark_within_outage_keeps_since_and_refreshes_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            fa.mark(directory, 'moonshot', now=T0, expected_recovery='未知')
            later = T0 + timedelta(hours=1)
            fa.mark(directory, 'moonshot', now=later, expected_recovery=f'2026-11-30T00:00:00Z')
            active = fa.active(directory, now=later)
            self.assertEqual(active[0]['since'], fa.iso(T0))
            self.assertEqual(active[0]['expected_recovery'], '2026-11-30T00:00:00Z')
            # 新一次观察没给出恢复时间时，不清掉已有的估计。
            even_later = later + timedelta(hours=1)
            fa.mark(directory, 'moonshot', now=even_later, expected_recovery='未知')
            self.assertEqual(fa.active(directory, now=even_later)[0]['expected_recovery'],
                             '2026-11-30T00:00:00Z')

    def test_unknown_recheck_window_follows_the_latest_observation(self):
        # 恢复时间始终是「未知」时，6 小时重查窗口跟着最近一次观察走，
        # 不是从第一次登记算（RECHECK_SECONDS 定义在 _family_availability）。
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            fa.mark(directory, 'moonshot', now=T0, expected_recovery='未知')
            later = T0 + timedelta(hours=2)
            fa.mark(directory, 'moonshot', now=later, expected_recovery='未知')
            old_window = T0 + timedelta(seconds=fa.RECHECK_SECONDS + 1)
            self.assertEqual([e['family'] for e in fa.active(directory, now=old_window)], ['moonshot'])
            within = later + timedelta(seconds=fa.RECHECK_SECONDS - 1)
            self.assertEqual([e['family'] for e in fa.active(directory, now=within)], ['moonshot'])
            past = later + timedelta(seconds=fa.RECHECK_SECONDS + 1)
            self.assertEqual(fa.active(directory, now=past), [])

    def test_remark_after_lapse_starts_a_new_outage(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            fa.mark(directory, 'moonshot', now=T0, expected_recovery='未知')
            again = T0 + timedelta(seconds=fa.RECHECK_SECONDS + 60)
            fa.mark(directory, 'moonshot', now=again, expected_recovery='未知')
            active = fa.active(directory, now=again)
            self.assertEqual(active[0]['since'], fa.iso(again))

    def test_clear_removes_the_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            fa.mark(directory, 'moonshot', now=T0, expected_recovery='未知')
            fa.clear(directory, 'moonshot')
            self.assertEqual(fa.active(directory, now=T0), [])
            fa.clear(directory, 'moonshot')  # 幂等

    def test_active_refuses_corrupt_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / 'moonshot.json').write_text('{not json', encoding='utf-8')
            with self.assertRaises(ValueError):
                fa.active(directory, now=T0)


class LearnFromResults(unittest.TestCase):
    def learn(self, directory, kind, *, diagnostic='', now=T0):
        return fa.learn(directory, {'family': 'moonshot', 'failure_kind': kind},
                        diagnostic=diagnostic, now=now)

    def test_quota_and_rate_limit_failures_mark_the_family(self):
        for kind in ('quota', 'rate_limit'):
            with self.subTest(kind=kind):
                with tempfile.TemporaryDirectory() as tmp:
                    directory = Path(tmp)
                    self.learn(directory, kind)
                    self.assertEqual([e['family'] for e in fa.active(directory, now=T0)], ['moonshot'])

    def test_delivered_result_clears_the_family(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.learn(directory, 'quota')
            self.learn(directory, 'none')
            self.assertEqual(fa.active(directory, now=T0), [])

    def test_other_failure_kinds_do_not_mark(self):
        for kind in ('timeout', 'runtime', 'auth', 'no_verdict', 'identity_mismatch'):
            with self.subTest(kind=kind):
                with tempfile.TemporaryDirectory() as tmp:
                    directory = Path(tmp)
                    self.learn(directory, kind)
                    self.assertEqual(fa.active(directory, now=T0), [])

    def test_recovery_comes_from_our_diagnostic_not_the_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.learn(directory, 'rate_limit', diagnostic='429; resets in 4 days')
            active = fa.active(directory, now=T0)
            self.assertEqual(active[0]['expected_recovery'], fa.iso(T0 + timedelta(days=4)))
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.learn(directory, 'quota', diagnostic='')
            active = fa.active(directory, now=T0)
            self.assertEqual(active[0]['expected_recovery'], '未知')

    def test_timestamped_diagnostics_keep_the_family_marked(self):
        # 核实记录的根因路径：日志时间戳不是恢复时间，登记不能因此立刻失效。
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.learn(directory, 'rate_limit',
                       diagnostic='[2026-11-26T12:00:00Z] 429 usage limit reached; resets in 4 days')
            active = fa.active(directory, now=T0)
            self.assertEqual([e['family'] for e in active], ['moonshot'])
            self.assertEqual(active[0]['expected_recovery'], fa.iso(T0 + timedelta(days=4)))
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.learn(directory, 'quota',
                       diagnostic='2026-11-26T11:59:59Z request failed with 429 rate_limit')
            active = fa.active(directory, now=T0)
            self.assertEqual([e['family'] for e in active], ['moonshot'])
            self.assertEqual(active[0]['expected_recovery'], '未知')

    def test_results_without_family_or_failure_kind_learn_nothing(self):
        # 旧格式和替身的腿结果可能没有 family / failure_kind：不炸，也不写登记。
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for result in ({'model': 'gpt-5.6'}, {'family': 'moonshot'},
                           {'failure_kind': 'quota'}):
                with self.subTest(result=result):
                    self.assertIsNone(fa.learn(directory, result, now=T0))
            self.assertEqual(fa.active(directory, now=T0), [])


class EntryFamily(unittest.TestCase):
    def test_entry_family_recognizes_the_family_field(self):
        self.assertEqual(fa.entry_family(entry()), 'moonshot')
        self.assertIsNone(fa.entry_family({'state': '暂不可用'}))
        self.assertIsNone(fa.entry_family({'family': ''}))
        self.assertIsNone(fa.entry_family({'family': 5}))
        self.assertIsNone(fa.entry_family('moonshot'))
        self.assertIsNone(fa.entry_family(None))


class Storage(unittest.TestCase):
    def test_ledger_directory_is_private_like_the_sibling_run_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / 'ledger'
            fa.mark(directory, 'moonshot', now=T0, expected_recovery='未知')
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)

    def test_existing_loose_directory_is_tightened(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / 'ledger'
            directory.mkdir()
            directory.chmod(0o755)
            fa.mark(directory, 'moonshot', now=T0, expected_recovery='未知')
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)

    def test_mark_replaces_the_entry_atomically(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            fa.mark(directory, 'moonshot', now=T0, expected_recovery='未知')
            with mock.patch.object(os, 'replace', wraps=os.replace) as wrapped:
                fa.mark(directory, 'moonshot', now=T0 + timedelta(hours=1),
                        expected_recovery='未知')
            self.assertTrue(wrapped.called, '登记要靠原子替换落盘，不能就地截断重写')
            self.assertEqual([p.name for p in directory.iterdir()], ['moonshot.json'])

    def test_failed_write_keeps_the_previous_entry_and_no_leftovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            fa.mark(directory, 'moonshot', now=T0, expected_recovery='2026-11-30T00:00:00Z')
            with mock.patch.object(os, 'replace', side_effect=OSError('disk full')):
                with self.assertRaises(OSError):
                    fa.mark(directory, 'moonshot', now=T0 + timedelta(hours=1),
                            expected_recovery='未知')
            self.assertEqual([p.name for p in directory.iterdir()], ['moonshot.json'])
            active = fa.active(directory, now=T0)
            self.assertEqual(active[0]['expected_recovery'], '2026-11-30T00:00:00Z')

    def test_entries_vanished_between_listing_and_read_are_ignored(self):
        # 并发 clear 删掉的条目当它已经不存在；损坏读不动仍然整轮不放行（fail-closed）。
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            fa.mark(directory, 'moonshot', now=T0, expected_recovery='未知')
            with mock.patch.object(fa, '_load', side_effect=FileNotFoundError('moonshot.json')):
                self.assertEqual(fa.active(directory, now=T0), [])
            self.assertEqual([e['family'] for e in fa.active(directory, now=T0)], ['moonshot'])
            (directory / 'cursor.json').write_text('{not json', encoding='utf-8')
            with self.assertRaises(ValueError):
                fa.active(directory, now=T0)

    def test_corrupt_entry_errors_name_the_file_not_the_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / 'moonshot.json').write_text('{not json', encoding='utf-8')
            with self.assertRaises(ValueError) as caught:
                fa.active(directory, now=T0)
            message = str(caught.exception)
            self.assertIn('moonshot.json', message)
            self.assertNotIn(str(directory), message)

    def test_missing_ledger_directory_is_an_empty_ledger(self):
        # 首次运行目录还不存在是「没有登记」，照常放行，不停轮。
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(fa.active(Path(tmp) / 'absent', now=T0), [])

    def test_ledger_path_occupied_by_a_file_fails_closed(self):
        # 路径被占、不是目录都算登记读不到：往外抛让整轮停下，不当「没有登记」放行。
        with tempfile.TemporaryDirectory() as tmp:
            occupied = Path(tmp) / 'ledger'
            occupied.write_text('x', encoding='utf-8')
            with self.assertRaises(OSError):
                fa.active(occupied, now=T0)

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0,
                     'root 不受目录权限约束，测不到读不动')
    def test_unreadable_ledger_directory_fails_closed(self):
        # 没读权限也算读不到：往外抛，不放行（文档写的「登记读不到时这一轮停止」）。
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / 'ledger'
            fa.mark(directory, 'moonshot', now=T0, expected_recovery='未知')
            os.chmod(directory, 0o000)
            try:
                with self.assertRaises(OSError):
                    fa.active(directory, now=T0)
            finally:
                os.chmod(directory, 0o700)


class CommandLine(unittest.TestCase):
    def run_cli(self, *argv, env):
        return subprocess.run([str(BIN / 'family-availability'), *argv],
                              text=True, capture_output=True, timeout=30, env=env)

    def test_show_mark_clear_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, AIWORK_DATA_DIR=tmp)
            shown = self.run_cli('show', env=env)
            self.assertEqual(shown.returncode, 0, shown.stderr)
            self.assertEqual(json.loads(shown.stdout), [])
            marked = self.run_cli('mark', '--family', 'moonshot',
                                  '--expected-recovery', '未知', env=env)
            self.assertEqual(marked.returncode, 0, marked.stderr)
            shown = self.run_cli('show', env=env)
            self.assertEqual(json.loads(shown.stdout),
                             [{'family': 'moonshot', 'state': '暂不可用',
                               'since': json.loads(shown.stdout)[0]['since'],
                               'expected_recovery': '未知'}])
            entry = json.loads(shown.stdout)[0]
            self.assertEqual(set(entry), FIXED_KEYS)
            cleared = self.run_cli('clear', '--family', 'moonshot', env=env)
            self.assertEqual(cleared.returncode, 0, cleared.stderr)
            self.assertEqual(json.loads(self.run_cli('show', env=env).stdout), [])

    def test_mark_rejects_a_non_iso_recovery_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, AIWORK_DATA_DIR=tmp)
            bad = self.run_cli('mark', '--family', 'moonshot',
                               '--expected-recovery', '下周', env=env)
            self.assertNotEqual(bad.returncode, 0)
            self.assertEqual(json.loads(self.run_cli('show', env=env).stdout), [])

    def test_mark_without_expected_recovery_defaults_to_unknown(self):
        # README 把 --expected-recovery 写成可选：恢复时间没读出来就登「未知」。
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, AIWORK_DATA_DIR=tmp)
            marked = self.run_cli('mark', '--family', 'moonshot', env=env)
            self.assertEqual(marked.returncode, 0, marked.stderr)
            entry = json.loads(self.run_cli('show', env=env).stdout)[0]
            self.assertEqual(entry['expected_recovery'], '未知')
            self.assertEqual(set(entry), FIXED_KEYS)

    def test_every_cli_help_renders(self):
        # argparse 用 % 展开 help；help 里写裸 %Y-%m-%d 会在渲染帮助（3.14 起连
        # add_argument 都查）时炸，任何调用都出不来结果。
        cases = [(BIN / 'family-availability', argv)
                 for argv in (['--help'], ['show', '--help'], ['mark', '--help'],
                              ['clear', '--help'])]
        cases.append((BIN / 'task-cost', ['--help']))
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, AIWORK_DATA_DIR=tmp)
            for script, argv in cases:
                with self.subTest(script=script.name, argv=argv):
                    done = subprocess.run([str(script), *argv], text=True,
                                          capture_output=True, timeout=30, env=env)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertTrue(done.stdout.strip())


if __name__ == '__main__':
    unittest.main()
