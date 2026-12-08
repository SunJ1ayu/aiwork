#!/usr/bin/env python3
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _no_egress
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bin'))
import unittest
import threading
from _review_dispatch import dispatch as real_dispatch

def dispatch(*args, **kwargs):
    kwargs.setdefault("shuffle", lambda items: None)
    return real_dispatch(*args, **kwargs)


def view(target=3, order=None):
    return {'head': 'a' * 40, 'policy_sha': 'b' * 40,
            'plan': {'tier': 'high', 'target': target, 'minimum': 2, 'order': order or ['a', 'b', 'c', 'd']},
            'pass_families': [], 'reviewed_families': [], 'excluded': ['anthropic', 'openai'],
            'minimum_met': False, 'target_met': False, 'missing_target': target,
            'next_step': '交业主', 'finalized': False, 'gate': {'title': '等业主批准'}}


def result_frame(state, passes, reviewed, minimum_met, target_met, missing_target):
    # Explicit gate response fixtures. Qualification itself is exercised by the
    # real JavaScript bridge in test_aiwork_gate_main.mjs, not mocked here.
    state.update(pass_families=passes, reviewed_families=reviewed,
                 minimum_met=minimum_met, target_met=target_met, missing_target=missing_target,
                 next_step='等汇总' if minimum_met else '交业主')


