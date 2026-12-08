"""Admission and durable-delivery regressions for the label source."""
import copy
import importlib.util
import json
from pathlib import Path
import re
import sys
import os
import subprocess
import fcntl
import sqlite3
from unittest.mock import patch
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parent))
import _no_egress  # noqa: E402,F401

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'bin'))
spec = importlib.util.spec_from_file_location('dispatch', ROOT/'bin/_label_dispatch.py')
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)

TASK,FIX = 'aiwork:task', 'aiwork:fix'
PROJECT = {'repo':'example/project','owner':'owner','bot':'builder','rule':'legacy'}
def event(i, action='labeled', actor='owner', label=TASK):
    return {'id':i,'event':action,'actor':{'login':actor},'label':{'name':label}}
def item(n, events, labels=(TASK,), state='open', repo='example/project'):
    return {'project':dict(PROJECT,repo=repo), 'issue':{'number':n,'state':state,
        'labels':[{'name':x} for x in labels]}, 'events':events}
def state():
    # Existing persisted states must remain readable after upgrading.
    return {'sent':[], 'active':None, 'cutoffs':{}, 'stopped':[]}

class TaskSafety(unittest.TestCase):
    def test_post_refuses_a_task_without_trusted_type_before_writing(self):
        backend = d.Backend({})
        backend.pages = lambda *a: []
        backend.content = lambda *a: {'owner': 'owner', 'modification_rounds': {'summary_account': 'builder'}}
        backend.api = lambda *a: {'number': 1, 'body': '', 'user': {'login': 'owner'}}
        backend.editors = lambda *a: {('body', 0): []}
        with patch.object(d, 'command') as command:
            with self.assertRaisesRegex(ValueError, 'task_'):
                backend.post(self_candidate())
            command.assert_not_called()

    def test_candidate_role_must_use_builtin_tool_free_evaluation(self):
        from _task_admission import task_type
        config = json.loads((ROOT/'workflow/task-types.json').read_text())
        config['types']['pull-request']['participants'] = {
            'executor': 'builder', 'subject': 'candidate'}
        with self.assertRaisesRegex(ValueError, 'candidate_requires_tool_free_evaluation'):
            task_type(config, 'pull-request', 1)

    def test_scope_refuses_access_unknown_and_all_installations(self):
        from _task_admission import installation_safe
        good = {'login': 'example[bot]', 'repository_selection': 'selected',
                'repository_ids': [11, 12], 'total_count': 2}
        installation_safe(good, 'example[bot]', 99)
        for changes in ({'repository_ids': [11, 99]}, {'repository_selection': 'all'},
                        {'total_count': 3}, {'login': 'other[bot]'},
                        {'repository_ids': [11, 11]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                installation_safe(dict(good, **changes), 'example[bot]', 99)

    def test_declaration_trust_latest_and_conflicts(self):
        from _task_admission import declaration
        policy = {'owner': 'owner', 'modification_rounds': {'summary_account': 'summary'}}
        def ticket(i, kind='pull-request', login='summary', tail=''):
            return {'id': i, 'user': {'login': login}, 'editors': [login.lower()], 'body':
                '## 任务单\n类型 `' + kind + '`（[任务类型定义](https://example.invalid) `version` 1）。' + tail}
        self.assertEqual(declaration([[ticket(1), ticket(2, login='outsider')]], policy), ('pull-request', 1))
        for carriers in ([[]], [[ticket(1), dict(ticket(2), body='## 修改单\n无类型')]],
                         [[ticket(1)], [ticket(2, 'model-evaluation')]],
                         [[ticket(1, tail=' 类型 `model-evaluation` `version` 1')]]):
            with self.subTest(carriers=carriers), self.assertRaises(ValueError):
                declaration(carriers, policy)

    def test_owner_only_policy_accepts_declaration(self):
        from _task_admission import declaration
        ticket = {'id': 1, 'user': {'login': 'owner'}, 'editors': ['owner'], 'body':
                  '## 任务单\n类型 `pull-request` `version` 1'}
        self.assertEqual(declaration([[ticket]], {'owner': 'owner'}), ('pull-request', 1))

    def test_wrapped_declaration_stays_within_one_paragraph(self):
        from _task_admission import declaration
        policy = {'owner': 'owner', 'modification_rounds': {'summary_account': 'summary'}}
        ticket = {'id': 1, 'user': {'login': 'owner'}, 'editors': ['owner'], 'body':
                  '## 任务单\n类型 `pull-request`\n（任务类型定义 `version` 1）'}
        self.assertEqual(declaration([[ticket]], policy), ('pull-request', 1))
        for separator in ('\n\n', '\n## 另一节\n'):
            split = dict(ticket, body='## 任务单\n类型 `pull-request`' + separator + '`version` 1')
            with self.assertRaisesRegex(ValueError, 'task_declaration_invalid'):
                declaration([[split]], policy)

    def test_custom_roles_migration_and_descriptive_stage_text(self):
        from _task_admission import task_type
        config = json.loads((ROOT/'workflow/task-types.json').read_text())
        config['types']['pull-request'].pop('participants')
        with self.assertRaisesRegex(ValueError, 'task_roles_missing'):
            task_type(config, 'pull-request', 1)
        # A project cannot replace instructions in the protected built-in contract.
        config['stages']['evaluate'] = '评价阶段说明可以改写'
        with self.assertRaisesRegex(ValueError, 'candidate_requires_tool_free_evaluation'):
            task_type(config, 'model-evaluation', 1)

    def test_admission_settings_validate_only_present_fields(self):
        config = {'source': 'labels', 'hub_db': '/fixture/hub.db', 'hub_config': '/fixture/hub.json',
                  'projects': [dict(PROJECT, token_command=['token'], reference_command=['write'],
                                    reference_root='/fixture/reference')]}
        d.validate(config)
        d.validate(dict(config, vault_repository_id=99, installation_commands={'example[bot]': ['audit']}))
        for changes in ({'vault_repository_id': True}, {'vault_repository_id': 0},
                        {'installation_commands': []}, {'installation_commands': {'example[bot]': []}},
                        {'installation_commands': {'example[bot]': ['']}}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                d.validate(dict(config, **changes))
        backend = d.Backend({})
        backend.content = lambda *a: (_ for _ in ()).throw(PermissionError('private-canary'))
        with self.assertRaisesRegex(ValueError, 'task_policy_read_failed'):
            backend.post(self_candidate())
        backend.content = lambda *a: (_ for _ in ()).throw(d.AdmissionError('task_source_invalid'))
        with self.assertRaisesRegex(ValueError, 'task_policy_read_failed'):
            backend.post(self_candidate())

    def test_latest_ticket_orders_comment_and_review_by_publication_time(self):
        from _task_admission import declaration
        policy = {'owner': 'owner', 'modification_rounds': {'summary_account': 'summary'}}
        old = {'id': 99999, 'created_at': '2026-12-02T12:00:00Z',
               'user': {'login': 'owner'}, 'editors': [], 'body': '## 任务单\n类型 `pull-request` `version` 1'}
        review = {'id': 10, 'submitted_at': '2026-12-02T13:00:00Z',
                  'user': {'login': 'summary'}, 'editors': [], 'body':
                  '类型 `pull-request` `version` 1 是之前的记录。\n'
                  '```aiwork-summary\n{}\n```\n'
                  '~~~text\n## 任务单\n类型 `pull-request` `version` 1\n~~~\n'
                  '## 修改单\n类型 `model-evaluation`\n（`version` 1）'}
        self.assertEqual(declaration([[old, review]], policy), ('model-evaluation', 1))
        with self.assertRaisesRegex(ValueError, 'task_declaration_conflict'):
            declaration([[old], [old, review]], policy)
        outsider = dict(review, id=20, user={'login': 'outsider'},
                        submitted_at='2026-12-02T14:00:00Z')
        self.assertEqual(declaration([[old, outsider]], policy), ('pull-request', 1))
        simultaneous = dict(review, submitted_at=old['created_at'])
        with self.assertRaisesRegex(ValueError, 'task_declaration_conflict'):
            declaration([[old, simultaneous]], policy)

    def test_repository_root_request_has_no_trailing_slash(self):
        backend = d.Backend({})
        backend.tokens[PROJECT['repo']] = 'fixture'
        urls = []
        class Response:
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self): return b'{"id":11}'
        class Opener:
            def open(self, request, timeout):
                urls.append(request.full_url)
                return Response()
        backend.open = Opener()
        self.assertEqual(backend.api(PROJECT, '')['id'], 11)
        self.assertEqual(urls, ['https://api.github.com/repos/example/project'])

    def test_summary_comment_review_after_record_is_part_of_admission(self):
        backend = d.Backend({})
        backend.content = lambda *a: {'owner': 'owner', 'modification_rounds': {'summary_account': 'summary'}}
        issue = {'number': 1, 'user': {'login': 'owner'}, 'body':
                 '## 任务单\n类型 `pull-request` `version` 1'}
        pr = {'number': 2, 'state': 'open', 'pull_request': {'url': 'fixture'}, 'body': ''}
        backend.api = lambda p, path: pr if path == 'issues/2' else issue
        review = {'id': 10, 'state': 'COMMENTED', 'submitted_at': '2026-12-02T12:00:00Z',
                  'user': {'login': 'summary'}, 'body':
                  '## 独立审核\n```aiwork-summary\n{"next_step":"照单修"}\n```\n'
                  '## 修改单\n类型 `model-evaluation` `version` 1'}
        def pages(project, path):
            if path.endswith('/timeline'):
                return [{'event': 'cross-referenced', 'source': {'issue': dict(pr,
                    url='https://api.github.com/repos/example/project/issues/2')}}]
            if path == 'pulls/2/reviews': return [review]
            return []
        backend.pages = pages
        backend.editors = lambda p, n, pull: {('body', 0): [], ('review', 10): []}
        with patch.object(d, 'command') as command:
            with self.assertRaisesRegex(ValueError, 'task_declaration_conflict'):
                backend.post(self_candidate())
            command.assert_not_called()
        # Non-instruction reviews must not replace a trusted modification ticket.
        review['body'] = review['body'].replace('model-evaluation', 'pull-request')
        admitted = backend.admission(self_candidate())
        self.assertEqual(admitted[2][0]['reviews'], [review])
        review['body'] = review['body'].replace('pull-request', 'model-evaluation')
        review['user']['login'] = 'outsider'
        self.assertEqual(backend.admission(self_candidate())[0], issue)
        admitted = backend.admission(self_candidate())
        self.assertEqual(admitted[2][0]['reviews'], [review])

    def test_linked_pr_case_and_current_state_are_checked(self):
        backend = d.Backend({})
        backend.content = lambda *a: {'owner': 'owner'}
        source = {'number': 2, 'state': 'open', 'pull_request': {},
                  'url': 'https://api.github.com/repos/EXAMPLE/PROJECT/issues/2'}
        # pull_request is normally a nonempty object containing URLs.
        source['pull_request'] = {'url': 'fixture'}
        issue = {'number': 1, 'user': {'login': 'owner'}, 'body':
                 '## 任务单\n类型 `pull-request` `version` 1'}
        pr = {'number': 2, 'state': 'open', 'pull_request': {'url': 'fixture'},
              'user': {'login': 'owner'}, 'body': '## 修改单\n缺声明'}
        backend.api = lambda p, path: pr if path == 'issues/2' else issue
        backend.pages = lambda p, path: ([{'event': 'cross-referenced', 'source': {'issue': source}}]
                                         if path.endswith('/timeline') else [])
        backend.editors = lambda p, n, pull: {('body', 0): []}
        with self.assertRaisesRegex(ValueError, 'task_declaration_invalid'):
            backend.admission(self_candidate())
        pr['state'] = 'closed'
        self.assertEqual(backend.admission(self_candidate())[0], issue)
        pr['state'] = 'open'
        pr.pop('pull_request')
        self.assertEqual(backend.admission(self_candidate())[0], issue)

    def test_legacy_builder_map_uses_shared_normalizer(self):
        backend, c = self.protected_backend()
        policy = backend.content(None, None)
        policy['builders'] = {'example[bot]': 'openai'}
        policy.pop('modification_rounds')
        backend.pages = lambda p, path: [{'id': 1, 'user': {'login': 'owner'},
            'body': '## 任务单\n类型 `model-evaluation` `version` 1'}] if path.endswith('/comments') else []
        good = {'login': 'example[bot]', 'repository_selection': 'selected',
                'repository_ids': [11], 'total_count': 1}
        with patch.object(d, 'command', return_value=json.dumps(good)):
            self.assertEqual(backend.admission(c)[0]['number'], 1)
        c['event']['label']['name'] = TASK
        c['project']['executor_login'] = 'example[bot]'
        with patch.object(d, 'command', return_value=json.dumps(good)):
            self.assertEqual(backend.admission(c)[0]['number'], 1)

    def test_rejected_task_does_not_reserve_capacity_or_block_other_tasks(self):
        for rejection in ('task_declaration_missing', 'installation_check_failed'):
            for limit in (1, 2):
                rows = [item(n, [event(n)]) for n in (1, 2)]
                class Fake:
                    posted = []
                    def observe(self, s): return rows
                    def busy(self): return set()
                    def accepted(self, c): return c['subject'] in self.posted
                    def prepare(self, c):
                        if c['issue']['number'] == 1: raise d.AdmissionError(rejection)
                        return self.post
                    def post(self, c): self.posted.append(c['subject'])
                backend = Fake()
                with self.subTest(reason=rejection, limit=limit), tempfile.TemporaryDirectory() as td:
                    folder = Path(td)
                    with patch.object(d._family_availability, 'active', return_value={}):
                        record = d.poll({'max_active': limit}, folder, backend=backend)
                    saved = json.loads((folder/d.FILES['state']).read_text())
                    self.assertFalse(record['ok'])
                    self.assertEqual(record['errors'][0]['reason'], rejection)
                    decisions = [(entry['subject'], entry.get('event_id')) for entry in record['decisions']]
                    self.assertEqual(len(decisions), len(set(decisions)))
                    self.assertFalse(any(entry['reason'] == d.Reason.ACTIVE_OBSERVATION_MISSING
                                         for entry in record['decisions']))
                    self.assertEqual(backend.posted, [d.subject(rows[1])])
                    self.assertEqual(saved['pending'], {})
                    self.assertNotIn(d.subject(rows[0]), saved['active'])
                    self.assertNotIn(d.event_key(PROJECT['repo'], 1), saved['sent'])
                    # Neither close, unlabel nor owner stop can leave a rejected slot.
                    for mode in ('closed', 'unlabeled', 'stopped'):
                        changed = copy.deepcopy(rows)
                        if mode == 'closed': changed[0]['issue']['state'] = 'closed'
                        if mode == 'unlabeled':
                            changed[0]['issue']['labels'] = []
                            changed[0]['events'].append(event(3, 'unlabeled'))
                        stops = {d.subject(rows[0])} if mode == 'stopped' else set()
                        planned = d.plan(changed, saved, set(), stops, limit)
                        self.assertNotIn(d.subject(rows[0]), planned['state']['active'])
                    # Corrected ticket plus a new trusted label event can retry normally.
                    backend.prepare = lambda c: backend.post
                    rows[0]['events'].extend([event(3, 'unlabeled'), event(4)])
                    rows[1]['issue']['state'] = 'closed'
                    with patch.object(d._family_availability, 'active', return_value={}):
                        self.assertTrue(d.poll({'max_active': limit}, folder, backend=backend)['ok'])
                    self.assertEqual(backend.posted, [d.subject(rows[1]), d.subject(rows[0])])

    def test_rejected_continuation_keeps_observation_and_single_decisions(self):
        rows = [item(1, [event(1), event(3, label=FIX)], labels=(TASK, FIX)),
                item(2, [event(4)])]
        prior = d.upgraded(state())
        prior['active'][d.subject(rows[0])] = {'subject': d.subject(rows[0]), 'event_id': 1}
        prior['sent'].append(d.event_key(PROJECT['repo'], 1))
        class Fake:
            posted = set()
            def observe(self, s): return rows
            def busy(self): return set()
            def accepted(self, c): return c['key'] in self.posted
            def prepare(self, c):
                if c['issue']['number'] == 1: raise d.AdmissionError('task_declaration_missing')
                return self.post
            def post(self, c): self.posted.add(c['key'])
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            d.atomic(folder/d.FILES['state'], prior)
            with patch.object(d._family_availability, 'active', return_value={}):
                record = d.poll({'max_active': 2}, folder, backend=Fake())
            decisions = record['decisions']
            self.assertFalse(any(e['reason'] == d.Reason.ACTIVE_OBSERVATION_MISSING for e in decisions))
            keys = [(e['subject'], e.get('event_id')) for e in decisions]
            self.assertEqual(len(keys), len(set(keys)))
            self.assertTrue(any(e['reason'] == d.Reason.ADMISSION_REJECTED for e in decisions))
            self.assertIn(d.event_key(PROJECT['repo'], 4),
                          json.loads((folder/d.FILES['state']).read_text())['sent'])

    def protected_backend(self):
        backend = d.Backend({'vault_repository_id': 99,
                             'installation_commands': {'example[bot]': ['audit']}})
        policy = {'owner': 'owner', 'modification_rounds': {'summary_account': 'builder'},
                  'builders': {'example[bot]': {'family': 'openai', 'role': 'build-fixture'}}}
        backend.content = lambda *a: policy
        ticket = {'id': 1, 'user': {'login': 'builder'}, 'body':
                  '## 任务单\n类型 `model-evaluation`（任务类型定义 `version` 1）'}
        backend.api = lambda *a: {'id': 11, 'number': 1, 'user': {'login': 'owner'}, 'body': ''}
        backend.pages = lambda p, path: [ticket] if path.endswith('/comments') else []
        backend.editors = lambda *a: {('body', 0): [], ('comment', 1): []}
        c = self_candidate()
        c['event']['label']['name'] = 'aiwork:task:openai'
        return backend, c

    def test_real_post_checks_protected_role_before_any_delivery(self):
        backend, c = self.protected_backend()
        good = {'login': 'example[bot]', 'repository_selection': 'selected',
                'repository_ids': [11], 'total_count': 1}
        for outcome, reason in ((dict(good, repository_ids=[99]), 'installation_has_vault_access'),
                                (dict(good, total_count=2), 'installation_list_incomplete'),
                                (dict(good, repository_selection='all'), 'installation_all_repositories')):
            with self.subTest(reason=reason), patch.object(d, 'command', return_value=json.dumps(outcome)) as cmd:
                with self.assertRaisesRegex(ValueError, reason): backend.post(c)
                self.assertEqual(cmd.call_args_list, [unittest.mock.call(['audit'])])
        with patch.object(d, 'command', side_effect=TimeoutError('private-canary')):
            with self.assertRaisesRegex(ValueError, 'installation_check_failed'): backend.post(c)
        with patch.object(d, 'command', return_value=json.dumps(good)):
            self.assertEqual(backend.admission(c)[0]['number'], 1)
        backend.config.pop('installation_commands')
        with patch.object(d, 'command') as command:
            with self.assertRaisesRegex(ValueError, 'installation_command_missing'): backend.post(c)
            command.assert_not_called()
        backend.config.pop('vault_repository_id')
        with patch.object(d, 'command', return_value=json.dumps(good)):
            with self.assertRaisesRegex(ValueError, 'vault_setting_missing'): backend.post(c)

    def test_protected_success_reaches_reference_and_hub_after_audit(self):
        backend, c = self.protected_backend()
        good = {'login': 'example[bot]', 'repository_selection': 'selected',
                'repository_ids': [11], 'total_count': 1}
        actions = []
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self): return b'{}'
        class Opener:
            def open(self, request, timeout):
                actions.append('hub')
                return Response()
        backend.open = Opener()
        with tempfile.TemporaryDirectory() as td:
            config = Path(td)/'hub.json'
            config.write_text(json.dumps({'url': 'http://127.0.0.1:1', 'source': {'key': 'fixture'}}))
            backend.config.update(hub_config=str(config), source='labels')
            c['project'].update(reference_root='/reference', reference_command=['writer'])
            def command(argv, payload=None):
                actions.append(argv[0])
                return json.dumps(good) if argv == ['audit'] else ''
            with patch.object(d, 'command', side_effect=command):
                backend.post(c)
        self.assertEqual(actions, ['audit', 'writer', 'hub'])

    def test_retry_rechecks_instead_of_trusting_persisted_candidate(self):
        backend, c = self.protected_backend()
        backend.accepted = lambda c: False
        with tempfile.TemporaryDirectory() as td, patch.object(d, 'command',
                return_value=json.dumps({'login': 'example[bot]', 'repository_selection': 'all'})):
            with self.assertRaisesRegex(ValueError, 'installation_all_repositories'):
                d.deliver(Path(td), state(), c, backend.post, backend.accepted, backend.prepare)
            self.assertFalse((Path(td)/d.FILES['state']).exists())
            # A genuinely ambiguous historical attempt must still retain its outbox.
            prior = d.upgraded(state())
            prior['pending'][c['subject']] = c
            prior['active'][c['subject']] = {'subject': c['subject'], 'event_id': c['event']['id']}
            d.atomic(Path(td)/d.FILES['state'], prior)
            with self.assertRaisesRegex(ValueError, 'installation_all_repositories'):
                d.deliver(Path(td), prior, c, backend.post, backend.accepted, backend.prepare)
            self.assertEqual(json.loads((Path(td)/d.FILES['state']).read_text()), prior)

    def test_installation_audit_paginates_without_repository_scope_or_names(self):
        import types
        module = types.ModuleType('installation_audit_fixture')
        source = (ROOT/'bin/gh-app-token').read_text().split("<<'PY_INSTALLATION_AUDIT'\n", 1)[1].split('\nPY_INSTALLATION_AUDIT', 1)[0]
        exec(compile(source, 'gh-app-token:installation-audit', 'exec'), module.__dict__)
        audit = module.audit
        calls = []
        def request(method, path, token, data=None):
            calls.append((method, path, data))
            if path == '/app': return {'id': 7, 'slug': 'example'}
            if path == '/app/installations/8':
                return {'id': 8, 'app_id': 7, 'repository_selection': 'selected', 'suspended_at': None}
            if path.endswith('/access_tokens'):
                return {'token': 'fixture', 'permissions': {'metadata': 'read'}}
            if path.startswith('/installation/repositories'):
                return {'total_count': 101, 'repositories': [dict(id=i) for i in
                    (range(1,101) if path.endswith('page=1') else [101])]}
            if method == 'DELETE': return None
            self.fail(path)
        report = audit('8', '7', 'fixture-jwt', request)
        self.assertEqual(len(report['repository_ids']), 101)
        self.assertEqual([c[2] for c in calls if c[0] == 'POST'], [{'permissions': {'metadata': 'read'}}] * 2)
        self.assertEqual(calls[-1][:2], ('DELETE', '/installation/token'))
        self.assertNotIn('fixture', json.dumps(report))

class EditProvenance(unittest.TestCase):
    """正文/评论/评审的编辑记录判据：被别的账号改过或认不出谁改的不算指令。"""
    KINDS = ('issue', 'comment', 'pr', 'pr_comment', 'review')

    def node(self, created='2026-12-02T12:00:00Z', last_edited=None, records=(), total=None):
        return {'createdAt': created, 'lastEditedAt': last_edited,
                'userContentEdits': {'totalCount': len(records) if total is None else total,
                                     'pageInfo': {'hasNextPage': False},
                                     'nodes': [dict(r) for r in records]}}

    def record(self, login, edited_at, deleted_at=None, kind='User'):
        return {'editedAt': edited_at, 'deletedAt': deleted_at,
                'editor': {'login': login, '__typename': kind} if login else None}

    def carrier(self, kind):
        """每条可信载体各带一条内容，任务单只落在 kind 上。"""
        backend = d.Backend({})
        backend.content = lambda *a: {'owner': 'owner',
                                      'modification_rounds': {'summary_account': 'summary'}}
        entries = {
            'issue': {'number': 1, 'user': {'login': 'owner'}, 'body': ''},
            'comment': {'id': 3, 'user': {'login': 'summary'}, 'body': ''},
            'pr': {'number': 2, 'state': 'open', 'pull_request': {'url': 'fixture'},
                   'user': {'login': 'owner'}, 'body': ''},
            'pr_comment': {'id': 4, 'user': {'login': 'summary'}, 'body': ''},
            'review': {'id': 5, 'state': 'COMMENTED', 'submitted_at': '2026-12-02T12:00:00Z',
                       'user': {'login': 'owner'}, 'body': ''},
        }
        entries[kind]['body'] = '## 任务单\n类型 `pull-request` `version` 1'
        issue, comment, pr, pr_comment, review = (entries[k] for k in self.KINDS)
        def api(project, path):
            return pr if path == 'issues/2' else issue
        def pages(project, path):
            if path.endswith('/timeline'):
                return [{'event': 'cross-referenced', 'source': {'issue': dict(pr,
                    url='https://api.github.com/repos/example/project/issues/2')}}]
            return {'issues/1/comments': [comment], 'issues/2/comments': [pr_comment],
                    'pulls/2/reviews': [review]}.get(path, [])
        backend.api = api
        backend.pages = pages
        return backend, entries

    def attribute(self, backend, edits):
        """按载体种类和条目 id 挂编辑记录判定结果；正文用 ('body', 0)。"""
        def editors(project, number, pull):
            return ({('body', 0): edits['issue'], ('comment', 3): edits['comment']} if not pull
                    else {('body', 0): edits['pr'], ('comment', 4): edits['pr_comment'],
                          ('review', 5): edits['review']})
        backend.editors = editors

    def test_edit_records_judge_attribution(self):
        from _task_admission import editors as body_editors
        created = '2026-12-02T12:00:00Z'
        # 没被改过
        self.assertEqual(body_editors(self.node()), [])
        # 自己改自己：编辑记录收到创建那条，认得是谁改的
        self.assertEqual(body_editors(self.node(
            last_edited='2026-12-02T13:00:00Z',
            records=[self.record('owner', '2026-12-02T13:00:00Z'),
                     self.record('owner', created)])), ['owner', 'owner'])
        # 别的账号改过照样列出来，由 declaration 拒
        self.assertEqual(body_editors(self.node(
            last_edited='2026-12-02T13:00:00Z',
            records=[self.record('intruder', '2026-12-02T13:00:00Z'),
                     self.record('owner', created)])), ['intruder', 'owner'])
        # App 账号的登录名按 REST 形状记（slug 加 [bot]），与同名用户区分开
        self.assertEqual(body_editors(self.node(
            last_edited='2026-12-02T13:00:00Z',
            records=[self.record('owner', '2026-12-02T13:00:00Z', kind='Bot'),
                     self.record('owner', created, kind='Bot')])), ['owner[bot]', 'owner[bot]'])
        # 认不出是谁改的：历史只到创建之后、记录被删、编辑者空、翻页没接上、时间矛盾
        unknown = (
            self.node(last_edited='2026-12-02T13:00:00Z',
                      records=[self.record('owner', '2026-12-02T13:00:00Z')]),
            self.node(last_edited='2026-12-02T13:00:00Z',
                      records=[self.record('owner', '2026-12-02T13:00:00Z'),
                               self.record('owner', created, deleted_at='2026-12-03T00:00:00Z')]),
            self.node(last_edited='2026-12-02T13:00:00Z',
                      records=[self.record(None, '2026-12-02T13:00:00Z'),
                               self.record('owner', created)]),
            self.node(last_edited='2026-12-02T13:00:00Z',
                      records=[{'editedAt': '2026-12-02T13:00:00Z', 'deletedAt': None,
                                'editor': {'login': 'owner'}},
                               self.record('owner', created)]),
            self.node(last_edited='2026-12-02T13:00:00Z',
                      records=[self.record('owner', '2026-12-02T13:00:00Z'),
                               self.record('owner', created)], total=3),
            self.node(last_edited='2026-12-02T13:00:00Z'),
            self.node(records=[self.record('owner', created)]),
        )
        for node in unknown:
            with self.subTest(node=node):
                self.assertIsNone(body_editors(node))
        paged = self.node(last_edited='2026-12-02T13:00:00Z',
                          records=[self.record('owner', created)])
        paged['userContentEdits']['pageInfo']['hasNextPage'] = True
        self.assertIsNone(body_editors(paged))

    def test_foreign_edit_rejects_every_carrier(self):
        for kind in self.KINDS:
            backend, entries = self.carrier(kind)
            edits = dict.fromkeys(self.KINDS, [])
            edits[kind] = ['intruder']
            self.attribute(backend, edits)
            with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, 'task_edited_by_other'):
                backend.admission(self_candidate())

    def test_unreadable_edit_records_reject_every_carrier(self):
        for kind in self.KINDS:
            for unknown in (None, ''):
                backend, entries = self.carrier(kind)
                edits = dict.fromkeys(self.KINDS, [])
                edits[kind] = unknown
                self.attribute(backend, edits)
                with self.subTest(kind=kind, unknown=unknown), \
                        self.assertRaisesRegex(ValueError, 'task_edits_unreadable'):
                    backend.admission(self_candidate())
        # 映射缺条目、取编辑记录失败，同样判断不了
        for missing in ({}, None):
            backend, entries = self.carrier('issue')
            backend.editors = ((lambda *a: {})
                               if missing == {} else
                               lambda *a: (_ for _ in ()).throw(ValueError('private-canary')))
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, 'task_edits_unreadable'):
                backend.admission(self_candidate())

    def test_rejected_edit_provenance_delivers_nothing(self):
        backend, entries = self.carrier('issue')
        edits = dict.fromkeys(self.KINDS, [])
        edits['issue'] = ['intruder']
        self.attribute(backend, edits)
        with patch.object(d, 'command') as command:
            with self.assertRaisesRegex(ValueError, 'task_edited_by_other'):
                backend.post(self_candidate())
            command.assert_not_called()

    def test_self_edits_and_never_edited_still_dispatch(self):
        for kind in self.KINDS:
            for touched in (False, True):
                backend, entries = self.carrier(kind)
                edits = dict.fromkeys(self.KINDS, [])
                if touched:
                    edits[kind] = [entries[kind]['user']['login'].lower()]
                self.attribute(backend, edits)
                with self.subTest(kind=kind, touched=touched):
                    self.assertEqual(backend.admission(self_candidate())[0]['number'], 1)

    def test_tampered_trusted_note_rejects(self):
        # 可信账号发的非任务单内容被别的账号改过同样整单拒绝：改出来的声明不能算数。
        backend, entries = self.carrier('issue')
        entries['comment']['body'] = '## 决定\n先做甲'
        edits = dict.fromkeys(self.KINDS, [])
        edits['comment'] = ['intruder']
        self.attribute(backend, edits)
        with self.assertRaisesRegex(ValueError, 'task_edited_by_other'):
            backend.admission(self_candidate())

    def test_bot_slug_is_not_the_user_account(self):
        from _task_admission import declaration, editors as body_editors
        policy = {'owner': 'owner'}
        created = '2026-12-02T12:00:00Z'
        bot_edit = self.node(last_edited='2026-12-02T13:00:00Z', records=[
            self.record('owner', '2026-12-02T13:00:00Z', kind='Bot'),
            self.record('owner', created, kind='Bot')])
        ticket = {'id': 1, 'user': {'login': 'owner'}, 'editors': body_editors(bot_edit),
                  'body': '## 任务单\n类型 `pull-request` `version` 1'}
        # 同名的用户和 App 是两个账号：App 改用户发的单，拒绝
        with self.assertRaisesRegex(ValueError, 'task_edited_by_other'):
            declaration([[ticket]], policy)
        # App 自己改自己发的，照常认（策略里也按 REST 形状登记 App 账号）
        self.assertEqual(declaration([[dict(ticket, user={'login': 'owner[bot]'})]],
                                     {'owner': 'owner[bot]'}), ('pull-request', 1))

    def test_untrusted_content_is_never_instruction(self):
        from _task_admission import declaration
        policy = {'owner': 'owner', 'modification_rounds': {'summary_account': 'summary'}}
        ticket = {'id': 1, 'user': {'login': 'owner'}, 'editors': ['owner'],
                  'body': '## 任务单\n类型 `pull-request` `version` 1'}
        forged = {'id': 2, 'user': {'login': 'intruder'}, 'editors': ['someone-else'],
                  'body': '## 任务单\n类型 `model-evaluation` `version` 1'}
        self.assertEqual(declaration([[ticket, forged]], policy), ('pull-request', 1))
        with self.assertRaisesRegex(ValueError, 'task_declaration_missing'):
            declaration([[forged]], policy)

    def test_edit_record_query_maps_database_ids(self):
        # 键集取自真实 GraphQL 响应（正文、评论、评审同构），登录名和时间是占位。
        created = '2026-12-02T12:00:00Z'
        def node(database_id, records=(), last_edited=None, total=None):
            return {'databaseId': database_id, 'createdAt': created, 'lastEditedAt': last_edited,
                    'userContentEdits': {'totalCount': len(records) if total is None else total,
                                         'pageInfo': {'hasNextPage': False},
                                         'nodes': [dict(r) for r in records]}}
        self_edit = [self.record('summary', '2026-12-02T13:00:00Z'), self.record('summary', created)]
        forged = [self.record('intruder', '2026-12-02T13:00:00Z'), self.record('owner', created)]
        issue_pages = [
            {'repository': {'issue': dict(node(41),
                comments={'pageInfo': {'hasNextPage': True, 'endCursor': 'next'},
                          'nodes': [node(300, self_edit, '2026-12-02T13:00:00Z')]})}},
            {'repository': {'issue': dict(node(41),
                comments={'pageInfo': {'hasNextPage': False, 'endCursor': None},
                          'nodes': [node(301, forged, '2026-12-02T13:00:00Z')]})}},
        ]
        calls = []
        backend = d.Backend({})
        def graphql(project, query, variables):
            calls.append((query, variables))
            return issue_pages.pop(0)
        backend.graphql = graphql
        self.assertEqual(backend.editors(PROJECT, 1, False),
                         {('body', 0): [], ('comment', 300): ['summary', 'summary'],
                          ('comment', 301): ['intruder', 'owner']})
        self.assertEqual([variables for _, variables in calls],
                         [{'owner': 'example', 'name': 'project', 'number': 1, 'comments': None},
                          {'owner': 'example', 'name': 'project', 'number': 1, 'comments': 'next'}])
        # 查询声明的变量和送出去的变量必须一致：多声明的变量 GitHub 直接拒收。
        for query, variables in calls:
            with self.subTest(variables=variables):
                self.assertEqual(set(re.findall(r'\$([A-Za-z]+)', query)), set(variables))
        pr_calls = []
        def pr_graphql(project, query, variables):
            pr_calls.append((query, variables))
            return {'repository': {'pullRequest': dict(node(77, forged, '2026-12-02T13:00:00Z'),
                comments={'pageInfo': {'hasNextPage': False, 'endCursor': None}, 'nodes': []},
                reviews={'pageInfo': {'hasNextPage': False, 'endCursor': None},
                         'nodes': [node(5, self_edit, '2026-12-02T13:00:00Z')]})}}
        backend.graphql = pr_graphql
        self.assertEqual(backend.editors(PROJECT, 2, True),
                         {('body', 0): ['intruder', 'owner'], ('review', 5): ['summary', 'summary']})
        for query, variables in pr_calls:
            with self.subTest(variables=variables):
                self.assertEqual(set(re.findall(r'\$([A-Za-z]+)', query)), set(variables))

