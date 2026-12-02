"""Task selection and tool-free model comparisons through the real CLI/HTTP path."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _no_egress  # noqa: E402,F401

import copy
import http.server
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / 'bin/task-run'


class TaskTypes(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.requests = []
        requests = self.requests

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(inner):
                data = json.loads(inner.rfile.read(int(inner.headers['Content-Length'])))
                requests.append(data)
                answer = '4' if data['model'] != 'wrong' else '5'
                if data['model'] == 'broken':
                    inner.send_response(500)
                    inner.end_headers()
                    inner.wfile.write(b'PRIVATE diagnostic must not escape')
                    return
                body = json.dumps({'choices': [{'finish_reason': 'stop',
                    'message': {'content': answer}}]}).encode()
                inner.send_response(200)
                inner.end_headers()
                inner.wfile.write(body)

            def log_message(inner, *_):
                pass

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(self.server.server_close)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.shutdown)
        self.suite = self.write('suite.json', {'version': 1, 'cases': [
            {'id': 'arithmetic', 'prompt': 'Only give the answer: 2 + 2.', 'expected': '4'}],
            'parameters': {'temperature': 0, 'max_tokens': 32}})
        self.settings = self.write('models.json', {'models': {'first': {
            'endpoint': f'http://127.0.0.1:{self.server.server_port}/chat',
            'model': 'correct', 'token_env': 'TASK_TEST_TOKEN'}}, 'timeout_seconds': 3})
        self.env = dict(os.environ, TASK_TEST_TOKEN='fixture-only',
                        AIWORK_DATA_DIR=str(self.folder))

    def write(self, name, data):
        file = self.folder / name
        file.write_text(json.dumps(data))
        file.chmod(0o600)
        return file

    def run_cli(self, *args):
        return subprocess.run([str(ENTRY), *map(str, args)], env=self.env,
                              text=True, capture_output=True, timeout=15, cwd=self.folder)

    def assert_input_refused(self, result, previous_records=()):
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.requests)
        self.assertEqual(set((self.folder / 'tasks').glob('*/result.json')), set(previous_records))
        planned = self.run_cli('plan', '--type', 'model-evaluation')
        self.assertEqual(planned.returncode, 0, planned.stderr)
        stop = json.loads(planned.stdout)['stop']
        self.assertIn('输入校验失败', stop)
        self.assertIn('不留记录', stop)
        self.assertIn('不发请求', stop)

    def evaluate(self, model='first', *extra):
        result = self.run_cli('evaluate', '--settings', self.settings,
                              '--suite', self.suite, '--model', model, *extra)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        receipt = json.loads(result.stdout)
        artifact = Path(receipt['result'])
        return artifact, json.loads(artifact.read_text())

    def test_type_selection_keeps_pr_requirements_and_omits_them_for_evaluation(self):
        for name, required in [('pull-request', {'pull-request', 'ci', 'review', 'merge'}),
                               ('model-evaluation', {'evaluate', 'compare', 'summary'})]:
            with self.subTest(name=name):
                result = self.run_cli('plan', '--type', name)
                self.assertEqual(result.returncode, 0, result.stderr)
                plan = json.loads(result.stdout)
                self.assertEqual(plan['id'], name)
                self.assertTrue(required <= set(plan['stages']))
                if name == 'model-evaluation':
                    self.assertTrue({'pull-request', 'ci', 'merge'}.isdisjoint(plan['stages']))
                    self.assertIsNone(plan['review'])

    def test_existing_trusted_label_dispatch_carries_type_text(self):
        sys.path.insert(0, str(ROOT / 'bin'))
        import _label_dispatch as dispatch
        for task_type in ('pull-request', 'model-evaluation'):
            issue = {'number': 17, 'state': 'open', 'labels': [{'name': 'aiwork:task:openai'}],
                     'body': '## 任务单\n类型 `' + task_type + '`（任务类型定义 `version` 1）'}
            project = {'repo': 'example/project', 'owner': 'owner', 'bot': 'summary',
                       'rule': 'legacy', 'builder_rules': {'openai': 'executor'}}
            event = {'id': 1, 'event': 'labeled', 'actor': {'login': 'owner'},
                     'label': {'name': 'aiwork:task:openai'}}
            row = {'issue': issue, 'project': project, 'events': [event]}
            state = {'version': 2, 'sent': [], 'active': {}, 'pending': {}, 'stopped': []}
            selected = dispatch.plan([row], state, set(), set())['candidate']
            self.assertEqual(selected['issue']['body'], issue['body'])
            self.assertEqual(dispatch.label_route(project, event['label']['name']), 'executor')
            event['actor']['login'] = 'outsider'
            self.assertIsNone(dispatch.plan([row], state, set(), set())['candidate'])

    def test_project_can_add_a_type_using_configuration_only(self):
        spec = json.loads((ROOT / 'workflow/task-types.json').read_text())
        spec['types']['inspect'] = copy.deepcopy(spec['types']['model-evaluation'])
        spec['types']['inspect']['stages'] = ['inspect', 'summary']
        spec['types']['inspect']['participants'] = {'executor': 'builder', 'subject': 'none'}
        file = self.write('types.json', spec)
        result = self.run_cli('plan', '--types', file, '--type', 'inspect')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['stages'], ['inspect', 'summary'])
        self.assertNotEqual(self.run_cli('plan', '--type', 'missing').returncode, 0)

    def test_same_prompts_scoring_and_no_context_or_tools_for_each_model(self):
        first_path, first = self.evaluate()
        settings = json.loads(self.settings.read_text())
        settings['models']['second'] = dict(settings['models']['first'], model='wrong')
        self.write(self.settings.name, settings)  # Only one new model entry.
        _, second = self.evaluate('second', '--baseline', first_path)
        self.assertEqual(first['score'], 1)
        self.assertEqual(second['score'], 0)
        self.assertEqual(second['comparisons'][0]['score'], 1)
        self.assertEqual(first['suite_digest'], second['suite_digest'])
        self.assertEqual([x['messages'] for x in self.requests], [
            [{'role': 'user', 'content': 'Only give the answer: 2 + 2.'}]] * 2)
        self.assertEqual([{k: v for k, v in x.items() if k != 'model'}
                          for x in self.requests[:1]],
                         [{k: v for k, v in x.items() if k != 'model'}
                          for x in self.requests[1:]])
        self.assertNotIn('expected', json.dumps(self.requests))
        self.assertNotIn('fixture-only', first_path.read_text())
        self.assertEqual(first_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(first_path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(first['status'], 'complete')
        self.assertEqual(len(list((self.folder / 'tasks').iterdir())), 2)

    def test_each_case_is_an_independent_request(self):
        suite = json.loads(self.suite.read_text())
        suite['cases'].append({'id': 'next', 'prompt': 'Return four.', 'expected': '4'})
        self.write(self.suite.name, suite)
        _, result = self.evaluate()
        self.assertEqual(result['score'], 2)
        self.assertEqual([len(x['messages']) for x in self.requests], [1, 1])

    def test_incompatible_or_forged_baselines_rejected_before_calling_model(self):
        first_path, first = self.evaluate()
        self.requests.clear()
        for change in ({'suite_digest': 'different'}, {'score': 99}, {'status': 'incomplete'},
                       {'cases': []}, {'scorer': 'other'}):
            with self.subTest(change=change):
                bad = self.write('bad.json', dict(first, **change))
                result = self.run_cli('evaluate', '--settings', self.settings,
                    '--suite', self.suite, '--model', 'first', '--baseline', bad)
                self.assert_input_refused(result, [first_path])

    def test_multi_case_baseline_can_exceed_the_single_response_limit(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader('task_run', str(ENTRY))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        sys.path.insert(0, str(ROOT / 'bin'))
        loader.exec_module(module)
        suite = json.loads(self.suite.read_text())
        suite['cases'] = [dict(suite['cases'][0], id=str(i)) for i in range(6)]
        record = {'version': 1, 'status': 'complete', 'suite_digest': module.digest(suite),
                  'scorer': module.SCORER, 'model': 'fixture', 'model_digest': 'fixture',
                  'score': 0, 'cases': [{'id': str(i), 'output': 'x' * 400000, 'score': 0}
                                       for i in range(6)]}
        baseline = self.write('large-result.json', record)
        self.assertGreater(baseline.stat().st_size, module.LIMIT)
        result = module.baselines([baseline], suite, module.digest(suite))
        self.assertEqual(result[0]['score'], 0)

    def test_errors_leave_incomplete_evidence_without_private_diagnostics(self):
        data = json.loads(self.settings.read_text())
        data['models']['first']['model'] = 'broken'
        self.write(self.settings.name, data)
        result = self.run_cli('evaluate', '--settings', self.settings,
                             '--suite', self.suite, '--model', 'first')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('PRIVATE', result.stdout + result.stderr)
        artifacts = list((self.folder / 'tasks').glob('*/result.json'))
        self.assertEqual(len(artifacts), 1)
        self.assertEqual(json.loads(artifacts[0].read_text())['status'], 'incomplete')
        self.assertNotIn('PRIVATE', artifacts[0].read_text())
        planned = self.run_cli('plan', '--type', 'model-evaluation')
        self.assertIn('调用或评分失败', json.loads(planned.stdout)['stop'])
        self.assertIn('未完成记录', json.loads(planned.stdout)['stop'])

    def test_unsafe_settings_or_missing_credentials_never_make_requests(self):
        for mutation in ('permissions', 'credentials', 'endpoint', 'model'):
            with self.subTest(mutation=mutation):
                settings = json.loads(self.settings.read_text())
                if mutation == 'endpoint':
                    settings['models']['first']['endpoint'] = 'http://example.invalid/chat'
                if mutation == 'model':
                    settings['models']['first']['model'] = ''
                if mutation == 'credentials':
                    settings['models']['first']['token_env'] = 'MISSING_TASK_TEST_TOKEN'
                file = self.write('unsafe.json', settings)
                if mutation == 'permissions':
                    file.chmod(0o644)
                result = self.run_cli('evaluate', '--settings', file,
                                     '--suite', self.suite, '--model', 'first')
                self.assert_input_refused(result)

    def test_bad_suite_input_is_refused_without_run_record(self):
        self.suite.write_text('{invalid JSON')
        result = self.run_cli('evaluate', '--settings', self.settings,
                             '--suite', self.suite, '--model', 'first')
        self.assert_input_refused(result)


if __name__ == '__main__':
    unittest.main()
