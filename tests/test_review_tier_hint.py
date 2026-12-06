import _no_egress  # noqa: F401 -- suite must run without external egress
import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class HintTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = pathlib.Path(self.temp.name) / 'repo'
        self.repo.mkdir()
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        (self.repo / '.aiwork').mkdir()
        shutil.copy(ROOT / '.aiwork/policy.json', self.repo / '.aiwork/policy.json')
        self.base = self.commit('base.txt')
        self.remote = pathlib.Path(self.temp.name) / 'remote.git'
        self.git('clone', '-q', '--bare', str(self.repo), str(self.remote))
        self.git('remote', 'add', 'origin', str(self.remote))
        self.git('checkout', '-qb', 'topic')

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.repo, text=True).strip()

    def commit(self, path):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('fixture\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture')
        return self.git('rev-parse', 'HEAD')

    def hint(self, before='0' * 40, script=None):
        result = subprocess.run(['node', str(script or ROOT / 'bin/review-tier-hint.mjs'),
                                 'origin', self.git('rev-parse', 'HEAD'), before],
                                cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout + result.stderr

    def test_first_push(self):
        self.commit('README.md')
        self.assertIn('首次推送：documentation', self.hint())

    def test_documentation_to_code(self):
        before = self.commit('README.md')
        self.commit('workflow/example.md')
        out = self.hint(before)
        self.assertIn('documentation → code', out)
        self.assertIn('workflow/example.md', out)

    def test_code_to_high(self):
        before = self.commit('tool.py')
        self.commit('bin/subcodex')
        out = self.hint(before)
        self.assertIn('code → high', out)
        self.assertIn('bin/subcodex', out)

    def test_unchanged_and_lower(self):
        before = self.commit('README.md')
        self.commit('other.md')
        self.assertIn('当前档位：documentation', self.hint(before))
        high = self.commit('bin/subcodex')
        self.git('rm', 'bin/subcodex')
        self.git('commit', '-qm', 'remove fixture')
        self.assertIn('当前档位：documentation', self.hint(high))

    def test_missing_policy_does_not_block(self):
        self.git('checkout', '-q', 'main')
        self.git('rm', '.aiwork/policy.json')
        self.git('commit', '-qm', 'remove policy')
        self.git('push', '-q', 'origin', 'main')
        self.git('checkout', '-q', 'topic')
        self.assertIn('这次判断不了', self.hint())

    def test_branch_policy_is_not_used(self):
        self.commit('README.md')
        path = self.repo / '.aiwork/policy.json'
        policy = json.loads(path.read_text())
        policy['high'] = ['**']
        path.write_text(json.dumps(policy))
        self.git('add', '.')
        self.git('commit', '-qm', 'branch policy')
        self.assertIn('首次推送：code', self.hint())

    def test_same_review_plan_function(self):
        tools = pathlib.Path(self.temp.name) / 'tools'
        (tools / 'bin').mkdir(parents=True)
        shutil.copy(ROOT / 'bin/review-tier-hint.mjs', tools / 'bin')
        shutil.copytree(ROOT / 'gate', tools / 'gate')
        plan = tools / 'gate/review-plan.mjs'
        plan.write_text(plan.read_text().replace('tier, minimum,', "tier: 'changed-by-shared-function', minimum,"))
        self.commit('README.md')
        self.assertIn('changed-by-shared-function', self.hint(script=tools / 'bin/review-tier-hint.mjs'))


if __name__ == '__main__':
    unittest.main()
