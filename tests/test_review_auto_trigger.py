#!/usr/bin/env python3
"""自动触发：登记执行方开的 PR、当前 head CI 绿、这一 head 还没派过一轮的自己派
一轮，执行方不交接、不自报家族。别人开的、草稿、CI 没绿的不派；同一 head 自动派
只派一轮（退出 2 也算派过一轮），head 变了算新的一轮；一张读不到当前状态的不判
不派、下次再看，不带走其余各张；评审标签触发照常能派，两种触发共用按 head 的去重
记录。作者家族不靠自报：只用关卡从推送记录认定的排除清单。开放 PR 列表走真实的
分页读取（桩只换对 GitHub 的请求），超过一页的那张也派；列表项就能判掉的不读关卡
状态；线程池按容量设上限；派前复查草稿。"""
import base64
import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _no_egress  # noqa: E402,F401

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
loader = importlib.machinery.SourceFileLoader('auto_trigger', str(ROOT / 'bin/review-auto-worker'))
spec = importlib.util.spec_from_loader(loader.name, loader)
worker = importlib.util.module_from_spec(spec)
loader.exec_module(worker)

# 真实的分页读取（bin/review-pr 的 github_items）：桩只替换它对 GitHub 的请求
# 函数，不替换分页函数本身。
pr_loader = importlib.machinery.SourceFileLoader('review_pr_paging', str(ROOT / 'bin/review-pr'))
pr_spec = importlib.util.spec_from_loader(pr_loader.name, pr_loader)
review_pr = importlib.util.module_from_spec(pr_spec)
pr_loader.exec_module(review_pr)

POLICY = {'owner': 'SunJ1ayu', 'builders': {'builder': 'openai', 'other': 'deepseek'},
          'modification_rounds': {'summary_account': 'SunJ1ayuBoT'}}


def pr(number=1, author='builder', draft=False):
    # 拉取列表里的当前 PR 事实：谁开的、是不是草稿。
    return {'number': number, 'user': {'login': author}, 'draft': draft}


def gate_state(head, green=True, excluded=None, author_line='✅ G4 作者:builder(openai)'):
    # 关卡状态：CI 绿不绿只认 G1；作者排除清单只用关卡给的，不自报、不追加。
    return {'head': head, 'policy_sha': 'b' * 40,
            'gate': {'summary': ('✅ G1 CI(ci.yml)在当前 head 上通过' if green
                                else '❌ G1 CI 没通过:fixture') + '\n' + author_line},
            'excluded': ['openai'] if excluded is None else excluded}


def session():
    return type('Session', (), {'network_read': staticmethod(lambda operation: operation())})()


def policy_api(extra=None, states=None, pulls_list=()):
    content = base64.b64encode(json.dumps(POLICY).encode()).decode()
    states = states if states is not None else {}

    def github(token, endpoint):
        if endpoint == 'repos/example/repo':
            return {'default_branch': 'main'}
        return {'sha': 'b' * 40, 'content': content}

    def read_dispatch_state(repository, number):
        # 读状态的口子只收仓库和 PR 号：作者家族没有执行方传进来的通道。
        value = states[number]
        if isinstance(value, Exception):
            raise value
        return value

    api = {'_leg_session': session(),
           'review_token': lambda repository: 'token',
           'github': github,
           'read_dispatch_state': read_dispatch_state,
           'github_items': lambda token, endpoint: iter(pulls_list)}
    api.update(extra or {})
    return api


def record_round(rounds):
    # 自定义 run_round 桩按契约返回这一轮的结果（0 = 派成）；「派成没有」看结果。
    def run(settings, number):
        rounds.append(number)
        return 0
    return run


