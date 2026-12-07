#!/usr/bin/env python3
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _no_egress  # noqa: F401,E402

import json
import subprocess
import tempfile
from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bin'))
from _review_publication_filter import filter_report
from _leg_session import collect_review_diff


class PublicationFilterTests(unittest.TestCase):
    def test_real_git_diff_locations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            def git(*args):
                return subprocess.check_output(['git', '-C', directory, *args], text=True)
            git('init', '-q')
            git('config', 'user.email', 'test@example.invalid')
            git('config', 'user.name', 'Test')
            for name, text in [('a.py', 'context\nold\nend\n'), ('gone', 'deleted content\n'),
                               ('old name', 'rename me\n'), ('旧名', 'unicode\n')]:
                (root / name).write_text(text)
            git('add', '.')
            git('commit', '-qm', 'base')
            (root / 'a.py').write_text('context\nnew\nend\n')
            (root / 'gone').unlink()
            (root / 'empty').touch()
            (root / 'added').write_text('new\n')
            git('mv', 'old name', 'new name')
            git('mv', '旧名', '新名')
            git('add', '.')
            git('commit', '-qm', 'change')
            _, diff, changes = collect_review_diff(root, 'HEAD~', 'HEAD')
            cases = [
                (dict(kind='new_lines', path='a.py', line_start=2, line_end=2), True),
                (dict(kind='old_lines', path='a.py', line_start=2, line_end=2), True),
                (dict(kind='added_file', path='added'), True),
                (dict(kind='added_file', path='empty'), True),
                (dict(kind='deleted_file', path='gone'), True),
                (dict(kind='renamed_file', path='new name', old_path='old name'), True),
                (dict(kind='renamed_file', path='新名', old_path='旧名'), True),
                (dict(kind='new_lines', path='a.py', line_start=1, line_end=1), False),
                (dict(kind='new_lines', path='outside', line_start=2, line_end=2), False),
            ]
            for cause, retained in cases:
                with self.subTest(cause=cause):
                    finding = dict(severity='P1', cause=cause,
                                   location=dict(path='a.py', line_start=1, line_end=1),
                                   trigger='调用', rule='规则')
                    report = 'Conclusion: BLOCK\n```aiwork-findings\n' + json.dumps(
                        dict(version=1, findings=[finding])) + '\n```'
                    body, verdict, indices = filter_report(report, 'BLOCK', diff, changes)
                    self.assertEqual(verdict, 'BLOCK' if retained else 'PASS')
                    self.assertEqual('已按 P2 发布' in body, not retained)
            valid = dict(severity='P1', cause=cases[0][0],
                         location=dict(path='a.py', line_start=2, line_end=2),trigger='调用',rule='规则')
            missing = dict(valid)
            missing.pop('cause')
            report = 'Conclusion: BLOCK\n```aiwork-findings\n' + json.dumps(
                dict(version=1,findings=[valid,missing])) + '\n```'
            self.assertEqual(filter_report(report, 'BLOCK', diff, changes)[1], 'BLOCK')

    def test_missing_cause_downgrades_and_changes_block_to_pass(self):
        finding = dict(severity='P1', location=dict(path='a.py', line_start=1, line_end=1),
                       trigger='正常调用', rule='REVIEW-RULES.md 第二节')
        report = '发现问题\nConclusion: BLOCK\n```aiwork-findings\n' + json.dumps(
            dict(version=1, findings=[finding])) + '\n```\n'
        body, verdict, indices = filter_report(report, 'BLOCK', '')
        self.assertEqual(verdict, 'PASS')
        self.assertIn('未指明本单起因、已按 P2 发布', body)
        self.assertNotIn('Conclusion: BLOCK', body)

    def test_unreadable_list_keeps_block(self):
        for report in ('Conclusion: BLOCK', 'Conclusion: BLOCK\n```aiwork-findings\nbroken\n```'):
            body, verdict, indices = filter_report(report, 'BLOCK', '')
            self.assertEqual(verdict, 'BLOCK')
            self.assertTrue(body.startswith(report))
            self.assertIn('清单读不出，没核对', body)

    def test_needs_more_info_kept(self):
        report = 'Conclusion: NEEDS_MORE_INFO\n```aiwork-findings\n{"version":1,"findings":[]}\n```'
        self.assertEqual(filter_report(report, 'NEEDS_MORE_INFO', '')[1], 'NEEDS_MORE_INFO')

    def test_empty_block_kept(self):
        report = 'Conclusion: BLOCK\n```aiwork-findings\n{"version":1,"findings":[]}\n```'
        self.assertEqual(filter_report(report, 'BLOCK', '')[1], 'BLOCK')


class FallbackPublicationTests(unittest.TestCase):
    def test_only_three_explicit_cases_can_block(self):
        from _review_findings import FALLBACK_KINDS, fallback_requirement
        # Use the actual collector for the cause mapping below, not handmade Change fields.
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            def git(*args):
                return subprocess.check_output(['git','-C',directory,*args],text=True).strip()
            git('init','-q','-b','main');git('config','user.name','Fixture');git('config','user.email','test@example.invalid')
            git('commit','--allow-empty','-qm','base');base=git('rev-parse','HEAD')
            (root/'a.py').write_text('broken\n');git('add','.');git('commit','-qm','change');head=git('rev-parse','HEAD')
            _,diff,changes=collect_review_diff(root,base,head)
            for kind in [None,'unrelated',[],{},*FALLBACK_KINDS]:
                finding=dict(severity='P1',location=dict(path='a.py',line_start=1,line_end=1),
                    trigger='call it',rule='wrong result',cause=dict(kind='added_file',path='a.py'))
                if kind is not None:finding.update(fallback_kind=kind,fallback_evidence='verified sequence')
                report='Conclusion: BLOCK\n```aiwork-findings\n'+json.dumps(dict(version=1,findings=[finding]))+'\n```'
                body,verdict,down=filter_report(report,'BLOCK',diff,changes,fallback=True)
                self.assertEqual(verdict,'BLOCK' if isinstance(kind,str) and kind in FALLBACK_KINDS else 'PASS')
                self.assertEqual(down,[] if isinstance(kind,str) and kind in FALLBACK_KINDS else [0])
                if isinstance(kind,str) and kind in FALLBACK_KINDS:self.assertIn(kind,fallback_requirement())
            finding.update(fallback_kind='introduced',cause=dict(kind='added_file',path='untouched.py'))
            report='Conclusion: BLOCK\n```aiwork-findings\n'+json.dumps(dict(version=1,findings=[finding]))+'\n```'
            self.assertEqual(filter_report(report,'BLOCK',diff,changes,fallback=True)[1],'PASS')


if __name__ == '__main__':
    unittest.main()
