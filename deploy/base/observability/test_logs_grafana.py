"""KAN-65 offline checks: Alloy log sources, Loki bounds, retired Grafana datasource/dashboard provisioning.

Run: python3 -m unittest discover -s deploy/base/observability -p 'test_logs_grafana.py' -v
Validators run the pinned upstream images (same tags as the manifests) with docker; no cluster access.
"""

import hashlib
import importlib.util
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import yaml


ROOT = pathlib.Path(__file__).resolve().parent
REPO = ROOT.parents[2]
# LP-OBS-20261114: Grafana is retired. Its provisioning is kept, disabled, in deploy/retired/grafana; the
# provisioning tests below guard that archive so a recovery still gets the same datasources/dashboard.
GRAFANA = ROOT.parents[1] / "retired" / "grafana" / "grafana.yaml"
ALLOY_IMAGE = "grafana/alloy:v1.19.2"
LOKI_IMAGE = "grafana/loki:3.7.8"
BOUNDED_LABELS = {"namespace", "app", "system", "pod", "container"}
FORBIDDEN_LABEL_SOURCES = ("__meta_kubernetes_pod_uid", "__meta_kubernetes_pod_container_id",
                           "__meta_kubernetes_pod_container_image", "__meta_kubernetes_pod_node_name",
                           "__meta_kubernetes_pod_ip")


def objects(path):
    return [o for o in yaml.safe_load_all((ROOT / path).read_text()) if o]


def configmap(path, name):
    return next(o["data"] for o in objects(path) if o["kind"] == "ConfigMap" and o["metadata"]["name"] == name)


def workload(path, name):
    return next(o for o in objects(path) if o["kind"] in ("Deployment", "DaemonSet") and o["metadata"]["name"] == name)


def run_image(image, entrypoint, files, args):
    """Run an offline validator image with `files` ({name: text}) mounted read-only at /work."""
    if shutil.which("docker") is None:
        raise unittest.SkipTest("docker not available")
    with tempfile.TemporaryDirectory() as directory:
        for name, text in files.items():
            (pathlib.Path(directory) / name).write_text(text)
        cmd = ["docker", "run", "--rm", "--network", "none"]
        if entrypoint:
            cmd += ["--entrypoint", entrypoint]
        cmd += ["-v", f"{directory}:/work:ro", image, *args]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=120)


def alloy_config():
    return configmap("alloy/alloy.yaml", "alloy-config")["config.alloy"]


def redaction_stages(config):
    matches = list(re.finditer(r"stage\.(replace|drop) \{\s*expression\s*= `([^`]+)`\s*"
                               r"(?:replace\s*= (\"(?:[^\"\\]|\\.)*\")|drop_counter_reason)", config))
    assert len(matches) == len(re.findall(r"stage\.(?:replace|drop) \{", config))
    return [{"Kind": kind, "Expression": expr, "Replacement": json.loads(value) if value else ""}
            for kind, expr, value in (m.groups() for m in matches)]


def dashboard():
    return json.loads(configmap(GRAFANA, "grafana-dashboards")["liveprobe.json"])


def provisioned_datasources():
    data = yaml.safe_load(configmap(GRAFANA, "grafana-datasources")["datasources.yaml"])
    return {d["uid"]: d for d in data["datasources"]}


