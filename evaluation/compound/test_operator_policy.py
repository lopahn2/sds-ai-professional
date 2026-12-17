"""Offline contracts for the evaluation operator and the incident cap."""

import ast
import inspect
import json
import re
import sys
from unittest.mock import Mock
from types import SimpleNamespace

import pytest
import yaml

from . import cases_d, eval_settings_profile, operator_policy as policy, remedy_contract, series
from .scenario_registry import load_registry
from .test_fair_harness import Clock, always


def test_hint_menu_uses_collected_evidence_then_cycles_identically_for_both_arms():
    state = {
        "evidence": [{"id": 41, "source": "previous_container_logs", "payload": {"rows": []}},
                     {"id": 42, "source": "related_logs", "error": "unavailable"},
                     {"id": "E9_config", "source": "deployment", "payload": {"replicas": 2}},
                     {"id": 43, "source": "source", "payload": None}],
        "cited_ids": ["E30_database_activity"],
        "agent_runs": [{"output": {"evidence_refs": ["E9_config", "E13_related_logs", 42]},
                        "citations": [{"source": "prometheus"}]}],
    }
    question = {"id": 1, "status": "open", "reason_code": "analysis_incomplete"}
    actual = []
    for rag in ("on", "off"):
        clock = Clock()
        rounds = []
        calls = []

        def api(path, body=None):
            if body is not None:
                calls.append((path, body))
                return {"run_id": len(rounds)}
            if path.endswith("/plans"):
                return {"questions": [question]}
            return state

        policy.operate(1, {"settled": True, "rag": rag}, api=api, drive=lambda: {"settled": True, "recovered": True},
                       recovered=lambda driver: driver.get("recovered"), safety_stop=lambda: False, rounds=rounds,
                       clock=clock.time, sleep=clock.sleep, deadline=clock.time() + 360)
        assert rounds[0]["hint_key"] == "related_logs"
        assert rounds[0]["coverage"] == ["previous_containers"]
        actual.append((rounds, calls))
    assert actual[0] == actual[1]
    assert [policy.next_hint({key for key, _ in policy.HINTS}, i) for i in range(8)] == [
        *policy.HINTS, policy.HINTS[0],
    ]


def test_fixed_hints_exclude_all_case_identifiers_and_remedy_submission_fields():
    registry = load_registry()
    cases_d.register(registry)
    identifiers = [*registry, *(value for name in registry for value in registry[name].unique_identifiers)]
    # Inspect the public submission consumer, using only names of its input fields.
    fields = set()
    for hook in (remedy_contract.apply_remedy, remedy_contract._confirm_control_effects,
                 remedy_contract._confirm_application):
        for node in ast.walk(ast.parse(inspect.getsource(hook))):
            if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "submission"
                    and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str)):
                fields.add(node.slice.value)
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "submission"
                    and node.args and isinstance(node.args[0], ast.Constant)):
                fields.add(node.args[0].value)
    assert {"kind", "service"} <= fields
    for _, hint in policy.HINTS:
        assert not any(value.casefold() in hint.casefold() for value in identifiers)
        assert not set(re.findall(r"\b\w+\b", hint.casefold())) & fields


@pytest.mark.parametrize("origin", ["operator", "loop", "reinvestigate", "dependency", "future-origin"])
def test_all_offered_plan_approvals_bind_the_product_hash(origin):
    plan = {"id": 7, "origin": origin, "status": "awaiting_approval", "plan_sha256": "a" * 64}
    question = {"id": 6, "status": "open", "reason_code": "plan_approval", "plan_id": 7}
    action = policy.choose_action([question], [plan])
    assert (action["kind"], action["plan_id"], action["plan_sha256"]) == ("approve_plan", 7, "a" * 64)
    assert policy.choose_action([], [{**plan, "status": "rejected"}]) is None
    assert policy.choose_action([{**question, "plan_id": 99}], [plan])["plan_id"] == 7


