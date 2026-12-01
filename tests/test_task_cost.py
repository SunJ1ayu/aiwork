#!/usr/bin/env python3
"""执行方这一单的花费要看得见：记账事件口径、消息合计、离上限多远，都不写私人内容。"""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _no_egress  # noqa: E402,F401

from importlib.machinery import SourceFileLoader
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / 'bin'
task_cost = SourceFileLoader('task_cost', str(BIN / 'task-cost')).load_module()

FIXTURE = ROOT / 'tests' / 'fixtures' / 'task-cost-session.jsonl'
SESSION_ID = '11223344-5566-7788-99aa-bbccddeeff00'
# 夹具里的口径（来自真实会话形状，已匿名）：最后一个记账事件 vs 消息去重后最后快照合计。
COST_USD = 2.978239
MODEL_INPUT = 18100
MODEL_OUTPUT = 500
MODEL_CACHE_READ = 18432
MSG_INPUT = 21758
MSG_OUTPUT = 235
MSG_CACHE_READ = 32768
CANARY = 'CANARY-SECRET-7f3a91'


class ReadSession(unittest.TestCase):
    def test_last_cost_state_wins_and_keeps_model_breakdown(self):
        data = task_cost.read_session(FIXTURE)
        self.assertEqual(data['session_id'], SESSION_ID)
        self.assertEqual(data['cost_events'], 2)
        self.assertEqual(data['cost_usd'], COST_USD)
        self.assertTrue(data['has_unknown_model_cost'])
        model = data['models']['mimo-v2.6-pro']
        self.assertEqual(model['input_tokens'], MODEL_INPUT)
        self.assertEqual(model['output_tokens'], MODEL_OUTPUT)
        self.assertEqual(model['cache_read_input_tokens'], MODEL_CACHE_READ)
        self.assertEqual(model['cost_usd'], COST_USD)

    def test_message_tokens_dedup_by_message_id_taking_the_last_snapshot(self):
        data = task_cost.read_session(FIXTURE)
        self.assertEqual(data['message_count'], 3)
        self.assertEqual(data['message_tokens'],
                         {'input_tokens': MSG_INPUT, 'output_tokens': MSG_OUTPUT,
                          'cache_read_input_tokens': MSG_CACHE_READ,
                          'cache_creation_input_tokens': 0})
        # 把所有流式快照都加一遍的错账口径不是这个数：这是钉子。
        self.assertNotEqual(data['message_tokens']['output_tokens'], 393)

    def test_messages_after_the_last_cost_event_are_counted_separately(self):
        data = task_cost.read_session(FIXTURE)
        self.assertEqual(data['messages_after_cost'], 1)

    def test_without_cost_state_only_message_totals_remain(self):
        lines = [line for line in FIXTURE.read_text(encoding='utf-8').splitlines()
                 if '"cost-state"' not in line]
        self.assertTrue(lines)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'no-cost-state.jsonl'
            path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
            data = task_cost.read_session(path)
        self.assertIsNone(data['cost_usd'])
        self.assertEqual(data['cost_events'], 0)
        self.assertEqual(data['message_tokens']['input_tokens'], MSG_INPUT)
        self.assertEqual(data['messages_after_cost'], 0)

    def test_unparsable_lines_are_skipped_not_fatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'partial.jsonl'
            path.write_text(FIXTURE.read_text(encoding='utf-8')
                            + '{truncated line from a killed sess\n', encoding='utf-8')
            data = task_cost.read_session(path)
        self.assertEqual(data['cost_usd'], COST_USD)