class RealEditFixtures(unittest.TestCase):
    """真实 GitHub 编辑记录夹具的四种形状；取数方式见 fixtures/edit-records.md。"""

    def load(self, name):
        return json.loads((Path(__file__).resolve().parent / 'fixtures' / name).read_text())

    def test_never_edited_body_reads_empty(self):
        from _task_admission import editors as body_editors
        self.assertEqual(body_editors(self.load('edit-records-issue-311.json')), [])

    def test_self_edited_comment_recognises_its_author(self):
        from _task_admission import editors as body_editors
        logins = body_editors(self.load('edit-records-pr-342-comment.json'))
        self.assertEqual(logins, ['aiwork-review[bot]'] * 10)

    def test_title_edited_pr_stays_readable(self):
        from _task_admission import editors as body_editors
        # 改过标题也改过正文：记录回到创建那条，认得出是谁改的，不会读不出
        logins = body_editors(self.load('edit-records-pr-288.json'))
        self.assertEqual(logins, ['aiwork-build-codex[bot]'] * 3)

    def test_hundred_record_body_reads_through(self):
        from _task_admission import editors as body_editors
        # 100 条上限那份只钉住能读通；更早记录被挤掉的缺口见 #343 第 4 条
        logins = body_editors(self.load('edit-records-issue-43.json'))
        self.assertEqual(logins, ['sunj1ayubot'] * 100)

    def test_fixtures_feed_backend_editors(self):
        comment = self.load('edit-records-pr-342-comment.json')
        body = self.load('edit-records-issue-311.json')
        backend = d.Backend({})
        def graphql(project, query, variables):
            return {'repository': {'pullRequest': dict(body,
                comments={'pageInfo': {'hasNextPage': False, 'endCursor': None},
                          'nodes': [comment]},
                reviews={'pageInfo': {'hasNextPage': False, 'endCursor': None},
                         'nodes': []})}}
        backend.graphql = graphql
        self.assertEqual(backend.editors(PROJECT, 342, True),
                         {('body', 0): [], ('comment', 7483763160): ['aiwork-review[bot]'] * 10})

    def test_fixtures_feed_declaration_verdicts(self):
        from _task_admission import declaration, editors as body_editors
        def entry(name, node):
            return {'id': 1, 'user': {'login': name}, 'editors': body_editors(node),
                    'body': '## 任务单\n类型 `pull-request` `version` 1'}
        never = self.load('edit-records-issue-311.json')
        self_edited = self.load('edit-records-pr-342-comment.json')
        titled = self.load('edit-records-pr-288.json')
        huge = self.load('edit-records-issue-43.json')
        # 四种真实形状配各自的真实作者：从没改过、自改的认得出作者、改标题的
        # 不读不出、100 条的能读通，判据全部照常认
        self.assertEqual(declaration([[entry('owner', never)]], {'owner': 'owner'}),
                         ('pull-request', 1))
        for name, node in (('aiwork-review[bot]', self_edited),
                           ('aiwork-build-codex[bot]', titled),
                           ('sunj1ayubot', huge)):
            with self.subTest(name=name):
                self.assertEqual(declaration([[entry(name, node)]], {'owner': name}),
                                 ('pull-request', 1))
        # 真实编辑者不是单子作者时照样拒：#288 的记录只能算 codex 的
        with self.assertRaisesRegex(ValueError, 'task_edited_by_other'):
            declaration([[entry('owner', titled)]], {'owner': 'owner'})

