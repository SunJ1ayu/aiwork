"""Reader-only scope; publication continues to use the complete PR diff."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
from _aiwork_config import program
from _leg_session import collect_review_diff, run, ReviewError


def previous_review(token, repository, number, config, head):
    if not isinstance(config, dict) or not config.get('summary_account'):
        return dict(reason='项目未登记汇总账号')
    try:
        result = subprocess.run([str(program('node')), str(Path(__file__).with_suffix('.mjs'))],
            input=json.dumps(dict(repository=repository, number=number, config=config, head=head)),
            env=dict(os.environ, GH_TOKEN=token), text=True, capture_output=True, timeout=60, check=True)
        value = json.loads(result.stdout)
        if not isinstance(value, dict):
            raise ValueError('invalid selection')
        return value
    except (OSError, ValueError, subprocess.SubprocessError):
        return dict(reason='上一轮汇总记录或改写事实读取失败')


@dataclass
class Scope:
    files: list
    diff: str
    changes: list
    previous: dict | None = None
    p1: list | None = None
    reason: str = ''
    fallback: bool = False


def review_scope(repo, pr, merge_base, files, diff, changes, *, selection):
    full = Scope(files, diff, changes, reason=selection.get('reason', ''))
    if selection.get('fallback'):
        full.fallback = True
        full.p1 = selection.get('p1')
        full.reason = '增量复审后兜底全审'
        return full
    if 'record' not in selection:
        return full
    record = selection['record']
    old = record['value']['head_sha']
    head = pr['head']['sha']
    def git(*args):
        return run(['git', '-C', str(repo), *args]).strip()
    try:
        git('merge-base', '--is-ancestor', old, head)
        # Transplant the previous PR tree onto the main already included in HEAD.
        # A clean merge removes main's contribution even when it touched the same
        # file. Conflicts/unsupported merge-tree fall back rather than omit edits.
        tree = git('merge-tree', '--write-tree', old, merge_base)
        scoped_files, scoped_diff, scoped_changes = collect_review_diff(repo, tree, head)
    except ReviewError:
        full.reason = '上一轮 head 不在当前历史中，或合入 main 的改动无法可靠分开'
        return full
    return Scope(scoped_files, scoped_diff, scoped_changes, previous=record, p1=selection['p1'])
