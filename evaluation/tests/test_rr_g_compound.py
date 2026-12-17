import json
import subprocess
import sys
from textwrap import dedent
from types import SimpleNamespace
from urllib.error import HTTPError
from uuid import UUID

import pytest

from evaluation.compound import liveprobe_arm as arm


HEALTHY = {service: {"requests": 100, "errors_5xx": 0} for service in ("shop-order", "shop-stock")}
REGRESSING = {**HEALTHY, "shop-stock": {"requests": 100, "errors_5xx": 1}}


@pytest.mark.parametrize(("first", "second", "resolved"), [
    (HEALTHY, HEALTHY, True),
    ({"error": "metrics unavailable"}, HEALTHY, False),
    ({"shop-stock": HEALTHY["shop-stock"]}, HEALTHY, False),
    (HEALTHY, REGRESSING, False),
    (HEALTHY, {**HEALTHY, "shop-order": {"requests": 0, "errors_5xx": 0}}, False),
])
def test_compound_rounds_record_driver_approval_and_two_health_samples(tmp_path, monkeypatch, first, second, resolved):
    digest = "a" * 64
    requests = []
    state = {"plans": [], "questions": [{"id": 6, "status": "open", "can_supplement": True}]}

    def api(path, body=None):
        requests.append((path, body))
        if path.endswith("/answer"):
            state.update(questions=[], plans=[{"id": 7, "incident_id": 42, "parent_id": None,
                                               "status": "planning", "plan_sha256": digest}])
        elif path.endswith("/plans"):
            return {"questions": list(state["questions"]), "plans": [dict(plan) for plan in state["plans"]]}
        else:
            assert path == "/api/incidents/42"
            return {"incident": {"workload": "shop-stock"}}

    delays = []

    def drive(command, timeout):
        assert command == "drive"
        state["plans"][0].update(status="succeeded", approved_by="evaluation-auto", auto_approved=True,
                                 result={"approval_requested": True})
        return {"state": "final", "settled": True}

    monkeypatch.setattr(arm, "_api", api)
    monkeypatch.setattr(arm, "wait_decision", lambda *args: {"question_id": 6, "answer": "Synthetic operator evidence"})
    monkeypatch.setattr(arm.time, "time", lambda: 1000 + sum(delays))
    monkeypatch.setattr(arm.time, "sleep", delays.append)
    health = iter((first, second))
    monkeypatch.setattr(arm, "health", lambda *_: next(health))
    record = {"engine": {"incident_id": 42, "state": "awaiting_answer", "settled": True}}
    arm.operator_rounds(tmp_path, record, {}, 1, SimpleNamespace(timeout_s=300, request=drive))
    assert [entry["incident"] for entry in record["rounds"]] == [42]
    assert ("/api/incidents/42/questions/6/answer", {"answer": "Synthetic operator evidence"}) in requests
    assert all(not path.endswith("/approve") for path, _ in requests)
    assert record["rounds"][-1]["execution"] == [
        {"id": 7, "incident_id": 42, "parent_id": None, "plan_sha256": digest, "status": "succeeded",
         "approved_by": "evaluation-auto", "auto_approved": True,
         "result": {"approval_requested": True}}]
    assert record["rounds"][-1]["outcome"] == {
        "kind": "recovered_after_approval", "verified": resolved, "approval_requested": True}
    assert delays == [180, 120]
    assert (record.get("resolved_in_round") == 1) is resolved


def test_compound_reinvestigates_and_drives(tmp_path, monkeypatch):
    calls = []
    question = {"id": 6, "status": "open", "can_supplement": False, "can_reinvestigate": True}

    def api(path, body=None):
        if body is not None:
            calls.append((path, body))
            return {"status": "reinvestigating"}
        return {"questions": [question]} if path.endswith("/plans") else {"incident": {}}

    def drive(command, timeout):
        calls.append((command, timeout))
        return {"state": "awaiting_answer", "settled": True}

    monkeypatch.setattr(arm, "_api", api)
    (tmp_path / "round-1-decision.json").write_text(json.dumps({"question_id": 6, "reinvestigate": True}))
    record = {"engine": {"incident_id": 42, "state": "awaiting_answer", "settled": True}}
    arm.operator_rounds(tmp_path, record, {}, 1, SimpleNamespace(timeout_s=300, request=drive))

    (path, body), request = calls
    assert path == "/api/incidents/42/reinvestigate"
    assert body == {"question_id": 6, "request_id": str(UUID(body["request_id"], version=4))}
    assert request == ("drive", 300)
    assert record["rounds"][0]["driver_result"] == {"state": "awaiting_answer", "settled": True}


