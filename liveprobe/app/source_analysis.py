"""Source and configuration evidence: the code and settings behind the running workload, its callers and dependencies.

Source is read from the Application build receipt for the observed workload image. Reads are bounded and redact
secret-looking keys and values.

What it looks for is generic:
- JDBC connections acquired by hand (not try-with-resources) and not closed in a `finally`, with the exception
  paths that skip the close, plus the call sites of the leaking class (guards, swallowed exceptions);
- the effective configuration: properties files and non-secret env of the Deployment;
- retry settings without backoff;
- access-control lines in the scripts and configuration a dependency's Pods mount (who may connect, as which role).
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import PurePosixPath

from .application.catalog import container_name
from .application.source_proof import pinned_source, running_source_image

SECRET = re.compile(r"(?i)(pass(word)?|pwd|secret|token|credential|api[_-]?key|private)")
MAX_FILES = 400
MAX_EXCERPT = 25
ENV_VALUE_LIMIT = 200
ACCESS = re.compile(r"(?i)(pg_hba|hba\.conf|\bhost\s+\w+\s+\w+|grant |revoke |allow|deny|only the \w+ role|role may connect|listen_addresses)")


def receipt_store():
    directory = os.environ.get("APPLICATION_PROVENANCE_DIR")
    owner = os.environ.get("APPLICATION_PROVENANCE_OWNER_UID")
    return directory, int(owner) if owner is not None else None


def _redact_line(line: str) -> str:
    key = line.split("=", 1)[0] if "=" in line else line
    return f"{key}=<redacted>" if SECRET.search(key) else line


def _java_files(files: dict[str, str]) -> list[str]:
    return sorted(path for path in files if path.startswith("src/main/java/") and path.endswith(".java"))[:MAX_FILES]


def pom_version(files: dict[str, str]) -> str | None:
    text = files.get("pom.xml", "")
    text = re.sub(r"<parent>.*?</parent>", "", text, flags=re.S)
    m = re.search(r"<version>([^<]+)</version>", text)
    return m.group(1).strip() if m else None


# ------------------------------------------------------------------ Java parsing (lightweight, brace matched)
METHOD = re.compile(r"^[ \t]*(?:(?:public|protected|private|static|final|synchronized)\s+)*[\w<>\[\], ?]+\s+(\w+)\s*"
                    r"\([^;{)]*\)\s*(?:throws\s+[\w., ]+)?\s*\{", re.M)


def _block(text: str, open_at: int) -> int:
    depth = 0
    for i in range(open_at, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return i
    return len(text) - 1


def methods(text: str) -> list[dict]:
    out = []
    for m in METHOD.finditer(text):
        if m.group(1) in ("if", "for", "while", "switch", "catch", "synchronized", "try"):
            continue
        brace = text.index("{", m.start(), m.end())
        end = _block(text, brace)
        out.append({"name": m.group(1), "start": m.start(), "end": end, "body": text[brace:end + 1]})
    return out


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def connection_leaks(files: dict[str, str]) -> list[dict]:
    """Connections obtained by hand whose close is not guaranteed on every exit."""
    out = []
    for path in _java_files(files):
        text = files[path]
        for meth in methods(text):
            body = meth["body"]
            for acq in re.finditer(r"(?:Connection\s+)?(\w+)\s*=\s*[\w.]+\.getConnection\(\s*\)", body):
                head = body[max(0, acq.start() - 20):acq.start()]
                if re.search(r"try\s*\(\s*(?:\w+\s+)?$", head) or re.search(r"try\s*\([^)]*$", body[:acq.start()][-160:]):
                    continue  # try-with-resources closes it
                var = acq.group(1)
                rest = body[acq.end():]
                if re.search(r"finally\s*\{[^}]*\b" + re.escape(var) + r"\.close\(\)", rest, re.S):
                    continue
                closes = [_line_of(text, meth["start"]) + body[:acq.end()].count("\n") + rest[:c.start()].count("\n")
                          for c in re.finditer(r"\b" + re.escape(var) + r"\.close\(\)", rest)]
                caught = sorted({t.strip() for m in re.finditer(r"catch\s*\(([\w.| ]+)\s+\w+\)", rest)
                                 for t in m.group(1).split("|")})
                thrown = sorted({m.group(1) for m in re.finditer(r"throw\s+new\s+(\w+)", rest)} - set(caught))
                start_line = _line_of(text, meth["start"])
                lines = text[meth["start"]:meth["end"] + 1].splitlines()
                out.append({
                    "file": path, "method": meth["name"], "line": start_line,
                    "acquired": var, "closed_at_lines": closes, "caught": caught,
                    "exits_without_close": [f"throw new {t}" for t in thrown] or
                                           ["any exception not caught by " + (", ".join(caught) or "a catch")],
                    "excerpt": [f"{start_line + i}: {l}" for i, l in enumerate(lines[:MAX_EXCERPT])],
                })
    return out


def call_sites(files: dict[str, str], leak: dict) -> list[dict]:
    """Where the leaking class is used: guards and handlers around the call (≤ 2 sites)."""
    leak_file = leak["file"]
    text = files[leak_file]
    cls = PurePosixPath(leak_file).stem
    public = [m["name"] for m in methods(text) if m["name"] != leak["method"]]
    callers_in_class = [m["name"] for m in methods(text) if re.search(r"\b" + leak["method"] + r"\(", m["body"])
                        and m["name"] != leak["method"]]
    names = set(callers_in_class or public)
    out = []
    for path in _java_files(files):
        if path == leak_file:
            continue
        src = files[path]
        if cls not in src:
            continue
        lines = src.splitlines()
        for i, line in enumerate(lines):
            if any(re.search(r"\.\s*" + n + r"\s*\(", line) for n in names):
                lo, hi = max(0, i - 4), min(len(lines), i + 5)
                out.append({"file": path, "line": i + 1,
                            "excerpt": [f"{j + 1}: {lines[j]}" for j in range(lo, hi)]})
                break
        if len(out) >= 2:
            break
    return out


def active_profiles(env: dict[str, str]) -> list[str]:
    text = " ".join([env.get("args", ""), env.get("SPRING_PROFILES_ACTIVE", "")])
    m = re.search(r"spring\.profiles\.active=([\w,-]+)", text)
    found = (m.group(1) if m else env.get("SPRING_PROFILES_ACTIVE", "")).split(",")
    return [f for f in (x.strip() for x in found) if f]


def _property_rows(files: dict[str, str], profiles: list[str] | None = None) -> list[tuple[str, str, list]]:
    """(path, file name, [(1-based line, redacted row)]) for the active Spring profiles' properties files."""
    out = []
    for path, text in sorted(files.items()):
        if not re.fullmatch(r"src/main/resources/application(?:-[^/]+)?\.properties", path):
            continue
        name = PurePosixPath(path).name
        profile = PurePosixPath(name).stem.partition("-")[2]
        if profiles and profile and profile not in profiles:
            continue
        rows = [(number, line.strip()) for number, line in enumerate(text.splitlines(), 1)
                if line.strip() and not line.startswith("#")]
        out.append((path, name, [(number, _redact_line(line)) for number, line in rows][:60]))
    return out


