"""Attest source locations with observed frames, failing requests and named settings."""
import json
from pathlib import Path

import pytest

from app.application.source_entry_points import (
    MAX_CONFIG_DEFINITIONS,
    MAX_HTTP_HANDLERS,
    MAX_STACK_FRAMES,
    discover_entry_points,
)
from application_runner.profiles import Registry


ROOT = Path(__file__).resolve().parents[2]


def _profile(language, **overrides):
    return {
        'language': language,
        'runtime_root': '/app',
        'service': 'target',
        'test_root': {'java': 'src/test', 'node': 'test'}.get(language, 'tests'),
        'verification': {'method': 'GET', 'path': '/verify'},
        **overrides,
    }


def _collection(*texts, logs=(), extra_evidence=()):
    log_scope = {'service': 'target', 'environment': 'dev'}
    return {
        'target': log_scope,
        'evidence': [
            {**log_scope, 'text': text, 'source': 'pod_log', 'quality': 'observed'}
            for text in texts
        ] + list(extra_evidence),
        'logs': [{**log_scope, 'text': text} for text in logs],
    }


def _places(result, kind):
    return [(row['path'], row.get('line')) for row in result if row['kind'] == kind]


def test_python_stack_resolves_exact_runtime_alias_and_rejects_ambiguous_or_invalid_paths():
    files = {
        'src/controller.py': 'a = 1\nb = 2\n',
        'other/controller.py': 'a = 1\nb = 2\n',
        'sub/worker.py': 'def load():\n  pass\n',
        'tests/controller.py': 'a = 1\n',
    }
    log = '''Traceback (most recent call last):
  File "/app/src/controller.py", line 2, in main
  File "/app/bin/worker.py", line 1, in load
  File "controller.py", line 1, in main
  File "/another/src/controller.py", line 1, in main
  File "/app/other/controller.py", line 200, in main
  File "/app/tests/controller.py", line 1, in main
ValueError: failed'''
    profile = _profile('python', runtime_source_paths={'bin/worker.py': 'sub/worker.py'})
    result = discover_entry_points(_collection(log), profile, files)
    assert _places(result, 'stack_frame') == [('src/controller.py', 2), ('sub/worker.py', 1)]


def test_java_stack_uses_owner_package_with_ambiguous_basename_and_module_prefix():
    files = {
        'src/main/java/com/acme/second/Store.java': 'package com.acme.second;\nclass Store {}\n',
        'src/main/java/com/acme/first/Store.java': 'package com.acme.first;\nclass Store {}\n',
    }
    result = discover_entry_points(
        _collection('''java.lang.IllegalStateException: failed
  at target.module@1.0/com.acme.second.Store$Worker.run(Store.java:2) ~[target.jar:na]
  at com.acme.missing.Store.load(Store.java:1)
  at com.acme.first.Store.load(Store.java:20)
  at Store.load(Store.java:1)'''),
        _profile('java', java_package_prefixes=['com.acme.']),
        files,
    )
    assert _places(result, 'stack_frame') == [('src/main/java/com/acme/second/Store.java', 2)]


def test_node_stack_reads_target_log_without_unverified_absolute_suffix_matching():
    result = discover_entry_points(
        _collection(logs=('''Error: sample
    at run (file:///app/src/main.js:2:7)
    at /app/other.js:1:2
    at run (/unknown/src/main.js:1:7)
    at node:internal/process/task_queues:1:2''',)),
        _profile('node'),
        {'src/main.js': 'export default function run() {\n  return 5;\n}', 'other.js': 'throw new Error();'},
    )
    assert _places(result, 'stack_frame') == [('other.js', 1), ('src/main.js', 2)]


def test_domain_resolves_installed_files_and_registered_modes():
    registry = Registry(ROOT)
    profile = registry.get('business-api')
    source = ROOT / profile['source_root']
    path = 'src/samsung_domain/api.py'
    files = {name: (source / name).read_text() for name in (path, 'pyproject.toml')}
    member_post_line = next(line for line, value in enumerate(files[path].splitlines(), 1)
                            if value.strip() == "@public.post('/api/members', status_code=201)")
    logs = '''File "/usr/local/lib/python3.12/site-packages/samsung_domain/api.py", line 37, in create_apps
INFO: 192.0.2.3:4567 - "POST /api/members HTTP/1.1" 500 Internal Server Error'''
    for service, handlers in (('trade-member', [(path, member_post_line)]), ('business-api', [])):
        collection = _collection(logs)
        collection['target']['service'] = collection['evidence'][0]['service'] = service
        locations = discover_entry_points(collection, registry.get(service), files)
        assert _places(locations, 'stack_frame') == [(path, 37)]
        assert _places(locations, 'http_handler') == handlers


