import _no_egress
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
ROOT = Path(__file__).resolve().parents[1]
import sys
sys.path.insert(0, str(ROOT / 'bin'))
loader = importlib.machinery.SourceFileLoader('notice_publisher', str(ROOT / 'bin/review-pr'))
spec = importlib.util.spec_from_loader(loader.name, loader)
publisher = importlib.util.module_from_spec(spec)
loader.exec_module(publisher)

class Notice(unittest.TestCase):
    def setUp(self):
        sleeper = patch("time.sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def test_public_draw_record_is_privacy_checked_and_updated_in_same_comment(self):
        report = {'head': 'a'*40, 'draw': ['subkimi', 'submimo'],
                  'initial': ['subkimi'], 'reserve': ['submimo'],
                  'attempts': [{'leg': 'subkimi', 'ok': False, 'reason': 'timed out', 'failure_kind': 'timeout'}]}
        with patch.object(publisher, 'review_token', return_value='token'), \
             patch.object(publisher._leg_session, 'run') as privacy, \
             patch.object(publisher, 'github', return_value={'id': 123}) as api:
            identifier = publisher.publish_dispatch_record('example/repo', 1, report)
            self.assertEqual(identifier, 123)
            self.assertEqual(api.call_args.args[1], 'repos/example/repo/issues/1/comments')
            body = api.call_args.args[2]['body']
            self.assertNotIn('运行超时', body)
            public = json.loads(body.split('```json\n')[1].split('\n```')[0])
            self.assertEqual(public['draw'], report['draw'])
            self.assertNotIn('failure_kind', public['attempts'][0])
            publisher.publish_dispatch_record('example/repo', 1, report, identifier)
            self.assertEqual(api.call_args.args[1], 'repos/example/repo/issues/comments/123')
            self.assertEqual(api.call_args.kwargs, {'method': 'PATCH'})
            self.assertEqual(privacy.call_count, 2)
            self.assertTrue(all(call.args[0][1] == '--files' for call in privacy.call_args_list))

    def test_public_record_never_copies_diagnostics_or_unknown_fields(self):
        private = '/srv/fixture-user/review-failures/demo on fixture-user@fixture-host token: invalid'
        report = {'head': 'a'*40, 'draw': ['subkimi', private], 'initial': ['subkimi'], 'reserve': [private],
                  'gate': {'summary': private}, 'next_step': private,
                  'attempts': [{'leg': 'subkimi', 'ok': False, 'failure_kind': 'auth',
                                'reason': private, 'url': 'https://github.com/'+private}],
                  'extra': private}
        with patch.object(publisher, 'review_token', return_value='token'), \
             patch.object(publisher._leg_session, 'run'), \
             patch.object(publisher, 'github', return_value={'id': 123}) as api:
            publisher.publish_dispatch_record('example/repo', 1, report)
            publisher.publish_dispatch_failure('example/repo', 1, 'a'*40, ['subkimi'], report)
        for call in api.call_args_list:
            body = call.args[2]['body']
            for value in ('fixture-user', 'fixture-host', '/srv/', 'token: invalid'):
                self.assertNotIn(value, body)
        body = api.call_args.args[2]['body']
        for value in ('fixture-user', 'fixture-host', '/srv/', 'token: invalid'):
            self.assertNotIn(value, body)
        public = json.loads(body.split('```json\n')[1].split('\n```')[0])
        self.assertNotIn('failure_kind', public['attempts'][0])
        self.assertNotIn('gate', public)

    def test_timeout_is_not_public_failure_and_stop_preserves_started_legs(self):
        cases = [
            {'head': 'a'*40, 'attempts': [{'leg': 'subkimi', 'status': 'finished',
              'ok': False, 'confirmed': False, 'failure_kind': 'timeout', 'reason': 'review leg failed: timeout'}]},
            {'head': 'a'*40, 'stopped': 'head_changed', 'attempts': [{'leg': 'subkimi',
              'status': 'finished', 'ok': True, 'confirmed': True}]},
        ]
        with patch.object(publisher, 'review_token', return_value='token'), \
             patch.object(publisher._leg_session, 'run'), \
             patch.object(publisher, 'github', return_value={'id': 123}) as api:
            for report in cases:
                publisher.publish_dispatch_failure('example/repo', 1, 'a'*40, ['subkimi'], report)
                body = api.call_args.args[2]['body']
                public = json.loads(body.split('```json\n')[1].split('\n```')[0])
                for item in public['attempts']:
                    self.assertNotIn('ok', item)
                    self.assertNotIn('failure_kind', item)
                    self.assertNotIn('reason', item)
                    self.assertTrue(item['started'])
                if report.get('stopped'):
                    self.assertEqual(public['stopped'], 'head_changed')
                    self.assertNotIn('confirmed', public['attempts'][0])
                else:
                    self.assertFalse(public['attempts'][0]['confirmed'])

    def test_every_defined_stop_reason_is_public_and_unknown_stop_stays_stopped(self):
        unknown = '/srv/fixture-user on fixture-host: unknown stop'
        public = publisher.public_dispatch_report({'stopped': unknown})
        self.assertTrue(public['stopped'])
        self.assertTrue(public['stop_reason'])
        self.assertNotIn(unknown, json.dumps(public))

        from _review_dispatch import StopReason, DispatchStopped
        for reason in StopReason:
            with self.subTest(reason=reason):
                stop = DispatchStopped(reason)
                public = publisher.public_dispatch_report({'stopped': stop.reason,
                    'attempts': [{'leg': 'subkimi', 'confirmed': True}]})
                self.assertEqual(public['stopped'], reason.value)
                self.assertEqual(public['stop_reason'], reason.description)
                self.assertNotIn('confirmed', public['attempts'][0])

    def test_public_record_carries_availability_fixed_fields_only(self):
        private = '/srv/fixture-user/review-failures/demo on fixture-host token: invalid'
        report = {'head': 'a'*40,
                  'unavailable': [
                      {'family': 'moonshot', 'state': '暂不可用', 'since': '2026-11-26T00:00:00Z',
                       'expected_recovery': '未知'},
                      {'family': 'cursor', 'state': '暂不可用', 'since': '2026-11-24T00:00:00Z',
                       'expected_recovery': '2026-12-01T00:00:00Z'},
                      {'family': 'deepseek', 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
                       'expected_recovery': '未知', 'reason': private},
                      {'family': 'xiaomi', 'state': '暂不可用', 'since': private,
                       'expected_recovery': '未知'},
                      {'family': private, 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
                       'expected_recovery': '未知'},
                      {'family': 'openai', 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
                       'expected_recovery': 'unknown'},
                  ]}
        with patch.object(publisher, 'review_token', return_value='token'), \
             patch.object(publisher._leg_session, 'run'), \
             patch.object(publisher, 'github', return_value={'id': 123}) as api:
            publisher.publish_dispatch_record('example/repo', 1, report)
            publisher.publish_dispatch_failure('example/repo', 1, 'a'*40, ['subkimi'], report)
        for call in api.call_args_list:
            body = call.args[2]['body']
            for value in ('fixture-user', 'fixture-host', '/srv/', 'token: invalid'):
                self.assertNotIn(value, body)
            public = json.loads(body.split('```json\n')[1].split('\n```')[0])
            self.assertEqual([item['family'] for item in public['unavailable']],
                             ['cursor', 'deepseek', 'moonshot'])
            for item in public['unavailable']:
                self.assertEqual(set(item), {'family', 'state', 'since', 'expected_recovery'})
                self.assertEqual(item['state'], '暂不可用')
            dirty = next(x for x in public['unavailable'] if x['family'] == 'deepseek')
            self.assertNotIn('reason', dirty)

    def test_public_record_defaults_to_an_empty_availability_list(self):
        self.assertEqual(publisher.public_dispatch_report({'head': 'a'*40})['unavailable'], [])
        dirty = {'family': '/srv/fixture-user', 'state': '暂不可用',
                 'since': '2026-11-30T00:00:00Z', 'expected_recovery': '未知'}
        self.assertEqual(publisher.public_dispatch_report({'unavailable': [dirty]})['unavailable'], [])

    def test_skipped_unavailable_gets_the_same_public_projection_as_unavailable(self):
        private = '/srv/fixture-user/review-failures/demo on fixture-host token: invalid'
        entries = [
            {'family': 'moonshot', 'state': '暂不可用', 'since': '2026-11-26T00:00:00Z',
             'expected_recovery': '未知'},
            {'family': 'cursor', 'state': '暂不可用', 'since': '2026-11-24T00:00:00Z',
             'expected_recovery': '2026-12-01T00:00:00Z'},
            {'family': 'deepseek', 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
             'expected_recovery': '未知', 'reason': private},
            {'family': 'xiaomi', 'state': '暂不可用', 'since': private,
             'expected_recovery': '未知'},
            {'family': private, 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
             'expected_recovery': '未知'},
            {'family': 'openai', 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
             'expected_recovery': 'unknown'},
        ]
        report = {'head': 'a'*40, 'unavailable': list(entries), 'skipped_unavailable': list(entries)}
        with patch.object(publisher, 'review_token', return_value='token'), \
             patch.object(publisher._leg_session, 'run'), \
             patch.object(publisher, 'github', return_value={'id': 123}) as api:
            publisher.publish_dispatch_record('example/repo', 1, report)
        body = api.call_args.args[2]['body']
        for value in ('fixture-user', 'fixture-host', '/srv/', 'token: invalid'):
            self.assertNotIn(value, body)
        public = json.loads(body.split('```json\n')[1].split('\n```')[0])
        for key in ('unavailable', 'skipped_unavailable'):
            self.assertEqual([item['family'] for item in public[key]],
                             ['cursor', 'deepseek', 'moonshot'])
            for item in public[key]:
                self.assertEqual(set(item), {'family', 'state', 'since', 'expected_recovery'})
                self.assertEqual(item['state'], '暂不可用')

    def test_public_record_defaults_skipped_unavailable_to_an_empty_list(self):
        self.assertEqual(publisher.public_dispatch_report({'head': 'a'*40})['skipped_unavailable'], [])
        dirty = {'family': '/srv/fixture-user', 'state': '暂不可用',
                 'since': '2026-11-30T00:00:00Z', 'expected_recovery': '未知'}
        self.assertEqual(publisher.public_dispatch_report(
            {'skipped_unavailable': [dirty]})['skipped_unavailable'], [])

    def test_auto_dispatch_attaches_availability_to_the_dispatch_state(self):
        entry = {'family': 'moonshot', 'state': '暂不可用', 'since': '2026-11-26T00:00:00Z',
                 'expected_recovery': '未知'}
        seen = {}

        def driver(read_state, identify, run, builder_family, record=None, **kwargs):
            seen['state'] = read_state('xiaomi')
            return {'head': 'a'*40, 'attempts': [], 'finalized': True, 'target_met': True,
                    'reviewed_families': [], 'minimum_met': True}

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(publisher, 'data_path', return_value=Path(directory)), \
                patch.object(publisher, 'read_dispatch_state',
                             return_value={'head': 'a'*40, 'missing_target': 1}), \
                patch.object(publisher._leg_session, 'network_read', side_effect=lambda fn: fn()), \
                patch.object(publisher._family_availability, 'default_directory',
                             return_value=Path(directory)), \
                patch.object(publisher._family_availability, 'active', return_value=[entry]), \
                patch.object(publisher, 'dispatch', side_effect=driver):
            self.assertEqual(publisher.auto_dispatch('fixture/project', 12, 'xiaomi'), 0)
        self.assertEqual(seen['state']['unavailable'], [entry])

    def test_unreadable_availability_ledger_stops_the_round_with_a_fixed_reason(self):
        from _review_dispatch import DispatchStopped, StopReason
        seen = {}

        def driver(read_state, identify, run, builder_family, record=None, **kwargs):
            with self.assertRaises(DispatchStopped) as caught:
                read_state('xiaomi')
            seen['reason'] = caught.exception.reason
            return {'head': 'a'*40, 'attempts': [], 'finalized': True, 'target_met': True,
                    'reviewed_families': [], 'minimum_met': True}

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(publisher, 'data_path', return_value=Path(directory)), \
                patch.object(publisher, 'read_dispatch_state',
                             return_value={'head': 'a'*40, 'missing_target': 1}), \
                patch.object(publisher._leg_session, 'network_read', side_effect=lambda fn: fn()), \
                patch.object(publisher._family_availability, 'default_directory',
                             return_value=Path(directory)), \
                patch.object(publisher._family_availability, 'active',
                             side_effect=ValueError('corrupt ledger detail')), \
                patch.object(publisher, 'dispatch', side_effect=driver):
            publisher.auto_dispatch('fixture/project', 12, 'xiaomi')
        self.assertEqual(seen['reason'], StopReason.LEDGER_UNAVAILABLE.value)
        self.assertEqual(StopReason.LEDGER_UNAVAILABLE.value, 'ledger_unavailable')
        self.assertNotIn('corrupt', StopReason.LEDGER_UNAVAILABLE.description)

    def test_leg_outcome_updates_the_family_availability_ledger(self):
        result = {'family': 'moonshot', 'failure_kind': 'quota'}
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'leg.stderr').write_text('429; resets in 4 days', encoding='utf-8')
            with patch.object(publisher._family_availability, 'default_directory',
                              return_value=Path(directory)), \
                 patch.object(publisher._family_availability, 'learn') as learn:
                publisher.note_availability(result, Path(directory))
            self.assertEqual(learn.call_args.args[0], Path(directory))
            self.assertEqual(learn.call_args.args[1], result)
            self.assertEqual(learn.call_args.kwargs['diagnostic'], '429; resets in 4 days')
        # 登记失败不挡发布，也不把报错原文带出去。
        with patch.object(publisher._family_availability, 'learn',
                          side_effect=ValueError('corrupt ledger detail')):
            publisher.note_availability(result, Path('/nonexistent-dir-for-tests'))

    def test_dispatch_producers_use_the_shared_stop_definition(self):
        from _review_dispatch import dispatch, DispatchStopped, StopReason
        from test_review_dispatch import view
        for field, expected in (('head', StopReason.HEAD_CHANGED),
                                ('policy_sha', StopReason.POLICY_CHANGED),
                                (None, StopReason.STATE_UNAVAILABLE)):
            with self.subTest(field=field):
                state = view(order=['subkimi'])
                reads = 0
                def read(_):
                    nonlocal reads
                    reads += 1
                    if reads > 1:
                        if field is None:
                            raise OSError('local diagnostic')
                        state[field] += 'x'
                    return state.copy()
                with self.assertRaises(DispatchStopped) as caught:
                    dispatch(read, lambda _: ('moonshot', None), lambda *a: {}, 'openai')
                public = publisher.public_dispatch_report({'stopped': caught.exception.reason})
                self.assertEqual(public['stopped'], expected.value)
                self.assertEqual(public['stop_reason'], expected.description)

    def test_privacy_failure_prevents_publication(self):
        with patch.object(publisher._leg_session, 'run', side_effect=publisher.ReviewError('privacy blocked')), \
             patch.object(publisher, 'github', return_value={'id': 123}) as api:
            with self.assertRaisesRegex(publisher.ReviewError, 'privacy blocked'):
                publisher.publish_dispatch_record('example/repo', 1, {'draw': []})
            api.assert_not_called()

    def test_notice_is_comment_and_gate_unchanged(self):
        with patch.object(publisher, 'review_token', return_value='token'), patch.object(publisher._leg_session, 'run'), patch.object(publisher, 'github', return_value={'id': 123}) as api:
            publisher.publish_dispatch_failure('example/repo', 1, 'a'*40, ['subkimi'])
        endpoint, payload = api.call_args.args[1:]
        self.assertEqual(endpoint, 'repos/example/repo/issues/1/comments')
        script = '''import {decide} from './gate/decide.mjs';
import fs from 'node:fs';
const notice=JSON.parse(fs.readFileSync(0,'utf8'));
const policy=JSON.parse(fs.readFileSync('tests/fixtures/gate-logic-policy.json'));
const head='a'.repeat(40);
const block={verdict:'PASS',head_sha:head,model:'test',family:'openai',completeness:'complete'};
const f={pr:{number:1,state:'open',head_sha:head},files:['web/src/a.ts'],ci:{state:'success',detail:'test'},pushes:{covers_head:true,actors:['SunJ1ayuBoT']},reviews:[{id:1,login:'aiwork-review[bot]',type:'Bot',state:'COMMENTED',commit_id:head,submitted_at:'2026-11-20T00:00:00Z',body:'```json\\n'+JSON.stringify(block)+'\\n```'}]};
const before=decide(f,policy); f.comments=[notice];
if(JSON.stringify(before)!==JSON.stringify(decide(f,policy)))process.exit(1);
if(before.blocks.length)process.exit(2);
'''
        subprocess.run(['node','--input-type=module','-e',script],input=json.dumps(payload),text=True,cwd=ROOT,check=True)


