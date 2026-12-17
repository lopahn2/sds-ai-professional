"""Locate source entry points attested by a target's runtime observations."""
import ast
from collections import defaultdict
import json
import re
import shlex
import tomllib

from .safety import BUILD_RECIPES, safe_source_path

MAX_STACK_FRAMES = 8
MAX_HTTP_HANDLERS = 4
MAX_CONFIG_DEFINITIONS = 4
_BUILD_FILES = {
    'java': ('pom.xml',),
    'node': ('package.json', 'package-lock.json'),
    'python': ('pyproject.toml', 'requirements.txt', 'requirements.lock'),
    'domain': ('pyproject.toml', 'requirements.txt', 'requirements.lock'),
}
_METHODS = frozenset(('GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS', 'TRACE'))
_STAMP = re.compile(r'^\[?\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d[^\s]*\]?\s+')
_PY_FRAME = re.compile(r'File "(?P<path>[^"\n]+\.py)", line (?P<line>[1-9]\d{0,8})(?:, in [\w.<>]+)?')
_JAVA_FRAME = re.compile(
    r'at (?:[\w.$@+/\-]*/)?(?P<owner>[\w.$]+)\.[\w$<>]+'
    r'\((?P<file>[\w$]+\.java):(?P<line>[1-9]\d{0,8})\)(?:\s+~?\[[^\]]*\])?'
)
_NODE_FRAME = re.compile(
    r'at (?P<wrapped>.*?\()?(?P<path>(?:file://)?[^\s():]+\.js):(?P<line>[1-9]\d{0,8}):\d{1,9}(?(wrapped)\))'
)
_INSTALLED_PYTHON = re.compile(r'/usr/local/lib/python3\.\d+/site-packages/([\w/]+\.py)')
_HTTP_FAILURE = re.compile(
    r'(?:^|\s)(?:"(?P<method>[A-Z]+) (?P<path>/[^\s"]*) HTTP/\d(?:\.\d)?"'
    r'|(?P<plain_method>[A-Z]+) (?P<plain_path>/[^\s"]*))\s+(?P<status>[45]\d\d)(?:\s|$)'
)
_CONFIG_KEY = r'[A-Za-z_](?:[\w.-]{0,126}[\w-])?'
_CONFIG_ERRORS = (
    re.compile(rf"""\b(?:could not resolve placeholder|failed to bind properties under|KeyError:)\s+['"]({_CONFIG_KEY})['"]""", re.I),
    re.compile(rf"""\b(?:missing|required|invalid|unknown|undefined)\s+(?:environment variable|env var|config(?:uration)? (?:key|property|setting)|property)\s*[:=]?\s*['`"]?({_CONFIG_KEY})\b""", re.I),
    re.compile(rf"""\b(?:environment variable|env var|config(?:uration)? (?:key|property|setting)|property)\s*[:=]?\s*['`"]?({_CONFIG_KEY})['`"]?\s+(?:is\s+)?(?:missing|required|invalid|undefined|not set|not configured)\b""", re.I),
    re.compile(rf'^Property:\s+({_CONFIG_KEY})\s*$'),
)


def _observations(collection, profile, original_signal):
    target = collection.get('target') or {}
    service = profile.get('service') or target.get('service')
    environment = target.get('environment')
    def target_log(row):
        return row.get('service') == service and (environment is None or row.get('environment') == environment)

    rows = [row for row in collection.get('evidence', ()) if target_log(row)
            and row.get('source') == 'pod_log' and row.get('quality') in ('observed', 'truncated')]
    covered = {(row.get('observed_at'), row.get('text')) for row in rows}
    rows.extend(row for row in collection.get('logs', ()) if target_log(row)
                and (row.get('observed_at'), row.get('text')) not in covered)
    if original_signal and original_signal.get('source') == 'pod_log':
        rows.append(original_signal)
    for row in rows:
        body = row.get('text')
        if not isinstance(body, str) or not body:
            continue
        lines = body.splitlines()
        if row.get('quality') == 'truncated' and not body.endswith(('\n', '\r')):
            lines.pop()
        for raw in lines:
            line = _STAMP.sub('', raw.lstrip()).strip()
            if line.startswith('{'):
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if (isinstance(event, dict) and event.get('service', service) == service
                        and (environment is None or event.get('environment', environment) == environment)):
                    yield event
            else:
                yield line