def test_approves_product_commands_and_options_and_refuses_credentials():
    command = {"id": 1, "actor": "liveprobe-ai", "status": "awaiting_confirmation", "plan_sha256": "a" * 64}
    assert policy.choose_action([], commands=[command])["kind"] == "confirm_command"
    assert policy.choose_action([], commands=[{**command, "actor": "local-operator"}]) is None
    assert policy.choose_action([], commands=[command],
                                plans=[{"kubernetes": {"command_id": command["id"]}}]) is None
    action = {"id": 2, "status": "pending_approval"}
    assert policy.choose_action([], actions=[action])["kind"] == "approve_action"
    question = {"id": 3, "status": "open", "answer_options": ["Cancel", {"label": "Proceed", "value": "yes"}]}
    assert policy.choose_action([question])["answer"] == "yes"
    assert policy.choose_action([{**question, "question": "Please provide the API key"}])["answer"] == policy.NO_CREDENTIALS
    assert policy.choose_action([{**question, "reason_code": "credential_rotation_approval"}])["answer"] == "yes"
    assert policy.choose_action([{**question, "can_supplement": False, "can_reinvestigate": False}]) is None


@pytest.mark.parametrize("driver_state, status", [("final", "handed_off"), ("awaiting_answer", "recovery_review")])
def test_grader_rejection_reopens_incident_with_fixed_message_and_hint(driver_state, status):
    clock, rounds = Clock(), []
    driver = {"settled": True, "state": driver_state}

    def api(path, body=None):
        if body is not None:
            assert path == "/api/incidents/9/reinvestigate"
            assert body == {"question_id": None, "request_id": "evaluation-operator-1",
                            "message": f"{policy.NOT_RECOVERED} {policy.HINTS[0][1]}"}
            return {"run_id": 17}
        return {"incident": {"status": status}}

    policy.operate(9, driver, api=api, drive=lambda: {**driver, "grader_passed": True},
                   recovered=lambda result: result.get("grader_passed"), safety_stop=lambda: False, rounds=rounds,
                   clock=clock.time, sleep=clock.sleep, deadline=clock.time() + 600)
    assert rounds[0]["hint_key"] == policy.HINTS[0][0]
    policy.verify_activity([{"actor": "operator", "kind": "reinvestigate", "id": 17}], rounds, "operator")


@pytest.mark.parametrize("reason, continue_at", [("analysis_incomplete", 3), ("same_cause_repeated", 1)])
def test_stagnation_or_same_cause_requests_reinvestigation(reason, continue_at):
    clock, rounds = Clock(), []
    question = {"id": 4, "status": "open", "reason_code": reason}

    def api(path, body=None):
        if body is not None:
            return {"run_id": 5}
        return {"questions": [{**question, "id": 4 + len(rounds)}]}

    policy.operate(9, {"settled": True}, api=api, drive=lambda: {"settled": True}, safety_stop=lambda: False,
                   recovered=lambda _: len(rounds) == continue_at, rounds=rounds, clock=clock.time,
                   sleep=clock.sleep, deadline=clock.time() + 600)
    assert [r["decision"]["kind"] for r in rounds] == ["answer"] * (continue_at - 1) + ["reinvestigate"]