def test_handoff_and_operator_rounds_run_without_grader_in_fresh_process(tmp_path):
    script = dedent('''\
        import json
        import os
        from pathlib import Path
        import sys
        from types import SimpleNamespace

        grade_module = "evaluation.compound.grade"
        assert grade_module not in sys.modules

        class BlockGrader:
            def find_spec(self, fullname, path=None, target=None):
                if fullname == grade_module:
                    raise AssertionError("operator rounds imported the grader")

        def block_grading_file(event, args):
            if event == "open" and isinstance(args[0], (str, bytes)):
                if os.path.basename(os.fsdecode(args[0])) == "answer_keys.json":
                    raise AssertionError("operator rounds opened the grading file")

        sys.meta_path.insert(0, BlockGrader())
        sys.addaudithook(block_grading_file)

        from evaluation.compound import liveprobe_arm as arm
        from evaluation.compound.liveprobe_answer import answer_of

        detail = {"incident": {"handoff": {"root_cause_candidates": [
            {"cause": "synthetic queue delay", "evidence_refs": ["E1"]}]
        }}}
        assert answer_of(detail)["root_causes"] == [{"cause": "synthetic queue delay", "evidence": "E1"}]
        question = {"id": 6, "status": "open", "can_reinvestigate": True}
        posts = []
        drives = []

        def api(path, body=None):
            if body is not None:
                posts.append(path)
            return {"questions": [question]} if path.endswith("/plans") else detail

        def drive(command, timeout):
            drives.append((command, timeout))
            return {"state": "awaiting_answer", "settled": True}

        arm._api = api
        out = Path(sys.argv[1])
        (out / "round-1-decision.json").write_text(json.dumps({"question_id": 6, "reinvestigate": True}))
        record = {"engine": {"incident_id": 42, "state": "awaiting_answer", "settled": True}}
        arm.operator_rounds(out, record, {}, 1, SimpleNamespace(timeout_s=300, request=drive))
        assert record["rounds"][0]["handoff"] == answer_of(detail)
        assert posts == ["/api/incidents/42/reinvestigate"] and drives == [("drive", 300)]
        assert grade_module not in sys.modules
    ''')
    child = subprocess.run([sys.executable, "-c", script, str(tmp_path)], capture_output=True, text=True, timeout=30)
    assert child.returncode == 0, child.stderr


@pytest.mark.parametrize(("action", "flag", "reason"), [
    ({"answer": "Synthetic operator evidence"}, "can_supplement", "question_supplement_unavailable"),
    ({"reinvestigate": True}, "can_reinvestigate", "question_reinvestigation_unavailable"),
])
def test_compound_refuses_action_against_current_question(tmp_path, monkeypatch, action, flag, reason):
    question = {"id": 6, "status": "open", "can_supplement": True, "can_reinvestigate": True}

    def api(path, body=None):
        assert body is None
        return {"questions": [dict(question)]} if path.endswith("/plans") else {"incident": {}}

    def decide(_, round_number):
        if round_number == 1:
            question[flag] = False
            return {"question_id": 6, **action}
        return {"stop": True}

    monkeypatch.setattr(arm, "_api", api)
    monkeypatch.setattr(arm, "wait_decision", decide)
    record = {"engine": {"incident_id": 42, "state": "awaiting_answer"}}
    arm.operator_rounds(tmp_path, record, {}, 2, None)

    first, second = record["rounds"]
    assert first["questions"][0][flag] is True and second["questions"][0][flag] is False
    assert first["decision"]["status"] == "refused" and first["decision"]["reason"] == reason
    assert json.loads((tmp_path / "round-1-handoff.json").read_text()) == first


