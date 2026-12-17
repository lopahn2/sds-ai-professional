"""P18 deterministic exception parsing and repeated error intake."""
import pytest
from app.config import AppConfig, Settings

PY = 'Traceback (most recent call last):\n  File "/usr/lib/python/lib.py", line 1, in run\n  File "/app/PaymentService.py", line 42, in pay\nValueError: broken payment'
JAVA = 'java.lang.IllegalStateException: broken payment\n\tat java.base.Thread.run(Thread.java:9)\n\tat io.liveprobe.payment.PaymentService.pay(PaymentService.java:42)'
NODE = 'TypeError: broken payment\n    at run (/app/node_modules/pkg/lib.js:1:2)\n    at pay (/app/PaymentService.js:42:3)'

# Incident 1932, opening audit 36739. The stored sample ends partway through "lstat".
_READINESS = ('{"timestamp": "2026-12-04T20:57:45+00:00", "level": "INFO", "system": "samsung-delivery", '
              '"service": "notification", "environment": "dev", "event": "http_access", "method": "GET", '
              '"uri": "/healthz/ready", "status": 200, "duration_seconds": 0.000209}')
_POD_LOG = "/var/log/pods/dev_notification-7cdf67f9c-9plfq_28423ef8-46e7-498b-8e03-855bb5db14cd/notification/0.log"
_READER = f'failed to try resolving symlinks in path "{_POD_LOG}": '
_INCIDENT_1932 = _READINESS + "\n" + _READER + "lst"
_COMPLETE_READER = _READER + f"lstat {_POD_LOG}: no such file or directory"
_PARENT_READER = _READER + f"lstat {_POD_LOG.rsplit('/', 1)[0]}: no such file or directory"
# The collector has already masked the tail of the lstat path in Loki.
_MASKED_READER = (_READER + "lstat /var/log/pods/dev_notification-7cdf67f9c-9plfq_"
                  "28423ef8-46e7-498b-8e03-[REDACTED_KEY_MATERIAL]: no such file or directory")


@pytest.mark.parametrize("marker", ["[REDACTED]", "[REDACTED_PRIVATE_KEY]", "[REDACTED_KEY]", "[REDACTED_JWT]"])
def test_reader_accepts_collector_markers_in_paths(marker):
    from app.log_transport import is_pod_log_reader_diagnostic

    line = _MASKED_READER.replace("notification-7cdf67f9c", marker).replace("[REDACTED_KEY_MATERIAL]", marker)
    assert is_pod_log_reader_diagnostic(line)
    assert not is_pod_log_reader_diagnostic(line.replace(marker, "[UNKNOWN]"))
    assert not is_pod_log_reader_diagnostic(line.replace("lstat ", "open "))


@pytest.mark.parametrize("record,expected_error", [
    (_INCIDENT_1932, None),
    (_READINESS + "\n" + _COMPLETE_READER, None),
    pytest.param(_PARENT_READER, None, id="parent-directory-only"),
    pytest.param(_MASKED_READER, None, id="masked-reader"),
    pytest.param(_MASKED_READER + "\nValueError: dispatch failed", "ValueError: dispatch failed",
                 id="masked-reader-then-exception"),
    pytest.param(_PARENT_READER + "\nValueError: dispatch failed password=fixture-only",
                 "ValueError: dispatch failed password=[REDACTED]", id="parent-directory-then-exception"),
    (_READINESS + "\nValueError: dispatch failed", "ValueError: dispatch failed"),
    (_INCIDENT_1932 + "\nValueError: dispatch failed", "ValueError: dispatch failed"),
    ("ValueError: dispatch failed\n" + _COMPLETE_READER, "ValueError: dispatch failed"),
    ("ValueError: " + _COMPLETE_READER, "ValueError: " + _COMPLETE_READER),
    ('failed to try resolving symlinks in path "/app/queue": lstat /app/queue: no such file or directory',
     'failed to try resolving symlinks in path "/app/queue": lstat /app/queue: no such file or directory'),
])
def test_pod_reader_diagnostic_in_app_log(monkeypatch, record, expected_error):
    from app.log_detection import signature
    from test_log_detection import FakeKube, FakeLoki, pod, stamp, watchers

    assert len(_INCIDENT_1932) == 400
    emitted = []
    detector = watchers(FakeKube([pod()]), emitted.append).log_detectors
    FakeLoki(monkeypatch).app(-12, record)
    assert detector.poll_once("pod_logs", now=stamp()) == int(expected_error is not None)
    if expected_error:
        signal, = emitted
        assert (signal.source, signal.reason) == ("app_log", "ApplicationException")
        row = signal.detail["evidence"]["row"]
        assert row["signature"] == signature(expected_error)
        if "[REDACTED]" in expected_error:
            assert expected_error in row["line"]
            assert "fixture-only" not in repr(signal.detail)


@pytest.mark.parametrize('text,language,file,symbol', [(PY, 'python', '/app/PaymentService.py', 'pay'), (JAVA, 'java', 'PaymentService.java', 'io.liveprobe.payment.PaymentService.pay'), (NODE, 'node', '/app/PaymentService.js', 'pay')])
def test_user_stack_frames(text, language, file, symbol):
    from app.app_errors import parse_exceptions
    out = parse_exceptions(text)
    assert len(out) == 1
    frames = out[0]['frames']
    assert frames == [{'file': file, 'line': 42, 'symbol': symbol, 'language': language}]
    assert out[0]['exception'] and out[0]['message'] == 'broken payment'


def test_access_json_is_not_an_exception():
    from app.app_errors import parse_exceptions
    assert parse_exceptions('{"method":"GET","path":"/Error:","status":500}') == []


