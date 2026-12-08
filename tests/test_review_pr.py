#!/usr/bin/env python3
"""Safety checks for the GitHub PR review publisher."""

import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _no_egress  # noqa: E402,F401

import errno
import base64
from concurrent.futures import ThreadPoolExecutor
import importlib.machinery
import importlib.util
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import shutil
import tempfile
import threading
import unittest
import uuid
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
from _test_settings import write_settings, write_platform_probe
from _test_retention import extreme_mtime


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
from _paths import inside

SCRIPT = ROOT / "bin/review-pr"
FAKE_TOKEN = '-'.join(('fake', 'token'))


def load_script(name="review-pr"):
    loader = importlib.machinery.SourceFileLoader(name.replace('-', '_'), str(ROOT / 'bin' / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


CI_POLICY = {
    'ci': {'workflow_path': '.github/workflows/ci.yml', 'event': 'pull_request'},
    'check_name': 'aiwork-gate', 'gate_app_id': 5121026,
    'reviewer_bot': 'aiwork-review[bot]',
}


def policy_response(policy):
    return {'type': 'file', 'encoding': 'base64',
            'content': base64.encodebytes(json.dumps(policy).encode()).decode()}


def emitted_artifacts(command, result, report):
    """A mocked emitter must supply the same files consumed by retention."""
    from _review_findings import save_findings
    result_path = Path(command[command.index('--result') + 1])
    report_path = Path(command[command.index('--report') + 1])
    result_path.write_text(json.dumps(result))
    report_path.write_text(report)
    save_findings(result_path, report_path)


def published_review(body, *, head='a' * 40, state='COMMENTED',
                     login=CI_POLICY['reviewer_bot'], user_type='Bot'):
    return {'commit_id': head, 'state': state, 'body': body,
            'user': {'login': login, 'type': user_type},
            'html_url': 'https://github.com/SunJ1ayu/aiwork/pull/12#pullrequestreview-101'}


def snapshot_git(commands):
    """Canned git answers for session.snapshot(); every command lands in `commands`."""
    def fake_git(command, **kwargs):
        commands.append(command)
        if command[-2:] == ["rev-parse", "HEAD"]:
            return "a" * 40
        if "merge-base" in command:
            return "c" * 40
        if "--binary" in command:
            return ("diff --git a/src/a.py b/src/a.py\n"
                    "--- a/src/a.py\n+++ b/src/a.py\n"
                    "@@ -0,0 +1 @@\n+added\n")
        if kwargs.get("binary"):
            if "--numstat" in command:
                return b"1\t0\tsrc/a.py\0"
            if "--name-status" in command:
                return b"M\0src/a.py\0"
            return b""
        return ""
    return fake_git


class DispatchEntryTests(unittest.TestCase):
    def setUp(self):
        sleeper = patch("time.sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def test_auto_dispatch_rejects_changed_head_before_dispatch(self):
        module = load_script()
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(module, 'data_path', return_value=Path(folder)), \
                patch.object(module, 'read_dispatch_state', return_value={'head': 'b' * 40}), \
                patch('sys.argv', ['review-pr', '12']):
            with self.assertRaisesRegex(ValueError, "head_changed"):
                module.auto_dispatch('fixture/project', 12, expected_head='a' * 40)

    def test_request_and_builder_family_flags_are_gone(self):
        # 执行方交接（--request）和自报家族（--builder-family）删掉：命令行不再
        # 接受这两个参数，接受它们的旧路径（交回评审请求、按自报家族排除）也删掉。
        module = load_script()
        for args in (['review-pr', '12', '--repo', 'fixture/project', '--request',
                      '--builder-family', 'openai'],
                     ['review-pr', '12', '--repo', 'fixture/project', '--auto',
                      '--builder-family', 'openai']):
            with self.subTest(args=args):
                with patch('sys.argv', args), patch.dict(os.environ), \
                        patch.object(module, 'auto_dispatch', return_value=0) as auto, \
                        patch.object(module, 'check_app_role', return_value='review'), \
                        patch.object(module, '_leg_session'), \
                        patch.object(module, 'data_dir'), \
                        patch.object(module, 'check_programs'), \
                        patch.object(module, 'require_latest_aiwork_main'), \
                        patch.object(module, 'aiwork_main_commit', return_value='a' * 40):
                    os.environ.pop('AIWORK_BUILDER_FAMILY', None)
                    try:
                        code = module.main()
                    except SystemExit as stopped:
                        code = stopped.code
                self.assertNotEqual(code, 0, '这两个参数不再被接受')
                auto.assert_not_called()


class PublicationNetworkTests(unittest.TestCase):
    def setUp(self):
        self.review = load_script()
        self.raw_github = self.review.github
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.head = 'a' * 40
        self.receipts, self.posts, self.heads = [], [], []
        self.failure = None
        self.accepted = False
        self.visible_after = 0
        self.reads = 0
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for target, name, kwargs in (
            (self.review, 'data_path', {'return_value': self.directory / 'locks'}),
            (self.review, 'review_token', {'return_value': FAKE_TOKEN}),
            (self.review, 'pr_state', {'side_effect': self.state}),
            (self.review, 'github', {'side_effect': self.api}),
            (self.review.subprocess, 'run', {'return_value': subprocess.CompletedProcess([], 0, '', '')}),
        ):
            self.stack.enter_context(patch.object(target, name, **kwargs))
        self.sleep = self.stack.enter_context(patch('time.sleep'))
        self.save(self.directory)

    def save(self, directory):
        self.review.save_publication(directory, body='Finding\nConclusion: PASS\n',
            repository='fixture/project', number=12, leg='subcursor', head=self.head)

    def state(self, *_args, **_kwargs):
        self.heads.append(self.head)
        return {'state': 'open', 'head': {'sha': self.head}}

    def api(self, _token, endpoint, payload=None, **_kwargs):
        if '/contents/' in endpoint:
            return policy_response(CI_POLICY)
        if payload is None:
            self.reads += 1
            return json.dumps(self.receipts if self.reads > self.visible_after else [])
        self.posts.append(payload)
        if self.accepted or self.failure is None:
            self.receipts.append(published_review(payload['body'], head=payload['commit_id']))
        if self.failure:
            failure, self.failure = self.failure, None
            raise failure
        return {'html_url': published_review('')['html_url']}

    def publish(self, directory=None, **kwargs):
        return self.review.publish_saved(directory or self.directory,
            repository='fixture/project', number=12, leg='subcursor', **kwargs)

    def test_token_failure_retries_before_any_post(self):
        with patch.object(self.review, 'review_token', side_effect=[OSError('token EOF'), FAKE_TOKEN]) as token:
            self.assertIn('pullrequestreview', self.publish())
        self.assertEqual(token.call_count, 2)
        self.assertEqual(len(self.posts), 1)

    def test_proven_unsent_retries_and_rechecks_head(self):
        self.failure = self.review.UnsentWriteError('TLS handshake timeout')
        self.assertIn('pullrequestreview', self.publish())
        self.assertEqual(len(self.posts), 2)
        self.assertGreaterEqual(len(self.heads), 2)

    def test_ambiguous_post_finds_delayed_receipt_without_second_post(self):
        self.failure = self.review.ReviewError('POST EOF')
        self.accepted, self.visible_after = True, 2
        self.assertEqual(self.publish(), published_review('')['html_url'])
        self.assertEqual(len(self.posts), 1)
        self.assertGreater(self.reads, 2)

    def test_ambiguous_post_is_preserved_and_saved_retry_never_blindly_posts(self):
        self.failure = self.review.ReviewError('POST EOF')
        for recover in (False, True):
            with self.assertRaises(self.review.ReviewError):
                self.publish(recover_published=recover)
        self.assertEqual(len(self.posts), 1)
        self.assertTrue((self.directory / 'review-body.md').is_file())
        self.assertTrue((self.directory / 'publication.json').is_file())
        self.assertLessEqual(self.reads, self.review._leg_session.RETRY_ATTEMPTS * 2)
        self.receipts.append(published_review(self.posts[0]['body']))
        self.assertIn('pullrequestreview', self.publish(recover_published=True))
        self.assertEqual(len(self.posts), 1)

    def test_unsent_retry_is_bounded(self):
        def unsent(*args, **kwargs):
            self.posts.append(args)
            raise self.review.UnsentWriteError('TLS handshake timeout')
        with patch.object(self.review, 'github', side_effect=unsent):
            with self.assertRaises(self.review.ReviewError):
                self.publish()
        self.assertEqual(len(self.posts), self.review._leg_session.RETRY_ATTEMPTS)

    def test_head_change_stops_a_proven_unsent_retry(self):
        self.failure = self.review.UnsentWriteError('TLS handshake timeout')
        self.sleep.side_effect = lambda *_: setattr(self, 'head', 'b' * 40)
        with self.assertRaisesRegex(self.review.ReviewError, 'head changed'):
            self.publish()
        self.assertEqual(len(self.posts), 1)

    def test_identical_new_model_text_cannot_recover_old_publication(self):
        self.publish()
        original = self.posts[0]['body']
        other = self.directory / 'new-run'
        other.mkdir()
        self.save(other)
        self.failure = self.review.ReviewError('POST EOF')
        with self.assertRaises(self.review.ReviewError):
            self.publish(other)
        self.assertNotEqual(self.posts[-1]['body'], original)
        self.assertEqual(len(self.posts), 2)

    def test_only_connect_phase_failures_are_proven_unsent(self):
        from unittest.mock import MagicMock
        import ssl
        endpoint = 'repos/fixture/project/pulls/12/reviews'
        for phase, failure in (
            ('connect', ssl.SSLError('handshake failed')),
            ('connect', TimeoutError('handshake timed out')),
            ('connect', ConnectionRefusedError('connection refused')),
            ('request', OSError('EOF')),
            ('getresponse', TimeoutError('read timeout')),
        ):
            with self.subTest(phase=phase):
                connection = MagicMock()
                getattr(connection, phase).side_effect = failure
                with patch.object(self.review.http.client, 'HTTPSConnection', return_value=connection):
                    with self.assertRaises(self.review.ReviewError) as caught:
                        self.raw_github(FAKE_TOKEN, endpoint, {'body': 'test'})
                self.assertEqual(isinstance(caught.exception, self.review.UnsentWriteError), phase == 'connect')
                self.assertEqual(connection.request.call_count, 0 if phase == 'connect' else 1)
                connection.close.assert_called_once()

    def test_http_redirect_and_invalid_response_are_uncertain_and_never_replayed(self):
        from unittest.mock import MagicMock
        for status, body in ((307, b'redirect'), (502, b'bad gateway'), (201, b'invalid JSON')):
            with self.subTest(status=status):
                connection = MagicMock()
                connection.getresponse.return_value.status = status
                connection.getresponse.return_value.read.return_value = body
                with patch.object(self.review.http.client, 'HTTPSConnection', return_value=connection):
                    with self.assertRaises(self.review.ReviewError) as caught:
                        self.raw_github(FAKE_TOKEN, 'repos/fixture/project/pulls/12/reviews', {'body': 'test'})
                self.assertNotIsInstance(caught.exception, self.review.UnsentWriteError)
                connection.request.assert_called_once()
                self.assertEqual(connection.request.call_args.kwargs['headers']['Authorization'], 'Bearer ' + FAKE_TOKEN)
                connection.close.assert_called_once()

    def transport_api(self, token, endpoint, payload=None, **kwargs):
        if payload is None:
            return self.api(token, endpoint, payload, **kwargs)
        self.posts.append(payload)
        return self.raw_github(token, endpoint, payload, **kwargs)

    def test_complete_rejection_allows_saved_publication_to_be_sent_later(self):
        from unittest.mock import MagicMock
        for status in (403, 422, 429):
            with self.subTest(status=status):
                directory = self.directory / str(status)
                directory.mkdir()
                self.save(directory)
                self.posts.clear()
                rejected, success = MagicMock(), MagicMock()
                rejected.getresponse.return_value.status = status
                rejected.getresponse.return_value.read.return_value = b'{"message":"rejected"}'
                success.getresponse.return_value.status = 201
                success.getresponse.return_value.read.return_value = json.dumps(
                    {'html_url': published_review('')['html_url']}).encode()
                with patch.object(self.review, 'github', side_effect=self.transport_api), \
                        patch.object(self.review.http.client, 'HTTPSConnection', side_effect=[rejected, success]):
                    with self.assertRaises(self.review.ReviewError):
                        self.publish(directory)
                    self.assertEqual(len(self.posts), 1)
                    self.assertIn('pullrequestreview', self.publish(directory, recover_published=True))
                self.assertEqual(len(self.posts), 2)
                self.assertEqual(self.posts[0], self.posts[1])

    def test_server_error_and_incomplete_rejection_remain_query_only(self):
        from unittest.mock import MagicMock
        for label, status in (('server', 502), ('truncated', 403)):
            with self.subTest(label=label):
                directory = self.directory / label
                directory.mkdir()
                self.save(directory)
                self.posts.clear()
                connection = MagicMock()
                connection.getresponse.return_value.status = status
                if label == 'truncated':
                    connection.getresponse.return_value.read.side_effect = self.review.http.client.IncompleteRead(b'partial', 20)
                else:
                    connection.getresponse.return_value.read.return_value = b'{"message":"server error"}'
                with patch.object(self.review, 'github', side_effect=self.transport_api), \
                        patch.object(self.review.http.client, 'HTTPSConnection', return_value=connection):
                    for recover in (False, True):
                        with self.assertRaises(self.review.ReviewError):
                            self.publish(directory, recover_published=recover)
                self.assertEqual(len(self.posts), 1)
                self.assertTrue((directory / 'publication-attempted').exists())

    def test_head_change_during_receipt_poll_reports_the_head_change(self):
        def moved(_token, _endpoint, payload=None, **_kwargs):
            self.posts.append(payload)
            self.head = 'b' * 40
            raise self.review.ReviewError('original response EOF')
        with patch.object(self.review, 'github', side_effect=moved):
            with self.assertRaisesRegex(self.review.ReviewError, 'head changed'):
                self.publish()
        self.assertEqual(len(self.posts), 1)



class CiFixture:
    """GitHub API-shaped responses; job log lines use real Actions timestamp format."""
    def __init__(self, *, head_linux=None, main_linux=None, api_error=False, head="a" * 40, number=12):
        self.specs = {
            11: head_linux or {'state': 'failure', 'red': ['existing-suite']},
            21: main_linux or {'state': 'failure', 'red': ['existing-suite']},
        }
        self.head, self.number = head, number
        self.policy = json.loads(json.dumps(CI_POLICY))
        self.check_title = '不放行:其他条件未满足'
        self.g1 = '✅ G1 CI(ci.yml)在当前 head 上通过'
        self.check_status = 'completed'
        self.check_app = CI_POLICY['gate_app_id']
        self.check_prs = [number]
        self.api_error = api_error
        self.reads = []

    def api(self, endpoint, **kwargs):
        self.reads.append((endpoint, kwargs))
        if self.api_error:
            raise HTTPError('https://api.github.com/' + endpoint, 403, 'Forbidden', {}, None)
        if '/check-runs?' in endpoint:
            return {'total_count': 1, 'check_runs': [{
                'id': 123, 'name': 'aiwork-gate', 'head_sha': self.head,
                'app': {'id': self.check_app}, 'status': self.check_status, 'conclusion': 'failure',
                'pull_requests': [{'number': n} for n in self.check_prs],
                'output': {'title': self.check_title, 'summary': self.g1},
            }]}
        if '/actions/runs?' in endpoint:
            query = parse_qs(urlsplit(endpoint).query)
            sha = query['head_sha'][0]
            is_head = sha == self.head
            runs = []
            for rid in ((11,) if is_head else (21,)):
                spec = self.specs[rid]
                if spec['state'] == 'missing':
                    continue
                runs.append({'id': rid, 'run_attempt': 1, 'head_sha': sha,
                             'head_branch': 'f' if is_head else 'main',
                             'event': query['event'][0],
                             'path': self.policy['ci']['workflow_path'],
                             'run_started_at': '2026-10-17T04:28:39Z',
                             'status': 'in_progress' if spec['state'] == 'running' else 'completed',
                             'conclusion': None if spec['state'] == 'running' else spec['state'],
                             'pull_requests': [{'number': self.number}] if is_head else []})
            return {'total_count': len(runs), 'workflow_runs': runs}
        import re
        match = re.search(r'/actions/runs/(\d+)/(?:attempts/\d+/)?jobs', endpoint)
        if match:
            rid = int(match[1]); spec = self.specs[rid]
            steps = []
            steps.append({'name': 'Run the offline suite inside a real network namespace',
                          'status': 'in_progress' if spec['state'] == 'running' else 'completed',
                          'conclusion': None if spec['state'] == 'running' else spec['state']})
            return {'total_count': 1, 'jobs': [{'id': rid + 100, 'steps': steps}]}
        match = re.search(r'/actions/jobs/(\d+)/logs', endpoint)
        if match:
            spec = self.specs[int(match[1]) - 100]
            if spec.get('log_error'):
                raise HTTPError('https://api.github.com/' + endpoint, 403, 'Forbidden', {}, None)
            if 'log' in spec:
                return spec['log']
            stamp = '2026-10-17T04:33:38.6466470Z '
            lines = ['UNTRUSTED_LOG_BODY_DO_NOT_COPY',
                     ('❌ 工具链防锈失败(外部漂移/环境升级?先跑本地判据复现):' if spec['red'] else '✅ 工具链防锈通过 | suite: OK')]
            lines.extend('--- ' + name + ' (rc=1) ---' for name in spec['red'])
            return '\n'.join(stamp + line for line in lines)
        raise AssertionError('unexpected CI endpoint: ' + endpoint)


class ReviewPrTests(unittest.TestCase):
    def setUp(self):
        self.review = load_script()
        self.session = sys.modules["_leg_session"]
        sleeper = patch("time.sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def choose(self, name):
        return self.session.choose_leg(name, self.review.BIN)

    def test_main_and_committed_rules_need_no_public_api_or_credentials(self):
        with tempfile.TemporaryDirectory() as temporary:
            tool = Path(temporary) / 'tool'
            tool.mkdir()
            (tool / 'bin').mkdir()
            def git(*args):
                return subprocess.check_output(
                    ['git', '-C', str(tool), '-c', 'user.name=Test',
                     '-c', 'user.email=test@example.invalid', *args], text=True).strip()
            git('init', '-q', '-b', 'main')
            rules = '# committed rules\n'
            (tool / 'REVIEW-RULES.md').write_text(rules)
            git('add', 'REVIEW-RULES.md')
            git('commit', '-qm', 'rules')
            head = git('rev-parse', 'HEAD')
            real_run = self.session.run
            reads = []
            def run(command, **kwargs):
                self.assertFalse(command[0].endswith('gh-app-token'))
                if 'ls-remote' in command:
                    reads.append(command)
                    self.assertIn('https://github.com/SunJ1ayu/aiwork.git', command)
                    return real_run(['git', 'ls-remote', str(tool), 'refs/heads/main'])
                return real_run(command, **kwargs)
            with patch.object(self.review, 'BIN', tool / 'bin'), \
                    patch.object(self.session, 'run', side_effect=run), \
                    patch('urllib.request.urlopen', side_effect=AssertionError('anonymous API used')):
                source = self.review.aiwork_main_commit()
                self.assertEqual(source, head)
                self.review.require_latest_aiwork_main(source)
                (tool / 'REVIEW-RULES.md').write_text('uncommitted decoy\n')
                self.assertEqual(self.review.aiwork_main_rules(source), (head, rules))
            self.assertEqual(len(reads), 1)

    def test_main_read_failure_keeps_reason_and_redacts_credentials(self):
        for reason in ('Could not resolve host: github.com',
                       'SSL certificate problem: certificate verify failed',
                       'Failed to connect to github.com'):
            with self.subTest(reason=reason):
                secret = 'ghs' + '_' + 'a' * 36
                failure = subprocess.CompletedProcess(
                    ['git'], 128, '', f'fatal: {reason}\nGH_TOKEN={secret}')
                with patch.object(self.review.subprocess, 'run', return_value=failure):
                    with self.assertRaises(self.review.ReviewError) as caught:
                        self.review.aiwork_main_commit()
                message = str(caught.exception)
                self.assertIn('读不到 aiwork 的 main', message)
                self.assertIn(reason, message)
                self.assertIn('git failed (rc=128)', message)
                self.assertNotIn(secret, message)
                self.assertIn('[redacted]', message)

    def test_checks_precede_pruning_and_credentials_follow_it(self):
        for stage in ('checkout', 'pr_number', 'leg', 'credentials'):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as temporary:
                expired = Path(temporary) / 'logs/old.log'
                expired.parent.mkdir()
                expired.write_text('old')
                os.utime(expired, (1, 1))
                credentials = []

                def checkout(*args):
                    self.assertTrue(expired.exists())
                    if stage == 'checkout':
                        raise self.review.ReviewError('checkout rejected')

                def choose(*args):
                    self.assertTrue(expired.exists())
                    if stage == 'leg':
                        raise self.review.ReviewError('leg rejected')
                    return 'openai', None

                def credential_stop(command, **kwargs):
                    self.assertTrue(command[0].endswith('gh-app-token'))
                    self.assertFalse(expired.exists())
                    credentials.append(True)
                    raise self.review.ReviewError('credential boundary')

                with patch.dict(os.environ, AIWORK_DATA_DIR=temporary), \
                        patch('sys.argv', ['review-pr', '0' if stage == 'pr_number' else '49',
                                           '--repo', 'example/repository']), \
                        patch.object(self.review, 'aiwork_main_commit', return_value='a' * 40), \
                        patch.object(self.review, 'require_latest_aiwork_main', side_effect=checkout), \
                        patch.object(self.session, 'choose_leg', side_effect=choose), \
                        patch.object(self.session, 'run', side_effect=credential_stop), \
                        redirect_stderr(io.StringIO()):
                    self.assertEqual(self.review.main(), 1)
                self.assertEqual(expired.exists(), stage != 'credentials')
                self.assertEqual(bool(credentials), stage == 'credentials')

    def test_prune_failure_warns_but_review_reaches_credentials(self):
        with tempfile.TemporaryDirectory() as temporary:
            bad = Path(temporary) / 'logs/denied.log'
            bad.parent.mkdir()
            bad.write_text('old')
            os.utime(bad, (1, 1))
            reached = []

            def credential_stop(*args, **kwargs):
                reached.append(True)
                raise self.review.ReviewError('reached normal review flow')

            stderr = io.StringIO()
            def checkout(*args):
                self.assertEqual(stderr.getvalue(), '')

            with patch.dict(os.environ, AIWORK_DATA_DIR=temporary), \
                    patch('sys.argv', ['review-pr', '49', '--repo', 'example/repository']), \
                    patch.object(self.review, 'aiwork_main_commit', return_value='a' * 40), \
                    patch.object(self.review, 'require_latest_aiwork_main', side_effect=checkout), \
                    patch.object(self.session, 'choose_leg', return_value=('openai', None)), \
                    patch.object(self.session, 'run', side_effect=credential_stop), \
                    patch('os.unlink', side_effect=PermissionError(errno.EACCES, 'simulated denied')), \
                    redirect_stderr(stderr):
                self.assertEqual(self.review.main(), 1)
            self.assertEqual(reached, [True])
            self.assertTrue(bad.exists())
            self.assertIn(str(bad.resolve()), stderr.getvalue())
            self.assertIn('simulated denied', stderr.getvalue())

    def test_dry_run_does_not_delete_expired_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            files = [Path(temporary) / name for name in (
                'logs/old.log', 'tasks/old.md', 'review-failures/run/review.log')]
            for path in files:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('old')
                os.utime(path, (1, 1))

            reached = []

            def credential_stop(command, **kwargs):
                self.assertTrue(command[0].endswith('gh-app-token'))
                self.assertTrue(all(path.exists() for path in files))
                reached.append(True)
                raise self.review.ReviewError('credential boundary')

            with patch.dict(os.environ, AIWORK_DATA_DIR=temporary), \
                    patch('sys.argv', ['review-pr', '49', '--repo', 'example/repository', '--dry-run']), \
                    patch.object(self.review, 'aiwork_main_commit', return_value='a' * 40), \
                    patch.object(self.review, 'require_latest_aiwork_main'), \
                    patch.object(self.session, 'choose_leg', return_value=('openai', None)), \
                    patch.object(self.session, 'run', side_effect=credential_stop), \
                    redirect_stderr(io.StringIO()):
                self.assertEqual(self.review.main(), 1)
            self.assertEqual(reached, [True])
            self.assertTrue(all(path.exists() for path in files))

    def ci_task(self, fixture):
        rc, calls, _stdout, stderr = self.run_main_with_leg_result('gpt-5.6', ci=fixture)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(calls['leg_runs'], 1)
        self.assertEqual(len(calls['github_writes']), 1)
        task = calls['task']
        self.assertIn('## CI 结果', task)
        return task.split('## CI 结果', 1)[1].split('## 改动文件', 1)[0]

    def test_ci_collects_all_four_matrix_jobs_including_every_red_suite(self):
        for failed in (False, True):
            fixture = CiFixture(head_linux={'state': 'failure' if failed else 'success', 'red': []})
            original = fixture.api
            read_logs = []
            def api(endpoint, **kwargs):
                if '/actions/runs/11/attempts/1/jobs?' in endpoint:
                    return {'total_count': 4, 'jobs': [
                        {'id': 1000 + i, 'steps': [{
                            'name': 'Run the offline suite inside a real network namespace',
                            'status': 'completed', 'conclusion': 'failure' if failed else 'success'}]}
                        for i in range(1, 5)]}
                for i in range(1, 5):
                    if endpoint == f'repos/SunJ1ayu/aiwork/actions/jobs/{1000+i}/logs':
                        read_logs.append(i)
                        return ('2026-10-17T04:33:38.6466470Z ❌ 工具链防锈失败\n'
                                f'2026-10-17T04:33:38.6466470Z --- shard-suite-{i} (rc=1) ---\n'
                                if failed else '2026-10-17T04:33:38.6466470Z ✅ 工具链防锈通过 | suite: OK')
                return original(endpoint, **kwargs)
            fixture.api = api
            section = self.ci_task(fixture)
            self.assertEqual(read_logs, [1, 2, 3, 4])
            if failed:
                for i in range(1, 5):
                    self.assertIn(f'shard-suite-{i}', section)
            else:
                self.assertIn('当前 head 红套件：[]', section)

    def test_ci_other_pr_success_cannot_replace_this_pr_failure(self):
        fixture = CiFixture(head_linux={'state': 'failure', 'red': ['our-suite']})
        fixture.specs[11] = {'state': 'failure', 'red': ['our-linux-suite']}
        fixture.specs[31] = {'state': 'success', 'red': []}
        fixture.g1 = '❌ G1 CI 没通过:结论 failure(运行 11)'
        real_api = fixture.api
        def api(endpoint, **kwargs):
            value = real_api(endpoint, **kwargs)
            if '/actions/runs?' in endpoint and 'head_sha=' + fixture.head in endpoint:
                others = [dict(ours, id=ours['id'] + 20, conclusion='success', pull_requests=[{'number': 13}],
                               run_started_at='2026-10-18T00:00:00Z') for ours in value['workflow_runs']]
                value['workflow_runs'].extend(others)
                value['total_count'] += len(others)
            return value
        fixture.api = api
        section = self.ci_task(fixture)
        self.assertIn(fixture.g1, section)
        self.assertRegex(section, r'工作流运行状态[^\n]*失败')
        self.assertIn('our-linux-suite', section)
        self.assertFalse(any('/runs/31/' in endpoint or '/runs/32/' in endpoint for endpoint, _ in fixture.reads))

    def test_ci_retarget_after_ci_uses_gate_g1_instead_of_workflow_success(self):
        fixture = CiFixture()
        fixture.g1 = ('❌ G1 目标分支在这次 CI 之后改过(2026-10-17T05:00:00Z),'
                      'CI 测的是旧目标:推一个新提交,或关掉再重开 PR,让 CI 在新目标上重跑')
        section = self.ci_task(fixture)
        self.assertIn(fixture.g1, section)
        self.assertNotRegex(section, r'关卡要求通过[^\n]*当前 head 通过')

    def test_ci_main_advance_does_not_add_a_freshness_rule_beyond_gate(self):
        fixture = CiFixture()
        section = self.ci_task(fixture)
        # The main snapshot has a different SHA; the actual published G1 is still the authority.
        self.assertIn('当前 head ' + fixture.g1, section)
        self.assertNotIn('关卡结论没取到', section)

    def test_ci_uses_main_policy_workflow_path_and_event(self):
        fixture = CiFixture()
        fixture.policy['ci'] = {'workflow_path': '.github/workflows/project-tests.yml',
                                'event': 'pull_request_target'}
        section = self.ci_task(fixture)
        self.assertIn('project-tests.yml（Linux', section)
        head_reads = [endpoint for endpoint, _ in fixture.reads
                      if '/actions/runs?' in endpoint and 'head_sha=' + fixture.head in endpoint]
        self.assertTrue(head_reads)
        self.assertTrue(all('event=pull_request_target' in endpoint for endpoint in head_reads))

    def test_ci_missing_gate_does_not_become_workflow_success(self):
        fixture = CiFixture(head_linux={'state': 'success', 'red': []})
        real_api = fixture.api
        def api(endpoint, **kwargs):
            if '/check-runs?' in endpoint:
                raise HTTPError('https://api.github.com/' + endpoint, 403, 'Forbidden', {}, None)
            return real_api(endpoint, **kwargs)
        fixture.api = api
        section = self.ci_task(fixture)
        self.assertIn('关卡结论没取到（HTTP 403', section)
        self.assertNotIn(fixture.g1, section)
        self.assertIn('本 PR 关联的工作流运行状态（不代替 G1）：通过', section)

    def test_ci_gate_g1_requires_own_app_and_unambiguous_pr_attribution(self):
        for mode in ('other_app', 'ambiguous_pr', 'other_pr'):
            with self.subTest(mode=mode):
                fixture = CiFixture()
                if mode == 'other_app':
                    fixture.check_app = 999
                else:
                    fixture.check_prs = [12, 13]
                    if mode == 'other_pr':
                        fixture.check_title = 'PR #13:不放行'
                section = self.ci_task(fixture)
                self.assertNotIn(fixture.g1, section)
        fixture = CiFixture()
        fixture.check_prs = [12, 13]
        fixture.check_title = 'PR #12:不放行'
        self.assertIn(fixture.g1, self.ci_task(fixture))

    def test_ci_new_gate_in_progress_never_falls_back_to_old_success(self):
        fixture = CiFixture()
        fixture.check_status = 'in_progress'
        real_api = fixture.api
        def api(endpoint, **kwargs):
            value = real_api(endpoint, **kwargs)
            if '/check-runs?' in endpoint:
                value['check_runs'].append(dict(value['check_runs'][0], id=122, status='completed'))
                value['total_count'] += 1
            return value
        fixture.api = api
        section = self.ci_task(fixture)
        self.assertIn('关卡还没判', section)
        self.assertNotIn(fixture.g1, section)

    def test_ci_section_in_shared_task_uses_current_head_and_warns_about_log_trust(self):
        fixture = CiFixture()
        section = self.ci_task(fixture)
        self.assertIn('a' * 40, section)
        self.assertIn('ci.yml', section)
        self.assertNotIn('只报不拦', section)
        self.assertIn('GitHub 接口', section)
        self.assertIn('只能参考', section)
        self.assertIn('PR 自己的代码', section)
        self.assertIn('78', section)
        self.assertIn('不是 PR 的问题', section)
        self.assertNotIn('UNTRUSTED_LOG_BODY_DO_NOT_COPY', section)

    def test_ci_linux_running_is_reported_without_inventing_a_comparison(self):
        section = self.ci_task(CiFixture(head_linux={'state': 'running', 'red': []}))
        self.assertRegex(section, r'工作流运行状态[^\n]*还在跑')
        self.assertIn('对比没取到', section)
        self.assertNotRegex(section, r'不再出现在红名单里的套件：[^\n]*existing-suite')

    def test_ci_unavailable_does_not_block_dispatch_or_echo_raw_errors(self):
        section = self.ci_task(CiFixture(api_error=True))
        self.assertIn('没取到', section)
        self.assertIn('403', section)
        self.assertIn('权限', section)

    def test_ci_marks_newly_red_suites(self):
        section = self.ci_task(CiFixture(head_linux={'state': 'failure', 'red': ['new-suite', 'existing-suite']}))
        self.assertRegex(section, r'相对 main 当前提交，多出来的红套件：[^\n]*new-suite')
        self.assertNotRegex(section, r'相对 main 当前提交，多出来的红套件：[^\n]*existing-suite')

    def test_ci_marks_suites_that_were_already_red(self):
        section = self.ci_task(CiFixture())
        self.assertRegex(section, r'两边都有的红套件：[^\n]*existing-suite')
        self.assertNotRegex(section, r'相对 main 当前提交，多出来的红套件：[^\n]*existing-suite')

    def test_ci_reports_removed_red_names_without_claiming_deleted_suites_passed(self):
        section = self.ci_task(CiFixture(head_linux={'state': 'success', 'red': []}))
        self.assertRegex(section, r'不再出现在红名单里的套件：[^\n]*existing-suite')
        self.assertNotIn('变绿', section)
        self.assertIn('也可能未运行或被删除', section)

    def test_ci_missing_run_is_distinct_from_failure(self):
        section = self.ci_task(CiFixture(head_linux={'state': 'missing', 'red': []}))
        self.assertRegex(section, r'工作流运行状态[^\n]*没有运行')
        self.assertIn('对比没取到', section)

    def test_ci_log_unavailable_keeps_github_state_but_does_not_invent_green(self):
        section = self.ci_task(CiFixture(head_linux={'state': 'failure', 'red': [], 'log_error': True}))
        self.assertRegex(section, r'工作流运行状态[^\n]*失败')
        self.assertIn('没取到', section)
        self.assertNotRegex(section, r'不再出现在红名单里的套件：[^\n]*existing-suite')

    def test_dry_run_outputs_task_without_leg_or_publication_even_outside_latest_main(self):
        rc, calls, stdout, stderr = self.run_main_with_leg_result(
            'gpt-5.6', dry_run=True, ci=CiFixture(), checkout_error=True)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(calls['leg_runs'], 0)
        self.assertEqual(calls['github_writes'], [])
        self.assertIn('## CI 结果', stdout)
        self.assertNotIn('**aiwork-review', stdout)

    def test_ci_section_is_byte_bounded_and_marks_truncation(self):
        names = ['suite-' + str(i).zfill(4) + '-' + 'x' * 40 for i in range(200)]
        section = '## CI 结果' + self.ci_task(CiFixture(head_linux={'state': 'failure', 'red': names}))
        self.assertLessEqual(len(section.rstrip().encode('utf-8')), self.review._review_ci.MAX_BYTES)
        for required in ('已截断', '只能参考', '78', 'ci.yml'):
            self.assertIn(required, section)

    def test_ci_incomplete_or_unrelated_log_never_implies_green(self):
        for log in ('unrelated output', '--- existing-suite (rc=1) ---',
                    '✅ 工具链防锈通过 | unrelated: OK', '❌ 工具链防锈失败:'):
            with self.subTest(log=log):
                section = self.ci_task(CiFixture(head_linux={'state': 'failure', 'red': [], 'log': log}))
                self.assertIn('套件名单没取到', section)
                self.assertNotRegex(section, r'不再出现在红名单里的套件：[^\n]*existing-suite')

    def test_ci_selects_exact_workflow_sha_pr_and_latest_attempt(self):
        fixture = CiFixture()
        real_api = fixture.api
        def api(endpoint, **kwargs):
            value = real_api(endpoint, **kwargs)
            if '/actions/runs?' in endpoint:
                current = value['workflow_runs'][0]
                # A newer run id can be older than a rerun of this PR.
                old = dict(current, id=999, run_started_at='2026-10-16T00:00:00Z')
                decoys = [dict(current, **change) for change in (
                    {'head_sha': 'e' * 40}, {'path': '.github/workflows/other.yml'})]
                if current['pull_requests']:
                    decoys.append(dict(current, pull_requests=[{'number': 13}]))
                for decoy in decoys:
                    decoy.update(id=1000, run_started_at='2026-10-18T00:00:00Z')
                current['run_attempt'] = 2
                value['workflow_runs'] += [old, *decoys]
                value['total_count'] = len(value['workflow_runs'])
            return value
        fixture.api = api
        section = self.ci_task(fixture)
        self.assertIn('两边都有的红套件：["existing-suite"]', section)
        endpoints = [endpoint for endpoint, _ in fixture.reads]
        self.assertTrue(any('/runs/11/attempts/2/jobs?' in endpoint for endpoint in endpoints))
        self.assertFalse(any('/runs/999/' in endpoint or '/runs/1000/' in endpoint for endpoint in endpoints))

    def test_ci_timeout_does_not_block_dispatch_and_has_a_query_budget(self):
        fixture = CiFixture()
        def timeout(endpoint, **kwargs):
            self.assertGreater(kwargs['timeout'], 0)
            self.assertLessEqual(kwargs['timeout'], 10)
            raise TimeoutError('raw API diagnostic must not appear')
        fixture.api = timeout
        section = self.ci_task(fixture)
        self.assertIn('查询超时', section)
        self.assertNotIn('raw API diagnostic', section)

    def test_github_raw_log_timeout_uses_same_review_token_only_in_environment(self):
        with patch.object(self.session, 'run', return_value='raw log') as run:
            self.assertEqual(self.review.github(FAKE_TOKEN, 'repos/example/repository/actions/jobs/1/logs',
                                               raw=True, timeout=7), 'raw log')
        command = run.call_args.args[0]
        self.assertEqual(command[:4], [str(self.review.BIN / 'aiwork-timeout'), '-k', '1', '7'])
        self.assertEqual(command[4:6], ['gh', 'api'])
        self.assertNotIn(FAKE_TOKEN, command)
        self.assertEqual(run.call_args.kwargs['env']['GH_TOKEN'], FAKE_TOKEN)

    def test_closed_pr_is_available_only_for_task_preview(self):
        pr = {'state': 'closed', 'head': {'sha': 'a' * 40, 'ref': 'f'},
              'base': {'sha': 'b' * 40, 'ref': 'main', 'repo': {'full_name': 'SunJ1ayu/aiwork'}}}
        with patch.object(self.review, 'github', return_value=pr):
            with self.assertRaisesRegex(self.review.ReviewError, 'not open'):
                self.review.pr_state(FAKE_TOKEN, 56, repository='SunJ1ayu/aiwork')
            self.assertEqual(self.review.pr_state(FAKE_TOKEN, 56, repository='SunJ1ayu/aiwork', preview=True), pr)

    def test_body_has_one_machine_block_and_sanitizes_model_json(self):
        body = self.review.build_body(
            "subcodex", "gpt-6-sol", "Finding\n```json\n{}\n```\nConclusion: PASS",
            {"verdict": "PASS", "head_sha": "a" * 40, "model": "gpt-6-sol",
             "family": "openai", "completeness": "complete"},
        )
        self.assertEqual(body.count("```json"), 1)
        self.assertIn("```text", body)
        block = json.loads(body.split("```json\n", 1)[1].split("\n```", 1)[0])
        self.assertEqual(block["head_sha"], "a" * 40)
        self.assertEqual(block["family"], "openai")

    def test_leg_selection_needs_an_attributable_family(self):
        self.assertEqual(self.choose("subcodex"), ("openai", None))
        self.assertEqual(self.choose("subdeepseek-agent"), ("deepseek", None))
        for name in ("subclaude", "../subcodex"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.choose(name)

    def test_cursor_family_follows_any_model_including_claude(self):
        # Which families count for which PR is the gate's call; review-pr refuses none.
        for model, family in (("grok-4.7-high", "xai"), ("gpt-5.6", "openai"),
                              ("claude-4.5-sonnet", "anthropic"), ("composer-2.5", "cursor")):
            with self.subTest(model=model), patch.dict("os.environ", {"CURSOR_MODEL": model}):
                self.assertEqual(self.choose("subcursor"), (family, model))
        for model in ("auto", "Auto", "some-new-vendor-1"):
            with self.subTest(model=model), patch.dict("os.environ", {"CURSOR_MODEL": model}), \
                    self.assertRaisesRegex(self.review.ReviewError, "unsupported review leg"):
                self.choose("subcursor")

    def test_cursor_model_defaults_to_the_config_file(self):
        from _aiwork_config import model as configured_model
        configured = configured_model("cursor")
        with patch.dict("os.environ", {"CURSOR_MODEL": ""}):
            self.assertEqual(self.choose("subcursor")[1], configured)

    def run_main_with_leg_result(self, model_used: str, *, dry_run: bool = False,
                                 repository="SunJ1ayu/aiwork", source_failure=None, project_rules=False,
                                 local_rules="LOCAL WORKSPACE RULES", risks_present=True,
                                 leg_exit=0, leg_stderr="", view_state="complete", emit_failure=False,
                                 report="Finding\nConclusion: PASS", private_terms='unused\n', data_setup=None, ci=None,
                                 checkout_error=False, expire_during_leg=False,
                                 publication_failure=None, retry_publish=False, retry_change=None,
                                 existing_reviews=None, reviewer_policy=None, snapshot_diff="diff",
                                 snapshot_changes=None, result_verdict="PASS"):
        """Exercise committed source readers and task, with offline Git transport and review leg."""
        calls = {"github_writes": [], "public_reads": [], "source_reads": [], "leg_runs": 0}
        rules = "# aiwork main 规则\r\n必须以此为准。\r\n"
        risks = "# project main 风险\r\n业主接受的平台上限。\r\n"
        source_sha = "d" * 40
        calls.update(rules=rules, risks=risks, source_sha=source_sha)
        real_run = self.session.run
        real_subprocess_run = subprocess.run
        clock = 0
        grants = {}
        calls['token_grants'] = []
        calls['post_attempts'] = []
        calls['policy_reads'] = []
        reviews = list(existing_reviews or [])
        failed = False
        retry_phase = False

        def require_live_token(token):
            if expire_during_leg and clock >= grants[token]:
                raise self.review.ReviewError('HTTP 401: installation token expired')

        def fake_pr_state(token, *_args, **_kwargs):
            require_live_token(token)
            return pr

        def fake_public_read(request, **kwargs):
            calls["public_reads"].append(request.full_url)
            self.fail('anonymous source API must not be used')

        def fake_github(token, endpoint, payload=None, **kwargs):
            nonlocal failed
            require_live_token(token)
            if payload is None and '/contents/.aiwork/policy.json?' in endpoint:
                calls['policy_reads'].append(endpoint)
                return policy_response(CI_POLICY if reviewer_policy is None else reviewer_policy)
            if payload is None and '/reviews?' in endpoint:
                calls.setdefault('review_reads', []).append(endpoint)
                page = int(parse_qs(urlsplit(endpoint).query)['page'][0])
                if publication_failure == 'lost_response' and not retry_phase:
                    return '[]'
                return json.dumps(reviews[(page - 1) * 100:page * 100])
            if payload is None and ci is not None:
                return ci.api(endpoint, **kwargs)
            if payload is not None:
                calls['post_attempts'].append(dict(payload))
                if str(publication_failure).startswith('reject-') and not retry_phase:
                    status = publication_failure.split('-')[1]
                    raise self.review.RejectedWriteError(f'GitHub rejected write with HTTP {status}')
                if (publication_failure == 'post' and not retry_phase
                        or publication_failure == 'lost_response' and not failed):
                    failed = True
                    if publication_failure == 'lost_response':
                        reviews.append(published_review(payload['body'], head=payload['commit_id']))
                    if publication_failure == 'post':
                        raise self.review.UnsentWriteError('TLS handshake timeout')
                    raise self.review.ReviewError('POST EOF')
                calls["github_writes"].append(endpoint)
                calls["posted_body"] = payload["body"]
                calls['posted_block'] = json.loads(payload['body'].split('```json\n', 1)[1].split('\n```', 1)[0])
            return {"html_url": "https://github.com/SunJ1ayu/OpenDesign/pull/12#pullrequestreview-1"}

        def fake_run(command, **kwargs):
            nonlocal failed
            if command[0].endswith("gh-app-token"):
                if publication_failure == 'token' and len(grants) == 1 and not retry_phase:
                    failed = True
                    raise self.review.ReviewError('token TLS failure')
                calls["token_command"] = command
                token = FAKE_TOKEN + str(len(grants))
                grants[token] = clock + 3600
                calls['token_grants'].append((command, clock))
                return token
            if command[0] == "git":
                if 'ls-remote' in command:
                    calls['source_reads'].append(command)
                    self.assertIn('https://github.com/SunJ1ayu/aiwork.git', command)
                    if source_failure == 'main_unreadable':
                        raise self.review.ReviewError('git failed: source offline')
                    return ('invalid' if source_failure == 'invalid_sha' else source_sha) + '\trefs/heads/main\n'
                return real_run(command, **kwargs)
            calls["emit"] = command
            if emit_failure:
                raise self.review.ReviewError("result producer failed")
            emitted_artifacts(command, result, report)
            return ""

        def fake_leg(command, **kwargs):
            nonlocal clock
            if command[0] != str(bin_dir / "subcursor"):
                return real_subprocess_run(command, **kwargs)
            calls["leg_runs"] += 1
            calls["task"] = Path(command[2]).read_bytes().decode("utf-8")
            calls["leg_env"] = kwargs["env"]
            calls["temporary"] = str(Path(command[2]).parent)
            Path(command[3]).write_text("# fake review log\n\nConclusion: PASS\n")
            Path(kwargs['env']['AIWORK_REVIEW_FACTS_PATH']).write_text('{"fixture":true}\n')
            os.environ["CURSOR_MODEL"] = "gpt-other"
            if expire_during_leg:
                clock += 3601
            return subprocess.CompletedProcess(command, leg_exit, "", leg_stderr.replace("$LOG", command[3]))

        result = {
            "process": {"state": "exited", "exit_code": leg_exit},
            "verdict": result_verdict, "failure_kind": "none", "degraded": False,
            "evidence": {"completeness": "complete"},
            "view": {"delivery_state": view_state},
            "model": {"requested": model_used, "invoked": model_used, "reported": None},
        }
        pr = {"state": "open", "head": {"sha": "a" * 40, "ref": "f"}, "base": {"sha": "b" * 40, "ref": "main"}}
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            bin_dir = workspace / "bin"
            bin_dir.mkdir()
            write_platform_probe(bin_dir)
            for name in ('privacy-check', '_python', '_programs.sh', 'aiwork-config', '_aiwork_config.py',
                         '_secret_shapes.py', '_secret-shapes'):
                shutil.copy2(ROOT / 'bin' / name, bin_dir / name)
            config = workspace / 'settings'
            write_settings(config)
            if private_terms is not None:
                (config / 'private-terms').write_text(private_terms)
            else:
                (config / 'private-terms').unlink()
            (bin_dir / "subcursor").touch()
            def tool_git(*args):
                return real_subprocess_run(
                    ['git', '-C', str(workspace), '-c', 'core.autocrlf=false',
                     '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', *args],
                    check=True, capture_output=True, text=True)
            tool_git('init', '-q')
            rules_file = workspace / 'REVIEW-RULES.md'
            if source_failure == 'not_file':
                rules_file.symlink_to('decoy')
            elif source_failure != 'rules_unreadable':
                raw = (b'\xff' if source_failure == 'invalid_content' else
                       b'' if source_failure == 'empty_rules' else rules.encode('utf-8'))
                rules_file.write_bytes(raw)
            if rules_file.exists() or rules_file.is_symlink():
                tool_git('add', '--all', '--', 'REVIEW-RULES.md')
            tool_git('commit', '--allow-empty', '-qm', 'source rules')
            source_sha = tool_git('rev-parse', 'HEAD').stdout.strip()
            calls['source_sha'] = source_sha
            if rules_file.is_symlink():
                rules_file.unlink()
            rules_file.write_text(local_rules, encoding='utf-8')
            repo = workspace / "project"
            repo.mkdir()
            def git(*args):
                return real_subprocess_run(["git", "-C", str(repo), *args], check=True,
                                           capture_output=True)
            git("init", "-q")
            git("config", "core.autocrlf", "false")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.com")
            (repo / ".aiwork").mkdir()
            if risks_present:
                (repo / ".aiwork/accepted-risks.md").write_bytes(risks.encode("utf-8"))
            (repo / '.aiwork/policy.json').write_text(json.dumps(ci.policy if ci else CI_POLICY))
            if project_rules:
                (repo / ".aiwork/review-rules.md").write_text("PROJECT RULES DECOY", encoding="utf-8")
            (repo / "file").touch()
            git("add", ".")
            git("commit", "-qm", "project main")
            git("update-ref", "refs/aiwork/main", "HEAD")
            (repo / ".aiwork/accepted-risks.md").write_text("PR RISK DECOY", encoding="utf-8")
            (workspace / "data").mkdir()
            if data_setup is not None:
                data_setup(workspace / 'data')
            with patch("sys.argv", ["review-pr", "12", "--repo", repository, "--leg", "subcursor"]
                       + (["--dry-run"] if dry_run else [])), \
                    patch.dict("os.environ", {"CURSOR_MODEL": "gpt-5.6"}), \
                    patch.object(self.review, "BIN", bin_dir), \
                    patch.object(self.review, "require_latest_aiwork_main", side_effect=self.review.ReviewError("not latest main") if checkout_error else None), \
                    patch.dict(os.environ, AIWORK_DATA_DIR=str(workspace / "data"), AIWORK_CONFIG_DIR=str(config)), \
                    patch.object(self.session, "run", side_effect=fake_run), \
                    patch("urllib.request.urlopen", side_effect=fake_public_read), \
                    patch.object(self.review.uuid, "uuid4", return_value=uuid.UUID(int=1)), \
                    patch.object(self.review, "github", side_effect=fake_github), \
                    patch.object(self.review, "pr_state", side_effect=fake_pr_state) as state, \
                    patch.object(self.session, "snapshot", return_value=(
                        repo, "c" * 40, ["src/a.py"], snapshot_diff,
                        [] if snapshot_changes is None else snapshot_changes)) as snapshot, \
                    patch.object(self.session, "load_result", return_value=result), \
                    patch.object(self.session, "review_report", return_value=report), \
                    patch.object(self.review.subprocess, "run", side_effect=fake_leg), \
                    redirect_stdout(stdout), redirect_stderr(stderr):
                rc = self.review.main()
                if retry_publish:
                    retry_phase = True
                    calls['first_rc'] = rc
                    calls['first_stderr'] = stderr.getvalue()
                    archives = list((workspace / 'data/review-failures').iterdir())
                    self.assertEqual(len(archives), 1)
                    archive = archives[0]
                    calls['retry_archive'] = archive.name
                    calls['retry_attempt_recorded'] = (archive / 'publication-attempted').exists()
                    if retry_change is not None:
                        retry_change(archive, pr, config, calls)
                    stdout.seek(0)
                    stdout.truncate()
                    stderr.seek(0)
                    stderr.truncate()
                    with patch('sys.argv', ['review-pr', '12', '--repo', repository,
                                           '--leg', 'subcursor', '--retry-publish', archive.name]):
                        rc = self.review.main()
                calls["pr_state"] = state.call_args_list
                calls["snapshot"] = snapshot.call_args
            failures = workspace / 'data/review-failures'
            calls['archives'] = {str(p): {str(f.relative_to(p)): f.read_bytes()
                                         for f in p.rglob('*') if f.is_file()}
                                 for p in failures.iterdir()} if failures.exists() else {}
            calls['archive_modes'] = [p.stat().st_mode & 0o777 for p in failures.iterdir()] if failures.exists() else []
            calls['temporary_exists'] = Path(calls.get('temporary', '/nonexistent')).exists()
        return rc, calls, stdout.getvalue(), stderr.getvalue()

    def test_publication_filters_the_exact_snapshot_diff_and_changes(self):
        import hashlib
        diff = 'diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-old\n+new\n'
        changes = [self.session.Change('M', 'a', None, 1, 1,
                    hashlib.sha256(diff.encode()).hexdigest())]
        finding = dict(severity='P1', location=dict(path='a', line_start=1, line_end=1),
                       trigger='call', rule='rules')
        report = 'Evidence\nConclusion: BLOCK\n```aiwork-findings\n' + json.dumps(
            dict(version=1, findings=[finding])) + '\n```'
        with patch.object(self.review, 'filter_report', wraps=self.review.filter_report) as filtering:
            rc, calls, stdout, stderr = self.run_main_with_leg_result(
                'gpt-5.6', report=report, snapshot_diff=diff,
                snapshot_changes=changes, result_verdict='BLOCK')
        self.assertEqual(rc, 0, stderr)
        self.assertIs(filtering.call_args.args[2], diff)
        self.assertIs(filtering.call_args.args[3], changes)
        body = calls['posted_body']
        self.assertIn('Conclusion: PASS', body)
        self.assertNotIn('Conclusion: BLOCK', body)
        self.assertIn('"verdict":"PASS"', body)
        self.assertIn(json.dumps(self.review.publication_metadata([0]), separators=(',', ':'))[1:-1], body)

    def test_complete_review_discards_inherited_incremental_diff_path(self):
        with patch.dict(os.environ, AIWORK_REVIEW_DIFF_FILE='inherited-wrong.diff'):
            rc, calls, _, stderr = self.run_main_with_leg_result('gpt-5.6')
        self.assertEqual(rc, 0, stderr)
        self.assertNotIn('AIWORK_REVIEW_DIFF_FILE', calls['leg_env'])

    def test_incremental_publication_retains_old_p1_using_full_pr_diff(self):
        import hashlib
        from _review_scope import Scope
        diff = 'diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-old\n+new\n'
        changes = [self.session.Change('M', 'a', None, 1, 1,
                    hashlib.sha256(diff.encode()).hexdigest())]
        scope = Scope([], '', [], previous=dict(id=42, value=dict(head_sha='e' * 40)),
                      p1=[dict(id='P1-1', location='a:1', problem='still broken')])
        finding = dict(severity='P1', location=dict(path='a', line_start=1, line_end=1),
                       trigger='call', rule='rules',
                       cause=dict(kind='new_lines', path='a', line_start=1, line_end=1))
        report = 'Evidence\nConclusion: BLOCK\n```aiwork-findings\n' + json.dumps(
            dict(version=1, findings=[finding])) + '\n```'
        with patch.object(self.review._review_scope, 'review_scope', return_value=scope), \
                patch.object(self.review, 'filter_report', wraps=self.review.filter_report) as filtering:
            rc, calls, stdout, stderr = self.run_main_with_leg_result(
                'gpt-5.6', report=report, snapshot_diff=diff,
                snapshot_changes=changes, result_verdict='BLOCK')
        self.assertEqual(rc, 0, stderr)
        self.assertIn('增量复审', calls['task'])
        self.assertNotIn('+new', calls['task'])
        self.assertEqual(calls['leg_env']['AIWORK_REVIEW_DIFF_FILE'], self.review.REVIEW_DIFF_PATH)
        self.assertIs(filtering.call_args.args[2], diff)
        self.assertIs(filtering.call_args.args[3], changes)
        self.assertIn('"verdict":"BLOCK"', calls['posted_body'])
        self.assertNotIn('已按 P2 发布', calls['posted_body'])

    def test_publication_retry_succeeds_without_another_model_call(self):
        for failure in ('token', 'post'):
            with self.subTest(failure=failure):
                rc, calls, stdout, stderr = self.run_main_with_leg_result(
                    'gpt-5.6', publication_failure=failure, retry_publish=True)
                self.assertEqual(calls['first_rc'], 1)
                self.assertIn('--retry-publish ' + calls['retry_archive'], calls['first_stderr'])
                self.assertEqual(rc, 0, stderr)
                self.assertEqual(calls['leg_runs'], 1)
                self.assertEqual(calls['github_writes'], ['repos/SunJ1ayu/aiwork/pulls/12/reviews'])
                saved = next(iter(calls['archives'].values()))
                self.assertEqual(calls['posted_body'].encode(), saved['review-body.md'])
                self.assertIn('publication.json', saved)
                self.assertIn('pullrequestreview', stdout)

    def test_retry_publish_cli_recovers_after_complete_rejection(self):
        for status in (403, 422, 429):
            with self.subTest(status=status):
                rc, calls, stdout, stderr = self.run_main_with_leg_result(
                    'gpt-5.6', publication_failure=f'reject-{status}', retry_publish=True)
                self.assertEqual(calls['first_rc'], 1)
                self.assertIn(f'HTTP {status}', calls['first_stderr'])
                self.assertEqual(rc, 0, stderr)
                self.assertEqual(calls['leg_runs'], 1)
                self.assertEqual(len(calls['post_attempts']), 2)
                saved = next(iter(calls['archives'].values()))
                self.assertFalse(calls['retry_attempt_recorded'])
                self.assertEqual(calls['posted_body'].encode(), saved['review-body.md'])
                self.assertIn('pullrequestreview', stdout)

    def test_publication_retry_refuses_changed_head(self):
        def change(_archive, pr, _config, _calls):
            pr['head']['sha'] = 'e' * 40
        rc, calls, _, stderr = self.run_main_with_leg_result(
            'gpt-5.6', publication_failure='post', retry_publish=True, retry_change=change)
        self.assertEqual(rc, 1)
        self.assertIn('head changed', stderr)
        self.assertEqual(len(calls['post_attempts']), self.session.RETRY_ATTEMPTS)

    def test_publication_retry_recovers_a_post_with_lost_response(self):
        rc, calls, stdout, stderr = self.run_main_with_leg_result(
            'gpt-5.6', publication_failure='lost_response', retry_publish=True)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(stdout.strip(), published_review('')['html_url'])
        self.assertEqual(calls['leg_runs'], 1)
        self.assertEqual(len(calls['post_attempts']), 1)

    def test_publication_retry_does_not_recover_receipt_for_changed_head(self):
        def change(_archive, pr, _config, _calls):
            pr['head']['sha'] = 'e' * 40
        rc, calls, _, stderr = self.run_main_with_leg_result(
            'gpt-5.6', publication_failure='lost_response', retry_publish=True, retry_change=change)
        self.assertEqual(rc, 1)
        self.assertIn('head changed', stderr)
        self.assertEqual(len(calls['post_attempts']), 1)

    def test_publication_dedup_allows_new_body_after_prior_conclusions(self):
        rc, original, _, stderr = self.run_main_with_leg_result('gpt-5.6')
        self.assertEqual(rc, 0, stderr)
        cases = [('NEEDS_MORE_INFO', 'complete', 'COMMENTED'),
                 ('PASS', 'partial', 'COMMENTED'), ('PASS', 'complete', 'DISMISSED'),
                 ('PASS', 'complete', 'COMMENTED'), ('BLOCK', 'complete', 'COMMENTED')]
        for verdict, complete, state in cases:
            with self.subTest(verdict=verdict, completeness=complete, state=state):
                body = self.review.build_body('subcursor', 'gpt-5.6',
                    'Previous finding\nConclusion: ' + verdict,
                    dict(original['posted_block'], verdict=verdict, completeness=complete))
                rc, calls, _, stderr = self.run_main_with_leg_result(
                    'gpt-5.6', existing_reviews=[published_review(body, state=state)])
                self.assertEqual(rc, 0, stderr)
                self.assertEqual(len(calls['post_attempts']), 1)
                self.assertNotEqual(body, calls['posted_body'])

    def test_publication_dedup_allows_fresh_review_with_identical_text(self):
        rc, original, _, stderr = self.run_main_with_leg_result('gpt-5.6')
        self.assertEqual(rc, 0, stderr)
        old = published_review(original['posted_body'])
        rc, calls, _, stderr = self.run_main_with_leg_result('gpt-5.6', existing_reviews=[old])
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(calls['leg_runs'], 1)
        self.assertEqual(len(calls['post_attempts']), 1)
        self.assertEqual(calls['posted_body'], old['body'])

    def test_publication_dedup_ignores_other_authors_with_identical_body(self):
        rc, original, _, stderr = self.run_main_with_leg_result('gpt-5.6')
        self.assertEqual(rc, 0, stderr)
        for login, user_type in [('human-reviewer', 'User'), ('other-review[bot]', 'Bot'),
                                 (CI_POLICY['reviewer_bot'], 'User')]:
            with self.subTest(login=login, user_type=user_type):
                old = published_review(original['posted_body'], login=login, user_type=user_type)
                rc, calls, _, stderr = self.run_main_with_leg_result('gpt-5.6', existing_reviews=[old])
                self.assertEqual(rc, 0, stderr)
                self.assertEqual(len(calls['post_attempts']), 1)
                rc, calls, _, stderr = self.run_main_with_leg_result('gpt-5.6', existing_reviews=[old],
                    publication_failure='post', retry_publish=True)
                self.assertEqual(rc, 0, stderr)
                self.assertEqual(calls['leg_runs'], 1)
                self.assertEqual(len(calls['post_attempts']), self.session.RETRY_ATTEMPTS + 1)

    def test_publication_dedup_reads_registered_reviewer_from_project_main(self):
        rc, original, _, stderr = self.run_main_with_leg_result('gpt-5.6')
        self.assertEqual(rc, 0, stderr)
        policy = dict(CI_POLICY, reviewer_bot='project-review[bot]')
        for login, expected_posts in [(policy['reviewer_bot'], 1), (CI_POLICY['reviewer_bot'], 2)]:
            with self.subTest(login=login):
                old = published_review(original['posted_body'], login=login)
                rc, calls, _, stderr = self.run_main_with_leg_result(
                    'gpt-5.6', existing_reviews=[old], reviewer_policy=policy,
                    publication_failure='post', retry_publish=True)
                self.assertEqual(rc, 0, stderr)
                self.assertEqual(calls['policy_reads'],
                    ['repos/SunJ1ayu/aiwork/contents/.aiwork/policy.json?ref=main'])
                self.assertEqual(len(calls['post_attempts']), self.session.RETRY_ATTEMPTS + expected_posts - 1)

    def test_publication_dedup_refuses_missing_or_invalid_registered_reviewer(self):
        for policy in ({}, {'reviewer_bot': 'human-reviewer'}, {'reviewer_bot': False}):
            with self.subTest(policy=policy):
                rc, calls, _, stderr = self.run_main_with_leg_result('gpt-5.6', reviewer_policy=policy,
                    publication_failure='post', retry_publish=True)
                self.assertEqual(rc, 1)
                self.assertIn('reviewer_bot', stderr)
                self.assertEqual(len(calls['post_attempts']), self.session.RETRY_ATTEMPTS)

    def test_publication_retry_concurrent_retries_post_only_once(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.review.save_publication(directory, body='Finding\nConclusion: PASS\n',
                repository='SunJ1ayu/aiwork', number=12, leg='subcursor', head='a' * 40)
            reviews, posts = [], []
            service_lock = threading.Lock()
            second_read = threading.Event()
            start = threading.Barrier(2)
            reads = 0

            def github(_token, endpoint, payload=None, **_kwargs):
                nonlocal reads
                if '/contents/' in endpoint:
                    return policy_response(CI_POLICY)
                if payload is None:
                    with service_lock:
                        snapshot = json.dumps(reviews)
                        reads += 1
                        first = reads == 1
                    if first:
                        second_read.wait(timeout=2)
                    else:
                        second_read.set()
                    return snapshot
                with service_lock:
                    posts.append(payload)
                    reviews.append(published_review(payload['body']))
                return {'html_url': published_review('')['html_url']}

            def retry():
                start.wait(timeout=5)
                return self.review.publish_saved(directory, repository='SunJ1ayu/aiwork',
                    number=12, leg='subcursor', recover_published=True)

            with patch.dict(os.environ, AIWORK_DATA_DIR=str(directory)), \
                    patch.object(self.review, 'review_token', return_value=FAKE_TOKEN), \
                    patch.object(self.review, 'pr_state', return_value={'state': 'open', 'head': {'sha': 'a' * 40}}), \
                    patch.object(self.review, 'github', side_effect=github), \
                    patch.object(self.review.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = [future.result(timeout=10) for future in [pool.submit(retry), pool.submit(retry)]]
            self.assertEqual(results, [published_review('')['html_url']] * 2)
            self.assertEqual(len(posts), 1)

    def test_publication_retry_checks_privacy_again(self):
        def change(_archive, _pr, config, _calls):
            (config / 'private-terms').write_text('Finding\n')
        rc, calls, stdout, stderr = self.run_main_with_leg_result(
            'gpt-5.6', publication_failure='post', retry_publish=True, retry_change=change)
        self.assertEqual(rc, 1)
        self.assertIn('privacy-check refused', stderr)
        self.assertNotIn('Finding', stderr + stdout)
        self.assertEqual(len(calls['post_attempts']), self.session.RETRY_ATTEMPTS)

    def test_publication_retry_refuses_missing_or_mismatched_artifacts(self):
        def edit_body(archive):
            (archive / 'review-body.md').write_text('Different findings\nConclusion: PASS\n')
        def edit_record(archive, field, value):
            path = archive / 'publication.json'
            record = json.loads(path.read_text())
            record[field] = value
            path.write_text(json.dumps(record))
        changes = {
            'body replaced, conclusion preserved': (edit_body, 'body digest'),
            'body missing': (lambda p: (p / 'review-body.md').unlink(), 'review-body.md'),
            'record missing': (lambda p: (p / 'publication.json').unlink(), 'publication.json'),
            'leg changed': (lambda p: edit_record(p, 'leg', 'subkimi'), 'leg'),
            'head changed': (lambda p: edit_record(p, 'head_sha', 'e' * 40), 'binding'),
            'repository changed': (lambda p: edit_record(p, 'repository', 'Example/other'), 'target'),
            'PR changed': (lambda p: edit_record(p, 'pr', 13), 'target'),
        }
        for label, (mutate, reason) in changes.items():
            with self.subTest(label=label):
                rc, calls, _, stderr = self.run_main_with_leg_result(
                    'gpt-5.6', publication_failure='post', retry_publish=True,
                    retry_change=lambda archive, *_: mutate(archive))
                self.assertEqual(rc, 1)
                self.assertIn(reason, stderr)
                self.assertEqual(len(calls['post_attempts']), self.session.RETRY_ATTEMPTS)

    def test_publication_retry_does_not_require_model_preflight(self):
        def change(_archive, _pr, _config, _calls):
            self.session.check_leg_platform = lambda *_: self.fail('retry ran leg platform check')
            self.session.choose_leg = lambda *_: self.fail('retry chose a model')
        with patch.object(self.session, 'check_leg_platform', wraps=self.session.check_leg_platform), \
                patch.object(self.session, 'choose_leg', wraps=self.session.choose_leg):
            rc, calls, _, stderr = self.run_main_with_leg_result(
                'gpt-5.6', publication_failure='post', retry_publish=True, retry_change=change)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(calls['leg_runs'], 1)

    def test_publication_retry_rejects_invalid_ids_before_any_work(self):
        for run_id in ('', '../saved-run', '/tmp/saved-run'):
            with self.subTest(run_id=run_id):
                stderr = io.StringIO()
                with patch('sys.argv', ['review-pr', '12', '--retry-publish', run_id]), \
                        patch.object(self.session, 'check_leg_platform', side_effect=AssertionError('leg preflight ran')), \
                        patch.object(self.review, 'aiwork_main_commit', side_effect=AssertionError('network read ran')), \
                        redirect_stderr(stderr):
                    with self.assertRaises(SystemExit) as caught:
                        self.review.main()
                self.assertEqual(caught.exception.code, 2)
                self.assertIn('saved run', stderr.getvalue())

    def test_publication_retry_checks_all_review_pages_and_other_heads(self):
        rc, original, _, stderr = self.run_main_with_leg_result('gpt-5.6')
        self.assertEqual(rc, 0, stderr)
        old = published_review(original['posted_body'], head='b' * 40)
        other_leg = published_review(self.review.build_body('subkimi', 'kimi-code/k3',
            'Finding\nConclusion: PASS', dict(original['posted_block'], model='kimi-code/k3', family='moonshot')))
        rc, calls, _, stderr = self.run_main_with_leg_result(
            'gpt-5.6', existing_reviews=[old] * 100 + [other_leg],
            publication_failure='post', retry_publish=True)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(len(calls['review_reads']), 2)
        self.assertEqual(len(calls['post_attempts']), self.session.RETRY_ATTEMPTS + 1)
        duplicate = dict(old, commit_id='a' * 40)
        rc, calls, stdout, stderr = self.run_main_with_leg_result(
            'gpt-5.6', existing_reviews=[other_leg] * 100 + [duplicate],
            publication_failure='post', retry_publish=True)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(len(calls['review_reads']), 2)
        self.assertEqual(stdout.strip(), duplicate['html_url'])
        self.assertEqual(len(calls['post_attempts']), self.session.RETRY_ATTEMPTS)
        self.assertEqual(calls['github_writes'], [])

    def test_expired_startup_token_does_not_prevent_review_publication(self):
        rc, calls, _stdout, stderr = self.run_main_with_leg_result(
            'gpt-5.6', repository='Example/other', expire_during_leg=True)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(calls['leg_runs'], 1)
        self.assertEqual(calls['github_writes'], ['repos/Example/other/pulls/12/reviews'])
        self.assertEqual([time for _command, time in calls['token_grants']], [0, 3601])
        for command, _time in calls['token_grants']:
            self.assertEqual(command[1:], ['review', '--repo', 'Example/other'])
        self.assertNotIn('GH_TOKEN', calls['leg_env'])

    def test_extreme_mtime_does_not_stop_review_publication(self):
        with ExitStack() as stack:
            def setup(data):
                path = data / 'logs/extreme.log'
                path.parent.mkdir()
                path.write_text('fixture')
                stack.enter_context(extreme_mtime(path))

            rc, calls, _stdout, stderr = self.run_main_with_leg_result(
                'gpt-5.6', dry_run=False, data_setup=setup)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(calls['leg_runs'], 1)
        self.assertEqual(len(calls['github_writes']), 1)

    def test_findings_archive_failure_does_not_stop_review_publication(self):
        with patch.object(self.review, 'archive_findings', side_effect=OSError('archive unavailable')):
            rc, calls, _stdout, stderr = self.run_main_with_leg_result('gpt-5.6', dry_run=False)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(len(calls['github_writes']), 1)
        self.assertIn('findings', stderr)
        self.assertNotIn('archive unavailable', stderr)

    def test_private_review_body_is_refused_without_echoing_report_or_leg_stderr(self):
        marker = 'private-marker'
        rc, calls, stdout, stderr = self.run_main_with_leg_result(
            'gpt-5.6', dry_run=False, private_terms=' \t' + marker + '\t\n',
            report='Finding ' + marker.upper() + '\nConclusion: PASS',
            leg_stderr='provider diagnostic ' + marker)
        self.assertEqual(rc, 1)
        self.assertEqual(calls['github_writes'], [])
        self.assertEqual(stdout, '')
        self.assertIn('review-body.md:3 私人词第 1 条', stderr)
        self.assertNotIn(marker, stderr.casefold())
        self.assertNotIn('Finding', stderr)

    def test_secret_shape_in_review_body_is_refused_with_an_empty_wordlist(self):
        secret = 'sk' + '-' + 'a' * 20
        rc, calls, stdout, stderr = self.run_main_with_leg_result(
            'gpt-5.6', dry_run=False, private_terms='',
            report=secret + '\nConclusion: PASS')
        self.assertEqual(rc, 1)
        self.assertEqual(calls['github_writes'], [])
        self.assertEqual(stdout, '')
        self.assertIn('review-body.md:3 形状 sk-', stderr)
        self.assertIn('词表为空，只检查了密钥形状', stderr)
        self.assertNotIn(secret, stderr)

    def test_privacy_check_covers_machine_block_and_missing_wordlist_refuses_publication(self):
        for terms in ('"model":"gpt-5.6"\n', None):
            with self.subTest(terms=terms):
                rc, calls, stdout, stderr = self.run_main_with_leg_result(
                    'gpt-5.6', dry_run=False, private_terms=terms)
                self.assertEqual(rc, 1)
                self.assertEqual(calls['github_writes'], [])
                self.assertEqual(stdout, '')
                if terms:
                    saved = next(iter(calls['archives'].values()))['review-body.md'].decode()
                    line = next(i for i, text in enumerate(saved.splitlines(), 1)
                                if terms.strip() in text)
                    self.assertIn(f'review-body.md:{line} 私人词第 1 条', stderr)
                    self.assertNotIn(terms.strip(), stderr)
                else:
                    self.assertIn('请建立并填写本机私人词表', stderr)

    def test_failed_leg_reports_only_last_40_lines_with_secrets_redacted(self):
        fake_token = 'ghs' + '_' + 'testsecret'
        diagnostic = ''.join(f'line-{i:02d}\n' for i in range(60)) + 'token: ' + fake_token + '\n'
        rc, calls, stdout, stderr = self.run_main_with_leg_result('gpt-5.6', dry_run=False,
                                                                leg_exit=1, leg_stderr=diagnostic)
        self.assertEqual(rc, 1)
        self.assertEqual(stdout, '')
        self.assertEqual(calls['github_writes'], [])
        self.assertIn('line-21', stderr)
        self.assertIn('line-59', stderr)
        self.assertNotIn('line-20', stderr)
        self.assertNotIn(fake_token, stderr)
        self.assertIn('[redacted]', stderr)

    def test_failed_leg_keeps_whole_directory_and_reports_a_live_log_path(self):
        rc, calls, _, stderr = self.run_main_with_leg_result('gpt-5.6', leg_exit=1,
                            leg_stderr='bad verdict; raw output kept in $LOG\n')
        self.assertEqual(rc, 1)
        self.assertFalse(calls['temporary_exists'])
        self.assertEqual(len(calls['archives']), 1)
        archive, files = next(iter(calls['archives'].items()))
        for name in ('task.md', 'review.log', 'leg.stderr', 'facts.json'):
            self.assertIn(name, files)
        self.assertIn('raw output kept in ' + str(Path(archive).resolve() / 'review.log'), stderr)
        self.assertNotIn(calls['temporary'], stderr)
        self.assertEqual(calls['archive_modes'], [0o700])

    def test_success_does_not_keep_a_failure_directory(self):
        rc, calls, _, stderr = self.run_main_with_leg_result('gpt-5.6')
        self.assertEqual(rc, 0, stderr)
        self.assertFalse(calls['temporary_exists'])
        self.assertEqual(calls['archives'], {})

    def test_result_producer_failure_also_preserves_the_leg_diagnostic(self):
        rc, calls, _, stderr = self.run_main_with_leg_result('gpt-5.6', emit_failure=True,
                                                           leg_stderr='provider diagnostic\n')
        self.assertEqual(rc, 1)
        self.assertIn('provider diagnostic', stderr)
        self.assertEqual(len(calls['archives']), 1)

    def test_tool_name_token_is_not_redacted_but_actual_credentials_are(self):
        diagnostic = 'gh-app-token: 目标仓库不在角色配置范围内'
        with patch.object(self.review.subprocess, 'run', return_value=subprocess.CompletedProcess([], 2, '', diagnostic)):
            with self.assertRaises(self.review.ReviewError) as error:
                self.session.run(['gh-app-token', 'review'])
        self.assertIn(diagnostic, str(error.exception))
        fake_tokens = ['ghs' + '_' + 'first', 'ghp' + '_' + 'second', 'github' + '_pat_' + 'third']
        pem = '-----' + 'BEGIN PRIVATE KEY' + '-----\nprivate-material\n-----END PRIVATE KEY-----'
        ordinary, other = ['-'.join((word, 'value')) for word in ('ordinary', 'other')]
        secrets = ' '.join(fake_tokens) + f' token: {ordinary} token={other}\n' + pem
        with patch.object(self.review.subprocess, 'run', return_value=subprocess.CompletedProcess([], 1, '', secrets)):
            with self.assertRaises(self.review.ReviewError) as error:
                self.session.run(['provider'])
        for secret in (*fake_tokens, ordinary, other, 'private-material'):
            self.assertNotIn(secret, str(error.exception))

    def test_common_secret_assignments_headers_and_prefixes_are_redacted(self):
        fake_key = 'sk' + '-' + 'abcdefghijklmnop'
        opaque = '-'.join(('opaque', 'fixture'))
        spaced = ' '.join(('opaque', 'fixture'))
        cases = (
            (f'DEEPSEEK_API_KEY={fake_key}', 'DEEPSEEK_API_KEY=[redacted]'),
            (f'export MIMO_API_KEY="{fake_key}"', 'export MIMO_API_KEY=[redacted]'),
            (f'Authorization: Bearer {fake_key}', 'Authorization: Bearer [redacted]'),
            (f'GH_TOKEN={opaque}', 'GH_TOKEN=[redacted]'),
            (f'service_secret: "{spaced}"', 'service_secret: [redacted]'),
            (f"custom_PaSsWoRd='{spaced}'", 'custom_PaSsWoRd=[redacted]'),
            (f'myKey: {opaque}', 'myKey: [redacted]'),
            (f'TOKEN: {opaque}', 'TOKEN: [redacted]'),
            (f'API-KEY={opaque}', 'API-KEY=[redacted]'),
            (f'authorization: bearer {opaque}', 'authorization: bearer [redacted]'),
            (f'provider echoed {fake_key}', 'provider echoed [redacted]'),
            ('provider echoed ' + 'sk' + '-' + 'abcd_efgh-ijklmn', 'provider echoed [redacted]'),
            ('provider echoed ' + 'ghs' + '_' + 'fixture', 'provider echoed [redacted]'),
            ('provider echoed ' + 'ghp' + '_' + 'fixture', 'provider echoed [redacted]'),
            ('provider echoed ' + 'github' + '_pat_' + 'fixture', 'provider echoed [redacted]'),
            ('-----' + 'BEGIN PRIVATE KEY' + '-----\nfixture-only\n-----END PRIVATE KEY-----', '[redacted]'),
        )
        for original, expected in cases:
            with self.subTest(original=original):
                self.assertEqual(self.review.redact(original), expected)

    def test_secret_redaction_keeps_tool_errors_and_short_sk_text(self):
        for message in ('gh-app-token: 目标仓库不在角色配置范围内',
                        'fetch-key: 无法读取文件',
                        'codex/task-model-roles-closeout',
                        'provider mentioned ' + 'sk' + '-' + 'abcdefghijklmno'):
            with self.subTest(message=message):
                self.assertEqual(self.review.redact(message), message)

    def test_mimo_and_nested_pem_shapes_hide_the_entire_payload(self):
        fake = 'tp' + '-' + 'a' * 48
        self.assertEqual(self.review.redact('provider: ' + fake), 'provider: [redacted]')
        pem = '-----' + 'BEGIN PRIVATE KEY' + '-----\n' + fake + '\n-----END PRIVATE KEY-----'
        self.assertEqual(self.review.redact('before ' + pem + ' after'), 'before [redacted] after')

    def test_common_secrets_are_redacted_in_failed_leg_stderr(self):
        fake_key = 'sk' + '-' + 'abcdefghijklmnop'
        diagnostic = f'DEEPSEEK_API_KEY={fake_key}\nexport MIMO_API_KEY="{fake_key}"\n' \
                     f'Authorization: Bearer {fake_key}\ngh-app-token: 目标仓库不在角色配置范围内\n'
        rc, calls, _, stderr = self.run_main_with_leg_result('gpt-5.6', leg_exit=1, leg_stderr=diagnostic)
        self.assertEqual(rc, 1)
        self.assertNotIn(fake_key, stderr)
        self.assertIn('DEEPSEEK_API_KEY=[redacted]', stderr)
        self.assertIn('Authorization: Bearer [redacted]', stderr)
        self.assertIn('gh-app-token: 目标仓库不在角色配置范围内', stderr)
        self.assertEqual(calls['github_writes'], [])

    def test_partial_view_publishes_partial_completeness(self):
        rc, calls, _, stderr = self.run_main_with_leg_result('gpt-5.6', dry_run=False, view_state='partial')
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(calls['posted_block']['completeness'], 'partial')

    def test_readme_documents_review_pr_network_credentials_and_sandbox(self):
        readme = (ROOT / 'README.md').read_text()
        self.assertIn('bin/review-pr', readme)
        self.assertIn('需要联网、需要读取本机模型凭证', readme)
        self.assertIn('必须在沙箱外运行', readme)
        self.assertIn('跑之前的前提见 `workflow/CLAUDE.md`', readme)

    def git_repo(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        repo = Path(temporary.name)
        def git(*args, text=True):
            return subprocess.run(['git', '-C', str(repo), *args], check=True,
                                  capture_output=True, text=text)
        git('init', '-q')
        git('config', 'user.name', 'Test')
        git('config', 'user.email', 'test@example.invalid')
        return repo, git

    def compose(self, repo, base, head, *, number=17):
        files, diff, changes = self.session.collect_review_diff(repo, base, head)
        pr = {'head': {'sha': head, 'ref': 'feature'}, 'base': {'sha': base, 'ref': 'main'}}
        task = self.review.compose_task(
            repo, number=number, pr=pr, merge_base=base,
            files=files, diff=diff, changes=changes, review_rules='rules\n', risks='无',
            rules_sha='d' * 40, repository='SunJ1ayu/aiwork')
        return files, diff, changes, task

    def assert_one_complete_diff(self, task):
        self.assertNotIn('整文件删除', task)
        self.assertNotIn('不要把', task)
        self.assertNotIn('不含', task)
        self.assertNotIn('git diff ', task)

    def test_incremental_diff_payload_is_identical_to_snapshot(self):
        from _review_scope import Scope
        repo, git = self.git_repo()
        (repo / 'words.txt').write_text('看完整 diff（含删除）merge base → HEAD\n')
        git('add', '.')
        git('commit', '-qm', 'base')
        base = git('rev-parse', 'HEAD').stdout.strip()
        (repo / 'words.txt').write_text('仍看完整 diff；merge base → HEAD 是原文\n')
        git('commit', '-qam', 'change')
        head = git('rev-parse', 'HEAD').stdout.strip()
        files, diff, changes = self.session.collect_review_diff(repo, base, head)
        scope = Scope(files, diff, changes, previous=dict(id=42, value=dict(head_sha=base)),
                      p1=[dict(id='P1-1', location='words.txt:1', problem='check literal text')])
        pr = dict(head=dict(sha=head, ref='topic'), base=dict(sha=base, ref='main'))
        task = self.review.compose_task(repo, number=17, pr=pr, merge_base=base,
            files=files, diff=diff, changes=changes, review_rules='rules', risks='none',
            rules_sha=base, repository='fixture/project', scope=scope)
        payload = task.split('```diff\n', 1)[1].split('\n```', 1)[0]
        self.assertEqual(payload.encode(), diff.encode())
        self.assertEqual(payload.encode(), (repo / self.review.REVIEW_DIFF_PATH).read_bytes())
        self.assertIn('## 新改部分 diff', task)
        self.assertNotIn('## 完整 diff', task)
        # The same mode-specific title must also be correct when the payload is
        # supplied only through the snapshot file, never through text rewriting.
        with patch.object(self.review, 'READER_INLINE_DIFF_BYTES', 1):
            task = self.review.task_text(17, pr, base, files, diff, 'rules', 'none',
                rules_sha=base, repository='fixture/project', changes=changes,
                diff_file=self.review.REVIEW_DIFF_PATH, scope=scope)
        self.assertIn('## 新改部分 diff', task)
        self.assertNotIn('## diff\n', task)
        self.assertNotIn('完整 diff', task)

    def test_small_deletion_is_inlined_for_chat_and_reader(self):
        marker = 'ONLY_IN_DELETED_FILE'
        repo, git = self.git_repo()
        (repo / 'stay.txt').write_text('base\n')
        (repo / 'gone.txt').write_text(marker + '\n')
        git('add', '.')
        git('commit', '-qm', 'add')
        base = git('rev-parse', 'HEAD').stdout.strip()
        (repo / 'stay.txt').write_text('base\nchanged\n')
        git('add', 'stay.txt')
        git('rm', '-q', 'gone.txt')
        git('commit', '-qm', 'edit')
        head = git('rev-parse', 'HEAD').stdout.strip()
        _files, diff, _changes, task = self.compose(repo, base, head, number=3)
        self.assertIn('\n+changed\n', task)
        self.assertIn('\n-' + marker + '\n', task)
        self.assertIn('## 完整 diff（merge base → HEAD）', task)
        self.assertLessEqual(len(diff.encode()), self.review.READER_INLINE_DIFF_BYTES)
        self.assert_one_complete_diff(task)
        self.assertFalse((repo / self.review.REVIEW_DIFF_PATH).exists())

    def test_small_binary_deletion_stays_in_the_diff(self):
        repo, git = self.git_repo()
        (repo / 'a.bin').write_bytes(b'\0AAAAA_SECRET_BYTES\0')
        git('add', '--', 'a.bin')
        git('commit', '-qm', 'add')
        base = git('rev-parse', 'HEAD').stdout.strip()
        git('rm', '-q', '--', 'a.bin')
        git('commit', '-qm', 'delete')
        head = git('rev-parse', 'HEAD').stdout.strip()
        files, _diff, changes, task = self.compose(repo, base, head, number=4)
        self.assertEqual(files, ['a.bin'])
        self.assertEqual([(c.status, c.path, c.added, c.removed) for c in changes],
                         [('D', 'a.bin', None, None)])
        self.assertIn('GIT binary patch', task)
        self.assertIn('"a.bin"', task)
        self.assert_one_complete_diff(task)
        self.assertFalse((repo / self.review.REVIEW_DIFF_PATH).exists())

    def test_git_z_records_keep_status_counts_and_awkward_names(self):
        repo, git = self.git_repo()
        (repo / 'old name.txt').write_text('same\nkeep\n')
        (repo / 'tab\tname.txt').write_text('TAB_BODY\n')
        (repo / 'with space.txt').write_text('SPACE_BODY\nSPACE_BODY\n')
        (repo / '中文.txt').write_text('CJK_BODY\n')
        (repo / 'quote"name.txt').write_text('QUOTE_BODY\n')
        (repo / 'stay.txt').write_text('x\n')
        (repo / 'a.bin').write_bytes(b'\0BIN\0')
        git('add', '-A')
        git('commit', '-qm', 'add')
        base = git('rev-parse', 'HEAD').stdout.strip()
        git('mv', 'old name.txt', 'new name.txt')
        (repo / 'new name.txt').write_text('same\nkept\n')
        (repo / 'stay.txt').write_text('x\ny\n')
        (repo / 'added.txt').write_text('NEW\n')
        for name in ('tab\tname.txt', 'with space.txt', '中文.txt', 'quote"name.txt', 'a.bin'):
            git('rm', '-q', '--', name)
        git('add', '-A')
        git('commit', '-qm', 'edit')
        head = git('rev-parse', 'HEAD').stdout.strip()
        files, _diff, changes, task = self.compose(repo, base, head, number=5)
        got = {(c.status, c.path, c.old_path, c.added, c.removed) for c in changes}
        self.assertEqual(got, {
            ('A', 'added.txt', None, 1, 0),
            ('R', 'new name.txt', 'old name.txt', 1, 1),
            ('M', 'stay.txt', None, 1, 0),
            ('D', 'tab\tname.txt', None, 0, 1),
            ('D', 'with space.txt', None, 0, 2),
            ('D', '中文.txt', None, 0, 1),
            ('D', 'quote"name.txt', None, 0, 1),
            ('D', 'a.bin', None, None, None),
        })
        self.assertIn('new name.txt', files)
        self.assertNotIn('old name.txt', files)
        rename = next(change for change in changes if change.status == 'R')
        self.assertEqual(self.review._change_line(rename),
                         '- R "old name.txt" → "new name.txt" +1 -1\n')
        self.assertIn('\n-QUOTE_BODY\n', task)
        self.assertIn('\n-TAB_BODY\n', task)
        self.assertIn(json.dumps('quote"name.txt', ensure_ascii=False), task)
        self.assertIn(json.dumps('tab\tname.txt', ensure_ascii=False), task)
        self.assert_one_complete_diff(task)

    def test_over_limit_reader_lists_status_and_points_at_snapshot_diff(self):
        bodies = {
            'with space.txt': 'SPACE_BODY\nSPACE_BODY\n',
            'tab\tname.txt': 'TAB_BODY\n',
            '中文.txt': 'CJK_BODY\n',
            'quote"name.txt': 'QUOTE_BODY\n',
        }
        keep_line = 'K' * 80
        repo, git = self.git_repo()
        for name, body in bodies.items():
            (repo / name).write_text(body)
        (repo / 'keep.txt').write_text(keep_line + '\n')
        (repo / 'stay.txt').write_text('base\n')
        git('add', '-A')
        git('commit', '-qm', 'add')
        base = git('rev-parse', 'HEAD').stdout.strip()
        for name in bodies:
            git('rm', '-q', '--', name)
        (repo / 'keep.txt').write_text((keep_line + '\n') * 4000)
        (repo / 'stay.txt').write_text('base\nchanged\n')
        git('add', '-A')
        git('commit', '-qm', 'edit')
        head = git('rev-parse', 'HEAD').stdout.strip()
        _files, diff, changes, task = self.compose(repo, base, head, number=8)
        limit = self.review.READER_INLINE_DIFF_BYTES
        self.assertGreater(len(diff.encode()), limit)
        self.assertLessEqual(len(task.encode()), limit)
        self.assert_one_complete_diff(task)
        self.assertIn(json.dumps(self.review.REVIEW_DIFF_PATH, ensure_ascii=False), task)
        self.assertIn('含删除内容', task)
        self.assertIn('请读取这个文件', task)
        self.assertGreater(
            task.rfind(self.review.CONCLUSION_REQUIREMENT),
            task.find(self.review.REVIEW_DIFF_PATH))
        for change in changes:
            self.assertIn(self.review._change_line(change).rstrip('\n'), task)
        for body in bodies.values():
            self.assertNotIn(body.split('\n', 1)[0], task)
        snapshot = (repo / self.review.REVIEW_DIFF_PATH).read_text(encoding='utf-8')
        self.assertEqual(snapshot, diff)
        self.assertIn('\n+changed\n', snapshot)
        self.assertIn(keep_line, snapshot)
        for body in bodies.values():
            self.assertIn(body.split('\n', 1)[0], snapshot)
        script = '''
set -euo pipefail
. "$1"
review_workspace_prepare "$2" probe
trap 'review_workspace_cleanup || true' EXIT
clone="$(review_workspace_repo)"
grep -q -F -- "$3" "$clone/$4"
'''
        subprocess.run(
            ['bash', '-c', script, 'bash', str(ROOT / 'bin' / '_review-workspace.sh'),
             str(repo), 'SPACE_BODY', self.review.REVIEW_DIFF_PATH],
            check=True)

    def test_pr17_scale_reader_task_stays_within_limit(self):
        line = b'PR17_DELETED_LINE\n'
        count = 8_900_000 // len(line) + 1
        repo, git = self.git_repo()
        (repo / 'gone.txt').write_bytes(line * count)
        (repo / 'stay.txt').write_text('base\n')
        git('add', '-A')
        git('commit', '-qm', 'add')
        base = git('rev-parse', 'HEAD').stdout.strip()
        git('rm', '-q', 'gone.txt')
        (repo / 'stay.txt').write_text('base\nchanged\n')
        git('add', '-A')
        git('commit', '-qm', 'edit')
        head = git('rev-parse', 'HEAD').stdout.strip()
        _files, diff, changes, task = self.compose(repo, base, head, number=17)
        self.assertGreaterEqual(len(diff.encode()), 8_900_000)
        self.assertLessEqual(len(task.encode()), self.review.READER_INLINE_DIFF_BYTES)
        self.assertNotIn('PR17_DELETED_LINE', task)
        self.assert_one_complete_diff(task)
        deletion = next(change for change in changes if change.path == 'gone.txt')
        self.assertEqual((deletion.status, deletion.added, deletion.removed), ('D', 0, count))
        self.assertIn(f'- D {json.dumps("gone.txt")} +0 -{count}', task)
        self.assertIn(f'- M {json.dumps("stay.txt")} +1 -0', task)
        snapshot = (repo / self.review.REVIEW_DIFF_PATH).read_bytes()
        self.assertIn(b'PR17_DELETED_LINE', snapshot)
        self.assertIn(b'\n+changed\n', snapshot)

    def test_review_diff_is_not_written_over_a_real_file_or_an_ignore_rule(self):
        repo, git = self.git_repo()
        (repo / self.review.REVIEW_DIFF_PATH).write_text('KEEP\n')
        git('add', '-A')
        git('commit', '-qm', 'tracked')
        with self.assertRaises(self.review.ReviewError):
            self.review.place_review_diff(repo, 'NEW\n')
        self.assertEqual((repo / self.review.REVIEW_DIFF_PATH).read_text(), 'KEEP\n')
        ignored, git_ignored = self.git_repo()
        (ignored / '.gitignore').write_text(self.review.REVIEW_DIFF_PATH + '\n')
        git_ignored('add', '-A')
        git_ignored('commit', '-qm', 'ignore')
        with self.assertRaises(self.review.ReviewError):
            self.review.place_review_diff(ignored, 'NEW\n')
        self.assertFalse((ignored / self.review.REVIEW_DIFF_PATH).exists())

    def test_review_diff_git_error_removes_the_file(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        repo = Path(temporary.name)
        with self.assertRaises(self.review.ReviewError):
            self.review.place_review_diff(repo, 'NEW\n')
        self.assertFalse((repo / self.review.REVIEW_DIFF_PATH).exists())

    def test_review_diff_is_refused_when_a_tracked_file_is_deleted_from_the_worktree(self):
        repo, git = self.git_repo()
        path = repo / self.review.REVIEW_DIFF_PATH
        path.write_text('KEEP\n')
        git('add', '-A')
        git('commit', '-qm', 'tracked')
        path.unlink()
        with self.assertRaises(self.review.ReviewError):
            self.review.place_review_diff(repo, 'NEW\n')
        self.assertFalse(path.exists())

    def test_task_rules_are_aiwork_main_verbatim_with_commit(self):
        rc, calls, _, stderr = self.run_main_with_leg_result("gpt-5.6", project_rules=True)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(calls["public_reads"], [])
        self.assertEqual(len(calls['source_reads']), 1)
        self.assertIn("SunJ1ayu/aiwork main", calls["task"])
        self.assertIn("REVIEW-RULES.md", calls["task"])
        self.assertIn(calls["source_sha"], calls["task"])
        self.assertIn(calls["rules"], calls["task"])
        self.assertNotIn("PROJECT RULES DECOY", calls["task"])

    def test_project_without_rules_is_reviewed_and_published(self):
        rc, calls, _, stderr = self.run_main_with_leg_result("gpt-5.6", dry_run=False)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(calls["leg_runs"], 1)
        self.assertEqual(calls["github_writes"], ["repos/SunJ1ayu/aiwork/pulls/12/reviews"])

    def test_unreadable_aiwork_rules_never_run_or_publish(self):
        for failure in ("main_unreadable", "rules_unreadable", "invalid_sha",
                        "not_file", "invalid_content", "empty_rules"):
            with self.subTest(failure=failure):
                rc, calls, stdout, stderr = self.run_main_with_leg_result(
                    "gpt-5.6", dry_run=False, source_failure=failure, project_rules=True)
                self.assertEqual(rc, 1)
                self.assertEqual(calls["leg_runs"], 0)
                self.assertEqual(calls["github_writes"], [])
                self.assertEqual(stdout, "")
                self.assertTrue(stderr)
                self.assertTrue(calls["source_reads"])
                self.assertEqual(calls["public_reads"], [])

    def test_modified_local_rules_do_not_change_task(self):
        rc, calls, _, stderr = self.run_main_with_leg_result(
            "gpt-5.6", local_rules="MODIFIED LOCAL REVIEW RULES")
        self.assertEqual(rc, 0, stderr)
        self.assertIn(calls["rules"], calls["task"])
        self.assertNotIn("MODIFIED LOCAL REVIEW RULES", calls["task"])

    def test_task_risks_are_project_main_and_missing_risks_are_none(self):
        for present in (True, False):
            with self.subTest(present=present):
                rc, calls, _, stderr = self.run_main_with_leg_result("gpt-5.6", risks_present=present)
                self.assertEqual(rc, 0, stderr)
                section = calls["task"].split("## 项目 main 的 .aiwork/accepted-risks.md", 1)[1].split("## 改动文件", 1)[0]
                self.assertIn(calls["risks"] if present else "无", section)
                self.assertNotIn("PR RISK DECOY", section)

    def test_repository_routes_reads_snapshot_token_and_publication_together(self):
        target = "SunJ1ayu/aiwork"
        rc, calls, _, stderr = self.run_main_with_leg_result("gpt-5.6", dry_run=False, repository=target)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(calls["github_writes"], [f"repos/{target}/pulls/12/reviews"])
        self.assertEqual(calls["token_command"][1:], ["review", "--repo", target])
        for call in calls["pr_state"]:
            self.assertEqual(call.kwargs["repository"], target)
        self.assertEqual(calls["snapshot"].kwargs["repository"], target)
        self.assertTrue(calls["task"].startswith("# SunJ1ayu/aiwork PR #12"))

    def test_repository_defaults_to_origin(self):
        cases = [
            ("https://github.com/SunJ1ayu/aiwork.git", "SunJ1ayu/aiwork"),
            ("https://github.com/SunJ1ayu/aiwork", "SunJ1ayu/aiwork"),
            ("git@github.com:SunJ1ayu/OpenDesign.git", "SunJ1ayu/OpenDesign"),
            ("ssh://git@github.com/SunJ1ayu/aiwork.git", "SunJ1ayu/aiwork"),
        ]
        for url, expected in cases:
            with self.subTest(url=url), patch.object(self.session, "run", return_value=url + "\n"):
                self.assertEqual(self.review.repository_from_origin(), expected)

    def test_unreadable_origin_requires_explicit_repo(self):
        for url in ("https://gitlab.com/a/b.git", "not a url", ""):
            with self.subTest(url=url), patch.object(self.session, "run", return_value=url + "\n"):
                with self.assertRaisesRegex(self.review.ReviewError, "--repo"):
                    self.review.repository_from_origin()
        with patch.object(self.session, "run", side_effect=self.review.ReviewError("git failed")):
            with self.assertRaisesRegex(self.review.ReviewError, "--repo"):
                self.review.repository_from_origin()

    def test_missing_origin_stops_before_credentials(self):
        with patch("sys.argv", ["review-pr", "12"]), \
                patch.object(self.review, "aiwork_main_commit", return_value="d" * 40), \
                patch.object(self.review, "require_latest_aiwork_main"), \
                patch.object(self.session, "run", side_effect=self.review.ReviewError("git failed")) as run, \
                redirect_stderr(io.StringIO()) as err:
            rc = self.review.main()
        self.assertEqual(rc, 1)
        self.assertIn("--repo", err.getvalue())
        self.assertTrue(all(not str(call.args[0][0]).endswith("gh-app-token") for call in run.call_args_list))

    def test_invalid_repository_is_rejected_before_getting_credentials(self):
        for target in ("../aiwork", "owner/repo/extra", "https://github.com/owner/repo", "owner/repo\nother", "owner/.."):
            with self.subTest(target=target), patch("sys.argv", ["review-pr", "12", "--repo", target]), \
                    patch.object(self.session, "run") as run, redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exit:
                    self.review.main()
                self.assertNotEqual(exit.exception.code, 0)
                run.assert_not_called()

    def test_pr_response_from_another_repository_is_rejected(self):
        pr = {"state": "open", "head": {"sha": "a" * 40, "ref": "f"},
              "base": {"sha": "b" * 40, "ref": "main", "repo": {"full_name": "SunJ1ayu/OpenDesign"}}}
        with patch.object(self.review, "github", return_value=pr) as api:
            with self.assertRaisesRegex(self.review.ReviewError, "repository"):
                self.review.pr_state(FAKE_TOKEN, 12, repository="SunJ1ayu/aiwork")
            self.assertEqual(api.call_args.args[1], "repos/SunJ1ayu/aiwork/pulls/12")

    def test_snapshot_fetches_the_selected_repository_and_its_main(self):
        pr = {"head": {"sha": "a" * 40}, "base": {"sha": "b" * 40}}
        commands = []
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(self.session, "run", side_effect=snapshot_git(commands)):
            _, base, files, diff, changes = self.session.snapshot(FAKE_TOKEN, pr, Path(temporary),
                                                         repository="SunJ1ayu/aiwork")
        fetch = next(command for command in commands if "fetch" in command)
        self.assertIn("https://github.com/SunJ1ayu/aiwork.git", fetch)
        self.assertNotIn("https://github.com/SunJ1ayu/OpenDesign.git", fetch)
        self.assertIn("refs/heads/main:refs/aiwork/main", fetch)
        self.assertEqual((base, files), ("c" * 40, ["src/a.py"]))
        import hashlib
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0].diff_sha256, hashlib.sha256(diff.encode()).hexdigest())

    def test_snapshot_fetch_is_time_bounded_and_stays_on_the_measured_transport(self):
        # 评审机 2026-11-21 实测（issue #193）：同一份快照默认 HTTP/2 十次只成三次、
        # 强制 HTTP/1.1 成八次。单次拉取还要有时限：网络挂死不能把腿无限拖住。
        pr = {"head": {"sha": "a" * 40}, "base": {"sha": "b" * 40}}
        commands = []
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(self.session, "run", side_effect=snapshot_git(commands)):
            self.session.snapshot(FAKE_TOKEN, pr, Path(temporary), repository="SunJ1ayu/aiwork")
        fetch = next(command for command in commands if "fetch" in command)
        self.assertEqual(Path(fetch[0]).name, "aiwork-timeout")
        self.assertEqual(fetch[1:4], ["-k", "1", str(self.session.SNAPSHOT_FETCH_TIMEOUT)])
        self.assertGreater(float(self.session.SNAPSHOT_FETCH_TIMEOUT), 0)
        self.assertIn("http.version=HTTP/1.1", fetch)

    def test_main_commit_remote_read_is_retried(self):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            if len(calls) < 3:
                raise self.review.ReviewError("git ls-remote failed (rc=128): early EOF")
            return "d" * 40 + "\trefs/heads/main\n"

        with patch.object(self.session, "run", side_effect=fake_run), patch("time.sleep"):
            self.assertEqual(self.review.aiwork_main_commit(), "d" * 40)
        self.assertEqual(len(calls), 3)

    def test_low_level_write_does_not_replay_ambiguous_failure(self):
        from unittest.mock import MagicMock
        connection = MagicMock()
        connection.getresponse.side_effect = OSError('EOF')
        with patch.object(self.review.http.client, 'HTTPSConnection', return_value=connection):
            with self.assertRaises(self.review.ReviewError):
                self.review.github(FAKE_TOKEN, 'repos/SunJ1ayu/aiwork/pulls/12/reviews', {'body': 'x'})
        connection.request.assert_called_once()

    def test_cursor_model_is_frozen_for_leg_and_result(self):
        rc, calls, _stdout, stderr = self.run_main_with_leg_result("gpt-5.6")
        self.assertEqual(rc, 0, stderr)
        emit = calls["emit"]
        self.assertEqual(calls["leg_env"]["CURSOR_MODEL"], "gpt-5.6")
        self.assertEqual(emit[emit.index("--expected-model") + 1], "gpt-5.6")
        self.assertEqual(emit[emit.index("--family") + 1], "openai")
        body = calls["posted_body"]
        self.assertIn("**aiwork-review · subcursor · gpt-5.6**", body)
        block = json.loads(body.split("```json\n", 1)[1].split("\n```", 1)[0])
        self.assertEqual((block["model"], block["family"]), ("gpt-5.6", "openai"))

    def test_cursor_result_from_another_model_is_not_published(self):
        rc, _, body, stderr = self.run_main_with_leg_result("claude-4.5-sonnet")
        self.assertEqual(rc, 1)
        self.assertEqual(body, "")
        self.assertIn("does not match selected family", stderr)

    def test_publishing_writes_only_the_review(self):
        # The review itself wakes the gate (the repo's aiwork-review-ping); a second write
        # such as a recheck label is a second doorbell, and its failure would turn a posted
        # review into exit 1. The target is the --repo this test passes explicitly.
        rc, calls, stdout, stderr = self.run_main_with_leg_result("gpt-5.6", dry_run=False)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(calls["github_writes"], ["repos/SunJ1ayu/aiwork/pulls/12/reviews"])
        self.assertEqual(stdout.strip(), "https://github.com/SunJ1ayu/OpenDesign/pull/12#pullrequestreview-1")

    def test_published_block_does_not_claim_changed_files_were_read(self):
        rc, calls, _, stderr = self.run_main_with_leg_result("gpt-5.6", dry_run=False)
        self.assertEqual(rc, 0, stderr)
        self.assertNotIn("files_read", calls["posted_block"])

    def test_missing_report_file_is_not_published(self):
        with tempfile.TemporaryDirectory() as temporary:
            report = Path(temporary) / "report.md"
            with self.assertRaisesRegex(self.review.ReviewError, "did not write the report file"):
                self.session.review_report(report)

    def test_report_file_replaces_undecodable_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            report = Path(temporary) / "report.md"
            report.write_bytes("Findings.\n\nConclusion: PASS\n".encode() + b"\xff")
            text = self.session.review_report(report)
            self.assertIn("Conclusion: PASS", text)
            self.assertIn("\ufffd", text)

    def test_report_file_is_the_published_prose_verbatim(self):
        last = "Findings.\n\nConclusion: PASS"
        with tempfile.TemporaryDirectory() as temporary:
            report = Path(temporary) / "report.md"
            report.write_text(last, encoding="utf-8")
            self.assertEqual(self.session.review_report(report), last)
            body = self.review.build_body(
                "subkimi", "kimi-code/kimi-for-coding", last,
                {"verdict": "PASS", "head_sha": "a" * 40, "model": "kimi-code/kimi-for-coding",
                 "family": "moonshot", "completeness": "complete"},
                notices=["retry 2/2 for subkimi: no_verdict; first failure artifacts preserved"],
            )
            self.assertIn(last, body)
            self.assertLess(body.index("**Execution:**"), body.index(last))
            self.assertNotIn("**Execution:**", last)

    def test_stale_head_is_refused_before_post(self):
        with self.assertRaises(ValueError):
            self.review.check_current_head("a" * 40, {"state": "open", "head": {"sha": "b" * 40}})

    def test_risks_come_from_project_main_even_when_pr_changes_them(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            def git(*args):
                return subprocess.run(["git", "-C", str(repo), *args], check=True,
                                      capture_output=True)
            git("init", "-q")
            git("config", "core.autocrlf", "false")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.com")
            documents = {".aiwork/accepted-risks.md": "# main 风险\r\n业主接受的平台上限。\r\n"}
            (repo / ".aiwork").mkdir()
            for path, trusted in documents.items():
                (repo / path).write_bytes(trusted.encode("utf-8"))
            git("add", ".")
            git("commit", "-qm", "main risks")
            git("update-ref", "refs/aiwork/main", "HEAD")
            for path in documents:
                (repo / path).write_text("PR 自行改写口径和豁免风险", encoding="utf-8")
            git("add", ".")
            git("commit", "-qm", "untrusted PR risks")
            for path, trusted in documents.items():
                self.assertEqual(self.review.main_document(repo, path), trusted)
            git("rm", "-q", ".aiwork/accepted-risks.md")
            git("commit", "-qm", "main without risks")
            git("update-ref", "refs/aiwork/main", "HEAD")
            self.assertEqual(self.review.main_document(repo, ".aiwork/accepted-risks.md", required=False), "无")

    def test_failed_risk_lookup_is_not_treated_as_absence(self):
        with patch.object(self.session, "run", side_effect=self.review.ReviewError("fetch failed")):
            with self.assertRaises(self.review.ReviewError):
                self.review.main_document(Path("unused"), ".aiwork/accepted-risks.md", required=False)

    def test_unreadable_document_is_not_treated_as_absence(self):
        def fake_run(command, **kwargs):
            if "show" in command:
                raise self.review.ReviewError("git failed (rc=128): fatal")
            return "100644 blob " + "a" * 40 + "\tfile"

        with patch.object(self.session, "run", side_effect=fake_run):
            for required in (True, False):
                with self.subTest(required=required), self.assertRaises(self.review.ReviewError):
                    self.review.main_document(Path("unused"), "file", required=required)

    def test_non_regular_document_is_refused(self):
        with patch.object(self.session, "run", return_value="120000 blob " + "a" * 40 + "\tfile"):
            with self.assertRaisesRegex(self.review.ReviewError, "not a regular file"):
                self.review.main_document(Path("unused"), "file", required=False)

    def test_failed_or_incomplete_leg_cannot_publish(self):
        result = {
            "process": {"state": "exited", "exit_code": 0},
            "verdict": "PASS", "failure_kind": "none", "degraded": False,
            "evidence": {"completeness": "complete"},
            "view": {"delivery_state": "complete"},
            "model": {"requested": "gpt-6-sol", "invoked": "gpt-6-sol", "reported": None},
        }
        self.assertEqual(self.review.publishable_model(result), "gpt-6-sol")
        for change in (
            {"process": {"state": "exited", "exit_code": 1}},
            {"verdict": "UNKNOWN"},
            {"failure_kind": "quota"},
            {"evidence": {"completeness": "none"}},
            {"model": {"requested": "gpt-6-sol", "invoked": "gpt-other", "reported": None}},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.review.publishable_model(result | change)

    def git_that_fails_with_secret(self, secret):
        """A git on PATH whose stderr is a credential, so failure text must be redacted."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        fake = Path(directory.name) / 'git'
        fake.write_text('#!/bin/sh\nprintf %s "$AIWORK_TEST_GIT_STDERR" >&2\nexit 1\n', encoding='utf-8')
        fake.chmod(0o755)
        return {
            'PATH': f'{directory.name}{os.pathsep}{os.environ["PATH"]}',
            'AIWORK_TEST_GIT_STDERR': f'GH_TOKEN={secret}\n',
        }

    def test_collect_review_diff_git_failure_is_a_redacted_review_error(self):
        secret = 'ghs' + '_' + 'diffsecret'
        repo, git = self.git_repo()
        (repo / 'a.txt').write_text('a\n')
        git('add', '.')
        git('commit', '-qm', 'add')
        head = git('rev-parse', 'HEAD').stdout.strip()
        with patch.dict(os.environ, self.git_that_fails_with_secret(secret)):
            with self.assertRaises(self.review.ReviewError) as caught:
                self.session.collect_review_diff(repo, '0' * 40, head)
        message = str(caught.exception)
        self.assertIn('git failed', message)
        self.assertNotIn(secret, message)
        self.assertIn('[redacted]', message)

    def test_git_diff_failure_is_archived_without_a_traceback(self):
        secret = 'ghs' + '_' + 'diffsecret'
        repo, git = self.git_repo()
        (repo / 'a.txt').write_text('a\n')
        git('add', '.')
        git('commit', '-qm', 'add')
        head = git('rev-parse', 'HEAD').stdout.strip()
        real_run = self.session.run

        def fake_run(command, **kwargs):
            if Path(command[0]).name == 'gh-app-token':
                return FAKE_TOKEN
            return real_run(command, **kwargs)

        def fail_in_collect(*_args, **_kwargs):
            self.session.collect_review_diff(repo, '0' * 40, head)
            self.fail('git diff failure should have stopped the review')

        pr = {'state': 'open', 'head': {'sha': 'a' * 40, 'ref': 'f'},
              'base': {'sha': 'b' * 40, 'ref': 'main'}}
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            bin_dir = workspace / 'bin'
            bin_dir.mkdir()
            write_platform_probe(bin_dir)
            (bin_dir / 'subcursor').touch()
            config = workspace / 'settings'
            write_settings(config)
            env = self.git_that_fails_with_secret(secret)
            (workspace / 'data').mkdir()
            env.update(CURSOR_MODEL='gpt-5.6', AIWORK_DATA_DIR=str(workspace / 'data'),
                       AIWORK_CONFIG_DIR=str(config))
            with patch('sys.argv', ['review-pr', '12', '--repo', 'SunJ1ayu/aiwork', '--leg', 'subcursor']), \
                    patch.dict(os.environ, env), \
                    patch.object(self.review, 'BIN', bin_dir), \
                    patch.object(self.review, 'aiwork_main_commit', return_value='d' * 40), \
                    patch.object(self.review, 'require_latest_aiwork_main'), \
                    patch.object(self.session, 'run', side_effect=fake_run), \
                    patch.object(self.review, 'pr_state', return_value=pr), \
                    patch.object(self.session, 'snapshot', side_effect=fail_in_collect), \
                    redirect_stdout(stdout), redirect_stderr(stderr):
                rc = self.review.main()
            failures = workspace / 'data/review-failures'
            archives = list(failures.iterdir()) if failures.is_dir() else []
        text = stderr.getvalue()
        self.assertEqual(rc, 1)
        self.assertEqual(stdout.getvalue(), '')
        self.assertNotIn('Traceback', text)
        self.assertNotIn(secret, text)
        self.assertIn('[redacted]', text)
        self.assertIn('failure artifacts kept', text)
        self.assertEqual(len(archives), 1)

    def test_original_error_survives_when_data_dir_disappears_before_the_archive(self):
        repo, git = self.git_repo()
        (repo / 'a.txt').write_text('a\n')
        git('add', '.')
        git('commit', '-qm', 'add')
        head = git('rev-parse', 'HEAD').stdout.strip()
        real_run = self.session.run

        def fake_run(command, **kwargs):
            if Path(command[0]).name == 'gh-app-token':
                return FAKE_TOKEN
            return real_run(command, **kwargs)

        pr = {'state': 'open', 'head': {'sha': 'a' * 40, 'ref': 'f'},
              'base': {'sha': 'b' * 40, 'ref': 'main'}}
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            data = workspace / 'data'
            data.mkdir()
            bin_dir = workspace / 'bin'
            bin_dir.mkdir()
            write_platform_probe(bin_dir)
            (bin_dir / 'subcursor').touch()
            config = workspace / 'settings'
            write_settings(config)

            def fail_in_collect(*_args, **_kwargs):
                shutil.rmtree(data)
                self.session.collect_review_diff(repo, '0' * 40, head)
                self.fail('git diff failure should have stopped the review')

            env = dict(CURSOR_MODEL='gpt-5.6', AIWORK_DATA_DIR=str(data),
                       AIWORK_CONFIG_DIR=str(config))
            with patch('sys.argv', ['review-pr', '12', '--repo', 'SunJ1ayu/aiwork', '--leg', 'subcursor']), \
                    patch.dict(os.environ, env), \
                    patch.object(self.review, 'BIN', bin_dir), \
                    patch.object(self.review, 'aiwork_main_commit', return_value='d' * 40), \
                    patch.object(self.review, 'require_latest_aiwork_main'), \
                    patch.object(self.session, 'run', side_effect=fake_run), \
                    patch.object(self.review, 'pr_state', return_value=pr), \
                    patch.object(self.session, 'snapshot', side_effect=fail_in_collect), \
                    redirect_stdout(stdout), redirect_stderr(stderr):
                rc = self.review.main()
        text = stderr.getvalue()
        self.assertEqual(rc, 1)
        self.assertEqual(stdout.getvalue(), '')
        self.assertNotIn('Traceback', text)
        self.assertIn('git failed', text)
        self.assertIn('失败记录没能写进数据目录', text)

    def test_review_pr_refuses_unless_its_own_checkout_is_clean_latest_main(self):
        # The tool checkout is the tree that contains this review-pr file.
        # The reviewed repository is a different checkout, and it is the cwd.
        for case in ("dirty", "behind", "outside", "current"):
            with self.subTest(case=case):
                rc, calls, stdout, stderr, tool_head, main_sha, reviewed_sha = self.run_from_tool_checkout(case)
                if case == "current":
                    self.assertEqual(rc, 0, stderr)
                    self.assertNotIn("只能从最新 main 的 aiwork 检出跑", stderr)
                    self.assertGreaterEqual(calls["leg_runs"], 1)
                    self.assertEqual(calls["github_writes"], ["repos/Example/other/pulls/12/reviews"])
                    self.assertEqual(calls["head_after"], tool_head)
                else:
                    self.assert_checkout_refused(
                        rc, calls, stdout, stderr, tool_head, reviewed_sha)
                    if case == "dirty":
                        self.assertIn("有未提交的改动", stderr)
                        self.assertNotIn("HEAD 不是 aiwork 的最新 main", stderr)
                    else:
                        self.assertIn("HEAD 不是 aiwork 的最新 main", stderr)
                        self.assertIn(f"当前提交 {tool_head}", stderr)
                        self.assertIn(f"main 的提交 {main_sha}", stderr)
                        self.assertNotIn("有未提交的改动", stderr)

    def test_authoritative_main_and_inherited_git_env_cannot_retarget_the_check(self):
        refused = {}
        for case in ("fork", "git_env", "worktree", "hidden_untracked", "unreadable"):
            with self.subTest(case=case):
                rc, calls, stdout, stderr, tool_head, main_sha, reviewed_sha = (
                    self.run_from_tool_checkout(case))
                self.assert_checkout_refused(
                    rc, calls, stdout, stderr, tool_head, reviewed_sha)
                refused[case] = stderr
                if case in ("fork", "git_env"):
                    self.assertIn("HEAD 不是 aiwork 的最新 main", stderr)
                    self.assertIn(f"当前提交 {tool_head}", stderr)
                    self.assertIn(f"main 的提交 {main_sha}", stderr)
                elif case == "worktree":
                    self.assertIn("git 认出的仓库根目录不是 review-pr 所在的检出", stderr)
                elif case == "hidden_untracked":
                    self.assertIn("有未提交的改动", stderr)
                else:
                    self.assertIn("读不到 aiwork 的 main", stderr)
        reasons = (
            "有未提交的改动",
            "HEAD 不是 aiwork 的最新 main",
            "读不到 aiwork 的 main",
        )
        shown = (
            refused["hidden_untracked"],
            refused["fork"],
            refused["unreadable"],
        )
        for reason, stderr in zip(reasons, shown):
            self.assertIn(reason, stderr)
            for other in reasons:
                if other != reason:
                    self.assertNotIn(other, stderr)

    def assert_checkout_refused(self, rc, calls, stdout, stderr, tool_head, reviewed_sha):
        self.assertNotEqual(rc, 0)
        self.assertEqual(stdout, "")
        self.assertIn("review-pr 只能从最新 main 的 aiwork 检出跑", stderr)
        self.assertNotIn(reviewed_sha, stderr)
        self.assertEqual(calls["leg_runs"], 0)
        self.assertEqual(calls["github_writes"], [])
        self.assertEqual(calls["token_calls"], 0)
        self.assertEqual(calls["head_after"], tool_head)
        self.assertTrue(calls["tree_unchanged"])

    def run_from_tool_checkout(self, case):
        calls = {"github_writes": [], "leg_runs": 0, "token_calls": 0}
        real_subprocess_run = subprocess.run
        real_run = self.session.run
        authority = {"sha": "e" * 40}
        extra_env = {}

        def git(repo, *args, check=True):
            return real_subprocess_run(
                ["git", "-C", str(repo), "-c", "user.email=test@example.com", "-c", "user.name=Test", *args],
                check=check, capture_output=True, text=True)

        def fake_public_read(request, **kwargs):
            self.fail('anonymous source API must not be used')

        def fake_github(token, endpoint, payload=None, **kwargs):
            if payload is not None:
                calls["github_writes"].append(endpoint)
            return {"html_url": "https://github.com/Example/other/pull/12#pullrequestreview-1"}

        def fake_run(command, **kwargs):
            if command[0].endswith("gh-app-token"):
                calls["token_calls"] += 1
                return FAKE_TOKEN
            if command[0] == "git":
                if 'ls-remote' in command:
                    self.assertIn('https://github.com/SunJ1ayu/aiwork.git', command)
                    if case == 'unreadable':
                        raise self.review.ReviewError('git failed: authoritative main is offline')
                    return authority['sha'] + '\trefs/heads/main\n'
                return real_run(command, **kwargs)
            if '--result' in command:
                emitted_artifacts(command, result, 'Finding\nConclusion: PASS')
            return ""

        stdout, stderr = io.StringIO(), io.StringIO()
        previous = Path.cwd()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            tool = root / "tool"
            tool.mkdir()
            shutil.copytree(ROOT / "bin", tool / "bin", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            shutil.copytree(ROOT / "gate", tool / "gate")
            write_platform_probe(tool / "bin")
            shutil.copy2(ROOT / ".gitignore", tool / ".gitignore")
            (tool / 'REVIEW-RULES.md').write_text('rules\n')
            git(tool, "init", "-q", "-b", "main")
            git(tool, "add", "bin", "gate", ".gitignore", 'REVIEW-RULES.md')
            git(tool, "commit", "-qm", "tool")
            bare = root / "origin.git"
            real_subprocess_run(["git", "init", "--bare", "-q", str(bare)], check=True)
            git(tool, "remote", "add", "origin", str(bare))
            git(tool, "push", "-q", "origin", "main")
            if case == "behind":
                git(tool, "commit", "--allow-empty", "-qm", "later")
                git(tool, "push", "-q", "origin", "main")
                git(tool, "reset", "--hard", "HEAD~1")
            elif case == "outside":
                git(tool, "checkout", "-q", "-b", "side")
                git(tool, "commit", "--allow-empty", "-qm", "side")
            elif case == "dirty":
                (tool / "bin" / "subcodex").write_text(
                    (tool / "bin" / "subcodex").read_text(encoding="utf-8") + "\n# dirty\n",
                    encoding="utf-8")
            elif case == "hidden_untracked":
                git(tool, "config", "status.showUntrackedFiles", "no")
                (tool / "sneak").write_text("untracked\n", encoding="utf-8")
            elif case == "worktree":
                other = root / "other"
                shutil.copytree(tool, other, ignore=shutil.ignore_patterns(".git"))
                git(tool, "config", "core.worktree", str(other))
            elif case == "git_env":
                decoy = root / "decoy"
                decoy.mkdir()
                git(decoy, "init", "-q", "-b", "main")
                (decoy / "clean.txt").write_text("clean\n", encoding="utf-8")
                git(decoy, "add", "clean.txt")
                git(decoy, "commit", "-qm", "decoy")
                decoy_bare = root / "decoy.git"
                real_subprocess_run(["git", "init", "--bare", "-q", str(decoy_bare)], check=True)
                git(decoy, "remote", "add", "origin", str(decoy_bare))
                git(decoy, "push", "-q", "origin", "main")
                extra_env["GIT_DIR"] = str(decoy / ".git")
                extra_env["GIT_WORK_TREE"] = str(decoy)
                authority["sha"] = git(decoy, "rev-parse", "HEAD").stdout.strip()
            tool_head = git(tool, "rev-parse", "HEAD").stdout.strip()
            origin_main = git(bare, "rev-parse", "main").stdout.strip()
            if case == "fork":
                authority["sha"] = "e" * 40
            elif case != "git_env":
                authority["sha"] = origin_main
            main_sha = authority["sha"]
            marker = (tool / "bin" / "subcodex").read_bytes()
            reviewed = root / "reviewed"
            reviewed.mkdir()
            git(reviewed, "init", "-q", "-b", "main")
            (reviewed / "other.txt").write_text("other\n", encoding="utf-8")
            git(reviewed, "add", "other.txt")
            git(reviewed, "commit", "-qm", "reviewed")
            reviewed_sha = git(reviewed, "rev-parse", "HEAD").stdout.strip()
            self.assertNotEqual(reviewed_sha, tool_head)
            project = root / "project"
            project.mkdir()
            git(project, "init", "-q")
            (project / ".aiwork").mkdir()
            (project / ".aiwork" / "accepted-risks.md").write_text("risks\n", encoding="utf-8")
            (project / "file").write_text("x\n", encoding="utf-8")
            git(project, "add", ".")
            git(project, "commit", "-qm", "project")
            git(project, "update-ref", "refs/aiwork/main", "HEAD")
            config = root / "settings"
            write_settings(config)
            data = root / "data"
            data.mkdir()
            loader = importlib.machinery.SourceFileLoader(
                "review_pr_tool_checkout", str(tool / "bin" / "review-pr"))
            spec = importlib.util.spec_from_loader(loader.name, loader)
            tool_review = importlib.util.module_from_spec(spec)
            loader.exec_module(tool_review)
            bin_dir = tool / "bin"

            def fake_leg(command, **kwargs):
                if Path(command[0]).name != "subcursor":
                    return real_subprocess_run(command, **kwargs)
                calls["leg_runs"] += 1
                Path(command[3]).write_text("# fake review log\n\nConclusion: PASS\n", encoding="utf-8")
                Path(kwargs["env"]["AIWORK_REVIEW_FACTS_PATH"]).write_text('{"fixture":true}\n', encoding="utf-8")
                return subprocess.CompletedProcess(command, 0, "", "")

            result = {
                "process": {"state": "exited", "exit_code": 0},
                "verdict": "PASS", "failure_kind": "none", "degraded": False,
                "evidence": {"completeness": "complete"},
                "view": {"delivery_state": "complete"},
                "model": {"requested": "gpt-5.6", "invoked": "gpt-5.6", "reported": None},
            }
            pr = {"state": "open", "head": {"sha": "a" * 40, "ref": "f"},
                  "base": {"sha": "b" * 40, "ref": "main"}}
            os.chdir(reviewed)
            try:
                with patch("sys.argv", ["review-pr", "12", "--repo", "Example/other", "--leg", "subcursor"]), \
                        patch.dict(os.environ, {"CURSOR_MODEL": "gpt-5.6", "AIWORK_DATA_DIR": str(data),
                                                "AIWORK_CONFIG_DIR": str(config), **extra_env}), \
                        patch.object(self.session, "run", side_effect=fake_run), \
                        patch("urllib.request.urlopen", side_effect=fake_public_read), \
                        patch.object(tool_review, "github", side_effect=fake_github), \
                        patch.object(tool_review, "pr_state", return_value=pr), \
                        patch.object(self.session, "snapshot", return_value=(
                            project, "c" * 40, ["src/a.py"], "diff", [])), \
                        patch.object(self.session, "load_result", return_value=result), \
                        patch.object(self.session, "review_report", return_value="Finding\nConclusion: PASS"), \
                        patch.object(tool_review.subprocess, "run", side_effect=fake_leg), \
                        redirect_stdout(stdout), redirect_stderr(stderr):
                    rc = tool_review.main()
            finally:
                os.chdir(previous)
                sys.path[:] = [item for item in sys.path if inside(str(root), str(item), literal=False)[0] != 0]
                for name, module in list(sys.modules.items()):
                    file = getattr(module, "__file__", None)
                    if file and inside(str(root), str(file), literal=False)[0] == 0:
                        del sys.modules[name]
            calls["head_after"] = git(tool, "rev-parse", "HEAD").stdout.strip()
            calls["tree_unchanged"] = (tool / "bin" / "subcodex").read_bytes() == marker
        return rc, calls, stdout.getvalue(), stderr.getvalue(), tool_head, main_sha, reviewed_sha


class IncrementalScopeTests(unittest.TestCase):
    def test_main_changes_in_same_file_and_conflict_fallback(self):
        from _review_scope import review_scope
        module = load_script()
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            def git(*args):
                return subprocess.check_output(['git', '-C', directory, *args], text=True).strip()
            def commit(lines):
                (repo / 'shared').write_text('\n'.join(lines) + '\n')
                git('add', '.')
                git('commit', '-qm', 'change')
                return git('rev-parse', 'HEAD')
            git('init', '-q', '-b', 'main')
            git('config', 'user.email', 'test@example.invalid')
            git('config', 'user.name', 'Test')
            lines = [str(i) for i in range(100)]
            base = commit(lines)
            git('checkout', '-qb', 'topic')
            topic = lines.copy(); topic[1] = 'old PR change'
            old = commit(topic)
            git('checkout', '-q', 'main')
            main = lines.copy(); main[90] = 'main-only change'
            new_base = commit(main)
            git('checkout', '-q', 'topic')
            git('merge', '-qm', 'sync', 'main')
            merged = (repo / 'shared').read_text().splitlines(); merged[50] = 'new PR change'
            head = commit(merged)
            pr = dict(head=dict(sha=head), base=dict(sha=new_base))
            files, diff, changes = module._leg_session.collect_review_diff(repo, new_base, head)
            selection = dict(record=dict(id=42, value=dict(head_sha=old)),
                             p1=[dict(id='P1-1', location='shared:2', problem='wrong')])
            scope = review_scope(repo, pr, new_base, files, diff, changes, selection=selection)
            self.assertIsNotNone(scope.previous)
            self.assertIn('+new PR change', scope.diff)
            self.assertNotIn('main-only change', scope.diff)
            # Build a base which conflicts with the previous PR, then resolve it
            # in HEAD. It is unsafe to infer which side introduced that resolution.
            git('checkout', '-q', 'main')
            main[1] = 'conflicting main change'
            conflict_base = commit(main)
            git('checkout', '-q', 'topic')
            merged[1] = 'manual resolution'
            resolved = commit(merged)
            git('merge', '-s', 'ours', '-qm', 'resolved sync', 'main')
            conflict_head = git('rev-parse', 'HEAD')
            pr = dict(head=dict(sha=conflict_head), base=dict(sha=conflict_base))
            files, diff, changes = module._leg_session.collect_review_diff(repo, conflict_base, conflict_head)
            fallback = review_scope(repo, pr, conflict_base, files, diff, changes, selection=selection)
            self.assertIsNone(fallback.previous)
            self.assertEqual(fallback.diff, diff)
            self.assertIn('无法可靠分开', fallback.reason)

    def test_task_round_trip_and_safe_fallbacks(self):
        from _review_scope import review_scope
        module = load_script()
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            def git(*args):
                return subprocess.check_output(['git', '-C', directory, *args], text=True).strip()
            def commit(path, content):
                (repo / path).write_text(content)
                git('add', '.')
                git('commit', '-qm', path)
                return git('rev-parse', 'HEAD')
            git('init', '-q', '-b', 'main')
            git('config', 'user.email', 'test@example.invalid')
            git('config', 'user.name', 'Test')
            base = commit('base', 'base\n')
            git('checkout', '-qb', 'topic')
            old = commit('old-p1', 'broken\n')
            first = dict(head=dict(sha=old, ref='topic'), base=dict(sha=base, ref='main'))
            full_files, full_diff, full_changes = module._leg_session.collect_review_diff(repo, base, old)
            first_scope = review_scope(repo, first, base, full_files, full_diff, full_changes,
                                       selection={'reason': '没有更早的照单修记录'})
            task = module.compose_task(repo, number=12, pr=first, merge_base=base,
                files=full_files, diff=full_diff, changes=full_changes, review_rules='rules',
                risks='none', rules_sha=base, repository='fixture/project', scope=first_scope)
            self.assertIn('完整评审', task)
            # Advance main independently, then merge it into this PR.
            git('checkout', '-q', 'main')
            new_base = commit('main-only', 'not a PR change\n')
            git('checkout', '-q', 'topic')
            git('merge', '-qm', 'sync main', 'main')
            head = commit('new-change', 'new PR change\n')
            pr = dict(head=dict(sha=head, ref='topic'), base=dict(sha=new_base, ref='main'))
            files, diff, changes = module._leg_session.collect_review_diff(repo, new_base, head)
            selection = dict(record=dict(id=42, value=dict(head_sha=old)),
                             p1=[dict(id='P1-1', location='old-p1:1', problem='still broken')])
            scope = review_scope(repo, pr, new_base, files, diff, changes, selection=selection)
            task = module.compose_task(repo, number=12, pr=pr, merge_base=new_base,
                files=files, diff=diff, changes=changes, review_rules='rules', risks='none',
                rules_sha=base, repository='fixture/project', scope=scope)
            self.assertIn('增量复审', task)
            for value in (old, head, '#42', 'old-p1:1', 'still broken', '+new PR change'):
                self.assertIn(value, task)
            self.assertNotIn('+broken', task)
            self.assertNotIn('main-only', task)
            # The old, unfixed cause is outside the incremental view, but publication
            # must still check it against the complete PR diff.
            finding = dict(severity='P1', location=dict(path='old-p1', line_start=1, line_end=1),
                           trigger='read file', rule='wrong result',
                           cause=dict(kind='added_file', path='old-p1'))
            report = 'Conclusion: BLOCK\n```aiwork-findings\n' + json.dumps(
                dict(version=1, findings=[finding])) + '\n```'
            self.assertEqual(module.filter_report(report, 'BLOCK', diff, changes)[1], 'BLOCK')
            self.assertEqual(module.filter_report(report, 'BLOCK', scope.diff, scope.changes)[1], 'PASS')
            # A force-pushed-away head cannot bound an incremental review.
            bad = dict(selection, record=dict(id=42, value=dict(head_sha='f' * 40)))
            fallback = review_scope(repo, pr, new_base, files, diff, changes, selection=bad)
            self.assertIsNone(fallback.previous)
            self.assertTrue(fallback.reason)

class FallbackTaskTests(unittest.TestCase):
    def test_real_git_repair_incremental_then_complete_fallback(self):
        from _review_scope import review_scope
        module=load_script()
        with tempfile.TemporaryDirectory() as directory:
            repo=Path(directory)
            def git(*args):
                return subprocess.check_output(['git','-C',directory,*args],text=True).strip()
            git('init','-q','-b','main');git('config','user.email','test@example.invalid');git('config','user.name','Fixture')
            git('commit','--allow-empty','-qm','base');base=git('rev-parse','HEAD')
            (repo/'code.py').write_text('old issue\n');git('add','.');git('commit','-qm','first round');old=git('rev-parse','HEAD')
            (repo/'code.py').write_text('fixed\n');git('commit','-qam','repair');head=git('rev-parse','HEAD')
            files,diff,changes=module._leg_session.collect_review_diff(repo,base,head)
            selection=dict(record=dict(id=42,value=dict(head_sha=old)),p1=[dict(id='p1',location='code.py:1',problem='old issue')])
            pr=dict(head=dict(sha=head,ref='topic'),base=dict(sha=base,ref='main'))
            incremental=review_scope(repo,pr,base,files,diff,changes,selection=selection)
            self.assertIsNotNone(incremental.previous)
            fallback=review_scope(repo,pr,base,files,diff,changes,selection=dict(selection,fallback=True))
            task=module.compose_task(repo,number=1,pr=pr,merge_base=base,files=files,diff=diff,changes=changes,
                review_rules='rules',risks='none',rules_sha='a'*40,repository='example/repo',scope=fallback)
            self.assertIsNone(fallback.previous)
            self.assertEqual(fallback.diff,diff)
            for text in ['兜底全审','完整 diff','+fixed','上一轮汇总的 P1','interaction','regression','introduced']:
                self.assertIn(text,task)
            # The publisher, rather than the model, marks the purpose consumed by the gate.
            block=dict(verdict='PASS',head_sha=head,model='test',family='fixture',completeness='complete',purpose='fallback')
            body=module.build_body('fixture','test','Conclusion: PASS',block)
            script="import {parseReviewBlock} from './gate/decide.mjs';let s='';for await(const c of process.stdin)s+=c;console.log(JSON.stringify(parseReviewBlock(s)));"
            parsed=json.loads(subprocess.check_output(['node','--input-type=module','-e',script],input=body,text=True,cwd=Path(__file__).resolve().parents[1]))
            self.assertTrue(parsed['ok']);self.assertEqual(parsed['value']['purpose'],block['purpose'])


if __name__ == "__main__":
    unittest.main()