class AutoPlan(unittest.TestCase):
    """派不派的判定只看现成事实：谁开的、是不是草稿、CI 绿不绿、这一 head
    派过没有；不读网络、不写公开记录。"""

    def test_registered_green_unreviewed_pr_dispatches(self):
        self.assertEqual(worker.AutoReason.DISPATCH,
                         worker.auto_reason(pr(), gate_state('a' * 40),
                                            registered={'builder'}, shielded=False))

    def test_unregistered_draft_or_not_green_never_dispatch(self):
        self.assertEqual(worker.AutoReason.NOT_REGISTERED,
                         worker.auto_reason(pr(author='outsider'), gate_state('a' * 40),
                                            registered={'builder'}, shielded=False))
        self.assertEqual(worker.AutoReason.DRAFT,
                         worker.auto_reason(pr(draft=True), gate_state('a' * 40),
                                            registered={'builder'}, shielded=False))
        self.assertEqual(worker.AutoReason.NOT_GREEN,
                         worker.auto_reason(pr(), gate_state('a' * 40, green=False),
                                            registered={'builder'}, shielded=False))
        # 几条不派的理由谁先谁后不改变「不派」。
        self.assertEqual(worker.AutoReason.NOT_REGISTERED,
                         worker.auto_reason(pr(author='outsider', draft=True),
                                            gate_state('a' * 40, green=False),
                                            registered={'builder'}, shielded=True))

    def test_handled_round_shields_the_head_and_a_new_head_gets_a_new_round(self):
        head = 'a' * 40
        # 退出 0（收尾或到底线）和 2（派完但合格 PASS 不到底线）都算派过一轮：
        # 自动派不派第二轮，补派走评审标签。提交点之后停住（1）和进行中没完成
        # 标记的不挡：失败、中断恢复照旧能再派。
        self.assertTrue(worker.auto_shield({'pr': 1, 'head': head, 'state': 'finished',
                                            'entry_exit': 0}, head, 1))
        self.assertTrue(worker.auto_shield({'pr': 1, 'head': head, 'state': 'finished',
                                            'entry_exit': 2}, head, 1))
        self.assertFalse(worker.auto_shield({'pr': 1, 'head': head, 'state': 'finished',
                                             'entry_exit': 1}, head, 1))
        self.assertFalse(worker.auto_shield({'pr': 1, 'head': head, 'state': 'started'}, head, 1))
        # 明确补派改写已派记录时带上的完成标记照样挡（退出 2 也算派过一轮）。
        self.assertTrue(worker.auto_shield({'pr': 1, 'head': head, 'state': 'started',
                                            'completed_entry_exit': 2}, head, 1))
        self.assertFalse(worker.auto_shield({'pr': 1, 'head': head, 'state': 'started',
                                             'completed_entry_exit': 1}, head, 1))
        # 挡板只认同一张 PR 的同一 head：别的张、别的 head 都不挡。
        self.assertFalse(worker.auto_shield({'pr': 2, 'head': head, 'state': 'finished',
                                             'entry_exit': 0}, head, 1))
        self.assertFalse(worker.auto_shield({'pr': 1, 'head': 'b' * 40, 'state': 'finished',
                                             'entry_exit': 0}, head, 1))
        self.assertEqual(worker.AutoReason.DISPATCHED,
                         worker.auto_reason(pr(), gate_state(head), registered={'builder'},
                                            shielded=True))
        self.assertEqual(worker.AutoReason.DISPATCH,
                         worker.auto_reason(pr(), gate_state('b' * 40), registered={'builder'},
                                            shielded=False))


