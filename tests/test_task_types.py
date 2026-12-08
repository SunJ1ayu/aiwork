"""Task selection and tool-free model comparisons through the real CLI/HTTP path."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _no_egress  # noqa: E402,F401

import copy
import hashlib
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

    def write_manifest(self, mutate=None):
        # A manifest registers exactly what the writer may see: one staging
        # directory, the listed files and the digests the ticket registered.
        # Each call stages into a fresh directory so one case cannot leave a
        # link or an unregistered file behind for the next one.
        root = Path(tempfile.mkdtemp(prefix='materials-', dir=self.folder))
        self.materials = {'outline.md': 'A tiny outline of the answer.\n',
                          'notes.md': 'Add the two numbers.\n'}
        files = []
        for name, content in self.materials.items():
            (root / name).write_text(content)
            files.append({'path': name, 'sha256': hashlib.sha256(content.encode()).hexdigest()})
        manifest = {'version': 1, 'instruction': 'Write the short answer.',
                    'root': str(root), 'files': files,
                    'parameters': {'temperature': 0, 'max_tokens': 32}}
        if mutate:
            mutate(root, manifest)
        return self.write('manifest.json', manifest), manifest

    def assert_write_refused(self, manifest, reason, settings=None):
        result = self.run_cli('write', '--settings', settings or self.settings,
                              '--manifest', manifest, '--model', 'first')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(reason, result.stderr)
        self.assertFalse(self.requests)
        self.assertFalse(list((self.folder / 'tasks').glob('*/result.json')))
        planned = self.run_cli('plan', '--type', 'isolated-writing')
        self.assertEqual(planned.returncode, 0, planned.stderr)
        stop = json.loads(planned.stdout)['stop']
        self.assertIn('不发请求', stop)
        self.assertIn('不留记录', stop)

    def test_type_selection_keeps_pr_requirements_only_for_pull_requests(self):
        for name, required in [('pull-request', {'pull-request', 'ci', 'review', 'merge'}),
                               ('model-evaluation', {'evaluate', 'compare', 'summary'}),
                               ('isolated-writing', {'write', 'summary'})]:
            with self.subTest(name=name):
                result = self.run_cli('plan', '--type', name)
                self.assertEqual(result.returncode, 0, result.stderr)
                plan = json.loads(result.stdout)
                self.assertEqual(plan['id'], name)
                self.assertTrue(required <= set(plan['stages']))
                if name != 'pull-request':
                    self.assertTrue({'pull-request', 'ci', 'merge'}.isdisjoint(plan['stages']))
                    self.assertIsNone(plan['review'])

    def test_existing_trusted_label_dispatch_carries_type_text(self):
        sys.path.insert(0, str(ROOT / 'bin'))
        import _label_dispatch as dispatch
        for task_type in ('pull-request', 'model-evaluation', 'isolated-writing'):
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

    def test_writing_sends_only_registered_contents_and_instruction(self):
        path, manifest = self.write_manifest()
        (self.folder / 'outside-secret.md').write_text('OUTSIDE-CONTENT must never be sent\n')
        result = self.run_cli('write', '--settings', self.settings,
                              '--manifest', path, '--model', 'first')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        receipt = json.loads(result.stdout)
        artifact = Path(receipt['result'])
        record = json.loads(artifact.read_text())
        self.assertEqual(record['status'], 'complete')
        self.assertEqual(record['output'], '4')
        self.assertEqual(record['files'], manifest['files'])
        self.assertEqual(len(self.requests), 1)
        body = self.requests[0]
        self.assertEqual(sorted(body), ['max_tokens', 'messages', 'model', 'temperature'])
        self.assertEqual([message['role'] for message in body['messages']], ['user'])
        content = body['messages'][0]['content']
        self.assertIn(manifest['instruction'], content)
        for text in self.materials.values():
            self.assertIn(text, content)
        sent = json.dumps(self.requests)
        self.assertNotIn('OUTSIDE-CONTENT', sent)
        for entry in manifest['files']:
            self.assertNotIn(entry['sha256'], sent)
        self.assertTrue(artifact.parent.name.startswith('isolated-writing-'))
        self.assertEqual(artifact.parent.parent, self.folder / 'tasks')
        self.assertEqual(len(list((self.folder / 'tasks').iterdir())), 1)

    def test_writing_request_carries_no_registered_paths(self):
        # Registered paths can carry source titles the writer must not see,
        # so the request marks materials by manifest order, never by name.
        path, manifest = self.write_manifest()
        result = self.run_cli('write', '--settings', self.settings,
                              '--manifest', path, '--model', 'first')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        content = self.requests[0]['messages'][0]['content']
        sent = json.dumps(self.requests)
        for entry in manifest['files']:
            self.assertNotIn(entry['path'], sent)
        positions = [content.index(self.materials[entry['path']])
                     for entry in manifest['files']]
        self.assertEqual(positions, sorted(positions))

    def test_run_record_lifecycle_is_one_definition_for_both_commands(self):
        # A copied run-record lifecycle drifts as soon as one side changes
        # alone (REVIEW-RULES 第二节第 1 条「屎山」): the folder, the incomplete
        # record, the failure kind and the receipt come from one definition.
        data = json.loads(self.settings.read_text())
        data['models']['first']['model'] = 'broken'
        self.write(self.settings.name, data)
        path, manifest = self.write_manifest()
        records = {}
        for command, extra in (('evaluate', ['--suite', self.suite]),
                               ('write', ['--manifest', path])):
            result = self.run_cli(command, '--settings', self.settings,
                                  '--model', 'first', *extra)
            self.assertNotEqual(result.returncode, 0)
            receipt = json.loads(result.stdout)
            self.assertEqual(sorted(receipt), ['result', 'status'])
            artifact = Path(receipt['result'])
            self.assertEqual(artifact.parent.parent, self.folder / 'tasks')
            records[command] = json.loads(artifact.read_text())
        self.assertEqual(set(records['evaluate']) & set(records['write']),
                         {'version', 'status', 'model', 'model_digest', 'failure'})
        for record in records.values():
            self.assertEqual(record['version'], 1)
            self.assertEqual(record['status'], 'incomplete')
            self.assertIsInstance(record['failure'], str)
        self.assertEqual(records['evaluate']['failure'], records['write']['failure'])
        self.assertEqual(records['evaluate']['cases'], [])
        self.assertEqual(records['write']['files'], manifest['files'])

    def test_writing_refuses_files_outside_the_manifest(self):
        path, _ = self.write_manifest(
            lambda root, manifest: (root / 'extra.md').write_text('unregistered'))
        self.assert_write_refused(path, 'manifest_extra_file')

    def test_writing_refuses_symlinks(self):
        def swap(root, manifest):
            (root / 'outline.md').unlink()
            (root / 'outline.md').symlink_to(root / 'notes.md')
        path, _ = self.write_manifest(swap)
        self.assert_write_refused(path, 'manifest_link_refused')

    def test_writing_refuses_paths_outside_the_manifest_directory(self):
        def escape(root, manifest):
            (self.folder / 'escape.md').write_text('escaped material\n')
            manifest['files'][0] = {'path': '../escape.md', 'sha256':
                hashlib.sha256(b'escaped material\n').hexdigest()}
        def absolute(root, manifest):
            manifest['files'][0] = {'path': str(self.folder / 'escape.md'), 'sha256':
                hashlib.sha256(b'escaped material\n').hexdigest()}
        for mutate in (escape, absolute):
            with self.subTest(mutate=mutate.__name__):
                path, _ = self.write_manifest(mutate)
                self.assert_write_refused(path, 'manifest_path_outside_root')

    def test_writing_refuses_content_that_differs_from_the_registered_digest(self):
        def tamper(root, manifest):
            (root / 'notes.md').write_text('tampered content\n')
        path, _ = self.write_manifest(tamper)
        self.assert_write_refused(path, 'manifest_digest_mismatch')

    def test_writing_refuses_registered_files_missing_from_the_manifest_directory(self):
        def drop(root, manifest):
            (root / 'notes.md').unlink()
        path, _ = self.write_manifest(drop)
        self.assert_write_refused(path, 'material_missing')

    def test_writing_refuses_remaining_unsafe_manifest_shapes(self):
        def root_link(root, manifest):
            real = root.parent / 'real-materials'
            root.rename(real)
            root.symlink_to(real, target_is_directory=True)
        def nested_link(root, manifest):
            (root / 'inner').mkdir()
            (root / 'inner' / 'link.md').symlink_to(root / 'notes.md')
        def special_file(root, manifest):
            os.mkfifo(str(root / 'pipe'))
        def not_text(root, manifest):
            data = b'\xff\xfe not utf-8 \n'
            (root / 'notes.md').write_bytes(data)
            manifest['files'][1]['sha256'] = hashlib.sha256(data).hexdigest()
        def too_large(root, manifest):
            data = b'x' * (2 * 1024 * 1024 + 1)
            (root / 'notes.md').write_bytes(data)
            manifest['files'][1]['sha256'] = hashlib.sha256(data).hexdigest()
        def duplicate(root, manifest):
            manifest['files'].append(dict(manifest['files'][0]))
        cases = [(root_link, 'manifest_root_invalid'),
                 (nested_link, 'manifest_link_refused'),
                 (special_file, 'manifest_special_file_refused'),
                 (not_text, 'material_not_text'),
                 (too_large, 'material_too_large'),
                 (duplicate, 'duplicate_manifest_entry')]
        for mutate, reason in cases:
            with self.subTest(mutate=mutate.__name__):
                path, _ = self.write_manifest(mutate)
                self.assert_write_refused(path, reason)

    def test_writing_refuses_unsafe_settings_or_missing_credentials(self):
        path, _ = self.write_manifest()
        for mutation in ('permissions', 'credentials'):
            with self.subTest(mutation=mutation):
                settings = json.loads(self.settings.read_text())
                reason = 'settings_must_be_owned_private_file'
                if mutation == 'credentials':
                    settings['models']['first']['token_env'] = 'MISSING_TASK_TEST_TOKEN'
                    reason = 'missing_or_invalid_credential'
                file = self.write('write-unsafe.json', settings)
                if mutation == 'permissions':
                    file.chmod(0o644)
                self.assert_write_refused(path, reason, file)

    def test_writing_errors_leave_incomplete_record_without_private_diagnostics(self):
        data = json.loads(self.settings.read_text())
        data['models']['first']['model'] = 'broken'
        self.write(self.settings.name, data)
        path, _ = self.write_manifest()
        result = self.run_cli('write', '--settings', self.settings,
                              '--manifest', path, '--model', 'first')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('PRIVATE', result.stdout + result.stderr)
        artifacts = list((self.folder / 'tasks').glob('*/result.json'))
        self.assertEqual(len(artifacts), 1)
        record = json.loads(artifacts[0].read_text())
        self.assertEqual(record['status'], 'incomplete')
        self.assertIn('failure', record)
        self.assertNotIn('PRIVATE', artifacts[0].read_text())

    def test_writing_task_declaration_admitted_with_writer_role(self):
        sys.path.insert(0, str(ROOT / 'bin'))
        from _task_admission import declaration, task_type
        policy = {'owner': 'owner'}
        ticket = {'id': 1, 'user': {'login': 'owner'}, 'editors': ['owner'], 'body':
                  '## 任务单\n类型 `isolated-writing`（任务类型定义 `version` 1）'}
        name, version = declaration([[ticket]], policy)
        self.assertEqual((name, version), ('isolated-writing', 1))
        selected = task_type(json.loads((ROOT / 'workflow/task-types.json').read_text()),
                             name, version)
        self.assertEqual(selected['participants'], {'executor': 'writer', 'subject': 'none'})


if __name__ == '__main__':
    unittest.main()