def properties(files: dict[str, str], profiles: list[str] | None = None) -> dict[str, list[str]]:
    """Read properties for the active Spring profiles."""
    return {name: [line for _, line in rows] for _, name, rows in _property_rows(files, profiles)}


def property_locations(files: dict[str, str], profiles: list[str] | None = None) -> dict[str, dict]:
    """Where each effective property key is set: the same files and precedence that `properties` feeds retry_settings."""
    out = {}
    for path, _, rows in _property_rows(files, profiles):
        for number, line in rows:
            out[line.partition("=")[0].strip().lower()] = {"file": path, "line": number, "text": line}
    return out


def deployment_env(template: dict, *, unresolved: set[str] | None = None) -> dict[str, str]:
    """Summarize the merged environment and optionally flag names without intact literal values."""
    out = {}
    for c in (template.get("spec") or {}).get("containers") or []:
        for e in c.get("env") or []:
            name = e.get("name") or ""
            if e.get("valueFrom"):
                out[name] = "<from reference>"
                if unresolved is not None:
                    unresolved.add(name)
            elif "value" in e:
                if SECRET.search(name):
                    out[name] = "<redacted>"
                    continue
                value = e["value"]
                if unresolved is not None and (not isinstance(value, str) or len(value) >= ENV_VALUE_LIMIT):
                    unresolved.add(name)
                out[name] = str(value)[:ENV_VALUE_LIMIT]
        for a in c.get("args") or []:
            if isinstance(a, str) and a.startswith("--") and not SECRET.search(a):
                out.setdefault("args", "")
                out["args"] = (out["args"] + " " + a)[:300].strip()
    return out


