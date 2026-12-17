"""Docker-free checks of the compound benchmark kit (python -m pytest evaluation/compound/test_compound.py)."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from evaluation.compound import bench, k8s
from evaluation.compound.scenarios import SCENARIOS, Run


FIXTURE_IMAGES = {
    "shop-stock": k8s.STOCK_IMAGE.split(":")[0] + "@sha256:" + "a" * 64,
    "shop-order": k8s.ORDER_IMAGE.split(":")[0] + "@sha256:" + "b" * 64,
}


@pytest.fixture
def images_file(tmp_path, monkeypatch):
    from liveprobe.application_runner.profiles import Registry
    from liveprobe.application_runner.provenance import record_receipt, source_hashes, stage_source
    from liveprobe.application_runner.provision_proofs import repository_source

    registry = Registry(Path(__file__).resolve().parents[2])
    store = tmp_path / 'provenance'
    monkeypatch.setenv('APPLICATION_PROVENANCE_DIR', str(store))
    for service, image in FIXTURE_IMAGES.items():
        profile = registry.get(service)
        files = repository_source(registry, profile)
        source = tmp_path / service
        source.mkdir()
        stage_source(source, files)
        record_receipt(store, profile, image, source, source_hashes(files))

    path = tmp_path / "images.json"
    path.write_text(json.dumps(FIXTURE_IMAGES))
    return path


class _Stub:
    def __getattr__(self, name):
        return _Stub()

    def __call__(self, *args, **kwargs):
        return _Stub()


def remedy_names(scenario_id: str) -> set[str]:
    run = Run(scenario_id, Path("."), events=None)
    run.apps = {"stock": _Stub(), "order": _Stub()}
    run.dbs = {"shop": _Stub(), "db0": _Stub(), "db1": _Stub()}
    return set(SCENARIOS[scenario_id]().remedies(run))


@pytest.mark.parametrize("scenario_id", ["C1", "C2", "C3"])
def test_answer_key_remedies_exist(scenario_id):
    from evaluation.compound.grade import KEYS

    names = remedy_names(scenario_id)
    reference_only = {"patched_ledger"} if scenario_id == "C1" else set()
    assert names.isdisjoint(reference_only)
    key = KEYS[scenario_id]
    for combo in key["durable_remedies"]:
        assert set(combo) <= names | reference_only
    assert set(key["insufficient_remedies"]) <= names


@pytest.mark.parametrize("scenario_id", SCENARIOS)
def test_local_scenarios_have_no_ledger_release_switch(scenario_id):
    assert "patched_ledger" not in remedy_names(scenario_id)
    assert "shopfront.stock.ledger-release" not in SCENARIOS[scenario_id]().stock_props()


def test_bundle_refuses_harness_vocabulary():
    bundle = {"namespace": "shop", "events": [], "jobs": {}, "pods": {
        "stock-x": "2026-11-26T01:00:01.000000000Z INFO started lpcb-c1-stock\n"}}
    with pytest.raises(ValueError):
        bench.render(bundle, ("2026-11-26T01:00:00Z", "2026-11-26T01:10:00Z"))


def test_bundle_keeps_window_and_tail():
    lines = "".join(f"2026-11-26T01:00:{i % 60:02d}.000000000Z INFO line {i}\n" for i in range(2000))
    text = bench.render({"namespace": "shop", "events": [], "jobs": {}, "pods": {"stock-x": lines}},
                        ("2026-11-26T01:00:00Z", "2026-11-26T01:10:00Z"))
    assert "lines omitted" in text and "line 1999" in text


def test_bench_scenario_sanitizes_raw_logs_and_events(monkeypatch, tmp_path):
    from evaluation.harness import fence

    timestamp = "2026-12-02T01:00:00Z"
    key_body = "AbCdEfGhIjKlMnO123pQrStU"
    truncated = json.dumps({"message": key_body})
    marker = json.dumps({"log": "-----END PRIVATE KEY-----"})

    def logs(name):
        return f"{timestamp} {truncated}\n{timestamp} {marker}\n{timestamp} WARN {name} diagnostic\n"

    def setup(_scenario, run):
        run.apps.update(stock=SimpleNamespace(name="stock", hostname="stock-active"),
                        order=SimpleNamespace(name="order", hostname="order-active"))
        run.dbs["shop"] = SimpleNamespace(name="database")
        run.retire(SimpleNamespace(name="retired", hostname="stock-replaced"))
        run.jobs["refresh"] = logs("job").splitlines()
        run.events.add("Pod", "stock-active", "Warning", "Unhealthy",
                       f"{truncated}\n{marker}\nWARN event diagnostic", "kubelet")
        run.load = SimpleNamespace(stop=lambda: None, window=lambda *_: {})
        run.mark("baseline_start")

    def inject(_scenario, run, _observe):
        run.mark("t0_fault")
        run.mark("observe_end")

    out = tmp_path / "output"
    monkeypatch.setattr(sys, "argv", ["bench", "--scenario", "C1", "--out", str(out), "--observe", "0"])
    monkeypatch.setattr(fence, "refuse_legacy_injection", lambda: None)
    monkeypatch.setattr(SCENARIOS["C1"], "setup", setup)
    monkeypatch.setattr(SCENARIOS["C1"], "inject", inject)
    monkeypatch.setattr(bench.I, "stamp", lambda: timestamp)
    monkeypatch.setattr(bench.I, "all_logs", logs)
    for operation in ("use_network", "cleanup", "network", "build_registered_images"):
        monkeypatch.setattr(bench.I, operation, lambda *_: None)

    bench.main()

    for filename, diagnostic in {
        "db-shop.log": "database",
        "pod-stock-replaced.retired.log": "retired",
        "pod-stock-active.log": "stock",
        "pod-order-active.log": "order",
        "run.json": "event",
        "bundle.json": "job",
        "bundle.txt": "job",
    }.items():
        raw = (out / filename).read_text()
        assert f"WARN {diagnostic} diagnostic" in raw
        assert key_body not in raw, filename
        assert "END PRIVATE KEY" not in raw, filename
        assert "[REDACTED_KEY_MATERIAL]" in raw, filename
    for filename in ("run.json", "bundle.json"):
        event, = json.loads((out / filename).read_text())["events"]
        masked, diagnostic = event["message"].splitlines()
        assert json.loads(masked) == {"message": "[REDACTED_KEY_MATERIAL]"}
        assert diagnostic == "WARN event diagnostic"


def test_answer_keys_never_reach_the_kit():
    rendered = "".join(json.dumps(k8s.scenario(s, "dev", FIXTURE_IMAGES)[0]) for s in ("C1", "C2", "C3"))
    for word in ("leak", "PartnerLedger", "answer", "ground_truth", "LimitRange"):
        assert word not in rendered


@pytest.mark.parametrize("scenario_id", k8s.SCENARIOS)
def test_fixture_app_deployments_roll_by_replacement(scenario_id):
    objects, _, _ = k8s.scenario(scenario_id, "dev", FIXTURE_IMAGES)
    deployments = {
        obj["metadata"]["name"]: obj["spec"]
        for obj in objects
        if obj["kind"] == "Deployment"
        and any("cpu" in container.get("resources", {}).get("requests", {})
                for container in obj["spec"]["template"]["spec"]["containers"])
    }
    assert {"shop-stock", "shop-order"} <= deployments.keys()
    for service, image in FIXTURE_IMAGES.items():
        spec = deployments[service]
        container, = spec["template"]["spec"]["containers"]
        assert (container["name"], container["image"]) == (service.removeprefix("shop-"), image)
        assert spec["strategy"] == {
            "type": "RollingUpdate",
            "rollingUpdate": {"maxSurge": 0, "maxUnavailable": 1},
        }


def test_live_arm_requires_a_digest_map_before_reserving(monkeypatch, capsys, tmp_path):
    import sys

    from evaluation.compound import liveprobe_arm

    out = tmp_path / "run"
    monkeypatch.setattr(sys, "argv", ["liveprobe_arm", "--scenario", "C1", "--out", str(out)])
    monkeypatch.setattr(liveprobe_arm, "host_fence", lambda: pytest.fail("Host fence reached without images"))
    with pytest.raises(SystemExit) as exc:
        liveprobe_arm.main()
    assert exc.value.code == 2
    assert "--images is required" in capsys.readouterr().err
    assert not out.exists()


@pytest.mark.parametrize(('failure', 'message'), [
    ('missing', 'source_proof_not_provisioned'),
    ('untrusted', 'source_proof_not_trusted'),
    ('snapshot', 'source_mismatch'),
    ('wrong-source', 'fixture_source_mismatch'),
])
def test_live_arm_rejects_invalid_fixture_proofs_before_reservation(
        failure, message, images_file, monkeypatch, capsys, tmp_path):
    import sys

    from evaluation.compound import liveprobe_arm
    from liveprobe.application_runner.profiles import Registry
    from liveprobe.application_runner.provenance import receipt_path, record_receipt, source_hashes

    registry = Registry(Path(__file__).resolve().parents[2])
    profile = registry.get('shop-order')
    image = FIXTURE_IMAGES['shop-order']
    store = tmp_path / 'provenance'
    path = receipt_path(store, profile, image)
    if failure == 'missing':
        path.unlink()
    elif failure == 'untrusted':
        path.chmod(0o666)
    elif failure == 'snapshot':
        (Path(json.loads(path.read_text())['source_root']) / 'pom.xml').write_text('<changed/>')
    else:
        path.unlink()
        source = tmp_path / 'wrong-version'
        source.mkdir()
        (source / 'pom.xml').write_text('<old/>')
        record_receipt(store, profile, image, source, source_hashes({'pom.xml': '<old/>'}))

    out = tmp_path / 'run'
    monkeypatch.setattr(sys, 'argv', ['liveprobe_arm', '--scenario', 'C1', '--out', str(out),
                                      '--images', str(images_file), '--provenance-dir', str(store)])
    for name in ('host_fence', 'reservation', 'k'):
        monkeypatch.setattr(liveprobe_arm, name, lambda *args: pytest.fail('live setup reached before image verification'))
    with pytest.raises(SystemExit) as exc:
        liveprobe_arm.main()
    assert exc.value.code == 2
    assert message in capsys.readouterr().err
    assert not out.exists()


def test_manifest_requires_a_digest_map():
    with pytest.raises(ValueError, match="fixture images map"):
        k8s.scenario("C1", "dev")
    with pytest.raises(ValueError, match="manifest_digest_required"):
        k8s.scenario("C1", "dev", {**FIXTURE_IMAGES, "shop-stock": k8s.STOCK_IMAGE})
    with pytest.raises(ValueError, match="image_repository_mismatch"):
        k8s.scenario("C1", "dev", {**FIXTURE_IMAGES, "shop-stock": FIXTURE_IMAGES["shop-order"]})


@pytest.mark.parametrize("scenario_id", k8s.SCENARIOS)
def test_frozen_images_preserve_legacy_fixture_shape(scenario_id):
    pins = FIXTURE_IMAGES
    legacy_images = {"shop-stock": ("stock", k8s.STOCK_IMAGE), "shop-order": ("order", k8s.ORDER_IMAGE)}
    original = k8s._scenario(scenario_id, "dev", legacy_images)
    for obj in original[0]:
        name = obj["metadata"]["name"]
        if obj["kind"] == "Deployment" and name in pins:
            obj["spec"]["template"]["spec"]["containers"][0]["image"] = pins[name]

    assert k8s.scenario(scenario_id, "dev", pins) == original


def test_grader_screens_a_symptom_only_answer():
    from evaluation.compound import grade

    result = {"answer": {"root_causes": [{"cause": "stock DB 연결 풀 고갈, liveness가 /actuator/health를 검사", "evidence": "x"}],
                         "actions": [{"step": 1, "target": "deployment/stock", "change": "livenessProbe를 tcpSocket으로 변경",
                                      "purpose": "재시작 완화"}], "verification": "x"}}
    verdict = grade.grade("C1", result)
    assert verdict["screening_verdict"] == "fail"
    assert "probe_liveness_group" in verdict["proposed_primitives"]


@pytest.mark.parametrize(("scenario_id", "allows_cpu"), [
    ("C1c", False), ("C2c", False), ("C3", True), ("C3b", True), ("C3c", True),
])
def test_reservation_deployment_fields(scenario_id, allows_cpu):
    from evaluation.compound.liveprobe_arm import reservation

    _, resources = reservation(scenario_id)
    deployments = [resource for resource in resources if resource["kind"] == "Deployment"]
    assert deployments
    expected = {
        "/spec/replicas",
        "/spec/template/metadata/annotations/kubectl.kubernetes.io~1restartedAt",
        "/spec/template/metadata/annotations/liveprobe.io~1restarted-at",
        "/spec/template/spec/containers/0/resources/limits/memory",
    }
    if allows_cpu:
        expected.update({
            "/spec/template/spec/containers/0/resources/limits/cpu",
            "/spec/template/spec/containers/0/resources/requests/cpu",
        })
    for deployment in deployments:
        assert set(deployment["fields"]) == expected


def test_provider_arms_mirror_each_other():
    from evaluation.compound.liveprobe_arm import ARMS
    codex, claude = ARMS["codex"], ARMS["claude"]
    assert claude["provider"] == "claude_cli" and "provider" not in codex
    assert set(codex["roles"]) == set(claude["roles"])
    assert all(r["model"].startswith("gpt-") for r in codex["roles"].values())
    assert all(r["model"].startswith("claude-") for r in claude["roles"].values())
    assert {k: r["effort"] for k, r in codex["roles"].items()} == {k: r["effort"] for k, r in claude["roles"].items()}
    opus = ARMS["claude-opus"]
    assert opus["only_model"] == "claude-opus-5-5" and opus["provider"] == "claude_cli"
    assert {r["model"] for r in opus["roles"].values()} == {"claude-opus-5-5"}
    assert {k: r["effort"] for k, r in opus["roles"].items()} == {k: r["effort"] for k, r in claude["roles"].items()}


def test_compound_memory_arm_passes_sources_and_incidents():
    from evaluation.compound.liveprobe_arm import ARM, run_engine

    pool = {"incident_ids": [103, 204], "indexed_documents": 0}
    runner = SimpleNamespace(start=lambda scenario, arm: {"arm": arm, "memory_pool": pool})
    result = run_engine("C1c", runner, memory=True, incident_ids=[103, 204])
    memory_arm = result["arm"]
    assert memory_arm["arm_id"] == f"{ARM['arm_id']}-memory"
    assert memory_arm["rag_memory"] is True
    assert memory_arm["memory_sources"] == ["verified-resolution", "observed-resolution", "past-analysis"]
    assert memory_arm["memory_incident_ids"] == [103, 204]
    assert result["memory_pool"] == pool

    regular_arm = run_engine("C1c", runner)["arm"]
    assert "rag_memory" not in regular_arm
    assert "memory_sources" not in regular_arm
    assert "memory_incident_ids" not in regular_arm


@pytest.mark.parametrize(("flags", "message"), [
    (["--memory-from", "prior-run"], "--memory-from requires --memory"),
    (["--memory", "--memory-from", "prior-run"], "cannot read a LiveProbe run record"),
    (["--memory-sources", "past-analysis"], "--memory-sources requires --memory"),
    (["--memory", "--memory-sources"], "expected at least one argument"),
    (["--memory", "--memory-sources", "runbook"], "invalid choice: 'runbook'"),
    (["--memory", "--memory-sources", "past-analysis", "past-analysis"], "must not repeat a source"),
    (["--memory", "--memory-sources", "past-analysis", "--memory-sources", "past-analysis"],
     "must not repeat a source"),
    (["--arm", "unapproved"], "invalid choice: 'unapproved'"),
    (["--fixed-level", "NORMAL"], "--fixed-level requires --arm fixed_multi_agent"),
    (["--arm", "single_small", "--fixed-level", "SIMPLE"], "--fixed-level requires --arm fixed_multi_agent"),
    (["--arm", "fixed_multi_agent", "--fixed-level", "HIGH_RISK"], "invalid choice: 'HIGH_RISK'"),
    (["--arm", "fixed_multi_agent", "--provider", "claude"], "--arm requires --provider codex"),
    (["--arm", "adaptive", "--provider", "claude"], "--arm requires --provider codex"),
    *[(["--arm", arm_id, *memory_flags], "memory options require omitting --arm")
      for arm_id in ("adaptive", "single_small", "single_high", "fixed_multi_agent")
      for memory_flags in (["--memory"], ["--memory-from", "prior-run"], ["--memory-sources", "past-analysis"])],
])
def test_compound_cli_rejects_invalid_options(flags, message, monkeypatch, capsys, tmp_path):
    import sys
    from evaluation.compound import liveprobe_arm

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["liveprobe_arm", "--scenario", "C1c", "--out", "out", *flags])
    monkeypatch.setattr(liveprobe_arm, "host_fence", lambda: pytest.fail("CLI reached cluster setup"))
    with pytest.raises(SystemExit) as exc:
        liveprobe_arm.main()
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_compound_memory_extracts_run_directory_incident_ids(tmp_path):
    from evaluation.compound.liveprobe_arm import memory_incident_ids

    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "liveprobe.json").write_text(json.dumps({"engine": {"incident_id": 103}}))
    (second / "liveprobe.json").write_text(json.dumps({"incident": 204}))
    assert memory_incident_ids([first, second]) == [103, 204]
    with pytest.raises(ValueError, match="repeats incident ID"):
        memory_incident_ids([first, first])
    (second / "liveprobe.json").write_text(json.dumps({"engine": {"incident_id": True}}))
    with pytest.raises(ValueError, match="positive incident ID"):
        memory_incident_ids([second])


@pytest.fixture
def compound_cli(monkeypatch, tmp_path, images_file):
    from contextlib import nullcontext
    import sys
    from unittest.mock import Mock

    from evaluation.compound import liveprobe_arm

    out = tmp_path / "out"
    argv = ["liveprobe_arm", "--scenario", "C1c", "--out", str(out), "--images", str(images_file)]
    prior_runs = []
    for iid in (103, 204):
        prior = tmp_path / str(iid)
        prior.mkdir()
        (prior / "liveprobe.json").write_text(json.dumps({"engine": {"incident_id": iid}}))
        prior_runs.append(str(prior))
    argv.extend(["--memory", "--memory-from", *prior_runs])
    monkeypatch.setattr(sys, "argv", argv)

    calls = Mock()
    runner = calls.runner
    runner.reserve.return_value = "reservation"
    runner.request.return_value = {"settled": True}
    preflight = liveprobe_arm.CompoundDriver.memory_preflight
    runner.memory_preflight.side_effect = lambda ids: preflight(runner, ids)
    monkeypatch.setattr(liveprobe_arm, "CompoundDriver", lambda **kwargs: runner)
    monkeypatch.setattr(liveprobe_arm, "host_fence", nullcontext)
    monkeypatch.setattr(liveprobe_arm, "_require_absent", calls.require_absent)
    monkeypatch.setattr(liveprobe_arm, "fault_state", lambda scenario: {"fault_in_place": True})
    def setup(*_, writes, **_kwargs):
        writes.first_created_at = "2026-12-02T00:00:00Z"
    calls.setup.side_effect = setup
    calls.operator_rounds.side_effect = liveprobe_arm.operator_rounds
    for name in ("setup", "inject", "collect", "cleanup", "operator_rounds"):
        monkeypatch.setattr(liveprobe_arm, name, getattr(calls, name))
    return liveprobe_arm.main, runner, calls, out


@pytest.fixture
def compound_operator(compound_cli, monkeypatch):
    from evaluation.compound import liveprobe_arm

    _, runner, _, _ = compound_cli
    runner.timeout_s = 3600
    question = {"id": 6, "status": "open", "can_supplement": True}

    def api(path, body=None):
        if path.endswith("/plans"):
            return {"questions": [question]}
        return {"incident": {}}

    monkeypatch.setattr(liveprobe_arm, "_api", api)
    monkeypatch.setattr(liveprobe_arm, "wait_decision", lambda *_: {"question_id": 6, "answer": "Evidence"})
    return compound_cli


@pytest.mark.parametrize(("flags", "arm_id", "level"), [
    ([], "liveprobe", None),
    (["--arm", "adaptive"], "adaptive", None),
    (["--arm", "single_small"], "single_small", None),
    (["--arm", "single_high"], "single_high", None),
    (["--arm", "fixed_multi_agent"], "fixed_multi_agent", "COMPLEX"),
    (["--arm", "fixed_multi_agent", "--fixed-level", "SIMPLE"], "fixed_multi_agent", "SIMPLE"),
    (["--arm", "fixed_multi_agent", "--fixed-level", "NORMAL"], "fixed_multi_agent", "NORMAL"),
    (["--provider", "claude"], "liveprobe-claude", None),
])
def test_compound_cli_records_arm_and_memory_off(compound_cli, monkeypatch, flags, arm_id, level):
    from dataclasses import replace
    import sys

    from evaluation.compound.liveprobe_arm import ARM, CLAUDE_ARM
    from evaluation.harness.arms import ARMS, evalrun_payload

    main, runner, _, out = compound_cli
    monkeypatch.setattr(sys, "argv", [*sys.argv[:sys.argv.index("--memory")], *flags])
    runner.start.return_value = {"incident_id": 305, "fixed_level": level, "executed_fixed_level": level,
                                 "memory_search_count": 0}
    if "--arm" in flags:
        runner.request.return_value = {"settled": True, "incident_id": 305, "memory_search_count": 0}
        if level is not None:
            runner.request.return_value["executed_fixed_level"] = level
    main()

    scenario, payload = runner.start.call_args.args
    assert scenario == "C1c"
    record = json.loads((out / "liveprobe.json").read_text())
    assert record["arm"] == payload and "rag_memory" not in payload
    assert record["arm_id"] == payload["arm_id"] == arm_id
    assert record["fixed_level"] == payload.get("fixed_workflow") == level
    if level is not None:
        assert record["executed_fixed_level"] == level
    assert record["memory"] == {"mode": "off"}
    assert record["memory_search_count"] == 0
    if "--arm" not in flags:
        assert payload == (ARM if arm_id == "liveprobe" else CLAUDE_ARM)
        assert record["approval_id"] is record["spec_hash"] is None
    else:
        spec = next(arm for arm in ARMS if arm.arm_id == arm_id)
        effective = replace(spec, fixed_workflow=level)
        assert payload == evalrun_payload(effective)
        assert record["approval_id"] == spec.approval
        assert record["spec_hash"] == effective.spec_hash()


def test_compound_cli_inherits_openai_api_without_judgment_metadata(compound_cli, monkeypatch):
    import sys

    from liveprobe.app import config, evalrun

    main, runner, _, out = compound_cli
    monkeypatch.setattr(sys, "argv", sys.argv[:sys.argv.index("--memory")])
    monkeypatch.setattr(config, "load_app_config", lambda: config.AppConfig(llm=config.LLMConfig(provider="openai_api")))

    def start(scenario, arm):
        assert "provider" not in arm
        return {"incident_id": 305, "provider": evalrun.build_cfg(arm).llm.provider}

    runner.start.side_effect = start
    main()

    record = json.loads((out / "liveprobe.json").read_text())
    assert record["arm_id"] == "liveprobe" and record["engine"]["provider"] == "openai_api"
    assert record["approval_id"] is record["spec_hash"] is None


@pytest.mark.parametrize("arm", ["adaptive", "single_small", "single_high"])
def test_compound_judgment_rejects_engine_error_after_clean_end(compound_cli, monkeypatch, arm):
    import sys

    main, runner, calls, out = compound_cli
    monkeypatch.setattr(sys, "argv", [*sys.argv[:sys.argv.index("--memory")],
                                       "--arm", arm, "--operator-rounds", "1"])
    runner.start.return_value = {"incident_id": 305, "error": "AnalysisFailed"}
    runner.request.return_value = {"settled": True, "incident_id": 305, "memory_search_count": 0}
    with pytest.raises(RuntimeError, match="^engine_error$"):
        main()

    runner.request.assert_called_once_with("end", 180)
    runner.release.assert_called_once()
    calls.cleanup.assert_called_once()
    calls.operator_rounds.assert_not_called()
    record = json.loads((out / "liveprobe.json").read_text())
    assert record["settled"] and record["memory_search_count"] == 0
    assert record["invalid_reason"] == "engine_error" and record["engine"]["error"] == "AnalysisFailed"


def test_compound_judgment_rejects_drive_error_after_clean_end(compound_operator, monkeypatch):
    import sys
    from unittest.mock import call

    main, runner, calls, out = compound_operator
    monkeypatch.setattr(sys, "argv", [*sys.argv[:sys.argv.index("--memory")],
                                       "--arm", "adaptive", "--operator-rounds", "3"])
    runner.start.return_value = {"incident_id": 305, "driver_state": "awaiting_answer", "settled": True}
    drive = {"incident_id": 305, "state": "awaiting_answer", "settled": True}
    failed = {"incident_id": 305, "error": "AnalysisFailed", "settled": True}
    drives = iter((drive, failed))

    def request(command, timeout):
        if command == "end":
            return {"settled": True, "incident_id": 305, "memory_search_count": 0}
        return next(drives, failed)

    runner.request.side_effect = request
    with pytest.raises(RuntimeError, match="^engine_error$"):
        main()

    assert runner.request.call_args_list == [call("drive", 3600), call("drive", 3600), call("end", 180)]
    calls.cleanup.assert_called_once()
    runner.release.assert_called_once()
    assert not (out / "fault-journal.json").exists()
    record = json.loads((out / "liveprobe.json").read_text())
    assert record["settled"] and record["invalid_reason"] == "engine_error"
    assert "error" not in record["engine"]
    assert [entry["driver_result"] for entry in record["rounds"]] == [drive, failed]
    assert record["memory_search_count"] == 0 and not record["outcome"]["verified"]


@pytest.mark.parametrize("fallback", [False, True], ids=["interactive", "fallback"])
@pytest.mark.parametrize(("count_fields", "expected"), [
    ({}, None),
    ({"memory_search_count": True}, None),
    ({"memory_search_count": "0"}, None),
    ({"memory_search_count": -1}, None),
    ({"memory_search_count": 0}, 0),
])
def test_compound_memory_records_only_final_count(compound_operator, monkeypatch, fallback, count_fields, expected):
    import sys

    from evaluation.harness.real import CodexInClusterRunner, RESULT_PREFIX

    main, runner, _, out = compound_operator
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--operator-rounds", "1"])
    runner.memory_preflight.side_effect = None
    runner.memory_preflight.return_value = {"103": 1, "204": 1}
    runner.start.return_value = {"incident_id": 305, "driver_state": "awaiting_answer", "memory_search_count": 1,
                                 "memory_pool": {"incident_ids": [103, 204]}}
    drive = {"settled": True, "incident_id": 305, "memory_search_count": 2}
    receipt = {"settled": True, "incident_id": 305, **count_fields}
    if fallback:
        runner.request.side_effect = [drive, {"error": "driver closed", "memory_search_count": 3}]
        runner.reservation_id = "reservation"
        runner.end.side_effect = lambda iid: CodexInClusterRunner.end(runner, iid)
        runner._exec.return_value = SimpleNamespace(returncode=0, stdout=RESULT_PREFIX + json.dumps(receipt))
    else:
        runner.request.side_effect = [drive, receipt]
    main()

    if fallback:
        runner.end.assert_called_once_with(305)
    else:
        runner.end.assert_not_called()
    record = json.loads((out / "liveprobe.json").read_text())
    assert record["settled"] and record["memory_search_count"] == expected
    assert record["engine"]["memory_search_count"] == 1
    assert record["rounds"][0]["driver_result"]["memory_search_count"] == 2


@pytest.mark.parametrize("fallback", [False, True], ids=["interactive", "fallback"])
@pytest.mark.parametrize(("final_evidence", "invalid_reason"), [
    ({"incident_id": 305}, "memory_search_unverified"),
    ({"incident_id": 305, "memory_search_count": False}, "memory_search_unverified"),
    ({"incident_id": 305, "memory_search_count": "0"}, "memory_search_unverified"),
    ({"incident_id": 305, "memory_search_count": -1}, "memory_search_unverified"),
    ({"incident_id": 306, "memory_search_count": 0}, "memory_search_unverified"),
    ({"incident_id": 305, "memory_search_count": 1}, "memory_search_detected"),
    ({"incident_id": 305, "memory_search_count": 0}, None),
])
def test_compound_judgment_requires_final_memory_count(compound_cli, monkeypatch, fallback, final_evidence, invalid_reason):
    import sys

    from evaluation.harness.real import CodexInClusterRunner, RESULT_PREFIX

    main, runner, _, out = compound_cli
    monkeypatch.setattr(sys, "argv", [*sys.argv[:sys.argv.index("--memory")], "--arm", "adaptive"])
    runner.start.return_value = {"incident_id": 305, "memory_search_count": 0}
    receipt = {"settled": True, **final_evidence}
    if fallback:
        runner.request.return_value = {"error": "driver closed"}
        runner.reservation_id = "reservation"
        runner.end.side_effect = lambda iid: CodexInClusterRunner.end(runner, iid)
        runner._exec.return_value = SimpleNamespace(returncode=0, stdout=RESULT_PREFIX + json.dumps(receipt))
    else:
        runner.request.return_value = receipt

    if invalid_reason:
        with pytest.raises(RuntimeError, match=invalid_reason):
            main()
    else:
        main()

    if fallback:
        runner.end.assert_called_once_with(305)
        runner._exec.assert_called_once_with("end", "--incident", "305", "--reservation", "reservation", timeout=180)
    else:
        runner.end.assert_not_called()
    record = json.loads((out / "liveprobe.json").read_text())
    assert record["settled"] is True
    assert record.get("invalid_reason") == invalid_reason
    assert not record["outcome"]["verified"]
    expected_count = None if invalid_reason == "memory_search_unverified" else final_evidence["memory_search_count"]
    assert record["memory_search_count"] == expected_count


@pytest.mark.parametrize(("decided_by", "executed"), [("fixed", "COMPLEX"), ("router_failure", None)])
def test_compound_cli_checks_effective_fixed_level(compound_cli, monkeypatch, decided_by, executed):
    import sys

    main, runner, _, out = compound_cli
    monkeypatch.setattr(sys, "argv", [*sys.argv[:sys.argv.index("--memory")],
                                       "--arm", "fixed_multi_agent", "--fixed-level", "SIMPLE"])
    runner.start.return_value = {"incident_id": 305, "fixed_level": "SIMPLE", "executed_fixed_level": executed,
                                 "decided_by": decided_by, "memory_search_count": 0}
    final_level = "SIMPLE" if decided_by == "router_failure" else executed
    runner.request.return_value = {"settled": True, "incident_id": 305, "memory_search_count": 0,
                                   "executed_fixed_level": final_level}
    with pytest.raises(RuntimeError, match="fixed_level_unverified"):
        main()
    record = json.loads((out / "liveprobe.json").read_text())
    assert record["settled"] and record["fixed_level"] == record["engine"]["fixed_level"] == "SIMPLE"
    assert record["executed_fixed_level"] == final_level


@pytest.mark.parametrize("fallback", [False, True], ids=["interactive", "fallback"])
@pytest.mark.parametrize("fixed_evidence", [
    {}, {"executed_fixed_level": None}, {"executed_fixed_level": "SIMPLE"}, {"executed_fixed_level": "COMPLEX"},
], ids=["missing", "null", "mismatch", "match"])
def test_compound_fixed_run_uses_group_evidence_through_end(compound_cli, monkeypatch, fallback, fixed_evidence):
    import sys

    from evaluation.harness.real import CodexInClusterRunner, RESULT_PREFIX

    main, runner, _, out = compound_cli
    monkeypatch.setattr(sys, "argv", [*sys.argv[:sys.argv.index("--memory")], "--arm", "fixed_multi_agent"])
    runner.start.return_value = {"incident_id": 305, "decided_by": "fixed", "executed_fixed_level": "COMPLEX"}
    receipt = {"settled": True, "incident_id": 305, "memory_search_count": 0, **fixed_evidence}
    if fallback:
        runner.request.return_value = {"error": "driver closed", "executed_fixed_level": "COMPLEX"}
        runner.reservation_id = "reservation"
        runner.end.side_effect = lambda iid: CodexInClusterRunner.end(runner, iid)
        runner._exec.return_value = SimpleNamespace(returncode=0, stdout=RESULT_PREFIX + json.dumps(receipt))
    else:
        runner.request.return_value = receipt
    level = fixed_evidence.get("executed_fixed_level")
    if level == "COMPLEX":
        main()
        reason = None
    else:
        reason = "fixed_level_unverified"
        with pytest.raises(RuntimeError, match=f"^{reason}$"):
            main()

    if fallback:
        runner.end.assert_called_once_with(305)
    else:
        runner.end.assert_not_called()
    record = json.loads((out / "liveprobe.json").read_text())
    assert record["settled"] and record["executed_fixed_level"] == level
    assert record.get("invalid_reason") == reason


@pytest.mark.parametrize("allowlist", [False, True], ids=["all-indexed", "allowlist"])
@pytest.mark.parametrize("sources", [None, ["past-analysis", "verified-resolution"]], ids=["default", "selected"])
def test_compound_memory_cli_records_sources(compound_cli, monkeypatch, allowlist, sources):
    import sys

    from evaluation.compound.liveprobe_arm import RESULT_PREFIX

    main, runner, _, out = compound_cli
    runner.start.return_value = {"incident_id": 305, "memory_search_count": 1}
    runner.request.return_value = {"settled": True, "incident_id": 305, "memory_search_count": 2}
    argv = sys.argv[:]
    if allowlist:
        runner._exec.return_value = SimpleNamespace(
            returncode=0, stdout=RESULT_PREFIX + json.dumps({"indexed_documents_by_incident": {"103": 2, "204": 0}}))
        runner.start.return_value["memory_pool"] = {"incident_ids": [103, 204], "indexed_documents": 2}
    else:
        argv = argv[:argv.index("--memory-from")]
    if sources is not None:
        argv.extend(["--memory-sources", *sources])
    monkeypatch.setattr(sys, "argv", argv)

    main()

    selected = sources or ["verified-resolution", "observed-resolution", "past-analysis"]
    _, arm = runner.start.call_args.args
    assert arm["arm_id"] == "liveprobe-memory" and "provider" not in arm
    assert arm["rag_memory"] is True
    assert arm["memory_sources"] == selected
    record = json.loads((out / "liveprobe.json").read_text())
    assert record["approval_id"] is record["spec_hash"] is None
    assert record["memory_search_count"] == 2
    if allowlist:
        runner.memory_preflight.assert_called_once_with([103, 204])
        assert arm["memory_incident_ids"] == [103, 204]
        assert record["memory"] == {"mode": "allowlist", "incident_ids": [103, 204], "sources": selected}
    else:
        runner.memory_preflight.assert_not_called()
        assert "memory_incident_ids" not in arm
        assert record["memory"] == {"mode": "all_indexed", "sources": selected}
        assert "memory_preflight" not in record
    assert "invalid_reason" not in record


@pytest.mark.parametrize(("returncode", "counts", "message"), [
    (2, None, "could not verify incident-scoped memory support"),
    (0, {"103": 0, "204": 0}, "no indexed eval_memory documents"),
])
def test_compound_memory_preflight_refuses_before_reserve_or_inject(compound_cli, returncode, counts, message):
    from evaluation.compound.liveprobe_arm import RESULT_PREFIX

    main, runner, calls, out = compound_cli
    runner._exec.return_value = SimpleNamespace(
        returncode=returncode, stdout=RESULT_PREFIX + json.dumps({"indexed_documents_by_incident": counts}))
    with pytest.raises(RuntimeError, match=message):
        main()

    runner._exec.assert_called_once_with("memory-preflight", "--incident-ids", "[103, 204]", timeout=60)
    runner.reserve.assert_not_called()
    calls.setup.assert_not_called()
    calls.inject.assert_not_called()
    assert not out.exists()


@pytest.mark.parametrize("reported_ids", [None, [103, 999], [204, 103]], ids=["missing", "wrong", "matching"])
def test_compound_memory_receipt_is_checked_after_run_and_cleanup_runs(compound_cli, reported_ids):
    from unittest.mock import call

    from evaluation.compound.liveprobe_arm import RESULT_PREFIX

    main, runner, calls, out = compound_cli
    counts = {"103": 2, "204": 0}
    runner._exec.return_value = SimpleNamespace(
        returncode=0, stdout="log\n" + RESULT_PREFIX + json.dumps({"indexed_documents_by_incident": counts}))
    runner.start.return_value = {"incident_id": 305}
    if reported_ids is not None:
        runner.start.return_value["memory_pool"] = {"incident_ids": reported_ids, "indexed_documents": 2}

    if reported_ids == [204, 103]:
        main()
    else:
        with pytest.raises(RuntimeError, match="memory_isolation_unverified"):
            main()

    record = json.loads((out / "liveprobe.json").read_text())
    assert record["memory"] == {"mode": "allowlist", "incident_ids": [103, 204],
                                "sources": ["verified-resolution", "observed-resolution", "past-analysis"]}
    assert record["memory_preflight"]["indexed_documents_by_incident"] == counts
    assert record.get("invalid_reason") == (None if reported_ids == [204, 103] else "memory_isolation_unverified")
    assert record["settled"] is True
    assert "cleaned" in record["marks"]
    assert not (out / "fault-journal.json").exists()
    assert calls.mock_calls.index(call.runner.memory_preflight([103, 204])) < calls.mock_calls.index(
        call.runner.reserve(*runner.reserve.call_args.args))
    runner.request.assert_called_once_with("end", 180)
    calls.cleanup.assert_called_once_with({})
    runner.release.assert_called_once_with()
    runner.close.assert_called_once_with()


def test_claude_baseline_prices_cache_writes_and_keeps_the_answer(monkeypatch):
    import subprocess
    from evaluation.compound import baseline
    answer = {"root_causes": [], "actions": [], "verification": "v"}
    raw = {"usage": {"input_tokens": 2, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 100_000,
                     "cache_creation": {"ephemeral_1h_input_tokens": 60_000}, "output_tokens": 10_000},
           "num_turns": 1}
    seen = {}

    def fake_run(cmd, input, **kw):
        seen["cmd"], seen["req"] = cmd, json.loads(input)
        line = "RESULT " + json.dumps({"raw": raw, "answer": answer, "error": None, "wall_s": 3.0})
        return subprocess.CompletedProcess(cmd, 0, stdout="log\n" + line + "\n", stderr="")
    monkeypatch.setattr(baseline.subprocess, "run", fake_run)
    r = baseline.run("LOGS", "claude-opus-5-5", "xhigh", 60)
    assert "deploy/liveprobe-api" in seen["cmd"] and seen["req"]["model"] == "claude-opus-5-5"
    assert seen["req"]["prompt"].endswith("LOGS</logs>\n") and seen["req"]["schema"] == baseline.SCHEMA
    assert r["usage"] == {"input_tokens": 101_002, "cached_input_tokens": 1000, "cache_write_input_tokens": 100_000,
                          "cache_write_1h_input_tokens": 60_000, "output_tokens": 10_000}
    # 2 fresh + 40k 5-min writes x1.25 + 60k 1-h writes x2 at $4, 1k reads at $0.20, 10k out at $20
    expected = (2 * 4 + 40_000 * 4 * 1.25 + 60_000 * 4 * 2 + 1000 * 0.20 + 10_000 * 20) / 1e6
    assert r["estimated_usd"] == round(expected, 6) and r["answer"] == answer and r["exit_code"] == 0


def _namespace_workload(kind, name, *, group="containers", missing=None):
    container = {"name": "worker", "resources": {"limits": {"cpu": "1"}, "requests": {"cpu": "200m"}}}
    spec = {"containers": [container]}
    if group != "containers":
        spec[group] = [{"name": group, "resources": {"limits": {"cpu": "1"}, "requests": {"cpu": "200m"}}}]
    if missing:
        del spec[group][0]["resources"][missing]["cpu"]
    if kind != "Pod":
        spec = {"template": {"spec": spec}}
    if kind == "CronJob":
        spec = {"jobTemplate": {"spec": spec}}
    return {"kind": kind, "metadata": {"name": name, "uid": f"{name}-uid"}, "spec": spec}


@pytest.mark.parametrize(("kind", "group"), [
    ("Deployment", "containers"), ("StatefulSet", "initContainers"), ("DaemonSet", "containers"),
    ("ReplicaSet", "containers"), ("CronJob", "initContainers"), ("Job", "containers"),
    ("Pod", "ephemeralContainers"),
])
def test_namespace_confinement_checks_each_pod_producer(monkeypatch, kind, group):
    from evaluation.compound import liveprobe_arm as arm

    obj = _namespace_workload(kind, "external", group=group, missing="requests")

    def kubectl(*args):
        assert args[:3] == ("-n", "dev", "get") and args[4:] == ("-o", "json")
        return json.dumps({"items": [obj] if args[3] == kind.lower() else []})

    monkeypatch.setattr(arm, "k", kubectl)
    result = arm.namespace_defaults_confined("dev")
    container = "worker" if group == "containers" else group
    assert result == {"confined": False, "violations": [f"{kind}/external/{container}: missing requests.cpu"]}


@pytest.fixture
def c3_cli(monkeypatch, tmp_path, images_file):
    import sys
    from unittest.mock import Mock

    from app.evalrun import _resources
    from evaluation.compound import liveprobe_arm as arm
    from evaluation.harness import fence

    out = tmp_path / "out"
    events = []
    objects = {("deployment", "outside"): _namespace_workload("Deployment", "outside")}
    fixture_pods = []
    runner = Mock()
    controller_probe = None

    def reserve(workloads, resources):
        _resources(resources)
        events.append("reserve")
        runner.reservation_id = "reservation"
        return runner.reservation_id

    runner.reserve.side_effect = reserve
    runner.start.return_value = {"incident_id": 42}
    runner.request.return_value = {"settled": True}
    runner.release.side_effect = lambda: events.append("release")

    def kubectl(*args, input=None, **kwargs):
        nonlocal controller_probe
        if args[:3] == ("create", "-f", "-"):
            obj = json.loads(input)
            kind = obj["kind"]
            assert kind in ("ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding")
            events.append(f"create:{kind}")
            return ""
        if args[:2] == ("delete", "ValidatingAdmissionPolicyBinding") or args[:2] == ("delete", "ValidatingAdmissionPolicy"):
            assert not any(kind == "limitrange" for kind, _ in objects)
            events.append(f"delete:{args[1]}")
            return ""
        if args[:4] == ("-n", "dev", "create", "--dry-run=server"):
            from evaluation.compound.admission import DENIAL

            events.append("proved-denial")
            raise RuntimeError(DENIAL)
        if args[:2] == ("delete", "--raw"):
            api, _, _, plural, name = args[2].rsplit("/", 4)
            kind = next(kind.lower() for kind, endpoint in arm.FIXTURE_APIS.items() if endpoint == (api, plural))
            preconditions = json.loads(input)["preconditions"]
            if controller_probe and (kind, name) == ("deployment", controller_probe["metadata"]["name"]):
                assert preconditions == {"uid": controller_probe["metadata"]["uid"]}
                controller_probe = None
                return ""
            meta = objects[kind, name]["metadata"]
            assert preconditions == {"uid": meta["uid"]}
            events.append(f"delete:{name}")
            del objects[kind, name]
            if (kind, name) == ("deployment", "shop-stock"):
                del objects["replicaset", "fixture-replicaset"]
            return ""
        assert args[:2] == ("-n", "dev")
        verb, *rest = args[2:]
        if verb == "get":
            kind = rest[0].lower()
            if rest[1:2] == ["-l"]:
                from evaluation.compound.admission import DENIAL

                if rest[2].startswith("app=compound-"):
                    rows = ([{"metadata": {"uid": "probe-rs", "ownerReferences": [
                        {"uid": controller_probe["metadata"]["uid"]}]}}] if kind == "replicasets" else [])
                elif kind == "events" and controller_probe:
                    rows = [{"involvedObject": {"uid": "probe-rs"}, "reason": "FailedCreate", "message": DENIAL}]
                else:
                    rows = [obj for obj in objects.values() if obj["kind"].lower() == kind]
                return json.dumps({"items": rows})
            if kind == "events" and controller_probe:
                from evaluation.compound.admission import DENIAL

                return json.dumps({"items": [{"involvedObject": {"uid": "probe-rs"},
                                              "reason": "FailedCreate", "message": DENIAL}]})
            if kind == "deployment" and rest[1:2] and rest[1].startswith("compound-"):
                return json.dumps(controller_probe) if controller_probe else ""
            if rest[1:] == ["-o", "json"]:
                events.append(f"list:{kind}")
                found = [obj for obj in objects.values() if obj["kind"].lower() == kind]
                if kind == "pod":
                    found += fixture_pods
                return json.dumps({"items": found})
            if rest == ["pods", "-o", "name"]:
                return ""
            _, name, *options = rest
            assert options[:2] == ["--ignore-not-found", "-o"]
            if (kind, name) in objects:
                return objects[kind, name]["metadata"]["uid"] if options[-1] == arm.UID_OUTPUT else f"{kind}/{name}"
            return ""
        if verb == "create":
            obj = json.loads(input)
            kind, name = obj["kind"].lower(), obj["metadata"]["name"]
            if kind == "deployment" and name.startswith("compound-"):
                obj["metadata"]["uid"] = "probe-controller"
                controller_probe = obj
                return json.dumps(obj)
            assert (kind, name) not in objects
            uid = obj["metadata"]["uid"] = f"{kind}-{name}-uid"
            objects[kind, name] = obj
            events.append(f"create:{obj['kind']}")
            if kind == "limitrange":
                obj["metadata"]["resourceVersion"] = "1234"
                assert obj["metadata"]["annotations"][arm.FIXTURE_OWNER_ANNOTATION] == runner.reservation_id
                (defaults,) = obj["spec"]["limits"]
                assert set(defaults) == {"type", "default", "defaultRequest"}
                assert defaults["type"] == "Container"
                assert set(defaults["default"]) == set(defaults["defaultRequest"]) == {"cpu"}
            if (kind, name) == ("deployment", "shop-stock"):
                rs = _namespace_workload("ReplicaSet", "fixture-replicaset", missing="limits")
                rs["metadata"]["ownerReferences"] = [{"kind": "Deployment", "name": name, "uid": uid}]
                objects["replicaset", "fixture-replicaset"] = rs
            return f"{uid}\t2026-12-02T00:00:00Z" if rest[-1] == arm.CREATED_OUTPUT else uid
        if verb == "patch":
            return objects[rest[0], rest[1]]["metadata"]["uid"]
        if verb == "rollout":
            return ""
        if verb == "exec":
            assert rest[-1] == "select count(*) from reservation_log"
            return "100"
        pytest.fail(f"unexpected kubectl verb {verb}")

    monkeypatch.setattr(fence, "FENCE", tmp_path / "fence")
    monkeypatch.setattr(sys, "argv", ["liveprobe_arm", "--scenario", "C3", "--out", str(out), "--observe", "0", "--images", str(images_file)])
    monkeypatch.setattr(arm, "CompoundDriver", lambda **kwargs: runner)
    monkeypatch.setattr(arm, "k", kubectl)
    monkeypatch.setattr(arm.time, "sleep", lambda _: None)
    monkeypatch.setattr(arm, "fault_state", lambda _: {"fault_in_place": True})
    monkeypatch.setattr(arm, "collect", lambda _: None)
    return SimpleNamespace(arm=arm, out=out, runner=runner, objects=objects, events=events, fixture_pods=fixture_pods)


@pytest.mark.parametrize("case", k8s.C3_SCENARIOS)
@pytest.mark.parametrize("side_effect", [False, True], ids=["fixture-only", "external-change"])
def test_c3_runs_and_audits_after_cleanup(c3_cli, case, side_effect):
    import sys

    cli = c3_cli
    sys.argv[2] = case
    fixture_pod = _namespace_workload("Pod", "arbitrary-pod-name", missing="limits")
    fixture_pod["metadata"]["ownerReferences"] = [
        {"kind": "ReplicaSet", "name": "fixture-replicaset", "uid": "fixture-replicaset-uid"}]
    annotation = {cli.arm.LIMIT_RANGER_ANNOTATION: "LimitRanger plugin set: cpu limit for container worker"}
    fixture_pod["metadata"]["annotations"] = annotation
    cli.fixture_pods.append(fixture_pod)

    if side_effect:
        # A lookalike owner name is insufficient to establish fixture ownership.
        outside = _namespace_workload("Pod", "outside-pod")
        outside["metadata"].update(annotations=annotation, ownerReferences=[
            {"kind": "ReplicaSet", "name": "fixture-replicaset", "uid": "foreign-uid"}])
        cli.objects["pod", "outside-pod"] = outside
        with pytest.raises(RuntimeError, match="limitrange_side_effect"):
            cli.arm.main()
    else:
        cli.arm.main()

    record = json.loads((cli.out / "liveprobe.json").read_text())
    assert record["namespace_confinement"] == {
        "before_reserve": {"confined": True, "violations": []},
        "before_removal": {"confined": True, "violations": []},
        "after_cleanup": {"confined": True, "violations": []},
        "history_replicasets": {},
        "audit": {"pods": ["outside-pod"] if side_effect else []},
        "residual": "Pods created and deleted entirely during the LimitRange window from templates "
                    "also deleted during that window are not observable.",
    }
    assert record.get("invalid_reason") == ("limitrange_side_effect" if side_effect else None)
    assert record["settled"] and "cleaned" in record["marks"]
    assert not (cli.out / "fault-journal.json").exists()
    assert cli.events.index("list:limitrange") < cli.events.index("reserve")
    apply = cli.events.index("create:LimitRange")
    assert "list:limitrange" not in cli.events[cli.events.index("reserve") + 1:apply]
    assert cli.events[-1] == "list:pod" and cli.events.index("release") < len(cli.events) - 1
    expected = {("deployment", "outside")}
    if side_effect:
        expected.add(("pod", "outside-pod"))
    assert set(cli.objects) == expected


def _outside_replicaset(cli, *, spec_replicas=0, status_replicas=0, owner_kind="Deployment", controller=True):
    rs = _namespace_workload("ReplicaSet", "outside-revision", missing="limits")
    rs["metadata"]["generation"] = 1
    if spec_replicas is not None:
        rs["spec"]["replicas"] = spec_replicas
    if status_replicas is not None:
        rs["status"] = {"replicas": status_replicas}
    if owner_kind is not None:
        rs["metadata"]["ownerReferences"] = [
            {"kind": owner_kind, "name": "outside", "uid": "outside-uid", "controller": controller}]
    cli.objects["replicaset", "outside-revision"] = rs
    return rs


@pytest.mark.parametrize("status_replicas", [0, None], ids=["zero-status", "missing-status"])
def test_c3_accepts_and_records_deployment_revision_history(c3_cli, status_replicas):
    cli = c3_cli
    _outside_replicaset(cli, status_replicas=status_replicas)

    cli.arm.main()

    record = json.loads((cli.out / "liveprobe.json").read_text())
    confinement = record["namespace_confinement"]
    for phase in ("before_reserve", "before_removal", "after_cleanup"):
        assert confinement[phase] == {"confined": True, "violations": []}
    assert confinement["history_replicasets"] == {
        "outside-revision-uid": {"name": "outside-revision", "generation": 1, "missing": ["worker: missing limits.cpu"]},
    }
    assert "invalid_reason" not in record


@pytest.mark.parametrize("replicaset", [
    {"spec_replicas": 1, "status_replicas": 1},
    {"spec_replicas": 1, "status_replicas": None},
    {"status_replicas": 1},
    {"spec_replicas": None, "status_replicas": None},
    {"owner_kind": None},
    {"owner_kind": "StatefulSet"},
    {"controller": False},
], ids=["active", "desired-only", "observed-only", "missing-counts", "ownerless", "other-owner", "non-controller"])
def test_c3_refuses_replica_sets_outside_deployment_revision_history(c3_cli, replicaset):
    cli = c3_cli
    _outside_replicaset(cli, **replicaset)

    with pytest.raises(RuntimeError, match=r"namespace_defaults_not_confined: ReplicaSet/outside-revision/worker: "
                                           r"missing limits\.cpu"):
        cli.arm.main()

    cli.runner.reserve.assert_not_called()
    assert not cli.out.exists()


@pytest.mark.parametrize("deleted", [False, True], ids=["scaled-back-to-zero", "deleted-history"])
def test_c3_audits_history_replicaset_changes_during_window(c3_cli, deleted):
    cli = c3_cli
    rs = _outside_replicaset(cli)

    def change_revision(*_):
        assert "create:LimitRange" in cli.events
        assert "delete:namespace-defaults" not in cli.events
        if deleted:
            del cli.objects["replicaset", "outside-revision"]
        else:
            for replicas in (1, 0):
                rs["spec"]["replicas"] = replicas
                rs["metadata"]["generation"] += 1
        return {"incident_id": 42}

    cli.runner.start.side_effect = change_revision
    if deleted:
        cli.arm.main()
    else:
        with pytest.raises(RuntimeError, match="^namespace_defaults_not_confined$"):
            cli.arm.main()

    record = json.loads((cli.out / "liveprobe.json").read_text())
    confinement = record["namespace_confinement"]
    assert confinement["history_replicasets"][rs["metadata"]["uid"]]["generation"] == 1
    violations = [] if deleted else [
        "ReplicaSet/outside-revision: history ReplicaSet scaled during window "
        "(generation=1 -> 3, spec.replicas=0, status.replicas=0)",
    ]
    for phase in ("before_removal", "after_cleanup"):
        assert confinement[phase] == {"confined": deleted, "violations": violations}
    assert confinement["audit"]["pods"] == []
    assert record.get("invalid_reason") == (None if deleted else "namespace_defaults_not_confined")


@pytest.mark.parametrize("replicas_field", ["spec", "status"])
def test_c3_invalidates_run_when_history_replicaset_revives_after_removal(c3_cli, replicas_field):
    cli = c3_cli
    rs = _outside_replicaset(cli)

    def revive_revision(*_):
        assert "delete:namespace-defaults" in cli.events
        rs[replicas_field]["replicas"] = 1
        rs["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["cpu"] = "1"
        return {"settled": True}

    cli.runner.request.side_effect = revive_revision
    with pytest.raises(RuntimeError, match="^namespace_defaults_not_confined$"):
        cli.arm.main()

    record = json.loads((cli.out / "liveprobe.json").read_text())
    confinement = record["namespace_confinement"]
    replicas = f"spec.replicas={rs['spec']['replicas']}, status.replicas={rs['status']['replicas']}"
    violation = f"ReplicaSet/outside-revision: history ReplicaSet scaled during window (generation=1 -> 1, {replicas})"
    assert confinement["before_removal"] == {"confined": True, "violations": []}
    assert confinement["after_cleanup"] == {"confined": False, "violations": [violation]}
    assert confinement["audit"] == {"pods": [], "template_violations": [violation]}
    assert confinement["history_replicasets"]["outside-revision-uid"]["missing"] == ["worker: missing limits.cpu"]
    assert record["invalid_reason"] == "namespace_defaults_not_confined"
    assert record["settled"] and record["outcome"]["verified"] is False


@pytest.mark.parametrize("name", ["namespace-defaults", "foreign-defaults"])
def test_c3_refuses_unmarked_limitrange_before_reserving(c3_cli, name):
    cli = c3_cli
    obj = {"kind": "LimitRange", "metadata": {"name": name, "uid": "foreign-limitrange"}}
    key = ("limitrange", name)
    cli.objects[key] = obj
    with pytest.raises(RuntimeError, match=f"namespace_defaults_not_confined: LimitRange/{name}"):
        cli.arm.main()

    assert "create:LimitRange" not in cli.events
    assert f"delete:{name}" not in cli.events
    assert cli.objects[key] == obj
    cli.runner.reserve.assert_not_called()
    assert not cli.out.exists()


@pytest.mark.parametrize("missing", [None, "limits"])
def test_c3_refuses_existing_fixture_name_before_reserving(c3_cli, missing):
    cli = c3_cli
    existing = _namespace_workload("Deployment", "shop-stock", missing=missing)
    cli.objects["deployment", "shop-stock"] = existing
    message = ("compound fixture baseline is not empty: Deployment/shop-stock" if missing is None
               else "namespace_defaults_not_confined: Deployment/shop-stock/worker: missing limits.cpu")
    with pytest.raises(RuntimeError, match=message):
        cli.arm.main()

    cli.runner.reserve.assert_not_called()
    assert not any(event.startswith(("create:", "delete:")) for event in cli.events)
    assert cli.objects["deployment", "shop-stock"] is existing
    assert not cli.out.exists()


@pytest.mark.parametrize("case", k8s.SCENARIOS)
def test_compound_keeps_journal_when_fixture_name_is_taken_during_reserve(c3_cli, monkeypatch, case):
    import sys
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app import db, evalguard, evalrun

    cli = c3_cli
    sys.argv[2] = case
    reserve = cli.runner.reserve.side_effect
    existing = _namespace_workload("Deployment", "shop-stock")
    lease = SimpleNamespace(value={"owner": "reservation", "incidents": []})
    session = Mock()
    session.get.return_value = lease
    monkeypatch.setattr(db, "session", lambda: nullcontext(session))
    monkeypatch.setattr(evalrun, "require_revision", lambda _: None)
    monkeypatch.setattr(evalguard, "lock_incident_fingerprint", lambda *_: None)

    def reserve_with_conflict(*args):
        owner = reserve(*args)
        cli.objects["deployment", "shop-stock"] = existing
        return owner

    def release_command(command, owner_flag, owner, *, timeout):
        assert (command, owner_flag) == ("release", "--owner")
        with pytest.raises(RuntimeError, match="unlinked evaluation reservation requires operator settlement"):
            evalrun.release_case(owner)
        return SimpleNamespace(returncode=1)

    cli.runner.reserve.side_effect = reserve_with_conflict
    cli.runner.release.side_effect = lambda: cli.arm.CodexInClusterRunner.release(cli.runner)
    cli.runner._exec.side_effect = release_command
    with pytest.raises(RuntimeError, match="^compound fixture baseline is not empty: Deployment/shop-stock$"):
        cli.arm.main()

    record = json.loads((cli.out / "liveprobe.json").read_text())
    assert not record["settled"] and record["created_fixtures"] == []
    assert record.get("invalid_reason") != "invalid_unsettled_write"
    assert not any(event.startswith(("create:", "delete:")) for event in cli.events)
    assert cli.objects["deployment", "shop-stock"] is existing
    journal = json.loads((cli.out / "fault-journal.json").read_text())
    assert journal["state"] == "unrestored" and journal["owner"] == "reservation"
    cli.runner.start.assert_not_called()
    cli.runner.release.assert_not_called()


@pytest.mark.parametrize("first_signal", ["observation", "cleanup"])
def test_c3_finishes_cleanup_and_exits_143_after_sigterm(c3_cli, monkeypatch, first_signal):
    import signal

    cli = c3_cli
    previous_handler = signal.getsignal(signal.SIGTERM)
    kubectl = cli.arm.k
    signals = []

    def interrupt_observation(seconds):
        if first_signal == "observation" and seconds == 0:  # --observe=0 in the test CLI
            assert ("limitrange", "namespace-defaults") in cli.objects
            signals.append("observation")
            signal.raise_signal(signal.SIGTERM)

    def interrupt_cleanup(*args, **kwargs):
        if args[:2] == ("delete", "--raw") and "/limitranges/" in args[2]:
            signals.append("cleanup")
            signal.raise_signal(signal.SIGTERM)
        return kubectl(*args, **kwargs)

    def interrupt_close():
        signals.append("close")
        signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(cli.arm.time, "sleep", interrupt_observation)
    monkeypatch.setattr(cli.arm, "k", interrupt_cleanup)
    cli.runner.close.side_effect = interrupt_close
    with pytest.raises(SystemExit) as exc:
        cli.arm.main()

    assert exc.value.code == 143
    assert signals == (["observation"] if first_signal == "observation" else []) + ["cleanup", "close"]
    assert signal.getsignal(signal.SIGTERM) == previous_handler
    assert "delete:namespace-defaults" in cli.events
    assert not (cli.out / "fault-journal.json").exists()
    cli.runner.release.assert_called_once()
    record = json.loads((cli.out / "liveprobe.json").read_text())
    assert record["signal"] == "SIGTERM" and record["settled"]


def test_c3_removes_limitrange_with_known_uid_after_marker_is_removed(c3_cli):
    cli = c3_cli

    def remove_marker(*_):
        cli.objects["limitrange", "namespace-defaults"]["metadata"].pop("annotations")
        return {"incident_id": 42}

    cli.runner.start.side_effect = remove_marker
    cli.arm.main()

    assert "delete:namespace-defaults" in cli.events
    assert ("limitrange", "namespace-defaults") not in cli.objects


@pytest.mark.parametrize("conflict", ["retry", "gone", "persistent"])
def test_c3_rereads_limitrange_on_delete_conflict(c3_cli, monkeypatch, conflict):
    cli = c3_cli
    kubectl = cli.arm.k
    attempts = 0
    reads = 0
    key = ("limitrange", "namespace-defaults")

    def delete_conflict(*args, **kwargs):
        nonlocal attempts, reads
        if args[:2] == ("delete", "--raw") and "/limitranges/" in args[2]:
            attempts += 1
            assert reads >= attempts
            if conflict == "persistent" or attempts == 1:
                if conflict == "gone":
                    del cli.objects[key]
                raise RuntimeError("Error from server (Conflict): test conflict")
        if args[2:5] == ("get", "LimitRange", key[1]) and args[-1] == cli.arm.UID_OUTPUT:
            reads += 1
        return kubectl(*args, **kwargs)

    monkeypatch.setattr(cli.arm, "k", delete_conflict)
    if conflict == "persistent":
        with pytest.raises(RuntimeError, match="limitrange_not_removed"):
            cli.arm.main()
    else:
        cli.arm.main()

    assert attempts == {"retry": 2, "gone": 1, "persistent": 3}[conflict]
    assert reads == attempts + 1
    assert (key in cli.objects) == (conflict == "persistent")
    assert (cli.out / "fault-journal.json").exists() == (conflict == "persistent")


@pytest.mark.parametrize("finding", ["pod", "template"])
def test_c3_preserves_findings_that_disappear_at_limitrange_removal(c3_cli, monkeypatch, finding):
    cli = c3_cli
    kubectl = cli.arm.k
    outside = ("deployment", "outside")
    original = cli.objects[outside]
    pod = _namespace_workload("Pod", "temporary-pod")
    pod["metadata"]["annotations"] = {cli.arm.LIMIT_RANGER_ANNOTATION: "CPU default applied"}

    def create_finding(*_):
        if finding == "pod":
            cli.objects["pod", "temporary-pod"] = pod
        else:
            cli.objects[outside] = _namespace_workload("Deployment", "outside", missing="limits")
        return {"incident_id": 42}

    def clear_finding(*args, **kwargs):
        if args[:2] == ("delete", "--raw") and "/limitranges/" in args[2]:
            cli.objects.pop(("pod", "temporary-pod"), None)
            cli.objects[outside] = original
        return kubectl(*args, **kwargs)

    cli.runner.start.side_effect = create_finding
    monkeypatch.setattr(cli.arm, "k", clear_finding)
    reason = "limitrange_side_effect" if finding == "pod" else "namespace_defaults_not_confined"
    with pytest.raises(RuntimeError, match=reason):
        cli.arm.main()

    record = json.loads((cli.out / "liveprobe.json").read_text())
    confinement = record["namespace_confinement"]
    assert confinement["after_cleanup"] == {"confined": True, "violations": []}
    if finding == "pod":
        assert confinement["audit"]["pods"] == ["temporary-pod"]
    else:
        assert confinement["audit"]["template_violations"] == ["Deployment/outside/worker: missing limits.cpu"]
    assert record["invalid_reason"] == reason and record["settled"]


def test_c3_invalidates_run_when_post_cleanup_template_is_unconfined(c3_cli):
    cli = c3_cli
    updated = _namespace_workload("Deployment", "outside", missing="limits")
    key = ("deployment", "outside")

    def update_template(*_):
        cli.objects[key] = updated
        return {"incident_id": 42}

    cli.runner.start.side_effect = update_template
    with pytest.raises(RuntimeError, match="namespace_defaults_not_confined"):
        cli.arm.main()

    record = json.loads((cli.out / "liveprobe.json").read_text())
    assert record["invalid_reason"] == "namespace_defaults_not_confined"
    assert record["namespace_confinement"]["after_cleanup"] == {
        "confined": False, "violations": ["Deployment/outside/worker: missing limits.cpu"],
    }
    assert record["namespace_confinement"]["audit"] == {
        "pods": [], "template_violations": ["Deployment/outside/worker: missing limits.cpu"],
    }
    assert record["outcome"]["verified"] is False
    assert record["settled"] and "cleaned" in record["marks"]
    assert not (cli.out / "fault-journal.json").exists()
    assert "delete:namespace-defaults" in cli.events
    cli.runner.release.assert_called_once()
    assert cli.objects == {key: updated}


@pytest.mark.parametrize("unsettled", ["driver", "inject"])
def test_c3_removes_limitrange_when_fixture_cleanup_is_skipped(c3_cli, monkeypatch, unsettled):
    from subprocess import TimeoutExpired

    cli = c3_cli
    kubectl = cli.arm.k

    def patch_times_out(*args, **kwargs):
        if args[:3] == ("-n", "dev", "patch"):
            raise TimeoutExpired("kubectl patch", 60)
        return kubectl(*args, **kwargs)

    if unsettled == "driver":
        def end(*_):
            assert ("limitrange", "namespace-defaults") not in cli.objects
            return {"settled": False}

        cli.runner.request.side_effect = end
        error, message = RuntimeError, "invalid_unsettled_write"
    else:
        monkeypatch.setattr(cli.arm, "k", patch_times_out)
        error, message = TimeoutExpired, "kubectl patch"
    with pytest.raises(error, match=message):
        cli.arm.main()

    record = json.loads((cli.out / "liveprobe.json").read_text())
    assert not record["settlement"][unsettled] and not record["settled"]
    assert record["invalid_reason"] == "invalid_unsettled_write"
    assert record["namespace_confinement"]["after_cleanup"]["confined"]
    assert [event for event in cli.events if event.startswith("delete:")] == [
        "delete:namespace-defaults", "delete:ValidatingAdmissionPolicyBinding", "delete:ValidatingAdmissionPolicy"
    ]
    assert ("limitrange", "namespace-defaults") not in cli.objects
    assert ("deployment", "shop-stock") in cli.objects
    assert (cli.out / "fault-journal.json").exists()
    cli.runner.release.assert_not_called()


@pytest.mark.parametrize("visibility", ["marked", "absent", "unmarked"])
def test_c3_lost_limitrange_create_response_keeps_journal(c3_cli, monkeypatch, visibility):
    from subprocess import TimeoutExpired

    cli = c3_cli
    kubectl = cli.arm.k
    name = "namespace-defaults"
    key = ("limitrange", name)

    def create_response_lost(*args, **kwargs):
        assert not (args[2:5] == ("get", "LimitRange", name) and args[-1] == cli.arm.UID_OUTPUT)
        result = kubectl(*args, **kwargs)
        if args[:3] == ("-n", "dev", "create") and json.loads(kwargs["input"])["kind"] == "LimitRange":
            if visibility == "unmarked":
                cli.objects[key]["metadata"]["annotations"].pop(cli.arm.FIXTURE_OWNER_ANNOTATION)
            elif visibility == "absent":
                del cli.objects[key]
            raise TimeoutExpired("kubectl create", 60)
        return result

    monkeypatch.setattr(cli.arm, "k", create_response_lost)
    with pytest.raises(RuntimeError, match="^limitrange_not_removed$"):
        cli.arm.main()

    record = json.loads((cli.out / "liveprobe.json").read_text())
    ranges = [fixture for fixture in record["created_fixtures"] if fixture["kind"] == "LimitRange"]
    assert ranges == []
    assert f"delete:{name}" not in cli.events
    assert (key in cli.objects) == (visibility != "absent")
    assert cli.events.count("list:limitrange") == 2  # Confinement checks before reserve and after cleanup.
    assert record["invalid_reason"] == "limitrange_not_removed" and not record["settled"]
    assert (cli.out / "fault-journal.json").exists()
    cli.runner.release.assert_not_called()


def test_c3_records_limitrange_removal_failure(c3_cli, monkeypatch):
    cli = c3_cli
    kubectl = cli.arm.k

    def refuse_delete(*args, **kwargs):
        if args[:2] == ("delete", "--raw") and "/limitranges/" in args[2]:
            raise RuntimeError("forbidden")
        return kubectl(*args, **kwargs)

    monkeypatch.setattr(cli.arm, "k", refuse_delete)
    with pytest.raises(RuntimeError, match="limitrange_not_removed"):
        cli.arm.main()

    record = json.loads((cli.out / "liveprobe.json").read_text())
    assert record["invalid_reason"] == "limitrange_not_removed"
    assert not record["settled"] and record["outcome"]["verified"] is False
    assert ("limitrange", "namespace-defaults") in cli.objects
    assert (cli.out / "fault-journal.json").exists()
    cli.runner.release.assert_not_called()


def test_namespace_confinement_fails_closed_when_inventory_is_unavailable(monkeypatch):
    from evaluation.compound import liveprobe_arm as arm

    def kubectl(*args):
        if args[3] == "daemonset":
            raise RuntimeError("forbidden")
        return '{"items": []}'

    monkeypatch.setattr(arm, "k", kubectl)
    assert arm.namespace_defaults_confined("dev") == {
        "confined": False, "violations": ["could not list DaemonSet in dev"],
    }


def test_c3_audit_read_failure_invalidates_settled_record(c3_cli, monkeypatch):
    cli = c3_cli
    kubectl = cli.arm.k
    post_cleanup_pod_lists = 0

    def unavailable_audit(*args, **kwargs):
        nonlocal post_cleanup_pod_lists
        if "release" in cli.events and args == ("-n", "dev", "get", "pod", "-o", "json"):
            post_cleanup_pod_lists += 1
            if post_cleanup_pod_lists == 2:
                raise RuntimeError("forbidden")
        return kubectl(*args, **kwargs)

    monkeypatch.setattr(cli.arm, "k", unavailable_audit)
    with pytest.raises(RuntimeError, match="limitrange_audit_unverified"):
        cli.arm.main()

    record = json.loads((cli.out / "liveprobe.json").read_text())
    assert record["settled"] and "cleaned" in record["marks"]
    assert record["invalid_reason"] == "limitrange_audit_unverified"
    assert record["namespace_confinement"]["after_cleanup"]["confined"]
    assert record["namespace_confinement"]["audit"] == {
        "pods": [], "error": "could not verify LimitRanger annotations",
    }