def _absolute_runtime_path(path, profile, files):
    prefix = (profile.get('runtime_root') or '').rstrip('/') + '/'
    if prefix != '/' and path.startswith(prefix):
        return path[len(prefix):]
    if profile['language'] != 'domain' or not (frame := _INSTALLED_PYTHON.fullmatch(path)):
        return None
    try:
        roots = tomllib.loads(files.get('pyproject.toml', '')).get('tool', {}).get(
            'setuptools', {}).get('packages', {}).get('find', {}).get('where', ())
    except (ValueError, AttributeError):
        return None
    if not isinstance(roots, list):
        return None
    candidates = {f'{root}/{frame[1]}' for root in roots if isinstance(root, str)}
    present = candidates & files.keys()
    return next(iter(present)) if len(present) == 1 else None


def _frame_location(line, profile, files):
    language = profile['language']
    if language == 'java':
        frame = _JAVA_FRAME.fullmatch(line)
        if frame is None:
            return None
        owner = frame['owner']
        prefixes = profile.get('java_package_prefixes')
        if prefixes and not owner.startswith(tuple(prefixes)):
            return None
        package = owner.rpartition('.')[0].replace('.', '/')
        path = '/'.join(filter(None, ('src/main/java', package, frame['file'])))
        return path, int(frame['line'])

    parser = _NODE_FRAME if language == 'node' else _PY_FRAME
    frame = parser.fullmatch(line)
    if frame is None:
        return None
    path = frame['path'].removeprefix('file://').removeprefix('./')
    if path.startswith('/'):
        path = _absolute_runtime_path(path, profile, files)
    path = profile.get('runtime_source_paths', {}).get(path, path)
    return path, int(frame['line'])


def _failed_request(observation):
    if isinstance(observation, dict):
        status = observation.get('status', observation.get('status_code'))
        method = observation.get('method')
        path = observation.get('uri', observation.get('path'))
    elif match := _HTTP_FAILURE.search(observation):
        status = int(match['status'])
        method = match['method'] or match['plain_method']
        path = match['path'] or match['plain_path']
    else:
        return None
    if type(status) is int and 400 <= status <= 599 and isinstance(method, str) and method in _METHODS:
        if isinstance(path, str) and re.fullmatch(r'/[^\s?#]*(?:\?[^\s#]*)?', path):
            return method, path.partition('?')[0]
    return None


def _matches_route(route, path):
    if not route.startswith('/') or not path.startswith('/'):
        return False
    expected, actual = route.split('/'), path.split('/')
    return len(expected) == len(actual) and all(
        left == right or (right and re.fullmatch(r'\{\w+\}|<\w+>', left))
        for left, right in zip(expected, actual)
    )


def _literal(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _call_name(node):
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else None


def _keyword(call, name):
    return next((arg.value for arg in call.keywords if arg.arg == name), None)


def _python_route_prefixes(tree):
    prefixes, routers = {}, {}
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and isinstance(node.value, ast.Call)):
            target = node.targets[0].id
            factory = _call_name(node.value.func)
            if factory in ('FastAPI', 'Flask'):
                prefixes[target] = ''
            elif factory == 'APIRouter':
                prefix = _keyword(node.value, 'prefix')
                routers[target] = '' if prefix is None else _literal(prefix)
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == 'include_router' and isinstance(node.func.value, ast.Name)
                and node.func.value.id in prefixes and node.args and isinstance(node.args[0], ast.Name)):
            name = node.args[0].id
            extra_node = _keyword(node, 'prefix')
            extra = '' if extra_node is None else _literal(extra_node)
            if name in routers and extra is not None and routers[name] is not None:
                yield name, extra + routers[name]
    yield from prefixes.items()


def _python_mode_includes(node, parents, mode):
    """Evaluate the registered domain's static settings.mode branches."""
    while node in parents:
        parent = parents[node]
        if isinstance(parent, ast.If):
            match parent.test:
                case ast.Compare(left=ast.Attribute(value=ast.Name(id='settings'), attr='mode'),
                                 ops=[operator], comparators=[ast.Constant(value=str(required))]):
                    allowed = mode == required if isinstance(operator, ast.Eq) else mode != required
                    if isinstance(operator, (ast.Eq, ast.NotEq)) and allowed != (node in parent.body):
                        return False
        node = parent
    return True


