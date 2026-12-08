"""Random family draw and bounded parallel execution; qualification belongs to the gate."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from copy import deepcopy
from enum import Enum
from random import SystemRandom

from _family_availability import entry_family


class StopReason(str, Enum):
    """Dispatcher control-flow codes and their safe public descriptions."""
    def __new__(cls, code, description):
        obj = str.__new__(cls, code)
        obj._value_ = code
        obj.description = description
        return obj

    HEAD_CHANGED = ('head_changed', 'PR 提交已变化')
    POLICY_CHANGED = ('policy_changed', '项目策略已变化')
    STATE_UNAVAILABLE = ('state_unavailable', '无法确认当前关卡状态')
    LEDGER_UNAVAILABLE = ('ledger_unavailable', '无法确认各家可用性')
    DISPATCH_ERROR = ('dispatch_error', '派发流程中止，状态待核实')


class DispatchStopped(ValueError):
    """A known dispatcher stop, independent of any individual leg outcome."""
    def __init__(self, reason):
        self.reason = StopReason(reason).value
        super().__init__(self.reason)


def unavailable_entries(entries):
    """family → 登记项；认不出家族名的项跳过。公开投影由 review-pr 做，这里只决定不派。"""
    result = {}
    for entry in entries or []:
        family = entry_family(entry)
        if family:
            result[family] = entry
    return result


def dispatch(read_state, identify, run, *, shuffle=None, record=None):
    def read():
        try:
            return read_state()
        except DispatchStopped:
            raise
        except (ValueError, OSError) as exc:
            raise DispatchStopped(StopReason.STATE_UNAVAILABLE) from exc

    state = read()
    head, policy_sha = state['head'], state['policy_sha']
    plan = state['plan']
    if not plan['order']:
        raise ValueError('project default-branch policy has no review_dispatch candidates')
    fallback = state.get('fallback', {}).get('ready') is True
    attempts, candidates = [], []
    # 不派谁只用关卡的排除清单和已审家族（#245 第 2 条：家族由程序从推送
    # 记录认定，执行方自报多余且可能报错，没有去处）。
    families = set(state['excluded']) | (set() if fallback else set(state['reviewed_families']))
    unavailable = unavailable_entries(state.get('unavailable'))
    skipped = {}
    for leg in plan['order']:
        try:
            family, model = identify(leg)
        except (ValueError, OSError) as exc:
            attempts.append(dict(leg=leg, ok=False, reason=str(exc)))
            continue
        if family in families:
            continue
        # 派活之前先弄清各家可用性：暂不可用的家不派、不进抽选记录，跳过即可。
        # 跳过的事实单独记下：登记到点失效后汇总仍要知道本轮没派谁。
        if family in unavailable:
            skipped[family] = unavailable[family]
            continue
        families.add(family)
        candidates.append((leg, family, model))
    (shuffle or SystemRandom().shuffle)(candidates)
    if fallback:
        history = set(state.get('historical_families', []))
        candidates.sort(key=lambda item: item[1] in history)
    draw = [item[0] for item in candidates]
    # 关卡已按这个 head 合并时，这一轮已经收尾：不再启动新腿。
    slots = 0 if state.get('finalized') else (1 if fallback else state['missing_target'])
    initial, reserve = draw[:slots], draw[slots:]
    running = {}

    def refresh():
        value = read()
        if value['head'] != head:
            raise DispatchStopped(StopReason.HEAD_CHANGED)
        if value['policy_sha'] != policy_sha:
            raise DispatchStopped(StopReason.POLICY_CHANGED)
        return value

    def report():
        outcomes = deepcopy(attempts)
        for attempt in outcomes:
            if attempt.get('status') == 'finished':
                attempt['confirmed'] = (state.get('fallback', {}).get('done') is True if fallback
                                        else attempt['family'] in state['reviewed_families'])
                if not attempt['confirmed']:
                    attempt['confirmation_reason'] = 'no complete review confirmed by gate'
        # 「本轮因暂不可用跳过没派」只含派发决定那一刻因为暂不可用、从抽选结果或
        # 备用顺序里拿掉的家族：执行方、已交卷、不在候选里的都不进（派没派只看 attempts）。
        # 到点失效的保留当时的登记；还在登记的用最新一份。
        fresh = unavailable_entries(state.get('unavailable'))
        skipped_out = {family: fresh.get(family, entry) for family, entry in skipped.items()}
        return deepcopy(dict(head=head, policy_sha=policy_sha, plan=plan,
                             purpose='fallback' if fallback else 'review',
                             draw=draw, initial=initial, reserve=reserve, attempts=outcomes,
                             finalized=bool(state.get('finalized')),
                             unavailable=state.get('unavailable') or [],
                             skipped_unavailable=[skipped_out[family] for family in sorted(skipped_out)],
                             **{key: state[key] for key in ('reviewed_families', 'pass_families',
                                'minimum_met', 'target_met', 'missing_target', 'next_step', 'gate')}))

    def emit():
        if record:
            record(report())

    # Attempt the draw/outcome record before starting models or replacements.
    # Only the main thread touches the gate/record; the caller handles write failures.
    emit()
    with ThreadPoolExecutor(max_workers=max(1, slots)) as pool:
        while True:
            state = refresh()
            # 跑到一半被关卡合并：不再启动新腿，等已在跑的腿收尾后按成功结束。
            if state.get('finalized'):
                candidates.clear()
            pending = sum(attempt['family'] not in state['reviewed_families']
                          for attempt in running.values())
            available = (int(not any(a.get('status') for a in attempts) and state.get('fallback', {}).get('ready') is True)
                         if fallback else max(0, state['missing_target'] - pending))
            while available and candidates:
                leg, family, model = candidates.pop(0)
                # 补派是又一次派活决定：中途登记进来的暂不可用家族同样不启动。
                if family in state['excluded'] or (not fallback and family in state['reviewed_families']):
                    continue
                fresh = unavailable_entries(state.get('unavailable'))
                if family in fresh:
                    skipped[family] = fresh[family]
                    continue
                attempt = dict(leg=leg, family=family, status='running')
                if fallback:
                    attempt['purpose'] = 'fallback'
                attempts.append(attempt)
                running[pool.submit(run, leg, model, head, **({'purpose':'fallback'} if fallback else {}))] = attempt
                available -= 1
            if not running:
                break
            emit()
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                attempt = running.pop(future)
                try:
                    outcome = future.result()
                except (ValueError, OSError) as exc:
                    outcome = dict(ok=False, reason=str(exc))
                attempt.update(outcome, status='finished')
            state = refresh()
            emit()
    state = refresh()
    emit()
    return report()
