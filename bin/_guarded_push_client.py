"""Client protocol for docs/guarded-push.md; holds no publication credential."""
import json
from contextlib import contextmanager
import os
from pathlib import Path
import re
import selectors
import shutil
import subprocess
import sys
import tempfile
import time

from _aiwork_config import config_dir


def configuration():
    value = json.loads((config_dir() / 'push-client.json').read_text())
    if (not isinstance(value['transport'], list) or not value['transport']
            or not all(isinstance(arg, str) and arg for arg in value['transport'])
            or not Path(value['transport'][0]).is_absolute()
            or type(value['timeout_seconds']) is not int or value['timeout_seconds'] <= 0
            or type(value['max_pack_bytes']) is not int or value['max_pack_bytes'] <= 0):
        raise ValueError('client_settings_invalid')
    return value


def request(config, header, pack=None):
    # A bounded disk spool avoids copying the entire pack into request memory.
    with tempfile.TemporaryFile() as wire:
        wire.write(json.dumps(header).encode() + b'\n')
        if pack is not None:
            size = pack.seek(0, os.SEEK_END)
            if size > config['max_pack_bytes']:
                raise ValueError('request_too_large')
            pack.seek(0)
            shutil.copyfileobj(pack, wire, 65536)
        wire.seek(0)
        result = subprocess.run(config['transport'], stdin=wire,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=config['timeout_seconds'])
    # Transport diagnostics are private; never reflect them into Git/PR output.
    response = json.loads(result.stdout)
    if not isinstance(response, dict) or type(response.get('ok')) is not bool:
        raise ValueError('publisher_unavailable')
    return response


@contextmanager
def snapshot(oid, advertised, limit, timeout):
    if not re.fullmatch(r'[0-9a-f]{40}', oid):
        raise ValueError('commit_invalid')
    with tempfile.TemporaryFile() as revisions, tempfile.TemporaryFile() as pack:
        revisions.write((oid + '\n').encode())
        advertised = sorted(set(advertised))
        if any(not re.fullmatch(r'[0-9a-f]{40}', old) for old in advertised):
            raise ValueError('remote_invalid')
        # The publisher may advertise refs this checkout has never fetched.
        known = subprocess.run(['git', 'cat-file', '--batch-check=%(objectname) %(objecttype)'],
                               input=''.join(old+'\n' for old in advertised).encode(),
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               timeout=timeout, check=True)
        for line in known.stdout.splitlines():
            old, kind = line.decode().split()
            if kind != 'missing':
                revisions.write(('^' + old + '\n').encode())
        revisions.seek(0)
        with subprocess.Popen(['git', 'pack-objects', '--stdout', '--revs'],
                              stdin=revisions, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as producer:
            try:
                deadline = time.monotonic() + timeout
                with selectors.DefaultSelector() as ready:
                    ready.register(producer.stdout, selectors.EVENT_READ)
                    size = 0
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not ready.select(remaining):
                            raise ValueError('packing_timeout')
                        chunk = os.read(producer.stdout.fileno(), min(65536, limit - size + 1))
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > limit:
                            raise ValueError('request_too_large')
                        pack.write(chunk)
                if producer.wait(timeout=max(0.001, deadline-time.monotonic())):
                    raise ValueError('packing_failed')
            finally:
                if producer.poll() is None:
                    producer.kill()
                    producer.wait()
        pack.seek(0)
        yield pack


def collaboration_main():
    try:
        if len(sys.argv) != 3 or sys.argv[1] != 'collaboration-token':
            raise ValueError('usage')
        result = request(configuration(), {'op': 'collaboration-token', 'route': sys.argv[2]})
        if not result['ok']:
            raise ValueError('refused')
        token = result['token']
        if not isinstance(token, str) or not token or any(c.isspace() for c in token):
            raise ValueError('credential_invalid')
        print(token)
        return 0
    except Exception:
        print('aiwork-push-client: collaboration unavailable', file=sys.stderr)
        return 1


def remote_main():
    try:
        config = configuration()
        route = sys.argv[2].removeprefix('aiwork::')
        refs = {}
        leases = {}
        pending = []
        for raw in sys.stdin:
            line = raw.rstrip('\n')
            if line == 'capabilities':
                print('push\noption\n', flush=True)
            elif line.startswith('option '):
                if line.startswith('option cas '):
                    ref, expected = line[len('option cas '):].split(':', 1)
                    if not ref.startswith('refs/heads/') or not re.fullmatch(r'[0-9a-f]{40}', expected):
                        raise ValueError('lease_invalid')
                    leases[ref] = expected
                    print('ok', flush=True)
                else:
                    print('unsupported', flush=True)
            elif line in ('list', 'list for-push'):
                result = request(config, {'op': 'list', 'route': route})
                if not result['ok']:
                    raise ValueError('unavailable')
                refs = {ref: oid for oid, ref in result['refs']}
                for ref, oid in refs.items():
                    print(oid + ' ' + ref)
                print('', flush=True)
            elif line.startswith('push '):
                pending.append(line[5:])
            elif not line and pending:
                # One explicit destination per transaction; no implicit mirror/delete.
                if len(pending) != 1:
                    raise ValueError('one_ref_required')
                value = pending.pop()
                force = value.startswith('+')
                source, destination = value.removeprefix('+').split(':', 1)
                if not source or not destination.startswith('refs/heads/'):
                    raise ValueError('ref_invalid')
                oid = subprocess.check_output(['git', 'rev-parse', '--verify', source+'^{commit}'],
                                              stderr=subprocess.DEVNULL).decode().strip()
                old = refs.get(destination, '0'*40)
                if destination in leases:
                    if leases[destination] != old:
                        raise ValueError('remote_changed')
                    force = True
                with snapshot(oid, refs.values(), config['max_pack_bytes'],
                              config['timeout_seconds']) as pack:
                    size = pack.seek(0, os.SEEK_END)
                    result = request(config, {'op': 'push', 'route': route, 'ref': destination,
                        'new': oid, 'old': old, 'force': force, 'size': size}, pack)
                if result['ok'] and result.get('reason') == 'audit_unavailable':
                    print('git-remote-aiwork: published; audit_unavailable', file=sys.stderr)
                # Reasons and matched text never enter the Git wire response.
                print(('ok ' if result['ok'] else 'error ') + destination +
                      ('' if result['ok'] else ' publication_refused'))
                print('', flush=True)
            elif not line:
                return 0
            else:
                raise ValueError('protocol_invalid')
        return 0
    except Exception:
        print('git-remote-aiwork: publication unavailable', file=sys.stderr)
        return 1