class DispatchTests(unittest.TestCase):
    def run_case(self, failures=(), target=3, families=None, changed=False):
        self.calls = []
        state = view(target)
        families = families or {'a': 'deepseek', 'b': 'moonshot', 'c': 'xiaomi', 'd': 'openai'}
        frames = iter([(False, False, 1), (True, True, 0)] if target == 2 else
                      [(False, False, 2), (True, False, 1), (True, True, 0)])
        lock = threading.Lock()
        def run(leg, model, head):
            with lock:
                self.calls.append(leg)
                if leg in failures:
                    return {'ok': False, 'reason': 'reported failure'}
                state['pass_families'].append(families[leg])
                state['reviewed_families'].append(families[leg])
                floor, goal, missing = next(frames)
                result_frame(state, state['pass_families'], state['reviewed_families'], floor, goal, missing)
                if changed:
                    state['head'] = 'c' * 40
                return {'ok': True, 'url': 'https://github.com/example/review'}
        return dispatch(lambda: state.copy(), lambda leg: (families[leg], None), run)

    def test_parallel_initial_slots_and_replacement_while_other_leg_runs(self):
        import threading
        state = view(target=2, order=['a', 'b', 'c', 'd'])
        started_b = threading.Event()
        replacement = threading.Event()
        lock = threading.Lock()
        calls = []
        def run(leg, model, head):
            with lock:
                calls.append(leg)
            if leg == 'a':
                self.assertTrue(started_b.wait(2), 'second slot must start concurrently')
                return {'ok': False, 'reason': 'failed'}
            if leg == 'b':
                started_b.set()
                self.assertTrue(replacement.wait(2), 'replacement must overlap running leg')
            if leg == 'c':
                replacement.set()
            with lock:
                reviewed = state['reviewed_families'] + [leg]
                result_frame(state, reviewed, reviewed, True, len(reviewed) == 2, 2-len(reviewed))
            return {'ok': True}
        report = dispatch(lambda: state.copy(), lambda leg: (leg, None), run)
        self.assertEqual(set(calls), {'a', 'b', 'c'})
        self.assertTrue(report['target_met'])

    def test_shuffle_once_after_exclusions_and_record_actual_draw(self):
        state = view(target=1, order=['author', 'a', 'b'])
        seen = []
        records = []
        def shuffle(items):
            seen.append(list(items))
            items.reverse()
        def run(leg, *args):
            result_frame(state, ['b'], ['b'], True, True, 0)
            return {'ok': True}
        report = dispatch(lambda: state.copy(), lambda leg: ('openai' if leg == 'author' else leg, None),
                          run, shuffle=shuffle, record=lambda value: records.append(value))
        self.assertEqual(len(seen), 1)
        self.assertEqual([item[0] for item in seen[0]], ['a', 'b'])
        self.assertEqual(report['draw'], ['b', 'a'])
        self.assertEqual(records[0]['draw'], ['b', 'a'])
        self.assertEqual(records[0]['initial'], ['b'])
        self.assertEqual(records[0]['reserve'], ['a'])

    def test_unconfirmed_success_and_child_exception_take_reserves(self):
        for outcome in ({'ok': True, 'url': 'https://github.com/example/review'}, OSError('child unavailable')):
            with self.subTest(outcome=outcome):
                state = view(target=1, order=['a', 'b'])
                calls = []
                records = []
                def run(leg, *args):
                    calls.append(leg)
                    if leg == 'a':
                        if isinstance(outcome, Exception):
                            raise outcome
                        return outcome
                    result_frame(state, ['b'], ['b'], True, True, 0)
                    return {'ok': True}
                result = dispatch(lambda: state.copy(), lambda leg: (leg, None), run,
                                  record=records.append)
                self.assertEqual(set(calls), {'a', 'b'})
                self.assertFalse(result['attempts'][0]['confirmed'])
                self.assertIn('confirmation_reason', result['attempts'][0])
                self.assertEqual(records[0]['attempts'], [])
                self.assertEqual(records[-1], result)

    def test_unavailable_families_never_start_and_stay_out_of_the_draw(self):
        entry = {'family': 'moonshot', 'state': '暂不可用', 'since': '2026-11-26T00:00:00Z',
                 'expected_recovery': '未知'}
        state = view(target=2, order=['a', 'b', 'c', 'd'])
        state['unavailable'] = [entry]
        families = {'a': 'deepseek', 'b': 'moonshot', 'c': 'xiaomi', 'd': 'openai'}
        calls = []
        frames = iter([(False, False, 1), (True, True, 0)])
        lock = threading.Lock()

        def run(leg, model, head):
            with lock:
                calls.append(leg)
                state['pass_families'].append(families[leg])
                state['reviewed_families'].append(families[leg])
                floor, goal, missing = next(frames)
                result_frame(state, state['pass_families'], state['reviewed_families'],
                             floor, goal, missing)
            return {'ok': True}

        report = dispatch(lambda: state.copy(), lambda leg: (families[leg], None), run)
        self.assertEqual(report['draw'], ['a', 'c'])
        self.assertEqual(report['initial'], ['a', 'c'])
        self.assertEqual([a['leg'] for a in report['attempts']], ['a', 'c'])
        self.assertNotIn('b', calls)
        self.assertEqual(report['unavailable'], [entry])

    def test_availability_learned_mid_round_blocks_the_next_dispatch(self):
        entry = {'family': 'xiaomi', 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
                 'expected_recovery': '未知'}
        state = view(target=1, order=['a', 'b'])
        families = {'a': 'deepseek', 'b': 'xiaomi'}
        calls = []

        def run(leg, model, head):
            calls.append(leg)
            if leg == 'a':
                state['unavailable'] = [entry]
                return {'ok': False, 'reason': 'reported failure'}
            result_frame(state, ['b'], ['b'], True, True, 0)
            return {'ok': True}

        report = dispatch(lambda: state.copy(), lambda leg: (families[leg], None), run)
        self.assertEqual(calls, ['a'])
        self.assertEqual(report['draw'], ['a', 'b'])
        self.assertEqual(report['reserve'], ['b'])
        self.assertEqual([a['leg'] for a in report['attempts']], ['a'])
        self.assertEqual(report['unavailable'], [entry])

    def test_dispatched_family_marked_unavailable_is_not_a_skipped_family(self):
        # 额度失败的那条腿已经派出去了：unavailable 是收尾快照，
        # 「本轮因暂不可用跳过没派」不能把它算进去；派没派只看 attempts。
        entry = {'family': 'deepseek', 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
                 'expected_recovery': '未知'}
        state = view(target=1, order=['a', 'b'])
        families = {'a': 'deepseek', 'b': 'xiaomi'}
        calls = []

        def run(leg, model, head):
            calls.append(leg)
            state['unavailable'] = [entry]
            result_frame(state, ['deepseek'], ['deepseek'], True, True, 0)
            return {'ok': True}

        report = dispatch(lambda: state.copy(), lambda leg: (families[leg], None), run)
        self.assertEqual(calls, ['a'])
        self.assertEqual([a['leg'] for a in report['attempts']], ['a'])
        self.assertEqual(report['unavailable'], [entry])
        self.assertEqual(report['skipped_unavailable'], [])

    def test_draw_skip_is_recorded_even_when_the_entry_lapses_before_the_report(self):
        # 开跑前就跳过的事实不随登记到点失效而消失：否则汇总看不到本轮跳过谁。
        entry = {'family': 'xiaomi', 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
                 'expected_recovery': '未知'}
        state = view(target=1, order=['a', 'b'])
        state['unavailable'] = [entry]
        families = {'a': 'deepseek', 'b': 'xiaomi'}
        calls = []

        def run(leg, model, head):
            calls.append(leg)
            state['unavailable'] = []  # 登记到点失效：收尾快照里已经没有这家
            result_frame(state, ['deepseek'], ['deepseek'], True, True, 0)
            return {'ok': True}

        report = dispatch(lambda: state.copy(), lambda leg: (families[leg], None), run)
        self.assertEqual(calls, ['a'])
        self.assertEqual(report['draw'], ['a'])
        self.assertEqual(report['skipped_unavailable'], [entry])
        self.assertEqual(report['unavailable'], [])

    def test_reserve_skip_after_mid_round_availability_is_recorded(self):
        entry = {'family': 'xiaomi', 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
                 'expected_recovery': '未知'}
        state = view(target=1, order=['a', 'b'])
        families = {'a': 'deepseek', 'b': 'xiaomi'}
        calls = []

        def run(leg, model, head):
            calls.append(leg)
            state['unavailable'] = [entry]
            return {'ok': False, 'reason': 'reported failure'}

        report = dispatch(lambda: state.copy(), lambda leg: (families[leg], None), run)
        self.assertEqual(calls, ['a'])
        self.assertEqual(report['reserve'], ['b'])
        self.assertEqual(report['skipped_unavailable'], [entry])
        self.assertEqual(report['unavailable'], [entry])

    def test_exclusion_comes_only_from_the_gate(self):
        # 排除清单只用关卡从推送记录认定的作者（#245 第 2 条「自报多余且可能
        # 报错」）：执行方家族没有自报通道、不追加进排除清单，是正常候选照样
        # 能进抽选和备用顺序；关卡排除的照旧不派。
        state = view(target=1, order=['a', 'b', 'd'])
        families = {'a': 'deepseek', 'b': 'xiaomi', 'd': 'openai'}
        calls = []

        def run(leg, model, head):
            calls.append(leg)
            result_frame(state, ['deepseek'], ['deepseek'], True, True, 0)
            return {'ok': True}

        report = dispatch(lambda: state.copy(), lambda leg: (families[leg], None), run)
        self.assertEqual(report['draw'], ['a', 'b'], '执行方家族照样是候选')
        self.assertEqual(calls, ['a'])
        self.assertEqual(report['reserve'], ['b'])
        self.assertEqual([a['leg'] for a in report['attempts']], ['a'])

    def test_excluded_author_family_in_ledger_is_not_a_skipped_family(self):
        # 关卡排除清单里那家（作者家族）本来就不进抽选结果和备用顺序，登记里
        # 有它也不算「因暂不可用跳过」：没因为暂不可用拿掉过它。
        entry = {'family': 'openai', 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
                 'expected_recovery': '未知'}
        state = view(target=1, order=['a', 'b'])
        state['unavailable'] = [entry]
        families = {'a': 'deepseek', 'b': 'openai'}

        def run(leg, model, head):
            result_frame(state, ['deepseek'], ['deepseek'], True, True, 0)
            return {'ok': True}

        report = dispatch(lambda: state.copy(), lambda leg: (families[leg], None), run)
        self.assertEqual([a['leg'] for a in report['attempts']], ['a'])
        self.assertEqual(report['unavailable'], [entry])
        self.assertEqual(report['skipped_unavailable'], [])

    def test_reviewed_family_in_ledger_is_not_a_skipped_family(self):
        # 本 head 已交卷的家族不进抽选结果和备用顺序，登记里有它也不算跳过。
        entry = {'family': 'moonshot', 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
                 'expected_recovery': '未知'}
        state = view(target=1, order=['a', 'b'])
        state['unavailable'] = [entry]
        state['reviewed_families'] = ['moonshot']
        families = {'a': 'deepseek', 'b': 'moonshot'}

        def run(leg, model, head):
            result_frame(state, ['deepseek'], ['moonshot', 'deepseek'], True, True, 0)
            return {'ok': True}

        report = dispatch(lambda: state.copy(), lambda leg: (families[leg], None), run)
        self.assertEqual([a['leg'] for a in report['attempts']], ['a'])
        self.assertEqual(report['unavailable'], [entry])
        self.assertEqual(report['skipped_unavailable'], [])

    def test_non_candidate_family_in_ledger_is_not_a_skipped_family(self):
        # 根本不在候选里的家族，登记里有它也不算「本轮因暂不可用跳过」。
        entry = {'family': 'google', 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
                 'expected_recovery': '未知'}
        state = view(target=1, order=['a', 'b'])
        state['unavailable'] = [entry]
        families = {'a': 'deepseek', 'b': 'xiaomi'}

        def run(leg, model, head):
            result_frame(state, ['deepseek'], ['deepseek'], True, True, 0)
            return {'ok': True}

        report = dispatch(lambda: state.copy(), lambda leg: (families[leg], None), run)
        self.assertEqual([a['leg'] for a in report['attempts']], ['a'])
        self.assertEqual(report['unavailable'], [entry])
        self.assertEqual(report['skipped_unavailable'], [])

    def test_only_the_family_taken_out_by_unavailability_is_a_skipped_family(self):
        # 只列本来会进抽选结果或备用顺序、因为暂不可用被拿掉的家族；
        # 登记里的执行方、已交卷、不是候选的都不进。
        genuine = {'family': 'xiaomi', 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
                   'expected_recovery': '未知'}
        noise = [{'family': 'openai', 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
                  'expected_recovery': '未知'},
                 {'family': 'moonshot', 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
                  'expected_recovery': '未知'},
                 {'family': 'google', 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
                  'expected_recovery': '未知'}]
        state = view(target=1, order=['a', 'b'])
        state['unavailable'] = [genuine] + noise
        state['reviewed_families'] = ['moonshot']
        families = {'a': 'deepseek', 'b': 'xiaomi'}

        def run(leg, model, head):
            result_frame(state, ['deepseek'], ['moonshot', 'deepseek'], True, True, 0)
            return {'ok': True}

        report = dispatch(lambda: state.copy(), lambda leg: (families[leg], None), run)
        self.assertEqual([a['leg'] for a in report['attempts']], ['a'])
        self.assertEqual(report['draw'], ['a'])
        self.assertEqual(report['skipped_unavailable'], [genuine])

    def test_public_record_failure_stops_before_starting_any_model(self):
        from unittest.mock import Mock
        run = Mock()
        def fail(_):
            raise OSError('cannot publish draw')
        with self.assertRaisesRegex(OSError, 'publish draw'):
            dispatch(lambda: view(), lambda leg: (leg, None), run, record=fail)
        run.assert_not_called()

    def test_identification_failure_is_in_public_record_and_does_not_consume_slot(self):
        state = view(target=1, order=['bad', 'a'])
        def identify(leg):
            if leg == 'bad':
                raise ValueError('unsupported model')
            return leg, None
        def run(leg, *args):
            result_frame(state, ['a'], ['a'], True, True, 0)
            return {'ok': True}
        records = []
        report = dispatch(lambda: state.copy(), identify, run, record=records.append)
        self.assertEqual(records[0]['attempts'][0]['reason'], 'unsupported model')
        self.assertEqual(report['initial'], ['a'])
        self.assertTrue(report['target_met'])

    def test_gate_minimum_result_is_authoritative_even_if_local_count_disagrees(self):
        for minimum_met, passes in [(True, []), (False, ['deepseek', 'moonshot'])]:
            state = view(order=['a'])
            result_frame(state, passes, ['deepseek', 'moonshot'], minimum_met, True, 0)
            calls = []
            result = dispatch(lambda: state.copy(), lambda leg: ('deepseek', None),
                              lambda *args: calls.append(args) or {'ok': False})
            self.assertEqual(result['minimum_met'], minimum_met)
            self.assertEqual(calls, [])

    def test_already_complete_block_is_not_dispatched_again(self):
        state = view(target=2, order=['a', 'b'])
        result_frame(state, [], ['deepseek'], False, False, 1)
        calls = []
        result = dispatch(lambda: state.copy(),
                          lambda leg: ({'a': 'deepseek', 'b': 'moonshot'}[leg], None),
                          lambda leg, *args: calls.append(leg) or {'ok': False, 'reason': 'failure'})
        self.assertEqual(calls, ['b'])
        self.assertEqual(result['reviewed_families'], ['deepseek'])

    def test_failure_tries_next_in_draw_order(self):
        result = self.run_case(failures=['a'], target=2)
        self.assertEqual(set(self.calls), {'a', 'b', 'c'})
        self.assertTrue(result['minimum_met'])
        self.assertTrue(result['target_met'])
        self.assertEqual(result['attempts'][0]['reason'], 'reported failure')

    def test_exhaustion_below_floor_is_owner_handoff(self):
        result = self.run_case(failures=['a', 'b'])
        self.assertEqual(set(self.calls), {'a', 'b', 'c'})
        self.assertFalse(result['minimum_met'])
        self.assertEqual(result['next_step'], '交业主')

    def test_floor_met_missing_target_does_not_block(self):
        result = self.run_case(failures=['a'])
        self.assertEqual(set(self.calls), {'a', 'b', 'c'})
        self.assertTrue(result['minimum_met'])
        self.assertFalse(result['target_met'])
        self.assertEqual(result['missing_target'], 1)

    def test_same_family_and_builder_never_fill_budget(self):
        result = self.run_case(families={'a': 'openai', 'b': 'deepseek', 'c': 'deepseek', 'd': 'anthropic'})
        self.assertEqual(self.calls, ['b'])
        self.assertFalse(result['minimum_met'])

    def test_head_change_stops_without_reviewing_other_head(self):
        with self.assertRaisesRegex(ValueError, 'head'):
            self.run_case(changed=True, target=1)
        self.assertEqual(self.calls, ['a'])

    def test_block_is_a_completed_review_but_not_a_pass(self):
        # 「还差几家」按合格 PASS 算：BLOCK 交卷后目标位仍空着，要继续补派；
        # 交卷的家族不重复派。
        state = view(target=2, order=['a', 'b', 'c'])
        calls = []
        lock = threading.Lock()
        verdicts = {'a': ('deepseek', False), 'b': ('moonshot', True), 'c': ('xiaomi', True)}
        def run(leg, model, head):
            with lock:
                calls.append(leg)
                family, passed = verdicts[leg]
                reviewed = state['reviewed_families'] + [family]
                passes = state['pass_families'] + ([family] if passed else [])
                result_frame(state, passes, reviewed, len(passes) >= 1, len(passes) >= 2,
                             2 - len(passes))
            return {'ok': True, 'url': 'https://github.com/example/review'}
        result = dispatch(lambda: state.copy(),
                          lambda leg: (verdicts[leg][0], None), run)
        self.assertEqual(len(calls), 3, 'BLOCK 占满目标位、合格 PASS 不够时仍补派')
        self.assertEqual(set(calls), {'a', 'b', 'c'})
        self.assertEqual(set(result['reviewed_families']), {'deepseek', 'moonshot', 'xiaomi'})
        self.assertTrue(result['target_met'])
        self.assertTrue(result['minimum_met'])

    def test_lost_publication_response_uses_actual_gate_state(self):
        state = view(target=2, order=['a', 'b'])
        first_done = threading.Event()
        def run(leg, model, head):
            if leg == 'a':
                result_frame(state, ['deepseek'], ['deepseek'], True, False, 1)
                first_done.set()
                return {'ok': False, 'reason': 'publication response lost'}
            self.assertTrue(first_done.wait(2))
            result_frame(state, ['deepseek', 'moonshot'], ['deepseek', 'moonshot'], True, True, 0)
            return {'ok': True, 'url': 'https://github.com/example/review'}
        result = dispatch(lambda: state.copy(),
                          lambda leg: ({'a': 'deepseek', 'b': 'moonshot'}[leg], None), run)
        self.assertTrue(result['target_met'])
        self.assertEqual(result['missing_target'], 0)
        self.assertFalse(result['attempts'][0]['ok'])

    def test_gate_already_finalized_starts_no_more_legs(self):
        state = view(target=3, order=['a', 'b'])
        state.update(finalized=True, minimum_met=False, target_met=False, missing_target=2)
        calls = []
        report = dispatch(lambda: state.copy(), lambda leg: (leg, None),
                          lambda *args: calls.append(args) or {'ok': True})
        self.assertEqual(calls, [])
        self.assertTrue(report['finalized'])

    def test_policy_change_stops(self):
        state = view(order=['a', 'b'])
        def read():
            state['policy_sha'] += 'x'
            return state.copy()
        with self.assertRaisesRegex(ValueError, 'policy'):
            dispatch(read, lambda leg: ('deepseek', None), lambda *args: {'ok': False})


class PublisherIntegrationTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch
        sleeper = patch("time.sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def load_publisher(self):
        import importlib.util
        import importlib.machinery
        root = Path(__file__).resolve().parents[1]
        loader = importlib.machinery.SourceFileLoader('dispatch_publisher', str(root / 'bin/review-pr'))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        publisher = importlib.util.module_from_spec(spec)
        loader.exec_module(publisher)
        return publisher

    def test_auto_pins_head_and_cursor_model_and_keeps_logs_outside_repo(self):
        self.publisher_case(True)

    def test_partial_or_unconfirmed_publication_does_not_fill_target(self):
        for complete in (False, None):
            with self.subTest(complete=complete):
                self.publisher_case(complete)

    def test_notice_failure_preserves_report_and_exit(self):
        self.publisher_case(False, OSError('network unavailable'))

    def test_last_leg_then_gate_direct_merge_reports_success_without_failure_notice(self):
        # 关卡在派发器收尾前按本轮评审直接合并时，桥返回的仍是同一 head 的成功状态。
        # 这里钉住派发器不把预期内的关闭改写成 state_unavailable。
        import tempfile, json, io, subprocess
        from unittest.mock import patch
        from contextlib import redirect_stdout, redirect_stderr
        publisher = self.load_publisher()
        state = view(target=1, order=['subkimi'])
        merged = False
        def read(*args):
            value = state.copy()
            if merged:
                result_frame(value, ['moonshot'], ['moonshot'], True, True, 0)
                value['pr_state'] = 'closed'
            return value
        def run(command, **kwargs):
            nonlocal merged
            merged = True
            result_frame(state, ['moonshot'], ['moonshot'], True, True, 0)
            return subprocess.CompletedProcess(command, 0, 'https://github.com/example/review\n', '')
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(publisher, 'publish_dispatch_failure') as failure_publication, \
             patch.object(publisher, 'publish_dispatch_record', return_value=123), \
             patch.object(publisher, 'data_path', return_value=Path(directory)), \
             patch.object(publisher, 'read_dispatch_state', side_effect=read), \
             patch.object(publisher._leg_session, 'choose_leg', return_value=('moonshot', None)), \
             patch.object(publisher.subprocess, 'run', side_effect=run), \
             patch.dict(os.environ, {'GH_TOKEN': 'not-for-model'}), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(publisher.auto_dispatch('example/repo', 1), 0)
            failure_publication.assert_not_called()
            report = json.loads(next(Path(directory).glob('*/summary.json')).read_text())
            self.assertTrue(report['minimum_met'])
            self.assertTrue(report['target_met'])
            self.assertNotIn('stopped', report)

    def test_merged_head_other_than_reviewed_still_fails(self):
        # 关卡合并的不是这一轮评审的 head：仍然按读到的状态不符报失败。
        import tempfile, io
        from unittest.mock import patch
        from contextlib import redirect_stdout, redirect_stderr
        publisher = self.load_publisher()
        state = view(target=1, order=['subkimi'])
        state.update(finalized=True, minimum_met=True, target_met=True, missing_target=0,
                     reviewed_families=['moonshot'])
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(publisher, 'publish_dispatch_failure') as failure_publication, \
             patch.object(publisher, 'publish_dispatch_record', return_value=123), \
             patch.object(publisher, 'data_path', return_value=Path(directory)), \
             patch.object(publisher, 'read_dispatch_state', return_value=state.copy()), \
             patch.dict(os.environ, {'GH_TOKEN': 'not-for-model'}), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(ValueError, 'head_changed'):
                publisher.auto_dispatch('example/repo', 1, expected_head='b' * 40)
            failure_publication.assert_called_once()

    def test_label_merge_before_target_reports_success_without_failure_notice(self):
        # 业主在凑够目标前按合并标签让关卡合并时，派发器也不能把收尾改写成失败。
        import tempfile, json, io, subprocess
        from unittest.mock import patch
        from contextlib import redirect_stdout, redirect_stderr
        publisher = self.load_publisher()
        state = view(target=3, order=['subkimi'])
        state.update(finalized=True, minimum_met=False, target_met=False, missing_target=2,
                     reviewed_families=['moonshot'])
        calls = []
        def run(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, '', '')
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(publisher, 'publish_dispatch_failure') as failure_publication, \
             patch.object(publisher, 'publish_dispatch_record', return_value=123), \
             patch.object(publisher, 'data_path', return_value=Path(directory)), \
             patch.object(publisher, 'read_dispatch_state', return_value=state.copy()), \
             patch.object(publisher._leg_session, 'choose_leg', return_value=('moonshot', None)), \
             patch.object(publisher.subprocess, 'run', side_effect=run), \
             patch.dict(os.environ, {'GH_TOKEN': 'not-for-model'}), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(publisher.auto_dispatch('example/repo', 1), 0)
            failure_publication.assert_not_called()
            self.assertEqual(calls, [], '已合并后不再启动新的评审腿')
            report = json.loads(next(Path(directory).glob('*/summary.json')).read_text())
            self.assertTrue(report['finalized'])
            self.assertFalse(report['minimum_met'])
            self.assertNotIn('stopped', report)

    def publisher_case(self, complete, notice_error=None):
        import tempfile, json, io, subprocess
        from unittest.mock import patch
        from contextlib import redirect_stdout, redirect_stderr
        publisher = self.load_publisher()
        state = view(target=1, order=['subcursor'])
        seen = []
        publications = []
        def publish_record(_repository, _number, _report, *, publication):
            publications.append((publication, publication.get('id')))
            publication['id'] = 123
            return 123
        def run(command, **kwargs):
            seen.append((command, kwargs))
            result_frame(state, ['moonshot'] if complete else [], ['moonshot'] if complete else [],
                         bool(complete), bool(complete), 0 if complete else 1)
            return subprocess.CompletedProcess(command, 0, 'https://github.com/example/review\n', '')
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(publisher, 'publish_dispatch_failure', side_effect=notice_error) as failure_publication, \
             patch.object(publisher, 'publish_dispatch_record', side_effect=publish_record) as public_record, \
             patch.object(publisher, 'data_path', return_value=Path(directory)), \
             patch.object(publisher, 'read_dispatch_state', side_effect=lambda *args: state.copy()) as read, \
             patch.object(publisher._leg_session, 'choose_leg', return_value=('moonshot', 'kimi-test')), \
             patch.object(publisher.subprocess, 'run', side_effect=run), \
             patch.dict(os.environ, {'GH_TOKEN': 'not-for-model'}), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(publisher.auto_dispatch('example/repo', 1), 0 if complete else 2)
            reports = list(Path(directory).glob('*/summary.json'))
            self.assertEqual(len(reports), 1)
            self.assertGreaterEqual(public_record.call_count, 2)
            self.assertIsNone(publications[0][1])
            self.assertEqual(publications[-1][1], 123)
            self.assertTrue(all(state is publications[0][0] for state, _ in publications))
            if not complete:
                self.assertIsNot(failure_publication.call_args.kwargs['publication'], publications[0][0])
            report = json.loads(reports[0].read_text())
            self.assertEqual(report['pass_families'], ['moonshot'] if complete else [])
            self.assertEqual(report['target_met'], bool(complete))
            self.assertEqual(failure_publication.call_count, 0 if complete else 1)
            self.assertTrue(all(call.args == ('example/repo', 1) for call in read.call_args_list))
        command, kwargs = seen[0]
        self.assertEqual(command[-2:], ['--expected-head', 'a' * 40])
        self.assertEqual(kwargs['env']['CURSOR_MODEL'], 'kimi-test')
        self.assertNotIn('GH_TOKEN', kwargs['env'])

    def test_failed_child_diagnostics_stay_local_and_record_errors_do_not_stop_reserve(self):
        import tempfile, io, subprocess, json
        from unittest.mock import patch
        from contextlib import redirect_stdout, redirect_stderr
        publisher = self.load_publisher()
        state = view(target=1, order=['subkimi', 'submimo'])
        private = '/srv/fixture-user/failures/demo fixture-user@fixture-host token: invalid'
        calls, bodies = [], []
        def run(command, **kwargs):
            leg = command[command.index('--leg')+1]
            calls.append(leg)
            if leg == 'subkimi':
                return subprocess.CompletedProcess(command, 2, '', private)
            result_frame(state, ['xiaomi'], ['xiaomi'], True, True, 0)
            return subprocess.CompletedProcess(command, 0, 'https://github.com/example/review\n', '')
        def api(token, endpoint, payload=None, **kwargs):
            if payload is None:
                if '/contents/' in endpoint:
                    from test_review_pr import policy_response, CI_POLICY
                    return policy_response(CI_POLICY)
                return '[]' if '/comments?' in endpoint else {}
            bodies.append(payload['body'])
            return {'id': 123}
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(publisher, 'data_path', return_value=Path(directory)), \
             patch.object(publisher, 'read_dispatch_state', side_effect=lambda *args: state.copy()), \
             patch.object(publisher._leg_session, 'choose_leg', side_effect=lambda leg, _: ('moonshot' if leg == 'subkimi' else 'xiaomi', None)), \
             patch.object(publisher.subprocess, 'run', side_effect=run), \
             patch.object(publisher._leg_session, 'run', side_effect=publisher.ReviewError('privacy: '+private)), \
             patch.object(publisher, 'github', side_effect=api), \
             patch('random.SystemRandom.shuffle', side_effect=lambda items: None), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(publisher.auto_dispatch('example/repo', 1), 0)
            self.assertEqual(calls, ['subkimi', 'submimo'])
            self.assertEqual(bodies, [])
            self.assertIn('fixture-user@fixture-host', next(Path(directory).glob('*/subkimi.log')).read_text())
            report = json.loads(next(Path(directory).glob('*/summary.json')).read_text())
            self.assertTrue(report['target_met'])

    def test_private_child_error_is_published_only_as_category_and_replaced(self):
        import tempfile, io, subprocess
        from unittest.mock import patch
        from contextlib import redirect_stdout, redirect_stderr
        publisher = self.load_publisher()
        state = view(target=1, order=['subkimi', 'submimo'])
        private = '/srv/fixture-user/failures/demo fixture-user@fixture-host auth failed'
        calls, bodies = [], []
        def run(command, **kwargs):
            leg = command[command.index('--leg')+1]
            calls.append(leg)
            if leg == 'subkimi':
                return subprocess.CompletedProcess(command, 2, '', private)
            result_frame(state, ['xiaomi'], ['xiaomi'], True, True, 0)
            return subprocess.CompletedProcess(command, 0, 'https://github.com/example/review\n', '')
        def api(token, endpoint, payload=None, **kwargs):
            if payload is None:
                if '/contents/' in endpoint:
                    from test_review_pr import policy_response, CI_POLICY
                    return policy_response(CI_POLICY)
                return '[]' if '/comments?' in endpoint else {}
            bodies.append(payload['body'])
            if len(bodies) == 2:
                raise OSError('comment temporarily unavailable '+private)
            return {'id': 123}
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(publisher, 'data_path', return_value=Path(directory)), \
             patch.object(publisher, 'read_dispatch_state', side_effect=lambda *args: state.copy()), \
             patch.object(publisher._leg_session, 'choose_leg', side_effect=lambda leg, _: ('moonshot' if leg == 'subkimi' else 'xiaomi', None)), \
             patch.object(publisher.subprocess, 'run', side_effect=run), \
             patch.object(publisher._leg_session, 'run'), \
             patch.object(publisher, 'review_token', return_value='token'), \
             patch.object(publisher, 'github', side_effect=api), \
             patch('random.SystemRandom.shuffle', side_effect=lambda items: None), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(publisher.auto_dispatch('example/repo', 1), 0)
        self.assertEqual(calls, ['subkimi', 'submimo'])
        self.assertGreaterEqual(len(bodies), 3)
        for body in bodies:
            self.assertNotIn('fixture-user', body)
            self.assertNotIn('fixture-host', body)
            self.assertNotIn('/srv/', body)

    def test_published_leg_then_head_change_reports_stop_without_failure(self):
        import tempfile, io, subprocess, json
        from unittest.mock import patch
        from contextlib import redirect_stdout, redirect_stderr
        publisher = self.load_publisher()
        state = view(target=1, order=['subkimi', 'submimo'])
        reads, bodies, calls = [], [], []
        def read(*args):
            reads.append(None)
            value = state.copy()
            if calls:
                value['head'] = 'c'*40
            return value
        def run(command, **kwargs):
            calls.append(command[command.index('--leg')+1])
            return subprocess.CompletedProcess(command, 0, 'https://github.com/example/review\n', '')
        def api(token, endpoint, payload=None, **kwargs):
            if payload is None:
                if '/contents/' in endpoint:
                    from test_review_pr import policy_response, CI_POLICY
                    return policy_response(CI_POLICY)
                return '[]' if '/comments?' in endpoint else {}
            bodies.append(payload['body'])
            return {'id': 123}
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(publisher, 'data_path', return_value=Path(directory)), \
             patch.object(publisher, 'read_dispatch_state', side_effect=read), \
             patch.object(publisher._leg_session, 'choose_leg', return_value=('moonshot', None)), \
             patch.object(publisher.subprocess, 'run', side_effect=run), \
             patch.object(publisher._leg_session, 'run'), \
             patch.object(publisher, 'review_token', return_value='token'), \
             patch.object(publisher, 'github', side_effect=api), \
             patch('random.SystemRandom.shuffle', side_effect=lambda items: None), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(ValueError):
                publisher.auto_dispatch('example/repo', 1)
        public = json.loads(bodies[-1].split('```json\n')[1].split('\n```')[0])
        self.assertEqual(calls, ['subkimi'])
        self.assertEqual(public.get('stopped'), 'head_changed')
        self.assertEqual(public['attempts'], [{'leg': 'subkimi', 'started': True}])

    def test_facts_timeout_is_recorded_and_prints_its_directory(self):
        import tempfile, io, subprocess
        from unittest.mock import patch
        from contextlib import redirect_stderr
        publisher = self.load_publisher()
        with patch.object(publisher, 'review_token', return_value='read-token'), \
             patch.object(publisher, 'program', return_value=Path('/fake/node')), \
             patch.object(publisher.subprocess, 'run', side_effect=subprocess.TimeoutExpired('node', 300)):
            with self.assertRaisesRegex(publisher.ReviewError, 'timed out'):
                publisher.read_dispatch_state('example/repo', 1)
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(publisher, 'publish_dispatch_failure') as failure_publication, \
             patch.object(publisher, 'publish_dispatch_record', return_value=123) as public_record, \
             patch.object(publisher, 'data_path', return_value=Path(directory)), \
             patch.object(publisher, 'read_dispatch_state', side_effect=publisher.ReviewError('facts timed out')), \
             patch('time.sleep'), \
             redirect_stderr(stderr):
            with self.assertRaisesRegex(ValueError, 'state_unavailable'):
                publisher.auto_dispatch('example/repo', 1)
            failures = list(Path(directory).glob('*/failure.txt'))
            self.assertEqual(len(failures), 1)
            failure_publication.assert_called_once()
            self.assertIn(str(failures[0].parent), stderr.getvalue())


class FallbackDispatchTests(unittest.TestCase):
    def test_one_unused_family_even_when_target_full_and_no_repeat(self):
        state=view(target=2)
        state.update(reviewed_families=['deepseek','moonshot'],pass_families=['deepseek','moonshot'],
                     missing_target=0,minimum_met=True,target_met=True,
                     historical_families=['deepseek','moonshot'])
        state['fallback']=dict(required=True,ready=True,done=False)
        calls=[]
        def run(leg,model,head,*,purpose):
            self.assertEqual(purpose,'fallback')
            calls.append(leg)
            state['fallback'].update(done=True,ready=False)
            return dict(ok=True)
        identify=lambda leg:({'a':'deepseek','b':'moonshot','c':'xiaomi','d':'openai'}[leg],None)
        state['plan']['order'].insert(0,'bad')
        good_identify=identify
        def identify(leg):
            if leg=='bad':raise ValueError('not configured')
            return good_identify(leg)
        first=dispatch(lambda:state,identify,run)
        self.assertEqual(calls,['c'])
        self.assertEqual(first['attempts'][-1]['purpose'],'fallback')
        dispatch(lambda:state,identify,run)
        self.assertEqual(calls,['c'])

if __name__ == '__main__':
    unittest.main()