def test_spring_routes_compose_class_and_method_paths_and_reject_ambiguous_endpoints():
    name = 'src/main/java/com/acme/Items.java'
    body = '''package com.acme;
@RestController
@RequestMapping(path = "/api/items", produces = MediaType.APPLICATION_JSON_VALUE)
public class Items {
    // @GetMapping("/{id}/forgotten") Item fake() { return null; }
    @GetMapping("/{id}")
    Item read() { return null; }
    @PostMapping(
        path = "/{id}/apply")
    Item apply() { return null; }
    @GetMapping({"/{id}/history", "/history/{id}"})
    Item history() { return null; }
}'''
    requests = _collection('''{"event":"http_access","method":"POST","uri":"/api/items/5/apply?check=yes","status":502}
INFO: 192.0.2.3:4567 - "GET /api/items/5/history HTTP/1.1" 500 Internal Server Error
{"event":"http_access","method":"POST","uri":"/api/items/5","status":500}
{"event":"http_access","method":"GET","uri":"/api/items/5","status":200}
{"event":"http_access","method":"GET","uri":"/api/items/5/forgotten","status":500}''')
    result = discover_entry_points(requests, _profile('java'), {name: body})
    assert _places(result, 'http_handler') == [(name, 8), (name, 11)]
    duplicate = 'src/main/java/com/acme/Other.java'
    result = discover_entry_points(requests, _profile('java'), {
        name: body, duplicate: '''class Other {
    @PostMapping("/api/items/{id}/apply") Item apply() { return null; }
}''',
    })
    assert _places(result, 'http_handler') == [(name, 11)]


def test_spring_inventory_route_uses_observed_reservation_method():
    profile = Registry(ROOT).get('inventory')
    source = ROOT / profile['source_root']
    prefix = 'src/main/java/io/liveprobe/target/inventory/'
    paths = [prefix + controller + '.java' for controller in ('StockCampaignController', 'StockController')]
    files = {path: (source / path).read_text() for path in paths}
    collection = _collection('{"method":"POST","uri":"/api/stock/example/reserve","status":500}')
    collection['target']['service'] = collection['evidence'][0]['service'] = profile['service']
    result = discover_entry_points(collection, profile, files)
    reserve_line = next(line for line, value in enumerate(files[paths[0]].splitlines(), 1)
                        if value.strip().startswith('@PostMapping("/{item}/reserve")'))
    assert _places(result, 'http_handler') == [(paths[0], reserve_line)]


def test_python_routes_require_observed_method_and_path_and_resolve_native_dispatch():
    decorator_source = '''from fastapi import FastAPI, APIRouter
app = FastAPI()
router = APIRouter(prefix='/items')
@router.post('/{item_id}')
def add(item_id): return item_id
@app.get('/verify')
def verify(): return 'ok'
app.include_router(router, prefix='/api')
'''
    dispatch_source = '''class Payments:
    api_prefix = "/api/payments"
    def handle(self, method, path, query, data):
        if path == self.api_prefix:
            if method == 'GET':
                return self.read()
            if method == 'POST':
                return self.create(data)
'''
    result = discover_entry_points(
        _collection('''INFO: 192.0.2.3:4567 - "POST /api/items/8 HTTP/1.1" 500 Internal Server Error
2026-12-03T12:00:00.123Z {"event":"http_access","method":"POST","uri":"/api/payments","status":503}
{"event":"http_access","method":"GET","uri":"/verify","status":200}
{"event":"http_access","method":"GET","uri":"/api/items/8","status":503}'''),
        _profile('python'),
        {'app.py': decorator_source, 'payments.py': dispatch_source},
    )
    assert _places(result, 'http_handler') == [('app.py', 4), ('payments.py', 7)]


def test_node_native_route_and_explicit_environment_definition():
    body = '''const http = require('node:http');
const port = Number(process.env.SERVICE_PORT);
const server = http.createServer(async(req, res) => {
  // if(req.method==='GET'&&url.pathname==='/api/comment') return send(200);
  if(req.method==='GET'&&url.pathname==='/api/orders') return send(200);
  if(req.method==='POST'&&url.pathname==='/api/orders') return send(201);
});
'''
    result = discover_entry_points(
        _collection('''{"time":"2026-12-03T12:00Z","level":"ERROR","method":"POST","uri":"/api/orders","status":503}
{"level":"ERROR","message":"Missing environment variable SERVICE_PORT"}
{"method":"GET","uri":"/api/comment","status":503}'''),
        _profile('node'),
        {'server.js': body},
    )
    assert _places(result, 'http_handler') == [('server.js', 6)]
    assert _places(result, 'config_definition') == [('server.js', 2)]


