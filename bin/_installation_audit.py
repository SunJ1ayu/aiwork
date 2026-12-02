"""Enumerate an App installation with an unscoped metadata-only token.

Called only by gh-app-token --installation-audit. JWT arrives on stdin.
No repository names, credentials or API diagnostics are returned.
"""
import json
import sys
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError('redirect_refused')


def audit(installation_id, app_id, jwt, request):
    installation = request('GET', '/app/installations/' + installation_id, jwt)
    if (str(installation['id']) != installation_id or str(installation['app_id']) != app_id
            or installation.get('suspended_at') is not None):
        raise ValueError('installation_invalid')
    app = request('GET', '/app', jwt)
    if str(app['id']) != app_id:
        raise ValueError('app_invalid')
    if installation['repository_selection'] != 'selected':
        return {'login': app['slug'] + '[bot]',
                'repository_selection': installation['repository_selection'],
                'repository_ids': [], 'total_count': 0}
    # Omit repositories/repository_ids: GitHub must grant the entire installation.
    grant = request('POST', '/app/installations/' + installation_id + '/access_tokens',
                    jwt, {'permissions': {'metadata': 'read'}})
    try:
        if grant['permissions'] != {'metadata': 'read'}:
            raise ValueError('grant_not_metadata_only')
        ids = []
        page = 1
        total = None
        while True:
            result = request('GET', '/installation/repositories?per_page=100&page=' + str(page), grant['token'])
            if total is None:
                total = result['total_count']
            if type(total) is not int or total < 0 or total != result['total_count']:
                raise ValueError('repository_total_changed')
            batch = result['repositories']
            if not isinstance(batch, list) or len(batch) > 100:
                raise ValueError('repository_page_invalid')
            ids.extend(r['id'] for r in batch)
            if len(batch) < 100:
                break
            if len(ids) > total:
                raise ValueError('repository_total_invalid')
            page += 1
        # Repeat installation metadata after enumeration to detect selection changes.
        after = request('GET', '/app/installations/' + installation_id, jwt)
        if after != installation:
            raise ValueError('installation_changed')
        if (len(ids) != total or len(set(ids)) != total
                or not all(type(i) is int and i > 0 for i in ids)):
            raise ValueError('repository_list_incomplete')
        return {'login': app['slug'] + '[bot]',
                'repository_selection': installation['repository_selection'],
                'repository_ids': ids, 'total_count': total}
    finally:
        request('DELETE', '/installation/token', grant['token'])


def main():
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def request(method, path, token, data=None):
        req = urllib.request.Request('https://api.github.com' + path,
            data=None if data is None else json.dumps(data).encode(), method=method,
            headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                     'Content-Type': 'application/json',
                     'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'aiwork-installation-audit'})
        with opener.open(req, timeout=30) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError('response_too_large')
        return json.loads(raw) if raw else None

    try:
        result = audit(sys.argv[1], sys.argv[2], sys.stdin.read().strip(), request)
        print(json.dumps(result))
        return 0
    except Exception:
        print('installation audit refused', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