@pytest.mark.parametrize("action", [{"answer": "Synthetic operator evidence"}, {"reinvestigate": True}])
def test_compound_records_http_conflict_and_ends_rounds(tmp_path, monkeypatch, action):
    question = {"id": 6, "status": "open", "can_supplement": True, "can_reinvestigate": True}

    def api(path, body=None):
        if body is not None:
            raise HTTPError(path, 409, "Conflict", None, None)
        return {"questions": [question]} if path.endswith("/plans") else {"incident": {}}

    monkeypatch.setattr(arm, "_api", api)
    record = {"engine": {"incident_id": 42, "state": "awaiting_answer"}}
    (tmp_path / "round-1-decision.json").write_text(json.dumps({"question_id": 6, **action}))
    arm.operator_rounds(tmp_path, record, {}, 2, None)

    entry, = record["rounds"]
    assert entry["decision"]["status"] == "error" and entry["decision"]["http_status"] == 409
    assert json.loads((tmp_path / "round-1-handoff.json").read_text()) == entry


def test_compound_records_http_error_on_question_refresh(tmp_path, monkeypatch):
    listings = 0

    def api(path, body=None):
        nonlocal listings
        assert body is None
        if path.endswith("/plans"):
            listings += 1
            if listings == 2:
                raise HTTPError(path, 503, "Service Unavailable", None, None)
            return {"questions": [{"id": 6, "status": "open", "can_reinvestigate": True}]}
        return {"incident": {}}

    monkeypatch.setattr(arm, "_api", api)
    (tmp_path / "round-1-decision.json").write_text(json.dumps({"question_id": 6, "reinvestigate": True}))
    record = {"engine": {"incident_id": 42, "state": "awaiting_answer"}}
    arm.operator_rounds(tmp_path, record, {}, 2, None)

    entry, = record["rounds"]
    assert entry["decision"] == {"question_id": 6, "reinvestigate": True, "status": "error", "http_status": 503,
                                 "reason": "Service Unavailable"}
    assert json.loads((tmp_path / "round-1-handoff.json").read_text()) == entry


def test_compound_v2_refuses_direct_primitive(tmp_path, monkeypatch):
    monkeypatch.setattr(arm, "_api", lambda path: {"incident": {}} if path.endswith("/42") else {})
    monkeypatch.setattr(arm, "wait_decision", lambda *args: {"apply": ["restart-stock"]})
    with pytest.raises(ValueError, match="driver owns plan approval"):
        arm.operator_rounds(tmp_path, {"engine": {"incident_id": 42}}, {}, 1, None)


def test_settlement_ignores_late_driver_reply():
    from queue import Queue

    runner = arm.CompoundDriver()
    runner.replies = Queue()
    runner.replies.put({"command": "drive", "state": "final", "settled": True})
    runner.replies.put({"command": "end", "settled": False})
    assert runner._receive(1, "end") == {"command": "end", "settled": False}


def test_compound_approval_uses_gateway_document_challenge(monkeypatch):
    from contextlib import contextmanager
    from email.message import Message
    from io import BytesIO

    seen = []
    challenge = "a" * 64 + "." + "b" * 64

    @contextmanager
    def urlopen(request, timeout):
        seen.append(request)
        response = BytesIO(b'{"status":"approved"}')
        response.headers = Message()
        if request.get_method() == "GET":
            response.headers["Set-Cookie"] = f"lp_operator_csrf={challenge}; Path=/; SameSite=Strict"
        yield response

    monkeypatch.setattr(arm.urllib.request, "urlopen", urlopen)
    assert arm._api("/api/plans/7/approve", {"plan_sha256": "0" * 64}) == {"status": "approved"}
    document, approve = seen
    assert document.full_url.endswith("/incidents") and document.get_header("Accept") == "text/html"
    assert approve.get_method() == "POST" and approve.full_url.endswith("/api/plans/7/approve")
    headers = {key.lower(): value for key, value in approve.header_items()}
    assert headers["x-liveprobe-operator-csrf"] == challenge and headers["x-liveprobe-client"] == "dashboard"
