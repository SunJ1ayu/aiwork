#!/usr/bin/env python3
"""Structured leg findings are data, never a publication gate."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _no_egress  # noqa: F401,E402

import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
import _review_findings as findings


def finding(severity='P1', cause=None):
    value = dict(severity=severity,
                 location=dict(path='bin/example.py', line_start=12, line_end=14),
                 trigger='正常调用 example() 得到错误结果。',
                 rule='REVIEW-RULES.md 第二节第 1 条：结果错。')
    if severity == 'P1':
        value['cause'] = cause or dict(kind='new_lines', path='bin/example.py',
                                      line_start=12, line_end=14)
    return value


def report(items):
    return ('评审发现：正常调用时返回了错误结果，应返回正确结果。\nConclusion: BLOCK\n\n'
            '```aiwork-findings\n' + json.dumps(dict(version=1, findings=items), ensure_ascii=False)
            + '\n```\n')


class FindingsTest(unittest.TestCase):
    def test_complete_p1_p2_and_empty(self):
        for items in ([finding()], [finding('P2')], [finding(), finding('P2')], []):
            with self.subTest(items=items):
                parsed = findings.parse_findings(report(items))
                self.assertEqual(parsed['status'], 'ok')
                self.assertEqual(parsed['findings'], items)
                self.assertEqual(parsed['errors'], [])

    def test_missing(self):
        parsed = findings.parse_findings('没有发现。\nConclusion: PASS\n')
        self.assertEqual(parsed['status'], 'missing')
        self.assertIsNone(parsed['findings'])

    def test_invalid_format(self):
        for text in ('```aiwork-findings\nnot json\n```',
                     '```aiwork-findings\n{}\n```',
                     report([]) + report([]), report([]) + '后缀',
                     '```aiwork-findings\n{"version":1,"findings":[]}'):
            with self.subTest(text=text):
                self.assertEqual(findings.parse_findings(text)['status'], 'invalid')

    def test_p1_missing_cause_is_preserved(self):
        item = finding()
        del item['cause']
        parsed = findings.parse_findings(report([item]))
        self.assertEqual(parsed['status'], 'incomplete')
        self.assertEqual(parsed['findings'], [item])
        self.assertIn(dict(field='findings[0].cause', code='missing'), parsed['errors'])

    def test_all_cause_kinds(self):
        for cause in (dict(kind='new_lines', path='bin/a.py', line_start=2, line_end=2),
                      dict(kind='old_lines', path='bin/a.py', line_start=2, line_end=8),
                      dict(kind='added_file', path='bin/a.py'),
                      dict(kind='deleted_file', path='bin/a.py'),
                      dict(kind='renamed_file', path='bin/b.py', old_path='bin/a.py')):
            with self.subTest(cause=cause):
                parsed = findings.parse_findings(report([finding(cause=cause)]))
                self.assertEqual(parsed['status'], 'ok')
                self.assertEqual(parsed['findings'][0]['cause'], cause)

    def test_field_diagnostics(self):
        for key in ('severity', 'location', 'trigger', 'rule'):
            item = finding()
            del item[key]
            parsed = findings.parse_findings(report([item]))
            self.assertIn(dict(field=f'findings[0].{key}', code='missing'), parsed['errors'])
        for location in (dict(path='/tmp/a', line_start=1, line_end=1),
                         dict(path='../a', line_start=1, line_end=1),
                         dict(path='a', line_start=True, line_end=1),
                         dict(path='a', line_start=4, line_end=2)):
            item = finding()
            item['location'] = location
            self.assertEqual(findings.parse_findings(report([item]))['status'], 'incomplete')
        for value in (None, [], 'P1'):
            self.assertEqual(findings.parse_findings(report([value]))['status'], 'incomplete')

    def test_prompt_example_and_parser_share_contract(self):
        from test_review_pr import load_script
        publisher = load_script()
        pr = dict(head=dict(sha='a' * 40, ref='topic'), base=dict(sha='b' * 40, ref='main'))
        task = publisher.task_text(1, pr, 'c' * 40, ['bin/example.py'], 'diff', 'rules', 'none',
                                   rules_sha='d' * 40, repository='example/repo')
        self.assertIn(findings.requirement(), task)
        example = findings.requirement().split('```aiwork-findings\n', 1)[1].split('\n```', 1)[0]
        parsed = findings.parse_findings('实际检查 bin/example.py，发现返回错误。\nConclusion: BLOCK\n'
                                         + '```aiwork-findings\n' + example + '\n```\n')
        self.assertEqual(parsed['status'], 'ok')
        self.assertEqual(parsed['findings'][0]['severity'], 'P1')
        self.assertTrue(parsed['findings'][0]['rule'])

    def test_emit_saves_sidecar_without_affecting_terminal_result(self):
        from _review_result import load_result, sha256_file
        for text, status in ((report([finding(), finding('P2')]), 'ok'),
                             ('Conclusion: PASS\n', 'missing'),
                             ('Conclusion: PASS\n```aiwork-findings\nbroken\n```', 'invalid'),
                             (report([dict(severity='P1')]), 'incomplete')):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source = root / 'report.md'
                source.write_text(text)
                result = root / 'result.json'
                command = [sys.executable, str(ROOT / 'bin/_review_result.py'), 'emit',
                           '--result', str(result), '--run-id', 'sample', '--name', 'subcodex',
                           '--family', 'openai', '--adapter', 'subcodex', '--exit-code', '0',
                           '--task-sha256', 'sha256:' + 'a' * 64, '--report', str(source),
                           '--log', str(source)]
                emitted = subprocess.run(command, text=True, capture_output=True)
                self.assertEqual(emitted.returncode, 0, emitted.stderr)
                saved = json.loads(findings.sidecar_path(result).read_text())
                self.assertEqual(saved['status'], status)
                self.assertEqual(saved['report_sha256'], sha256_file(source))
                self.assertEqual(saved['result_sha256'], sha256_file(result))
                terminal = load_result(result)
                self.assertEqual(terminal['failure_kind'], 'none')
                self.assertIn(terminal['verdict'], ('PASS', 'BLOCK'))
                # A repeated terminal emit cannot overwrite the first report's record.
                source.write_text(report([]))
                again = subprocess.run(command, text=True, capture_output=True)
                self.assertEqual(again.returncode, 0, again.stderr)
                self.assertEqual(json.loads(findings.sidecar_path(result).read_text()), saved)


if __name__ == '__main__':
    unittest.main()