class ScanRounds(unittest.TestCase):
    def setUp(self):
        self.keep = tempfile.TemporaryDirectory()
        self.addCleanup(self.keep.cleanup)
        self.root = Path(self.keep.name)
        self.settings_path = self.root / 'settings.json'
        self.settings_path.write_text(json.dumps(
            {'checkout': str(self.root), 'programs': str(self.root),
             'repository': 'example/repo'}))
        self.rounds = []

    def scan(self, states, pulls_list):
        api = policy_api(states=states, pulls_list=pulls_list)
        with patch('_aiwork_config.data_path', side_effect=lambda name: self.root / 'data' / name):
            return worker.auto_scan(self.settings_path, api=api,
                                    run_round=record_round(self.rounds))

    def record(self, number, head, **facts):
        # 模拟这一轮的提交点：派过的 head 留下挡板记录（与评审标签同一份）。
        with patch('_aiwork_config.data_path', side_effect=lambda name: self.root / 'data' / name):
            _, control = worker.control_directory('example/repo', number)
        control.mkdir(mode=0o700, parents=True, exist_ok=True)
        worker.write_record(control / (head + '.json'),
                            dict({'pr': number, 'head': head, 'state': 'finished',
                                  'entry_exit': 0}, **facts))

    def test_ci_green_unreviewed_registered_pr_gets_a_round_with_no_executor_action(self):
        # 登记执行方开的、CI 绿、还没派过评审的：下一次定时检查自己派一轮，
        # 执行方不交接、不做任何事。
        self.scan({1: gate_state('a' * 40)}, [pr()])
        self.assertEqual(self.rounds, [1])

    def test_same_head_rounds_only_once_and_a_new_head_starts_a_new_round(self):
        self.scan({1: gate_state('a' * 40)}, [pr()])
        self.assertEqual(self.rounds, [1])
        self.record(1, 'a' * 40)
        self.scan({1: gate_state('a' * 40)}, [pr()])
        self.assertEqual(self.rounds, [1], '同一 head 自动派只派一轮')
        self.scan({1: gate_state('b' * 40)}, [pr()])
        self.assertEqual(self.rounds, [1, 1], 'head 变了算新的一轮')
        self.record(1, 'b' * 40, entry_exit=2)
        self.scan({1: gate_state('b' * 40)}, [pr()])
        self.assertEqual(self.rounds, [1, 1], '退出 2（派完但合格 PASS 不到底线）也算派过一轮')

    def test_unregistered_draft_and_not_green_never_get_a_round(self):
        self.scan({1: gate_state('a' * 40), 2: gate_state('b' * 40), 3: gate_state('c' * 40),
                   4: gate_state('d' * 40, green=False)},
                  [pr(1, author='outsider'), pr(2, draft=True), pr(3), pr(4)])
        self.assertEqual(self.rounds, [3], '别人开的、草稿、CI 没绿的不派')

    def test_unreadable_state_stalls_only_that_pr_and_the_rest_dispatch(self):
        self.scan({1: OSError('state unavailable'), 2: gate_state('b' * 40)}, [pr(1), pr(2)])
        self.assertEqual(self.rounds, [2], '一张读不到不带走其余各张')
        # 模拟 PR 2 这一轮的提交点（真实链路由轮次里的派发写挡板记录）。
        self.record(2, 'b' * 40)
        self.scan({1: gate_state('a' * 40), 2: gate_state('b' * 40)}, [pr(1), pr(2)])
        self.assertEqual(self.rounds, [2, 1], '下次再看：读到就派')

    def test_family_comes_from_the_gate_not_the_executor(self):
        # 读状态只传仓库和 PR 号、派轮只带 PR 号：执行方自报的家族没有去处。
        # 关卡认成什么作者、排除谁，只看关卡的清单。
        self.scan({1: gate_state('a' * 40, excluded=['openai'],
                                 author_line='✅ G4 作者:codex(openai)')}, [pr()])
        self.assertEqual(self.rounds, [1])

    def test_list_fields_filter_before_the_gate_state_read(self):
        # 谁开的、是不是草稿在列表项里已有：先按它们过滤，再读关卡状态——
        # 判掉的那张不花一次状态读取。
        reads = []
        api = policy_api(states={1: gate_state('a' * 40), 2: gate_state('b' * 40),
                                 3: gate_state('c' * 40)},
                         pulls_list=[pr(1, author='outsider'), pr(2, draft=True), pr(3)])
        inner = api['read_dispatch_state']

        def counting(repository, number):
            reads.append(number)
            return inner(repository, number)

        api['read_dispatch_state'] = counting
        with patch('_aiwork_config.data_path', side_effect=lambda name: self.root / 'data' / name):
            worker.auto_scan(self.settings_path, api=api, run_round=record_round(self.rounds))
        self.assertEqual(self.rounds, [3])
        self.assertEqual(reads, [3], '列表项就能判掉的不读关卡状态')

    def test_thread_pool_is_capped_by_capacity(self):
        # 线程池按容量（concurrency）设上限，不按候选数开线程。
        self.settings_path.write_text(json.dumps(
            {'checkout': str(self.root), 'programs': str(self.root),
             'repository': 'example/repo', 'concurrency': 2}))
        seen = {}

        class RecordingPool:
            def __init__(self, max_workers=None):
                seen['max_workers'] = max_workers

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def map(self, function, items):
                return [function(item) for item in items]

        api = policy_api(states={1: gate_state('a' * 40), 2: gate_state('b' * 40),
                                 3: gate_state('c' * 40)},
                         pulls_list=[pr(1), pr(2), pr(3)])
        with patch('_aiwork_config.data_path', side_effect=lambda name: self.root / 'data' / name), \
             patch.object(worker, 'ThreadPoolExecutor', RecordingPool):
            worker.auto_scan(self.settings_path, api=api, run_round=record_round(self.rounds))
        self.assertEqual(sorted(self.rounds), [1, 2, 3])
        self.assertEqual(seen['max_workers'], 2, '线程池按容量设上限')