def _python_decorated_routes(tree, mode):
    prefixes = defaultdict(set)
    for name, prefix in _python_route_prefixes(tree):
        prefixes[name].add(prefix)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)} if mode else {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not _python_mode_includes(node, parents, mode):
            continue
        for call in node.decorator_list:
            if (not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute)
                    or not isinstance(call.func.value, ast.Name)):
                continue
            name, decorator = call.func.value.id, call.func.attr
            path = _literal(call.args[0] if call.args else _keyword(call, 'path'))
            if not path or name not in prefixes:
                continue
            method = decorator.upper()
            declared = _keyword(call, 'methods')
            if method in _METHODS:
                methods = (method,)
            elif decorator in ('route', 'api_route') and isinstance(declared, (ast.List, ast.Tuple)):
                methods = tuple(_literal(item) for item in declared.elts)
            elif decorator in ('route', 'api_route') and declared is None:
                methods = ('GET',)
            else:
                continue
            for prefix in prefixes[name]:
                for method in methods:
                    if method in _METHODS:
                        yield method, prefix + path, call.lineno


def _python_dispatch_value(node, api_prefix):
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        if node.value.id == 'self' and node.attr == 'api_prefix':
            return api_prefix
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _python_dispatch_value(node.left, api_prefix)
        right = _python_dispatch_value(node.right, api_prefix)
        if left is not None and right is not None:
            return left + right
    return _literal(node)


def _python_dispatch_routes(body, api_prefix, constraints=None):
    constraints = constraints or {}
    for node in body:
        if not isinstance(node, ast.If):
            continue
        condition = node.test
        tests = condition.values if isinstance(condition, ast.BoolOp) and isinstance(condition.op, ast.And) else [condition]
        found = dict(constraints)
        for test in tests:
            if (not isinstance(test, ast.Compare) or len(test.ops) != 1
                    or not isinstance(test.left, ast.Name) or test.left.id not in ('method', 'path')):
                break
            right, operator = test.comparators[0], test.ops[0]
            if isinstance(operator, ast.Eq):
                choices = (_python_dispatch_value(right, api_prefix),)
            elif isinstance(operator, ast.In) and isinstance(right, (ast.List, ast.Tuple)):
                choices = tuple(_python_dispatch_value(x, api_prefix) for x in right.elts)
            else:
                break
            if not choices or None in choices:
                break
            key = test.left.id
            found[key] = set(choices) & set(found.get(key, choices))
        else:
            if {'method', 'path'} <= found.keys():
                for method in found['method'] & _METHODS:
                    for route in found['path']:
                        yield method, route, node.lineno
            else:
                yield from _python_dispatch_routes(node.body, api_prefix, found)


def _python_routes(tree, mode):
    yield from _python_decorated_routes(tree, mode)
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        api_prefix = next((_literal(stmt.value) for stmt in node.body if isinstance(stmt, ast.Assign)
                           and any(isinstance(target, ast.Name) and target.id == 'api_prefix'
                                   for target in stmt.targets)), None)
        dispatch = 'route' if any(_call_name(base) == 'BaseHTTPRequestHandler' for base in node.bases) else 'handle'
        if dispatch == 'route' or api_prefix:
            for method in node.body:
                if isinstance(method, ast.FunctionDef) and method.name == dispatch:
                    yield from _python_dispatch_routes(method.body, api_prefix)


_COMMENT_OR_STRING = re.compile(
    r'''//[^\r\n]*|/\*[\s\S]*?\*/|"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|`(?:\\[\s\S]|[^`\\])*`'''
)
_JAVA_MAPPING = re.compile(
    r'@(?P<mapping>Get|Post|Put|Patch|Delete|Request)Mapping\b'
    r'(?:\s*\((?P<args>(?:[^()"]|"(?:\\.|[^"\\])*")*)\))?'
)
_JAVA_CLASS = re.compile(r'(?<![\w.])(?:class|record|interface)\s+[\w$]+[^;{}]*\{')
_JAVA_ANNOTATIONS = r'(?:@[\w.]+(?:\s*\([^()]*\))?\s*)*'
_JAVA_DECLARATION = re.compile(
    _JAVA_ANNOTATIONS + r'(?:[\w.$<>?,\[\]]+\s+)+[\w$]+\s*\('
)
_JAVA_PATHS = re.compile(
    r'(?:\b(?:path|value)\s*=\s*|^\s*)(?P<paths>"[^"\\\n]*"|\{\s*"[^"\\\n]*"(?:\s*,\s*"[^"\\\n]*")*\s*\})'
)


def _mask(match):
    return re.sub(r'[^\r\n]', ' ', match[0])


def _code_views(body):
    code = _COMMENT_OR_STRING.sub(lambda match: _mask(match) if match[0].startswith('/') else match[0], body)
    return code, _COMMENT_OR_STRING.sub(_mask, code)


