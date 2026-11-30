#!/usr/bin/env python3
"""评审标签触发：可信账号贴标签能补派、不可信不派且原因可查、同一事件只派一轮。
派不派不靠两条 GitHub 行为：事件列表的先后顺序、事件载荷里的标签和状态——
整表按事件号过滤，标签在不在、PR 开没开只认拉取时的当前 PR 状态。"""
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
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _no_egress  # noqa: E402,F401

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
loader = importlib.machinery.SourceFileLoader('label_trigger', str(ROOT / 'bin/review-auto-worker'))
spec = importlib.util.spec_from_loader(loader.name, loader)
worker = importlib.util.module_from_spec(spec)
loader.exec_module(worker)

LABEL = 'aiwork:review'
TRUSTED = {'sunj1ayu', 'sunj1ayubot'}
POLICY = {'owner': 'SunJ1ayu', 'builders': {'builder': 'openai'},
          'modification_rounds': {'summary_account': 'SunJ1ayuBoT'},
          'review_label': LABEL}


def issue(number=7, state='open', labels=(LABEL,), pull_request=True):
    # 拉取时的当前 issue 状态：「标签在不在、PR 开没开」的事实来源。
    payload = {'number': number, 'state': state,
               'labels': [{'name': name} for name in labels]}
    if pull_request:
        payload['pull_request'] = {'url': 'https://api.github.com/repos/example/repo/pulls/' + str(number)}
    return payload


def labeled(event_id, actor='SunJ1ayuBoT', number=7, label=LABEL, payload=None):
    # 事件载荷只是事件身份加一份可能过期的副本（GitHub 改形状、事后摘标签、
    # 关/重开 PR 都会让它不是当前值）；判不判派由拉取时的当前状态定。
    return {'id': event_id, 'event': 'labeled', 'actor': {'login': actor},
            'label': {'name': label},
            'issue': payload if payload is not None else issue(number)}


def reader(issues):
    # 拉取当前 issue 状态的读口；读不到（KeyError 等）的事件留待下次扫描。
    return lambda number: issues[number]


def session():
    return type('Session', (), {'network_read': staticmethod(lambda operation: operation())})()


def policy_api(extra=None, current=None):
    issues = current if current is not None else {}
    content = base64.b64encode(json.dumps(POLICY).encode()).decode()

    def github(token, endpoint):
        if endpoint == 'repos/example/repo':
            return {'default_branch': 'main'}
        if endpoint.startswith('repos/example/repo/issues/'):
            return issues[int(endpoint.rsplit('/', 1)[1])]
        return {'sha': 'b' * 40, 'content': content}

    api = {'_leg_session': session(),
           'review_token': lambda repository: 'token',
           'github': github}
    api.update(extra or {})
    return api


def record_round(rounds):
    # 自定义 run_round 桩按契约返回这一轮的结果（0 = 派成）；「派成没有」看结果，
    # 不是看抛没抛错。
    def run(settings, spec):
        rounds.append(spec)
        return 0
    return run


