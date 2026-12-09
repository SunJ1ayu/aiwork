"""Offline acceptance of checked publication and collaboration operations."""
import os
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _no_egress  # noqa: E402,F401
import json
import runpy
import shlex
import shutil
import subprocess
import tempfile
import unittest
from _test_settings import write_programs

ROOT = Path(__file__).resolve().parents[1]


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'work'
        self.remote = self.root / 'remote.git'
        self.git('init', '--bare', '-q', str(self.remote), cwd=self.root)
        self.git('init', '-q', str(self.repo), cwd=self.root)
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        (self.repo / 'file.txt').write_text('initial\n')
        self.commit()
        self.git('push', '-q', str(self.remote), 'HEAD:refs/heads/main')
        self.code = self.root / 'publisher'
        shutil.copytree(ROOT / 'bin', self.code / 'bin')
        shutil.copytree(ROOT / '.aiwork', self.code / '.aiwork')
        self.settings = self.root / 'publisher-settings'
        self.settings.mkdir(mode=0o700)
        write_programs(self.settings)
        (self.settings / 'private-terms').write_text('ZZ-Imaginary-Publication-Fixture\n')
        self.state = self.root / 'state'
        self.state.mkdir(mode=0o700)
        signer = self.root / 'signer'
        signer.write_text('#!/usr/bin/python3\nimport sys\nprint("fixture-collaboration" if "--collaboration" in sys.argv else "fixture-publication")\n')
        signer.chmod(0o700)
        git = self.root / 'git-fixture'
        self.auth_log = self.root / 'auth-log'
        git.write_text(f'''#!/usr/bin/python3
import os,subprocess,sys
args=sys.argv[1:]
with open({str(self.root/'git-operations')!r},'a') as stream:
    stream.write(' '.join(args)+'\\n')
phase=next((name for name in ('ls-remote','fetch','push') if name in args),None)
if phase:
    # Exercise Git's real credential protocol even with a local offline remote.
    result=subprocess.run(['/usr/bin/git','-c','credential.helper=','credential','fill'],
        input='protocol=https\\nhost=github.com\\n\\n',text=True,capture_output=True)
    fields=dict(line.split('=',1) for line in result.stdout.splitlines() if '=' in line)
    expected='fixture-publication' if phase=='push' else 'fixture-collaboration'
    if result.returncode or fields.get('username')!='x-access-token' or fields.get('password')!=expected:
        sys.exit(91)
    # Simulate Git asking again at a redirected destination during the same push.
    for url in ('https://elsewhere.invalid', 'https://github.com.example',
                'http://github.com', 'https://github.com:444',
                'https://github.com@elsewhere.invalid'):
        denied=subprocess.run(['/usr/bin/git','-c','credential.helper=','credential','fill'],
            input='url='+url+'\\n\\n',text=True,capture_output=True)
        if denied.returncode == 0 or expected in denied.stdout+denied.stderr:
            sys.exit(92)
    with open({str(self.auth_log)!r},'a') as stream:
        stream.write(phase+'\\n')
args=[a.replace('https://github.com/example/project.git',{str(self.remote)!r}) for a in args]
args=[a.replace('protocol.file.allow=never','protocol.file.allow=always') for a in args]
os.execv('/usr/bin/git',['git',*args])
''')
        git.chmod(0o700)
        self.config = self.root / 'publisher.json'
        self.config.write_text(json.dumps({'state_dir':str(self.state), 'git':str(git),
            'token_command':[str(signer)], 'timeout_seconds':30, 'max_pack_bytes':10000000,
            'routes':{'fixture':{'repo':'example/project', 'family':'openai',
                'settings':str(self.settings), 'branch_prefixes':['refs/heads/openai/']}}}))
        self.config.chmod(0o600)
        self.client_settings = self.root / 'client-settings'
        self.client_settings.mkdir()
        write_programs(self.client_settings)
        # The deployed transport selects its interpreter before any request data.
        self.launcher = self.root / 'launch-publisher'
        self.launcher.write_text('#!/bin/sh\nexec /usr/bin/env -i PATH=/usr/bin:/bin '
            + shlex.join([str(self.settings/'programs/python3'), '-E', '-s',
                          str(self.code/'bin/aiwork-push-broker'), '--config', str(self.config)])
            + '\n')
        self.launcher.chmod(0o700)
        (self.client_settings / 'push-client.json').write_text(json.dumps({
            'timeout_seconds':40, 'max_pack_bytes':10000000,
            'transport':[str(self.launcher)]}))
        self.env = dict(os.environ, AIWORK_CONFIG_DIR=str(self.client_settings),
                        PATH=str(ROOT / 'bin')+os.pathsep+os.environ['PATH'])
        for name in ('GH_TOKEN', 'GITHUB_TOKEN', 'AIWORK_APPS_DIR', 'AIWORK_BUILDER_FAMILY'):
            self.env.pop(name, None)

    def git(self, *args, cwd=None):
        return subprocess.check_output(['git', *args], cwd=cwd or self.repo, stderr=subprocess.DEVNULL).decode().strip()

    def commit(self):
        self.git('add', '.')
        self.git('commit', '-qm', 'fixture update')
        return self.git('rev-parse', 'HEAD')

    def push(self, branch='clean', *options, remote='aiwork::fixture'):
        return subprocess.run(['git','push',*options,remote,'HEAD:refs/heads/openai/'+branch],
                              cwd=self.repo, env=self.env, text=True, capture_output=True, timeout=50)

    def test_clean_publication_and_collaboration(self):
        (self.repo / 'file.txt').write_text('ordinary change\n')
        oid = self.commit()
        result = self.push()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(self.auth_log.read_text().splitlines()), {'ls-remote','fetch','push'})
        self.assertEqual(self.git('--git-dir='+str(self.remote),'rev-parse','refs/heads/openai/clean',cwd=self.root),oid)
        token = subprocess.run([str(ROOT/'bin/aiwork-push-client'),'collaboration-token','fixture'],
                               env=self.env,capture_output=True,text=True,timeout=40)
        self.assertEqual(token.returncode,0,token.stderr)
        self.assertEqual(token.stdout.strip(),'fixture-collaboration')
        self.assertFalse((self.client_settings/'apps').exists())
        self.assertNotIn('fixture-publication',result.stdout+result.stderr)

    def test_credential_definition_rename_preserves_publication(self):
        # A definition rename must travel through the real Git credential bridge.
        broker=self.code/'bin/aiwork-push-broker'
        before=broker.read_text()
        after=before.replace('AIWORK_PUBLISH_TOKEN','AIWORK_PUSH_TOKEN')
        self.assertNotEqual(before,after)
        broker.write_text(after)
        (self.repo/'file.txt').write_text('ordinary authenticated publication\n')
        oid=self.commit()
        result=self.push('credential-definition')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(set(self.auth_log.read_text().splitlines()), {'ls-remote','fetch','push'})
        self.assertEqual(self.git('--git-dir='+str(self.remote),'rev-parse',
                                 'refs/heads/openai/credential-definition',cwd=self.root),oid)

    def test_ambiguous_askpass_requests_are_refused(self):
        # Mutating only the production definition must not disable the host test.
        broker = self.code/'bin/aiwork-push-broker'
        source = broker.read_text()
        original_name = runpy.run_path(str(broker))['REMOTE_ENV']
        changed = source.replace(repr(original_name), repr(original_name+'_FIXTURE'))
        self.assertNotEqual(source, changed)
        broker.write_text(changed)
        definitions = runpy.run_path(str(broker))
        env = dict(self.env)
        env[definitions['TOKEN_ENV']] = 'fixture-secret'
        env[definitions['REMOTE_ENV']] = 'https://github.com/example/project.git'
        env[definitions['PYTHON_ENV']] = str(self.settings/'programs/python3')
        valid = subprocess.run([str(self.code/'bin/_push-askpass'),
                                "Password for 'https://github.com': "],
                               env=env, text=True, capture_output=True)
        self.assertEqual(valid.returncode, 0, valid.stderr)
        self.assertEqual(valid.stdout, 'fixture-secret\n')
        for prompt in ("Password", "Username", "Password for github.com:",
                       "Password for 'https://github.com@elsewhere.invalid': ",
                       "Password for 'https://github.com#@elsewhere.invalid': ",
                       "Password for 'https://github.com': extra",
                       "Password for 'https://github.com\n.evil': "):
            with self.subTest(prompt=prompt):
                result = subprocess.run([str(self.code/'bin/_push-askpass'), prompt],
                                        env=env, text=True, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, '')
        env.pop(definitions['REMOTE_ENV'])
        result = subprocess.run([str(self.code/'bin/_push-askpass'),
                                 "Password for 'https://github.com': "],
                                env=env, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, '')

    def test_incremental_pack_fits_limit_and_ignores_unknown_remote_objects(self):
        (self.repo/'large.bin').write_bytes(os.urandom(100000))
        self.commit()
        self.git('push', '-q', str(self.remote), 'HEAD:refs/heads/main')
        # A remote-only commit must not be passed as an invalid exclusion.
        other = self.root/'other'
        self.git('clone', '-q', str(self.remote), str(other), cwd=self.root)
        self.git('config', 'user.name', 'Fixture', cwd=other)
        self.git('config', 'user.email', 'fixture@example.invalid', cwd=other)
        self.git('checkout', '-qb', 'remote-only', 'origin/main', cwd=other)
        (other/'other').write_text('remote only\n')
        self.git('add', '.', cwd=other)
        self.git('commit', '-qm', 'remote only', cwd=other)
        self.git('push', '-q', str(self.remote), 'HEAD', cwd=other)
        (self.repo/'file.txt').write_text('small new change\n')
        oid = self.commit()
        settings = self.client_settings/'push-client.json'
        config = json.loads(settings.read_text())
        config['max_pack_bytes'] = 4096
        settings.write_text(json.dumps(config))
        result = self.push('incremental')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git('--git-dir='+str(self.remote), 'rev-parse',
                                 'refs/heads/openai/incremental', cwd=self.root), oid)

    def test_large_pack_is_stopped_before_producer_finishes(self):
        marker = self.root/'producer-finished'
        # Git prepends its own exec-path before invoking helpers. The configured
        # client program directory is prepended by _python after that step.
        fake = self.client_settings/'programs'
        program = fake/'git'
        real_git = shutil.which('git')
        program.write_text('#!'+sys.executable+'\nimport os,sys\n'
                          f'if sys.argv[1] != "pack-objects": os.execv({real_git!r}, ["git", *sys.argv[1:]])\n'
                          'for _ in range(1024):\n os.write(1,b"x"*65536)\n'
                          f'open({str(marker)!r},"w").close()\n')
        program.chmod(0o700)
        settings = self.client_settings/'push-client.json'
        config = json.loads(settings.read_text())
        config['max_pack_bytes'] = 1024
        settings.write_text(json.dumps(config))
        self.env['PATH'] = str(fake)+os.pathsep+self.env['PATH']
        result = self.push('large-pack')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(marker.exists())

    def test_tag_only_history_is_not_repacked_or_rescanned(self):
        (self.repo/'old.txt').write_text('ZZ-Imaginary-Publication-Fixture\n')
        (self.repo/'large.bin').write_bytes(os.urandom(100000))
        self.commit()
        self.git('tag', '-a', 'old-only', '-m', 'fixture tag')
        self.git('push', '-q', str(self.remote), 'refs/tags/old-only')
        (self.repo/'file.txt').write_text('clean addition after tag\n')
        oid = self.commit()
        settings = self.client_settings/'push-client.json'
        config = json.loads(settings.read_text())
        config['max_pack_bytes'] = 4096
        settings.write_text(json.dumps(config))
        result = self.push('tag-history')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git('--git-dir='+str(self.remote), 'rev-parse',
                                 'refs/heads/openai/tag-history', cwd=self.root), oid)

    def test_force_and_force_with_lease_keep_old_oid_constraint(self):
        base = self.git('rev-parse', 'HEAD')
        (self.repo/'file.txt').write_text('first line\n')
        old = self.commit()
        self.git('push', '-q', str(self.remote), 'HEAD:refs/heads/openai/lease')
        self.git('reset', '--hard', base)
        (self.repo/'file.txt').write_text('divergent line\n')
        new = self.commit()
        self.assertNotEqual(self.push('lease').returncode, 0)
        stale = self.push('lease', '--force-with-lease=refs/heads/openai/lease:'+base)
        self.assertNotEqual(stale.returncode, 0)
        leased = self.push('lease', '--force-with-lease=refs/heads/openai/lease:'+old)
        self.assertEqual(leased.returncode, 0, leased.stderr)
        self.git('reset', '--hard', old)
        forced = self.push('lease', '--force')
        self.assertEqual(forced.returncode, 0, forced.stderr)
        self.git('remote', 'add', 'publisher', 'aiwork::fixture')
        self.git('update-ref', 'refs/remotes/publisher/openai/lease', old)
        self.git('reset', '--hard', new)
        tracked = self.push('lease', '--force-with-lease', remote='publisher')
        self.assertEqual(tracked.returncode, 0, tracked.stderr)
        self.assertNotEqual(old, new)

    def test_existing_remote_private_history_is_excluded(self):
        (self.repo/'old.txt').write_text('ZZ-Imaginary-Publication-Fixture\n')
        self.commit()
        self.git('push', '-q', str(self.remote), 'HEAD:refs/heads/main')
        (self.repo/'file.txt').write_text('clean addition\n')
        self.commit()
        clean = self.push('old-history')
        self.assertEqual(clean.returncode, 0, clean.stderr)
        # This mutation must make precisely the same scenario fail.
        broker = self.code/'bin/aiwork-push-broker'
        source = broker.read_text()
        changed = source.replace("'--not', '--remotes=origin'", "'--not', '--remotes=missing'")
        self.assertNotEqual(source, changed)
        broker.write_text(changed)
        (self.repo/'file.txt').write_text('another clean addition\n')
        self.commit()
        self.assertNotEqual(self.push('old-history-mutated').returncode, 0)
        self.assertIn('privacy_rejected', (self.state/'history.jsonl').read_text())

    def test_completed_push_survives_final_audit_failure(self):
        self.fail_audit('published')
        (self.repo/'file.txt').write_text('published despite audit failure\n')
        oid = self.commit()
        result = self.push('audit-failure')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('audit_unavailable', result.stderr)
        self.assertEqual(self.git('--git-dir='+str(self.remote), 'rev-parse',
                                 'refs/heads/openai/audit-failure', cwd=self.root), oid)

    def test_privacy_scan_uses_configured_git(self):
        (self.repo/'file.txt').write_text('clean scan\n')
        self.commit()
        result = self.push('git-binding')
        self.assertEqual(result.returncode, 0, result.stderr)
        # The configured wrapper sees every Git command, including scanner reads.
        # Logging is injected independently of the scanner's invocation shape.
        # Existing auth phases alone do not prove which Git scans the commit.
        self.assertIn('rev-list', (self.root/'git-operations').read_text())

    def test_prepublication_audit_failure_still_refuses(self):
        self.fail_audit('checked')
        (self.repo/'file.txt').write_text('not published without audit\n')
        self.commit()
        result = self.push('pre-audit-failure')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.git('--git-dir='+str(self.remote), 'for-each-ref',
                                  'refs/heads/openai/pre-audit-failure', cwd=self.root))

    def fail_audit(self, phase):
        broker = self.code/'bin/aiwork-push-broker'
        before = broker.read_text()
        after = before.replace('    def audit(self, reason, request, report=None):\n',
                               '    def audit(self, reason, request, report=None):\n'
                               f'        if reason == {phase!r}:\n'
                               '            raise OSError("fixture audit failure")\n')
        self.assertNotEqual(before, after)
        broker.write_text(after)

    def test_publisher_does_not_bootstrap_from_caller_settings(self):
        fake = self.root/'caller-settings'
        (fake/'programs').mkdir(parents=True)
        marker = self.root/'caller-python-ran'
        python = fake/'programs/python3'
        python.write_text('#!/bin/sh\ntouch '+shlex.quote(str(marker))+'\nexit 99\n')
        python.chmod(0o700)
        # Direct shell execution must fail closed rather than selecting Python.
        result = subprocess.run(['/bin/sh', str(self.code/'bin/aiwork-push-broker'), '--help'],
                                env=dict(self.env, AIWORK_CONFIG_DIR=str(fake)),
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(marker.exists())
        (self.repo/'file.txt').write_text('fixed launcher\n')
        self.commit()
        self.assertEqual(self.push('fixed-launcher').returncode, 0)

    def snapshot(self, oid):
        from _guarded_push_client import snapshot
        return self.enterContext(snapshot(oid, (), 10000000, 30))

    def test_private_content_is_refused_with_fixed_receipt(self):
        for content in ('ZZ-Imaginary-Publication-Fixture', 'sk'+'-'+'a'*30):
            with self.subTest(kind='registered' if content.startswith('ZZ') else 'shape'):
                (self.repo/'file.txt').write_text(content+'\n')
                self.commit()
                result=self.push('declined')
                self.assertNotEqual(result.returncode,0)
                self.assertNotIn(content,result.stdout+result.stderr)
                self.assertFalse(self.git('--git-dir='+str(self.remote),'for-each-ref','refs/heads/openai/declined',cwd=self.root))
                history=(self.state/'history.jsonl').read_text()
                self.assertIn('privacy_rejected',history)
                self.assertNotIn(content,history)

    def test_unavailable_check_is_refused(self):
        (self.settings/'private-terms').unlink()
        result=self.push('unavailable')
        self.assertNotEqual(result.returncode,0)
        self.assertIn('privacy_check_unavailable',(self.state/'history.jsonl').read_text())
        (self.settings/'private-terms').mkdir()
        self.assertNotEqual(self.push('unreadable').returncode,0)

    def test_target_scope_and_remote_change(self):
        (self.repo/'file.txt').write_text('ordinary change\n')
        oid=self.commit()
        result=subprocess.run(['git','push','aiwork::fixture','HEAD:refs/heads/main'],
                              cwd=self.repo,env=self.env,text=True,capture_output=True,timeout=50)
        self.assertNotEqual(result.returncode,0)
        sys.path.insert(0,str(ROOT/'bin'))
        from _guarded_push_client import request
        saved=os.getcwd()
        try:
            os.chdir(self.repo)
            pack=self.snapshot(oid)
            config=json.loads((self.client_settings/'push-client.json').read_text())
            result=request(config,{'op':'push','route':'fixture','ref':'refs/heads/openai/stale',
                'new':oid,'old':'1'*40,'force':True,'size':pack.seek(0, 2)},pack)
            self.assertFalse(result['ok'])
            self.assertEqual(result['reason'],'remote_changed')
        finally:
            os.chdir(saved)

    def test_pinned_snapshot_and_later_revision(self):
        sys.path.insert(0,str(ROOT/'bin'))
        from _guarded_push_client import request
        (self.repo/'file.txt').write_text('checked snapshot\n')
        checked=self.commit()
        saved=os.getcwd()
        try:
            os.chdir(self.repo)
            pack=self.snapshot(checked)
            (self.repo/'file.txt').write_text('ZZ-Imaginary-Publication-Fixture\n')
            later=self.commit()
            req={'op':'push','route':'fixture','ref':'refs/heads/openai/pinned',
                 'old':'0'*40,'new':checked,'force':False,'size':pack.seek(0, 2)}
            config=json.loads((self.client_settings/'push-client.json').read_text())
            self.assertTrue(request(config,req,pack)['ok'])
            self.assertEqual(self.git('--git-dir='+str(self.remote),'rev-parse','refs/heads/openai/pinned',cwd=self.root),checked)
            req.update(old=checked,new=later)
            pack=self.snapshot(later);req['size']=pack.seek(0, 2)
            self.assertFalse(request(config,req,pack)['ok'])
        finally:
            os.chdir(saved)


if __name__ == '__main__':
    unittest.main()