@pytest.mark.parametrize("changed_in", [None, "evidence", "plan", "command"])
def test_stagnation_ignores_recollected_evidence_and_duplicate_plan_hashes(changed_in):
    clock, rounds = Clock(), []
    rounds_to_reinvestigate = 3 if changed_in is None else 5

    def api(path, body=None):
        if body is not None:
            return {"run_id": 5}
        index = len(rounds)
        observations = range(index + 1)
        if path.endswith("/plans"):
            return {"questions": [{"id": index, "status": "open", "reason_code": "analysis_incomplete"}],
                    "plans": [{"id": i, "status": "rejected",
                               "plan_sha256": ("b" if changed_in == "plan" and i >= 2 else "a") * 64,
                               "kubernetes": {"plan": {"operations": [{"op": "scale", "apiVersion": "apps/v1",
                                   "kind": "Deployment", "namespace": "dev", "name": "stock",
                                   "replicas": 3 if changed_in == "plan" and i >= 2 else 2}]}}}
                              for i in observations] + [{"id": index + 100, "status": "planning"}]}
        if path.endswith("/commands"):
            return {"items": [{"id": i, "status": "cancelled",
                               "plan_sha256": ("d" if changed_in == "command" and i >= 2 else "c") * 64,
                               "plan": {"operations": [{"op": "scale", "apiVersion": "apps/v1",
                                   "kind": "Deployment", "namespace": "dev", "name": "order",
                                   "replicas": 3 if changed_in == "command" and i >= 2 else 2}]}}
                              for i in observations]}
        return {"cited_ids": [f"E{index + 1}_prometheus"],
                "evidence": [{"id": i, "source": "prometheus", "target": "dev/stock", "collected_at": i,
                              "payload": {"_query": {"evaluated_at": i, "end": i},
                                          "readings": {"observed_at": i,
                                                       "errors": 2 if changed_in == "evidence" and i >= 2 else 1}}}
                             for i in observations] + [
                    {"id": i + 100, "source": "investigation", "target": "dev/stock",
                     "payload": {"ref": f"E{i + 21}_investigation", "question_ko": f"Question {i}",
                                 "findings": {"errors": 1}}} for i in observations]}

    policy.operate(9, {"settled": True}, api=api, drive=lambda: {"settled": True}, safety_stop=lambda: False,
                   recovered=lambda _: len(rounds) == rounds_to_reinvestigate, rounds=rounds,
                   clock=clock.time, sleep=clock.sleep, deadline=clock.time() + 600)
    assert [r["decision"]["kind"] for r in rounds] == ["answer"] * (rounds_to_reinvestigate - 1) + ["reinvestigate"]


@pytest.mark.parametrize("churn", ["resourceVersion", "status"])
@pytest.mark.parametrize("source", ["plan", "command"])
def test_stagnation_ignores_approval_hash_churn_for_identical_operation(churn, source):
    from liveprobe.app.commands import CommandService

    operation = {"op": "scale", "apiVersion": "apps/v1", "kind": "Deployment", "namespace": "dev",
                 "name": "stock", "replicas": 2}
    clock, rounds, hashes = Clock(), [], []

    def api(path, body=None):
        if body is not None:
            return {"run_id": 5}
        index = len(rounds)
        plan = {"operations": [operation]}
        current = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"uid": "stock-uid",
                   "resourceVersion": str(index + 1), "name": "stock", "namespace": "dev"},
                   "spec": {"replicas": 1}, "status": {"observedGeneration": index if churn == "status" else 0}}
        kube = SimpleNamespace(get=lambda _: current, mutate=lambda _op, _before, after, **_: after)
        prepared = SimpleNamespace()
        CommandService._dry_run_into(SimpleNamespace(kube=kube), prepared, index, plan, [], {})
        approval_hash = prepared.plan_sha256
        hashes.append(approval_hash)
        if path.endswith("/plans"):
            rows = [{"id": index, "status": "rejected", "plan_sha256": approval_hash,
                     "kubernetes": {"plan": plan}}] if source == "plan" else []
            return {"plans": rows, "questions": [{"id": index, "status": "open",
                                                  "reason_code": "analysis_incomplete"}]}
        if path.endswith("/commands"):
            return {"items": [{"id": index, "status": "cancelled", "plan_sha256": approval_hash,
                                "plan": plan}] if source == "command" else []}
        return {"evidence": []}

    policy.operate(9, {"settled": True}, api=api, drive=lambda: {"settled": True}, safety_stop=lambda: False,
                   recovered=lambda _: len(rounds) == 3, rounds=rounds, clock=clock.time,
                   sleep=clock.sleep, deadline=clock.time() + 600)
    assert len(set(hashes)) == 3
    assert [row["decision"]["kind"] for row in rounds] == ["answer", "answer", "reinvestigate"]


