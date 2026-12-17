import io
import json
import urllib.error
from email.message import Message

import pytest

from application_runner import end_release


class Response:
    def __init__(self, body=b'', cookie=None):
        self.body = body
        self.headers = Message()
        if cookie:
            self.headers.add_header('Set-Cookie', cookie)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, size):
        return self.body[:size]


@pytest.mark.parametrize(('target', 'incident', 'path'), [
    ('--incident', '123', '/api/incidents/123/code-action/end-release'),
    ('--application-id', 'app-42', '/api/application/v1/incidents/app-42/end-release'),
])
def test_end_release_uses_gateway_csrf_and_reports_refusal(target, incident, path, capsys, monkeypatch):
    token = 'a' * 64 + '.' + 'b' * 64
    calls = []
    result = {'status': 200, 'body': {'state': 'handoff', 'release_id': 'rel-1',
              'termination': {'outcome': 'stopped', 'verified_stage': 'dev', 'reason': 'sensitive'},
              'secret': 'do-not-print'}}

    class Opener:
        def open(self, request, timeout):
            calls.append(request)
            if request.get_method() == 'GET':
                return Response(cookie=f'lp_operator_csrf={token}; Path=/; SameSite=Strict')
            body = json.dumps(result['body']).encode()
            if result['status'] != 200:
                raise urllib.error.HTTPError(request.full_url, result['status'], 'refused', {}, io.BytesIO(body))
            return Response(body)

    monkeypatch.setattr(end_release.urllib.request, 'build_opener', lambda *args: Opener())
    args = ['--url', 'http://127.0.0.1:4186', target, incident, '--release-id', 'rel-1', '--reason', 'reviewed']
    assert end_release.main(args) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == {'state': 'handoff', 'release_id': 'rel-1',
                                     'termination': {'outcome': 'stopped', 'verified_stage': 'dev'}}
    assert not output.err
    get, post = calls
    assert get.full_url == 'http://127.0.0.1:4186/'
    assert post.full_url == 'http://127.0.0.1:4186' + path
    assert json.loads(post.data) == {'release_id': 'rel-1', 'reason': 'reviewed'}
    assert post.get_header('Origin') == 'http://127.0.0.1:4186'
    assert post.get_header('X-liveprobe-client') == 'dashboard'
    assert post.get_header('Cookie') == 'lp_operator_csrf=' + token
    assert post.get_header('X-liveprobe-operator-csrf') == token
    assert post.get_header('Authorization') is None
    result.update(status=409, body={'detail': {'code': 'release_fingerprint_conflict', 'message': 'do-not-print'}})
    assert end_release.main(args) == 1
    output = capsys.readouterr()
    assert json.loads(output.err) == {'error': 'release_fingerprint_conflict', 'status': 409}
    assert 'do-not-print' not in output.out + output.err
    result['body'] = {'code': 'release_job_in_progress'}
    assert end_release.main(args) == 1
    assert json.loads(capsys.readouterr().err)['error'] == 'release_job_in_progress'
    result.update(status=200, body={'unexpected': 'response'})
    assert end_release.main(args) == 1
    assert 'operator_gateway_or_request_failed' in capsys.readouterr().err


def test_end_release_rejects_untrusted_url_and_invalid_ids():
    for url, flag, incident in [('http://example.com', '--incident', '123'),
                                ('http://127.0.0.1:1234/path', '--incident', '123'),
                                ('http://127.0.0.1:1234', '--incident', '../1'),
                                ('http://127.0.0.1:1234', '--application-id', 'a/b')]:
        with pytest.raises(SystemExit):
            end_release.main(['--url', url, flag, incident, '--release-id', 'r', '--reason', 'reviewed'])


def test_end_release_requires_gateway_cookie(monkeypatch, capsys):
    class Opener:
        def open(self, request, timeout):
            assert request.get_method() == 'GET'
            return Response()
    monkeypatch.setattr(end_release.urllib.request, 'build_opener', lambda *args: Opener())
    assert end_release.main(['--url', 'http://127.0.0.1:4186', '--incident', '1',
                             '--release-id', 'r', '--reason', 'reviewed']) == 1
    assert 'operator_gateway_or_request_failed' in capsys.readouterr().err


def test_release_id_may_contain_punctuation(monkeypatch, capsys):
    token = 'a' * 64 + '.' + 'b' * 64
    class Opener:
        def open(self, request, timeout):
            if request.get_method() == 'GET':
                return Response(cookie=f'lp_operator_csrf={token}')
            return Response(json.dumps({'state': 'handoff', 'release_id': 'sha256:abc.def'}).encode())
    monkeypatch.setattr(end_release.urllib.request, 'build_opener', lambda *args: Opener())
    assert end_release.main(['--url', 'http://127.0.0.1:4186', '--incident', '1',
                             '--release-id', 'sha256:abc.def', '--reason', 'reviewed']) == 0
    assert json.loads(capsys.readouterr().out)['release_id'] == 'sha256:abc.def'