def test_config_definitions_match_exact_named_keys_and_leave_conflicts_unresolved():
    files = {
        'src/main/resources/application.properties': (
            '# data.pool.size=2\n'
            'data.pool.size-extra=2\n'
            'data.pool.size=24\n'
            'data.endpoint=${UPSTREAM_ENDPOINT:https://example.invalid}\n'
            'cache.size=1\n'
        ),
        'config/custom.properties': 'cache.size=2\n',
        'src/main/java/Settings.java': (
            '// @Value("${unconfigured.key:0}")\n'
            'private Object other = "unconfigured.key";\n'
        ),
        'Dockerfile': 'FROM example\nENV OTHER=1 \\\n    SERVICE_PORT=42\n',
    }
    result = discover_entry_points(
        _collection('''java.lang.IllegalArgumentException: Could not resolve placeholder 'data.pool.size'
Missing environment variable UPSTREAM_ENDPOINT
Required environment variable SERVICE_PORT.
Failed to bind properties under 'cache.size'
Invalid configuration key unconfigured.key
INFO detected data.pool.size-extra'''),
        _profile('java'),
        files,
    )
    path = 'src/main/resources/application.properties'
    assert _places(result, 'config_definition') == [('Dockerfile', 3), (path, 3), (path, 4)]


@pytest.mark.parametrize(
    'language,builds,test_path',
    [
        ('java', ('pom.xml',), 'src/test/java/Check.java'),
        ('python', ('pyproject.toml', 'requirements.txt'), 'tests/test_app.py'),
        ('domain', ('pyproject.toml', 'requirements.lock'), 'tests/test_app.py'),
        ('node', ('package.json', 'package-lock.json'), 'test/index.js'),
    ],
)
def test_no_evidence_returns_only_registered_build_and_test_structure(language, builds, test_path):
    profile = _profile(language)
    result = discover_entry_points(
        _collection('INFO "GET /verify HTTP/1.1" 200 OK'),
        profile,
        {
            **dict.fromkeys(builds, 'build info'),
            'component/package.json': '{}',
            'component/pom.xml': '<build/>',
            'Dockerfile': 'FROM synthetic\n',
            test_path: 'test body',
        },
    )
    assert result == [
        *({'path': path, 'line': 1, 'kind': 'build_file'} for path in (*builds, 'Dockerfile')),
        {'path': profile['test_root'], 'kind': 'test_root'},
    ]


def test_only_attributed_application_evidence_and_complete_lines_can_supply_anchors():
    frame = 'File "/app/main.py", line 2, in app'
    common = {'service': 'target', 'environment': 'dev', 'quality': 'observed'}
    observations = _collection(
        logs=(frame,),
        extra_evidence=[
            {**common, 'source': 'pod_log', 'text': frame, 'quality': 'truncated'},
            {**common, 'source': 'pod_log', 'text': frame, 'service': 'dependency'},
            {**common, 'source': 'pod_log', 'text': frame, 'environment': 'prd'},
            {**common, 'source': 'k8s_event', 'text': frame},
            {**common, 'source': 'rollout', 'text': frame},
            {**common, 'source': 'pod_log', 'text': '{"service":"dependency","stack":' + json.dumps(frame) + '}'},
        ],
    )
    files = {'main.py': 'def app():\n  raise ValueError()\n'}
    profile = _profile('python')
    result = discover_entry_points(observations, profile, files, original_signal={'source': 'operator', 'text': frame})
    assert _places(result, 'stack_frame') == []
    result = discover_entry_points(observations, profile, files, original_signal={'source': 'pod_log', 'text': frame})
    assert _places(result, 'stack_frame') == [('main.py', 2)]


def test_anchor_counts_are_bounded_and_independent_of_evidence_and_source_order():
    body = ['from fastapi import FastAPI', 'app = FastAPI()']
    logs = []
    for index in range(20):
        body.extend([f'@app.get("/api/route-{index}")', f'def route_{index}(): return {index}'])
        logs.extend([
            f'File "/app/main.py", line {index + 1}, in main',
            f'GET /api/route-{index} 500',
            f'Invalid configuration key setting.{index}',
        ])
    files = {'main.py': '\n'.join(body), 'application.properties': '\n'.join(f'setting.{i}={i}' for i in range(20))}
    profile = _profile('python')
    result = discover_entry_points(_collection(*logs), profile, files)
    assert len(_places(result, 'stack_frame')) == MAX_STACK_FRAMES
    assert len(_places(result, 'http_handler')) == MAX_HTTP_HANDLERS
    assert len(_places(result, 'config_definition')) == MAX_CONFIG_DEFINITIONS
    assert discover_entry_points(_collection(*reversed(logs)), profile, dict(reversed(tuple(files.items())))) == result
