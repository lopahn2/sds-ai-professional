import importlib.util
import json
import re
from pathlib import Path

import pytest

from . import artifacts


def test_grade_excludes_answer_key_strings(monkeypatch):
    sentinel = "synthetic sealed pass criterion"
    keys = {"C1": {"pass_rule": sentinel, "notes": ["synthetic sealed notes"]}}
    read_text = Path.read_text
    sealed_reads = []

    def read(path, *args, **kwargs):
        if path.name in {"answer_keys.json", "answer_keys_d.json"}:
            sealed_reads.append(path.name)
            return json.dumps(keys)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    grade_path = Path(__file__).with_name("grade.py")
    spec = importlib.util.spec_from_file_location("evaluation.compound._fresh_grade", grade_path)
    assert spec is not None and spec.loader is not None
    grade = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(grade)
    assert not sealed_reads

    result = grade.grade("C1", {})

    assert sentinel not in json.dumps(result)
    assert result == {
        "scenario": "C1",
        "cause_cues": [False, False, False],
        "cause_identified": False,
        "proposed_primitives": [],
        "durable_primitive_proposed": False,
        "screening_verdict": "fail",
        "pass_rule_ref": "answer_keys.json#C1.pass_rule",
    }
    assert not sealed_reads


@pytest.mark.parametrize("publish", [artifacts.write_json, artifacts.publish_json])
@pytest.mark.parametrize("scenario", ["C1", "C2", "C3"])
def test_artifact_writer_references_legacy_grading_rules(tmp_path, publish, scenario):
    path = tmp_path / "results.json"
    row = {
        "scenario": scenario,
        "screening_verdict": "pass",
        "cause_cues": [True, False, True],
        "cause_identified": True,
        "proposed_primitives": ["synthetic primitive"],
        "durable_primitive_proposed": True,
        "pass_rule": "synthetic sealed pass criterion",
    }
    publish(path, {"trials": [row]})

    assert json.loads(path.read_text()) == {
        "trials": [{**row, "pass_rule": f"answer_keys.json#{scenario}.pass_rule"}]
    }


@pytest.mark.parametrize("publish", [artifacts.write_json, artifacts.publish_json])
def test_artifact_writer_preserves_unrelated_pass_rules(tmp_path, publish):
    path = tmp_path / "results.json"
    legacy = {
        "scenario": "C1",
        "screening_verdict": "pass",
        "cause_cues": [],
        "cause_identified": True,
        "proposed_primitives": [],
        "durable_primitive_proposed": True,
        "pass_rule": "ordinary pass criterion",
    }
    rows = [
        {"pass_rule": "ordinary pass criterion"},
        {"scenario": "C1", "pass_rule": "ordinary pass criterion"},
        {**legacy, "extra": "field"},
        {**legacy, "scenario": "unknown"},
        {"pass_rule": "ordinary pass criterion", "password": "synthetic secret"},
    ]
    publish(path, {"trials": rows})

    expected = [*rows[:-1], {**rows[-1], "password": "[REDACTED]"}]
    assert json.loads(path.read_text()) == {"trials": expected}


def _has_unreferenced_rule(raw):
    invalid = False

    def check_object(pairs):
        nonlocal invalid
        scenario = dict(pairs).get("scenario")
        valid_scenario = isinstance(scenario, str) and re.fullmatch(r"[A-Za-z0-9_-]+", scenario)
        for key, rule in pairs:
            if key == "pass_rule" and isinstance(rule, str):
                if not valid_scenario or rule != f"answer_keys.json#{scenario}.pass_rule":
                    invalid = True

    # Inspect each key, including duplicate keys a decoded dict would discard.
    json.loads(raw, object_pairs_hook=check_object)
    return invalid


def test_evidence_pass_rules_are_scenario_references():
    root = Path(__file__).resolve().parents[2] / "docs" / "evidence"
    violations = []
    for path in sorted(root.rglob("*.json")):
        raw = path.read_bytes()
        try:
            invalid = _has_unreferenced_rule(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            # Some historical .json files contain command output.
            invalid = b'"pass_rule"' in raw
        if invalid:
            violations.append(str(path.relative_to(root)))

    assert not violations, "Invalid pass-rule reference in: " + ", ".join(violations)
