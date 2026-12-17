"""End an incident release through the existing signed loopback operator gateway."""
import argparse
from http.cookies import SimpleCookie
import json
import re
import sys
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .human_login import NoRedirect


TOKEN = re.compile(r'[a-f0-9]{64}\.[a-f0-9]{64}\Z')
CODE = re.compile(r'[a-zA-Z0-9_-]{1,128}\Z')


def error_code(body):
    if not isinstance(body, dict):
        return None
    value = body.get('error', body.get('detail', body.get('code')))
    if isinstance(value, dict):
        value = value.get('code')
    return value if isinstance(value, str) and CODE.fullmatch(value) else None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True, help='Signed local operator gateway root, e.g. http://127.0.0.1:4186')
    incident = parser.add_mutually_exclusive_group(required=True)
    incident.add_argument('--incident', help='Numeric Core incident ID')
    incident.add_argument('--application-id', help='Direct Application incident ID')
    parser.add_argument('--release-id', required=True)
    parser.add_argument('--reason', required=True)
    args = parser.parse_args(argv)
    try:
        parsed = urlsplit(args.url)
        valid_url = (parsed.scheme == 'http' and parsed.hostname == '127.0.0.1' and parsed.port is not None
                     and not parsed.username and not parsed.password and parsed.path in ('', '/')
                     and not parsed.query and not parsed.fragment and parsed.netloc == f'127.0.0.1:{parsed.port}')
    except ValueError:
        valid_url = False
    if not valid_url:
        parser.error('--url must be a signed 127.0.0.1 HTTP gateway root with a port')
    if args.incident and not re.fullmatch(r'[0-9]{1,20}', args.incident):
        parser.error('--incident must be a numeric Core incident ID')
    if args.application_id and not re.fullmatch(r'[a-zA-Z0-9_-]{1,128}', args.application_id):
        parser.error('--application-id must be an Application incident ID')
    if not args.release_id.strip() or not args.reason.strip():
        parser.error('--release-id and --reason must not be empty')
    path = (f'/api/incidents/{args.incident}/code-action/end-release' if args.incident else
            f'/api/application/v1/incidents/{args.application_id}/end-release')
    base = f'http://{parsed.netloc}'
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        request = urllib.request.Request(base + '/', headers={'Accept': 'text/html', 'Sec-Fetch-Dest': 'document'})
        with opener.open(request, timeout=15) as response:
            cookie = SimpleCookie()
            for header in response.headers.get_all('Set-Cookie', []):
                cookie.load(header)
            token = cookie['lp_operator_csrf'].value if 'lp_operator_csrf' in cookie else ''
        if not TOKEN.fullmatch(token):
            raise ValueError('operator_gateway_required')
        request = urllib.request.Request(base + path, method='POST',
            data=json.dumps({'release_id': args.release_id, 'reason': args.reason}).encode(),
            headers={'Content-Type': 'application/json', 'Origin': base, 'X-LiveProbe-Client': 'dashboard',
                     'Cookie': 'lp_operator_csrf=' + token, 'X-LiveProbe-Operator-Csrf': token})
        with opener.open(request, timeout=15) as response:
            result = json.loads(response.read(16385))
        if not isinstance(result, dict):
            raise ValueError('invalid_response')
        state = result.get('state')
        if (not isinstance(state, str) or not CODE.fullmatch(state)
                or result.get('release_id') != args.release_id):
            raise ValueError('invalid_response')
        summary = {'state': state, 'release_id': args.release_id}
        termination = result.get('termination')
        if isinstance(termination, dict):
            summary['termination'] = {k: v for k, v in termination.items()
                                      if k in ('outcome', 'verified_stage') and isinstance(v, str)
                                      and CODE.fullmatch(v)}
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    except urllib.error.HTTPError as exc:
        try:
            code = error_code(json.loads(exc.read(16385)))
        except (ValueError, UnicodeError):
            code = None
        print(json.dumps({'error': code or 'request_refused', 'status': exc.code}), file=sys.stderr)
        return 1
    except (OSError, ValueError, UnicodeError):
        print(json.dumps({'error': 'operator_gateway_or_request_failed'}), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