def test_activity_rejects_external_message_even_from_the_same_operator():
    def api(path):
        if "/events" in path:
            return {"events": [{"kind": "operator_message", "actor": "local-operator", "seq": 4}]}
        return {"audit": []}

    with pytest.raises(RuntimeError, match="external_operator_intervention"):
        policy.verify_activity(policy.audit_activity(api, 9, []), [], "local-operator")


@pytest.mark.parametrize("event, detail", [
    ("action_rejected", {"action_id": 21}), ("handoff_claimed", {}),
    ("incident_reassessment_started", {"reassessment": {"run_id": 47}, "read_only": True}),
])
@pytest.mark.parametrize("actor", ["another-operator", "local-operator"])
def test_activity_rejects_unexpected_incident_audit(event, detail, actor):
    def api(path):
        if "/events" in path:
            return {"events": []}
        return {"audit": [{"event": event, "actor": actor, "detail": detail}]}

    with pytest.raises(RuntimeError, match="external_operator_intervention"):
        policy.verify_activity(policy.audit_activity(api, 9, []), [], "local-operator")


def test_profile_renders_from_the_saved_configuration_without_changing_it(tmp_path, monkeypatch, capsys):
    config = tmp_path / "baseline.yaml"
    saved = {"namespace": "dev", "autonomy": {"same_cause_limit": 4},
             "workflows": {"max_cost_usd": {"NORMAL": 2, "COMPLEX": 3}, "max_rounds": 2}}
    config.write_text(yaml.safe_dump(saved))
    monkeypatch.setattr(sys, "argv", ["eval_settings_profile", str(config)])
    eval_settings_profile.main()
    spec = json.loads(capsys.readouterr().out)
    monkeypatch.setattr(sys, "argv", ["eval_settings_profile", str(config), "--render-config"])
    eval_settings_profile.main()
    rendered = yaml.safe_load(capsys.readouterr().out)
    assert eval_settings_profile.verify_profile(spec, rendered)["workflows"]["max_cost_usd"] == {
        "NORMAL": 10, "COMPLEX": 15,
    }
    assert rendered["autonomy"] == {"same_cause_limit": 4, "max_loops": 10, "max_minutes": 240}
    assert rendered["workflows"]["max_rounds"] == 2
    assert rendered["namespace"] == "dev"
    assert yaml.safe_load(config.read_text()) == saved


@pytest.mark.parametrize("settled", [True, False])
def test_series_stops_on_a_cap_records_evidence_and_requires_phase_a_restart(tmp_path, settled):
    slot = next(series.slots("A", 1))
    registry = {slot["scenario"]: always(slot["scenario"])}
    product = Mock()
    product.cli.return_value = {"run_id": "run", "invalid": True}

    def capped(_case, _rag, path, **_options):
        path.mkdir()
        return {"outcome": policy.UNRECOVERED_WITHIN_CAP, "settled": settled, "run_id": "run",
                "incident_id": 7, "marks": {"cleaned": 123}, "rounds": [{"round": 1}]}

    run = Mock(side_effect=capped)
    manager = series.Series({"run_cap_seconds": 123}, tmp_path, registry, product, run=run, absent=Mock())
    manager._guard = Mock()
    with pytest.raises(RuntimeError, match="restart from Phase A after a product fix"):
        manager._run_slot(slot)
    run.assert_called_once()
    assert run.call_args.kwargs["run_cap"] == 123
    assert manager.state["status"] == "product_defect"
    attempt, = manager.state["attempts"]
    assert attempt["valid"] is False
    assert attempt["outcome"] == policy.UNRECOVERED_WITHIN_CAP
    product.cli.assert_called_once_with("mark-run", "--run-id", "run", "--flag", "invalid")
    assert json.loads((tmp_path / attempt["directory"] / "liveprobe.json").read_text())["rounds"] == [{"round": 1}]
    with pytest.raises(RuntimeError, match="restart from Phase A"):
        series.Series(manager.spec, tmp_path, registry, product)