def retry_settings(props: dict[str, list[str]], env: dict[str, str], locations: dict[str, dict] | None = None) -> list[dict]:
    """Retries configured without backoff (properties overridden by env, Spring relaxed names).

    With `locations` (from `property_locations`), a row whose value comes from a properties file also names that
    file, its 1-based line and an excerpt: the retry line and, from the same file, the backoff line it pairs with.
    Values set by env carry no location.
    """
    values: dict[str, str] = {}
    for rows in props.values():
        for row in rows:
            k, _, v = row.partition("=")
            values[k.strip().lower()] = v.strip()
    from_env = set()
    for k, v in env.items():
        values[k.lower().replace("_", ".")] = v
        from_env.add(k.lower().replace("_", "."))
    located = {k: v for k, v in (locations or {}).items() if k not in from_env}
    out = []
    for key, v in values.items():
        if not re.search(r"retr(y|ies)$", key) or not v.isdigit() or int(v) <= 0:
            continue
        prefix = key.rsplit(".", 1)[0]
        backoff_key = next((bk for bk in values if bk.startswith(prefix) and "backoff" in bk), None)
        backoff = values[backoff_key] if backoff_key is not None else None
        if backoff is None or (backoff.isdigit() and int(backoff) == 0):
            row = {"setting": key, "retries": int(v), "backoff": backoff, "kind": "retry_without_backoff"}
            if where := located.get(key):
                pair = located.get(backoff_key) if backoff_key is not None else None
                row.update(file=where["file"], line=where["line"], excerpt=[where["text"], *(
                    [pair["text"]] if pair and pair["file"] == where["file"] else [])])
            out.append(row)
    return out


def access_lines(text: str, limit: int = 12) -> list[str]:
    lines = text.splitlines()
    keep = set()
    for i, line in enumerate(lines):
        if ACCESS.search(line) and not SECRET.search(line.split("=", 1)[0]):
            keep.update({i - 1, i, i + 1})
            # the enclosing condition says when the line applies (e.g. only on replicas)
            for j in range(i - 1, max(-1, i - 8), -1):
                if re.match(r"\s*(if|elif|case|when|for|while)\b", lines[j]):
                    keep.add(j)
                    break
    return [f"{i + 1}: {lines[i][:240]}" for i in sorted(k for k in keep if 0 <= k < len(lines))][:limit]