def _java_mapping_paths(args):
    if not args.strip() or re.match(r'^\s*(?:method|consumes|produces|headers|params|name)\s*=', args):
        if not re.search(r'\b(?:value|path)\s*=', args):
            return ('',)
    match = _JAVA_PATHS.search(args)
    return tuple(re.findall(r'"([^"]*)"', match['paths'])) if match else ()


def _java_mapping_methods(mapping, args):
    if mapping != 'Request':
        return (mapping.upper(),)
    return tuple(re.findall(r'\bRequestMethod\.([A-Z]+)', args)) if re.search(r'\bmethod\s*=', args) else _METHODS


def _java_route_path(prefix, route):
    if prefix and route:
        path = prefix.rstrip('/') + '/' + route.lstrip('/')
    else:
        path = prefix or route
    return '/' + path.lstrip('/')


def _java_routes(body):
    code, mask = _code_views(body)
    class_prefixes = {}
    methods = []
    classes = {match.start(): match for match in _JAVA_CLASS.finditer(mask)}
    for anchor in re.finditer(r'@(?:Get|Post|Put|Patch|Delete|Request)Mapping\b', mask):
        mapping = _JAVA_MAPPING.match(code, anchor.start())
        args = mapping['args'] or ''
        remainder = mask[mapping.end():]
        class_start = mapping.end() + re.match(
            r'\s*' + _JAVA_ANNOTATIONS + r'(?:(?:public|private|protected|static|final|abstract|sealed)\s+)*',
            remainder,
        ).end()
        verbs = _java_mapping_methods(mapping['mapping'], args)
        routes = _java_mapping_paths(args)
        if class_start in classes:
            class_prefixes[class_start] = routes, set(verbs)
            continue
        if _JAVA_DECLARATION.match(remainder.lstrip()):
            methods.append((anchor.start(), verbs, routes))

    # Braces inside comments, strings and annotation arguments cannot close a class.
    class_at_brace = {match.end() - 1: start for start, match in classes.items()}
    scopes, stack = [], []
    depth = 0
    for token in re.finditer(r'[{}()]', mask):
        if token[0] == '(':
            depth += 1
        elif token[0] == ')':
            depth -= 1
        elif depth == 0 and token[0] == '{':
            stack.append((token.start(), class_at_brace.get(token.start())))
        elif depth == 0 and stack:
            start, class_start = stack.pop()
            if class_start is not None:
                prefixes, verbs = class_prefixes.get(class_start, (('',), _METHODS))
                scopes.append((start, token.start(), prefixes, verbs))
    for position, verbs, routes in methods:
        scope = next((scope for scope in scopes if scope[0] < position < scope[1]), None)
        if scope:
            for prefix in scope[2]:
                for route in routes:
                    for verb in scope[3].intersection(verbs):
                        yield verb, _java_route_path(prefix, route), body.count('\n', 0, position) + 1


_NODE_HANDLER = re.compile(
    r'''(?m)^\s*if\s*\(\s*(?P<first>(?:req\.method|method|url\.pathname|path))\s*===\s*['"](?P<a>[^'"\n]+)['"]'''
    r'''\s*&&\s*(?P<second>(?:req\.method|method|url\.pathname|path))\s*===\s*['"](?P<b>[^'"\n]+)['"]\s*\)'''
)


def _node_routes(body):
    code, mask = _code_views(body)
    if not re.search(r'\b(?:http\.createServer|handle\s*\(\s*method\s*,\s*url)\b', mask):
        return
    for match in _NODE_HANDLER.finditer(code):
        start = code.find('if', match.start(), match.end())
        if not mask.startswith('if', start):
            continue
        tests = dict(((match['first'], match['a']), (match['second'], match['b'])))
        method = tests.get('req.method', tests.get('method'))
        route = tests.get('url.pathname', tests.get('path'))
        if method in _METHODS and route:
            yield method, route, body.count('\n', 0, start) + 1