class LabelPlan(unittest.TestCase):
    def test_trusted_label_dispatches_and_a_repeated_event_never_dispatches_twice(self):
        # 可信账号贴一次只派一轮；没派成的事件不记成已派（下次扫描还能派），
        # 派成后按事件号去重，同一事件号重复投递不派第二轮。
        events = [labeled(10)]
        facts = reader({7: issue()})
        first = worker.label_plan({'cursor': 5, 'records': {}}, events, LABEL, TRUSTED, facts)
        self.assertEqual(first['rounds'],
                         [{'event_id': 10, 'number': 7, 'actor': 'SunJ1ayuBoT'}])
        self.assertEqual(first['state']['records'], {}, '没真正派出去的事件不记成已派')
        self.assertEqual(first['state']['cursor'], 9, '游标停在没派成的事件后面，下次扫描还能派')
        twice = worker.label_plan({'cursor': 5, 'records': {}},
                                  [labeled(10), labeled(10)], LABEL, TRUSTED, facts)
        self.assertEqual(len(twice['rounds']), 1, '同一次扫描里重复投递同一事件也只派一轮')
        done = {'cursor': 9, 'records': {'10': {'reason': worker.LabelReason.DISPATCH,
                                               'actor': 'SunJ1ayuBoT', 'number': 7}}}
        again = worker.label_plan(done, events, LABEL, TRUSTED, facts)
        self.assertEqual(again['rounds'], [], '同一事件号只派一轮')
        self.assertEqual(again['state']['records']['10']['reason'], worker.LabelReason.DISPATCH,
                         '已评估过的事件保持原记录，不被重复投递改写')

    def test_untrusted_actor_is_recorded_and_never_dispatched(self):
        result = worker.label_plan({'cursor': 5, 'records': {}}, [labeled(11, actor='outsider')],
                                   LABEL, TRUSTED, reader({7: issue()}))
        self.assertEqual(result['rounds'], [])
        record = result['state']['records']['11']
        self.assertEqual(record['reason'], worker.LabelReason.UNTRUSTED)
        self.assertEqual(record['actor'], 'outsider')
        self.assertEqual(record['number'], 7)

    def test_write_code_labels_never_enter_the_review_entry(self):
        events = [labeled(21, label='aiwork:task'), labeled(22, label='aiwork:fix:xiaomi')]
        result = worker.label_plan({'cursor': 5, 'records': {}}, events, LABEL, TRUSTED, reader({}))
        self.assertEqual(result['rounds'], [])
        self.assertEqual(result['state']['records'], {}, '写代码标签不归评审入口管，也不记评审原因')
        self.assertEqual(result['state']['cursor'], 22)

    def test_review_label_on_a_plain_issue_is_not_dispatched(self):
        result = worker.label_plan({'cursor': 5, 'records': {}}, [labeled(31)],
                                   LABEL, TRUSTED, reader({7: issue(pull_request=False)}))
        self.assertEqual(result['rounds'], [])
        self.assertEqual(result['state']['records']['31']['reason'], worker.LabelReason.NOT_A_PR)

    def test_closed_pull_request_is_not_dispatched(self):
        result = worker.label_plan({'cursor': 5, 'records': {}}, [labeled(32)],
                                   LABEL, TRUSTED, reader({7: issue(state='closed')}))
        self.assertEqual(result['rounds'], [])
        self.assertEqual(result['state']['records']['32']['reason'], worker.LabelReason.NOT_OPEN)

    def test_removed_label_is_terminal_and_stops_retries(self):
        # 标签摘掉（拉取时已不在 PR 上）= 请求撤回：还没派成的事件不再重试，
        # 记终态；重新贴是新事件、新请求。标签还在的照常派。事件载荷里还带着
        # 标签（过期副本）也不算数。
        event = labeled(46)
        result = worker.label_plan({'cursor': 40, 'records': {}}, [event], LABEL, TRUSTED,
                                   reader({7: issue(labels=())}))
        self.assertEqual(result['rounds'], [], '摘掉标签的事件不再派')
        self.assertEqual(result['state']['records']['46']['reason'], worker.LabelReason.LABEL_ABSENT)
        self.assertEqual(result['state']['cursor'], 46)
        still = worker.label_plan({'cursor': 40, 'records': {}}, [labeled(47)], LABEL, TRUSTED,
                                  reader({7: issue()}))
        self.assertEqual(still['rounds'],
                         [{'event_id': 47, 'number': 7, 'actor': 'SunJ1ayuBoT'}],
                         '标签还在的照常派')

    def test_first_scan_only_sets_the_baseline(self):
        # 装好监听前贴过的标签不追溯派，但原因（含不可信）照记可查。
        events = [labeled(41, actor='outsider'), labeled(42)]
        facts = reader({7: issue()})
        result = worker.label_plan({'cursor': None, 'records': {}}, events, LABEL, TRUSTED, facts)
        self.assertEqual(result['rounds'], [], '装好监听前的历史标签事件不追溯派')
        self.assertEqual(result['state']['cursor'], 42)
        self.assertEqual(result['state']['records']['41']['reason'], worker.LabelReason.UNTRUSTED)
        self.assertEqual(result['state']['records']['42']['reason'], worker.LabelReason.BASELINE)
        follow = worker.label_plan(result['state'], [labeled(43)], LABEL, TRUSTED, facts)
        self.assertEqual(follow['rounds'],
                         [{'event_id': 43, 'number': 7, 'actor': 'SunJ1ayuBoT'}])
        self.assertEqual(follow['state']['cursor'], 42, '派成之前游标不越过该事件')

    def test_trust_and_label_name_come_only_from_the_main_policy(self):
        self.assertEqual(worker.label_trusted_accounts(POLICY), TRUSTED)
        owner_only = dict(POLICY)
        owner_only.pop('modification_rounds')
        self.assertEqual(worker.label_trusted_accounts(owner_only), {'sunj1ayu'})
        self.assertEqual(worker.review_label_name(POLICY), LABEL)
        with self.assertRaisesRegex(ValueError, 'review_label'):
            worker.review_label_name({'owner': 'SunJ1ayu'})