class PaginationScan(unittest.TestCase):
    """真实分页读取 + 扫描入口的组合：桩只替换对 GitHub 的请求，不替换分页
    函数本身。查询条件和分页参数按原意送到 GitHub（只要开放的、每页 100、
    一页一页读到底）；开放 PR 超过一页时，第一页之后的那张也会被派。"""

    def setUp(self):
        self.keep = tempfile.TemporaryDirectory()
        self.addCleanup(self.keep.cleanup)
        self.root = Path(self.keep.name)
        self.settings_path = self.root / 'settings.json'
        self.settings_path.write_text(json.dumps(
            {'checkout': str(self.root), 'programs': str(self.root),
             'repository': 'example/repo'}))

    def test_open_prs_beyond_the_first_page_also_get_dispatched(self):
        total = 101
        requested = []
        real_github = review_pr.github

        def stub_github(token, endpoint, payload=None, *, raw=False,
                        timeout=None, method='POST', retry_reads=True):
            # 只换对 GitHub 的请求：按 per_page/page 切页，语义照 GitHub 列表。
            requested.append(endpoint)
            query = urllib.parse.parse_qs(urllib.parse.urlparse(endpoint).query)
            per_page = int(query.get('per_page', ['30'])[0])
            page = int(query.get('page', ['1'])[0])
            items = [{'number': number, 'user': {'login': 'builder'}, 'draft': False}
                     for number in range(1, total + 1)]
            return json.dumps(items[(page - 1) * per_page:page * per_page])

        self.addCleanup(setattr, review_pr, 'github', real_github)
        review_pr.github = stub_github
        states = {number: gate_state('a' * 40) for number in range(1, total + 1)}
        api = policy_api(states=states, extra={'github_items': review_pr.github_items})
        rounds = []
        with patch('_aiwork_config.data_path', side_effect=lambda name: self.root / 'data' / name):
            worker.auto_scan(self.settings_path, api=api, run_round=record_round(rounds))
        self.assertIn(101, rounds, '超过一页时，第一页之后的那张也会被派')
        self.assertEqual(sorted(rounds), list(range(1, total + 1)))
        self.assertTrue(requested, '扫描读了开放 PR 列表')
        pages = set()
        for endpoint in requested:
            self.assertEqual(endpoint.count('?'), 1,
                             '查询条件和分页参数拼成同一个查询串')
            query = urllib.parse.parse_qs(urllib.parse.urlparse(endpoint).query)
            self.assertEqual(query.get('state'), ['open'], '只要开放的')
            self.assertEqual(query.get('per_page'), ['100'], '每页 100')
            pages.add(query.get('page', ['1'])[0])
        self.assertEqual(pages, {'1', '2'}, '一页一页读到底')