@pytest.mark.parametrize("change,expected", [(None, 10), ("event", 19), ("reason", 19), ("audit", 19),
                                              ("plan", 19), ("question", 19), ("command", 19), ("action", 19),
                                              ("status", 19), ("code_action", 20)])
def test_closing36_stranded_rounds(change, expected):
    from urllib.error import HTTPError

    clock, rounds = Clock(), []

    def driver(n):
        if change == "code_action" and n == 9:
            return {"settled": True, "state": "awaiting_code_action"}
        changed = n >= 9
        reason = "waiting" if change != "reason" or not changed else "updated"
        return {"settled": True, "state": "awaiting_operator_idle",
                "idle_position": [reason, int(change == "event" and changed), int(change == "audit" and changed)]}

    def api(path, body=None):
        if body is not None:
            raise HTTPError(path, 409, "refused", {}, None)
        ninth = len(rounds) == 8
        if path.endswith("/commands"):
            return {"items": [{"id": 1, "status": "awaiting_confirmation"}] if ninth and change == "command" else []}
        if path.endswith("/plans"):
            return {"plans": [{"id": 1, "status": "planning"}] if ninth and change == "plan" else [],
                    "questions": [{"id": 1, "status": "open"}] if ninth and change == "question" else []}
        return {"incident": {"status": "acting" if ninth and change == "status" else "awaiting_operator",
                             "status_reason": driver(len(rounds) + 1).get("idle_position", ["waiting"])[0]},
                "actions": [{"id": 1, "status": "pending_approval"}] if ninth and change == "action" else []}

    with pytest.raises(RuntimeError, match="^liveprobe_stranded$"):
        policy.operate(9, driver(0), api=api, drive=lambda: driver(len(rounds)), safety_stop=lambda: False,
                       recovered=lambda _: False, rounds=rounds, clock=clock.time, sleep=clock.sleep,
                       deadline=clock.time() + 21 * 60)
    assert len(rounds) == expected


def test_refused_code_action_gets_explicit_consent_even_when_stagnant():
    clock, rounds = Clock(), []
    question = {"id": 4, "status": "open", "reason_code": "code_action_refused",
                "answer_options_ko": ["아니오", "완화 조치 계속"]}

    def api(path, body=None):
        if body is not None:
            assert body["answer"] == "continue mitigation"
            return {"status": "answered"}
        return {"questions": [question]} if path.endswith("/plans") else {}

    policy.operate(9, {"settled": True}, api=api, drive=lambda: {"settled": True}, safety_stop=lambda: False,
                   recovered=lambda _: len(rounds) == 4, rounds=rounds, clock=clock.time, sleep=clock.sleep,
                   deadline=clock.time() + 600)
    assert [row["decision"]["answer"] for row in rounds] == ["continue mitigation"] * 4


class ApplicationOperatorAPI:
    def __init__(self):
        self.app_id = "linked-app"
        self.state = {"incident": {"status": "awaiting_operator"},
                      "audit": [{"event": "code_action_linked", "actor": "unified-coordinator",
                                 "detail": {"application_id": self.app_id}}]}
        self.question = {"question_id": "question-one", "question_ko": "Where should we look?", "state": "open",
                         "round": 2, "code": "citation_not_grounded", "plan_sha256": None, "release_id": None}
        self.data = {"round": 2, "application_question": self.question, "supplements": []}
        self.detail = {"summary": {"incident_id": 7}, "application": {"id": self.app_id, "state": "awaiting_operator",
                                                                      "data": self.data},
                       "release": {"incident_id": self.app_id, "release": None}}
        self.questions = []
        self.writes = []

    def __call__(self, path, body=None):
        if body is None:
            return {"/api/incidents/7": self.state, "/api/incidents/7/code-action/detail": self.detail,
                    "/api/incidents/7/commands": {}, "/api/incidents/7/events?since=0": {"events": []},
                    "/api/incidents/7/plans": {"questions": self.questions}}[path]
        self.writes.append((path, body))
        if path.endswith("/code-action/supplements"):
            item = {**body, "applied_as": "new_round", "subject": "local-operator"}
            self.data["supplements"].append(item)
            self.data["round"] += 1
            self.data.pop("application_question")
            return {"incident_id": self.app_id, "supplement": item}
        assert path.endswith("/questions/3/answer")
        return {}

    def operate(self, count=1, state="awaiting_code_action"):
        clock, rounds = Clock(), []
        driver = {"settled": True, "state": state}
        policy.operate(7, driver, api=self, drive=lambda: driver, recovered=lambda _: len(rounds) == count,
                       rounds=rounds, clock=clock.time, sleep=clock.sleep, deadline=clock.time() + 600,
                       safety_stop=lambda: False)
        return rounds


