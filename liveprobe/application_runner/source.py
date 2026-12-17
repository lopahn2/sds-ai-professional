"""비밀 파일을 읽기 전에 차단하고 정확한 소스와 patch만 다룬다."""
from bisect import bisect_left, bisect_right
from itertools import accumulate
import re
if __package__.startswith('liveprobe.'):
    from ..app.application.safety import BUILD_RECIPES, SOURCE_SECRET, scrub_source_text
    from ..app.application.source_proof import SENSITIVE, safe_path, snapshot, source_files
else:
    from app.application.safety import BUILD_RECIPES, SOURCE_SECRET, scrub_source_text
    from app.application.source_proof import SENSITIVE, safe_path, snapshot, source_files


def map_stack(location, profile, source_snapshot):
    path = re.sub(r':\d+(?::\d+)?$', '', location)
    prefix = profile['runtime_root'] + '/'
    if path.startswith(prefix):
        path = path[len(prefix):]
    elif path.startswith('/'):
        raise ValueError('stack_root_mismatch')
    path = profile.get('runtime_source_paths', {}).get(path, path)
    if profile['language'] == 'java' and path.endswith('.java') and '/' not in path:
        candidates = [p for p in source_snapshot['files'] if p.startswith('src/main/java/') and p.endswith('/'+path)]
        if len(candidates) != 1:
            raise ValueError('ambiguous_java_source')
        path = candidates[0]
    if path not in source_snapshot['files']:
        raise ValueError('stack_source_unverified')
    return path


def _normalize_line_ending(line):
    return line.replace('\r\n', '\n').replace('\r', '\n')


def _matches_hunk(view, required, offset):
    return offset + len(required) <= len(view) and all(
        text == view[index] for index, text in enumerate(required, offset)
    )


def _sensitive_spans(content, include_redactions):
    spans = {match.span() for match in SENSITIVE.finditer(content)}
    if include_redactions:
        spans.update(match.span() for match in SOURCE_SECRET.finditer(content))
    return spans


def _check_sensitive_patch(original, output, origins, content, *, preserve_redactions):
    matches = _sensitive_spans(content, preserve_redactions)
    if not matches and not preserve_redactions:
        return
    original_matches = _sensitive_spans(''.join(original), preserve_redactions)
    if preserve_redactions and len(matches) != len(original_matches):
        raise ValueError('sensitive_patch_content')
    if not matches:
        return
    original_offsets = list(accumulate(map(len, original), initial=0))
    output_offsets = list(accumulate(map(len, output), initial=0))
    for start, end in matches:
        first = bisect_right(output_offsets, start) - 1
        last = bisect_left(output_offsets, end) - 1
        origin = origins[first]
        # A match must come from the same contiguous source text, even across line breaks.
        if origin is None or any(origins[index] != origin + index - first for index in range(first, last + 1)):
            raise ValueError('sensitive_patch_content')
        shift = original_offsets[origin] - output_offsets[first]
        if (start + shift, end + shift) not in original_matches:
            raise ValueError('sensitive_patch_content')


def parse_patch(diff, root, test_root, *, allow_scrubbed_context=False):
    if not isinstance(diff,str) or len(diff)>1000000:
        raise ValueError('patch_invalid')
    lines = diff.splitlines(keepends=True)
    changes = {}
    i = 0
    while i < len(lines):
        if not lines[i].startswith('--- '):
            raise ValueError('patch_header_required')
        old = lines[i][4:].strip()
        i += 1
        if i >= len(lines) or not lines[i].startswith('+++ '):
            raise ValueError('patch_header_required')
        new = lines[i][4:].strip()
        i += 1
        if not new.startswith('b/') or (old != '/dev/null' and old != 'a/'+new[2:]):
            raise ValueError('rename_delete_forbidden')
        name = new[2:]
        path = safe_path(root, name)
        if name in changes:
            raise ValueError('duplicate_patch_file')
        if old == '/dev/null' and path.exists():
            raise ValueError('new_file_exists')
        original_text = '' if old == '/dev/null' else path.read_bytes().decode('utf-8')
        original = original_text.splitlines(keepends=True)
        comparable_original = [_normalize_line_ending(line) for line in original]
        view = comparable_original
        if allow_scrubbed_context and old != '/dev/null':
            # Replay the same source redaction used by the Application.
            model_text = scrub_source_text(original_text)
            view = [_normalize_line_ending(line) for line in model_text.splitlines(keepends=True)]
            if len(view) != len(original):
                raise ValueError('patch_sanitized_line_count_changed')
        output = []
        origins = []
        cursor = 0
        hunks = 0
        while i < len(lines) and lines[i].startswith('@@ '):
            m = re.fullmatch(r'@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@[^\n]*\n?', lines[i])
            if not m:
                raise ValueError('invalid_hunk')
            start,count,newstart,newcount = int(m[1]),int(m[2] or 1),int(m[3]),int(m[4] or 1)
            offset = max(0,start-1)
            if offset < cursor or offset > len(original):
                raise ValueError('hunk_offset')
            i += 1
            hunk = []
            while i < len(lines) and not lines[i].startswith(('@@ ','--- ')):
                line = lines[i]
                if not line or line[0] not in ' +-':
                    raise ValueError('invalid_hunk_line')
                hunk.append((line[0], line[1:]))
                i += 1
            required = [_normalize_line_ending(text) for kind, text in hunk if kind != '+']
            if len(required) != count or sum(kind != '-' for kind, _ in hunk) != newcount:
                raise ValueError('hunk_count_mismatch')
            if not _matches_hunk(view, required, offset):
                # A displaced hunk needs a unique match in the view of the verified source.
                matches = [line for line in range(len(view) - count + 1)
                           if _matches_hunk(view, required, line)]
                if len(matches) != 1 or matches[0] < cursor:
                    raise ValueError('patch_context_mismatch')
                offset = matches[0]
            output.extend(original[cursor:offset])
            origins.extend(range(cursor, offset))
            cursor = offset
            for kind, text in hunk:
                if kind == '+':
                    output.append(text)
                    origins.append(None)
                else:
                    if kind == ' ':
                        output.append(original[cursor])
                        origins.append(cursor)
                    elif comparable_original[cursor] != view[cursor]:
                        raise ValueError('patch_touches_sanitized_line')
                    cursor += 1
            hunks += 1
        if not hunks:
            raise ValueError('missing_hunk')
        output.extend(original[cursor:])
        origins.extend(range(cursor, len(original)))
        text = ''.join(output)
        _check_sensitive_patch(original, output, origins, text, preserve_redactions=allow_scrubbed_context)
        changes[name] = text
    if not changes:
        raise ValueError('empty_patch')
    return changes


def apply_changes(root, changes, tests_only, test_root, on_write=None):
    for name,text in changes.items():
        is_test = name.startswith(test_root+'/')
        if tests_only != is_test:
            continue
        path = safe_path(root,name)
        path.parent.mkdir(parents=True,exist_ok=True)
        path.write_bytes(text.encode('utf-8'))
        if on_write:
            on_write(name)
