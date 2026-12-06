"""The total runner must reject omitted unittest instances, not just empty runs."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _no_egress  # noqa: E402,F401

from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "import unittest\nimport _no_egress\n"
ONE = "class First(unittest.TestCase):\n    def test_first(self): pass\n"
MAIN = "if __name__ == '__main__': unittest.main()\n"


class SuiteAudit(unittest.TestCase):
    def run_suite(self, source, *, limit="20"):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            shutil.copytree(ROOT / "bin", root / "bin")
            tests = root / "tests"
            tests.mkdir()
            for helper in (ROOT / "tests").glob("_*.py"):
                shutil.copy2(helper, tests / helper.name)
            (tests / "test_probe.py").write_text(PREFIX + source)
            runner = root / "bin/rust-check-review-tooling"
            source = re.sub(r"SUITES=\(\n.*?\n\)",
                            'SUITES=(\n  "probe|python3|$ROOT/tests/test_probe.py|1"\n)',
                            runner.read_text(), count=1, flags=re.S)
            runner.write_text(source)
            return subprocess.run(["bash", str(runner)], text=True,
                                  capture_output=True, timeout=35,
                                  env=dict(os.environ, SUITE_TIMEOUT=limit))

    def assert_rejected(self, result, *messages):
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        for message in messages:
            self.assertIn(message, result.stdout + result.stderr)

    def test_definition_after_main_is_reported_without_running_it(self):
        result = self.run_suite(ONE + MAIN +
            "class Late(unittest.TestCase):\n"
            "    def test_missing(self): raise AssertionError('MUST_NOT_RUN_LATE')\n")
        self.assert_rejected(result, "test_probe.py", "Late.test_missing")
        self.assertNotIn("MUST_NOT_RUN_LATE", result.stdout + result.stderr)

    def test_selection_cannot_hide_a_defined_test(self):
        result = self.run_suite(ONE +
            "class Hidden(unittest.TestCase):\n    def test_hidden(self): pass\n" +
            "if __name__ == '__main__': unittest.main(defaultTest='First')\n")
        self.assert_rejected(result, "Hidden.test_hidden")

    def test_inherited_instances_and_method_skip_are_accounted_for(self):
        result = self.run_suite(ONE +
            "class Child(First): pass\n"
            "class Skipped(unittest.TestCase):\n"
            "    @unittest.skip('fixture')\n    def test_skip(self): pass\n" + MAIN)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_class_fixture_skip_is_accounted_for(self):
        result = self.run_suite(ONE +
            "class NeedsFixture(unittest.TestCase):\n"
            "    @classmethod\n    def setUpClass(cls): raise unittest.SkipTest('fixture')\n"
            "    def test_skipped(self): raise AssertionError('MUST_NOT_RUN_SKIPPED')\n" + MAIN)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def module_skip_source(self):
        # A separate module must run a real case to retain the nonempty-run rule.
        return (
            "import types, sys\n"
            "support = types.ModuleType('support')\nsys.modules['support'] = support\n"
            "exec(\"import unittest\\nclass First(unittest.TestCase):\\n"
            "    def test_first(self): pass\\n\", support.__dict__)\n"
            "First = support.First\n"
            "def setUpModule(): raise unittest.SkipTest('fixture')\n"
            "class NeedsFixture(unittest.TestCase):\n"
            "    def test_skipped(self): raise AssertionError('MUST_NOT_RUN_SKIPPED')\n"
            "    def test_missing(self): raise AssertionError('MUST_NOT_RUN_SKIPPED')\n")

    def test_module_fixture_skip_is_accounted_for(self):
        result = self.run_suite(self.module_skip_source() + MAIN)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_class_skip_does_not_cover_unselected_or_late_tests(self):
        skipped = ("class NeedsFixture(unittest.TestCase):\n"
                   "    @classmethod\n    def setUpClass(cls): raise unittest.SkipTest('fixture')\n"
                   "    def test_selected(self): pass\n"
                   "    def test_missing(self): pass\n")
        result = self.run_suite(ONE + skipped +
            "if __name__ == '__main__': unittest.main(defaultTest=['First', 'NeedsFixture.test_selected'])\n")
        self.assert_rejected(result, "NeedsFixture.test_missing")
        result = self.run_suite(ONE + skipped + MAIN +
            "class Late(unittest.TestCase):\n    def test_missing(self): pass\n")
        self.assert_rejected(result, "Late.test_missing")

    def test_module_skip_does_not_cover_unselected_or_late_tests(self):
        result = self.run_suite(self.module_skip_source() +
            "if __name__ == '__main__': unittest.main(defaultTest=['First', 'NeedsFixture.test_skipped'])\n")
        self.assert_rejected(result, "NeedsFixture.test_missing")
        result = self.run_suite(self.module_skip_source() + MAIN +
            "class Late(unittest.TestCase):\n    def test_missing(self): pass\n")
        self.assert_rejected(result, "Late.test_missing")

    def test_teardown_skip_does_not_cover_unselected_tests(self):
        for fixture in ("    @classmethod\n    def tearDownClass(cls): raise unittest.SkipTest('fixture')\n",
                        ""):
            with self.subTest(fixture=fixture):
                setup = "" if fixture else "def tearDownModule(): raise unittest.SkipTest('fixture')\n"
                result = self.run_suite(setup + ONE +
                    "class NeedsFixture(unittest.TestCase):\n" + fixture +
                    "    def test_selected(self): pass\n    def test_missing(self): pass\n"
                    "if __name__ == '__main__': unittest.main(defaultTest=['First', 'NeedsFixture.test_selected'])\n")
                self.assert_rejected(result, "NeedsFixture.test_missing")

    def test_custom_collection_is_ambiguous_instead_of_silently_accepted(self):
        result = self.run_suite(ONE +
            "class Hidden(unittest.TestCase):\n    def test_hidden(self): pass\n"
            "def load_tests(loader, tests, pattern):\n"
            "    return loader.loadTestsFromTestCase(First)\n" + MAIN)
        self.assert_rejected(result, "load_tests")

    def test_unstable_generated_inventory_is_rejected(self):
        result = self.run_suite(
            "import os\n"
            "Generated = type('Generated_' + str(os.getpid()), (unittest.TestCase,), "
            "{'test_generated': lambda self: None})\n" + MAIN)
        self.assert_rejected(result, "Generated_")

    def test_stable_generated_inventory_is_not_miscounted(self):
        result = self.run_suite(
            "Generated = type('Generated', (unittest.TestCase,), "
            "{'test_generated': lambda self: None})\n" + MAIN)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_empty_failure_and_early_success_stay_red(self):
        for source in (MAIN, ONE.replace("pass", "self.fail('fixture')") + MAIN,
                       ONE + "raise SystemExit(0)\n"):
            with self.subTest(source=source):
                self.assert_rejected(self.run_suite(source))

    def test_inventory_and_execution_share_the_deadline(self):
        for source in ("import time\ntime.sleep(30)\n" + ONE + MAIN,
                       ONE.replace("pass", "__import__('time').sleep(30)") + MAIN):
            with self.subTest(source=source):
                self.assert_rejected(self.run_suite(source, limit="0.5"), "rc=124")

    def test_child_python_does_not_inherit_the_observer(self):
        child = ("import unittest\nclass Child(unittest.TestCase):\n"
                 "    def test_child(self): pass\nunittest.main()\n")
        result = self.run_suite(ONE.replace("pass",
            "__import__('subprocess').run([__import__('sys').executable, '-c', "
            f"{child!r}], check=True)") + MAIN)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class SuiteGroups(unittest.TestCase):
    def manifest(self):
        source = (ROOT / "bin/rust-check-review-tooling").read_text()
        block = re.search(r"SUITES=\(\n(.*?)\n\)", source, re.S)[1]
        return [line.strip().strip('"').split('|') for line in block.splitlines()]

    def run_manifest(self, entries, *args, orphan=False, execute=False):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            shutil.copytree(ROOT / "bin", root / "bin")
            (root / "tests").mkdir()
            for helper in (ROOT / "tests").glob("_*.py"):
                shutil.copy2(helper, root / "tests" / helper.name)
            for entry in entries:
                path = root / "tests" / entry.split('|')[2].split('/')[-1]
                path.write_text("echo fixture-" + entry.split('|')[0] + "\n")
            if orphan:
                (root / "tests/test_orphan.py").touch()
            source = (ROOT / "bin/rust-check-review-tooling").read_text()
            block = 'SUITES=(\n' + '\n'.join('  "' + e + '"' for e in entries) + '\n)'
            source = re.sub(r"SUITES=\(\n.*?\n\)", lambda _: block, source, count=1, flags=re.S)
            runner = root / "bin/rust-check-review-tooling"
            runner.write_text(source)
            return subprocess.run(['bash', str(runner), *([] if execute else ['--coverage-only']), *args],
                                  capture_output=True, text=True, timeout=10,
                                  env=dict(os.environ, AIWORK_TEST_CONTEXT=''))

    def test_group_selection_survives_settings_reexec_and_default_still_runs_all(self):
        entries = [f'probe{i}|bash|$ROOT/tests/test_probe{i}.sh|{i}' for i in range(1, 5)]
        combined = []
        for group in range(1, 5):
            result = self.run_manifest(entries, '--group', str(group), '--timings', execute=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            names = re.findall(r' \| (probe[1-4]): fixture-', result.stdout)
            self.assertEqual(names, [f'probe{group}'])
            self.assertRegex(result.stderr, rf'^suite-seconds probe{group} [0-9]+\n$')
            combined.extend(names)
        result = self.run_manifest(entries, execute=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(re.findall(r' \| (probe[1-4]): fixture-', result.stdout), combined)
        self.assertEqual(result.stderr, '')

    def test_each_suite_has_exactly_one_ci_group(self):
        entries = self.manifest()
        self.assertTrue(all(len(e) == 4 for e in entries))
        self.assertEqual(len(entries), len({e[0] for e in entries}))
        self.assertEqual(len(entries), len({e[2] for e in entries}))
        workflow = (ROOT / '.github/workflows/ci.yml').read_text()
        import ast
        groups = ast.literal_eval(re.search(r'group: (\[[^\n]+\])', workflow)[1])
        self.assertEqual(len(groups), len(set(groups)))
        self.assertEqual(set(map(str, groups)), {e[3] for e in entries})
        for group in groups:
            self.assertEqual(subprocess.run(['bash', str(ROOT / 'bin/rust-check-review-tooling'),
                '--coverage-only', '--group', str(group)], capture_output=True).returncode, 0)

    def test_unregistered_suite_rejected_by_every_group(self):
        for group in range(1, 5):
            result = self.run_manifest(['probe|bash|$ROOT/tests/test_probe.sh|1'],
                                       '--group', str(group), orphan=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('test_orphan.py', result.stdout)

    def test_omitted_invalid_or_duplicate_assignment_is_rejected(self):
        good = 'probe|bash|$ROOT/tests/test_probe.sh|1'
        for entries in ([good.rsplit('|', 1)[0]], [good[:-1] + '5'],
                        [good, good], [good, good[:-1] + '2'],
                        [good, good.replace('probe|', 'other|')]):
            for args in ((), ('--group', '1')):
                with self.subTest(entries=entries, args=args):
                    result = self.run_manifest(entries, *args)
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn('Invalid suite groups', result.stderr)

    def test_unknown_empty_group_or_argument_is_rejected(self):
        good = ['probe|bash|$ROOT/tests/test_probe.sh|1']
        for args in (('--group', '2'), ('--group', '0'), ('--group', '5'),
                     ('--group',), ('--typo',)):
            self.assertNotEqual(self.run_manifest(good, *args).returncode, 0)


if __name__ == "__main__":
    unittest.main()