class AttemptChecks(unittest.TestCase):
    """开跑前的核对和派发命令：作者家族只用关卡认定的（#245 第 2 条），
    命令和本地记录里没有自报家族这个参数。"""

    def settings(self, root):
        return {'checkout': str(root), 'programs': str(root),
                'repository': 'example/repo'}

    def run_attempt(self, root, control, explicit, head, returncode=0, author='builder',
                    excluded=None, state_head=None, draft=False):
        directory = root / 'attempt'
        directory.mkdir(exist_ok=True)
        calls = []
        state = gate_state(head if state_head is None else state_head, excluded=excluded)
        api = policy_api({'pr_state': lambda token, number, repository: (
                              {'head': {'sha': head}, 'user': {'login': author},
                               'draft': draft}),
                          'redact': lambda text: text},
                         states={1: state})
        with patch.dict(os.environ), \
             patch.object(worker, 'prepare_checkout', return_value=root), \
             patch.object(worker.runpy, 'run_path', return_value=api), \
             patch.object(worker.subprocess, 'check_output', return_value='commit\n'), \
             patch.object(worker.subprocess, 'run',
                          side_effect=lambda *args, **kwargs: calls.append(args)
                          or subprocess.CompletedProcess(args[0], returncode, '{}', '')):
            worker.dispatch_attempt(self.settings(root), 1, directory, control,
                                    explicit=explicit)
        return calls

    def attempt_must_not_dispatch(self, root, control, state, head='a' * 40):
        directory = root / 'attempt'
        directory.mkdir(exist_ok=True)
        api = policy_api({'pr_state': lambda token, number, repository: (
                              {'head': {'sha': head}, 'user': {'login': 'builder'}}),
                          'redact': lambda text: text},
                         states={1: state})
        with patch.dict(os.environ), \
             patch.object(worker, 'prepare_checkout', return_value=root), \
             patch.object(worker.runpy, 'run_path', return_value=api), \
             patch.object(worker.subprocess, 'check_output', return_value='commit\n'), \
             patch.object(worker.subprocess, 'run',
                          side_effect=AssertionError('must not dispatch')):
            worker.dispatch_attempt(self.settings(root), 1, directory, control)

    def test_dispatch_command_and_record_carry_no_self_reported_family(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            control = root / 'control'
            control.mkdir()
            calls = self.run_attempt(root, control, False, 'a' * 40)
            self.assertEqual(len(calls), 1)
            argv = calls[0][0]
            self.assertEqual(argv[1:5], ['1', '--repo', 'example/repo', '--auto'])
            self.assertEqual(argv[-2:], ['--expected-head', 'a' * 40])
            self.assertNotIn('--builder-family', argv, '执行方自报家族的参数删掉了')
            self.assertNotIn('--request', argv, '执行方交接触发删掉了')
            record = json.loads((control / ('a' * 40 + '.json')).read_text())
            self.assertNotIn('builder_family', record, '本地记录也不写自报家族')
            self.assertEqual(record['author'], 'builder')
            self.assertEqual(record['entry_exit'], 0)

    def test_preflight_refuses_unsettle_author_missing_exclusions_or_stale_facts(self):
        # 开跑前自己核对 PR、作者、head 和 CI：作者判断要关卡落定（G4），
        # 排除清单要关卡给出，head 和 CI 都按当前事实核。
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            control = root / 'control'
            control.mkdir()
            with self.assertRaises(ValueError):
                self.attempt_must_not_dispatch(
                    root, control, gate_state('a' * 40, author_line='轮数：第 0 轮'))
            with self.assertRaises(ValueError):
                self.attempt_must_not_dispatch(root, control, gate_state('a' * 40, excluded=[]))
            with self.assertRaises(ValueError):
                self.attempt_must_not_dispatch(root, control, gate_state('a' * 40, green=False))
            with self.assertRaises(ValueError):
                self.attempt_must_not_dispatch(root, control, gate_state('b' * 40))

    def test_preflight_rechecks_draft_before_an_auto_round(self):
        # 派前复查草稿：扫描后被转成草稿的自动轮不派正式评审，下次扫描再看；
        # 可信账号贴评审标签是明确要求，草稿也照派。
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            control = root / 'control'
            control.mkdir()
            calls = self.run_attempt(root, control, False, 'a' * 40, draft=True)
            self.assertEqual(calls, [], '自动轮派前复查：现在是草稿就不派')
            calls = self.run_attempt(root, control, True, 'a' * 40, draft=True)
            self.assertEqual(len(calls), 1, '评审标签明确要求评审的照派')

    def test_auto_rounds_only_once_per_head_while_the_label_can_still_redispatch(self):
        # 自动轮和评审标签共用同一份按 head 的记录：自动派只派一轮（含退出 2）；
        # 可信账号贴评审标签是明确补派，同一 head 已派过也要能再派（#245 第 3 条），
        # 补派改写记录时把完成标记带上，挡板不失效。
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            control = root / 'control'
            control.mkdir()
            calls = self.run_attempt(root, control, False, 'a' * 40, returncode=2)
            self.assertEqual(len(calls), 1)
            calls = self.run_attempt(root, control, False, 'a' * 40)
            self.assertEqual(calls, [], '同一 head 自动派只派一轮')
            calls = self.run_attempt(root, control, True, 'a' * 40, returncode=3)
            self.assertEqual(len(calls), 1, '明确补派照派')
            record = json.loads((control / ('a' * 40 + '.json')).read_text())
            self.assertEqual(record.get('completed_entry_exit'), 2,
                             '改写已派记录时把完成标记带上（退出 2 也算派过一轮）')
            self.assertEqual(record['entry_exit'], 3)
            calls = self.run_attempt(root, control, False, 'a' * 40)
            self.assertEqual(calls, [], '失败的明确补派不撤销自动挡板')


class RoundOutcomes(unittest.TestCase):
    """走真实链路钉自动触发：auto_scan → auto_run_round → run_review_round →
    dispatch_attempt 的真实记录代码（写了记录、正常返回），只把克隆、评审预检
    和 review-pr 子进程换成可控的桩。派没派看这一轮的结果：退出 2、0 的不重派，
    提交点之后停住（1）的下次扫描再派。"""

    def setUp(self):
        self.keep = tempfile.TemporaryDirectory()
        self.addCleanup(self.keep.cleanup)
        self.root = Path(self.keep.name)
        (self.root / 'data').mkdir()  # data_dir() 只认已存在的目录
        self.settings_path = self.root / 'settings.json'
        self.settings_path.write_text(json.dumps(
            {'checkout': str(self.root), 'programs': str(self.root),
             'repository': 'example/repo'}))
        self.heads = {}
        self.outcomes = {}
        self.dispatches = []

    def inner_api(self):
        return policy_api(
            {'pr_state': lambda token, number, repository: (
                {'head': {'sha': self.heads[number]}, 'user': {'login': 'builder'}}),
             'redact': lambda text: text},
            states={number: gate_state(head) for number, head in self.heads.items()})

    def fake_run_dispatch(self, argv, env, timeout, locks):
        # 桩只替换最外层的隔离子进程；里面的记录代码走真实 dispatch_attempt，
        # review-pr 子进程退出码可控——「写了记录、正常返回」这条路。
        directory = Path(argv[-1])
        number = int(argv[-2])
        outcome = self.outcomes.pop(number)
        self.dispatches.append((number, outcome))
        settings = worker.load_settings(self.settings_path)
        _, control = worker.control_directory(settings['repository'], number)
        control.mkdir(mode=0o700, parents=True, exist_ok=True)
        with patch.dict(os.environ), \
             patch.object(worker, 'prepare_checkout', return_value=self.root), \
             patch.object(worker.runpy, 'run_path', return_value=self.inner_api()), \
             patch.object(worker.subprocess, 'check_output', return_value='commit\n'), \
             patch.object(worker.subprocess, 'run',
                          side_effect=lambda *args, **kwargs: subprocess.CompletedProcess(
                              args[0], outcome, '{}', '')):
            worker.dispatch_attempt(settings, number, directory, control, explicit=False)
        return subprocess.CompletedProcess(argv, 0, '', '')

    def scan(self, pulls_list):
        api = policy_api(states={number: gate_state(head) for number, head in self.heads.items()},
                         pulls_list=pulls_list)
        with patch.dict(os.environ, {'AIWORK_DATA_DIR': str(self.root / 'data')}), \
             patch.object(worker, 'run_dispatch', side_effect=self.fake_run_dispatch):
            return worker.auto_scan(self.settings_path, api=api)

    def head_record(self, number, head):
        control = self.root / 'data' / 'review-handoffs' / (
            hashlib.sha256(b'example/repo').hexdigest() + '-' + str(number))
        return json.loads((control / (head + '.json')).read_text())

    def test_handled_rounds_never_redispatch_and_a_new_head_starts_a_new_round(self):
        self.heads = {1: 'a' * 40, 2: 'b' * 40}
        self.outcomes = {1: 0, 2: 2}
        self.scan([pr(1), pr(2)])
        self.assertEqual(sorted(self.dispatches), [(1, 0), (2, 2)])
        self.assertEqual(self.head_record(1, 'a' * 40)['entry_exit'], 0)
        self.assertEqual(self.head_record(2, 'b' * 40)['entry_exit'], 2)
        self.outcomes = {}
        self.scan([pr(1), pr(2)])
        self.assertEqual(sorted(self.dispatches), [(1, 0), (2, 2)],
                         '退出 2 和退出 0 的都不重派')
        self.heads[1] = 'c' * 40
        self.outcomes = {1: 0}
        self.scan([pr(1), pr(2)])
        self.assertEqual(sorted(self.dispatches), [(1, 0), (1, 0), (2, 2)],
                         'head 变了算新的一轮，照派')
        self.assertEqual(self.head_record(1, 'c' * 40)['entry_exit'], 0)

    def test_stopped_round_redispatches_on_the_next_scan(self):
        self.heads = {1: 'a' * 40}
        self.outcomes = {1: 1}
        self.scan([pr(1)])
        self.assertEqual(self.head_record(1, 'a' * 40)['entry_exit'], 1,
                         '真实链路写下失败记录、正常返回')
        self.outcomes = {1: 0}
        self.scan([pr(1)])
        self.assertEqual(self.dispatches, [(1, 1), (1, 0)], '提交点之后停住的下次再派')
        self.outcomes = {}
        self.scan([pr(1)])
        self.assertEqual(self.dispatches, [(1, 1), (1, 0)], '派成的不重派')


class FallbackAutoTests(unittest.TestCase):
    def test_same_head_shield_allows_only_ready_fallback(self):
        state={'gate':{'summary':'✅ G1 CI(ci.yml)在当前 head 上通过'}}
        self.assertEqual(worker.state_reason(state,shielded=True),worker.AutoReason.DISPATCHED)
        state['fallback']=dict(required=True,ready=True,done=False)
        self.assertEqual(worker.state_reason(state,shielded=True),worker.AutoReason.DISPATCH)
        state['fallback'].update(ready=False,done=True)
        self.assertEqual(worker.state_reason(state,shielded=True),worker.AutoReason.DISPATCHED)


if __name__ == '__main__':
    unittest.main()