class SessionDiscovery(unittest.TestCase):
    def test_explicit_session_file_wins(self):
        self.assertEqual(task_cost.find_session(Path('/nowhere'), explicit=FIXTURE), FIXTURE)

    def test_session_id_is_found_under_the_projects_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / 'some-slug' / f'{SESSION_ID}.jsonl'
            target.parent.mkdir(parents=True)
            target.write_text('{"type": "cost-state", "totalCostUSD": 1}\n', encoding='utf-8')
            self.assertEqual(task_cost.find_session(root, session_id=SESSION_ID), target)

    def test_falls_back_to_the_newest_transcript(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slug = root / 'some-slug'
            slug.mkdir()
            older = slug / 'aaaaaaaa-0000-0000-0000-000000000001.jsonl'
            newer = slug / 'bbbbbbbb-0000-0000-0000-000000000002.jsonl'
            older.write_text('{}\n', encoding='utf-8')
            newer.write_text('{}\n', encoding='utf-8')
            os.utime(older, (1700000000, 1700000000))
            os.utime(newer, (1800000000, 1800000000))
            self.assertEqual(task_cost.find_session(root), newer)

    def test_missing_explicit_file_is_an_error(self):
        with self.assertRaises(FileNotFoundError):
            task_cost.find_session(Path('/nowhere'),
                                   explicit=Path('/nowhere/absent.jsonl'))

    def test_missing_explicit_file_names_the_file_not_the_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(FileNotFoundError) as caught:
                task_cost.find_session(root, explicit=root / 'nested' / 'absent.jsonl')
            message = str(caught.exception)
            self.assertIn('absent.jsonl', message)
            self.assertNotIn(str(root), message)

    def test_empty_projects_root_says_nothing_about_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'projects'
            root.mkdir()
            with self.assertRaises(FileNotFoundError) as caught:
                task_cost.find_session(root)
            message = str(caught.exception)
            self.assertNotIn(str(root), message)
            self.assertNotIn(str(tmp), message)


class Report(unittest.TestCase):
    def report(self, **kwargs):
        return task_cost.format_report(task_cost.read_session(FIXTURE), **kwargs)

    def test_report_shows_both_measurement_sources_and_the_staleness(self):
        text = self.report()
        self.assertIn(f'会话 {SESSION_ID}', text)
        self.assertIn('task-cost-session.jsonl', text)
        self.assertIn('$2.978239', text)
        self.assertIn('18,100', text)
        self.assertIn('32,768', text)
        self.assertIn('此后新增 1 条', text)
        self.assertIn('记账事件口径', text)
        self.assertIn('消息合计', text)

    def test_limit_distance_under_and_over(self):
        self.assertIn('还差 $0.021761 USD', self.report(limit=3.0))
        self.assertIn('已超 $0.478239 USD', self.report(limit=2.5))
        self.assertNotIn('已超', self.report(limit=3.0))

    def test_cny_conversion_shows_cost_limit_and_distance(self):
        text = self.report(limit=2.5, cny_per_usd=7.2)
        self.assertIn('21.44', text)
        self.assertIn('18.00', text)
        self.assertIn('3.44', text)
        self.assertIn('7.2', text)

    def test_unknown_model_cost_is_flagged_honestly(self):
        self.assertIn('价目未知', self.report())
        data = task_cost.read_session(FIXTURE)
        data['has_unknown_model_cost'] = False
        self.assertNotIn('价目未知', task_cost.format_report(data))

    def test_report_never_repeats_content_paths_or_secrets(self):
        text = self.report(limit=2.5, cny_per_usd=7.2)
        self.assertNotIn(CANARY, text)
        self.assertNotIn('/srv', text)
        self.assertNotIn('fixture-user', text)
        self.assertNotIn('~/', text)

    def test_without_cost_state_the_report_says_so_and_keeps_usage(self):
        lines = [line for line in FIXTURE.read_text(encoding='utf-8').splitlines()
                 if '"cost-state"' not in line]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'no-cost-state.jsonl'
            path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
            data = task_cost.read_session(path)
            text = task_cost.format_report(data, limit=1.0)
        self.assertIn('尚无记账事件', text)
        self.assertIn('21,758', text)
        self.assertIn('无法比较', text)

    def test_missing_or_non_numeric_cost_shows_unknown_instead_of_crashing(self):
        # 价目未知时 costUSD 可能缺失或不是数字：报告照实说「未知」，不能崩在格式化上。
        lines = [
            json.dumps({'type': 'cost-state', 'hasUnknownModelCost': True,
                        'totalCostUSD': None,
                        'modelUsage': {'demo-model': {'inputTokens': 10, 'outputTokens': 2,
                                                      'cacheReadInputTokens': 0,
                                                      'cacheCreationInputTokens': 0}}}),
            json.dumps({'type': 'cost-state', 'hasUnknownModelCost': True,
                        'totalCostUSD': 'N/A',
                        'modelUsage': {'demo-model': {'inputTokens': 10, 'outputTokens': 2,
                                                      'cacheReadInputTokens': 0,
                                                      'cacheCreationInputTokens': 0,
                                                      'costUSD': 'N/A'}}}),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'unknown-cost.jsonl'
            path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
            data = task_cost.read_session(path)
            text = task_cost.format_report(data, limit=1.0)
        self.assertIn('模型 demo-model：价目未知', text)
        self.assertIn('记账事件未给出合计数字', text)
        self.assertIn('无法比较', text)
        self.assertIn('10', text)


class CommandLine(unittest.TestCase):
    def run_cli(self, *argv, env):
        return subprocess.run([str(BIN / 'task-cost'), *argv],
                              text=True, capture_output=True, timeout=30, env=env)

    def test_reports_and_exits_zero_even_over_the_limit(self):
        env = dict(os.environ, CLAUDE_CODE_SESSION_ID='unused')
        over = self.run_cli('--session', str(FIXTURE), '--limit', '1', env=env)
        self.assertEqual(over.returncode, 0, over.stderr)
        self.assertIn('已超', over.stdout)
        under = self.run_cli('--session', str(FIXTURE), '--limit', '10', env=env)
        self.assertEqual(under.returncode, 0, under.stderr)
        self.assertIn('还差', under.stdout)

    def test_discovers_the_session_id_under_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            target = home / '.claude' / 'projects' / 'some-slug' / f'{SESSION_ID}.jsonl'
            target.parent.mkdir(parents=True)
            target.write_text(FIXTURE.read_text(encoding='utf-8'), encoding='utf-8')
            env = dict(os.environ, HOME=str(home), CLAUDE_CODE_SESSION_ID=SESSION_ID)
            ran = self.run_cli(env=env)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertIn(f'会话 {SESSION_ID}', ran.stdout)
        self.assertIn('$2.978239', ran.stdout)

    def test_missing_session_exits_nonzero_without_secrets(self):
        env = dict(os.environ, HOME='/nonexistent-home-for-tests')
        env.pop('CLAUDE_CODE_SESSION_ID', None)
        ran = self.run_cli('--session', '/nonexistent-home-for-tests/absent.jsonl', env=env)
        self.assertNotEqual(ran.returncode, 0)
        self.assertEqual(ran.stdout, '')

    def test_error_output_never_names_directory_paths(self):
        env = dict(os.environ, HOME='/nonexistent-home-for-tests')
        env.pop('CLAUDE_CODE_SESSION_ID', None)
        explicit = self.run_cli('--session', '/nonexistent-home-for-tests/deep/absent.jsonl', env=env)
        self.assertNotEqual(explicit.returncode, 0)
        self.assertEqual(explicit.stdout, '')
        self.assertIn('absent.jsonl', explicit.stderr)
        self.assertNotIn('nonexistent-home-for-tests', explicit.stderr)
        missing = self.run_cli(env=env)
        self.assertNotEqual(missing.returncode, 0)
        self.assertEqual(missing.stdout, '')
        self.assertNotIn('nonexistent-home-for-tests', missing.stderr)
        self.assertNotIn('claude/projects', missing.stderr)


if __name__ == '__main__':
    unittest.main()