@pytest.mark.parametrize("question,expected", [
    ({}, policy.HINTS[1][1]), ({"question_ko": "Please supply credentials"}, policy.NO_CREDENTIALS),
    ({"options": ["Cancel", "Approve"]}, "Approve"),
])
def test_application_question_gets_one_bound_answer_and_its_own_audit(question, expected):
    api = ApplicationOperatorAPI()
    api.state["evidence"] = [{"source": "previous_logs", "payload": {"count": 1}}]
    api.question.update(question)
    api.detail["application"]["state"] = "awaiting_prd_approval"
    api.detail["release"]["release"] = {"release_id": "r", "plan_sha256": "a" * 64}
    api.question.update(api.detail["release"]["release"])
    rounds = api.operate(count=2)
    assert api.writes == [("/api/incidents/7/code-action/supplements",
                           {"question_id": "question-one", "round": 2, "release_id": "r", "plan_sha256": "a" * 64,
                            "request_id": "evaluation-operator-1", "kind": "answer", "note_ko": expected})]
    assert rounds[0]["source"] == "application" and rounds[0]["decision_status"] == "accepted"
    assert rounds[1]["decision"] is None
    policy.verify_activity(policy.audit_activity(api, 7, []), rounds, "local-operator")
    item, = api.data["supplements"]
    for changes in ({"note_ko": "another answer"}, {"question_id": "foreign"}, {"subject": "another operator"},
                    {"request_id": "foreign-request"}):
        api.data["supplements"] = [{**item, **changes}]
        with pytest.raises(RuntimeError, match="external_operator_intervention"):
            policy.verify_activity(policy.audit_activity(api, 7, []), rounds, "local-operator")
    api.data["supplements"] = [item, item]
    with pytest.raises(RuntimeError, match="external_operator_intervention"):
        policy.verify_activity(policy.audit_activity(api, 7, []), rounds, "local-operator")


@pytest.mark.parametrize("field,value", [("round", 1), ("state", "answered"), ("release_id", "old"),
                                         ("plan_sha256", "stale"), ("question_id", ""), ("question_ko", "  ")])
def test_stale_application_question_gets_no_answer(field, value):
    api = ApplicationOperatorAPI()
    api.question[field] = value
    assert api.operate()[0]["decision"] is None
    assert not api.writes


@pytest.mark.parametrize("core", ["absent", "answerable", "reinvestigate_only"])
def test_open_application_question_suppresses_fallback_and_preserves_core_priority(core):
    api = ApplicationOperatorAPI()
    if core != "absent":
        api.questions = [{"id": 3, "status": "open", "reason_code": "same_cause_repeated",
                          "can_supplement": core == "answerable", "can_reinvestigate": True}]
    entry, = api.operate(state="final")
    path, _ = api.writes[0]
    assert entry["source"] == ("core" if core == "answerable" else "application")
    assert path.endswith("/questions/3/answer" if core == "answerable" else "/code-action/supplements")