def test_repeated_errors_threshold_is_event_time_and_replay_safe():
    from app.app_errors import AppErrorWatcher
    sent = []
    watcher = AppErrorWatcher(AppConfig(), Settings(), sent.append)
    rows = [{'namespace': 'prd', 'app': 'payment', 'timestamp': 100 + i, 'sample': PY} for i in range(3)]
    assert watcher.process(rows[:2], now=103) == 0
    assert watcher.process(rows, now=103) == 1
    sig = sent[0]
    assert (sig.namespace, sig.name, sig.reason, sig.source, sig.kind) == ('prd', 'payment', 'ApplicationException', 'app_log', 'Deployment')
    assert sig.detail['frames'][0]['line'] == 42
    assert watcher.process(rows, now=104) == 0
    assert watcher.process([{**rows[0], 'timestamp': 105, 'namespace': 'other'}], now=105) == 0
    assert watcher.process([{**rows[0], 'timestamp': 300}], now=300) == 0


def test_e8_code_refs_is_bounded_and_marks_missing():
    from app.app_errors import code_evidence
    out = code_evidence([{'sample': PY + '\n' + 'x' * 8000}, {'sample': NODE}, {'sample': JAVA}])
    assert len(out['exceptions']) == 2
    assert all(len(e['sample'].encode()) <= 4096 for e in out['exceptions'])
    assert out['frames'][0]['file'] == '/app/PaymentService.py'
    assert code_evidence([])['reason']


def test_collection_publishes_e8_and_evidence_summary(monkeypatch):
    from app import evidence
    from app.evidence import collect, compact_summary
    from conftest import family1_kube
    monkeypatch.setattr(evidence, '_prom', lambda *a: [])
    monkeypatch.setattr(evidence, '_loki', lambda *a: [])
    monkeypatch.setattr('app.app_errors.fetch_exceptions', lambda *a: [{'sample': PY}])
    b = collect(family1_kube(), AppConfig(), Settings(), 'prd', 'payment')
    assert compact_summary(b)['E8_code_refs']['frames'][0]['line'] == 42
    assert any(i.source == 'code_refs' and i.payload['exceptions'] for i in b.items)


def test_split_loki_stack_and_multiline_blocks(monkeypatch):
    import json
    from app.app_errors import fetch_exceptions, AppErrorWatcher
    class Response:
        def raise_for_status(self): pass
        def json(self):
            values = [[str(int((100 + i) * 1e9)), line] for i, line in enumerate(PY.splitlines())]
            return {'data': {'result': [{'stream': {'namespace': 'prd', 'app': 'payment', 'pod': 'one'}, 'values': values}]}}
    seen = {}
    def get(*args, **kwargs):
        seen.update(kwargs['params'])
        return Response()
    monkeypatch.setattr('app.app_errors.httpx.get', get)
    out = fetch_exceptions(Settings(), ['dev', 'prd'], 99, 110)
    assert out[0]['frames'][0]['file'] == '/app/PaymentService.py'
    assert 'dev|prd' in seen['query'] and 'namespace=~' in seen['query']
    watcher = AppErrorWatcher(AppConfig(app_error_threshold=1), Settings(), lambda s: None)
    assert watcher.process(out, now=110) == 1


def test_long_stack_still_detected_with_bounded_sample(monkeypatch):
    from app.app_errors import fetch_exceptions, AppErrorWatcher, code_evidence
    raw = PY.replace('ValueError:', '  # ' + 'x' * 5000 + '\nValueError:')
    class Response:
        def raise_for_status(self): pass
        def json(self): return {'data': {'result': [{'stream': {'namespace': 'prd', 'app': 'payment'}, 'values': [[str(int(100e9)), raw]]}]}}
    monkeypatch.setattr('app.app_errors.httpx.get', lambda *a, **kw: Response())
    out = fetch_exceptions(Settings(), ['prd'], 99, 110)
    watcher = AppErrorWatcher(AppConfig(app_error_threshold=1), Settings(), lambda s: None)
    assert watcher.process(out, now=110) == 1
    assert code_evidence(out)['frames'][0]['line'] == 42


def test_loki_java_frames_use_each_registered_profiles_prefix(monkeypatch):
    from pathlib import Path
    from app.app_errors import fetch_exceptions

    root = Path(__file__).resolve().parents[2] / "deploy/samsung"
    monkeypatch.setenv("APPLICATION_CATALOG_FILE", str(root / "system-catalog.json"))
    monkeypatch.setenv("APPLICATION_PROFILES_FILE", str(root / "application-profiles.json"))
    sample = ("java.lang.IllegalStateException: unavailable\n"
              "    at com.acme.shopfront.stock.StockController.verify(StockController.java:42)\n"
              "    at io.liveprobe.target.inventory.InventoryApplication.main(InventoryApplication.java:17)\n"
              "    at framework.Worker.run(Worker.java:4)")
    streams = [("dev", "shop-stock"), ("prd", "inventory"), ("prd", "shop-stock")]

    class Response:
        def raise_for_status(self): pass

        def json(self):
            return {"data": {"result": [
                {"stream": {"namespace": ns, "app": app}, "values": [["100000000000", sample]]}
                for ns, app in streams
            ]}}

    monkeypatch.setattr("app.app_errors.httpx.get", lambda *args, **kwargs: Response())
    observed = fetch_exceptions(Settings(), ["dev", "prd"], 99, 110)
    assert [[frame["file"] for frame in row["frames"]] for row in observed] == [
        ["StockController.java"], ["InventoryApplication.java"], [],
    ]