class EditRecordFetch(unittest.TestCase):
    """编辑记录取数：不同对象的编号分开存，翻页不重读、不空转。"""

    def node(self, database_id, records=(), last_edited=None, total=None):
        return {'databaseId': database_id, 'createdAt': '2026-12-02T12:00:00Z',
                'lastEditedAt': last_edited,
                'userContentEdits': {'totalCount': len(records) if total is None else total,
                                     'pageInfo': {'hasNextPage': False},
                                     'nodes': [dict(r) for r in records]}}

    def record(self, login, edited_at, deleted_at=None, kind='User'):
        return {'editedAt': edited_at, 'deletedAt': deleted_at,
                'editor': {'login': login, '__typename': kind} if login else None}

    def test_comment_and_review_ids_do_not_collide(self):
        # 同一个 PR 上评论和评审各有编号，同号时各存各的（#343 第 1 条）。
        created = '2026-12-02T12:00:00Z'
        forged = [self.record('intruder', '2026-12-02T13:00:00Z'), self.record('owner', created)]
        backend = d.Backend({})
        def graphql(project, query, variables):
            return {'repository': {'pullRequest': dict(self.node(77, total=0),
                comments={'pageInfo': {'hasNextPage': False, 'endCursor': None},
                          'nodes': [self.node(42, forged, '2026-12-02T13:00:00Z')]},
                reviews={'pageInfo': {'hasNextPage': False, 'endCursor': None},
                         'nodes': [self.node(42, total=0)]})}}
        backend.graphql = graphql
        edits = backend.editors(PROJECT, 2, True)
        self.assertEqual(edits[('comment', 42)], ['intruder', 'owner'])
        self.assertEqual(edits[('review', 42)], [])

    def test_same_id_foreign_comment_rejects_despite_clean_review(self):
        # 评论和评审同号、评论被别人改过：整单拒绝，不能被没改过的评审顶成没改过。
        created = '2026-12-02T12:00:00Z'
        forged = [self.record('intruder', '2026-12-02T13:00:00Z'), self.record('owner', created)]
        backend = d.Backend({})
        backend.content = lambda *a: {'owner': 'owner',
                                      'modification_rounds': {'summary_account': 'summary'}}
        pr = {'number': 2, 'state': 'open', 'pull_request': {'url': 'fixture'},
              'user': {'login': 'owner'}, 'body': ''}
        issue = {'number': 1, 'user': {'login': 'owner'},
                 'body': '## 任务单\n类型 `pull-request` `version` 1'}
        pr_comment = {'id': 42, 'user': {'login': 'summary'}, 'body': ''}
        review = {'id': 42, 'state': 'COMMENTED', 'submitted_at': '2026-12-02T12:00:00Z',
                  'user': {'login': 'owner'}, 'body': ''}
        def api(project, path):
            return pr if path == 'issues/2' else issue
        def pages(project, path):
            if path.endswith('/timeline'):
                return [{'event': 'cross-referenced', 'source': {'issue': dict(pr,
                    url='https://api.github.com/repos/example/project/issues/2')}}]
            return {'issues/1/comments': [], 'issues/2/comments': [pr_comment],
                    'pulls/2/reviews': [review]}.get(path, [])
        def graphql(project, query, variables):
            if 'pullRequest(' in query:
                return {'repository': {'pullRequest': dict(self.node(77, total=0),
                    comments={'pageInfo': {'hasNextPage': False, 'endCursor': None},
                              'nodes': [self.node(42, forged, '2026-12-02T13:00:00Z')]},
                    reviews={'pageInfo': {'hasNextPage': False, 'endCursor': None},
                             'nodes': [self.node(42, total=0)]})}}
            return {'repository': {'issue': dict(self.node(41, total=0),
                comments={'pageInfo': {'hasNextPage': False, 'endCursor': None},
                          'nodes': []})}}
        backend.api = api
        backend.pages = pages
        backend.graphql = graphql
        with self.assertRaisesRegex(ValueError, 'task_edited_by_other'):
            backend.admission(self_candidate())

    def test_pagination_never_rereads_a_finished_side(self):
        # 评论 3 页、评审 2 页：读完的一侧不再入请求，另一侧继续（#343 第 2 条）。
        def page(ids, has_next, cursor):
            return {'pageInfo': {'hasNextPage': has_next, 'endCursor': cursor},
                    'nodes': [self.node(i, total=0) for i in ids]}
        comments = {None: page([301], True, 'c2'), 'c2': page([302], True, 'c3'),
                    'c3': page([303], False, None)}
        reviews = {None: page([501], True, 'r2'), 'r2': page([502], False, None)}
        served = set()
        calls = []
        backend = d.Backend({})
        def graphql(project, query, variables):
            calls.append({'comments': variables.get('comments'),
                          'reviews': variables.get('reviews') if 'reviews(' in query else 'absent'})
            for side in ('comments', 'reviews'):
                if side not in query:
                    continue
                cursor = variables.get(side)
                if (side, cursor) in served:
                    raise AssertionError('re-read of ' + side + ' at ' + repr(cursor))
                served.add((side, cursor))
            data = {'comments': comments[variables.get('comments')]}
            if 'reviews(' in query:
                data['reviews'] = reviews[variables.get('reviews')]
            return {'repository': {'pullRequest': dict(self.node(77, total=0), **data)}}
        backend.graphql = graphql
        self.assertEqual(backend.editors(PROJECT, 2, True),
                         {('body', 0): [], ('comment', 301): [], ('comment', 302): [],
                          ('comment', 303): [], ('review', 501): [], ('review', 502): []})
        self.assertEqual([c['comments'] for c in calls], [None, 'c2', 'c3'])
        self.assertEqual([c['reviews'] for c in calls], [None, 'r2', 'absent'])

    def test_stuck_pagination_cursor_fails_closed(self):
        # 游标不前进还说有下一页：报错退出，不空转、也不当成没改过。
        page = {'pageInfo': {'hasNextPage': True, 'endCursor': 'stuck'},
                'nodes': [self.node(301, total=0)]}
        calls = []
        backend = d.Backend({})
        def graphql(project, query, variables):
            calls.append(variables)
            if len(calls) > 5:
                raise AssertionError('cursor loop')
            return {'repository': {'issue': dict(self.node(41, total=0), comments=page)}}
        backend.graphql = graphql
        with self.assertRaisesRegex(ValueError, 'invalid GitHub GraphQL response'):
            backend.editors(PROJECT, 1, False)
        self.assertLessEqual(len(calls), 2)