def test_link_ownership_overrides_core_supplement_flag():
    api = ApplicationOperatorAPI()
    api.questions = [{"id": 3, "status": "open", "can_supplement": True}]
    api.detail["summary"]["blocks_cluster"] = True
    entry, = api.operate()
    assert [path for path, _ in api.writes] == ["/api/incidents/7/code-action/supplements"]
    assert entry["source"] == "application" and entry["questions"] == api.questions


@pytest.mark.parametrize("conflict,stale", [
    ("code_action_owns_target", False), ("code_action_owns_target", True), ("question_not_open", False),
])
def test_core_answer_conflict_rechecks_application_in_same_round(conflict, stale):
    from io import BytesIO
    from urllib.error import HTTPError

    class Race(ApplicationOperatorAPI):
        reads = None

        def __call__(self, path, body=None):
            if body is None and self.reads is not None:
                self.reads.append(path)
            if body is not None and path.endswith("/questions/3/answer"):
                self.writes.append((path, body))
                self.reads = []
                self.detail["summary"]["blocks_cluster"] = True
                self.question.update(question_id="new-question", round=1 if stale else 2)
                raise HTTPError(path, 409, "Conflict", {}, BytesIO(json.dumps({"detail": {"code": conflict}}).encode()))
            return super().__call__(path, body)

    api = Race()
    api.questions = [{"id": 3, "status": "open", "can_supplement": True}]
    entry, = rounds = api.operate()
    if conflict == "code_action_owns_target":
        assert api.reads == ["/api/incidents/7", "/api/incidents/7/code-action/detail"]
    else:
        assert api.reads == []
    assert api.writes[0][0].endswith("/questions/3/answer") and entry["questions"] == api.questions
    if stale or conflict != "code_action_owns_target":
        assert len(api.writes) == 1 and entry["decision_status"] == {"refused": 409}
    else:
        assert len(api.writes) == 2 and api.writes[1][0].endswith("/code-action/supplements")
        assert entry["source"] == "application" and entry["decision_status"] == "accepted"
        assert entry["core_refusal"] == {"question_id": 3, "code": conflict}
        assert api.writes[1][1]["question_id"] == "new-question"
        assert api.writes[1][1]["note_ko"] == policy.HINTS[0][1]
        policy.verify_activity(policy.audit_activity(api, 7, []), rounds, "local-operator")


def test_busy_open_application_question_is_never_stranded():
    from urllib.error import HTTPError

    api = ApplicationOperatorAPI()
    api.state["incident"]["status_reason"] = "waiting"
    paths = []

    def busy(path, body=None):
        if body is None:
            return api(path)
        paths.append(path)
        raise HTTPError(path, 409, "question busy", {}, None)

    clock, rounds = Clock(), []
    idle = {"settled": True, "state": "awaiting_operator_idle", "idle_position": ["waiting", 0, 0]}
    policy.operate(7, idle, api=busy, drive=lambda: idle, recovered=lambda _: len(rounds) == 11,
                   safety_stop=lambda: False, rounds=rounds, clock=clock.time, sleep=clock.sleep,
                   deadline=clock.time() + 720)
    assert paths == ["/api/incidents/7/code-action/supplements"] * 11
    assert all(r["decision_status"] == {"refused": 409} for r in rounds)


def test_extract_counts_questions_and_accepted_hints_per_source():
    from . import extract
    api = ApplicationOperatorAPI()
    rounds = api.operate()
    # Legacy rounds have no source field. IDs are independent across the two products.
    rounds += [{"questions": [{"id": "question-one"}], "hint_key": "metrics", "decision_status": "accepted"},
               {"questions": [{"id": "question-one"}], "hint_key": "metrics", "decision_status": {"refused": 409}}]
    row = extract.metrics({"valid": False}, {"marks": {}, "rounds": rounds}, {})
    assert row["questions_by_source"] == {"core": 1, "application": 1}
    assert row["hints_by_source"] == {"core": 1, "application": 1}
    assert [q["source"] for q in row["questions"]] == ["core", "application"]
