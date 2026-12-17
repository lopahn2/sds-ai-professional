"""Synthetic credentials and safe controls shared by offline log regressions."""

import json


LONG_LINE_BYTES = 36_128
_LONG_FIRST = "QmFzZTY0Rml4dHVyZU9uZTA5ODc2NTQzMjE="
_LONG_SECOND = "UmVncmVzc2lvbkZpeHR1cmVUd28xMjM0NTY3OA=="
_PUNCTUATION = "()[]{}<>,;:!?|'\\"
_LONG_CORE = f"({_LONG_FIRST})[{_LONG_SECOND}]"
_LONG_LINE = (_PUNCTUATION * ((LONG_LINE_BYTES - len(_LONG_CORE)) // len(_PUNCTUATION))
              + _PUNCTUATION[:(LONG_LINE_BYTES - len(_LONG_CORE)) % len(_PUNCTUATION)] + _LONG_CORE)
_COOKIE = "WARN Cookie: session=fixture-cookie-cobalt-42; secondary=fixture-cookie-amber-73"
_URL = "INFO path=https://fixture.example.invalid/trace/prefix{}/suffix"

# Each case is (label, complete physical record, independently forbidden fragments).
CASES = (
    ("password_double_quoted", 'WARN password="fixture double value 481" ok', ("fixture double value 481",)),
    ("password_single_quoted", "WARN password='fixture single value 592' ok", ("fixture single value 592",)),
    ("password_escaped_quote", r'WARN password="fixture-escaped\"quote-683" ok', ("fixture-escaped", "quote-683")),
    ("password_braced", "WARN password={fixture-braced-794} ok", ("fixture-braced-794",)),
    ("cookie_session", _COOKIE, ("fixture-cookie-cobalt-42",)),
    ("cookie_secondary", _COOKIE, ("fixture-cookie-amber-73",)),
    ("url_sk", _URL.format("sk-FAKEredactionFixture3456789"), ("sk-FAKEredactionFixture3456789",)),
    ("url_ghp", _URL.format("ghp_FAKEredactionFixture3456789"), ("ghp_FAKEredactionFixture3456789",)),
    ("url_akia", _URL.format("AKIA1234567890ABCDEF"), ("AKIA1234567890ABCDEF",)),
    ("url_jwt", _URL.format("eyJfixtureOne987.fixtureTwo654.fixtureThree321"),
     ("eyJfixtureOne987.fixtureTwo654.fixtureThree321",)),
    ("pem_plain_body", "INFO (UGxhaW5GaXh0dXJlQm9keTQ4NTc2OQ==)", ("UGxhaW5GaXh0dXJlQm9keTQ4NTc2OQ==",)),
    ("pem_json_body", json.dumps({"message": "WARN [SnNvbkZpeHR1cmVCb2R5OTg3NjU0]"}), ("SnNvbkZpeHR1cmVCb2R5OTg3NjU0",)),
    ("pem_long_line_body", _LONG_LINE, (_LONG_FIRST, _LONG_SECOND)),
    ("k3s_token", "INFO I1202 13:31:42.123456 12 server.go:58] token="
     + "K10" + "a5" * 32 + "::server:fixture-k3s-credential-864",
     ("K10" + "a5" * 32, "fixture-k3s-credential-864")),
)

CONTROLS = (
    "INFO path=/releases/CompoundRunnerReleaseCandidate/runner.py",
    json.dumps({"document_key": "public-guide", "path": "/docs/operator-guide/index.html"}),
    "INFO GET /api/v1/namespaces/default",
)

# Each labeled record is a physical log line; none contains credential material.
ORDINARY_LOGS = (
    ("deployed_file_not_found", "ERROR phase0a-log-341ad063 FileNotFoundError reading the scratch request"),
    ("deployed_fixture_exception", "ERROR phase0a-log-341ad063 FixtureProcessingException while reading the scratch request"),
    ("python_exception", "FileNotFoundError: [Errno 2] No such file or directory: '/srv/app/request.json'"),
    ("python_frame", '  File "/srv/app/worker.py", line 42, in handle_request'),
    ("java_exception", "java.lang.IllegalStateException: failed to initialize request handler"),
    ("java_frame", "    at com.example.worker.FixtureProcessor.process(FixtureProcessor.java:127)"),
    ("class_name", "FixtureProcessingException"),
    ("json_event", '{ "level" : "ERROR", "message" : "FileNotFoundError reading the scratch request", "attempt" : 2 }'),
    ("json_nested", '{"message": "request failed", "context": {"namespace": "dev", "pod": "worker-0"}}'),
    ("json_empty_array", r'{ "causes": [], "message": "diagnostic \"detail\": none" }'),
    ("kubernetes_event", 'MountVolume.SetUp failed for volume "data": persistentvolumeclaim "cache" not found'),
    ("kubernetes_pull", 'Failed to pull image "example.invalid/service:v2": connection refused'),
    ("docker", 'dockerd: level=warning msg="container failed health check" container=worker-0'),
    ("alloy", 'alloy: level=warn component=loki.write.default msg="retrying failed batch"'),
    ("english", "The worker could not read the request and will retry after the dependency recovers."),
    ("url", "INFO outbound request to https://example.invalid/api/v1/jobs/worker-0 failed"),
    ("path", "ERROR could not open /var/lib/liveprobe/requests/scratch-request.json for reading"),
    ("path_only", "ERROR /releases/CompoundRunnerReleaseCandidate/runner.py"),
    ("uuid", "INFO request 550e8400-e29b-41d4-a716-446655440000 was queued for processing"),
    ("hex_digest", "INFO image digest sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef was observed"),
    ("camel_case", "INFO RequestDispatcherService could not complete the operation"),
    ("lowercase_identifier", "WARN configuration for requestdispatcherhandler is missing"),
    ("logfmt_single_field", "INFO requestProcessingDurationMillis=7"),
)

DIGEST_CONTROLS = (
    ("raw_hex", "INFO checksum 0123456789abcdef" + "0123456789abcdef" * 3),
    ("uppercase_hex", "INFO checksum 0123456789ABCDEF" + "0123456789ABCDEF" * 3),
    ("sha256", "sha256:" + "fedcba9876543210" * 4),
    ("image_digest", "Pulling image registry.example.invalid/team/liveprobecore@sha256:" + "abc78901" * 8),
    ("uuid_in_json", '{"id":"550e8400-e29b-41d4-a716-446655440000","message":"queued"}'),
    ("kubernetes_name", "INFO pod requestdispatcher202612031111-7494c5886f-rx4cm restarted"),
)

KEY_MATERIAL_MASK = "[REDACTED_KEY_MATERIAL]"
DOCKER_CHUNK_BYTES = 16 * 1024
SPLIT_PEM_FRAGMENTS = (
    "A1b2C3d4E5f6G7h8I9j0K1l2",
    "abcdefghijklmnopqr+stu/v",
    "ZYXWVUTSRQPONMLKJIHGFED=",
)


def _docker_split_fixture():
    def pad(text, suffix=""):
        filler = " continuing to process the synthetic request"
        missing = DOCKER_CHUNK_BYTES - len(text) - len(suffix)
        repeats, remaining = divmod(missing, len(filler))
        return text + filler * repeats + filler[:remaining] + suffix

    first, second, third = SPLIT_PEM_FRAGMENTS
    logical_line = (pad("segment 1 observed", " (" + first)
                    + pad(second + ") segment 2 continues", " ")
                    + f"segment 3 observed ({third}) and continues").encode("ascii")
    return tuple(logical_line[i:i + DOCKER_CHUNK_BYTES].decode("ascii")
                 for i in range(0, len(logical_line), DOCKER_CHUNK_BYTES))


SPLIT_PEM_RECORDS = _docker_split_fixture()
SPLIT_PEM_MASKED_RECORDS = tuple(record.replace(fragment, KEY_MATERIAL_MASK)
                                 for record, fragment in zip(SPLIT_PEM_RECORDS, SPLIT_PEM_FRAGMENTS, strict=True))

_RUN, _SYMBOL, _PADDING = SPLIT_PEM_FRAGMENTS
_MASK = KEY_MATERIAL_MASK
_UNCHANGED = (
    _RUN[:23] + "#é A23",
    _SYMBOL[:23],
    "Aa123456789012345678901",
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "abcdefghijklmnopqrstuvwxyz",
    "12345678901234567890123456",
    "abcdefghijkl=mnopqrstuvw",
    'ERROR could not mount pod: podName="worker-0" podNamespace="stage"',
    "MountDevice failed to create newCsiDriverClient: driver ebs.csi.aws.com not found",
)
MATERIAL_CASES = (
    *[(record, record) for record in _UNCHANGED],
    (_RUN + "#é!#", _MASK + "#é!#"),
    (_RUN + ".Z", _MASK + ".Z"),
    (_SYMBOL, _MASK),
    (_SYMBOL.replace("/", "w"), _MASK),
    ("/abcdefghijklmnopqrst/abcd/efgh", _MASK),
    (_PADDING, _MASK),
    (_RUN[:12] + "=" + _RUN[12:], _MASK),
    (f"[{_RUN}][FixtureProcessingException]", f"[{_MASK}][FixtureProcessingException]"),
    (f"[{_RUN}][{_SYMBOL}] [{_PADDING}]", f"[{_MASK}][{_MASK}] [{_MASK}]"),
    (fr'INFO |\"[({_RUN})]\",|', fr'INFO |\"[({_MASK})]\",|'),
    (f"ERROR trace detail with code {_RUN} remains available", f"ERROR trace detail with code {_MASK} remains available"),
    (json.dumps([f"'{_RUN}',"]), json.dumps([f"'{_MASK}',"])),
    (json.dumps({"context": _RUN}), json.dumps({"context": _MASK})),
    (f'{{"{_RUN}":"request complete"}}', json.dumps({_MASK: "request complete"})),
    (r'{"context":"abcdefghijklmnopqr\u002bstu\/v"}', json.dumps({"context": _MASK})),
)

assert len(_LONG_LINE.encode("ascii")) == LONG_LINE_BYTES
