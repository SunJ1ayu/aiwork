#!/usr/bin/env python3
"""Exercise the real token helper with fake signing and HTTP, never real keys."""
import os
import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _no_egress  # noqa: F401,E402

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))


class AppTokenHarness(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        fake = self.root / "bin"
        fake.mkdir()
        config = self.root / "apps"
        config.mkdir()
        key = config / "fake.pem"
        key.write_text("fake-key-used-only-by-fake-openssl")
        (config / "review.env").write_text(
            f"APP_ID=1\nINSTALLATION_ID=2\nKEY={key}\nREPOS='OpenDesign aiwork'\n"
            "PERMISSIONS='{" + '"contents":"read","pull_requests":"write"' + "}'\n")
        (fake / "openssl").write_text("#!/bin/sh\ncat >/dev/null\nprintf stub\n")
        (fake / "curl").write_text('''#!/usr/bin/env python3
import json,os,pathlib,sys
args=sys.argv
data=args[args.index('--data-binary')+1][1:]
pathlib.Path(os.environ['FAKE_REQUEST']).write_text(pathlib.Path(data).read_text())
print(os.environ['FAKE_GRANT'])
print('201')
''')
        for p in fake.iterdir():
            p.chmod(0o755)
        self.request = self.root / "request.json"
        self.env = dict(os.environ, AIWORK_APPS_DIR=str(config), FAKE_REQUEST=str(self.request),
                        PATH=str(fake) + os.pathsep + os.environ["PATH"])

    def invoke(self, args, repos, permissions=None, helper=None, role="review", cwd=None):
        grant = {"token": "fake-test-token", "expires_at": "2099-01-01T00:00:00Z",
                 "permissions": permissions or {"contents": "read", "pull_requests": "write", "metadata": "read"},
                 "repositories": [{"name": r.split('/')[1], "full_name": r} for r in repos]}
        env = dict(self.env, FAKE_GRANT=json.dumps(grant))
        return subprocess.run([str(helper or ROOT / "bin/gh-app-token"), role, *args], env=env,
                              capture_output=True, text=True, timeout=10, cwd=cwd)

class AppTokenScopeTest(AppTokenHarness):
    def test_collaboration_permission_is_content_read_only(self):
        role = self.root / 'apps/review.env'
        role.write_text(role.read_text().replace('\"contents\":\"read\"', '\"contents\":\"write\"')
                        .replace('\"pull_requests\":\"write\"', '\"pull_requests\":\"write\",\"administration\":\"write\"'))
        result = self.invoke(['--collaboration','--repo','SunJ1ayu/aiwork'], ['SunJ1ayu/aiwork'])
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(self.request.read_text())['permissions']['contents'],'read')
        self.assertNotIn('administration',json.loads(self.request.read_text())['permissions'])

    def test_real_shell_installation_audit_fd3_revocation_and_failure_status(self):
        # Replace HTTP at Python startup, retaining the real shell, argv and fd3 path.
        mocks = self.root / 'http-fixture'
        mocks.mkdir()
        (mocks / 'sitecustomize.py').write_text('''import json, os, pathlib, urllib.request
log = pathlib.Path(os.environ['AUDIT_CALLS'])
class Response:
    def __init__(self, value): self.value = value
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def read(self, *a): return json.dumps(self.value).encode() if self.value is not None else b''
class Opener:
    def open(self, req, timeout):
        path = req.full_url.removeprefix('https://api.github.com')
        with log.open('a') as stream:
            stream.write(json.dumps([req.method, path]) + '\\n')
        mode = os.environ.get('AUDIT_MODE', '')
        if path.startswith('/app'):
            assert req.get_header('Authorization') == 'Bearer stub.stub.stub'
        else:
            assert req.get_header('Authorization') == 'Bearer fixture-installation-token'
        if path == '/app': return Response({'id': 1, 'slug': 'example'})
        if path == '/app/installations/2':
            count = sum('/app/installations/2' in line and 'access_tokens' not in line for line in log.read_text().splitlines())
            return Response({'id': 2, 'app_id': 1, 'repository_selection':
                'all' if mode == 'all' or (mode == 'selection-change' and count > 1) else 'selected',
                'suspended_at': None, 'updated_at': count})
        if path.endswith('/access_tokens'):
            assert json.loads(req.data) == {'permissions': {'metadata': 'read'}}
            return Response({'token': 'fixture-installation-token', 'permissions': {'metadata': 'read'}})
        if path.startswith('/installation/repositories'):
            count = sum('/installation/repositories' in line for line in log.read_text().splitlines())
            if mode == 'http-failure': raise OSError('private-canary')
            return Response({'total_count': 1, 'repositories': [{'id': 12 if mode == 'range-change' and count > 1 else 11}]})
        if path == '/installation/token' and req.method == 'DELETE': return Response(None)
        raise AssertionError('unexpected request')
urllib.request.build_opener = lambda *a: Opener()
''')
        self.env.update(PYTHONPATH=str(mocks), AUDIT_CALLS=str(self.root/'audit-calls'))
        for mode in ('', 'all', 'http-failure', 'selection-change', 'range-change'):
            self.env['AUDIT_MODE'] = mode
            calls = Path(self.env['AUDIT_CALLS'])
            calls.unlink(missing_ok=True)
            result = self.invoke(['--installation-audit'], [])
            with self.subTest(mode=mode):
                records = [json.loads(line) for line in calls.read_text().splitlines()]
                if mode in ('', 'all'):
                    self.assertEqual(result.returncode, 0, result.stderr)
                    report = json.loads(result.stdout)
                    self.assertEqual(report['repository_selection'], 'all' if mode else 'selected')
                    self.assertEqual(report['repository_ids'], [] if mode else [11])
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, '')
                self.assertNotIn('private-canary', result.stderr)
                self.assertNotIn('fixture-installation-token', result.stdout + result.stderr)
                self.assertNotIn('stub.stub.stub', result.stdout + result.stderr)
                if mode != 'all': self.assertEqual(records[-1], ['DELETE', '/installation/token'])
                else: self.assertFalse(any(r[0] == 'POST' for r in records))
        result = self.invoke(['--installation-audit', '--repo', 'SunJ1ayu/aiwork'], [])
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, '')

    def test_retry_uses_only_final_response(self):
        curl = self.root / 'bin/curl'
        original = curl.read_text()
        curl.write_text(original.replace("print(os.environ['FAKE_GRANT'])", """counter=pathlib.Path(os.environ['FAKE_REQUEST']+'.count')
n=int(counter.read_text()) if counter.exists() else 0
counter.write_text(str(n+1))
if n==0 or os.environ.get('FAIL_ALWAYS'):
    print('{"message":"temporary"}')
    if '--retry' in args:
        print(os.environ['FAKE_GRANT'])
        print('201')
    else:
        print('502')
    sys.exit(0)
print(os.environ['FAKE_GRANT'])"""))
        result = self.invoke(['--repo','SunJ1ayu/aiwork'], ['SunJ1ayu/aiwork'])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'fake-test-token')
        self.env['FAIL_ALWAYS']='1'
        failed = self.invoke(['--repo','SunJ1ayu/aiwork'], ['SunJ1ayu/aiwork'])
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(failed.stdout, '')

    def test_external_location_refuses_review_key_before_config_or_network(self):
        from _test_settings import write_programs
        config = self.root / 'settings'
        config.mkdir()
        write_programs(config)
        (config / 'review.env').write_text('location=external\n')
        self.env['AIWORK_CONFIG_DIR'] = str(config)
        # The role file would leave evidence if it were sourced before the guard.
        marker = self.root / 'role-was-read'
        (self.root / 'apps/review.env').write_text('touch ' + str(marker) + '\n')
        result = self.invoke(['--grant', '--repo', 'SunJ1ayu/aiwork'], ['SunJ1ayu/aiwork'])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('派活方', result.stderr)
        self.assertFalse(marker.exists())
        self.assertFalse(self.request.exists())

    def test_external_builder_family_selects_its_role_without_fallback(self):
        from _test_settings import write_programs
        config = self.root / 'settings'
        config.mkdir()
        write_programs(config)
        (config / 'review.env').write_text('location=external\n')
        self.env['AIWORK_CONFIG_DIR'] = str(config)
        apps = self.root / 'apps'
        contents = (apps / 'review.env').read_text()
        (apps / 'review.env').unlink()
        (apps / 'build.env').write_text('exit 99\n')
        from _aiwork_config import builder_roles
        roles = builder_roles()
        selected_role = self.root / 'selected-role'
        for role in roles.values():
            (apps / f'{role}.env').write_text(contents + f"printf '%s' {role} > '{selected_role}'\n")
        for family in roles:
            with self.subTest(family=family):
                self.env['AIWORK_BUILDER_FAMILY'] = family
                result = self.invoke(['--repo', 'SunJ1ayu/aiwork'], ['SunJ1ayu/aiwork'], role='build')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(selected_role.read_text(), roles[family])
        (apps / (roles[family] + '.env')).unlink()
        result = self.invoke(['--repo', 'SunJ1ayu/aiwork'], ['SunJ1ayu/aiwork'], role='build')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotEqual(result.returncode, 99)
        self.assertEqual(result.stdout, '')

    def test_symlink_invocation_mints_the_same_scoped_token(self):
        installed = self.root / "installed"
        installed.mkdir()
        link = installed / "gh-app-token"
        link.symlink_to("../entry")
        (self.root / "entry").symlink_to(ROOT / "bin/gh-app-token")
        result = self.invoke(["--repo", "SunJ1ayu/aiwork"], ["SunJ1ayu/aiwork"], helper=link)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "fake-test-token")
        self.assertEqual(json.loads(self.request.read_text())["repositories"], ["aiwork"])

    def test_task_token_contains_only_the_requested_repository(self):
        for target in ("SunJ1ayu/aiwork", "SunJ1ayu/OpenDesign"):
            with self.subTest(target=target):
                result = self.invoke(["--repo", target], [target])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(self.request.read_text())["repositories"], [target.split('/')[1]])
                self.assertEqual(result.stdout.strip(), "fake-test-token")

    def test_unconfigured_or_malformed_target_mints_no_token(self):
        for target in ("SunJ1ayu/unconfigured", "../aiwork", "owner/aiwork/other", "owner/aiwork\nother"):
            with self.subTest(target=target):
                result = self.invoke(["--repo", target], ["SunJ1ayu/aiwork"])
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertFalse(self.request.exists(), "invalid scope must fail before HTTP")

    def test_overbroad_wrong_owner_and_wrong_permissions_grants_are_refused(self):
        cases = [(["SunJ1ayu/aiwork", "SunJ1ayu/OpenDesign"], None),
                 (["other-owner/aiwork"], None),
                 (["SunJ1ayu/aiwork"], {"contents": "write", "pull_requests": "write", "metadata": "read"})]
        for repos, permissions in cases:
            with self.subTest(repos=repos, permissions=permissions):
                result = self.invoke(["--repo", "SunJ1ayu/aiwork"], repos, permissions)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

    def test_existing_unscoped_grant_mode_is_compatible(self):
        result = self.invoke(["--grant"], ["SunJ1ayu/OpenDesign", "SunJ1ayu/aiwork"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(json.loads(self.request.read_text())["repositories"]), ["OpenDesign", "aiwork"])
        self.assertNotIn("fake-test-token", result.stdout)

    def test_scoped_grant_reports_the_single_target_without_the_token(self):
        result = self.invoke(["--repo", "SunJ1ayu/aiwork", "--grant"], ["SunJ1ayu/aiwork"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["repositories"], ["SunJ1ayu/aiwork"])
        self.assertNotIn("fake-test-token", result.stdout)


class AppTokenPushGateTest(AppTokenHarness):
    """A write-capable credential is only minted after the pending push is clean."""

    FAKE_NAME = 'ZZ-Fake-Private-Name-2026'

    def write_role(self, permissions=None):
        from _test_settings import write_programs
        settings = self.root / 'settings'
        settings.mkdir(exist_ok=True)
        write_programs(settings)
        self.env['AIWORK_CONFIG_DIR'] = str(settings)
        self.env['AIWORK_BUILDER_FAMILY'] = 'xiaomi'
        apps = self.root / 'apps'
        (apps / 'build-mimo.env').write_text(
            f"APP_ID=1\nINSTALLATION_ID=2\nKEY={apps / 'fake.pem'}\nREPOS='aiwork'\n"
            f"PERMISSIONS='{json.dumps(permissions or {'contents': 'write'})}'\n")
        return settings

    def gate_repo(self, settings, terms, files):
        (settings / 'private-terms').unlink(missing_ok=True)
        if terms is not None:
            (settings / 'private-terms').write_text(terms)
        repo = self.root / 'repo'
        shutil.rmtree(repo, ignore_errors=True)
        repo.mkdir()

        def git(*args):
            subprocess.run(['git', *args], cwd=repo, check=True)

        git('init', '-q')
        git('config', 'user.name', 'fixture')
        git('config', 'user.email', 'fixture@example.invalid')
        for name, text in files.items():
            (repo / name).write_text(text)
            git('add', '-A')
            git('commit', '-qm', 'fixture')
        return repo

    def mint(self, repo, permissions=None):
        return self.invoke(['--repo', 'SunJ1ayu/aiwork'], ['SunJ1ayu/aiwork'],
                           permissions={'contents': 'write', 'metadata': 'read'}
                           if permissions is None else permissions,
                           role='build', cwd=repo)

    def test_registered_private_name_in_pending_changes_refuses_the_write_token(self):
        settings = self.write_role()
        repo = self.gate_repo(settings, self.FAKE_NAME + '\n',
                              {'file.txt': 'clean\n' + self.FAKE_NAME + '\n'})
        result = self.mint(repo)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, '')
        self.assertIn('file.txt:2 私人词第 1 条', result.stderr)
        self.assertNotIn(self.FAKE_NAME.casefold(), (result.stdout + result.stderr).casefold())
        self.assertFalse(self.request.exists(), 'a refused gate must not mint a credential')

    def test_unregistered_key_shape_in_pending_changes_refuses_the_write_token(self):
        settings = self.write_role()
        secret = 'sk' + '-' + 'a' * 20
        repo = self.gate_repo(settings, '', {'file.txt': 'safe\n' + secret + '\n'})
        result = self.mint(repo)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, '')
        self.assertIn('file.txt:2 形状 sk-', result.stderr)
        self.assertNotIn(secret, result.stdout + result.stderr)

    def test_missing_or_unreadable_local_settings_refuse_the_write_token(self):
        settings = self.write_role()
        for terms in (None, 'directory'):
            with self.subTest(terms=terms):
                repo = self.gate_repo(settings, terms if terms != 'directory' else None,
                                      {'file.txt': 'safe\n'})
                if terms == 'directory':
                    (settings / 'private-terms').mkdir()
                result = self.mint(repo)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, '')
                self.assertIn(str(settings / 'private-terms'), result.stderr)
                self.assertFalse(self.request.exists())

    def test_clean_pending_changes_mint_the_write_token_as_usual(self):
        settings = self.write_role()
        repo = self.gate_repo(settings, self.FAKE_NAME + '\n', {'file.txt': 'safe\n'})
        result = self.mint(repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'fake-test-token')
        # Published history is never re-scanned: the same name on the remote side passes.
        subprocess.run(['git', 'update-ref', 'refs/remotes/origin/main', 'HEAD'], cwd=repo, check=True)
        (repo / 'later.txt').write_text('clean\n')
        subprocess.run(['git', 'add', '-A'], cwd=repo, check=True)
        subprocess.run(['git', 'commit', '-qm', 'fixture'], cwd=repo, check=True)
        result = self.mint(repo)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_read_only_grants_are_not_gated_by_the_push_check(self):
        settings = self.write_role({'contents': 'read'})
        repo = self.gate_repo(settings, self.FAKE_NAME + '\n',
                              {'file.txt': self.FAKE_NAME + '\n'})
        result = self.invoke(['--repo', 'SunJ1ayu/aiwork'], ['SunJ1ayu/aiwork'],
                             permissions={'contents': 'read', 'metadata': 'read'},
                             role='build', cwd=repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'fake-test-token')


if __name__ == "__main__":
    unittest.main()