class Admission(unittest.TestCase):
    def plan(self, items, s=None, busy=(), stops=(), **kwargs):
        return d.plan(items,s or state(),set(busy),set(stops),**kwargs)

    def active(self):
        return dict(state(),active={'subject':d.issue_subject(PROJECT['repo'],97),'event_id':10},sent=[d.event_key(PROJECT['repo'],10)])

    def test_trust_dedup_and_default_capacity(self):
        self.assertIsNone(self.plan([item(1,[event(1,actor='outsider')])])['candidate'])
        self.assertIsNotNone(self.plan([item(1,[event(1,actor='BUILDER')])])['candidate'])
        s=state();s['sent']=[d.event_key(PROJECT['repo'],1)]
        self.assertIsNone(self.plan([item(1,[event(1)])],s)['candidate'])
        p=self.plan([item(2,[event(2)]),item(1,[event(1)])])
        self.assertEqual(p['candidate']['subject'],d.issue_subject(PROJECT['repo'],1))
        self.assertIsNone(self.plan([item(97,[event(10)]),item(124,[event(12)])],self.active())['candidate'])

    def test_fix_waits_ahead_of_an_older_new_task(self):
        # 只剩一个名额时，先贴标签的新任务单也要给后贴的修改单让位。
        rows = [item(1, [event(1, label=TASK)], (TASK,)),
                item(2, [event(2, label=FIX)], (FIX,))]
        p = self.plan(rows)
        self.assertEqual(p['candidate']['subject'], d.subject(rows[1]))
        self.assertEqual(p['candidate']['event']['id'], 2)

    def test_queued_fixes_and_tasks_keep_label_order_among_themselves(self):
        rows = [item(1, [event(3, label=FIX)], (FIX,)),
                item(2, [event(2, label=FIX)], (FIX,)),
                item(3, [event(5, label=TASK)], (TASK,)),
                item(4, [event(4, label=TASK)], (TASK,))]
        self.assertEqual(self.plan(rows)['candidate']['event']['id'], 2)
        self.assertEqual(self.plan(rows[2:])['candidate']['event']['id'], 4)

    def test_priority_does_not_displace_an_occupied_slot(self):
        rows = [item(97, [event(10)]),
                item(1, [event(1, label=TASK)], (TASK,)),
                item(2, [event(2, label=FIX)], (FIX,))]
        original = self.active()
        # 唯一的占位仍归原来的单，修改单插不进来。
        blocked = self.plan(rows, original)
        self.assertIsNone(blocked['candidate'])
        self.assertEqual(blocked['state']['active'], d.upgraded(original)['active'])
        # 有空余时修改单先派，已在运行的单不动。
        p = self.plan(rows, original, max_active=2)
        self.assertEqual(p['candidate']['event']['id'], 2)
        self.assertEqual(p['state']['active'], d.upgraded(original)['active'])

    def test_preview_and_query_choose_the_same_queued_fix(self):
        rows = [item(1, [event(1, label=TASK)], (TASK,)),
                item(2, [event(2, label=FIX)], (FIX,))]

        class Fake:
            accepted_keys = set()
            posted = []
            def observe(self, s): return rows
            def busy(self): return set()
            def accepted(self, c): return c['key'] in self.accepted_keys
            def post(self, c):
                self.posted.append(c['key'])
                self.accepted_keys.add(c['key'])

        def eligible(record):
            return [x for x in record['decisions'] if x['reason'] == d.Reason.ELIGIBLE]

        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            preview = d.poll({}, folder, True, Fake())
            backend = Fake()
            formal = d.poll({}, folder, backend=backend)
        self.assertTrue(preview['ok'])
        self.assertTrue(formal['ok'])
        self.assertEqual([x['subject'] for x in eligible(preview)], [d.subject(rows[1])])
        self.assertEqual([x['subject'] for x in eligible(formal)], [d.subject(rows[1])])
        self.assertEqual(backend.posted, [d.event_key(PROJECT['repo'], 2)])

    def test_family_labels_keep_the_same_trust_and_capacity(self):
        task = 'aiwork:task:deepseek'
        fix = 'aiwork:fix:deepseek'
        self.assertIsNone(self.plan([item(1, [event(1, actor='outsider', label=task)], (task,))])['candidate'])
        row = item(1, [event(1, label=task)], (task,))
        self.assertIsNone(self.plan([row])['candidate'])
        row['project']['builder_rules'] = {'deepseek': 'deepseek-builder'}
        result = self.plan([row])
        self.assertEqual(result['candidate']['event']['label']['name'], task)
        self.assertEqual(d.LABELS[task], 'issues.task.deepseek')
        self.assertEqual(d.LABELS[fix], 'issues.fix.deepseek')
        self.assertEqual(d.label_route(row['project'], fix), 'deepseek-builder')

    def test_unavailable_family_label_is_skipped_with_fixed_fields(self):
        task = 'aiwork:task:deepseek'
        row = item(1, [event(1, label=task)], (task,))
        row['project']['builder_rules'] = {'deepseek': 'deepseek-builder'}
        entry = {'family': 'deepseek', 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
                 'expected_recovery': '未知'}
        p = self.plan([row], unavailable=[entry])
        self.assertIsNone(p['candidate'])
        hit = [x for x in p['decisions'] if x['reason'] == d.Reason.FAMILY_UNAVAILABLE]
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0]['availability'], entry)
        self.assertEqual(hit[0]['subject'], d.issue_subject(PROJECT['repo'], 1))
        # 同一个标签没登记时照常派；别家的登记不挡这家。
        self.assertIsNotNone(self.plan([row])['candidate'])
        self.assertIsNotNone(self.plan([row], unavailable=[dict(entry, family='xiaomi')])['candidate'])

    def test_availability_is_not_checked_for_legacy_labels(self):
        row = item(1, [event(1)], (TASK,))
        entry = {'family': 'deepseek', 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
                 'expected_recovery': '未知'}
        self.assertIsNotNone(self.plan([row], unavailable=[entry])['candidate'])

    def test_conflict_protection_survives_a_family_being_unavailable(self):
        # 一张 issue 同时挂着两个派活标签：不管哪一个家族暂不可用，
        # 冲突保护照旧生效——都不派、照旧报冲突，不放另一个过去。
        def mark(family):
            return {'family': family, 'state': '暂不可用', 'since': '2026-11-30T00:00:00Z',
                    'expected_recovery': '未知'}
        for base in (TASK, FIX):
            for peer, down in ((base, 'deepseek'),
                               (base + ':openai', 'deepseek'),
                               (base + ':xiaomi', 'deepseek'),
                               (base + ':xiaomi', 'xiaomi')):
                family = base + ':deepseek'
                row = item(1, [event(1, label=family), event(2, label=peer)],
                           (family, peer))
                row['project']['builder_rules'] = {'deepseek': 'deepseek-builder',
                                                   'openai': 'codex-builder',
                                                   'xiaomi': 'mimo-builder'}
                with self.subTest(base=base, peer=peer, down=down):
                    result = self.plan([row], unavailable=[mark(down)])
                    self.assertIsNone(result['candidate'])
                    conflicts = [x for x in result['decisions']
                                 if x['reason'] == d.Reason.CONFLICT]
                    self.assertEqual({x['event_id'] for x in conflicts}, {1, 2})
                    self.assertFalse(any(x['reason'] == d.Reason.FAMILY_UNAVAILABLE
                                         for x in result['decisions']))

    def test_unavailable_ledger_fail_closed_and_family_skip(self):
        task = 'aiwork:task:deepseek'
        row = item(1, [event(1, label=task)], (task,))
        row['project']['builder_rules'] = {'deepseek': 'deepseek-builder'}
        class Fake:
            def observe(self, s): return [row]
            def busy(self): return set()
            def accepted(self, c): return True
            def post(self, c): raise AssertionError('unavailable family must not be delivered')
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as ledger:
            folder = Path(td)
            d._family_availability.mark(Path(ledger), 'deepseek',
                                        now=d._family_availability.utcnow(),
                                        expected_recovery='未知')
            with patch.object(d._family_availability, 'default_directory',
                              return_value=Path(ledger)):
                result = d.poll({'max_active': 2}, folder, backend=Fake())
            self.assertTrue(result['ok'])
            self.assertTrue(any(x['reason'] == d.Reason.FAMILY_UNAVAILABLE
                                for x in result['decisions']))
            saved = json.loads((folder/d.FILES['state']).read_text())
            self.assertEqual(saved['sent'], [])
            # 登记读不动时整轮失败收场：不派活、状态不动。
            path = folder/d.FILES['state']
            before = path.read_bytes()
            with patch.object(d._family_availability, 'default_directory',
                              return_value=Path(ledger)), \
                 patch.object(d._family_availability, 'active',
                              side_effect=ValueError('corrupt ledger detail')):
                broken = d.poll({'max_active': 2}, folder, backend=Fake())
            self.assertFalse(broken['ok'])
            self.assertEqual(path.read_bytes(), before)

    def test_legacy_and_family_labels_never_dispatch_twice(self):
        for base in (TASK, FIX):
            family = base + ':openai'
            row = item(1, [event(1, label=base), event(2, label=family)], (base, family))
            row['project']['builder_rules'] = {'openai': 'codex-builder'}
            for sent in ([], [d.event_key(PROJECT['repo'], 1)]):
                with self.subTest(base=base, sent=sent):
                    original = dict(state(), sent=sent)
                    result = self.plan([row], original)
                    self.assertIsNone(result['candidate'])
                    self.assertTrue(any(x['reason'] == d.Reason.CONFLICT
                                        for x in result['decisions']))
            # Removing the obsolete label enables the family route.
            row['issue']['labels'] = [{'name': family}]
            row['events'].append(event(3, 'unlabeled', label=base))
            self.assertEqual(self.plan([row])['candidate']['event']['id'], 2)

    def test_ineligible_peer_does_not_block_routed_label(self):
        for base in (TASK, FIX):
            for valid in (base, base + ':openai'):
                for peer, login, reason in (
                        (base + ':opneai', 'owner', d.Reason.UNROUTED),
                        (base + ':deepseek', 'owner', d.Reason.UNROUTED),
                        (base + ':xiaomi', 'outsider', d.Reason.UNTRUSTED)):
                    with self.subTest(valid=valid, peer=peer, login=login):
                        row = item(1, [event(1, label=valid),
                                      event(2, actor=login, label=peer)], (valid, peer))
                        row['project']['builder_rules'] = {
                            'openai': 'codex-builder', 'xiaomi': 'mimo-builder'}
                        result = self.plan([row])
                        self.assertIsNotNone(result['candidate'])
                        self.assertEqual(result['candidate']['event']['id'], 1)
                        self.assertIn({'subject': d.subject(row), 'event_id': 2,
                                       'reason': reason}, result['decisions'])
                        self.assertFalse(any(x['reason'] == d.Reason.CONFLICT
                                             for x in result['decisions']))

    def test_trusted_removal_releases_97_for_124(self):
        for actor,allowed in [('owner',True),('builder',True),('outsider',False)]:
            p=self.plan([item(97,[event(10),event(11,'unlabeled',actor)],labels=()),
                         item(124,[event(12)])],self.active())
            self.assertEqual(bool(p['candidate']),allowed)
            if allowed:self.assertEqual(p['candidate']['subject'],d.issue_subject(PROJECT['repo'],124))

    def test_close_and_owner_stop(self):
        items=[item(97,[event(10)]),item(124,[event(12)])]
        for kind in ('closed','stop'):
            batch=copy.deepcopy(items)
            if kind=='closed':batch[0]['issue']['state']='closed'
            p=self.plan(batch,self.active(),stops=[d.issue_subject(PROJECT['repo'],97)] if kind=='stop' else [])
            self.assertEqual(p['candidate']['subject'],d.issue_subject(PROJECT['repo'],124))

    def test_busy_and_unknown_round_never_release(self):
        p=self.plan([item(97,[event(10),event(11,'unlabeled')],labels=()),item(124,[event(12)])],
                    self.active(),busy=[d.issue_subject(PROJECT['repo'],97)])
        self.assertIsNone(p['candidate'])
        self.assertTrue(p['state']['active'])
        self.assertIsNone(self.plan([item(124,[event(12)])],busy=['another/repo#1'])['candidate'])

    def test_cycles_and_unrelated_label_removal(self):
        p=self.plan([item(97,[event(10),event(11,'unlabeled',label=FIX)])],self.active())
        self.assertIsNone(p['candidate'])
        self.assertTrue(p['state']['active'])
        p=self.plan([item(97,[event(10),event(11,'unlabeled'),event(12)])],self.active())
        self.assertEqual(p['candidate']['event']['id'],12)

    def check_label_order(self, fix_id, removal_id):
        rows=[item(97,[event(10),event(fix_id,label=FIX),
                      event(removal_id,'unlabeled')],labels=(FIX,))]
        # A live round must finish before the queued fix can be delivered.
        busy=self.plan(rows,self.active(),busy=[d.issue_subject(PROJECT['repo'],97)])
        self.assertIsNone(busy['candidate'])
        self.assertEqual(busy['state']['active'],d.upgraded(self.active())['active'])
        p=self.plan(rows,busy['state'])
        self.assertIsNotNone(p['candidate'])
        self.assertEqual(p['candidate']['event']['id'],fix_id)
        self.assertEqual(self.plan(rows,p['state'])['candidate']['event']['id'],fix_id)
        with tempfile.TemporaryDirectory() as td:
            saved=d.deliver(Path(td),p['state'],p['candidate'],lambda c:None,lambda c:True)
            self.assertIsNone(self.plan(rows,saved)['candidate'])
            self.assertIsNone(self.plan(rows,self.plan(rows,saved)['state'])['candidate'])

    def test_fix_before_task_removal(self):
        self.check_label_order(12,13)

    def test_fix_after_task_removal(self):
        self.check_label_order(13,12)



    def test_owner_stop_survives_request_removal(self):
        rows=[item(97,[event(10),event(12)])]
        stopped=self.plan(rows,self.active(),stops=[d.subject(rows[0])])
        self.assertIn(d.subject(rows[0]),stopped['state']['stopped'])
        self.assertIsNone(self.plan(rows,stopped['state'])['candidate'])

    def test_trusted_accounts_agree_on_admission_release_and_history(self):
        for login in (PROJECT['owner'].upper(),PROJECT['bot'].upper(),'outsider'):
            rows=[item(97,[event(10,actor=login)])]
            expected=login.lower() in d.trusted_accounts(PROJECT)
            self.assertEqual(bool(self.plan(rows)['candidate']),expected)
            rows[0]['events'].append(event(11,'unlabeled',actor=login))
            rows[0]['issue']['labels']=[]
            self.assertEqual(self.plan(rows,self.active())['state']['active'] == {},expected)
            class Fake:
                def observe(self,s):return rows
                def busy(self):return set()
            with tempfile.TemporaryDirectory() as td:
                record=d.poll({},Path(td),True,Fake())
                self.assertTrue(record['ok'])
                self.assertTrue(all(e['trusted']==expected for e in record['observed']))

    def test_global_slot_across_projects(self):
        p=self.plan([item(1,[event(1)],repo='a/repo'),item(2,[event(2)],repo='b/repo')])
        self.assertEqual(p['candidate']['subject'],'a/repo#1')

