#!/usr/bin/env python3
"""Local settings through real entry points, with disposable config and providers."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _no_egress  # noqa: E402,F401
from _test_settings import write_programs, write_settings, write_platform_probe
from _runtime_cases import RUNTIME_CASES

import importlib.machinery
import importlib.util
import json
import re
import shlex
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))


def load_script(name):
    loader = importlib.machinery.SourceFileLoader('settings_' + name.replace('-', '_'), str(ROOT / 'bin' / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class BuilderRegistryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        for name in ('_aiwork_config.py', '_family_availability.py', '_label_dispatch.py',
                     '_programs.sh'):
            shutil.copy2(ROOT / 'bin' / name, self.bin / name)
        self.policy = self.root / '.aiwork/policy.json'
        self.policy.parent.mkdir()
        shutil.copy2(ROOT / '.aiwork/builder-schema.json', self.policy.parent / 'builder-schema.json')
        self.settings = self.root / 'settings'
        (self.settings / 'apps').mkdir(parents=True)
        (self.settings / 'review.env').write_text('location=external\n')
        self.env = dict(os.environ, AIWORK_CONFIG_DIR=str(self.settings))
        self.env.pop('AIWORK_BUILDER_FAMILY', None)
        self.env.pop('AIWORK_APPS_DIR', None)

    def probe(self, program, family=None):
        env = dict(self.env)
        if family is not None:
            env['AIWORK_BUILDER_FAMILY'] = family
        return subprocess.run([sys.executable, '-c',
            'import sys,json; sys.path.insert(0, sys.argv[1]); ' + program,
            str(self.bin)], env=env, capture_output=True, text=True, timeout=10)

    def test_one_policy_addition_drives_labels_role_and_isolation(self):
        policy = json.loads((ROOT / '.aiwork/policy.json').read_text())
        # Add a new family only in a deployed policy, without editing programs.
        policy['builders']['fixture-builder[bot]'] = {'family': 'fixture', 'role': 'build-fixture'}
        self.policy.write_text(json.dumps(policy))
        result = self.probe('import _aiwork_config as c, _label_dispatch as d; '
            'print(json.dumps([c.check_app_role("build"), d.LABELS["aiwork:task:fixture"], '
            'd.LABELS["aiwork:fix:fixture"]]))', 'fixture')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ['build-fixture', 'issues.task.fixture', 'issues.fix.fixture'])
        program = """
import _label_dispatch as d
project = {'repo':'example/project', 'owner':'owner', 'bot':'summary', 'rule':'legacy',
           'builder_rules':{'fixture':'new-rule'}, 'reference_root':'/references',
           'token_command':['token-fixture'], 'reference_command':['reference-fixture']}
d.validate({'source':'fixture', 'hub_db':'/db', 'hub_config':'/hub', 'projects':[project]})
row = {'project':project, 'issue':{'number':1, 'state':'open', 'labels':[{'name':'aiwork:task:fixture'}]},
       'events':[{'id':1, 'event':'labeled', 'actor':{'login':'owner'}, 'label':{'name':'aiwork:task:fixture'}}]}
state = {'sent':[], 'active':None, 'stopped':[]}
result = d.plan([row], state, set(), set())
assert result['candidate']['event']['label']['name'] == 'aiwork:task:fixture'
assert d.label_route(project, 'aiwork:task:fixture') == 'new-rule'
project['builder_rules'] = {'unregistered':'bad-route'}
try:
    d.validate({'source':'fixture', 'hub_db':'/db', 'hub_config':'/hub', 'projects':[project]})
except ValueError:
    pass
else:
    raise AssertionError('unknown family admitted')
