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
        self.assertIsNone(fa.public_entry({'family': 'moonshot', 'state': '暂不可用',
                                           'since': fa.iso(T0), 'expected_recovery': fa.iso(T0),
                                           'failure_kind': 'quota'} and
                                          {'family': 'moonshot', 'state': '暂不可用',
                                           'since': fa.iso(T0), 'expected_recovery': '2026-13-99T00:00:00Z'}))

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
    def test_absolute_dates(self):
        self.assertEqual(fa.parse_recovery('limit reached, back on 2026-12-08', T0),
                         '2026-12-08T00:00:00Z')
        self.assertEqual(fa.parse_recovery('resume at 2026-12-08T06:30:00', T0),
                         '2026-12-08T06:30:00Z')
        self.assertEqual(fa.parse_recovery('2026/12/08 06:30', T0),
                         '2026-12-08T06:30:00Z')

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

    def test_absolute_wins_over_relative(self):
        self.assertEqual(fa.parse_recovery('resets in 4 days or 2026-12-08', T0),
                         '2026-12-08T00:00:00Z')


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
            # 观察时刻刷新：未知重查窗口跟着新观察走。
            self.assertEqual([e['family'] for e in fa.active(
                directory, now=even_later + timedelta(seconds=fa.RECHECK_SECONDS - 1))], ['moonshot'])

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

    def test_results_without_family_or_failure_kind_learn_nothing(self):
        # 旧格式和替身的腿结果可能没有 family / failure_kind：不炸，也不写登记。
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for result in ({'model': 'gpt-5.6'}, {'family': 'moonshot'},
                           {'failure_kind': 'quota'}):
                with self.subTest(result=result):
                    self.assertIsNone(fa.learn(directory, result, now=T0))
            self.assertEqual(fa.active(directory, now=T0), [])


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