class Capacity(unittest.TestCase):
    def test_configured_capacity_and_dedup(self):
        rows = [item(n, [event(n)]) for n in range(1, 5)]
        for limit in (1, 2, 3):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as td:
                saved = state()
                for index in range(limit):
                    result = d.plan(rows, saved, set(), set(), limit)
                    self.assertEqual(result['candidate']['subject'], d.subject(rows[index]))
                    saved = d.deliver(Path(td), result['state'], result['candidate'],
                                      lambda c: None, lambda c: True)
                self.assertIsNone(d.plan(rows, saved, set(), set(), limit)['candidate'])
                self.assertEqual(len(saved['active']), limit)

    def test_unknown_stop_and_continuation_are_per_issue(self):
        rows = [item(1, [event(1), event(5, 'unlabeled')], labels=()),
                item(2, [event(2), event(6, label=FIX)], labels=(TASK, FIX)),
                item(3, [event(3)])]
        with tempfile.TemporaryDirectory() as td:
            saved = state()
            for row in rows[:2]:
                result = d.plan([item(row['issue']['number'], [row['events'][0]])], saved, set(), set(), 2)
                saved = d.deliver(Path(td), result['state'], result['candidate'],
                                  lambda c: None, lambda c: True)
            result = d.plan(rows, saved, {d.subject(rows[0])}, {d.subject(rows[0])}, 2)
            self.assertEqual(result['candidate']['event']['id'], 6)
            continued = d.deliver(Path(td), result['state'], result['candidate'],
                                  lambda c: None, lambda c: True)
            self.assertEqual(len(continued['active']), 2)
            self.assertIn(d.subject(rows[0]), continued['active'])
            self.assertIsNone(d.plan(rows, continued, {d.subject(rows[0])}, set(), 2)['candidate'])
            released = d.plan(rows, continued, set(), {d.subject(rows[0])}, 2)
            self.assertEqual(released['candidate']['subject'], d.subject(rows[2]))
            self.assertIn(d.subject(rows[0]), released['state']['stopped'])

    def test_legacy_slot_and_pending_upgrade_without_duplicate(self):
        legacy = Admission().active()
        rows = [item(97, [event(10)]), item(124, [event(12)])]
        result = d.plan(rows, legacy, set(), set(), 2)
        self.assertEqual(result['candidate']['event']['id'], 12)
        self.assertEqual(result['state']['active'][d.subject(rows[0])]['event_id'], 10)
        self.assertEqual(result['state']['sent'], legacy['sent'])
        self.assertEqual(legacy['active']['event_id'], 10)

    def test_pending_failure_keeps_slots_and_defers_admission(self):
        rows = [item(n, [event(n)]) for n in (1, 2, 3)]
        class Fake:
            posted = []
            def observe(self, s): return rows
            def busy(self): return set()
            def accepted(self, c): return c['subject'] == d.subject(rows[1])
            def post(self, c):
                self.posted.append(c['subject'])
                raise TimeoutError('private diagnostic')
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            candidate = d.plan(rows, state(), set(), set())['candidate']
            with self.assertRaises(TimeoutError):
                d.deliver(folder, state(), candidate, Fake().post, lambda c: False)
            backend = Fake()
            first = d.poll({'max_active': 2}, folder, backend=backend)
            self.assertFalse(first['ok'])
            saved = json.loads((folder/d.FILES['state']).read_text())
            self.assertIn(d.subject(rows[0]), saved['pending'])
            self.assertNotIn(d.event_key(PROJECT['repo'], 2), saved['sent'])
            self.assertEqual(len(saved['active']), 1)
            d.poll({'max_active': 2}, folder, backend=backend)
            saved = json.loads((folder/d.FILES['state']).read_text())
            self.assertNotIn(d.event_key(PROJECT['repo'], 3), saved['sent'])

    def test_busy_union_lowering_and_independent_release(self):
        rows = [item(n, [event(n)]) for n in (1, 2, 3)]
        with tempfile.TemporaryDirectory() as td:
            saved = state()
            for row in rows[:2]:
                result = d.plan([row], saved, set(), set(), 3)
                saved = d.deliver(Path(td), result['state'], result['candidate'],
                                  lambda c: None, lambda c: True)
            # An active lane also in the hub counts once; an unrelated hub lane counts too.
            self.assertIsNotNone(d.plan(rows, saved, {d.subject(rows[0])}, set(), 3)['candidate'])
            self.assertIsNone(d.plan(rows, saved, {'other/repo#1'}, set(), 3)['candidate'])
            self.assertIsNone(d.plan(rows, saved, set(), set(), 1)['candidate'])
            self.assertEqual(len(saved['active']), 2)
            rows[1]['issue']['state'] = 'closed'
            released = d.plan(rows, saved, {d.subject(rows[0])}, set(), 2)
            self.assertEqual(released['candidate']['subject'], d.subject(rows[2]))
            self.assertEqual(set(released['state']['active']), {d.subject(rows[0])})

    def test_old_pending_is_preserved_on_preview_and_reconciled_once(self):
        c = self_candidate()
        old = dict(state(), active={'subject': c['subject'], 'event_id': 1}, pending=c)
        class Fake:
            def observe(self, s): return [item(1, [event(1)])]
            def busy(self): return set()
            def accepted(self, c): return True
            def post(self, c): raise AssertionError('already routed')
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            path = folder/d.FILES['state']
            d.atomic(path, old)
            before = path.read_bytes()
            self.assertTrue(d.poll({}, folder, True, Fake())['ok'])
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue(d.poll({}, folder, backend=Fake())['ok'])
            saved = json.loads(path.read_text())
            self.assertEqual(saved['pending'], {})
            self.assertEqual(saved['sent'], [c['key']])
            self.assertEqual(set(saved['active']), {c['subject']})
            self.assertTrue(d.poll({}, folder, backend=Fake())['ok'])
            self.assertEqual(json.loads(path.read_text()), saved)

    def test_invalid_capacity_never_changes_slots_or_delivers(self):
        class Fake:
            def observe(self, s): raise AssertionError('settings must fail before querying')
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            path = folder/d.FILES['state']
            d.atomic(path, Admission().active())
            before = path.read_bytes()
            self.assertFalse(d.poll({'max_active': False}, folder, backend=Fake())['ok'])
            self.assertEqual(path.read_bytes(), before)

    def test_capacity_settings_fail_closed(self):
        self.assertEqual(d.capacity({}), d.DEFAULT_MAX_ACTIVE)
        for value in (0, -1, True, '3', 2.5, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                d.capacity({'max_active': value})
        self.assertEqual(d.capacity({'max_active': 3}), 3)

class SlotFaults(unittest.TestCase):
    def test_missing_origin_is_isolated(self):
        original = Admission().active()
        result = d.plan([item(97, []), item(2, [event(20)])], original, set(), set(), 2)
        self.assertEqual(result['candidate']['subject'], 'example/project#2')
        self.assertTrue(any(x['reason'] == d.Reason.ACTIVE_EVENT_MISSING for x in result['decisions']))
        self.assertIn('example/project#97', result['state']['active'])

    def test_missing_project_is_reported_and_retained(self):
        result = d.plan([item(2, [event(20)])], Admission().active(), set(), set(), 2)
        self.assertTrue(any(x['reason'] == d.Reason.ACTIVE_OBSERVATION_MISSING for x in result['decisions']))
        self.assertIn('example/project#97', result['state']['active'])

    def test_pending_query_does_not_admit_in_either_mode(self):
        candidate = self_candidate()
        class Fake:
            def observe(self, s): return [item(1, [event(1)], state='closed'), item(2, [event(2)])]
            def busy(self): return set()
            def accepted(self, c): return True
            def post(self, c): raise AssertionError('must not post')
        for preview in (True, False):
            with self.subTest(preview=preview), tempfile.TemporaryDirectory() as td:
                folder = Path(td)
                original = d.upgraded(state())
                original['active'][candidate['subject']] = {'subject':candidate['subject'], 'event_id':1}
                original['pending'][candidate['subject']] = candidate
                d.atomic(folder/d.FILES['state'], original)
                result = d.poll({}, folder, preview, Fake())
                self.assertTrue(result['ok'])
                self.assertFalse(any(x['reason'] == d.Reason.ELIGIBLE for x in result['decisions']))

class Delivery(unittest.TestCase):
    def test_pending_survives_lost_response_and_reconciles(self):
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td)
            calls=[]
            def post(candidate):
                calls.append(candidate['key'])
                raise TimeoutError('private diagnostic must never enter history')
            with self.assertRaises(TimeoutError):
                d.deliver(folder,state(),self_candidate(),post,lambda c:False)
            saved=json.loads((folder/d.FILES['state']).read_text())
            self.assertEqual(saved['pending'][d.issue_subject(PROJECT['repo'],1)]['key'],d.event_key(PROJECT['repo'],1))
            done=d.deliver(folder,saved,saved['pending'][d.issue_subject(PROJECT['repo'],1)],post,lambda c:True)
            self.assertEqual(done['pending'], {})
            self.assertIn(d.event_key(PROJECT['repo'],1),done['sent'])
            self.assertEqual(len(calls),1)

    def test_atomic_and_history(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'history.jsonl'
            d.history(p,{'ok':False,'error':'TimeoutError'})
            d.history(p,{'ok':True})
            self.assertEqual(len(p.read_text().splitlines()),2)
            self.assertEqual(p.stat().st_mode & 0o777,0o600)

def self_candidate():
    return d.plan([item(1,[event(1)])],state(),set(),set())['candidate']

class Orchestration(unittest.TestCase):
    def test_legacy_migration_preserves_slot_stops_and_dedup(self):
        migrated=d.import_legacy({'sent':['10'],'active_issue':97,'active_event_id':'10',
            'released_through':{'96':9},'stopped_issues':[95]},'example/project')
        self.assertEqual(migrated['sent'],[d.event_key(PROJECT['repo'],10)])
        self.assertEqual(migrated['active']['subject'],d.issue_subject(PROJECT['repo'],97))
        self.assertNotIn('cutoffs',migrated)
        self.assertEqual(migrated['stopped'],['example/project#95'])
        with self.assertRaises(ValueError):d.import_legacy({'active_issue':97},'example/project')

    def test_old_cutoff_cannot_discard_queued_fix_on_import_and_poll(self):
        rows=[item(97,[event(10),event(12,label=FIX),event(13,'unlabeled')],
                   labels=(FIX,))]
        class Fake:
            accepted_keys=set()
            posted=[]
            def observe(self,s):return rows
            def busy(self):return set()
            def accepted(self,c):return c['key'] in self.accepted_keys
            def post(self,c):self.posted.append(c['key']);self.accepted_keys.add(c['key'])
        migrated=d.import_legacy({'sent':['10'],'active_issue':97,'active_event_id':10,
            'released_through':{'97':13},'stopped_issues':[95]},'example/project')
        for old in (migrated,dict(migrated,cutoffs={d.issue_subject(PROJECT['repo'],97):13})):
            with self.subTest(old=old),tempfile.TemporaryDirectory() as td:
                folder=Path(td);backend=Fake();backend.accepted_keys=set();backend.posted=[]
                d.atomic(folder/d.FILES['state'],old)
                self.assertTrue(d.poll({},folder,backend=backend)['ok'])
                self.assertEqual(backend.posted,['example/project:12'])
                saved=json.loads((folder/d.FILES['state']).read_text())
                self.assertNotIn('cutoffs',saved)
                self.assertEqual(saved['stopped'],['example/project#95'])
                self.assertIn(d.event_key(PROJECT['repo'],10),saved['sent'])
                self.assertTrue(d.poll({},folder,backend=backend)['ok'])
                self.assertEqual(backend.posted,['example/project:12'])

    def test_cli_invalid_settings_and_lock_contention_are_audited(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);config=root/'settings.json';config.write_text('private-canary invalid json')
            env=dict(os.environ,AIWORK_DATA_DIR=td)
            argv=[sys.executable,str(ROOT/'bin/_label_dispatch.py'),'--config',str(config)]
            run=subprocess.run(argv,env=env,capture_output=True,text=True)
            self.assertEqual(run.returncode,1)
            self.assertNotIn('private-canary',run.stdout+run.stderr)
            folder=root/'label-dispatch'
            self.assertEqual(json.loads((folder/d.FILES['history']).read_text())['error'],'JSONDecodeError')
            with (folder/d.FILES['lock']).open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                run=subprocess.run(argv,env=env,capture_output=True,text=True)
            self.assertEqual(run.returncode,0)
            lines=(folder/d.FILES['history']).read_text().splitlines()
            self.assertEqual(json.loads(lines[-1])['decisions'][0]['reason'],d.Reason.LOCKED)

    def test_query_failure_records_only_error_class(self):
        class Broken:
            def observe(self, s):raise RuntimeError('private-value')
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td)
            record=d.poll({},folder,backend=Broken())
            self.assertFalse(record['ok'])
            self.assertEqual(record['error'],'RuntimeError')
            self.assertNotIn('private-value',(folder/d.FILES['history']).read_text())
            self.assertFalse((folder/d.FILES['state']).exists())

    def test_preview_and_full_delivery_then_dedup(self):
        class Fake:
            accepted_keys=set()
            posted=[]
            def observe(self,s):return [item(1,[event(1)])]
            def busy(self):return set()
            def accepted(self,c):return c['key'] in self.accepted_keys
            def post(self,c):self.posted.append(c['key']);self.accepted_keys.add(c['key'])
        with tempfile.TemporaryDirectory() as td:
            folder=Path(td);backend=Fake()
            self.assertTrue(d.poll({},folder,True,backend)['ok'])
            self.assertFalse((folder/d.FILES['state']).exists())
            self.assertEqual(backend.posted,[])
            self.assertTrue(d.poll({},folder,backend=backend)['ok'])
            self.assertTrue(d.poll({},folder,backend=backend)['ok'])
            self.assertEqual(backend.posted,[d.event_key(PROJECT['repo'],1)])
            self.assertEqual(len((folder/d.FILES['history']).read_text().splitlines()),3)




    def test_manual_file_paths_drive_stop_and_persisted_state(self):
        # Run the documented discovery command; use its result as an operator would.
        manual=(ROOT/'docs/mac-host.md').read_text()
        self.assertIn('--local-files',manual)
        with tempfile.TemporaryDirectory() as td:
            env=dict(os.environ,AIWORK_DATA_DIR=td)
            run=subprocess.run([sys.executable,str(ROOT/'bin/_label_dispatch.py'),'--local-files'],
                               env=env,capture_output=True,text=True,check=True)
            files={k:Path(v) for k,v in json.loads(run.stdout).items()}
            row=item(97,[event(10),event(12)])
            class Fake:
                def observe(self,s):return [row]
                def busy(self):return set()
                def post(self,c):raise AssertionError('stopped issue must not dispatch')
            folder=files['state'].parent
            folder.mkdir(parents=True,exist_ok=True)
            d.atomic(files['state'],Admission().active())
            d.atomic(files['stops'],[d.subject(row)])
            self.assertTrue(d.poll({},folder,backend=Fake())['ok'])
            self.assertIn(d.subject(row),json.loads(files['state'].read_text())['stopped'])
            d.atomic(files['stops'],[])
            self.assertTrue(d.poll({},folder,backend=Fake())['ok'])

    def test_observe_unrouted_family_labels_records_reason(self):
        for family in ('openai', 'opneai'):
            for base in (TASK, FIX):
                with self.subTest(family=family, base=base):
                    label = base + ':' + family
                    row = item(1, [event(1, label=label)], (label,))
                    backend = d.Backend({'projects': [PROJECT]})
                    def api(project, path):
                        if path.startswith(d.ISSUES_ROUTE + '?'):
                            return [row['issue']] if ('labels=' not in path or
                                d.urllib.parse.quote(label, safe='') in path) else []
                        return row['events']
                    backend.api = api
                    backend.busy = lambda: set()
                    with tempfile.TemporaryDirectory() as td:
                        record = d.poll({}, Path(td), True, backend)
                        self.assertTrue(record['ok'])
                        self.assertEqual(record['decisions'], [{
                            'subject': d.subject(row), 'event_id': 1,
                            'reason': d.Reason.UNROUTED}])
                        self.assertEqual(record['observed'][0]['label'], label)

    def test_observe_backfills_active_outside_open_labels(self):
        for status,labels in [('closed',()),('open',())]:
            with self.subTest(status=status):
                backend=d.Backend({'projects':[PROJECT]})
                calls=[]
                def api(project,path):
                    calls.append(path)
                    if path.startswith(d.ISSUES_ROUTE+'?'):return []
                    if path==d.issue_path(97):return item(97,[],labels,status)['issue']
                    if path.startswith(d.issue_path(97,d.EVENTS_SUFFIX)+'?'):
                        return [event(10),event(11,'unlabeled')]
                    self.fail('unexpected query '+path)
                backend.api=api
                rows=backend.observe(Admission().active())
                self.assertEqual(len(rows),1)
                self.assertIn(d.issue_path(97),calls)
                result=d.plan(rows,Admission().active(),set(),set())
                self.assertEqual(result['state']['active'], {})

    def test_observe_backfills_every_active_issue(self):
        backend = d.Backend({'projects': [PROJECT]})
        numbers = (7, 8, 9)
        saved = d.upgraded(state())
        saved['active'] = {d.issue_subject(PROJECT['repo'], n):
                           {'subject': d.issue_subject(PROJECT['repo'], n), 'event_id': n}
                           for n in numbers}
        def api(project, path):
            if path.startswith(d.ISSUES_ROUTE + '?'): return []
            n = int(path.split('/')[1].split('?')[0])
            if '/events?' in path: return [event(n)]
            return item(n, [], state='closed')['issue']
        backend.api = api
        rows = backend.observe(saved)
        self.assertEqual({r['issue']['number'] for r in rows}, set(numbers))
        self.assertEqual(d.plan(rows, saved, set(), set(), 3)['state']['active'], {})

    def test_pagination_and_pr_fix_observation(self):
        # #245 第 17 条：issues 列表混着 PR，写代码标签打在 PR 上不派活。
        backend=d.Backend({'projects':[PROJECT]})
        pr={'number':1,'state':'open','labels':[{'name':FIX}],'pull_request':{}}
        unrelated={'number':2,'state':'open','labels':[{'name':'help wanted'}]}
        issue={'number':3,'state':'open','labels':[{'name':FIX}]}
        calls=[]
        def api(project,path):
            calls.append(path)
            if path.startswith(d.ISSUES_ROUTE+'?'):
                return ([unrelated] * 100 if '&page=1' in path else [pr,issue])
            return [event(3,label=FIX)]
        backend.api=api
        rows=backend.observe(state())
        self.assertEqual({r['issue']['number'] for r in rows},{3},'PR 上的派活标签不进派活')
        self.assertTrue(any('page=2' in path for path in calls))
        self.assertFalse(any(d.issue_path(1, d.EVENTS_SUFFIX) in path for path in calls))
        self.assertFalse(any(d.issue_path(2, d.EVENTS_SUFFIX) in path for path in calls))
        self.assertIsNotNone(d.plan(rows,state(),set(),set())['candidate'])
        self.assertTrue(all('per_page=100' in path for path in calls))

    def test_plan_rejects_a_pr_row_even_from_persisted_state(self):
        row=item(1,[event(1,label=FIX)],(FIX,))
        row['issue']['pull_request']={}
        result=d.plan([row],state(),set(),set())
        self.assertIsNone(result['candidate'])
        self.assertTrue(any(x['reason']==d.Reason.NOT_ISSUE for x in result['decisions']))
        s=state();s['active']={'subject':d.subject(row),'event_id':1}
        result=d.plan([row],s,set(),set())
        self.assertEqual(result['state']['active'],{},'旧状态里的 PR 占位要放掉，不能永远占坑')
        self.assertTrue(any(x['reason']==d.Reason.NOT_ISSUE for x in result['decisions']))

    def test_review_label_is_not_a_write_code_label(self):
        self.assertIsNone(d.label_kind('aiwork:review'))
        self.assertIsNone(d.label_kind('aiwork:review:xiaomi'))
        self.assertEqual(d.label_kind(TASK),'aiwork:task')

    def test_hub_query_treats_unknown_and_queued_as_busy(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'hub.db'
            with sqlite3.connect(p) as db:
                db.execute("create table runs(lane text,state text,rule text default 'legacy')")
                db.executemany('insert into runs(lane,state) values(?,?)',[
                    ('a/repo#1','done'),('a/repo#2','unknown'),('b/repo#1','queued')])
            self.assertEqual(d.Backend({'hub_db':str(p),'projects':[PROJECT]}).busy(),{'a/repo#2','b/repo#1'})

    def test_family_busy_lane_blocks_repeat_dispatch(self):
        project=dict(PROJECT,builder_rules={'openai':'codex-builder'})
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/'hub.db'
            with sqlite3.connect(path) as db:
                db.execute('create table runs(rule text,lane text,state text)')
                db.execute("insert into runs values('codex-builder','example/project#1','queued')")
            busy=d.Backend({'hub_db':str(path),'projects':[project]}).busy()
            self.assertEqual(busy,{'example/project#1'})
            row=item(1,[event(1)])
            self.assertIsNone(d.plan([row],state(),busy,set(),3)['candidate'])

    def test_other_rule_is_separate_and_empty_lane_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'hub.db'
            with sqlite3.connect(p) as db:
                db.execute('create table runs(rule text,lane text,state text)')
                db.executemany('insert into runs values(?,?,?)', [
                    ('legacy','example/project#1','queued'),
                    ('another','example/project#1','unknown')])
            backend=d.Backend({'hub_db':str(p),'projects':[PROJECT]})
            self.assertEqual(backend.busy(), {'example/project#1', ('other_rule','another','example/project#1')})
            with sqlite3.connect(p) as db:
                db.execute("insert into runs values('serial','','queued')")
            with self.assertRaisesRegex(ValueError, d.Reason.HUB_LANE_UNMAPPED): backend.busy()

    def test_family_delivery_is_acknowledged_only_by_its_configured_rule(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'hub.db'
            candidate = self_candidate()
            label = 'aiwork:task:xiaomi'
            candidate['event']['label']['name'] = label
            candidate['project']['builder_rules'] = {'xiaomi': 'mimo-builder'}
            backend = d.Backend({'hub_db': str(path), 'source': 'labels'})
            with sqlite3.connect(path) as db:
                db.execute('create table runs(id integer, rule text)')
                db.execute('create table run_events(run_id integer, event_id integer)')
                db.execute('create table events(id integer, source text, key text)')
                db.execute('insert into events values(1, ?, ?)', ('labels', candidate['key']))
                db.execute('insert into run_events values(1, 1)')
                db.execute('insert into runs values(1, ?)', ('legacy',))
            self.assertFalse(backend.accepted(candidate))
            with sqlite3.connect(path) as db:
                db.execute('update runs set rule = ?', ('mimo-builder',))
            self.assertTrue(backend.accepted(candidate))

    def test_reference_written_before_event_and_stable_event_key(self):
        class Response:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def read(self):return b'{"routed":1}'
        with tempfile.TemporaryDirectory() as td:
            config=Path(td)/'hub.json'
            config.write_text(json.dumps({'url':'http://127.0.0.1:3350','source':{'key':'fixture'}}))
            backend=d.Backend({'hub_config':str(config)})
            backend.pages=lambda *args:[]
            related = [{'pull_request': {'number': 2}, 'comments': [], 'reviews': [{'body': 'fixture'}]}]
            backend.admission=lambda c:(c['issue'], [], related)
            c=self_candidate();c['project'].update(reference_root='/reference',reference_command=['writer'])
            actions=[]
            class Opener:
                def open(self,req,timeout):
                    payload=json.loads(req.data);actions.append(payload['id']);return Response()
            backend.open=Opener()
            references = []
            with patch.object(d,'command',side_effect=lambda argv,payload:(
                    references.append(payload['data']), actions.append(payload['path']))):
                backend.post(c)
            self.assertEqual(references[0]['pull_requests'], related)
            self.assertEqual(actions,['/reference/'+d.issue_path(1)+'/'+d.REFERENCE_LABEL_PREFIX+'1'+d.REFERENCE_SUFFIX,d.event_key(PROJECT['repo'],1)])


class PollFaultReporting(unittest.TestCase):
    def test_candidate_read_failure_reports_subject_and_keeps_other_delivery(self):
        backend=d.Backend({'projects':[PROJECT]})
        backend.pages=lambda p,path: ([item(1,[])['issue'],item(2,[])['issue']]
            if path.startswith('issues?') else [event(2)] if path.startswith('issues/2/')
            else (_ for _ in ()).throw(TimeoutError('private diagnostic')))
        backend.busy=lambda:set()
        backend.post=lambda c:None
        backend.accepted=lambda c:True
        with tempfile.TemporaryDirectory() as td:
            result=d.poll({'max_active':2},Path(td),backend=backend)
            self.assertFalse(result['ok'])
            self.assertEqual(result['errors'][0]['subject'],'example/project#1')
            self.assertEqual(result['errors'][0]['error'],'TimeoutError')
            self.assertNotIn('private diagnostic',json.dumps(result))
            self.assertIn('example/project:2',json.loads((Path(td)/d.FILES['state']).read_text())['sent'])

    def test_active_faults_fail_poll_and_keep_slot(self):
        for rows,reason in (([], d.Reason.ACTIVE_OBSERVATION_MISSING),([item(97,[])], d.Reason.ACTIVE_EVENT_MISSING)):
            class Fake:
                def observe(self,s):return rows
                def busy(self):return set()
            with self.subTest(reason=reason),tempfile.TemporaryDirectory() as td:
                folder=Path(td);d.atomic(folder/d.FILES['state'],Admission().active())
                result=d.poll({},folder,backend=Fake())
                self.assertFalse(result['ok'])
                self.assertIn(reason,[x['reason'] for x in result['decisions']])
                self.assertIn('example/project#97',json.loads((folder/d.FILES['state']).read_text())['active'])

    def test_empty_lane_reason_survives_poll(self):
        backend=d.Backend({'projects':[PROJECT]})
        backend.observe=lambda s:[]
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/'hub.db';backend.config['hub_db']=str(path)
            with sqlite3.connect(path) as db:
                db.execute('create table runs(rule text,lane text,state text)')
                db.execute("insert into runs values('serial','','queued')")
            result=d.poll({},Path(td),backend=backend)
            self.assertFalse(result['ok'])
            self.assertEqual(result['reason'],d.Reason.HUB_LANE_UNMAPPED)

if __name__=='__main__': unittest.main()