"""
        routed = self.probe(program)
        self.assertEqual(routed.returncode, 0, routed.stderr)
        # Every registered role follows the same mismatch and missing-family guard.
        for family, role in self.registry_roles(policy).items():
            with self.subTest(family=family):
                good = self.probe('import _aiwork_config as c; print(c.check_app_role("build"))', family)
                self.assertEqual(good.returncode, 0, good.stderr)
                self.assertEqual(good.stdout.strip(), role)
                missing = self.probe('import _aiwork_config as c; c.check_app_role(' + repr(role) + ')')
                self.assertNotEqual(missing.returncode, 0)
                wrong = self.probe('import _aiwork_config as c; c.check_app_role(' + repr(role) + ')', 'absent')
                self.assertNotEqual(wrong.returncode, 0)
        (self.settings / 'apps/review.env').write_text('not a key')
        denied = self.probe('import _aiwork_config as c; c.check_app_role("build")', 'fixture')
        self.assertNotEqual(denied.returncode, 0)

    @staticmethod
    def registry_roles(policy):
        return {entry['family']: entry['role'] for entry in policy['builders'].values()}

    def test_shared_registry_schema_cases(self):
        import _aiwork_config as config
        cases = json.loads((ROOT / 'tests/fixtures/builder-registry.json').read_text())
        for case in cases:
            with self.subTest(case=case['name']):
                if 'families' in case:
                    self.assertEqual(config.builder_families(case['policy']), case['families'])
                else:
                    with self.assertRaises(config.ConfigError):
                        config.builder_families(case['policy'])

    def test_missing_malformed_and_legacy_policy_never_enable_dispatch_or_keys(self):
        self.policy.write_text((ROOT / '.aiwork/policy.json').read_text())
        (self.settings / 'review.env').write_text('location=local\n')
        allowed = self.probe('import _aiwork_config as c; c.check_app_role("review")')
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        for contents in (None, '{', '{}', '{"builders":{"bot":"openai"}}',
                         '{"builders":{"bot[bot]":{"family":"fixture","role":"review"}}}',
                         '{"builders":{"bot[bot]":{"family":"fixture","family":"other","role":"build-fixture"}}}'):
            with self.subTest(contents=contents):
                if contents is None:
                    if self.policy.exists():
                        self.policy.unlink()
                else:
                    self.policy.write_text(contents)
                for location, probe in (
                        ('external', 'import _label_dispatch'),
                        ('external', 'import _aiwork_config as c; c.check_app_role("build")'),
                        ('local', 'import _aiwork_config as c; c.check_app_role("review")')):
                    (self.settings / 'review.env').write_text('location=' + location + '\n')
                    result = self.probe(probe, 'fixture')
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, '')


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.d = Path(self.temp.name)
        self.config = self.d / 'settings'
        self.config.mkdir()
        write_programs(self.config)
        self.models = {'codex': 'gpt-fixture', 'cursor': 'composer-2.5',
                       'deepseek': 'deepseek-fixture',
                       'kimi': 'kimi-code/k3', 'mimo': 'mimo-v2.5-pro'}
        self.write_models()
        self.env = dict(os.environ, AIWORK_CONFIG_DIR=str(self.config), HOME=str(self.d / 'home'))
        for _, _, variable, *_ in RUNTIME_CASES:
            self.env.pop(variable, None)
        self.environment = patch.dict(os.environ, self.env, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_review_location_defaults_and_rejects_invalid_settings(self):
        import _aiwork_config as config
        self.assertEqual(config.review_location(), 'unisolated')
        settings = self.config / 'review.env'
        for value in ('local', 'external', 'unisolated'):
            settings.write_text('location=' + value + '\n')
            self.assertEqual(config.review_location(), value)
        for text in ('location=unknown\n', 'other=local\n', '',
                     'location=local\nlocation=external\n'):
            settings.write_text(text)
            with self.assertRaises(config.ConfigError):
                config.review_location()

    def test_isolated_machine_rejects_wrong_role_and_mixed_credentials(self):
        import _aiwork_config as config
        apps = self.config / 'apps'
        apps.mkdir()
        for location, allowed, denied in (('external', 'build', 'review'),
                                          ('local', 'review', 'build')):
            (self.config / 'review.env').write_text('location=' + location + '\n')
            config.check_app_role(allowed)
            with self.assertRaises(config.ConfigError):
                config.check_app_role(denied)
            wrong = apps / (denied + '.env')
            wrong.write_text('not a real credential')
            with self.assertRaises(config.ConfigError):
                config.check_app_role(allowed)
            wrong.unlink()
        (self.config / 'review.env').write_text('location=unisolated\n')
        config.check_app_role('build')
        config.check_app_role('review')

    def test_builder_role_families_match_project_policy(self):
        from _aiwork_config import builder_roles, builder_families
        policy = json.loads((ROOT / '.aiwork/policy.json').read_text())
        self.assertEqual(set(builder_roles()), set(builder_families(policy).values()))

    def test_explicit_builder_role_must_match_dispatch_family(self):
        import _aiwork_config as config
        roles = config.builder_roles()
        for family, selected in roles.items():
            with unittest.mock.patch.dict(os.environ, {'AIWORK_BUILDER_FAMILY': family}):
                self.assertEqual(config.check_app_role(selected), selected)
                for role in set(roles.values()) - {selected}:
                    with self.assertRaises(config.ConfigError):
                        config.check_app_role(role)

    def test_external_review_rejected_before_any_github_access(self):
        (self.config / 'review.env').write_text('location=external\n')
        for options in (['--auto', '--builder-family', 'openai'], ['--leg', 'subcodex'],
                        ['--retry-publish', 'fixture-run'], ['--dry-run']):
            with self.subTest(options=options):
                result = subprocess.run([sys.executable, str(ROOT / 'bin/review-pr'), '12',
                                         '--repo', 'fixture/project', *options], env=self.env,
                                        capture_output=True, text=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('派活方', result.stderr)

    def write_models(self):
        (self.config / 'models.env').write_text(''.join(f'{k}={v}\n' for k, v in self.models.items()))

    def invoke_config(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'bin/aiwork-config'), *args],
                              env=self.env, capture_output=True, text=True, timeout=10)

    def test_public_test_startup_clears_inherited_review_context(self):
        inherited = {'AIWORK_REVIEW_PR': '1', 'AIWORK_REVIEW_FUTURE': 'fixture',
                     'PANEL_DIFF_BASE': 'fixture'}
        control = {'TEST_REVIEW_WORKSPACE_CASE': 'write-boundary'}
        keys = [*inherited, *control, 'AIWORK_CONFIG_DIR', 'AIWORK_DATA_DIR']
        output = f'print(json.dumps({{k: os.environ[k] for k in {keys!r} if k in os.environ}}))'
        probe = self.d / 'startup.py'
        probe.write_text(f'import sys\nsys.path.insert(0, {str(ROOT / "tests")!r})\n'
                         'import _no_egress\nimport json, os\n'
                         + output + '\n')
        shell = self.d / 'startup.sh'
        shell.write_text(f'. {ROOT / "tests/_no-egress.sh"}\n'
                         f'exec {sys.executable} -c "import json, os; {output}"\n')
        for command in ([sys.executable, str(probe)], ['bash', str(shell)]):
            with self.subTest(command=command[0]):
                result = subprocess.run(command, env=dict(self.env, **inherited, **control),
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                environment = json.loads(result.stdout)
                for key in inherited:
                    self.assertNotIn(key, environment)
                for key, value in control.items():
                    self.assertEqual(environment[key], value)
                self.assertNotEqual(environment['AIWORK_CONFIG_DIR'], str(self.config))
                self.assertNotEqual(environment['AIWORK_DATA_DIR'], self.env['AIWORK_DATA_DIR'])

    def test_each_leg_is_read_from_models_env(self):
        for leg, expected in self.models.items():
            with self.subTest(leg=leg):
                result = self.invoke_config('model', leg)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), expected)

    def test_runtime_defaults_do_not_require_a_runtime_file(self):
        help_text = self.invoke_config('runtime', '--help')
        self.assertEqual(help_text.returncode, 0, help_text.stderr)
        for adapter, option, variable, direct, reader, _ in RUNTIME_CASES:
            for context, expected in (('direct', direct), ('reader', reader)):
                with self.subTest(adapter=adapter, option=option, context=context):
                    result = self.invoke_config('runtime', adapter, option, '--context', context)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), expected)
            self.assertIn(f'{adapter} {option}: {variable}; direct={direct}, reader={reader}', help_text.stdout)
        self.assertFalse((self.config / 'runtime.env').exists())

    def test_runtime_file_and_environment_precedence_for_each_option(self):
        path = self.config / 'runtime.env'
        path.write_text(''.join(f"export {variable}='{sample}'\n"
                               for _, _, variable, _, _, sample in RUNTIME_CASES))
        for adapter, option, variable, _, _, sample in RUNTIME_CASES:
            for context in ('direct', 'reader'):
                for override, expected in ((None, sample), ('', sample),
                                           ('xhigh' if option == 'effort' else '7199',
                                            'xhigh' if option == 'effort' else '7199')):
                    with self.subTest(adapter=adapter, option=option, context=context, override=override):
                        if override is None:
                            self.env.pop(variable, None)
                        else:
                            self.env[variable] = override
                        result = self.invoke_config('runtime', adapter, option, '--context', context)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stdout.strip(), expected)
                self.env.pop(variable, None)

    def test_runtime_file_errors_are_not_hidden_by_a_valid_override(self):
        path = self.config / 'runtime.env'
        cases = [(f'{variable}=' + ('banana' if option == 'effort' else '0') + '\n', variable)
                 for _, option, variable, *_ in RUNTIME_CASES]
        cases += [('MIMO_TIMEOUT=\n', 'MIMO_TIMEOUT'),
                  ('MIMO_TIMEOUT=1\nMIMO_TIMEOUT=2\n', 'MIMO_TIMEOUT'),
                  ('MIMO_TIMEOUT=1 # trailing\n', 'MIMO_TIMEOUT'),
                  ('MIMO_TIMOUT=123\n', 'MIMO_TIMOUT'),
                  ('MIMO_TIMEOUT=1.5\n', 'MIMO_TIMEOUT')]
        self.env['MIMO_TIMEOUT'] = '7199'
        for text, variable in cases:
            with self.subTest(text=text):
                path.write_text(text)
                result = self.invoke_config('runtime', 'submimo', 'timeout')
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, '')
                self.assertIn(str(path), result.stderr)
                self.assertIn(variable, result.stderr)
                self.assertNotIn('Traceback', result.stderr)
        path.write_bytes(b'MIMO_TIMEOUT=1\n\xff')
        result = self.invoke_config('runtime', 'submimo', 'timeout')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'{path}:2', result.stderr)

    def test_runtime_invalid_environment_stops_instead_of_using_the_file(self):
        for adapter, option, variable, _, _, sample in RUNTIME_CASES:
            (self.config / 'runtime.env').write_text(f'{variable}={sample}\n')
            self.env[variable] = 'banana' if option == 'effort' else '-1'
            with self.subTest(variable=variable):
                result = self.invoke_config('runtime', adapter, option)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, '')
                self.assertIn(f'environment {variable}', result.stderr)
            self.env.pop(variable)

    def test_runtime_missing_entries_fall_back_but_broken_paths_do_not(self):
        path = self.config / 'runtime.env'
        path.write_text('DEEPSEEK_MAX_TURNS=333\n')
        self.assertEqual(self.invoke_config('runtime', 'submimo', 'timeout').stdout.strip(), '5400')
        path.unlink()
        path.symlink_to(self.d / 'missing-runtime')
        self.assertNotEqual(self.invoke_config('runtime', 'submimo', 'timeout').returncode, 0)
        path.unlink()
        path.mkdir()
        self.assertNotEqual(self.invoke_config('runtime', 'submimo', 'timeout').returncode, 0)

    def test_public_test_startup_does_not_mutate_inherited_machine_directories(self):
        # Run the actual model-changing statements from both shell oracles.
        changes = {}
        for filename in ('test-review-tooling.sh', 'test-subcodex.sh'):
            source = (ROOT / 'tests' / filename).read_text()
            for statement, leg, model in re.findall(
                    r'^\s*(test_model_set (deepseek|kimi|codex) ([A-Za-z0-9_/.-]+))$',
                    source, re.M):
                changes.setdefault(leg, (statement, model))
        self.assertEqual(set(changes), {'deepseek', 'kimi', 'codex'})
        outside = self.d / 'pretend-machine'
        config = outside / 'settings'
        data = outside / 'data'
        config.mkdir(parents=True)
        data.mkdir()
        write_programs(config)
        models = b'deepseek=deepseek-owner\nkimi=kimi-code/owner\ncodex=gpt-owner\n'
        (config / 'models.env').write_bytes(models)
        (data / 'keep').write_bytes(b'owner data\n')

        def snapshot():
            return {str(p.relative_to(outside)):
                    ('link', os.readlink(p)) if p.is_symlink() else
                    ('file', p.read_bytes()) if p.is_file() else ('directory',)
                    for p in outside.rglob('*')}

        baseline = snapshot()
        suffix = (f'import sys; sys.path.insert(0, {str(ROOT / "bin")!r})\n'
                  'from _aiwork_config import data_path\n'
                  'from pathlib import Path\n'
                  'p = data_path("logs")\np.mkdir(parents=True, exist_ok=True)\n'
                  '(p / "test-output").write_text("fixture data")\n')
        python = self.d / 'inherited-settings.py'
        python.write_text(f'import sys; sys.path.insert(0, {str(ROOT / "tests")!r})\n'
                          'import _no_egress\nimport os\nfrom _test_settings import set_model\n'
                          + ''.join(f'set_model(os.environ["AIWORK_CONFIG_DIR"], {leg!r}, {model!r})\n'
                                    for leg, (_, model) in changes.items()) + suffix)
        shell = self.d / 'inherited-settings.sh'
        shell.write_text('set -uo pipefail\n'
                         f'. {shlex.quote(str(ROOT / "tests/_no-egress.sh"))} || exit 78\n'
                         + '\n'.join(statement for statement, _ in changes.values())
                         + f"\n{shlex.quote(sys.executable)} - <<'PY'\n" + suffix + 'PY\n')
        inherited = dict(self.env, AIWORK_CONFIG_DIR=str(config), AIWORK_DATA_DIR=str(data),
                         AIWORK_PROGRAMS=str(config / 'programs'),
                         AIWORK_TEST_FIXTURE_ROOT=str(outside), AIWORK_TEST_TMPDIR=str(data),
                         AIWORK_TEST_RUNNER_READY='1')
        for command in ([sys.executable, str(python)], ['bash', str(shell)]):
            with self.subTest(entry=command[0]):
                (config / 'models.env').write_bytes(models)
                shutil.rmtree(data / 'logs', ignore_errors=True)
                result = subprocess.run(command, env=inherited, capture_output=True,
                                        text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(snapshot(), baseline)

    def test_fixture_mutators_reject_unowned_inherited_directories(self):
        config = self.d / 'pretend-machine'
        config.mkdir()
        write_programs(config)
        models = config / 'models.env'
        models.write_text('deepseek=deepseek-owner\n')
        before = {p.name: os.readlink(p) if p.is_symlink() else p.read_bytes()
                  for p in (config / 'programs').iterdir()}
        inherited = dict(self.env, AIWORK_CONFIG_DIR=str(config),
                         AIWORK_TEST_FIXTURE_ROOT=str(config))
        inherited.pop('AIWORK_TEST_CONTEXT', None)
        for args in (('set-model', 'deepseek', 'deepseek-fixture-next'),
                     ('run-with-programs', '/usr/bin/true')):
            with self.subTest(command=args[0]):
                models.write_text('deepseek=deepseek-owner\n')
                result = subprocess.run([sys.executable, str(ROOT / 'tests/_test_settings.py'), *args],
                                        env=inherited, capture_output=True, text=True, timeout=10)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(models.read_text(), 'deepseek=deepseek-owner\n')
                self.assertEqual({p.name: os.readlink(p) if p.is_symlink() else p.read_bytes()
                                  for p in (config / 'programs').iterdir()}, before)

    def test_default_subprocesses_keep_the_supervised_test_directories(self):
        # N11's clients and CLI fixture helpers use the default close_fds=True.
        # Exercise both guards, a second Python hop, and the real shell mutator.
        probe = self.d / 'descendants.py'
        probe.write_text('''import json, os, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
keys = ('AIWORK_CONFIG_DIR', 'AIWORK_DATA_DIR', 'AIWORK_PROGRAMS', 'AIWORK_TEST_TMPDIR')
expected = {key: os.environ[key] for key in keys}
leaf = "import json,os; print(json.dumps({key:os.environ[key] for key in " + repr(keys) + "}))"
python = "import sys; sys.path.insert(0, " + repr(sys.argv[1]) + "); import _no_egress; " + leaf
shell = '. "$1/_no-egress.sh"; test_model_set codex gpt-descendant; exec "$2" -c "$3"'
middle = "import subprocess,sys; p=subprocess.run([sys.executable,'-c',sys.argv[1]],capture_output=True,text=True); print(p.stdout,end=''); sys.stderr.write(p.stderr); sys.exit(p.returncode)"
for command in ([sys.executable, '-c', python],
                [sys.executable, '-c', middle, python],
                ['bash', '-c', shell, 'probe', sys.argv[1], sys.executable, leaf]):
    result = subprocess.run(command, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    actual = json.loads(result.stdout)
    assert actual == expected, (command[0], expected, actual)
assert 'codex=gpt-descendant' in (Path(expected['AIWORK_CONFIG_DIR']) / 'models.env').read_text()
print('descendants share settings, data, programs and workspace')
''')
        result = subprocess.run([sys.executable, str(ROOT / 'tests/_test_settings.py'),
                                 '--isolated', sys.executable, str(probe), str(ROOT / 'tests')],
                                env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('descendants share settings, data, programs and workspace', result.stdout)

    def test_context_expires_when_its_supervisor_exits(self):
        code = (f'import os,sys; sys.path.insert(0, {str(ROOT / "tests")!r}); '
                'from _test_settings import ensure_settings; ensure_settings(fresh=True); '
                'import json; print(json.dumps({k:os.environ[k] for k in '
                '("AIWORK_CONFIG_DIR", "AIWORK_DATA_DIR", "AIWORK_PROGRAMS", '
                '"AIWORK_TEST_TMPDIR", "AIWORK_TEST_CONTEXT")}), flush=True); '
                'input(); os._exit(0)')
        owner = subprocess.Popen([sys.executable, '-c', code], env=self.env,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: owner.poll() is None and owner.kill())
        environment = dict(self.env, **json.loads(owner.stdout.readline()))
        root = Path(environment['AIWORK_TEST_TMPDIR'])
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        helper = [sys.executable, str(ROOT / 'tests/_test_settings.py')]
        alive = subprocess.run([*helper, 'owned'], env=environment, timeout=10)
        self.assertEqual(alive.returncode, 0)
        _, error = owner.communicate('\n', timeout=10)
        self.assertEqual(owner.returncode, 0, error)
        # os._exit leaves the authentic record and tree intact; its lock is gone.
        models = root / 'settings/models.env'
        before = models.read_bytes()
        stale = subprocess.run([*helper, 'owned'], env=environment, timeout=10)
        self.assertNotEqual(stale.returncode, 0)
        rejected = subprocess.run([*helper, 'set-model', 'codex', 'gpt-stale'],
                                  env=environment, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual(models.read_bytes(), before)

    def test_missing_file_and_each_missing_leg_name_the_path_and_leg(self):
        path = self.config / 'models.env'
        path.unlink()
        for leg in self.models:
            with self.subTest(file='absent', leg=leg):
                result = self.invoke_config('model', leg)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(str(path), result.stderr)
                self.assertIn(leg, result.stderr)
        for leg in list(self.models):
            saved = self.models.pop(leg)
            self.write_models()
            with self.subTest(file='missing-row', leg=leg):
                result = self.invoke_config('model', leg)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(str(path), result.stderr)
                self.assertIn(leg, result.stderr)
                self.assertEqual(result.stdout, '')
            self.models[leg] = saved
        self.write_models()

    def test_env_is_data_and_duplicate_leg_is_refused(self):
        sentinel = self.d / 'executed'
        (self.config / 'models.env').write_text(f'codex=$(touch {sentinel})\ncodex=gpt-fixture\n')
        result = self.invoke_config('model', 'codex')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(sentinel.exists())

    def repo_fixture(self):
        repo = self.d / 'repo'
        repo.mkdir()
        (repo / 'sentinel.txt').write_text('sentinel\n')
        for args in [('init', '-q', '-b', 'main'), ('config', 'user.name', 'test'),
                     ('config', 'user.email', 'test@example.invalid'), ('add', '.'),
                     ('-c', 'core.hooksPath=/dev/null', 'commit', '-qm', 'fixture')]:
            subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True)
        task = self.d / 'task.md'
        task.write_text('Inspect the sentinel; no network work.\n')
        return repo, task

    def test_missing_settings_stop_every_adapter_before_provider_invocation(self):
        repo, task = self.repo_fixture()
        fake = self.d / 'fake'
        fake.mkdir()
        marker = self.d / 'provider-called'
        for name in ('codex', 'cursor-agent', 'kimi', 'claude'):
            script = fake / name
            script.write_text('#!/bin/sh\ntouch "$PROVIDER_MARKER"\nexit 1\n')
            script.chmod(0o755)
        callers = {'codex': 'subcodex', 'cursor': 'subcursor',
                   'kimi': 'subkimi', 'mimo': 'submimo',
                   'deepseek': 'subdeepseek-agent'}
        env = dict(self.env, PATH=str(fake) + os.pathsep + self.env['PATH'],
                   PROVIDER_MARKER=str(marker))
        for leg, caller in callers.items():
            for missing_file in (True, False):
                path = self.config / 'models.env'
                if missing_file:
                    path.unlink()
                else:
                    path.write_text(''.join(f'{k}={v}\n' for k, v in self.models.items() if k != leg))
                result = subprocess.run([str(ROOT / 'bin' / caller), 'review', str(task),
                                         str(self.d / (caller + '.log')), str(repo)],
                                        env=env, capture_output=True, text=True, timeout=10)
                with self.subTest(caller=caller, missing_file=missing_file):
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(str(path), result.stderr)
                    self.assertIn(leg, result.stderr)
                    self.assertFalse(marker.exists())
                self.write_models()

    def test_symlinked_settings_callers_report_the_real_missing_settings(self):
        repo, task = self.repo_fixture()
        installed = self.d / 'installed'
        installed.mkdir()
        callers = {'subcodex': [], 'subcursor': [], 'subkimi': [],
                   'submimo': [], 'subdeepseek-agent': [], 'subagent': ['deepseek']}
        # Derive coverage from the shell callers so another migrated leg cannot be missed.
        sources = {p.name: p.read_text() for p in (ROOT / 'bin').iterdir()
                   if p.is_file() and p.read_bytes().startswith(b'#!/usr/bin/env bash')}
        direct = {name for name, source in sources.items()
                  if re.search(r'/aiwork-config" (?:model |kimi-settings)', source)}
        shim = re.compile(r'^exec.*?/(?:' + '|'.join(map(re.escape, direct)) + r')"\s', re.M)
        actual = direct | {name for name, source in sources.items() if shim.search(source)}
        self.assertEqual(actual, set(callers))
        (self.config / 'models.env').unlink()
        for name, prefix in callers.items():
            link = installed / name
            link.symlink_to(ROOT / 'bin' / name)
            result = subprocess.run([str(link), *prefix, 'review', str(task),
                                     str(self.d / (name + '.log')), str(repo)],
                                    env=dict(self.env),
                                    capture_output=True, text=True, timeout=10)
            with self.subTest(caller=name):
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(str(self.config / 'models.env'), result.stderr)
                self.assertNotIn('No such file or directory', result.stderr)

    def test_codex_dry_run_reads_local_settings_and_keeps_overrides(self):
        repo, task = self.repo_fixture()
        env = dict(self.env)
        codex = [str(ROOT / 'bin/subcodex'), '--dry-run', 'review', str(task),
                 str(self.d / 'codex.log'), str(repo)]
        for selected in ('gpt-fixture', 'gpt-fixture-next'):
            self.models['codex'] = selected
            self.write_models()
            result = subprocess.run(codex, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('model=' + selected, result.stdout)
        result = subprocess.run(codex, env=dict(env, SUBCODEX_MODEL='gpt-override'), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('model=gpt-override', result.stdout)

        link = self.d / 'subcodex'
        link.symlink_to(codex[0])
        result = subprocess.run([str(link), *codex[1:]], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('model=gpt-fixture-next', result.stdout)

    def test_app_keys_keep_absolute_paths_and_resolve_relative_paths_under_apps(self):
        for override in (None, str(self.d / 'other-apps')):
            if override:
                self.env['AIWORK_APPS_DIR'] = override
            else:
                self.env.pop('AIWORK_APPS_DIR', None)
            apps = Path(override) if override else self.config / 'apps'
            cases = {'aiwork-sync.pem': apps / 'aiwork-sync.pem',
                     'keys/aiwork-sync.pem': apps / 'keys/aiwork-sync.pem',
                     '/etc/aiwork/apps/aiwork-sync.pem': Path('/etc/aiwork/apps/aiwork-sync.pem'),
                     str(self.d / 'external/key.pem'): self.d / 'external/key.pem'}
            for configured, expected in cases.items():
                with self.subTest(override=override, configured=configured):
                    result = self.invoke_config('app-key', configured)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), str(expected))

    def test_untracked_judging_files_still_fail_the_original_assertions(self):
        source = (ROOT / 'tests/test-review-tooling.sh').read_text()
        fake = self.d / 'fake-git'
        fake.mkdir()
        git = fake / 'git'
        git.write_text('#!/bin/sh\ncase "$*" in\n'
                       '  *ls-files*) exit "$TRACKED_RC" ;;\n'
                       '  *check-ignore*) exit 0 ;;\n'
                       '  *) exit 99 ;;\nesac\n')
        git.chmod(0o755)
        for name in ('hooks/guard.mjs', 'config.toml'):
            command = re.search(r'^.*git .*' + re.escape('kimi-review-home/' + name)
                                + r'.*\n.*check .*', source, re.M)
            if command is None:
                command = re.search(r'^.*git .*\\\n.*' + re.escape('kimi-review-home/' + name)
                                    + r'.*\n.*check .*', source, re.M)
            self.assertIsNotNone(command, name)
            script = 'check() { exit "$2"; }; tool_root="$1"; BIN="$1/bin";\n' + command.group()
            for tracked_rc in ('0', '1'):
                result = subprocess.run(['bash', '-c', script, 'judging-test', str(ROOT)],
                                        env=dict(self.env, TRACKED_RC=tracked_rc,
                                                 PATH=str(fake) + os.pathsep + self.env['PATH']),
                                        capture_output=True, text=True)
                with self.subTest(file=name, tracked_rc=tracked_rc):
                    self.assertEqual(result.returncode, int(tracked_rc), result.stderr)

    def cursor_fixture(self):
        import test_subcursor
        fixture = test_subcursor.CursorTest('runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.env['AIWORK_CONFIG_DIR'] = str(self.config)
        fixture.config = self.config
        write_programs(fixture.config, fixture.fake)
        for name in ('aiwork-config', '_aiwork_config.py'):
            source = ROOT / 'bin' / name
            if source.exists():
                shutil.copy2(source, fixture.bin / name)
        return fixture

    def test_one_local_row_changes_actual_cursor_model_without_repository_edits(self):
        fixture = self.cursor_fixture()
        before = subprocess.check_output(['git', 'diff', '--binary'], cwd=ROOT)
        for model, mode in [('composer-2.5', 'review'), ('composer-2.6', 'explore')]:
            self.models['cursor'] = model
            self.write_models()
            result = fixture.run_leg(mode=mode, tag=mode)
            self.assertEqual(result.returncode, 0, result.stderr)
            record = json.loads((fixture.d / (mode + '.record.json')).read_text())
            self.assertEqual(record['model'], model)
        self.assertEqual(subprocess.check_output(['git', 'diff', '--binary'], cwd=ROOT), before)

    def test_cursor_override_is_preserved(self):
        fixture = self.cursor_fixture()
        result = fixture.run_leg(extra={'CURSOR_MODEL': 'composer-2.6'})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((fixture.d / 'leg.record.json').read_text())['model'], 'composer-2.6')

    def test_missing_cursor_settings_never_start_provider(self):
        for absent_file in (True, False):
            fixture = self.cursor_fixture()
            if absent_file:
                (self.config / 'models.env').unlink()
            else:
                self.models.pop('cursor')
                self.write_models()
            result = fixture.run_leg()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(str(self.config / 'models.env'), result.stderr)
            self.assertIn('cursor', result.stderr)
            self.assertFalse((fixture.d / 'leg.record.json').exists())
            self.models['cursor'] = 'composer-2.5'
            self.write_models()

    def test_review_pr_freezes_local_cursor_model_and_honors_override(self):
        review = load_script('review-pr')
        self.models['cursor'] = 'gpt-5.6'
        self.write_models()
        session = sys.modules['_leg_session']
        with patch.dict(os.environ, CURSOR_MODEL=''):
            self.assertEqual(session.choose_leg('subcursor', review.BIN), ('openai', 'gpt-5.6'))
        with patch.dict(os.environ, CURSOR_MODEL='composer-2.5'):
            self.assertEqual(session.choose_leg('subcursor', review.BIN), ('cursor', 'composer-2.5'))

    def test_setting_value_reads_plain_export_and_quoted_assignments(self):
        from _aiwork_config import setting_value
        secret = 'fixture-setting-value'
        shapes = (
            f'DEEPSEEK_API_KEY={secret}\n',
            f'export DEEPSEEK_API_KEY={secret}\n',
            f'export DEEPSEEK_API_KEY="{secret}"\n',
            f"export DEEPSEEK_API_KEY='{secret}'\n",
        )
        variables = ('DEEPSEEK_API_KEY', 'DEEPSEEK_API_KEY', 'DEEPSEEK_API_KEY', 'DEEPSEEK_API_KEY')
        filenames = ('deepseek.env', 'deepseek.env', 'deepseek.env', 'deepseek.env')
        for filename, variable, text in zip(filenames, variables, shapes):
            with self.subTest(text=text):
                (self.config / filename).write_text(text)
                self.assertEqual(setting_value(filename, variable), secret)
                result = self.invoke_config('value', filename, variable)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, secret + '\n')
                self.assertNotIn(secret, result.stderr)

    def test_setting_value_does_not_source_the_file(self):
        from _aiwork_config import ConfigError, setting_value
        sentinel = self.d / 'sourced'
        path = self.config / 'deepseek.env'
        path.write_text(f'DEEPSEEK_API_KEY=$(touch {sentinel})\n')
        with self.assertRaises(ConfigError) as caught:
            setting_value('deepseek.env', 'DEEPSEEK_API_KEY')
        self.assertIn(f'{path}:1', str(caught.exception))
        self.assertNotIn(str(sentinel), str(caught.exception))
        self.assertFalse(sentinel.exists())

    def test_setting_value_errors_name_the_file_and_variable_without_the_value(self):
        from _aiwork_config import ConfigError, setting_value
        secret = 'fixture-do-not-leak'
        path = self.config / 'deepseek.env'
        cases = {
            'missing-file': None,
            'missing-line': f'OTHER={secret}\n',
            'empty': f'export DEEPSEEK_API_KEY=\nOTHER={secret}\n',
            'empty-quotes': f"DEEPSEEK_API_KEY=''\nOTHER={secret}\n",
        }
        for name, text in cases.items():
            with self.subTest(case=name):
                if path.exists():
                    path.unlink()
                if text is not None:
                    path.write_text(text)
                with self.assertRaises(ConfigError) as caught:
                    setting_value('deepseek.env', 'DEEPSEEK_API_KEY')
                message = str(caught.exception)
                self.assertIn(str(path), message)
                self.assertIn('DEEPSEEK_API_KEY', message)
                self.assertNotIn(secret, message)
                result = self.invoke_config('value', 'deepseek.env', 'DEEPSEEK_API_KEY')
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, '')
                self.assertIn(str(path), result.stderr)
                self.assertIn('DEEPSEEK_API_KEY', result.stderr)
                self.assertNotIn(secret, result.stderr)

    def test_inexact_setting_lines_name_the_path_and_line_without_the_value(self):
        from _aiwork_config import ConfigError, model, setting_value
        secret = 'fixture-exact-secret'
        path = self.config / 'deepseek.env'
        cases = {
            'trailing-comment': (f'export DEEPSEEK_API_KEY="{secret}" # note\n', 1),
            'whitespace': (f'DEEPSEEK_API_KEY={secret} tail\n', 1),
            'duplicate': (f'DEEPSEEK_API_KEY={secret}\nDEEPSEEK_API_KEY=other-exact\n', 2),
            'empty': ('DEEPSEEK_API_KEY=\n', 1),
            'empty-then-value': (f'DEEPSEEK_API_KEY=\nDEEPSEEK_API_KEY={secret}\n', 1),
        }
        for name, (text, line) in cases.items():
            with self.subTest(case=name):
                path.write_text(text)
                with self.assertRaises(ConfigError) as caught:
                    setting_value('deepseek.env', 'DEEPSEEK_API_KEY')
                message = str(caught.exception)
                self.assertIn(f'{path}:{line}', message)
                self.assertNotIn(secret, message)
                self.assertNotIn('other-exact', message)
                result = self.invoke_config('value', 'deepseek.env', 'DEEPSEEK_API_KEY')
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, '')
                self.assertIn(f'{path}:{line}', result.stderr)
                self.assertNotIn(secret, result.stderr)
        models = self.config / 'models.env'
        models.write_text(f'codex="{secret}" # note\n')
        with self.assertRaises(ConfigError) as caught:
            model('codex')
        self.assertIn(f'{models}:1', str(caught.exception))
        self.assertNotIn(secret, str(caught.exception))

    def test_setting_file_that_is_not_utf8_names_the_path_and_line(self):
        from _aiwork_config import ConfigError, setting_value
        secret = 'fixture-exact-secret'
        path = self.config / 'deepseek.env'
        path.write_bytes(f'DEEPSEEK_API_KEY={secret}\n'.encode('utf-8') + bytes((0xff,)))
        with self.assertRaises(ConfigError) as caught:
            setting_value('deepseek.env', 'DEEPSEEK_API_KEY')
        message = str(caught.exception)
        self.assertIn(f'{path}:2', message)
        self.assertNotIn(secret, message)
        result = self.invoke_config('value', 'deepseek.env', 'DEEPSEEK_API_KEY')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, '')
        self.assertIn(f'{path}:2', result.stderr)
        self.assertNotIn(secret, result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_value_only_accepts_path_names(self):
        result = self.invoke_config('value', 'other.env', 'DEEPSEEK_API_KEY')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, '')
        self.assertIn('invalid choice', result.stderr)

    def test_unreadable_deepseek_credential_is_classified_as_auth(self):
        repo, task = self.repo_fixture()
        fake = self.d / 'fake-bin'
        fake.mkdir()
        claude = fake / 'claude'
        claude.write_text('#!/bin/sh\nexit 1\n')
        claude.chmod(0o755)
        env = dict(self.env, PATH=str(fake) + os.pathsep + self.env['PATH'])
        env.pop('DEEPSEEK_API_KEY', None)
        log = self.d / 'deepseek.log'
        result = subprocess.run(
            [str(ROOT / 'bin' / 'subdeepseek-agent'), 'review', str(task), str(log), str(repo)],
            env=env, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('aiwork-config:', result.stderr)
        self.assertIn(str(self.config / 'deepseek.env'), result.stderr)
        self.assertRegex(result.stderr, r'\bauth\b')
        self.assertIn('凭证读不到', result.stderr)
        diagnostic = self.d / 'deepseek.err'
        diagnostic.write_text(result.stderr)
        evidence = self.d / 'deepseek-evidence.log'
        evidence.write_text('partial output\n')
        emitted = self.d / 'deepseek.result.json'
        classified = subprocess.run(
            [sys.executable, str(ROOT / 'bin' / '_review_result.py'), 'emit',
             '--result', str(emitted), '--run-id', 'missing-key', '--name', 'subdeepseek-agent',
             '--family', 'deepseek', '--adapter', 'subdeepseek-agent', '--exit-code', '1',
             '--task-sha256', 'sha256:' + '0' * 64, '--log', str(evidence),
             '--diagnostic', str(diagnostic)],
            capture_output=True, text=True, timeout=20)
        self.assertEqual(classified.returncode, 0, classified.stderr)
        self.assertEqual(json.loads(emitted.read_text())['failure_kind'], 'auth')

    def test_path_names_deepseek_env(self):
        result = self.invoke_config('path', 'deepseek.env')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(self.config / 'deepseek.env'))

    def test_token_helper_defaults_to_config_apps_and_preserves_apps_override(self):
        import test_app_token_scope
        fixture = test_app_token_scope.AppTokenScopeTest('runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        shutil.copytree(fixture.root / 'apps', self.config / 'apps')
        fixture.env['AIWORK_CONFIG_DIR'] = str(self.config)
        fixture.env.pop('AIWORK_APPS_DIR')
        result = fixture.invoke(['--repo', 'SunJ1ayu/aiwork'], ['SunJ1ayu/aiwork'])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'fake-test-token')
        write_programs(self.d / 'programs-only')
        fixture.env['AIWORK_CONFIG_DIR'] = str(self.d / 'programs-only')
        fixture.env['AIWORK_APPS_DIR'] = str(fixture.root / 'apps')
        result = fixture.invoke(['--repo', 'SunJ1ayu/aiwork'], ['SunJ1ayu/aiwork'])
        self.assertEqual(result.returncode, 0, result.stderr)


class RuntimeAdapterTests(unittest.TestCase):
    """Observe arguments at the external timeout/provider boundary, without a model call."""

    CONFIGURED = {variable: sample for _, _, variable, _, _, sample in RUNTIME_CASES}
    TIMEOUTS = {adapter: variable for adapter, option, variable, *_ in RUNTIME_CASES if option == 'timeout'}

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.d = Path(self.temp.name)
        self.bin = self.d / 'bin'
        self.bin.mkdir()
        for source in (ROOT / 'bin').iterdir():
            if source.is_file() and (source.name.startswith('_') or source.name in (
                    'aiwork-config', 'subagent', 'subdeepseek-agent', 'submimo',
                    'subcodex', 'subcursor', 'subkimi')):
                shutil.copy2(source, self.bin / source.name)
        write_platform_probe(self.bin, linux=True)
        self._program('ro-repo-exec', '#!/bin/sh\nshift 2\nexec "$@"\n')
        shutil.copy2(ROOT / 'bin/aiwork-timeout', self.bin / 'real-aiwork-timeout')
        self._program('aiwork-timeout', '''#!/usr/bin/env python3
import json,os,sys
from pathlib import Path
# Observe vendor parameters; Kimi's local compatibility probe has its own
# supervisor and must finish before this capture boundary is reached.
if len(sys.argv) > 4 and Path(sys.argv[3]).name == '_kimi_preflight.py' and sys.argv[4] == '--probe':
    actual = str(Path(__file__).with_name('real-aiwork-timeout'))
    os.execv(actual, [actual, *sys.argv[1:]])
json.dump(sys.argv[1:],open(os.environ['RUNTIME_CAPTURE'],'w'))
raise SystemExit(86)
''')
        self._program('codex', '''#!/usr/bin/env python3
import json,sys
if sys.argv[1:3] == ['debug','models']:
    print(json.dumps({'models':[{'slug':'gpt-6-sol'}]}))
else:
    print('{}')
''')
        for name in ('claude', 'kimi', 'cursor-agent'):
            self._program(name, '#!/bin/sh\nexit 99\n')
        self.config = write_settings(self.d / 'settings')
        write_programs(self.config, self.bin)
        self.repo = self.d / 'repo'
        self.repo.mkdir()
        for args in [('init','-q','-b','main'),('config','user.name','Test'),
                     ('config','user.email','test@example.invalid')]:
            subprocess.run(['git','-C',str(self.repo),*args],check=True,capture_output=True)
        (self.repo / 'file').write_text('fixture\n')
        subprocess.run(['git','-C',str(self.repo),'add','.'],check=True)
        subprocess.run(['git','-C',str(self.repo),'commit','-qm','fixture'],check=True)
        self.task = self.d / 'task.md'
        self.task.write_text('Inspect file.\n')
        self.capture = self.d / 'capture.json'
        self.home = self.d / 'home'
        credentials = self.home / '.kimi-code/credentials'
        credentials.mkdir(parents=True)
        (credentials / 'kimi-code.json').write_text('{}')
        cursor = self.home / '.config/cursor'
        cursor.mkdir(parents=True)
        (cursor / 'auth.json').write_text('{"accessToken":"fixture","refreshToken":"fixture"}')
        shutil.copytree(ROOT / 'kimi-review-home', self.d / 'kimi-review-home')
        self.env = {k:v for k,v in os.environ.items() if not k.startswith(
            ('SUBCODEX_', 'CURSOR_', 'DEEPSEEK_', 'MIMO_', 'KIMI_'))}
        self.env.update(AIWORK_CONFIG_DIR=str(self.config),HOME=str(self.home),
                        RUNTIME_CAPTURE=str(self.capture),DEEPSEEK_API_KEY='fixture-key',
                        XDG_CONFIG_HOME=str(self.d / 'unrelated-xdg'),
                        CURSOR_AUTH_FILE=str(cursor / 'auth.json'))

    def _program(self, name, source):
        path = self.bin / name
        path.write_text(source)
        path.chmod(0o755)

    def invoke(self, leg, mode='review', extra=None):
        self.capture.unlink(missing_ok=True)
        result = subprocess.run([str(self.bin / leg),mode,str(self.task),
                                 str(self.d / (leg+'.log')),str(self.repo)],
                                env=dict(self.env,**(extra or {})),capture_output=True,text=True,timeout=30)
        return result, json.loads(self.capture.read_text()) if self.capture.exists() else None

    def test_direct_mimo_reads_runtime_file_before_start(self):
        (self.config / 'runtime.env').write_text('MIMO_TIMEOUT=6100\nMIMO_MAX_TURNS=311\n')
        result, args = self.invoke('submimo')
        self.assertIsNotNone(args,result.stderr)
        self.assertEqual(args[0],'6100')
        self.assertEqual(args[args.index('--max-turns')+1],'311')

    def assert_parameters(self, leg, args, expected):
        self.assertIsNotNone(args)
        self.assertEqual(args[2] if args[0]=='-k' else args[0],expected[self.TIMEOUTS[leg]])
        if leg in ('subdeepseek-agent','submimo'):
            variable = 'DEEPSEEK_MAX_TURNS' if leg=='subdeepseek-agent' else 'MIMO_MAX_TURNS'
            self.assertEqual(args[args.index('--max-turns')+1],expected[variable])
        if leg=='subcodex':
            self.assertIn('model_reasoning_effort='+expected['SUBCODEX_EFFORT'],args)

    def test_all_direct_legs_receive_configured_parameters(self):
        (self.config/'runtime.env').write_text(''.join(f'{k}={v}\n' for k,v in self.CONFIGURED.items()))
        for leg in self.TIMEOUTS:
            for mode in ('review','explore'):
                with self.subTest(leg=leg,mode=mode):
                    result,args=self.invoke(leg,mode)
                    self.assertIsNotNone(args,result.stderr)
                    self.assert_parameters(leg,args,self.CONFIGURED)

    def test_all_direct_legs_keep_fallbacks_without_a_runtime_file(self):
        expected = {variable: direct for _, _, variable, direct, _, _ in RUNTIME_CASES}
        for leg in self.TIMEOUTS:
            with self.subTest(leg=leg):
                result, args = self.invoke(leg)
                self.assertIsNotNone(args, result.stderr)
                self.assert_parameters(leg, args, expected)
        self.assertFalse((self.config / 'runtime.env').exists())

    def test_all_direct_legs_accept_environment_overrides(self):
        (self.config / 'runtime.env').write_text(''.join(f'{k}={v}\n' for k,v in self.CONFIGURED.items()))
        overrides = {variable: 'xhigh' if option == 'effort' else '7201'
                     for _, option, variable, *_ in RUNTIME_CASES}
        for leg in self.TIMEOUTS:
            with self.subTest(leg=leg):
                result, args = self.invoke(leg, extra=overrides)
                self.assertIsNotNone(args, result.stderr)
                self.assert_parameters(leg, args, overrides)

    def test_all_direct_legs_stop_before_provider_on_invalid_settings(self):
        for leg, variable in self.TIMEOUTS.items():
            for bad_file in (True, False):
                with self.subTest(leg=leg, bad_file=bad_file):
                    (self.config / 'runtime.env').write_text('MIMO_TIMEOUT=bad\n' if bad_file else '')
                    extra = {variable: '7201' if bad_file else 'bad'}
                    result, args = self.invoke(leg, extra=extra)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIsNone(args)
                    self.assertIn(str(self.config / 'runtime.env') if bad_file else f'environment {variable}',
                                  result.stderr)


if __name__ == '__main__':
    unittest.main()