class ExplicitRounds(unittest.TestCase):
    def settings(self, root):
        return {'checkout': str(root), 'programs': str(root),
                'repository': 'example/repo', 'event_source': 'trusted'}

    def run_attempt(self, root, control, requests, explicit, head, returncode=0):
        directory = root / 'attempt'
        directory.mkdir(exist_ok=True)
        calls = []
        api = policy_api({'pr_state': lambda token, number, repository: (
                              {'head': {'sha': head}, 'user': {'login': 'builder'}}),
                          'read_dispatch_state': lambda repository, number, family: (
                              {'head': head, 'policy_sha': 'b' * 40,
                               'gate': {'summary': '✅ G1 CI 绿'}, 'excluded': ['openai']}),
                          'redact': lambda text: text})
        with patch.dict(os.environ), \
             patch.object(worker, 'prepare_checkout', return_value=root), \
             patch.object(worker.runpy, 'run_path', return_value=api), \
             patch.object(worker.subprocess, 'check_output', return_value='commit\n'), \
             patch.object(worker.subprocess, 'run',
                          side_effect=lambda *args, **kwargs: calls.append(args)
                          or subprocess.CompletedProcess(args[0], returncode, '{}', '')):
            worker.dispatch_attempt(self.settings(root), requests, 1, directory, control,
                                    explicit=explicit)
        return calls

    def test_trusted_label_can_redispatch_a_head_with_a_success_record(self):
        # #245 第 3 条：成功记录只挡自动派；可信账号明确要求补派时，同一 head 已成功也要再派。
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            control = root / 'control'
            control.mkdir()
            head = 'a' * 40
            worker.write_record(control / (head + '.json'),
                                {'pr': 1, 'head': head, 'state': 'finished',
                                 'entry_exit': 0, 'attempt': 'previous'})
            calls = self.run_attempt(root, control, None, True, head)
            self.assertEqual(len(calls), 1, '明确要求补派时，同一 head 已成功也要再派')

    def test_handoff_still_dispatches_and_auto_rounds_only_run_once(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            control = root / 'control'
            control.mkdir()
            head = 'a' * 40
            calls = self.run_attempt(root, control, {head: {'openai'}}, False, head)
            self.assertEqual(len(calls), 1, '执行方交接照常能派')
            worker.write_record(control / (head + '.json'),
                                {'pr': 1, 'head': head, 'state': 'finished',
                                 'entry_exit': 0, 'attempt': 'previous'})
            calls = self.run_attempt(root, control, {head: {'openai'}}, False, head)
            self.assertEqual(calls, [], '自动派仍只派一轮')

    def test_failed_explicit_redispatch_keeps_the_success_shield(self):
        # 明确补派一开始把同一 head 的成功记录改写掉；失败后同一 head 再来
        # 执行方交接不能当没交接过再派一整轮，成功标记随记录带上。
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            control = root / 'control'
            control.mkdir()
            head = 'a' * 40
            worker.write_record(control / (head + '.json'),
                                {'pr': 1, 'head': head, 'state': 'finished',
                                 'entry_exit': 0, 'attempt': 'previous'})
            calls = self.run_attempt(root, control, None, True, head, returncode=3)
            self.assertEqual(len(calls), 1, '明确补派照派')
            record = json.loads((control / (head + '.json')).read_text())
            self.assertEqual(record.get('completed_entry_exit'), 0,
                             '改写失败记录时把此前的成功标记带上')
            calls = self.run_attempt(root, control, {head: {'openai'}}, False, head)
            self.assertEqual(calls, [], '失败的明确补派不撤销成功记录的自动挡板')
            # 中途死掉只剩 started 记录时，成功标记照样挡住自动派。
            worker.write_record(control / (head + '.json'),
                                {'pr': 1, 'head': head, 'state': 'started',
                                 'completed_entry_exit': 0, 'attempt': 'later'})
            self.assertTrue(worker.completed_requests(control, {head: {'openai'}}, 1),
                            'started 记录带着成功标记也算交接过')
            worker.write_record(control / (head + '.json'),
                                {'pr': 1, 'head': head, 'state': 'finished',
                                 'entry_exit': 3, 'attempt': 'later'})
            self.assertFalse(worker.completed_requests(control, {head: {'openai'}}, 1),
                             '没有成功标记的失败记录不算交接完成')


class ScanRecords(unittest.TestCase):
    def test_scan_records_why_a_label_was_not_dispatched(self):
        # 不派的原因落在评审机的记录里能查；派过的事件再扫不重复派。
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            settings_path = root / 'settings.json'
            settings_path.write_text(json.dumps(
                {'checkout': str(root), 'programs': str(root),
                 'repository': 'example/repo', 'event_source': 'trusted'}))
            events = [labeled(52), labeled(51, actor='outsider')]
            api = policy_api({'github_items': lambda token, endpoint: iter(events)},
                             current={7: issue()})
            rounds = []
            with patch('_aiwork_config.data_path', side_effect=lambda name: root / 'data' / name):
                worker.label_scan(settings_path, api=api,
                                  run_round=record_round(rounds))
                self.assertEqual(rounds, [], '装好监听前的历史标签事件不追溯派')
                record_path = root / 'data' / 'review-labels' / (
                    hashlib.sha256(b'example/repo').hexdigest() + '.json')
                saved = json.loads(record_path.read_text())
                self.assertEqual(saved['records']['51']['reason'], worker.LabelReason.UNTRUSTED,
                                 '不可信账号贴标签不派，原因记在评审机的记录里')
                self.assertEqual(saved['records']['52']['reason'], worker.LabelReason.BASELINE)
                events.insert(0, labeled(53))
                rounds.clear()
                worker.label_scan(settings_path, api=api,
                                  run_round=record_round(rounds))
                self.assertEqual(rounds,
                                 [{'event_id': 53, 'number': 7, 'actor': 'SunJ1ayuBoT'}])
                saved = json.loads(record_path.read_text())
                self.assertEqual(saved['records']['53']['reason'], worker.LabelReason.DISPATCH,
                                 '派成的事件记为已派')
                rounds.clear()
                worker.label_scan(settings_path, api=api,
                                  run_round=record_round(rounds))
                self.assertEqual(rounds, [], '同一事件号只派一轮')

    def test_read_failure_on_the_first_scan_still_only_sets_the_baseline(self):
        # 状态全新（首次装监听）：第一次扫描读这张 PR 当前状态失败，这条装监听前
        # 就贴着的历史标签不因读失败漂成新请求——下一次扫描读得到、PR 开着、
        # 标签还在也照旧只定基线、记 baseline_skipped，不派。
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            settings_path = root / 'settings.json'
            settings_path.write_text(json.dumps(
                {'checkout': str(root), 'programs': str(root),
                 'repository': 'example/repo', 'event_source': 'trusted'}))
            events = [labeled(70)]
            current = {}
            api = policy_api({'github_items': lambda token, endpoint: iter(events)},
                             current=current)
            record_path = root / 'data' / 'review-labels' / (
                hashlib.sha256(b'example/repo').hexdigest() + '.json')
            rounds = []
            with patch('_aiwork_config.data_path', side_effect=lambda name: root / 'data' / name):
                worker.label_scan(settings_path, api=api, run_round=record_round(rounds))
                self.assertEqual(rounds, [], '状态全新、第一次读失败：不判不记，也不派')
                current[7] = issue()
                worker.label_scan(settings_path, api=api, run_round=record_round(rounds))
                self.assertEqual(rounds, [], '下一次扫描读得到也不派：历史标签只定基线')
                saved = json.loads(record_path.read_text())
                self.assertEqual(saved['records']['70']['reason'], worker.LabelReason.BASELINE,
                                 '下一次扫描把这条历史标签记成定基线跳过，不当成新请求')

    def test_one_failed_round_does_not_block_the_rest_and_unsent_events_redispatch(self):
        # 同一次扫描两张贴了标签、第一张这一轮失败，第二张照样派；
        # 再扫一次，没派成的那张还会派，已派成的不重派。
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            settings_path = root / 'settings.json'
            settings_path.write_text(json.dumps(
                {'checkout': str(root), 'programs': str(root),
                 'repository': 'example/repo', 'event_source': 'trusted'}))
            events = [labeled(55)]
            api = policy_api({'github_items': lambda token, endpoint: iter(events)},
                             current={7: issue(), 8: issue(8)})
            record_path = root / 'data' / 'review-labels' / (
                hashlib.sha256(b'example/repo').hexdigest() + '.json')
            rounds = []
            with patch('_aiwork_config.data_path', side_effect=lambda name: root / 'data' / name):
                worker.label_scan(settings_path, api=api,
                                  run_round=record_round(rounds))
                self.assertEqual(rounds, [], '先把历史事件定成基线')
                events[:] = [labeled(61, number=8), labeled(60), labeled(55)]

                def first_round_fails(settings, spec):
                    rounds.append(spec)
                    if spec['event_id'] == 60:
                        raise RuntimeError('round failed')
                    return 0

                rounds.clear()
                worker.label_scan(settings_path, api=api, run_round=first_round_fails)
                self.assertEqual([spec['event_id'] for spec in rounds], [60, 61],
                                 '第一张这一轮失败，第二张照样派')
                saved = json.loads(record_path.read_text())
                self.assertEqual(saved['records']['61']['reason'], worker.LabelReason.DISPATCH)
                self.assertNotIn('60', saved['records'], '没真正派出去的事件不记成已派')
                self.assertEqual(saved['cursor'], 59, '游标不越过没派成的事件')

                rounds.clear()
                worker.label_scan(settings_path, api=api,
                                  run_round=record_round(rounds))
                self.assertEqual([spec['event_id'] for spec in rounds], [60],
                                 '再扫一次，没派成的那张还会派，已派成的不重派')
                saved = json.loads(record_path.read_text())
                self.assertEqual(saved['records']['60']['reason'], worker.LabelReason.DISPATCH)
                self.assertEqual(saved['cursor'], 61)
                rounds.clear()
                worker.label_scan(settings_path, api=api,
                                  run_round=record_round(rounds))
                self.assertEqual(rounds, [], '同一事件号只派一轮')


class PlatformFacts(unittest.TestCase):
    """不靠两条 GitHub 行为也派得对：事件列表整表按事件号过滤（接口先给新事件
    还是旧事件都不漏），标签在不在、PR 开没开只认拉取时的当前状态（载荷过期或
    改了形状也不错派）。断网可跑：接口全走桩。"""

    def setUp(self):
        self.keep = tempfile.TemporaryDirectory()
        self.addCleanup(self.keep.cleanup)
        self.root = Path(self.keep.name)
        self.settings_path = self.root / 'settings.json'
        self.settings_path.write_text(json.dumps(
            {'checkout': str(self.root), 'programs': str(self.root),
             'repository': 'example/repo', 'event_source': 'trusted'}))
        self.events = []
        self.current = {}
        self.rounds = []
        self.record_path = self.root / 'data' / 'review-labels' / (
            hashlib.sha256(b'example/repo').hexdigest() + '.json')

    def scan(self):
        api = policy_api({'github_items': lambda token, endpoint: iter(self.events)},
                        current=self.current)
        with patch('_aiwork_config.data_path', side_effect=lambda name: self.root / 'data' / name):
            return worker.label_scan(self.settings_path, api=api,
                                     run_round=record_round(self.rounds))

    def saved(self):
        return json.loads(self.record_path.read_text())

    def baseline(self):
        self.current[7] = issue()
        self.events.append(labeled(80))
        self.scan()
        self.rounds.clear()

    def test_events_in_any_list_order_are_not_missed(self):
        # 不靠「事件列表新在前」：接口旧在前（新事件排在列表最后）照样找得到。
        self.current[7] = issue()
        self.events.append(labeled(81))
        self.scan()
        self.assertEqual(self.rounds, [], '装好监听前的历史事件不追溯派')
        self.events.append(labeled(82))  # 新事件排在最后（列表旧在前）
        self.scan()
        self.assertEqual([spec['event_id'] for spec in self.rounds], [82],
                         '旧在前的列表里新事件照样派到，不漏派')
        self.rounds.clear()
        self.scan()
        self.assertEqual(self.rounds, [], '派成的不重派')

    def test_payload_labels_are_not_trusted(self):
        # 事件载荷里的标签不是当前值也不漏派、错派（列表新在前，顺序这层不掺）：
        # 载荷说有、PR 上已摘的不派（记 label_absent）；载荷不带（接口改了形状）、
        # PR 上有的照派。
        self.baseline()
        self.current[7] = issue(labels=())
        self.events.insert(0, labeled(91))  # 载荷还带着标签（过期副本）
        self.scan()
        saved = self.saved()
        self.assertEqual(self.rounds, [], 'PR 上已摘掉的不派，不错派')
        self.assertEqual(saved['records']['91']['reason'], worker.LabelReason.LABEL_ABSENT)
        self.current[7] = issue()
        changed = issue()  # 载荷改了形状：不带 labels 字段
        changed.pop('labels')
        self.events.insert(0, labeled(92, payload=changed))
        self.scan()
        self.assertEqual([spec['event_id'] for spec in self.rounds], [92],
                         '载荷没带标签、PR 上有就照派，不漏派')
        self.assertEqual(self.saved()['records']['92']['reason'], worker.LabelReason.DISPATCH)

    def test_payload_state_is_not_trusted(self):
        # 事件载荷里的开闭状态不是当前值也不漏派、错派（列表新在前，顺序这层不掺）：
        # 载荷说关着、PR 已重开的照派；载荷说开着、PR 已关着的不派（记 pr_not_open）。
        self.baseline()
        self.current[7] = issue()
        self.events.insert(0, labeled(93, payload=issue(state='closed')))
        self.scan()
        self.assertEqual([spec['event_id'] for spec in self.rounds], [93],
                         'PR 已重开（载荷还停在 closed）照派，不漏派')
        self.rounds.clear()
        self.current[8] = issue(8, state='closed')
        self.events.insert(0, labeled(94, number=8, payload=issue(8, state='open')))
        self.scan()
        saved = self.saved()
        self.assertEqual(self.rounds, [], 'PR 已关着（载荷还停在 open）不派，不错派')
        self.assertEqual(saved['records']['94']['reason'], worker.LabelReason.NOT_OPEN)

    def test_unreadable_current_state_stalls_only_that_event(self):
        # 一张 PR 的当前状态读不到：不判不记、游标不越过，下次扫描再读；
        # 不带走其余各张。
        self.baseline()
        self.current.pop(7)
        self.current[8] = issue(8)
        self.events.insert(0, labeled(96, number=8))
        self.events.insert(0, labeled(95))
        self.scan()
        saved = self.saved()
        self.assertEqual([spec['event_id'] for spec in self.rounds], [96],
                         '读得到的照派，读不到的不带走其余各张')
        self.assertNotIn('95', saved['records'], '读不到当前状态的事件不判不记')
        self.assertEqual(saved['cursor'], 94, '游标不越过读不到的事件')
        self.current[7] = issue()
        self.rounds.clear()
        self.scan()
        self.assertEqual([spec['event_id'] for spec in self.rounds], [95],
                         '下次扫描再读，读到就照判照派')


class RoundOutcomes(unittest.TestCase):
    """走真实链路钉「派成没有」：label_scan → label_run_round → run_review_round →
    dispatch_attempt 的真实记录代码（写了失败记录、正常返回），只把克隆、评审预检
    和 review-pr 子进程换成可控的桩。提交点之后停住（entry_exit 1）的事件下次扫描
    会再派；退出 2、0 的不重派，记录里看得出这一轮的结果。"""

    def setUp(self):
        self.keep = tempfile.TemporaryDirectory()
        self.addCleanup(self.keep.cleanup)
        self.root = Path(self.keep.name)
        (self.root / 'data').mkdir()  # data_dir() 只认已存在的目录
        self.settings_path = self.root / 'settings.json'
        self.settings_path.write_text(json.dumps(
            {'checkout': str(self.root), 'programs': str(self.root),
             'repository': 'example/repo', 'event_source': 'trusted'}))
        self.events = []
        self.current = {}
        self.dispatches = []
        self.outcomes = []

    def inner_api(self):
        return policy_api({'pr_state': lambda token, number, repository: (
                               {'head': {'sha': 'a' * 40}, 'user': {'login': 'builder'}}),
                           'read_dispatch_state': lambda repository, number, family: (
                               {'head': 'a' * 40, 'policy_sha': 'b' * 40,
                                'gate': {'summary': '✅ G1 CI 绿'}, 'excluded': ['openai']}),
                           'redact': lambda text: text})

    def fake_run_dispatch(self, argv, env, timeout, locks):
        # 桩只替换最外层的隔离子进程；里面的记录代码走真实 dispatch_attempt，
        # review-pr 子进程退出码可控——这就是「写了失败记录、正常返回」那条路。
        directory = Path(argv[-1])
        number = int(argv[-2])
        outcome = self.outcomes.pop(0)
        self.dispatches.append((number, outcome))
        settings = worker.load_settings(self.settings_path)
        _, control = worker.handoff_control(settings['repository'], number)
        with patch.dict(os.environ), \
             patch.object(worker, 'prepare_checkout', return_value=self.root), \
             patch.object(worker.runpy, 'run_path', return_value=self.inner_api()), \
             patch.object(worker.subprocess, 'check_output', return_value='commit\n'), \
             patch.object(worker.subprocess, 'run',
                          side_effect=lambda *args, **kwargs: subprocess.CompletedProcess(
                              args[0], outcome, '{}', '')):
            worker.dispatch_attempt(settings, None, number, directory, control, explicit=True)
        return subprocess.CompletedProcess(argv, 0, '', '')

    def scan(self):
        api = policy_api({'github_items': lambda token, endpoint: iter(self.events)},
                        current=self.current)
        with patch.dict(os.environ, {'AIWORK_DATA_DIR': str(self.root / 'data')}), \
             patch.object(worker, 'run_dispatch', side_effect=self.fake_run_dispatch):
            return worker.label_scan(self.settings_path, api=api)

    def saved(self):
        key = hashlib.sha256(b'example/repo').hexdigest()
        return json.loads((self.root / 'data' / 'review-labels' / (key + '.json')).read_text())

    def head_record(self, number):
        control = self.root / 'data' / 'review-handoffs' / (
            hashlib.sha256(b'example/repo').hexdigest() + '-' + str(number))
        return json.loads((control / ('a' * 40 + '.json')).read_text())

    def baseline(self):
        self.current = {1: issue(1), 2: issue(2)}
        self.events[:] = [labeled(69, number=1)]
        self.scan()

    def test_stopped_after_the_commit_point_redispatches_next_scan(self):
        self.baseline()
        self.events.insert(0, labeled(70, number=1))
        self.outcomes.append(1)  # review-pr --auto 退出 1：提交点之后停住
        self.scan()
        state = self.saved()
        self.assertNotIn('70', state['records'], '停住的不记成已派')
        self.assertEqual(state['cursor'], 69, '游标不越过没派成的事件')
        head = self.head_record(1)
        self.assertEqual([head['state'], head['entry_exit']], ['finished', 1],
                         '真实链路写下失败记录、正常返回——修前被当成「派成」的正是这条路')
        self.outcomes.append(0)
        self.scan()
        state = self.saved()
        self.assertEqual(state['records']['70'].get('entry_exit'), 0,
                         '下次扫描再派，派成才记，记录里带这一轮的结果')
        self.assertEqual(state['cursor'], 70)
        self.outcomes.append(0)
        self.scan()
        self.assertEqual(self.dispatches, [(1, 1), (1, 0)], '派成的不重派')

    def test_finished_rounds_record_the_outcome_and_never_redispatch(self):
        self.baseline()
        self.events[:0] = [labeled(71, number=2), labeled(70, number=1)]
        self.outcomes.extend([2, 0])  # 70 号派完但凑不够（退出 2）；71 号到底线（退出 0）
        self.scan()
        state = self.saved()
        self.assertEqual(state['records']['70'].get('entry_exit'), 2,
                         '退出 2 记成已派，记录里看得出这一轮的结果')
        self.assertEqual(state['records']['71'].get('entry_exit'), 0)
        self.assertEqual(state['cursor'], 71)
        self.scan()
        self.assertEqual(self.dispatches, [(1, 2), (2, 0)],
                         '退出 2 和退出 0 的都不重派')

    def test_removing_the_label_stops_a_stuck_event(self):
        self.baseline()
        self.events.insert(0, labeled(70, number=1))
        self.outcomes.append(1)
        self.scan()
        self.assertNotIn('70', self.saved()['records'])
        self.current[1]['labels'] = []  # 标签摘掉（当前状态才是事实；载荷照旧）
        self.outcomes.append(0)
        self.scan()
        state = self.saved()
        self.assertEqual(state['records']['70']['reason'], worker.LabelReason.LABEL_ABSENT,
                         '摘掉标签的停住事件记终态')
        self.assertEqual(self.dispatches, [(1, 1)], '摘掉标签后不再重试')


if __name__ == '__main__':
    unittest.main()
