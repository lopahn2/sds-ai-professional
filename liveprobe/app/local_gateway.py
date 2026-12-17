"""운영자 접속 게이트웨이. 대시보드 Pod 안의 루프백에서만 듣고, `kubectl port-forward`로만 닿는다.

쓰기 요청(승인·답변)에 붙는 운영자 서명은 여기서만 만든다. 서명 키는 브라우저에 보내지 않는다.
"""
from __future__ import annotations

import argparse
import hmac
import http.client
import re
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from . import local_operator as operator

HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te', 'trailer',
       'transfer-encoding', 'upgrade'}
PAGES = re.compile(r'/|/index\.html|/(?:incidents|application|settings|ledger|map)'
                   r'|/incidents/(?:[0-9]+|application/[A-Za-z0-9_-]{1,128})')
# An approved direct action answers only after its rollout (up to 120 s) and its recovery check (up to 135 s plus the reads).
APPROVAL = re.compile(r'/api/actions/[0-9]+/approve')


def reply_timeout(method, path):
    return 420 if method == 'POST' and APPROVAL.fullmatch(urlsplit(path).path) else 60


def server(upstream, read_key, operator_key, port, upstream_host):
    target = urlsplit(upstream)
    if target.scheme != 'http' or target.hostname not in ('127.0.0.1', 'localhost') or target.path not in ('', '/'):
        raise ValueError('upstream_invalid')
    if not read_key or not operator_key or hmac.compare_digest(read_key, operator_key):
        raise ValueError('gateway_keys_invalid')
    front = f'127.0.0.1:{port}'

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.0'

        def log_message(self, *args):
            pass  # URL·헤더·쿠키를 남기지 않는다.

        def forward(self):
            if (len(self.headers.get_all('Host', [])) != 1 or self.headers.get('Host', '').lower() != front
                    or not self.path.startswith('/') or self.path.startswith('//')):
                self.send_error(403); return
            origin, path = self.headers.get('Origin'), urlsplit(self.path).path
            page = PAGES.fullmatch(path) is not None
            document = (self.command in ('GET', 'HEAD') and page and 'text/html' in self.headers.get('Accept', '')
                        and self.headers.get('Sec-Fetch-Dest') in (None, 'document'))
            if not document and (origin not in (None, 'http://' + front)
                                 or self.headers.get('Sec-Fetch-Site') not in (None, 'same-origin', 'none')):
                self.send_error(403); return
            # The signed double-submit cookie is readable by same-origin UI. The signing key never is.
            cookie = SimpleCookie()
            try:
                cookie.load(self.headers.get('Cookie', ''))
            except CookieError:
                self.send_error(400); return
            nonce = cookie[operator.COOKIE].value if operator.COOKIE in cookie else None
            operator_call = operator.human_path(self.path) and not self.headers.get('Authorization')
            from_dashboard = self.headers.get('X-LiveProbe-Client') == 'dashboard' and operator.valid_token(operator_key, nonce)
            if operator_call and self.command not in operator.SAFE and (
                    origin != 'http://' + front or not from_dashboard
                    or not hmac.compare_digest(nonce.encode(), self.headers.get(operator.CSRF, '').encode())):
                self.send_error(403); return
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                self.send_error(400); return
            if not 0 <= length <= 2_000_000 or self.headers.get('Transfer-Encoding'):
                self.send_error(413); return
            dropped = HOP | {p.strip().lower() for p in self.headers.get('Connection', '').split(',')} | {
                'host', 'x-liveprobe-local-read', 'x-liveprobe-local-view', operator.HEADER}
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in dropped and not k.lower().startswith(('x-forwarded-', 'forwarded'))}
            headers['Host'] = upstream_host
            headers['X-LiveProbe-Local-Read'] = read_key.decode()
            if operator_call and from_dashboard:
                headers[operator.HEADER] = operator.proof(operator_key, self.command, self.path, upstream_host, nonce)
            if origin:
                headers['Origin'] = 'http://' + upstream_host
            conn = http.client.HTTPConnection(target.hostname, target.port, timeout=reply_timeout(self.command, self.path))
            try:
                conn.request(self.command, self.path, body=self.rfile.read(length) if length else None, headers=headers)
                response = conn.getresponse()
                self.send_response(response.status)
                for k, v in response.getheaders():
                    if k.lower() not in HOP | {'content-length', 'server', 'date'}:
                        self.send_header(k, v)
                if document and response.status == 200:
                    if not operator.valid_token(operator_key, nonce):
                        nonce = operator.new_token(operator_key)
                    self.send_header('Set-Cookie', f'{operator.COOKIE}={nonce}; Path=/; SameSite=Strict')
                    self.send_header('Cache-Control', 'no-store')
                if page:
                    self.send_header('X-Frame-Options', 'DENY')
                self.send_header('Connection', 'close')
                self.end_headers()
                if self.command != 'HEAD':
                    while data := response.read1(16384):
                        self.wfile.write(data); self.wfile.flush()
            except (OSError, http.client.HTTPException):
                self.close_connection = True
            finally:
                conn.close()

        do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = forward

    return ThreadingHTTPServer(('127.0.0.1', port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--upstream', default='http://127.0.0.1:80')
    parser.add_argument('--upstream-host', default='liveprobe.localhost')
    parser.add_argument('--read-key-file', required=True)
    parser.add_argument('--operator-key-file', required=True)
    parser.add_argument('--port', type=int, required=True, help='브라우저가 여는 포트와 같아야 한다')
    args = parser.parse_args()
    server(args.upstream, operator.private_key(args.read_key_file), operator.private_key(args.operator_key_file),
           args.port, args.upstream_host).serve_forever()


if __name__ == '__main__':
    main()