class AlloyLogSourceTest(unittest.TestCase):
    def test_alloy_redaction_guard_matches_renderer(self):
        result = subprocess.run([sys.executable, str(REPO / "scripts/render-alloy-redaction.py"), "--check"],
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_cluster_pod_discovery_preserves_service_and_namespace(self):
        cfg = alloy_config()
        self.assertRegex(cfg, r'discovery\.kubernetes "pods"\s*\{\s*role\s*=\s*"pod"\s*\}')
        self.assertIn("targets = discovery.kubernetes.pods.targets", cfg)
        self.assertNotRegex(cfg, r'action\s*=\s*"(keep|drop)"')
        for source, label in (("__meta_kubernetes_namespace", "namespace"),
                              ("__meta_kubernetes_pod_label_app", "app")):
            self.assertRegex(cfg, rf'source_labels\s*=\s*\["{source}"\]\s*target_label\s*=\s*"{label}"')

    def test_bounded_labels_only(self):
        cfg = alloy_config()
        targets = set(re.findall(r'target_label\s*=\s*"([^"]+)"', cfg))
        self.assertEqual(targets, BOUNDED_LABELS)
        for source in FORBIDDEN_LABEL_SOURCES:
            self.assertNotIn(source, cfg)
        bounded = cfg.split('loki.process "bounded" {', 1)[1]
        keep = re.search(r'stage\.label_keep\s*\{\s*values\s*=\s*\[([^\]]*)\]', bounded)
        self.assertIsNotNone(keep, "loki.process must drop every label outside the bounded set")
        assert keep is not None
        self.assertEqual(set(re.findall(r'"([^"]+)"', keep.group(1))), BOUNDED_LABELS)

    def test_pipeline_ships_to_in_cluster_loki(self):
        cfg = alloy_config()
        self.assertIn("forward_to = [loki.process.bounded.receiver]", cfg)
        self.assertIn("forward_to = [loki.write.default.receiver]", cfg)
        self.assertEqual(re.findall(r'url = "([^"]+)"', cfg), ["http://loki.liveprobe-observability.svc:3100/loki/api/v1/push"])
        self.assertNotRegex(cfg, r"(?i)(password|bearer|basic_auth|api_key|token)")

    def test_api_alloy_reads_only_pod_logs_and_receives_events(self):
        role = next(o for o in objects("alloy/alloy.yaml") if o["kind"] == "ClusterRole")
        self.assertEqual({resource for rule in role["rules"] for resource in rule["resources"]},
                         {"pods", "pods/log"})
        self.assertTrue(all(set(rule["verbs"]) <= {"get", "list", "watch"} for rule in role["rules"]))
        spec = workload("alloy/alloy.yaml", "alloy")["spec"]["template"]["spec"]
        self.assertFalse([v for v in spec["volumes"] if "hostPath" in v], "Alloy must not mount hostPath")
        self.assertEqual(spec["containers"][0]["image"], ALLOY_IMAGE)

    def test_event_and_node_collectors_use_bounded_labels_and_redact(self):
        files = configmap("alloy/alloy.yaml", "alloy-config")
        self.assertIn('loki.source.api "events"', files["config.alloy"])
        self.assertIn('values = ["namespace", "source"]', files["config.alloy"])
        self.assertIn('source = "k8s_event"', files["config.alloy"])
        self.assertIn('values = ["source", "node", "file", "original_time_parsed"]', files["node.alloy"])
        self.assertIn('source = "node"', files["node.alloy"])
        for name in ("messages", "docker.log"):
            self.assertIn(f'/host/var/log/{name}"', files["node.alloy"])
        for name in ("config.alloy", "node.alloy"):
            self.assertIn('filename = file.path_join(module_path, "redaction.alloy")', files[name])
            self.assertRegex(files[name], r'forward_to\s*=\s*\[logs\.guard\.')
        self.assertIn('stage.replace {', files["redaction.alloy"])

    def test_all_retention_paths_guard_before_write(self):
        files = configmap("alloy/alloy.yaml", "alloy-config")
        cluster, node = (files[name] for name in ("config.alloy", "node.alloy"))
        for cfg, chain in (
            (cluster, ("loki.process.bounded", "logs.guard.pods", "logs.join.pods", "loki.write.default")),
            (cluster, ("loki.process.events", "logs.guard.events", "loki.write.default")),
            (node, ("logs.guard.node", "logs.join.node", "loki.process.node", "loki.write.default")),
        ):
            for target in chain:
                self.assertIn(f"forward_to = [{target}.receiver]", re.sub(r"forward_to\s*=", "forward_to =", cfg))

    def test_alloy_re2_golden_frames_wrapped_keys_and_preserves_timestamp_provenance(self):
        # Also support the standalone unittest invocation from this file's docstring.
        sys.path.insert(0, str(REPO))
        try:
            from scripts.redaction_probe_fixtures import (
                CASES, CONTROLS, DIGEST_CONTROLS, KEY_MATERIAL_MASK, MATERIAL_CASES, ORDINARY_LOGS,
                SPLIT_PEM_FRAGMENTS, SPLIT_PEM_MASKED_RECORDS, SPLIT_PEM_RECORDS,
            )
        finally:
            sys.path.pop(0)

        go = shutil.which("go")
        if go is None:
            self.skipTest("Go is required for the offline RE2 golden")
        files = configmap("alloy/alloy.yaml", "alloy-config")
        guard, join = files["redaction.alloy"].split('declare "join"')
        node = files["node.alloy"]
        cap = int(re.search(r"max_lines\s*= (\d+)", join)[1])
        wait_ms = int(re.search(r'max_wait_time\s*= "(\d+)s"', join)[1]) * 1000
        self.assertIn('source = "framed"', join)
        self.assertIn('values = { original_time_parsed = "" }', node)
        self.assertRegex(node, r'source = "original_time"\s+format = "RFC3339Nano"\s+action_on_failure = "skip"')

        def line(message, stream="main", *, wrapped=True):
            return {"Stream": stream, "Line": json.dumps({"message": message}, separators=(",", ":")) if wrapped else message}

        begin = line("ERROR U34 synthetic key -----BEGIN PRIVATE KEY-----")
        body = line("I1202 13:31:42.123456 12 server.go:58] U1lOVEhFVElDLVBFTS1NQVRFUklBTA==")
        end = line("-----END PRIVATE KEY-----")
        password = line("ERROR U34 password={fixture-braced-password} done")
        survivor = line("INFO U34 independent stream healthy", "other")
        ordinary = [json.dumps({"level": "INFO", "message": message})
                    for message in ("request dispatched", "response received")]
        idle = {"Stream": "main", "AfterMS": wait_ms + 1}
        guard_cases = []
        key_material = "AbC1" * 9
        for wrapped in (False, True):
            start = line("WARN U34 before synthetic probe", wrapped=wrapped)
            marker = line("ERROR U34 -----BEGIN PRIVATE KEY-----", wrapped=wrapped)
            secret = line(key_material, wrapped=wrapped)
            closing = line("-----END PRIVATE KEY-----", wrapped=wrapped)
            keep = line("ERROR U34 after synthetic probe", wrapped=wrapped)
            filler = line("U34 continuation", wrapped=wrapped)
            guard_cases += [
                [start, marker, idle, secret, closing, keep],
                [start, marker, *([filler] * (cap - 1)), secret, closing, keep],
            ]
        guard_cases.append([
            line('2026-12-02T05:00:01Z ' + json.dumps({"message": "healthy", "log":
                 "I1202 13:31:42.123456 12 server.go:58] " + key_material[:24]}), wrapped=False),
            line("Dec  2 05:00:01 worker dockerd: " + key_material, wrapped=False),
            line("-----BEGIN CERTIFICATE-----", wrapped=False),
            password,
        ])
        nested = {"nested": {"password": 'before"synthetic-double-tail', "ok": True},
                  "credentials": {"value": "synthetic-object-tail"}, "api_key": 12345678}
        event = {"uid": "current-pod-uid", "msg": json.dumps(nested)}
        klog = "I1202 13:31:42.123456 12 server.go:58] "
        guard_cases += [
            [line(klog + json.dumps(event), wrapped=False)],
            [line(r"WARN password='before\'synthetic-single-tail' ready")],
            [line(r'WARN password="before\"synthetic-ambiguous-tail')],
            [line(json.dumps({"message": key_material[:15]}), wrapped=False)],
            [line('{"data":{"password":"discarded-duplicate-secret"},"data":{}}', wrapped=False)],
            [line('WARN Cookie: id=synthetic-one; prefs="two;three"; sid=synthetic-four', wrapped=False)],
            [line("WARN Set-Cookie: sid=synthetic-five; Path=/; sig=synthetic-six")],
            [line('WARN Cookie: "unclosed; sid=synthetic-tail')],
            [line("WARN Cookie: id=synthetic-seven;\r\n sid=synthetic-eight")],
            [line(json.dumps({"Cookie": ["key=synthetic-nine", "sid=synthetic-ten"], "ok": True}), wrapped=False)],
            [line('WARN Proxy-Authorization: Digest username="synthetic-user", response="synthetic-response"')],
            [line("WARN X-API-Key: synthetic-key; proof=synthetic-proof")],
        ]
        probe_cases = []
        for label, record, _ in CASES:
            probe = [line(control, wrapped=False) for control in CONTROLS]
            if label.startswith("pem_"):
                probe.append(line("-----BEGIN PRIVATE KEY-----", wrapped=False))
            probe.append(line(record, wrapped=False))
            if label.startswith("pem_"):
                probe.append(line("-----END PRIVATE KEY-----", wrapped=False))
            probe.append(line("WARN independent probe complete", wrapped=False))
            probe_cases.append(probe)
        guard_cases.append([line(row, wrapped=False) for row in (
            "-----BEGIN PRIVATE KEY-----", *SPLIT_PEM_RECORDS, "-----END PRIVATE KEY-----",
        )])
        ordinary_cases = ORDINARY_LOGS + DIGEST_CONTROLS
        fixture = {
            "MessageFields": re.search(r'wrapped_message = "([^"]+)"', join)[1].split(" || "),
            "Frame": re.search(r"template\s*= `([^`]+)`", join)[1],
            "Firstline": re.search(r"firstline\s*= `([^`]+)`", join)[1],
            "MaxLines": cap,
            "MaxWaitMS": wait_ms,
            "GuardTemplate": re.search(r'template = `([^`]+)`', guard)[1],
            "GuardDrop": re.search(r'source\s*= "safe_line"\s+expression\s*= `([^`]+)`', guard)[1],
            "GuardCases": (guard_cases + probe_cases + [[line(row, wrapped=False)] for row, _ in MATERIAL_CASES]
                           + [[line(row, wrapped=False)] for _, row in ordinary_cases]),
            "Join": redaction_stages(join),
            "Cases": [
                [begin, survivor, body, end, password],
                [begin, {"Stream": "main", "Line": json.dumps({"msg": "unformatted-private-data"})}, end],
                [begin, body, idle, body, end, password],
                [begin, *([body] * (cap - 1)), body, end, password],
                [body, end, password],
                [line("ERROR password=secret-1 token=secret-2 ANTHROPIC_API_KEY=secret-3 "
                      "postgresql://user:secret-5@host api-key=secret-6 passwd='secret 7' pwd=\"secret 8\" "
                      "Basic c2VjcmV0OTA= Authorization: Bearer secret-token-4",
                      wrapped=False)],
                [{"Stream": "main", "Line": message} for message in ordinary],
            ],
            "Timestamp": re.search(r"expression = `([^`]*\?P<original_time>[^`]*)`", node)[1],
            "ParsedTime": re.search(r"template = `([^`]+)`", node)[1],
            "Timestamps": ["2026-12-02T05:00:01.123456789Z WARN current",
                           'time="2026-12-02T14:00:01+09:00" WARN current',
                           "2026-12-02T05:00:01 WARN no zone",
                           "2026-02-30T05:00:01Z WARN invalid date",
                           "Dec  2 05:00:01 worker dockerd: WARN inferred"],
        }
        with tempfile.TemporaryDirectory() as cache:
            result = subprocess.run([go, "run", str(ROOT / "alloy_golden.go")], text=True, capture_output=True,
                                    input=json.dumps(fixture), timeout=90,
                                    env={**os.environ, "GOCACHE": cache, "GOPROXY": "off", "GOTOOLCHAIN": "local"})
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        masked_password = '{"message":"ERROR U34 password=[REDACTED] done"}'
        masked_body = json.dumps({"message": "I1202 13:31:42.123456 12 server.go:58] " + KEY_MATERIAL_MASK},
                                 separators=(",", ":"))
        self.assertEqual(output["Cases"][:5], [
            {"main": [masked_body, masked_password], "other": [survivor["Line"]]},
            {"main": ['{"msg": "unformatted-private-data"}']},
            {"main": [masked_body, masked_body, masked_password]},
            {"main": [masked_body] * cap + [masked_password]}, {"main": [masked_body, masked_password]},
        ])
        masked_line, = output["Cases"][5]["main"]
        self.assertNotRegex(masked_line, r"secret[- ]|c2VjcmV0OTA=")
        self.assertEqual(masked_line.count("[REDACTED]"), 9)
        self.assertEqual([json.loads(record) for record in output["Cases"][6]["main"]], list(map(json.loads, ordinary)))
        for streams in output["GuardCases"][:4]:
            rendered = "\n".join(streams["main"])
            self.assertIn("before synthetic probe", rendered)
            self.assertIn("after synthetic probe", rendered)
            self.assertNotIn(key_material, rendered)
            self.assertNotIn("PRIVATE KEY", rendered)
            self.assertIn(KEY_MATERIAL_MASK, rendered)
        masked_prefixed, masked_syslog, protected_password = output["GuardCases"][4]["main"]
        self.assertEqual(json.loads(masked_prefixed.split(" ", 1)[1]),
                         {"message": "healthy", "log": "I1202 13:31:42.123456 12 server.go:58] " + KEY_MATERIAL_MASK})
        self.assertEqual(masked_syslog, "Dec  2 05:00:01 worker dockerd: " + KEY_MATERIAL_MASK)
        self.assertEqual(protected_password, masked_password)
        masked_event, = output["GuardCases"][5]["main"]
        record = json.loads(masked_event.removeprefix(klog))
        self.assertEqual(record["uid"], "current-pod-uid")
        self.assertEqual(json.loads(record["msg"]), {
            "nested": {"password": "[REDACTED]", "ok": True},
            "credentials": "[REDACTED]", "api_key": "[REDACTED]",
        })
        masked_single, = output["GuardCases"][6]["main"]
        self.assertEqual(json.loads(masked_single)["message"], "WARN password='[REDACTED]' ready")
        self.assertEqual(json.loads(output["GuardCases"][7]["main"][0]), {"message": "WARN password=[REDACTED]"})
        self.assertEqual(json.loads(output["GuardCases"][8]["main"][0])["message"], key_material[:15])
        self.assertEqual(output["GuardCases"][9], {"main": ['{"data":{}}']})
        self.assertEqual(output["GuardCases"][10], {"main": ["WARN Cookie: [REDACTED]"]})
        self.assertEqual(json.loads(output["GuardCases"][11]["main"][0]), {"message": "WARN Set-Cookie: [REDACTED]"})
        for masked_cookie in output["GuardCases"][12:14]:
            masked, = masked_cookie["main"]
            self.assertEqual(json.loads(masked), {"message": "WARN Cookie: [REDACTED]"})
        self.assertEqual(json.loads(output["GuardCases"][14]["main"][0]), {"Cookie": "[REDACTED]", "ok": True})
        self.assertEqual(json.loads(output["GuardCases"][15]["main"][0]),
                         {"message": "WARN Proxy-Authorization: [REDACTED]"})
        self.assertEqual(json.loads(output["GuardCases"][16]["main"][0]), {"message": "WARN X-API-Key: [REDACTED]"})
        split_output = "\n".join(output["GuardCases"][17]["main"])
        for fragment in SPLIT_PEM_FRAGMENTS:
            self.assertNotIn(fragment, split_output)
        self.assertEqual(split_output.splitlines(), list(SPLIT_PEM_MASKED_RECORDS))
        probe_start = len(guard_cases)
        probe_output = output["GuardCases"][probe_start:probe_start + len(CASES)]
        for (label, record, forbidden), streams in zip(CASES, probe_output, strict=True):
            with self.subTest(probe=label):
                retained = "\n".join(streams["main"])
                self.assertIn(CONTROLS[0], retained)
                self.assertIn(CONTROLS[1], retained)
                self.assertIn(CONTROLS[2], retained)
                self.assertIn("WARN independent probe complete", retained)
                self.assertNotIn("PRIVATE KEY", retained)
                for fragment in forbidden:
                    self.assertFalse(fragment in retained, "raw probe fragment reached the Alloy output")
                if label.startswith("url_"):
                    mask = "[REDACTED_JWT]" if label == "url_jwt" else "[REDACTED_KEY]"
                    self.assertIn(record.replace(forbidden[0], mask), retained)
                elif label.startswith("pem_"):
                    self.assertEqual(retained.count(KEY_MATERIAL_MASK), len(forbidden))
        material_start = probe_start + len(CASES)
        material_output = output["GuardCases"][material_start:material_start + len(MATERIAL_CASES)]
        for (row, expected), rendered in zip(MATERIAL_CASES, material_output, strict=True):
            with self.subTest(material=row):
                actual, = rendered["main"]
                if row != expected and row.startswith(("{", "[")):
                    try:
                        expected_json = json.loads(expected)
                    except ValueError:
                        pass
                    else:
                        self.assertEqual(json.loads(actual), expected_json)
                        continue
                self.assertEqual(actual, expected)
        ordinary_output = output["GuardCases"][material_start + len(MATERIAL_CASES):]
        for (label, record), streams in zip(ordinary_cases, ordinary_output, strict=True):
            with self.subTest(ordinary=label):
                self.assertEqual(set(streams), {"main"})
                actual, = streams["main"]
                self.assertEqual(actual, record)
        self.assertEqual(output["Timestamps"], ["true", "true", "false", "false", "false"])

    def test_alloy_runtime_masks_material_after_real_timeout_and_line_cap(self):
        binary = os.environ.get("ALLOY_BIN") or shutil.which("alloy")
        if not binary:
            self.skipTest("set ALLOY_BIN to the Alloy v1.19.2 executable")
        module = configmap("alloy/alloy.yaml", "alloy-config")["redaction.alloy"]
        cap = int(re.search(r'max_lines\s*= (\d+)', module)[1])
        wait = int(re.search(r'max_wait_time\s*= "(\d+)s"', module)[1])
        material = "AbC1" * 9

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            (root / "redaction.alloy").write_text(module)
            source = root / "input.log"
            source.touch()
            config = root / "test.alloy"
            config.write_text(f'''import.file "logs" {{
  filename = file.path_join(module_path, "redaction.alloy")
}}
loki.source.file "input" {{
  targets = [{{ __path__ = {json.dumps(str(source))} }}]
  forward_to = [logs.guard.test.receiver]
}}
logs.guard "test" {{
  forward_to = [logs.join.test.receiver]
}}
logs.join "test" {{
  forward_to = [loki.echo.sink.receiver]
}}
loki.echo "sink" {{}}
''')
            output = root / "out.log"

            def send(lines):
                with source.open("a") as handle:
                    handle.write("\n".join(lines) + "\n")

            def seen(marker):
                deadline = time.monotonic() + wait + 15
                while time.monotonic() < deadline and proc.poll() is None:
                    if marker in output.read_text():
                        return
                    time.sleep(0.1)
                self.fail(output.read_text())

            with output.open("w") as dest, subprocess.Popen(
                [binary, "run", "--server.http.listen-addr=127.0.0.1:0", "--stability.level=public-preview",
                 f"--storage.path={root / 'storage'}", str(config)], stdout=dest, stderr=subprocess.STDOUT,
            ) as proc:
                try:
                    for field in (None, "message", "log"):
                        def line(body):
                            return json.dumps({field: body}) if field else body

                        start = f"WARN U34 before timeout {field}"
                        after_timeout = f"WARN U34 after timeout {field}"
                        after_cap = f"WARN U34 after line cap {field}"
                        begin = line("-----BEGIN PRIVATE KEY-----")
                        end = line("-----END PRIVATE KEY-----")
                        send([line(start), begin])
                        # The start record establishes that the real multiline timer has flushed.
                        seen(start)
                        time.sleep(wait + 0.1)
                        send([line(material), end, line(after_timeout)])
                        seen(after_timeout)
                        send([line("WARN U34 cap start"), begin, *([line("U34 continuation")] * (cap - 1)),
                              line(material), end, line(after_cap)])
                        seen(after_cap)
                    klog = "I1202 13:31:42.123456 12 server.go:58] "
                    send([
                        klog + json.dumps({"log": material[:24]}),
                        klog + json.dumps({"message": json.dumps({"nested": {"password": 'before"alloy-double-tail'}})}),
                        json.dumps({"message": r"WARN password='before\'alloy-single-tail' masked-single"}),
                        json.dumps({"message": r'WARN password="before\"alloy-ambiguous-tail'}),
                        "ERROR Cookie: theme=alloy-cookie-first; session=alloy-cookie-tail",
                        json.dumps({"message": 'ERROR Cookie: "unterminated; session=alloy-cookie-ambiguous'}),
                        "WARN diagnostic after credentials",
                    ])
                    seen("diagnostic after credentials")
                    bodies = output.read_text()
                    self.assertNotIn(material, bodies)
                    self.assertNotIn(material[:24], bodies)
                    self.assertIn("[REDACTED_KEY_MATERIAL]", bodies)
                    self.assertNotIn("PRIVATE KEY-----", bodies)
                    self.assertNotRegex(bodies, "alloy-(double|single|ambiguous)-tail")
                    self.assertNotIn("alloy-cookie-", bodies)
                    self.assertIn("Cookie: [REDACTED]", bodies)
                    self.assertIn("masked-single", bodies)
                finally:
                    proc.terminate()

    def test_node_daemonset_mounts_only_the_read_only_log_directory(self):
        spec = workload("alloy/alloy.yaml", "alloy-node")["spec"]["template"]["spec"]
        alloy = spec["containers"][0]
        paths = {v["name"]: v["hostPath"] for v in spec["volumes"] if "hostPath" in v}
        self.assertEqual(list(paths.values()), [{"path": "/var/log", "type": "Directory"}])
        self.assertEqual([m for m in alloy["volumeMounts"] if m["name"] in paths
                          or m["mountPath"].startswith("/host/var/log/")],
                         [{"name": next(iter(paths)), "mountPath": "/host/var/log", "readOnly": True}])
        self.assertIs(spec["automountServiceAccountToken"], False)
        self.assertEqual(spec["securityContext"], {"seccompProfile": {"type": "RuntimeDefault"}})
        self.assertEqual(alloy["securityContext"],
                         {"runAsUser": 0, "allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                          "capabilities": {"drop": ["ALL"]}})
        self.assertEqual(alloy["resources"], {"requests": {"cpu": "20m", "memory": "32Mi"},
                                             "limits": {"memory": "128Mi"}})

    def test_node_pipeline_targets_labels_import_and_stages_are_unchanged(self):
        node = configmap("alloy/alloy.yaml", "alloy-config")["node.alloy"]
        self.assertEqual(re.findall(r'__path__ = "([^"]+)", file = "([^"]+)"', node),
                         [("/host/var/log/messages", "messages"), ("/host/var/log/docker.log", "docker.log")])
        # The pre-Closing-24 node pipeline is preserved byte-for-byte.
        self.assertEqual(hashlib.sha256(node.encode()).hexdigest(),
                         "59cbd5bb8324e008c06793fb74daec9c9aea682d9a8267ed8a4e35b8f1ae7a28")

    def test_alloy_validate_offline(self):
        files = configmap("alloy/alloy.yaml", "alloy-config")
        for name in (name for name in files if name.endswith(".alloy")):
            with self.subTest(name=name):
                fmt = run_image(ALLOY_IMAGE, "/bin/alloy", files, ["fmt", f"/work/{name}"])
                self.assertEqual(fmt.returncode, 0, fmt.stdout + fmt.stderr)
        for name in ("config.alloy", "node.alloy"):
            with self.subTest(name=name):
                val = run_image(ALLOY_IMAGE, "/bin/alloy", files,
                                ["validate", "--stability.level=public-preview", f"/work/{name}"])
                self.assertEqual(val.returncode, 0, val.stdout + val.stderr)

    def test_alloy_validate_rejects_broken_config(self):
        files = configmap("alloy/alloy.yaml", "alloy-config")
        files["config.alloy"] = files["config.alloy"].replace("loki.process.bounded.receiver", "loki.process.missing.receiver")
        val = run_image(ALLOY_IMAGE, "/bin/alloy", files,
                        ["validate", "--stability.level=public-preview", "/work/config.alloy"])
        self.assertNotEqual(val.returncode, 0, "negative control: validator must reject a dangling reference")


class LokiConfigTest(unittest.TestCase):
    def cfg(self):
        return yaml.safe_load(configmap("loki/loki.yaml", "loki-config")["loki.yaml"])

    def test_retention_and_limits_bounded(self):
        cfg = self.cfg()
        limits = cfg["limits_config"]
        self.assertEqual(limits["retention_period"], "48h")
        self.assertTrue(cfg["compactor"]["retention_enabled"])
        self.assertEqual(cfg["compactor"]["delete_request_store"], "filesystem")
        self.assertLessEqual(limits["ingestion_rate_mb"], 4)
        self.assertLessEqual(limits["max_global_streams_per_user"], 1000)
        self.assertLessEqual(limits["max_label_names_per_series"], 15)
        self.assertEqual(limits["max_query_lookback"], "48h")
        self.assertEqual(limits["discover_service_name"], [])
        self.assertFalse(cfg["analytics"]["reporting_enabled"])
        self.assertFalse(cfg["auth_enabled"])  # single-tenant, in-cluster only (no Ingress; Grafana retired)

    def test_single_binary_on_pvc(self):
        docs = objects("loki/loki.yaml")
        pvc = next(o for o in docs if o["kind"] == "PersistentVolumeClaim")
        self.assertEqual(pvc["spec"]["resources"]["requests"]["storage"], "2Gi")
        dep = workload("loki/loki.yaml", "loki")
        self.assertEqual(dep["spec"]["replicas"], 1)
        self.assertIn("-target=all", dep["spec"]["template"]["spec"]["containers"][0]["args"])
        vols = {v["name"]: v for v in dep["spec"]["template"]["spec"]["volumes"]}
        self.assertEqual(vols["data"]["persistentVolumeClaim"]["claimName"], pvc["metadata"]["name"])

    def test_loki_verify_config_offline(self):
        text = configmap("loki/loki.yaml", "loki-config")["loki.yaml"]
        proc = run_image(LOKI_IMAGE, None, {"loki.yaml": text}, ["-config.file=/work/loki.yaml", "-verify-config"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_loki_verify_rejects_broken_config(self):
        text = configmap("loki/loki.yaml", "loki-config")["loki.yaml"].replace("retention_period: 48h", "retention_period: not-a-duration")
        proc = run_image(LOKI_IMAGE, None, {"loki.yaml": text}, ["-config.file=/work/loki.yaml", "-verify-config"])
        self.assertNotEqual(proc.returncode, 0, "negative control: -verify-config must reject a bad duration")


class NodeLogRunbookTest(unittest.TestCase):
    def test_requires_checks_around_every_phase_and_f7_run(self):
        runbook = REPO / "docs/operations/liveprobe-observability-minimal-2026-11-14.md"
        text = " ".join(runbook.read_text(encoding="utf-8").split())
        self.assertIn("run the read-only freshness check immediately before and immediately after every "
                      "`series --phase` invocation and every F7 run", text)
        self.assertIn("```sh python3 scripts/check-node-log-freshness.py --context rancher-desktop --json ```", text)
        self.assertIn("each phase's recorded node-log guard errors and node-store gaps", text)
        self.assertIn("Treat any failed check, recorded error, or gap in the phase as a defect. "
                      "Stop the series, fix the defect, and restart from Phase A.", text)
        self.assertIn("`--recover` is operator-only repair and is never part of a run.", text)


class NodeLogFreshnessTest(unittest.TestCase):
    def setUp(self):
        path = REPO / "scripts" / "check-node-log-freshness.py"
        spec = importlib.util.spec_from_file_location("node_log_freshness", path)
        self.checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.checker)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.host = pathlib.Path(temp.name) / "host"
        self.host.mkdir()
        self.files = ("messages", "docker.log")
        for file in self.files:
            (self.host / file).touch()
        self.node = "lima-rancher-desktop"
        self.inodes = {file: (self.host / file).stat().st_ino for file in self.files}
        self.container_id = "containerd://alloy-original"
        self.uid = "pod"
        self.ready = True
        self.mount_valid = True
        self.template_valid = True
        self.deleted = False
        self.delete_inputs = []
        self.now = 0
        self.commands = []
        self.timed_commands = []
        self.delays = []
        self.on_wait = lambda: None
        self.real_run = subprocess.run
        self.enterContext(patch.object(self.checker.subprocess, "run", self.run_command))
        self.enterContext(patch.object(self.checker.time, "monotonic", lambda: self.now))
        self.enterContext(patch.object(self.checker.time, "sleep", self.wait))
        self.enterContext(patch.object(self.checker, "REOPEN_WAIT_SECONDS", 5))
        self.enterContext(patch.object(self.checker, "RECOVERY_WAIT_SECONDS", 12))

    def wait(self, seconds):
        self.delays.append(seconds)
        self.now += seconds
        self.on_wait()

    def collector(self):
        return {"metadata": {"name": "collector", "uid": self.uid, "ownerReferences": [
                    {"controller": True, "uid": "ds"}]},
                "spec": {"nodeName": self.node,
                         "volumes": [{"name": "host-logs", "hostPath": {"path": "/var/log", "type": "Directory"}}],
                         "containers": [{"name": "alloy", "volumeMounts": [{"name": "host-logs",
                             "mountPath": "/host/var/log", "readOnly": self.mount_valid}]}]},
                "status": {"containerStatuses": [
                    {"name": "alloy", "ready": self.ready, "containerID": self.container_id}]}}

    def run_command(self, cmd, *, capture_output, text, check, timeout, input=None):
        self.assertTrue(capture_output and text and check)
        self.assertGreater(timeout, 0)
        self.commands.append((cmd, timeout))
        self.timed_commands.append((cmd, timeout, self.now))
        if cmd[0] == "rdctl":
            self.assertEqual(cmd[1:3], ["shell", "--"])
            output = self.vm_shell(cmd[3:])
        else:
            self.assertEqual(cmd[:5], ["kubectl", "--context", "rancher-desktop", "-n",
                                      "liveprobe-observability"])
            output = self.kubectl(cmd[5:], input=input)
        return subprocess.CompletedProcess(cmd, 0, stdout=output)

    def vm_shell(self, args):
        if args == ["hostname"]:
            return self.node + "\n"
        self.assertEqual(args, ["env", "LC_ALL=C", "stat", "-L", "-c", "%i",
                                "/var/log/messages", "/var/log/docker.log"])
        values, errors = [], []
        for file in self.files:
            try:
                values.append(str((self.host / file).stat().st_ino))
            except FileNotFoundError:
                errors.append(f"stat: can't stat '/var/log/{file}': No such file or directory")
        if errors:
            raise subprocess.CalledProcessError(1, args, output="\n".join(values), stderr="\n".join(errors))
        return "\n".join(values)

    def kubectl(self, args, input=None):
        if args == ["delete", "--raw", "/api/v1/namespaces/liveprobe-observability/pods/collector", "-f", "-"]:
            self.delete_inputs.append(json.loads(input))
            self.deleted = True
            return "{}"
        if args == ["get", "daemonset", "alloy-node", "-o", "json"]:
            template = self.collector()["spec"]
            template["containers"][0]["volumeMounts"][0]["readOnly"] = self.template_valid
            return json.dumps({"metadata": {"uid": "ds"}, "status": {"desiredNumberScheduled": 1},
                               "spec": {"template": {"spec": template}}})
        if args == ["get", "pods", "-l", "app=alloy-node", "-o", "json"]:
            unrelated = {"metadata": {"name": "unrelated", "uid": "other", "ownerReferences": [
                {"controller": True, "uid": "other-ds"}]}, "spec": {"nodeName": self.node}}
            return json.dumps({"items": [self.collector(), unrelated]})
        if args == ["get", "pod", "collector", "--ignore-not-found", "-o", "json"]:
            return json.dumps(self.collector())
        # No rollout, logger, Loki request, or other mutation is allowed.
        self.assertEqual(args, ["exec", "collector", "-c", "alloy", "--", "sh", "-c",
                                self.checker.TAILER_INODES_SCRIPT, "alloy-tail-inodes", "/proc",
                                "/host/var/log", *self.files])
        return self.read_descriptors(args[5:])

    def read_descriptors(self, args):
        return "\n".join(f"{file} {inode}" for file, inode in self.inodes.items() if inode is not None)

    def rotate(self, file, *, recreate=True):
        current = self.host / file
        current.rename(current.with_name(f"{file}.1"))
        if recreate:
            current.touch()
            self.assertNotEqual(current.stat().st_ino, self.inodes[file])

    def check(self, **kwargs):
        return self.checker.check("rancher-desktop", "http://unused", False, **kwargs)

    def test_current_inodes_verify_quiet_files_without_waiting(self):
        self.assertIsNone(self.check())
        self.assertEqual(self.delays, [])
        self.assertTrue(all((self.host / file).stat().st_size == 0 for file in self.files))

    def test_rename_gap_and_stale_inode_are_retried_until_alloy_reopens(self):
        log = self.host / "messages"
        self.rotate("messages", recreate=False)

        def recover():
            if self.now == 2:
                log.touch()
            elif self.now == 4:
                self.inodes["messages"] = log.stat().st_ino

        self.on_wait = recover
        self.assertIsNone(self.check())
        self.assertEqual(self.delays, [2, 2])

    def test_stale_descriptor_expires_at_the_shared_deadline(self):
        self.rotate("docker.log")
        old = self.inodes["docker.log"]
        current = (self.host / "docker.log").stat().st_ino
        with self.assertRaisesRegex(RuntimeError, rf"^node_log_unverified: docker\.log open_inode={old} current_inode={current}$"):
            self.check()
        self.assertEqual(self.delays, [2, 2, 1])
        self.assertEqual(self.now, 5)
        self.assertEqual({timeout for _, timeout in self.commands}, {1, 3, 5})

    def test_missing_file_until_deadline_is_unverified(self):
        self.rotate("messages", recreate=False)
        args = ["check", "--context", "rancher-desktop", "--json"]
        output = io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(output):
            self.assertEqual(self.checker.main(), 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result["error"], "node_log_unverified: messages open_inode="
                         f"{self.inodes['messages']} current_inode=None")
        self.assertIsNone(result["sources"]["messages"]["current_inode"])
        self.assertTrue(result["sources"]["docker.log"]["verified"])
        self.assertEqual(self.delays, [2, 2, 1])

    def test_permission_failure_is_reported_without_waiting(self):
        invalid_stat = subprocess.CalledProcessError(1, ["stat"], stderr="stat: Permission denied")
        with patch.object(self, "vm_shell", side_effect=[self.node, invalid_stat]):
            with self.assertRaisesRegex(RuntimeError, "^node_log_unverified: messages open_inode=None current_inode=None$"):
                self.check()
        self.assertEqual(self.delays, [])

    def test_rotation_during_the_scan_discards_the_snapshot(self):
        read_descriptors = self.read_descriptors
        original = self.inodes["messages"]

        def scan(args):
            if self.now == 0:
                self.rotate("messages")
            return read_descriptors(args)

        self.on_wait = lambda: self.inodes.update(messages=(self.host / "messages").stat().st_ino)
        with patch.object(self, "read_descriptors", scan):
            self.check()
        self.assertEqual(self.delays, [2])
        self.assertNotEqual(self.inodes["messages"], original)

    def test_container_changed_during_the_scan_discards_the_snapshot(self):
        read_descriptors = self.read_descriptors

        def scan(args):
            self.container_id = "containerd://alloy-new"
            return read_descriptors(args)

        with patch.object(self, "read_descriptors", side_effect=scan) as read:
            self.check()
        self.assertEqual(self.delays, [2])
        self.assertEqual(read.call_count, 2)

    def test_command_that_uses_remaining_budget_cannot_lead_to_a_late_pass(self):
        run_command = self.run_command

        def run(cmd, **kwargs):
            result = run_command(cmd, **kwargs)
            if cmd[5:8] == ["get", "pod", "collector"]:
                self.now += kwargs["timeout"]
            return result

        with patch.object(self.checker.subprocess, "run", run):
            with self.assertRaisesRegex(RuntimeError, "^node_log_unverified: messages open_inode=None current_inode=None$"):
                self.check()
        self.assertEqual(self.now, 5)
        self.assertEqual(self.delays, [])

    def test_command_timeout_expires_the_check(self):
        def run(cmd, *, timeout, **kwargs):
            self.now += timeout
            raise subprocess.TimeoutExpired(cmd, timeout)

        with patch.object(self.checker.subprocess, "run", run):
            with self.assertRaisesRegex(RuntimeError, "^node_log_unverified: messages open_inode=None current_inode=None$"):
                self.check()
        self.assertEqual(self.now, 5)
        self.assertEqual(self.delays, [])

    def test_only_descriptors_from_the_alloy_process_can_confirm_inode_equality(self):
        # Simulate the Linux procfs view using symlinks to the actual local log files.
        proc = self.host.parent / "proc"
        fds = proc / "7" / "fd"
        fds.mkdir(parents=True)
        (fds.parent / "comm").write_text("alloy\n")
        other_fds = proc / "8" / "fd"
        other_fds.mkdir(parents=True)
        (other_fds.parent / "comm").write_text("other\n")
        bin_dir = self.host.parent / "bin"
        bin_dir.mkdir()
        if sys.platform == "darwin":
            stat = bin_dir / "stat"
            stat.write_text('#!/bin/sh\nexec /usr/bin/stat -L -f "%i" -- "$5"\n')
            stat.chmod(0o700)

        def probe(args):
            shell, flag, script, arg0, proc_dir, log_dir, *files = args
            return self.real_run([shell, flag, script, arg0, str(proc), str(self.host), *files],
                                 env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
                                 capture_output=True, text=True, check=True, timeout=1).stdout

        (fds / "3").symlink_to(self.host / "messages")
        self.rotate("docker.log")
        (fds / "4").symlink_to(self.host / "docker.log.1")
        (other_fds / "3").symlink_to(self.host / "docker.log")
        with patch.object(self, "read_descriptors", probe):
            with self.assertRaisesRegex(RuntimeError, rf"docker\.log open_inode={self.inodes['docker.log']} current_inode="):
                self.check()
            self.now = 0
            (fds / "4").unlink()
            with self.assertRaisesRegex(RuntimeError, r"docker\.log open_inode=None current_inode="):
                self.check()
            self.now = 0
            (fds / "4").symlink_to(self.host / "docker.log")
            self.check()

    def test_cli_json_reports_read_only_sources_and_failure(self):
        args = ["check", "--context", "rancher-desktop", "--json"]
        output = io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(output):
            self.assertEqual(self.checker.main(), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(set(result), {"sources", "error"})
        self.assertIsNone(result["error"])
        self.assertEqual(result["sources"], {
            file: {"open_inode": self.inodes[file], "current_inode": self.inodes[file], "verified": True}
            for file in self.files
        })

        self.rotate("docker.log")
        output = io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(output):
            self.assertEqual(self.checker.main(), 1)
        result = json.loads(output.getvalue())
        self.assertEqual(result["error"], f"node_log_unverified: docker.log open_inode={self.inodes['docker.log']} "
                         f"current_inode={(self.host / 'docker.log').stat().st_ino}")
        self.assertEqual(result["sources"]["docker.log"]["open_inode"], self.inodes["docker.log"])
        self.assertFalse(result["sources"]["docker.log"]["verified"])

    def test_unknown_open_inode_is_null_in_json(self):
        self.inodes["docker.log"] = None
        args = ["check", "--context", "rancher-desktop", "--json"]
        output = io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(output):
            self.assertEqual(self.checker.main(), 1)
        result = json.loads(output.getvalue())
        self.assertIsNone(result["sources"]["docker.log"]["open_inode"])
        self.assertFalse(result["sources"]["docker.log"]["verified"])
        self.assertEqual(result["error"], "node_log_unverified: docker.log open_inode=None "
                         f"current_inode={(self.host / 'docker.log').stat().st_ino}")

    def test_recover_does_not_delete_on_incomplete_observation(self):
        self.rotate("messages", recreate=False)
        args = ["check", "--context", "rancher-desktop", "--recover", "--json"]
        with patch.object(sys, "argv", args), redirect_stdout(io.StringIO()):
            self.assertEqual(self.checker.main(), 1)
        self.assertEqual(self.delete_inputs, [])

    def test_recover_discards_candidate_when_follow_up_observation_times_out(self):
        self.rotate("docker.log")
        old = self.inodes["docker.log"]
        current = (self.host / "docker.log").stat().st_ino

        def run(cmd, *, timeout, **kwargs):
            if self.now == 2 and cmd[5:7] == ["exec", "collector"]:
                self.now += timeout
                raise subprocess.TimeoutExpired(cmd, timeout)
            return self.run_command(cmd, timeout=timeout, **kwargs)

        args = ["check", "--context", "rancher-desktop", "--recover", "--json"]
        output = io.StringIO()
        with patch.object(self.checker.subprocess, "run", run), patch.object(sys, "argv", args), redirect_stdout(output):
            self.assertEqual(self.checker.main(), 1)
        self.assertEqual(self.delete_inputs, [])
        self.assertEqual(self.delays, [2])
        self.assertEqual(self.now, 5)
        result = json.loads(output.getvalue())
        self.assertEqual(result["error"], f"node_log_unverified: docker.log open_inode={old} current_inode={current}")
        self.assertEqual(result["sources"]["docker.log"], {"open_inode": old, "current_inode": current, "verified": False})

    def test_recover_does_not_delete_without_an_open_inode(self):
        self.inodes["docker.log"] = None
        current = (self.host / "docker.log").stat().st_ino
        args = ["check", "--context", "rancher-desktop", "--recover", "--json"]
        output = io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(output):
            self.assertEqual(self.checker.main(), 1)
        self.assertEqual(self.delete_inputs, [])
        result = json.loads(output.getvalue())
        self.assertEqual(result["error"], f"node_log_unverified: docker.log open_inode=None current_inode={current}")
        self.assertEqual(result["sources"]["docker.log"], {"open_inode": None, "current_inode": current, "verified": False})

    def test_cli_rejects_abbreviated_recovery_flag(self):
        self.rotate("docker.log")
        args = ["check", "--context", "rancher-desktop", "--rec"]
        errors = io.StringIO()
        with patch.object(sys, "argv", args), redirect_stderr(errors):
            with self.assertRaises(SystemExit) as exc:
                self.checker.main()
        self.assertEqual(exc.exception.code, 2)
        self.assertIn("unrecognized arguments: --rec", errors.getvalue())
        self.assertEqual(self.commands, [])
        self.assertEqual(self.delete_inputs, [])

    def test_legacy_flags_are_accepted_without_deletion(self):
        args = ["check", "--context", "rancher-desktop", "--restart-stale", "--loki-url", "http://unused"]
        with patch.object(sys, "argv", args), redirect_stdout(io.StringIO()):
            self.assertEqual(self.checker.main(), 0)
        self.assertEqual(self.delete_inputs, [])

    def test_legacy_restart_flag_rejects_stale_inodes_without_deletion(self):
        self.rotate("docker.log")
        old = self.inodes["docker.log"]
        current = (self.host / "docker.log").stat().st_ino
        args = ["check", "--context", "rancher-desktop", "--restart-stale", "--loki-url", "http://unused"]
        errors = io.StringIO()
        with patch.object(sys, "argv", args), redirect_stderr(errors):
            self.assertEqual(self.checker.main(), 1)
        self.assertEqual(self.delete_inputs, [])
        self.assertIn(f"node_log_unverified: docker.log open_inode={old} current_inode={current}", errors.getvalue())

    def test_check_never_deletes_even_with_legacy_restart_flag(self):
        self.rotate("docker.log")
        restarts = ["sentinel"]
        with self.assertRaisesRegex(RuntimeError, "node_log_unverified"):
            self.checker.check("rancher-desktop", "http://unused", True, restarts=restarts)
        self.assertEqual(restarts, ["sentinel"])
        self.assertEqual(self.delete_inputs, [])

    def test_cancelled_check_starts_no_commands(self):
        stop = threading.Event()
        stop.set()
        self.assertIsNone(self.check(stop=stop))
        self.assertEqual(self.commands, [])

    def test_cancellation_during_command_kills_child_and_returns(self):
        stop = threading.Event()

        class RunningProcess:
            killed = False
            exited = False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.exited = True

            def communicate(self, input, timeout):
                stop.set()
                raise subprocess.TimeoutExpired("rdctl", timeout)

            def poll(self):
                return None

            def kill(self):
                self.killed = True

        process = RunningProcess()
        with patch.object(self.checker.subprocess, "Popen", return_value=process) as popen:
            self.assertIsNone(self.check(stop=stop))
        popen.assert_called_once()
        self.assertTrue(process.killed)
        self.assertTrue(process.exited)
        self.assertEqual(self.commands, [])

    def test_recover_waits_for_new_ready_pod_with_read_only_directory_mount(self):
        self.rotate("docker.log")
        old_inode = self.inodes["docker.log"]

        def transition():
            if not self.deleted:
                return
            if self.now == 7:
                self.uid = "pod-new"
                self.ready = False
            elif self.now == 9:
                self.ready = True
                self.mount_valid = False
            elif self.now == 11:
                self.mount_valid = True
                self.container_id = ""
            elif self.now == 13:
                self.container_id = "containerd://alloy-replacement"
                self.inodes["docker.log"] = (self.host / "docker.log").stat().st_ino

        self.on_wait = transition
        args = ["check", "--context", "rancher-desktop", "--recover", "--json"]
        with patch.object(sys, "argv", args), redirect_stdout(io.StringIO()):
            self.assertEqual(self.checker.main(), 0)
        self.assertEqual(len(self.delete_inputs), 1)
        self.assertEqual(self.delete_inputs[0]["preconditions"]["uid"], "pod")
        self.assertNotEqual(old_inode, self.inodes["docker.log"])
        self.assertEqual(self.now, 13)
        # Only the initial check can inspect FDs before the replacement becomes trustworthy.
        self.assertFalse(any(cmd[5:7] == ["exec", "collector"] and 5 <= at < 13
                             for cmd, _, at in self.timed_commands))
        self.assertTrue(any(cmd[5:7] == ["exec", "collector"] and at == 13 and timeout == 5
                            for cmd, timeout, at in self.timed_commands))

    def test_recover_times_out_if_replacement_never_becomes_ready(self):
        self.rotate("docker.log")

        def transition():
            if self.deleted:
                self.uid = "pod-new"
                self.ready = False

        self.on_wait = transition
        args = ["check", "--context", "rancher-desktop", "--recover", "--json"]
        with patch.object(sys, "argv", args), redirect_stdout(io.StringIO()):
            self.assertEqual(self.checker.main(), 1)
        self.assertEqual(len(self.delete_inputs), 1)
        self.assertFalse(any(cmd[5:7] == ["exec", "collector"] and at >= 5
                             for cmd, _, at in self.timed_commands))

    def test_recover_failed_uid_precondition_does_not_retry_delete(self):
        self.rotate("docker.log")
        original = self.kubectl
        attempted = []

        def kubectl(args, input=None):
            if args[:2] == ["delete", "--raw"]:
                attempted.append(json.loads(input))
                raise subprocess.CalledProcessError(1, args, stderr="UID precondition failed")
            return original(args, input=input)

        args = ["check", "--context", "rancher-desktop", "--recover", "--json"]
        with patch.object(self, "kubectl", side_effect=kubectl), \
                patch.object(sys, "argv", args), redirect_stdout(io.StringIO()):
            self.assertEqual(self.checker.main(), 1)
        self.assertEqual(len(attempted), 1)
        self.assertEqual(attempted[0]["preconditions"], {"uid": "pod"})

    def test_recover_does_not_delete_when_template_mount_is_not_read_only(self):
        self.template_valid = False
        self.rotate("docker.log")
        args = ["check", "--context", "rancher-desktop", "--recover", "--json"]
        with patch.object(sys, "argv", args), redirect_stdout(io.StringIO()):
            self.assertEqual(self.checker.main(), 1)
        self.assertEqual(self.delete_inputs, [])

    def test_recover_does_not_delete_an_unowned_collector(self):
        self.rotate("docker.log")
        collector = self.collector()
        collector["metadata"]["ownerReferences"][0]["uid"] = "another-daemonset"
        args = ["check", "--context", "rancher-desktop", "--recover", "--json"]
        with patch.object(self, "collector", return_value=collector), \
                patch.object(sys, "argv", args), redirect_stdout(io.StringIO()):
            self.assertEqual(self.checker.main(), 1)
        self.assertEqual(self.delete_inputs, [])

    def test_recover_does_not_delete_healthy_collector(self):
        args = ["check", "--context", "rancher-desktop", "--recover", "--json"]
        with patch.object(sys, "argv", args), redirect_stdout(io.StringIO()):
            self.assertEqual(self.checker.main(), 0)
        self.assertEqual(self.delete_inputs, [])

    def test_refuses_to_compare_the_vm_with_a_different_cluster(self):
        with self.assertRaisesRegex(ValueError, "require the rancher-desktop context"):
            self.checker.check("another-context", "http://unused", False)
        self.assertEqual(self.commands, [])


class GrafanaProvisioningTest(unittest.TestCase):
    def test_datasources_provisioned_with_fixed_uids(self):
        sources = provisioned_datasources()
        self.assertEqual(set(sources), {"prometheus", "loki"})
        self.assertEqual(sources["prometheus"]["type"], "prometheus")
        self.assertEqual(sources["loki"]["type"], "loki")
        self.assertEqual(sources["loki"]["url"], "http://loki.liveprobe-observability.svc:3100")
        for source in sources.values():
            self.assertNotIn("secureJsonData", source)
            self.assertNotIn("basicAuthPassword", source)

    def test_dashboard_panels_and_queries(self):
        dash = dashboard()
        self.assertEqual(dash["uid"], "liveprobe-overview")
        panels = {p["title"]: p for p in dash["panels"]}
        required = {
            "Scrape targets": ("prometheus", "up{"),
            "Target container restarts": ("prometheus", "kube_pod_container_status_restarts_total{namespace=\"liveprobe-target\"}"),
            "Target Pod logs": ("loki", "{namespace=\"liveprobe-target\",app=~\"order|inventory\"}"),
        }
        for title, (uid, expr) in required.items():
            with self.subTest(panel=title):
                self.assertIn(title, panels)
                self.assertEqual(panels[title]["datasource"]["uid"], uid)
                self.assertTrue(any(expr in t["expr"] for t in panels[title]["targets"]))
        self.assertEqual(len({p["id"] for p in dash["panels"]}), len(dash["panels"]))

    def test_every_datasource_reference_is_provisioned(self):
        sources = provisioned_datasources()
        refs = []

        def walk(node):
            if isinstance(node, dict):
                if isinstance(node.get("datasource"), dict):
                    refs.append(node["datasource"])
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(dashboard())
        self.assertTrue(refs)
        for ref in refs:
            self.assertIn(ref["uid"], sources)
            self.assertEqual(ref["type"], sources[ref["uid"]]["type"])

    def test_dashboard_provider_and_mounts(self):
        data = configmap(GRAFANA, "grafana-dashboards")
        provider = yaml.safe_load(data["dashboards.yaml"])["providers"][0]
        self.assertEqual((provider["type"], provider["allowUiUpdates"], provider["disableDeletion"]), ("file", False, True))
        spec = workload(GRAFANA, "grafana")["spec"]["template"]["spec"]
        mounts = {m["name"]: m["mountPath"] for m in spec["containers"][0]["volumeMounts"]}
        vols = {v["name"]: v for v in spec["volumes"]}
        self.assertEqual(mounts["datasources"], "/etc/grafana/provisioning/datasources")
        self.assertEqual(mounts["dashboard-provider"], "/etc/grafana/provisioning/dashboards")
        self.assertEqual(mounts["dashboard-files"], provider["options"]["path"])
        self.assertEqual(vols["datasources"]["configMap"]["name"], "grafana-datasources")
        self.assertEqual([i["key"] for i in vols["dashboard-provider"]["configMap"]["items"]], ["dashboards.yaml"])
        self.assertEqual([i["key"] for i in vols["dashboard-files"]["configMap"]["items"]], ["liveprobe.json"])

    def test_no_embedded_credentials(self):
        text = GRAFANA.read_text()
        self.assertNotIn("kind: Secret", text)
        env = workload(GRAFANA, "grafana")["spec"]["template"]["spec"]["containers"][0]["env"]
        for item in env:
            if re.search(r"(?i)(PASSWORD|ADMIN_USER|TOKEN|SECRET|API_KEY)$", item["name"]):
                self.assertIn("secretKeyRef", item.get("valueFrom", {}), item["name"])
                self.assertNotIn("value", item)


class ComponentBuildTest(unittest.TestCase):
    def test_kustomize_build_contains_log_objects_and_only_grafana_data(self):
        tool = shutil.which("kustomize")
        cmd = [tool, "build"] if tool else ["kubectl", "kustomize"]
        rendered = subprocess.run([*cmd, str(ROOT)], capture_output=True, text=True, timeout=60, check=True).stdout
        names = {(d["kind"], d["metadata"]["name"]) for d in yaml.safe_load_all(rendered) if d}
        for expected in [("ConfigMap", "alloy-config"), ("Deployment", "alloy"), ("DaemonSet", "alloy-node"),
                         ("ConfigMap", "loki-config"),
                         ("PersistentVolumeClaim", "loki-data"), ("Deployment", "loki"), ("Service", "loki"),
                         ("PersistentVolumeClaim", "grafana-data")]:
            self.assertIn(expected, names)
        # LP-OBS-20261114: the retired Grafana runtime must not come back through the observability unit.
        self.assertEqual({n for n in names if "grafana" in n[1]}, {("PersistentVolumeClaim", "grafana-data")})


if __name__ == "__main__":
    unittest.main()
