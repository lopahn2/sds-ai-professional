"""The latest log window gets its own citations and a verdict based on source times."""
import pytest

from test_rr_e_source_recurrence import FaultHTTP, NEW, recollect


@pytest.mark.parametrize(("after", "expected"), [
    ("2030-03-17T17:46:41Z", "not_determined"),
    (NEW, "fault_observed"),
], ids=["legacy-reread", "post-ready-error"])
def test_stage_verdict_for_log_previously_collected_without_attempt_header(tmp_path, monkeypatch, after, expected):
    before = "2030-03-17T17:46:41Z"
    kube = FaultHTTP("pod_log")
    kube.log = f"{before} ERROR request failed"
    initial, followup, stage = recollect(tmp_path, monkeypatch, kube,
                                         lambda: setattr(kube, "log", f"{after} ERROR request failed"), legacy=True)
    [original] = [row for row in initial["evidence"] if row["source"] == "pod_log"]
    [latest] = [row for row in followup["evidence"] if row["source"] == "pod_log"]
    assert original["text"].startswith(before) and latest["text"].startswith("Log source:")
    assert latest["text"].split("\n", 1)[1].startswith(after)
    assessment = stage["evidence_assessment"]
    assert assessment["verdict"]["state"] == expected
    shown = {row["id"]: row for row in stage["collection"]["evidence"]}
    assert shown[original["id"]]["observed_at"] == original["observed_at"]
    [current_ref] = [row["id"] for row in shown.values()
                     if row["source"] == "pod_log" and row["observed_at"] == latest["observed_at"]]
    log_finding = next(row for row in assessment["findings"] if row["refs"] == [current_ref])
    assert log_finding["severity"] == "warn"
    assert ("준비된 뒤 실패 신호" in log_finding["detail_ko"]) == (expected == "fault_observed")


@pytest.mark.parametrize(("before", "ready", "after", "expected"), [
    ("39.123456701", "45.000000000", "39.123456702", "not_determined"),
    ("39.123456701", "45.000000000", "39.123456701", "not_determined"),
    ("45.123456701", "45.123456702", "45.123456703", "fault_observed"),
    ("45.123456701", "45.123456702", "45.123456702", "not_determined"),
    ("45.123456701", "45.123456", "45.123456703", "not_determined"),
], ids=["same-attempt-clock-skew", "same-attempt-reread", "nanoseconds-after-ready", "equal-nanoseconds",
        "ready-time-truncated-to-microseconds"])
def test_stage_verdict_preserves_log_timestamp_precision(tmp_path, monkeypatch, before, ready, after, expected):
    def timestamp(seconds):
        return f"2030-03-17T17:46:{seconds}Z"

    kube = FaultHTTP("pod_log")
    kube.log = f"{timestamp(before)} ERROR request failed"
    initial, followup, stage = recollect(tmp_path, monkeypatch, kube,
                                         lambda: setattr(kube, "log", f"{timestamp(after)} ERROR request failed"),
                                         ready_at=timestamp(ready))
    [original] = [row for row in initial["evidence"] if row["source"] == "pod_log"]
    [latest] = [row for row in followup["evidence"] if row["source"] == "pod_log"]
    assert original["text"].splitlines()[0] == latest["text"].splitlines()[0]
    assert (original["text"] == latest["text"]) == (before == after)
    assert stage["evidence_assessment"]["verdict"]["state"] == expected