class CommentNetworkTests(unittest.TestCase):
    def setUp(self):
        from contextlib import ExitStack
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.posts, self.comments = [], []
        self.failure = None
        self.login = 'project-review[bot]'
        self.accepted = False
        self.pending = {}
        self.reads = 0
        self.visible_after = 0
        for target, name, kwargs in (
            (publisher, 'review_token', {'return_value': 'fixture-token'}),
            (publisher, 'project_reviewer_bot', {'return_value': 'project-review[bot]'}),
            (publisher._leg_session, 'run', {}),
            (publisher, 'github', {'side_effect': self.api}),
        ):
            self.stack.enter_context(patch.object(target, name, **kwargs))
        self.stack.enter_context(patch('time.sleep'))

    def api(self, _token, endpoint, payload=None, **kwargs):
        if payload is None:
            self.reads += 1
            if self.reads <= self.visible_after:
                return '[]'
            if '/comments?' in endpoint:
                return json.dumps(self.comments)
            return next((c for c in self.comments if str(c['id']) == endpoint.rsplit('/', 1)[1]), {})
        self.posts.append((endpoint, payload, kwargs))
        identifier = (int(endpoint.rsplit('/', 1)[1]) if kwargs.get('method') == 'PATCH'
                      else 123 + len(self.comments))
        item = {'id': identifier, 'body': payload['body'],
                'user': {'login': self.login, 'type': 'Bot'}}
        if self.accepted or self.failure is None:
            self.comments[:] = [c for c in self.comments if c['id'] != identifier] + [item]
        if self.failure:
            failure, self.failure = self.failure, None
            raise failure
        return item

    def publish(self, body='report', comment_id=None):
        return publisher.publish_dispatch_comment('fixture/project', 12, body,
                                                   comment_id, publication=self.pending)

    def test_proven_unsent_comment_is_retried(self):
        self.failure = publisher.UnsentWriteError('TLS handshake timeout')
        self.assertEqual(self.publish(), 123)
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.posts[0][1], self.posts[1][1])

    def test_accepted_comment_recovers_delayed_id_without_duplicate(self):
        self.failure, self.accepted, self.visible_after = OSError('response EOF'), True, 2
        self.assertEqual(self.publish(), 123)
        self.assertEqual(len(self.posts), 1)
        self.assertGreater(self.reads, 2)

    def test_later_report_recovers_pending_creation_before_patch(self):
        self.failure, self.accepted = OSError('response EOF'), True
        self.visible_after = publisher._leg_session.RETRY_ATTEMPTS * 3
        with self.assertRaises(OSError):
            self.publish()
        with self.assertRaises(publisher.ReviewError):
            self.publish('new report')
        self.assertEqual(len(self.posts), 1)
        self.visible_after = 0
        self.assertEqual(self.publish('new report'), 123)
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.posts[-1][2], {'method': 'PATCH'})
        self.assertEqual(self.pending, {'id': 123})

    def test_ambiguous_patch_checks_same_comment_instead_of_reposting(self):
        self.publish()
        self.failure, self.accepted = publisher.ReviewError('read timeout'), True
        self.assertEqual(self.publish('new report', 123), 123)
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.posts[-1][2], {'method': 'PATCH'})

    def test_other_bot_cannot_confirm_comment_receipt(self):
        self.failure, self.accepted = OSError('response EOF'), True
        self.login = 'other-review[bot]'
        with self.assertRaises(OSError):
            self.publish()
        self.assertEqual(len(self.posts), 1)


    def recovered_update_failure(self, failure):
        self.failure, self.accepted = OSError('response EOF'), True
        self.visible_after = publisher._leg_session.RETRY_ATTEMPTS
        with self.assertRaises(OSError):
            self.publish('initial report')
        original = self.api
        def fail_patch(token, endpoint, payload=None, **kwargs):
            if payload is not None and kwargs.get('method') == 'PATCH':
                self.posts.append((endpoint, payload, kwargs))
                raise failure
            return original(token, endpoint, payload, **kwargs)
        with patch.object(publisher, 'github', side_effect=fail_patch):
            with self.assertRaises(type(failure)):
                self.publish('second report')
        self.assertEqual(self.publish('third report'), 123)
        self.assertEqual(sum(not kwargs for _, _, kwargs in self.posts), 1)
        self.assertEqual(self.posts[-1][0], 'repos/fixture/project/issues/comments/123')
        self.assertEqual(len(self.comments), 1)
        self.assertTrue(self.comments[0]['body'].startswith('third report'))

    def test_recovered_id_survives_all_unsent_update_attempts(self):
        self.recovered_update_failure(publisher.UnsentWriteError('TLS handshake timeout'))

    def test_recovered_id_survives_unconfirmed_update(self):
        self.recovered_update_failure(publisher.ReviewError('response EOF'))

    def test_recovered_id_survives_privacy_refusal(self):
        self.failure, self.accepted = OSError('response EOF'), True
        self.visible_after = publisher._leg_session.RETRY_ATTEMPTS
        with self.assertRaises(OSError):
            self.publish()
        with patch.object(publisher._leg_session, 'run', side_effect=publisher.ReviewError('privacy refused')):
            with self.assertRaisesRegex(publisher.ReviewError, 'privacy refused'):
                self.publish('second report')
        self.assertEqual(self.publish('third report'), 123)
        self.assertEqual([k.get('method', 'POST') for _, _, k in self.posts], ['POST', 'PATCH'])

    def test_auto_notification_never_uses_unconfirmed_record_identity(self):
        import io, tempfile
        from contextlib import redirect_stderr
        with tempfile.TemporaryDirectory() as directory:
            self.failure, self.accepted = OSError('response EOF'), True
            self.visible_after = publisher._leg_session.RETRY_ATTEMPTS * 2
            report = {'head': 'a' * 40, 'attempts': []}
            def driver(*_args, **kwargs):
                kwargs['record'](report)
                raise publisher.ReviewError('state unavailable')
            with patch.object(publisher, 'data_path', return_value=Path(directory)), \
                    patch.object(publisher, 'dispatch', side_effect=driver), \
                    redirect_stderr(io.StringIO()):
                with self.assertRaisesRegex(publisher.ReviewError, 'state unavailable'):
                    publisher.auto_dispatch('fixture/project', 12, 'openai')
            self.assertEqual(len(self.comments), 2)
            self.assertTrue(self.comments[0]['body'].startswith('评审派发记录'))
            self.assertTrue(self.comments[1]['body'].startswith('评审派发状态通知'))
            self.assertEqual([k.get('method', 'POST') for _, _, k in self.posts], ['POST', 'POST'])
            self.assertFalse(list(Path(directory).rglob('pending-comment.json')))


    def test_rejected_creation_can_be_attempted_by_a_later_report(self):
        for status in (403, 422, 429):
            with self.subTest(status=status):
                self.posts.clear()
                self.comments.clear()
                self.pending.clear()
                self.failure = publisher.RejectedWriteError(f'GitHub rejected write with HTTP {status}')
                with self.assertRaises(publisher.RejectedWriteError):
                    self.publish()
                self.assertEqual(len(self.posts), 1)
                self.assertEqual(self.publish('later report'), 123)
                self.assertEqual([k.get('method', 'POST') for _, _, k in self.posts], ['POST', 'POST'])

if __name__ == '__main__':
    unittest.main()