def _source_definitions(path, body, tree):
    if path.endswith('.properties'):
        for line, text in enumerate(body.splitlines(), 1):
            if match := re.match(rf'^\s*({_CONFIG_KEY})\s*[:=]', text):
                yield match[1], line, 0
                for env in re.finditer(r'\$\{([A-Z_][A-Z_0-9]*)(?=[:}])', text[match.end():]):
                    yield env[1], line, 0
    if path in BUILD_RECIPES:
        continued = False
        for line, text in enumerate(body.splitlines(), 1):
            command = re.match(r'^\s*ENV\s+', text, re.I)
            if command or continued:
                continued = text.rstrip().endswith('\\')
                try:
                    tokens = shlex.split((text[command.end():] if command else text).rstrip().removesuffix('\\'))
                except ValueError:
                    continue
                if command and tokens and '=' not in tokens[0]:
                    yield tokens[0], line, 0
                else:
                    for token in tokens:
                        if '=' in token:
                            yield token.partition('=')[0], line, 0
    if tree is not None:
        for node in ast.walk(tree):
            match node:
                case ast.Call(func=ast.Attribute(value=ast.Name(id='os'), attr='getenv'), args=[key, *_]):
                    pass
                case ast.Call(func=ast.Attribute(value=ast.Attribute(value=ast.Name(id='os'), attr='environ'),
                                                 attr='get'), args=[key, *_]):
                    pass
                case ast.Subscript(value=ast.Attribute(value=ast.Name(id='os'), attr='environ'), slice=key):
                    pass
                case _:
                    continue
            if value := _literal(key):
                yield value, node.lineno, 1
    elif path.endswith(('.java', '.js')):
        code, mask = _code_views(body)
        for match in re.finditer(
            r"""@Value\s*\(\s*"\$\{([\w.-]+)(?=[:}])|\bSystem\.getenv\(\s*"([\w.-]+)"|\bprocess\.env\.([\w]+)""",
            code,
        ):
            if mask[match.start()].strip():
                yield next(group for group in match.groups() if group), body.count('\n', 0, match.start()) + 1, 1


def discover_entry_points(collection, profile, files, *, original_signal=None):
    """Return bounded locations in the pinned source and structural build/test entries."""
    test_root = profile.get('test_root')
    source = {path: body for path, body in files.items() if safe_source_path(path)
              and (not test_root or not path.startswith(test_root + '/'))}
    frames, keys = set(), set()
    requests = defaultdict(set)
    for observation in _observations(collection, profile, original_signal):
        if request := _failed_request(observation):
            method, path = request
            requests[method].add(path)
        values = [observation] if isinstance(observation, str) else (
            observation.get(field) for field in ('message', 'error', 'exception', 'stack', 'stacktrace')
        )
        for text in values:
            if isinstance(text, str):
                for line in text.splitlines():
                    if frame := _frame_location(line.strip(), profile, source):
                        frames.add(frame)
                    for pattern in _CONFIG_ERRORS:
                        keys.update(match[1] for match in pattern.finditer(line))
    handlers, definitions = defaultdict(set), defaultdict(lambda: defaultdict(set))
    language = profile['language']
    if requests or keys:
        for path, body in source.items():
            tree = None
            if language in ('python', 'domain') and path.endswith('.py'):
                try:
                    tree = ast.parse(body)
                except (SyntaxError, RecursionError, ValueError):
                    continue
            if requests:
                if tree is not None:
                    routes = _python_routes(tree, profile.get('mode'))
                elif language == 'java' and path.endswith('.java'):
                    routes = _java_routes(body)
                elif language == 'node' and path.endswith('.js'):
                    routes = _node_routes(body)
                else:
                    routes = ()
                for method, route, line in routes:
                    for observed in requests.get(method, ()):
                        if _matches_route(route, observed):
                            handlers[method, observed].add((path, line))
            if keys:
                for key, line, priority in _source_definitions(path, body, tree):
                    if key in keys:
                        definitions[key][priority].add((path, line))
    frames = {(path, line) for path, line in frames if path in source and line <= len(source[path].splitlines())}
    routes = {next(iter(matches)) for matches in handlers.values() if len(matches) == 1}
    config = {next(iter(ranked[min(ranked)])) for ranked in definitions.values() if len(ranked[min(ranked)]) == 1}
    anchors = [
        {'path': path, 'line': line, 'kind': kind}
        for kind, matches, limit in (
            ('stack_frame', frames, MAX_STACK_FRAMES),
            ('http_handler', routes, MAX_HTTP_HANDLERS),
            ('config_definition', config, MAX_CONFIG_DEFINITIONS),
        )
        for path, line in sorted(matches)[:limit]
    ]
    anchors.extend({'path': path, 'line': 1, 'kind': 'build_file'}
                   for path in (*_BUILD_FILES[language], *sorted(BUILD_RECIPES)) if source.get(path))
    if test_root:
        anchors.append({'path': test_root, 'kind': 'test_root'})
    return anchors