def _source_view(template, pods, profile, directory, owner_uid, *, pods_observed_at=None):
    observed_at = (pods_observed_at or datetime.now(timezone.utc)).isoformat()
    containers = (template.get("spec") or {}).get("containers") or []
    selected = [row for row in containers if profile and row.get("name") == container_name(profile)]
    image = (selected[0] if len(selected) == 1 else {}).get("image")
    unresolved: set[str] = set()
    env_template = {"spec": {"containers": selected}} if profile else template
    view = {"image": image, "env": deployment_env(env_template, unresolved=unresolved),
            "env_container_count": len(containers), "unresolved_env": sorted(unresolved)}
    if not profile:
        view["source"] = "unregistered_source_profile"
        return view, {}
    if len(selected) != 1:
        view["source"] = "source_container_unobserved"
        return view, {}
    try:
        image = running_source_image(image, pods, profile)
        if not directory:
            raise ValueError("source_proof_not_provisioned")
        source = pinned_source(directory, profile, image, owner_uid=owner_uid,
                               writer_directory=os.environ.get("APPLICATION_PROVENANCE_WRITER_DIR"))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        code = str(exc) if type(exc) is ValueError and re.fullmatch(r"[a-z_]+", str(exc)) else "source_proof_invalid"
        view["source"] = code
        return view, {}
    files = source["files"]
    view.update(source="receipt_verified", image=image, source_snapshot_id=source["id"], source_version=pom_version(files),
                properties=properties(files, active_profiles(view["env"])))
    container = container_name(profile)
    view['running_containers'] = {
        pod['metadata']['name']: {'started_at': row['state']['running']['startedAt'], 'observed_at': observed_at,
                                  'uid': pod['metadata'].get('uid'), 'namespace': pod['metadata'].get('namespace')}
        for pod in pods for row in (pod.get('status') or {}).get('containerStatuses', [])
        if row.get('name') == container and row.get('state', {}).get('running', {}).get('startedAt')
        and (pod.get('metadata') or {}).get('name')
    }
    view['container'] = container
    return view, files


def workload_source(template: dict, pods: list[dict], profile: dict | None, directory=None, *, owner_uid=None,
                    pods_observed_at=None) -> dict:
    view, files = _source_view(template, pods, profile, directory, owner_uid, pods_observed_at=pods_observed_at)
    if files:
        leaks = connection_leaks(files)
        view.update(connection_leaks=leaks,
                    leak_call_sites=[site for leak in leaks[:2] for site in call_sites(files, leak)])
        view["retry_settings"] = retry_settings(view["properties"], view["env"],
                                                property_locations(files, active_profiles(view["env"])))
    return view


def source_findings(view: dict | None) -> list[dict]:
    if not view:
        return []
    out = []
    w = view.get("workload") or {}
    for leak in w.get("connection_leaks") or []:
        out.append({"kind": "source_connection_leak", "file": leak["file"], "method": leak["method"],
                    "line": leak["line"], "exits_without_close": leak["exits_without_close"],
                    "source_snapshot_id": w.get("source_snapshot_id")})
    for name, c in (view.get("callers") or {}).items():
        for r in c.get("retry_settings") or []:
            out.append({"kind": "caller_retry_without_backoff", "caller": name, **{k: r[k] for k in ("setting", "retries", "backoff")}})
    for svc, d in (view.get("dependencies") or {}).items():
        for cm, lines in (d.get("access_config") or {}).items():
            if lines:
                out.append({"kind": "dependency_access_config", "service": svc, "configmap": cm, "lines": lines[:6]})
    return out


def dependency_access(kube_raw, ns: str, pod_specs: list[dict], deadline_check=lambda: None) -> dict[str, list[str]]:
    """Access-control lines in the ConfigMaps a dependency's Pods mount (scripts, server configuration)."""
    names = []
    for spec in pod_specs:
        for v in (spec.get("volumes") or []):
            name = (v.get("configMap") or {}).get("name")
            if name and name not in names:
                names.append(name)
    out = {}
    for name in names[:4]:
        deadline_check()
        try:
            cm = kube_raw.to_dict(kube_raw.core.read_namespaced_config_map(name, ns, _request_timeout=6))
        except Exception:  # noqa: BLE001 - optional read
            continue
        for key, text in (cm.get("data") or {}).items():
            lines = access_lines(str(text))
            if lines:
                out[f"{name}/{key}"] = lines
    return out


def caller_config(template: dict, pods: list[dict], profile: dict | None, directory=None, *, owner_uid=None) -> dict:
    """A caller's effective client settings, using only properties tied to its running image."""
    view, files = _source_view(template, pods, profile, directory, owner_uid)
    locations = property_locations(files, active_profiles(view["env"])) if files else None
    view["retry_settings"] = retry_settings(view.get("properties") or {}, view["env"], locations)
    return view
