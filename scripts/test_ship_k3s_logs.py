import importlib.util
import io
import json
import os
import plistlib
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

from scripts.redaction_probe_fixtures import (
    CASES, CONTROLS, DIGEST_CONTROLS, LONG_LINE_BYTES, ORDINARY_LOGS,
    SPLIT_PEM_FRAGMENTS, SPLIT_PEM_MASKED_RECORDS, SPLIT_PEM_RECORDS,
)


spec = importlib.util.spec_from_file_location("ship_k3s_logs", Path(__file__).with_name("ship-k3s-logs.py"))
shipper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(shipper)
URL = "http://127.0.0.1:13100/loki/api/v1/push"


def epoch_ns(iso):
    elapsed = datetime.fromisoformat(iso) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return elapsed // timedelta(microseconds=1) * 1_000


class K3sShipperTest(unittest.TestCase):
    def test_joined_cni_json_and_kubelet_have_independent_timestamps(self):
        json_record = '{ "level":"info", "msg":"CNI bridge configured" }'
        klog = ('E1203 15:38:09.761358 1234 kuberuntime_sandbox.go:72] '
                '"Failed to create pod sandbox" containerID="fixture"')
        now = epoch_ns("2026-12-03T15:39:00Z")
        for prefix, separator in (("", ""), ("  ", "  ")):
            with self.subTest(prefix=prefix, separator=separator):
                physical = prefix + json_record + separator + klog + "\n"
                entries, offset = shipper.read_batch(io.BytesIO(physical.encode()), 0, now,
                                                     klog_timezone=timezone.utc)
                self.assertEqual(entries, [[str(now), json_record, False],
                                           [str(epoch_ns("2026-12-03T15:38:09.761358Z")), klog, True]])
                self.assertEqual(offset, len(physical.encode()))

    def test_split_fallback_timestamps_preserve_order(self):
        now = epoch_ns("2026-12-03T15:39:00Z")
        invalid_date = 'E0230 15:38:09.1 12 kubelet.go:125] invalid date'
        data = ('WARN before\n{}' + invalid_date + '\nWARN after\n').encode()
        entries, _ = shipper.read_batch(io.BytesIO(data), 0, now, klog_timezone=timezone.utc)
        self.assertEqual([entry[0] for entry in entries], [str(now + i) for i in range(4)])

    def test_each_split_record_is_redacted_and_checked_for_age(self):
        now = epoch_ns('2026-12-06T15:39:00Z')
        old = 'E1203 15:38:09.1 12 kubelet.go:125] password=old-secret'
        data = ('{"password":"json-secret","msg":"CNI"}' + old + '\n').encode()
        entries, _ = shipper.read_batch(io.BytesIO(data), 0, now, klog_timezone=timezone.utc)
        self.assertEqual(len(entries), 1)
        self.assertEqual(json.loads(entries[0][1]), {'password': '[REDACTED]', 'msg': 'CNI'})

    def test_framing_leaves_non_matching_and_malformed_lines_unchanged(self):
        header = "E1203 15:38:09.761358 12 kubelet.go:125] error"
        lines = [
            'I1203 15:38:09.761358 12 kubelet.go:125] message="' + header + '"',
            '{"message": "' + header + '"} non-klog',
            '{"message":"ok"} non-klog ' + header,
            '{"message": "incomplete ' + header,
            '{"message": invalid} ' + header,
            '{"message": "ok"} E1203 15:38:09.761358 12 kubelet.go:not-a-line] error',
        ]
        now = epoch_ns("2026-12-03T15:39:00Z")
        for line in lines:
            with self.subTest(line=line):
                entries, offset = shipper.read_batch(io.BytesIO((line + "\n").encode()), 0, now,
                                                     klog_timezone=timezone.utc)
                self.assertEqual([entry[1] for entry in entries], [line])
                self.assertEqual(offset, len((line + "\n").encode()))

    def test_framing_splits_only_once_and_cursor_tracks_physical_line(self):
        first = '{"message":"CNI"}'
        header = "I1203 15:38:09.761358 12 bridge.go:42] "
        second_header = "E1203 15:38:10.000001 13 kubelet.go:125] error"
        physical = first + header + second_header + "\n"
        data = (physical + "WARN next\n").encode()
        now = epoch_ns("2026-12-03T15:39:00Z")
        with patch.object(shipper, "BATCH_LINES", 1):
            handle = io.BytesIO(data)
            entries, offset = shipper.read_batch(handle, 0, now, klog_timezone=timezone.utc)
            self.assertEqual([entry[1] for entry in entries], [first, header + second_header])
            self.assertEqual(offset, len(physical.encode()))
            entries, end = shipper.read_batch(handle, offset, now, klog_timezone=timezone.utc)
            self.assertEqual([entry[1] for entry in entries], ["WARN next"])
            self.assertEqual(end, len(data))

    def test_framing_remains_bounded_and_handles_decoder_errors(self):
        # A nearly matching suffix should not trigger repeated scans of the line.
        line = '{}' + 'I1203 15:38:09.123456 ' + '9' * (shipper.LINE_BYTES - 40) + ' invalid'
        started = time.monotonic()
        self.assertEqual(shipper.split_source_records(line), [line])
        self.assertLess(time.monotonic() - started, 2.0)
        deep = '[' * 20000 + 'invalid' + ']' * 20000
        self.assertEqual(shipper.split_source_records(deep), [deep])

    def test_framing_rejects_non_json_constants(self):
        header = 'E1203 15:38:09.1 1 a.go:1] error'
        for value in ('NaN', 'Infinity', '-Infinity', '[NaN]', '{"value":Infinity}'):
            with self.subTest(value=value):
                line = value + header
                self.assertEqual(shipper.split_source_records(line), [line])

    def test_framing_accepts_large_json_integer_without_conversion(self):
        header = 'E1203 15:38:09.1 1 a.go:1] error'
        value = '1' * (shipper.LINE_BYTES - len(header) - 2)
        line = value + ' ' + header
        self.assertLess(len((line + '\n').encode()), shipper.LINE_BYTES + 1)
        started = time.monotonic()
        self.assertEqual(shipper.split_source_records(line), [value, header])
        self.assertLess(time.monotonic() - started, 2.0)

    def test_framing_accepts_json_values_and_ignores_header_inside_string(self):
        header = 'E1203 15:38:09.1 1 a.go:1] error'
        for value in ('true', '42', '[1, 2]', json.dumps('quoted ' + header)):
            with self.subTest(value=value):
                self.assertEqual(shipper.split_source_records(' \t' + value + '\t' + header),
                                 [value, header])

    def test_joined_oversized_physical_line_remains_bounded(self):
        physical = '{}' + 'I1203 15:38:09.1 1 a.go:1] ' + 'x' * shipper.LINE_BYTES + '\n'
        data = (physical + 'WARN next\n').encode()
        entries, offset = shipper.read_batch(io.BytesIO(data), 0, epoch_ns("2026-12-03T15:39:00Z"))
        self.assertEqual([entry[1] for entry in entries], ['WARN next'])
        self.assertEqual(offset, len(data))

    def test_kst_klog_is_accepted_with_host_timezone(self):
        line = "E1204 00:38:09.761358 12 kubelet.go:125] fixture error"
        expected = epoch_ns("2026-12-03T15:38:09.761358Z")
        now = expected + 70 * 10**9
        self.addCleanup(time.tzset)
        with patch.dict(os.environ, {"TZ": "Asia/Seoul"}):
            time.tzset()
            entries, offset = shipper.read_batch(io.BytesIO((line + "\n").encode()), 0, now)
        self.assertEqual(entries, [[str(expected), line, True]])
        self.assertEqual(offset, len(line) + 1)

    def test_klog_is_accepted_with_explicit_utc_timezone(self):
        line = "E1203 15:38:09.761358 12 kubelet.go:125] fixture error"
        expected = epoch_ns("2026-12-03T15:38:09.761358Z")
        entries, _ = shipper.read_batch(io.BytesIO((line + "\n").encode()), 0,
                                       expected + 70 * 10**9, klog_timezone=ZoneInfo("UTC"))
        self.assertEqual(entries, [[str(expected), line, True]])

    def test_klog_infers_previous_year_at_local_new_year(self):
        line = "E1231 23:59:00.000001 12 kubelet.go:125] fixture error"
        now = epoch_ns("2026-01-01T00:00:10+09:00")
        expected = epoch_ns("2025-12-31T23:59:00.000001+09:00")
        entries, _ = shipper.read_batch(io.BytesIO((line + "\n").encode()), 0, now,
                                       klog_timezone=ZoneInfo("Asia/Seoul"))
        self.assertEqual(entries, [[str(expected), line, True]])

    def test_klog_infers_next_year_within_future_tolerance(self):
        for name, offset in (("UTC", "+00:00"), ("Asia/Seoul", "+09:00")):
            with self.subTest(zone=name):
                line = "E0101 00:00:00.000000 12 kubelet.go:125] fixture error"
                expected = epoch_ns("2027-01-01T00:00:00" + offset)
                zone = ZoneInfo(name)
                for seconds_early in (30, 60):
                    now = expected - seconds_early * 10**9
                    entries, _ = shipper.read_batch(io.BytesIO((line + "\n").encode()), 0, now,
                                                   klog_timezone=zone)
                    self.assertEqual(entries, [[str(expected), line, True]])
                entries, _ = shipper.read_batch(io.BytesIO((line + "\n").encode()), 0,
                                               expected - 60 * 10**9 - 1, klog_timezone=zone)
                self.assertEqual(entries, [])

    def test_klog_older_than_48_hours_is_dropped(self):
        line = "E1204 00:38:09.761358 12 kubelet.go:125] fixture error"
        expected = epoch_ns("2026-12-03T15:38:09.761358Z")
        zone = ZoneInfo("Asia/Seoul")
        now = expected + 48 * 3600 * 10**9
        entries, _ = shipper.read_batch(io.BytesIO((line + "\n").encode()), 0, now - 1,
                                       klog_timezone=zone)
        self.assertEqual(entries, [[str(expected), line, True]])
        for late in (now, now + 1):
            entries, _ = shipper.read_batch(io.BytesIO((line + "\n").encode()), 0, late,
                                           klog_timezone=zone)
            self.assertEqual(entries, [])

    def test_ambiguous_klog_uses_closest_eligible_dst_instant(self):
        line = "E1101 01:30:00.000001 12 kubelet.go:125] fixture error"
        zone = ZoneInfo("America/New_York")
        for now_iso, expected_iso in (
            ("2026-11-01T05:31:00Z", "2026-11-01T05:30:00.000001Z"),
            ("2026-11-01T06:31:00Z", "2026-11-01T06:30:00.000001Z"),
        ):
            with self.subTest(now=now_iso):
                self.assertEqual(shipper.stamp_for(line, epoch_ns(now_iso), klog_timezone=zone),
                                 (epoch_ns(expected_iso), False))

    def test_ships_ambiguous_klog_after_preceding_line_at_future_limit(self):
        preceding = "WARN preceding diagnostic"
        line = "E1101 01:30:00.000000 12 kubelet.go:125] fixture error"
        now = epoch_ns("2026-11-01T06:29:00Z") - 1
        expected = epoch_ns("2026-11-01T05:30:00Z")
        with TemporaryDirectory() as directory:
            path = Path(directory)
            log, state = path / "k3s.log", path / "offset.json"
            log.write_text(f"{preceding}\n{line}\n")
            with (patch.object(shipper.time, "time_ns", return_value=now),
                  patch.object(shipper, "push") as push):
                shipper.ship(log, state, URL, klog_timezone=ZoneInfo("America/New_York"))
            push.assert_called_once_with(URL, [[str(now), preceding, False], [str(expected), line, False]])
            self.assertEqual(json.loads(state.read_text())["offset"], log.stat().st_size)

    def test_invalid_klog_date_falls_back_to_ingestion_time(self):
        now = epoch_ns("2026-03-01T12:00:00Z")
        line = "E0230 10:00:00.000000 12 kubelet.go:125] fixture error"
        self.assertEqual(shipper.stamp_for(line, now, klog_timezone=timezone.utc), (now, False))

    def test_nonexistent_klog_dst_time_keeps_unverified_operational_stamp(self):
        line = "E0308 02:30:00.000001 12 kubelet.go:125] fixture error"
        now = epoch_ns("2026-03-08T08:00:00Z")
        zone = ZoneInfo("America/New_York")
        expected = epoch_ns("2026-03-08T07:30:00.000001Z")
        entries, _ = shipper.read_batch(io.BytesIO((line + "\n").encode()), 0, now, klog_timezone=zone)
        self.assertEqual(entries, [[str(expected), line, False]])

    def test_klog_timezone_option_reaches_loki(self):
        line = "E0701 20:00:00.761358 12 kubelet.go:125] fixture error"
        expected = epoch_ns("2026-07-02T00:00:00.761358Z")
        with TemporaryDirectory() as directory:
            path = Path(directory)
            log, state = path / "k3s.log", path / "offset.json"
            log.write_text(line + "\n")
            argv = ["ship-k3s-logs.py", "--log", str(log), "--state", str(state),
                    "--klog-timezone", "America/New_York"]
            with (patch.object(shipper.sys, "argv", argv),
                  patch.object(shipper.time, "time_ns", return_value=expected + 70 * 10**9),
                  patch.object(shipper.urllib.request, "build_opener") as opener):
                opener.return_value.open.return_value.__enter__.return_value.status = 204
                self.assertEqual(shipper.main(), 0)
                request = opener.return_value.open.call_args.args[0]
        self.assertEqual(json.loads(request.data)["streams"], [{
            "stream": {"source": "k3s", "original_time_parsed": "true"},
            "values": [[str(expected), line]],
        }])

    def test_launch_agent_retains_explicit_klog_timezone(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            argv = ["ship-k3s-logs.py", "--install-launch-agent", "--state", str(path / "offset.json"),
                    "--loki", "HTTP://LOCALHOST:13100/", "--klog-timezone", "Asia/Seoul"]
            with (patch.object(shipper.Path, "home", return_value=path),
                  patch.object(shipper.sys, "argv", argv), patch("builtins.print")):
                self.assertEqual(shipper.main(), 0)
            plist = path / "Library" / "LaunchAgents" / (shipper.LABEL + ".plist")
            self.assertEqual(plistlib.loads(plist.read_bytes())["ProgramArguments"][-4:],
                             ["--loki", "http://localhost:13100", "--klog-timezone", "Asia/Seoul"])

    def test_launch_agent_rejects_loki_port_with_leading_zero(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            argv = ["ship-k3s-logs.py", "--install-launch-agent", "--state", str(path / "offset.json"),
                    "--loki", "http://127.0.0.1:013100"]
            with (patch.object(shipper.Path, "home", return_value=path), patch.object(shipper.sys, "argv", argv),
                  patch.object(shipper.sys, "stderr", io.StringIO()), self.assertRaises(SystemExit) as failure):
                shipper.main()
            self.assertEqual(failure.exception.code, 2)
            self.assertFalse((path / "Library" / "LaunchAgents" / (shipper.LABEL + ".plist")).exists())

    def test_ordinary_corpus_survives_serialized_push_body(self):
        records = [record for _, record in ORDINARY_LOGS + DIGEST_CONTROLS]
        with TemporaryDirectory() as directory:
            path = Path(directory)
            log, state = path / "k3s.log", path / "offset.json"
            log.write_text("\n".join(records) + "\n")
            with patch.object(shipper.urllib.request, "build_opener") as opener:
                opener.return_value.open.return_value.__enter__.return_value.status = 204
                shipper.ship(log, state, URL)
                body = opener.return_value.open.call_args.args[0].data
        pushed = [line for stream in json.loads(body)["streams"] for _, line in stream["values"]]
        self.assertEqual(pushed, records)

    def test_synthetic_probes_in_serialized_push_body(self):
        self.assertLess(LONG_LINE_BYTES, shipper.LINE_BYTES)
        records = [record for _, record, _ in CASES] + list(CONTROLS)
        with TemporaryDirectory() as directory:
            path = Path(directory)
            log, state = path / "k3s.log", path / "offset.json"
            log.write_text("\n".join(records) + "\n")
            with patch.object(shipper.urllib.request, "build_opener") as opener:
                opener.return_value.open.return_value.__enter__.return_value.status = 204
                shipper.ship(log, state, URL)
                body = opener.return_value.open.call_args.args[0].data.decode()
        for label, _, fragments in CASES:
            for fragment in fragments:
                with self.subTest(label=label, fragment=fragment):
                    self.assertTrue(fragment not in body, f"{label}: leaked {fragment}")
        pushed = [line for stream in json.loads(body)["streams"] for _, line in stream["values"]]
        self.assertIn(CONTROLS[0], pushed)
        self.assertIn(CONTROLS[2], pushed)
        self.assertIn(json.loads(CONTROLS[1]), [json.loads(line) for line in pushed if line.startswith("{")])

    def test_split_pem_material_is_masked_in_serialized_push(self):
        begin, end = "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----"
        credential = "WARN password=fixture-collector-secret retained"
        records = [begin, *SPLIT_PEM_RECORDS, end, credential,
                   *(record for _, record in DIGEST_CONTROLS)]
        expected = [*SPLIT_PEM_MASKED_RECORDS, "WARN password=[REDACTED] retained",
                    *(record for _, record in DIGEST_CONTROLS)]
        with TemporaryDirectory() as directory:
            path = Path(directory)
            log, state = path / "k3s.log", path / "offset.json"
            log.write_text("\n".join(records) + "\n")
            with patch.object(shipper.urllib.request, "build_opener") as opener:
                opener.return_value.open.return_value.__enter__.return_value.status = 204
                shipper.ship(log, state, URL)
                body = opener.return_value.open.call_args.args[0].data.decode()
        pushed = [line for stream in json.loads(body)["streams"] for _, line in stream["values"]]
        self.assertEqual(pushed, expected)
        for fragment in (*SPLIT_PEM_FRAGMENTS, begin, end, "fixture-collector-secret"):
            self.assertNotIn(fragment, body)

    def test_redacts_and_resumes_only_after_successful_push(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            log, state = path / "k3s.log", path / "offset.json"
            log.write_text("WARN port unavailable password=fixture-secret\npartial")
            with patch.object(shipper, "push", side_effect=OSError("unavailable")):
                with self.assertRaises(OSError):
                    shipper.ship(log, state, URL)
                self.assertFalse(state.exists())
            with patch.object(shipper, "push") as push:
                shipper.ship(log, state, URL)
                self.assertEqual(push.call_args.args[1][0][1], "WARN port unavailable password=[REDACTED]")
                self.assertEqual(json.loads(state.read_text())["offset"], len(log.read_bytes()) - len(b"partial"))
                shipper.ship(log, state, URL)
                self.assertEqual(push.call_count, 1)
                with log.open("a") as handle:
                    handle.write(" continued\n")
                shipper.ship(log, state, URL)
                self.assertEqual(push.call_args.args[1][0][1], "partial continued")

    def test_drains_rotation_and_masks_multiline_keys_across_polls(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            log, state = path / "k3s.log", path / "offset.json"
            log.write_text("first\n")
            with patch.object(shipper, "push") as push:
                shipper.ship(log, state, URL)
                with log.open("a") as handle:
                    handle.write("last from previous file\n")
                log.rename(path / "k3s.log.1")
                log.write_text("new -----BEGIN PRIVATE KEY-----\nAbCdEfGhIjKlMnO1PqRsTu2V\n")
                shipper.ship(log, state, URL)
                self.assertEqual(push.call_args.args[1][0][1], "last from previous file")
                shipper.ship(log, state, URL)
                # The marker is dropped, while the body record is retained with its material masked.
                self.assertEqual(push.call_count, 3)
                self.assertEqual([row[1] for row in push.call_args.args[1]], ["[REDACTED_KEY_MATERIAL]"])
                with log.open("a") as handle:
                    handle.write("QrStUvWxYz012345AbCdEf67\n-----END PRIVATE KEY-----\nnext log\n")
                shipper.ship(log, state, URL)
                self.assertEqual([row[1] for row in push.call_args.args[1]], ["[REDACTED_KEY_MATERIAL]", "next log"])

    def test_loki_push_masks_wrapped_key_material_and_complete_escaped_values(self):
        now = epoch_ns("2026-12-02T13:32:00Z")
        key = "AbC1" * 6
        stamp = "I1202 13:31:42.123456 12 server.go:58] "
        double = json.dumps({"nested": {"password": 'first"synthetic-double-tail', "ok": True}})
        single = r"WARN password='first\'synthetic-single-tail' healthy"
        malformed = r'WARN password="first\"synthetic-ambiguous-tail'
        payload = "\n".join((key, stamp + key, json.dumps({"message": stamp + key}),
                             stamp + json.dumps({"log": key}), "-----END CERTIFICATE-----",
                             stamp + json.dumps({"message": double}), json.dumps({"log": single}),
                             json.dumps({"message": malformed}), ""))
        entries, _ = shipper.read_batch(io.BytesIO(payload.encode()), 0, now, klog_timezone=timezone.utc)
        with patch.object(shipper.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value.status = 204
            shipper.push(URL, entries)
            request = opener.return_value.open.call_args.args[0]
        streams = json.loads(request.data)["streams"]
        by_parsed = {stream["stream"]["original_time_parsed"]: [line for _, line in stream["values"]]
                     for stream in streams}
        bare, wrapped, plain, malformed = by_parsed["false"]
        stamped, stamped_wrapped, structured = by_parsed["true"]
        self.assertEqual(bare, "[REDACTED_KEY_MATERIAL]")
        self.assertEqual(stamped, stamp + "[REDACTED_KEY_MATERIAL]")
        self.assertEqual(json.loads(wrapped), {"message": stamp + "[REDACTED_KEY_MATERIAL]"})
        self.assertEqual(json.loads(stamped_wrapped.removeprefix(stamp)), {"log": "[REDACTED_KEY_MATERIAL]"})
        self.assertEqual(json.loads(json.loads(structured.removeprefix(stamp))["message"]),
                         {"nested": {"password": "[REDACTED]", "ok": True}})
        self.assertEqual(json.loads(plain)["log"], "WARN password='[REDACTED]' healthy")
        self.assertEqual(json.loads(malformed), {"message": "WARN password=[REDACTED]"})

    def test_loki_push_masks_every_cookie_value_including_ambiguous_headers(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            log, state = path / "k3s.log", path / "offset.json"
            wrapped = json.dumps({"message": "WARN Set-Cookie: sid=synthetic-three; Path=/; sig=synthetic-four"})
            ambiguous = json.dumps({"message": 'ERROR Cookie: "unclosed; sid=synthetic-tail'})
            log.write_text("WARN Cookie: theme=synthetic-one; sid=synthetic-two\n"
                           f"{wrapped}\n{ambiguous}\nWARN retained diagnostic\n")
            with patch.object(shipper.urllib.request, "build_opener") as opener:
                opener.return_value.open.return_value.__enter__.return_value.status = 204
                shipper.ship(log, state, URL)
                request = opener.return_value.open.call_args.args[0]
        stream, = json.loads(request.data)["streams"]
        plain, wrapped, malformed, diagnostic = [line for _, line in stream["values"]]
        self.assertEqual(plain, "WARN Cookie: [REDACTED]")
        self.assertEqual(json.loads(wrapped), {"message": "WARN Set-Cookie: [REDACTED]"})
        self.assertEqual(json.loads(malformed), {"message": "ERROR Cookie: [REDACTED]"})
        self.assertEqual(diagnostic, "WARN retained diagnostic")

    def test_endpoint_only_allows_loopback(self):
        self.assertEqual(shipper.endpoint("http://127.0.0.1:13100"), URL)
        self.assertEqual(shipper.endpoint("http://[::1]:65535/"), "http://[::1]:65535/loki/api/v1/push")
        for value in ("https://localhost:13100", "http://192.0.2.1:13100", "http://localhost:13100/wrong",
                      "http://localhost:0", "http://localhost:65536", "http://localhost:03100",
                      "http://@localhost:13100", "http://localhost:13100?", "http://localhost:13100#",
                      "\thttp://localhost:13100"):
            with self.subTest(value=value), self.assertRaises(shipper.argparse.ArgumentTypeError):
                shipper.endpoint(value)

    def test_oversized_pem_marker_crosses_batch_and_line_limits(self):
        now = int(datetime(2026, 12, 2, 13, 32).timestamp()) * 10**9
        with (TemporaryDirectory() as directory, patch.object(shipper, "BATCH_LINES", 1),
              patch.object(shipper.time, "time_ns", return_value=now)):
            path = Path(directory)
            log, state = path / "k3s.log", path / "offset.json"
            # Split the opening marker itself across a read and a persisted cursor.
            log.write_text("x" * (shipper.LINE_BYTES - 8) + "-----BEGIN PRIVATE KEY-----\n"
                           "I1202 13:31:42.123456 12 server.go:58] AbCdEfGhIjKlMnO1PqRsTu2V\n"
                           "-----END PRIVATE KEY-----\nWARN healthy suffix\n")
            with patch.object(shipper, "push") as push:
                shipper.ship(log, state, URL)
                shipper.ship(log, state, URL)
                self.assertGreater(json.loads(state.read_text())["offset"], shipper.LINE_BYTES)
                shipper.ship(log, state, URL)
                shipper.ship(log, state, URL)
                self.assertEqual([line for _, line, _ in push.call_args.args[1]],
                                 ["I1202 13:31:42.123456 12 server.go:58] [REDACTED_KEY_MATERIAL]"])
                shipper.ship(log, state, URL)
                self.assertEqual([line for _, line, _ in push.call_args.args[1]], ["WARN healthy suffix"])

    def test_oversized_record_does_not_quarantine_following_diagnostic(self):
        with TemporaryDirectory() as directory, patch.object(shipper, "BATCH_LINES", 1):
            path = Path(directory)
            log, state = path / "k3s.log", path / "offset.json"
            log.write_text("-----BEGIN " + "A" * shipper.LINE_BYTES + "\n"
                           "ERROR independent diagnostic\n-----END PRIVATE KEY-----\nWARN available\n")
            with patch.object(shipper, "push") as push:
                shipper.ship(log, state, URL)
                shipper.ship(log, state, URL)
                push.assert_not_called()
                shipper.ship(log, state, URL)
                self.assertEqual(push.call_args.args[1][0][1], "ERROR independent diagnostic")
                shipper.ship(log, state, URL)
                shipper.ship(log, state, URL)
                self.assertEqual(push.call_args.args[1][0][1], "WARN available")

    def test_initial_backfill_masks_orphaned_key_material_in_bounded_tail(self):
        with TemporaryDirectory() as directory, patch.object(shipper, "READ_BYTES", 70):
            path = Path(directory)
            log, state = path / "k3s.log", path / "offset.json"
            log.write_text("start -----BEGIN PRIVATE KEY-----\n" + ("padding-body\n" * 20)
                           + "AbCdEfGhIjKlMnO1PqRsTu2V\n-----END PRIVATE KEY-----\nWARN ready suffix\n")
            with patch.object(shipper, "push") as push:
                for _ in range(10):
                    shipper.ship(log, state, URL)
                push.assert_called_once()
                self.assertEqual([line for _, line, _ in push.call_args.args[1]],
                                 ["[REDACTED_KEY_MATERIAL]", "WARN ready suffix"])

    def test_legacy_cursor_masks_key_material_without_replaying_emitted_records(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            log, state = path / "k3s.log", path / "offset.json"
            previous = "WARN previously emitted\n" + "x" * shipper.LINE_BYTES + "-----BEGIN PRIVATE KEY-----\n"
            log.write_text(previous + "AbCdEfGhIjKlMnO1PqRsTu2V\n-----END PRIVATE KEY-----\nWARN ready suffix\n")
            offset = len(previous.encode())
            with log.open("rb") as handle:
                state.write_text(json.dumps({"file": shipper.identity(log.stat()), "offset": offset,
                                             "in_pem": False, "checkpoint": shipper.checkpoint(handle, offset)}))
            with patch.object(shipper, "push") as push:
                shipper.ship(log, state, URL)
                push.assert_called_once()
                self.assertEqual([line for _, line, _ in push.call_args.args[1]],
                                 ["[REDACTED_KEY_MATERIAL]", "WARN ready suffix"])

    def test_loki_keeps_original_stream_labels_for_parsed_and_unparsed_timestamps(self):
        now = epoch_ns("2026-12-03T15:38:10Z")
        dated = "2026-12-04T00:38:09.761358123+09:00 WARN current pod=fixture-0"
        late = "2020-12-01T01:02:03 WARN late pod=fixture-0"
        inferred = "I1203 15:38:09.000001 WARN klog"
        entries, _ = shipper.read_batch(io.BytesIO(
            f"{dated}\n{late}\n{inferred}\n".encode()), 0, now, klog_timezone=timezone.utc)
        with patch.object(shipper.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value.status = 204
            shipper.push(URL, entries)
            request = opener.return_value.open.call_args.args[0]
        self.assertEqual(json.loads(request.data)["streams"], [
            {"stream": {"source": "k3s", "original_time_parsed": "true"}, "values": [
                [str(epoch_ns("2026-12-03T15:38:09.761358Z") + 123), dated],
                [str(epoch_ns("2026-12-03T15:38:09.000001Z")), inferred],
            ]},
            {"stream": {"source": "k3s", "original_time_parsed": "false"}, "values": [[str(now + 1), late]]},
        ])

    def test_copy_truncate_and_launch_agent_configuration(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            log, state = path / "k3s.log", path / "offset.json"
            log.write_text("previous\n")
            with patch.object(shipper, "push") as push:
                shipper.ship(log, state, URL)
                log.write_text("copy truncated and then grew\n")
                shipper.ship(log, state, URL)
                self.assertEqual(push.call_args.args[1][0][1], "copy truncated and then grew")
            argv = ["ship-k3s-logs.py", "--log", str(log), "--state", str(state), "--install-launch-agent"]
            with (patch.object(shipper.Path, "home", return_value=path),
                  patch.object(shipper.sys, "argv", argv), patch("builtins.print")):
                self.assertEqual(shipper.main(), 0)
            with (path / "Library" / "LaunchAgents" / (shipper.LABEL + ".plist")).open("rb") as handle:
                agent = plistlib.load(handle)
            self.assertEqual(agent["ProgramArguments"][-1], "http://127.0.0.1:13100")
            self.assertNotIn("--klog-timezone", agent["ProgramArguments"])
            self.assertTrue(agent["RunAtLoad"])


if __name__ == "__main__":
    unittest.main()
