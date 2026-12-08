"""Client protocol for docs/guarded-push.md; holds no publication credential."""
import json
from pathlib import Path
import re
import subprocess
import sys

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


def request(config, header, pack=b''):
    if len(pack) > config['max_pack_bytes']:
        raise ValueError('request_too_large')
    result = subprocess.run(config['transport'],
                            input=json.dumps(header).encode() + b'\n' + pack,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=config['timeout_seconds'])
    # Transport diagnostics are private; never reflect them into Git/PR output.
    response = json.loads(result.stdout)
    if not isinstance(response, dict) or type(response.get('ok')) is not bool:
        raise ValueError('publisher_unavailable')
    return response


def snapshot(oid):
    if not re.fullmatch(r'[0-9a-f]{40}', oid):
        raise ValueError('commit_invalid')
    return subprocess.check_output(['git', 'pack-objects', '--stdout', '--revs'],
                                   input=(oid + '\n').encode(), stderr=subprocess.DEVNULL)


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
        pending = []
        for raw in sys.stdin:
            line = raw.rstrip('\n')
            if line == 'capabilities':
                print('push\noption\n', flush=True)
            elif line.startswith('option '):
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
                pack = snapshot(oid)
                result = request(config, {'op': 'push', 'route': route, 'ref': destination,
                    'new': oid, 'old': refs.get(destination, '0'*40), 'force': force,
                    'size': len(pack)}, pack)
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
