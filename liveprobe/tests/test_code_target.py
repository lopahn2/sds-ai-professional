"""A source-only code-defect candidate can cite a caller's own configuration: target, grounding and hand-off pin."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from app import remediation_plans as RP
from app.application.safety import sha
from app.code_defect_handoff import code_target, handoff_evidence, located_retry_rows

A_IMAGE = "registry.local/svc-a@sha256:" + "a" * 64
B_IMAGE = "registry.local/svc-b@sha256:" + "b" * 64
C_IMAGE = "registry.local/svc-c@sha256:" + "c" * 64
PROPS = "src/main/resources/application-edge.properties"
LEAK = {"file": "src/main/java/acme/Store.java", "method": "load", "line": 7,
        "excerpt": ["7: Connection c = pool.getConnection();"]}


def caller(image, key="acme.client.target", retries=3, source="receipt_verified"):
    lines = [f"{key}.retries={retries}", f"{key}.backoff-ms=0"]
    return {"source": source, "image": image, "env": {}, "properties": {"application-edge.properties": lines},
            "retry_settings": [{"setting": f"{key}.retries", "retries": retries, "backoff": "0",
                                "kind": "retry_without_backoff", "file": PROPS, "line": 1, "excerpt": lines}]}


def analysis(**callers):
    workload = {"source": "receipt_verified", "image": A_IMAGE, "env": {},
                "properties": {"application.properties": ["acme.pool.size=6"]},
                "connection_leaks": [LEAK], "retry_settings": []}
    return {"items": [{"source": "source", "target": "dev/svc-a"}],
            "source_view": {"workload": workload, "callers": callers or {"svc-b": caller(B_IMAGE)},
                            "dependencies": {}}}


def candidate(*quotes, refs=("E12_source",), ref="E12_source"):
    return {"cause": "The caller retries the target without backoff.", "evidence_refs": list(refs),
            "verified_quotes": [{"ref": ref, "quote": quote} for quote in quotes]}


STORED_ORDER = '"setting": "acme.client.target.retries", "retries": 3, "backoff": "0", "kind": "retry_without_backoff"'
# Postgres JSONB renders keys shorter-first, so verified quotes can come in another order.
JSONB_ORDER = '"kind": "retry_without_backoff", "line": 1, "backoff": "0", "retries": 3'
PROPERTIES_LINES = '"acme.client.target.retries=3", "acme.client.target.backoff-ms=0"'


@pytest.mark.parametrize("quote", [STORED_ORDER, JSONB_ORDER, PROPERTIES_LINES, "acme.client.target.retries=3"])
@pytest.mark.parametrize("ref", ["E12", "E12_source"])
def test_unique_caller_hit_names_the_caller_in_any_key_order(quote, ref):
    assert code_target(analysis(), candidate(quote, refs=(ref,), ref=ref)) == "svc-b"


def test_quote_that_also_hits_the_workload_is_ignored():
    view = analysis()
    view["source_view"]["workload"]["properties"]["application.properties"].append("acme.client.target.retries=3")
    assert code_target(view, candidate("acme.client.target.retries=3")) is None
    # A workload-only quote next to a caller quote leaves two sections: no single target.
    assert code_target(analysis(), candidate(STORED_ORDER, "Connection c = pool.getConnection()")) is None
    # Quotes that hit nothing, or are too short, do not count either way.
    assert code_target(analysis(), candidate(STORED_ORDER, "absent text", "=3")) == "svc-b"


def test_two_callers_resolve_to_none():
    same = analysis(**{"svc-b": caller(B_IMAGE), "svc-c": caller(C_IMAGE)})
    assert code_target(same, candidate(STORED_ORDER)) is None
    split = analysis(**{"svc-b": caller(B_IMAGE), "svc-c": caller(C_IMAGE, key="acme.client.other")})
    assert code_target(split, candidate(STORED_ORDER)) == "svc-b"
    assert code_target(split, candidate(STORED_ORDER, "acme.client.other.retries=3")) is None


@pytest.mark.parametrize("refs", [(), ("E12_source", "E8_code_refs"), ("E21_investigation",), ("E8",)])
def test_non_source_citations_resolve_to_none(refs):
    assert code_target(analysis(), candidate(STORED_ORDER, refs=refs)) is None


def test_unverified_or_unpinned_or_unlocated_callers_are_not_targets():
    for section in (caller(B_IMAGE, source="source_running_digest_mismatch"),
                    caller("registry.local/svc-b:1.0"),
                    {**caller(B_IMAGE), "retry_settings": [
                        {k: v for k, v in caller(B_IMAGE)["retry_settings"][0].items() if k != "line"}]},
                    {**caller(B_IMAGE), "retry_settings": [
                        {**caller(B_IMAGE)["retry_settings"][0], "file": "src/main/java/acme/Client.java"}]}):
        assert not located_retry_rows(section)
        assert code_target(analysis(**{"svc-b": section}), candidate(STORED_ORDER)) is None


class Session:
    def __init__(self, latest=None):
        self.latest = latest

    def scalar(self, query):
        return self.latest

    def scalars(self, query):
        return []


def incident(*candidates):
    return SimpleNamespace(id=1, namespace="dev", workload="svc-a", handoff={"root_cause_candidates": list(candidates)})


@pytest.fixture
def frozen(monkeypatch):
    state = {"analysis": analysis()}
    monkeypatch.setattr(RP.PlanService, "_analysis_collection", staticmethod(lambda s, inc: state["analysis"]))
    return state


def test_caller_candidate_is_grounded_on_the_caller_rows_and_names_the_target(frozen):
    root = candidate(JSONB_ORDER)
    facts = RP.PlanService._code_defect_facts(Session(), incident(root))
    row = frozen["analysis"]["source_view"]["callers"]["svc-b"]["retry_settings"][0]
    assert facts["target_workload"] == "svc-b"
    assert facts["evidence_refs"] == ["E12_source"]
    assert facts["evidence_keys"] == [sha([row["file"], row["line"], row["excerpt"]])]
    assert sha([LEAK["file"], LEAK["line"], LEAK["excerpt"]]) not in facts["evidence_keys"]


def test_caller_candidate_without_workload_leaks_is_still_grounded(frozen):
    frozen["analysis"]["source_view"]["workload"]["connection_leaks"] = []
    assert RP.PlanService._code_defect_facts(Session(), incident(candidate(STORED_ORDER)))["target_workload"] == "svc-b"
    # Without a caller target the same candidate has no source grounding, as before.
    assert RP.PlanService._code_defect_facts(Session(), incident(candidate("absent text"))) is None


def test_workload_candidate_is_unchanged(frozen):
    from app.code_defect_handoff import candidate_digest

    root = candidate("Connection c = pool.getConnection()")
    root["cause"] = "The store leaves a connection open."
    facts = RP.PlanService._code_defect_facts(Session(), incident(root))
    assert facts == {"candidate": root["cause"], "evidence_refs": ["E12_source"], "verifier": None,
                     "candidate_sha256": candidate_digest(root),
                     "candidate_keys": [sha([root["cause"], ["E12_source"]])],
                     "evidence_keys": [sha([LEAK["file"], LEAK["line"], LEAK["excerpt"]])]}


def target_facts(frozen):
    return {**RP.PlanService._code_defect_facts(Session(), incident(candidate(STORED_ORDER)))}


def test_handoff_cites_the_caller_rows_pinned_to_the_caller_image(frozen):
    facts = target_facts(frozen)
    latest = SimpleNamespace(payload=deepcopy(frozen["analysis"]["source_view"]))
    text, image, refusal = handoff_evidence(Session(latest), incident(), facts,
                                            {"image_repository": "registry.local/svc-b"})
    assert refusal is None and image == B_IMAGE
    assert f"E12_source: {PROPS}:1" in text and "acme.client.target.backoff-ms=0" in text
    assert LEAK["file"] not in text
    # The incident workload's profile cannot pin the caller's image.
    assert handoff_evidence(Session(latest), incident(), facts, {"image_repository": "registry.local/svc-a"}) == (
        None, None, "running_source_digest_unobserved")


def test_handoff_refuses_a_changed_caller_digest(frozen):
    facts = target_facts(frozen)
    payload = deepcopy(frozen["analysis"]["source_view"])
    payload["callers"]["svc-b"]["image"] = "registry.local/svc-b@sha256:" + "d" * 64
    assert handoff_evidence(Session(SimpleNamespace(payload=payload)), incident(), facts,
                            {"image_repository": "registry.local/svc-b"})[2] == "running_source_digest_changed"


@pytest.mark.parametrize("change", ["mixed_e8", "mixed_investigation", "unverified", "unlocated", "declared_frames"])
def test_handoff_refuses_mixed_citations_and_unverified_caller_sections(frozen, change):
    facts = target_facts(frozen)
    section = frozen["analysis"]["source_view"]["callers"]["svc-b"]
    kwargs = {}
    if change == "mixed_e8":
        facts["evidence_refs"] = ["E12_source", "E8_code_refs"]
    elif change == "mixed_investigation":
        facts["evidence_refs"] = ["E12_source", "E21_investigation"]
    elif change == "unverified":
        section["source"] = "source_running_digest_mismatch"
    elif change == "unlocated":
        section["retry_settings"] = [{k: v for k, v in row.items() if k not in ("file", "line", "excerpt")}
                                     for row in section["retry_settings"]]
    else:
        kwargs["declared_frames"] = [{"file": PROPS, "line": 1}]
    assert handoff_evidence(Session(), incident(), facts, {"image_repository": "registry.local/svc-b"}, **kwargs) == (
        None, None, "code_evidence_not_pinned_to_running_image")


def test_handoff_without_target_keeps_citing_the_workload(frozen):
    root = candidate("Connection c = pool.getConnection()")
    facts = RP.PlanService._code_defect_facts(Session(), incident(root))
    assert "target_workload" not in facts
    text, image, refusal = handoff_evidence(Session(), incident(), facts, {"image_repository": "registry.local/svc-a"})
    assert refusal is None and image == A_IMAGE
    assert f"E12_source: {LEAK['file']}:{LEAK['line']}" in text and PROPS not in text


NAME_KEY = '"callers": {"svc-b": {"source": "receipt_verified"'


def test_quote_through_the_caller_name_counts_with_a_row_quote():
    assert code_target(analysis(), candidate(NAME_KEY, STORED_ORDER)) == "svc-b"


@pytest.mark.parametrize("quote", [NAME_KEY, B_IMAGE, f'"image": "{B_IMAGE}"', '"svc-b": {"source": "receipt_verified"'])
def test_name_or_digest_alone_never_selects_a_caller(quote):
    assert code_target(analysis(), candidate(quote)) is None


def test_env_value_alone_never_selects_a_caller():
    view = analysis(**{"svc-b": {**caller(B_IMAGE), "env": {"ACME_REGION": "zone-west-9"}}})
    assert code_target(view, candidate('"ACME_REGION": "zone-west-9"')) is None
    assert code_target(view, candidate('"ACME_REGION": "zone-west-9"', STORED_ORDER)) == "svc-b"


LEAK_CAUSE = "The store leaves a connection open."
RETRY_CAUSE = "The caller retries the target without backoff."
LEAK_QUOTE = "Connection c = pool.getConnection()"


def supported(*pairs):
    return [{"ref": "E12_source", "quote": quote, "supports": cause} for quote, cause in pairs]


def test_quotes_with_supports_stay_with_their_own_candidate():
    quotes = supported((LEAK_QUOTE, LEAK_CAUSE), (STORED_ORDER, RETRY_CAUSE))
    leak = {"cause": LEAK_CAUSE, "evidence_refs": ["E12_source"], "verified_quotes": quotes}
    retry = {"cause": RETRY_CAUSE, "evidence_refs": ["E12_source"], "verified_quotes": quotes}
    assert code_target(analysis(), leak) is None
    assert code_target(analysis(), retry) == "svc-b"
    # Quotes that support another cause do not count at all.
    assert code_target(analysis(), {**retry, "verified_quotes": supported((STORED_ORDER, LEAK_CAUSE))}) is None


def test_workload_leak_candidate_is_never_retargeted(frozen):
    quotes = supported((LEAK_QUOTE, LEAK_CAUSE), (STORED_ORDER, RETRY_CAUSE))
    leak = {"cause": LEAK_CAUSE, "evidence_refs": ["E12_source"], "verified_quotes": quotes}
    retry = {"cause": RETRY_CAUSE, "evidence_refs": ["E12_source"], "verified_quotes": quotes}
    facts = RP.PlanService._code_defect_facts(Session(), incident(leak, retry))
    assert facts["candidate"] == LEAK_CAUSE and "target_workload" not in facts
    assert facts["evidence_keys"] == [sha([LEAK["file"], LEAK["line"], LEAK["excerpt"]])]
    facts = RP.PlanService._code_defect_facts(Session(), incident(retry, leak))
    assert facts["candidate"] == RETRY_CAUSE and facts["target_workload"] == "svc-b"


@pytest.mark.parametrize("payload", [{"workload": {"image": A_IMAGE}, "callers": {}},
                                     {"workload": {"image": A_IMAGE}, "callers": {"svc-b": {"source": "x"}}},
                                     None])
def test_handoff_fails_closed_when_the_latest_source_lacks_the_caller(frozen, payload):
    facts = target_facts(frozen)
    assert handoff_evidence(Session(SimpleNamespace(payload=payload)), incident(), facts,
                            {"image_repository": "registry.local/svc-b"}) == (
        None, None, "running_source_digest_changed")


def test_an_unlocated_caller_with_the_same_setting_keeps_the_quote_ambiguous():
    located = {"source": "receipt_verified", "image": "registry.example/svc-b@sha256:" + "b" * 64,
               "properties": {"application-b.properties": ["acme.client.target.retries=3"]},
               "retry_settings": [{"setting": "acme.client.target.retries", "retries": 3, "backoff": None,
                                   "kind": "retry_without_backoff",
                                   "file": "src/main/resources/application-b.properties", "line": 1,
                                   "excerpt": ["acme.client.target.retries=3"]}]}
    unlocated = {"source": "receipt_verified", "image": "registry.example/svc-c@sha256:" + "c" * 64,
                 "properties": {"application-c.properties": ["acme.client.target.retries=3"]},
                 "retry_settings": [{"setting": "acme.client.target.retries", "retries": 3, "backoff": None,
                                     "kind": "retry_without_backoff"}]}
    analysis = {"source_view": {"workload": {"source": "receipt_verified"},
                                "callers": {"svc-b": located, "svc-c": unlocated}}}
    candidate = {"evidence_refs": ["E12_source"], "cause": "x",
                 "verified_quotes": [{"ref": "E12_source", "quote": "acme.client.target.retries=3"}]}
    assert code_target(analysis, candidate) is None
    del analysis["source_view"]["callers"]["svc-c"]
    assert code_target(analysis, candidate) == "svc-b"


# Closing-78: the caller's retry configuration cited through LiveProbe's own finding (E10) instead of E12.

FINDING = ('"kind": "caller_retry_without_backoff", "caller": "svc-b", "setting": "acme.client.target.retries", '
           '"retries": 3, "backoff": "0"')
FINDING_JSONB = ('"kind": "caller_retry_without_backoff", "caller": "svc-b", "backoff": "0", "retries": 3, '
                 '"setting": "acme.client.target.retries"')
METRIC = '"utilization_of_limit": 0.93, "throttled_period_ratio": 0.91'
LOG_LINE = "attempt 2/4 failed: 503"


def finding_candidate(*quotes, refs=("E10_findings", "E13_related_logs"), cause="svc-b retries failed calls at once.",
                      extra=()):
    return {"cause": cause, "evidence_refs": list(refs),
            "verified_quotes": [{"ref": "E10_findings", "quote": quote} for quote in quotes or (FINDING,)] + list(extra)}


@pytest.mark.parametrize("quote", [FINDING, FINDING_JSONB, '{"findings": [{' + FINDING + "}]}",
                                   '"kind": "caller_retry_without_backoff", "caller": "svc-b", "setting":'])
@pytest.mark.parametrize("ref", ["E10", "E10_findings"])
def test_finding_quote_names_the_caller(quote, ref):
    from app.code_defect_handoff import cites_caller_retry_finding, finding_target

    root = {"cause": "svc-b retries failed calls at once.", "evidence_refs": [ref, "E13_related_logs"],
            "verified_quotes": [{"ref": ref, "quote": METRIC}, {"ref": ref, "quote": quote},
                                {"ref": "E13_related_logs", "quote": LOG_LINE}]}
    assert cites_caller_retry_finding(root) and finding_target(analysis(), root) == "svc-b"
    # The source-only rule is unchanged: this candidate is not one.
    assert code_target(analysis(), root) is None


def test_finding_route_needs_one_located_verified_caller_named_in_the_cause():
    from app.code_defect_handoff import cites_caller_retry_finding, finding_target

    other = FINDING.replace("svc-b", "svc-c")
    two = analysis(**{"svc-b": caller(B_IMAGE), "svc-c": caller(C_IMAGE)})
    assert finding_target(two, finding_candidate(FINDING, other)) is None  # two callers named
    assert finding_target(two, finding_candidate(FINDING)) == "svc-b"      # one named, although two exist
    assert finding_target(analysis(), finding_candidate(other)) is None    # a caller the source view does not hold
    # A finding of another setting than the caller's located rows, an unverified or unpinned or unlocated section.
    assert finding_target(analysis(), finding_candidate(FINDING.replace("target.retries", "other.retries"))) is None
    for section in (caller(B_IMAGE, source="source_running_digest_mismatch"), caller("registry.local/svc-b:1.0"),
                    {**caller(B_IMAGE), "retry_settings": [
                        {k: v for k, v in caller(B_IMAGE)["retry_settings"][0].items() if k != "line"}]}):
        assert finding_target(analysis(**{"svc-b": section}), finding_candidate()) is None
    # The cause must name the caller: a capacity candidate that only quotes the finding as context is not a target.
    assert finding_target(analysis(), finding_candidate(cause="The CPU limit throttles the service.")) is None
    assert finding_target(analysis(), {**finding_candidate(cause="CPU limit."), "cause_ko": "svc-b가 재시도합니다."}) == "svc-b"
    # No finding quote, the kind without a caller, or the quote under another reference: nothing is named.
    assert not cites_caller_retry_finding(finding_candidate(METRIC))
    assert finding_target(analysis(), finding_candidate(METRIC)) is None
    assert finding_target(analysis(), finding_candidate('"kind": "caller_retry_without_backoff"')) is None
    moved = finding_candidate()
    moved["verified_quotes"] = [{"ref": "E13_related_logs", "quote": FINDING}]
    assert not cites_caller_retry_finding(moved) and finding_target(analysis(), moved) is None


@pytest.mark.parametrize("refs", [("E10_findings", "E12_source"), ("E10_findings", "E12"),
                                  ("E10_findings", "E8_code_refs"), ("E10_findings", "E21_investigation"),
                                  ("E13_related_logs",), ()])
def test_finding_route_is_closed_for_candidates_with_their_own_code_references(refs):
    from app.code_defect_handoff import finding_target

    assert finding_target(analysis(), finding_candidate(refs=refs)) is None


def test_supports_filter_applies_to_finding_quotes():
    from app.code_defect_handoff import finding_target

    root = finding_candidate()
    root["verified_quotes"] = [{"ref": "E10_findings", "quote": FINDING, "supports": "another cause"}]
    assert finding_target(analysis(), root) is None
    root["verified_quotes"][0]["supports"] = root["cause"]
    assert finding_target(analysis(), root) == "svc-b"


def test_finding_candidate_is_grounded_on_the_caller_rows_like_a_source_candidate(frozen):
    from app.code_defect_handoff import candidate_digest

    capacity = {"cause": "The CPU limit throttles the service.", "evidence_refs": ["E2_pods", "E10_findings"],
                "verified_quotes": [{"ref": "E10_findings", "quote": METRIC}]}
    root = finding_candidate(METRIC, FINDING, extra=[{"ref": "E13_related_logs", "quote": LOG_LINE}])
    facts = RP.PlanService._code_defect_facts(Session(), incident(capacity, root))
    row = frozen["analysis"]["source_view"]["callers"]["svc-b"]["retry_settings"][0]
    assert facts == {"candidate": root["cause"], "evidence_refs": ["E12_source"], "verifier": None,
                     "candidate_sha256": candidate_digest(root),
                     "candidate_keys": [sha([root["cause"], ["E12_source"]])],
                     "evidence_keys": [sha([row["file"], row["line"], row["excerpt"]])],
                     "target_workload": "svc-b"}
    # The capacity candidate alone, and a finding candidate whose caller is not located, are no code defect.
    assert RP.PlanService._code_defect_facts(Session(), incident(capacity)) is None
    frozen["analysis"]["source_view"]["callers"]["svc-b"]["source"] = "source_running_digest_mismatch"
    assert RP.PlanService._code_defect_facts(Session(), incident(capacity, root)) is None


def test_finding_candidate_hands_off_the_caller_rows_pinned_to_the_caller_image(frozen):
    facts = {**RP.PlanService._code_defect_facts(Session(), incident(finding_candidate()))}
    latest = SimpleNamespace(payload=deepcopy(frozen["analysis"]["source_view"]))
    text, image, refusal = handoff_evidence(Session(latest), incident(), facts,
                                            {"image_repository": "registry.local/svc-b"})
    assert refusal is None and image == B_IMAGE
    assert f"E12_source: {PROPS}:1" in text and "acme.client.target.backoff-ms=0" in text and LEAK["file"] not in text


def test_finding_route_reads_the_analysis_only_when_a_candidate_quotes_the_finding(monkeypatch):
    calls = []
    monkeypatch.setattr(RP.PlanService, "_analysis_collection",
                        staticmethod(lambda s, inc: calls.append(1) or analysis()))
    capacity = {"cause": "The CPU limit throttles the service.", "evidence_refs": ["E2_pods", "E10_findings"],
                "verified_quotes": [{"ref": "E10_findings", "quote": METRIC}]}
    assert RP.PlanService._code_defect_facts(Session(), incident(capacity)) is None and not calls
    assert RP.PlanService._code_defect_facts(Session(), incident(finding_candidate()))["target_workload"] == "svc-b"
    assert calls == [1]


@pytest.mark.parametrize("refs", [("E12_source", "E13_related_logs"), ("E12", "E13_related_logs", "E10_findings"),
                                  ("E12_source", "E6_metrics", "E8")])
def test_source_cited_next_to_non_code_evidence_still_names_the_caller(frozen, refs):
    source = refs[0]
    root = {"cause": "svc-b retries failed calls at once.", "evidence_refs": list(refs),
            "verified_quotes": [{"ref": source, "quote": PROPERTIES_LINES, "supports": "svc-b retries failed calls at once."},
                                {"ref": "E13_related_logs", "quote": LOG_LINE,
                                 "supports": "svc-b retries failed calls at once."}]}
    assert code_target(analysis(), root) == "svc-b"
    facts = RP.PlanService._code_defect_facts(Session(), incident(root))
    row = frozen["analysis"]["source_view"]["callers"]["svc-b"]["retry_settings"][0]
    assert facts["target_workload"] == "svc-b" and facts["evidence_refs"] == ["E12_source"]
    assert facts["evidence_keys"] == [sha([row["file"], row["line"], row["excerpt"]])]
    latest = SimpleNamespace(payload=deepcopy(frozen["analysis"]["source_view"]))
    text, image, refusal = handoff_evidence(Session(latest), incident(), facts, {"image_repository": "registry.local/svc-b"})
    assert refusal is None and image == B_IMAGE and f"E12_source: {PROPS}:1" in text


def test_a_workload_candidate_with_logs_next_to_the_source_is_not_moved_to_a_caller(frozen):
    root = {"cause": "The store leaves a connection open.", "evidence_refs": ["E12_source", "E13_related_logs"],
            "verified_quotes": [{"ref": "E12_source", "quote": "Connection c = pool.getConnection()"},
                                {"ref": "E13_related_logs", "quote": LOG_LINE}]}
    assert code_target(analysis(), root) is None
    facts = RP.PlanService._code_defect_facts(Session(), incident(root))
    assert "target_workload" not in facts and facts["evidence_refs"] == ["E12_source"]
    assert facts["evidence_keys"] == [sha([LEAK["file"], LEAK["line"], LEAK["excerpt"]])]
    # Quotes that hit both the workload and a caller stay without a target.
    both = {**root, "verified_quotes": root["verified_quotes"] + [{"ref": "E12_source", "quote": PROPERTIES_LINES}]}
    assert code_target(analysis(), both) is None


def test_a_candidate_that_is_not_source_only_must_name_the_caller_in_its_cause(frozen):
    """Review of closing-78: a capacity candidate quoting the caller's rows as context is not moved to the caller."""
    from app.code_defect_handoff import finding_target

    capacity = {"cause": "The CPU limit throttles the service.", "evidence_refs": ["E12_source", "E6_metrics"],
                "verified_quotes": [{"ref": "E12_source", "quote": PROPERTIES_LINES}]}
    assert code_target(analysis(), capacity) is None
    # As before closing-78, such a candidate is grounded on the workload's own source, or on nothing without a leak.
    assert "target_workload" not in RP.PlanService._code_defect_facts(Session(), incident(capacity))
    frozen["analysis"]["source_view"]["workload"]["connection_leaks"] = []
    assert RP.PlanService._code_defect_facts(Session(), incident(capacity)) is None
    # The same quote in a source-only candidate keeps the behaviour it had before closing-78.
    assert code_target(analysis(), {**capacity, "evidence_refs": ["E12_source"]}) == "svc-b"
    # The name counts as a whole word in either language; part of another workload's name does not count.
    for cause, expected in (("svc-bank retries failed calls.", None), ("svc-b-batch retries failed calls.", None),
                            ("svc-b's retries multiply the load.", "svc-b"), ("`SVC-B` retries at once.", "svc-b"),
                            ("svc-b는 대기 없이 재시도합니다.", "svc-b")):
        assert code_target(analysis(), {**capacity, "cause": cause}) == expected
        assert finding_target(analysis(), finding_candidate(cause=cause)) == expected
    assert code_target(analysis(), {**capacity, "cause_ko": "svc-b가 재시도합니다."}) == "svc-b"


# Closing-79: a candidate can cite the workload's own located leak rows through LiveProbe's connection-leak finding.
# The quote shapes are the ones analysts produced on 2026-12-15, with neutral names: the whole finding, a part
# without kind and file (the shape that was not grounded), the exits alone, and a quote cut at 160 characters.
STORE = {"file": "src/main/java/acme/stock/Store.java", "method": "load", "line": 7, "acquired": 8,
         "caught": ["SQLException"], "closed_at_lines": [15], "exits_without_close": ["throw new StoreBusy"],
         "excerpt": ["7: Item load(String key) throws SQLException {", "8: Connection c = pool.getConnection();"]}
QUOTA = {"file": "src/main/java/acme/stock/QuotaBook.java", "method": "check", "line": 21, "acquired": 22,
         "caught": [], "closed_at_lines": [30], "exits_without_close": ["throw new QuotaPending"],
         "excerpt": ["21: void check(String key) throws SQLException {", "22: Connection d = pool.getConnection();"]}
LONG = {**STORE, "file": "src/main/java/com/acme/shopfront/stock/internal/ledger/Store.java"}
STORE_CAUSE = "Store.load can exhaust the pool by leaving a borrowed JDBC connection open when it throws StoreBusy."
QUOTA_CAUSE = "QuotaBook.check can exhaust the pool by leaving a borrowed JDBC connection open on QuotaPending."
POOL_TREND = '"first": 0.0, "last": 0.0, "min": 0.0, "max": 4.0'


def exits(row):
    return '"exits_without_close": ' + json.dumps(row["exits_without_close"])


def part(row):
    return f'"method": "{row["method"]}", "line": {row["line"]}, ' + exits(row)


def whole(row):
    return f'"kind": "source_connection_leak", "file": "{row["file"]}", ' + part(row)


def jsonb(row):
    return (f'"file": "{row["file"]}", "kind": "source_connection_leak", "line": {row["line"]}, '
            f'"method": "{row["method"]}"')


def leaks(frozen, *rows):
    workload = frozen["analysis"]["source_view"]["workload"]
    workload["connection_leaks"] = [deepcopy(row) for row in rows or (STORE, QUOTA)]
    return frozen["analysis"]


def leak_candidate(*quotes, refs=("E10_findings",), cause=STORE_CAUSE, extra=()):
    """A candidate as agent_groups._candidate_with_quotes leaves it: verified E10 quotes carry no `supports` and
    every candidate that cites E10 has all of them."""
    return {"cause": cause, "evidence_refs": list(refs),
            "verified_quotes": [{"ref": "E10_findings", "quote": quote}
                                for quote in quotes or (part(STORE), part(QUOTA))] + list(extra)}


def caller_retry_source_candidate():
    return {"cause": "svc-b retries three times with zero backoff.", "evidence_refs": ["E12_source"],
            "verified_quotes": [{"ref": "E12_source", "quote": STORED_ORDER}]}


def row_keys(*rows):
    return sorted(sha([row["file"], row["line"], row["excerpt"]]) for row in rows)


@pytest.mark.parametrize("quote", [whole(STORE), part(STORE), exits(STORE), jsonb(STORE),
                                   '{"findings": [{' + whole(STORE) + "}]}", '{"findings": [{' + jsonb(STORE) + "}]}",
                                   '"method": "load", ' + exits(STORE),
                                   '"kind": "source_connection_leak", "file": "' + STORE["file"] + '"'])
@pytest.mark.parametrize("ref", ["E10", "E10_findings"])
def test_leak_finding_quote_cites_the_located_leak_row(frozen, quote, ref):
    from app.code_defect_handoff import cites_connection_leak_finding, leak_finding_rows

    root = {"cause": STORE_CAUSE, "evidence_refs": [ref, "E6_metrics"],
            "verified_quotes": [{"ref": ref, "quote": METRIC}, {"ref": ref, "quote": quote}]}
    assert cites_connection_leak_finding(root)
    assert leak_finding_rows(leaks(frozen), root) == [STORE]
    assert code_target(frozen["analysis"], root) is None  # The caller routes stay closed for it.


def test_a_leak_finding_quote_cut_at_the_stored_length_names_its_row_or_nothing(frozen):
    from app.code_defect_handoff import QUOTE_LIMIT, leak_finding_rows

    seen = set()
    for pad in range(130):  # Move the cut through the exits, line, method and file fields.
        row = {**STORE, "file": f"src/main/java/acme/{'x' * pad}/Store.java"}
        if len(whole(row)) <= QUOTE_LIMIT:
            continue
        quote = whole(row)[:QUOTE_LIMIT]  # As agent_groups.check_citations stores a long verified quote.
        found = leak_finding_rows(leaks(frozen, row, QUOTA), leak_candidate(quote))
        # The last field may be partial and is not read: the row is named only by a file field with its comma.
        assert found == ([row] if f'"file": "{row["file"]}",' in quote else []), quote
        seen.add(bool(found))
    assert seen == {True, False}
    assert len(whole(LONG)) > QUOTE_LIMIT
    assert leak_finding_rows(leaks(frozen, LONG, QUOTA), leak_candidate(whole(LONG)[:QUOTE_LIMIT])) == [LONG]


def test_run6_shape_grounds_the_first_leak_candidate_on_the_workload_rows(frozen):
    from app.code_defect_handoff import candidate_digest

    leaks(frozen)
    retry = caller_retry_source_candidate()
    for refs, quotes in ((("E10_findings",), ()),
                         (("E10_findings", "E30_database_activity"), (part(STORE), part(QUOTA), POOL_TREND))):
        first = leak_candidate(*quotes, refs=refs)
        second = leak_candidate(*quotes, refs=refs, cause=QUOTA_CAUSE)
        facts = RP.PlanService._code_defect_facts(Session(), incident(first, second, retry))
        assert facts == {"candidate": STORE_CAUSE, "evidence_refs": ["E12_source"], "verifier": None,
                         "candidate_sha256": candidate_digest(first),
                         "candidate_keys": [sha([STORE_CAUSE, ["E12_source"]])],
                         "evidence_keys": row_keys(STORE, QUOTA)}
    # Without the finding route the caller-retry candidate would be chosen (closing-77/78 behaviour).
    assert RP.PlanService._code_defect_facts(Session(), incident(retry))["target_workload"] == "svc-b"


def test_run5_shape_is_unchanged(frozen):
    from app.code_defect_handoff import candidate_digest, leak_finding_rows

    leaks(frozen)
    first = leak_candidate(extra=[{"ref": "E12_source", "quote": "Connection c = pool.getConnection()",
                                   "supports": STORE_CAUSE}],
                           refs=("E10_findings", "E12_source", "E30_database_activity"))
    second = leak_candidate(cause=QUOTA_CAUSE)
    assert leak_finding_rows(frozen["analysis"], first) == []  # Its own code reference keeps the E12 route.
    facts = RP.PlanService._code_defect_facts(Session(), incident(first, second, caller_retry_source_candidate()))
    assert facts == {"candidate": STORE_CAUSE, "evidence_refs": ["E12_source"], "verifier": None,
                     "candidate_sha256": candidate_digest(first),
                     "candidate_keys": [sha([STORE_CAUSE, ["E12_source"]])],
                     "evidence_keys": row_keys(STORE, QUOTA)}


@pytest.mark.parametrize("cause,expected", [
    (STORE_CAUSE, [STORE]),
    ("The deployed code leaks database connections when StoreBusy is thrown.", [STORE]),  # A type the exits throw.
    (QUOTA_CAUSE, [QUOTA]),
    ("Store.load and QuotaBook.check both leave connections open.", [STORE, QUOTA]),
    ("svc-b retries stock requests three times without backoff.", []),  # Shares the E10 quotes, names no row.
    ("The restore job overloads the pool.", []),                        # "Store" only inside another word.
    ("The store is slow and svc-b retries at once.", []),               # A common word is not the class name.
    ("Store capacity is too small for the request rate.", []),          # Nor is that word at a sentence start.
    ("The leak is in Store.java of the deployed image.", [STORE]),      # A one-word class written as code.
    ("저장 계층의 Store.load가 연결을 닫지 않습니다.", [STORE]),
    ("A method leaves a connection open on load.", []),                 # A method name alone does not name the row.
])
def test_the_cause_ties_a_shared_leak_quote_to_its_candidate(frozen, cause, expected):
    from app.code_defect_handoff import leak_finding_rows

    root = leak_candidate(cause=cause)
    assert leak_finding_rows(leaks(frozen), root) == expected
    assert (RP.PlanService._code_defect_facts(Session(), incident(root)) is not None) == bool(expected)
    # The cause must name a row that one of the quotes identifies.
    assert leak_finding_rows(frozen["analysis"], leak_candidate(part(QUOTA), cause=STORE_CAUSE)) == []


@pytest.mark.parametrize("quote", [
    whole(STORE).replace("stock/Store.java", "stock/Other.java"),  # a file with no located leak row
    part(STORE).replace('"line": 7', '"line": 70'),               # a line of no located row
    part(STORE).replace('"load"', '"save"'),                      # a method of no located row
    '"exits_without_close": ["throw new Other"]',                  # an exit of no located row
    '"exits_without_close": ["throw new StoreBusyTimeout"]',       # a longer exit is not the row's exit
    '"method": "load", "line": 21, ' + exits(STORE),               # fields that no single row has
])
def test_leak_finding_quote_that_matches_no_located_row_is_not_grounded(frozen, quote):
    from app.code_defect_handoff import leak_finding_rows

    root = leak_candidate(quote)
    assert leak_finding_rows(leaks(frozen), root) == []
    assert RP.PlanService._code_defect_facts(Session(), incident(root)) is None
    # One unmatched quote next to a matching one closes the route (fail closed).
    both = leak_candidate(part(STORE), quote)
    assert leak_finding_rows(frozen["analysis"], both) == []
    assert RP.PlanService._code_defect_facts(Session(), incident(both)) is None


def test_a_leak_quote_that_names_no_field_identifies_no_row(frozen):
    from app.code_defect_handoff import cites_connection_leak_finding, leak_finding_rows

    marker = leak_candidate('"kind": "source_connection_leak"')
    assert cites_connection_leak_finding(marker) and leak_finding_rows(leaks(frozen), marker) == []
    assert RP.PlanService._code_defect_facts(Session(), incident(marker)) is None
    both = leak_candidate('"kind": "source_connection_leak"', part(STORE))
    assert leak_finding_rows(frozen["analysis"], both) == [STORE]


def test_another_finding_kind_or_another_reference_is_not_the_leak_finding(frozen):
    from app.code_defect_handoff import cites_connection_leak_finding, leak_finding_rows

    leaks(frozen)
    capacity = leak_candidate(METRIC, POOL_TREND, cause="The CPU limit throttles Store.")
    assert not cites_connection_leak_finding(capacity) and leak_finding_rows(frozen["analysis"], capacity) == []
    retry = leak_candidate(FINDING, cause="Store fails under load.")
    assert leak_finding_rows(frozen["analysis"], retry) == []
    assert RP.PlanService._code_defect_facts(Session(), incident(capacity)) is None
    moved = leak_candidate()
    moved["verified_quotes"] = [{"ref": "E13_related_logs", "quote": whole(STORE)}]
    moved["evidence_refs"] = ["E10_findings", "E13_related_logs"]
    assert not cites_connection_leak_finding(moved) and leak_finding_rows(frozen["analysis"], moved) == []


@pytest.mark.parametrize("refs", [("E10_findings", "E8_code_refs"), ("E10_findings", "E21_investigation"),
                                  ("E10_findings", "E12"), ("E13_related_logs",), ()])
def test_leak_finding_route_is_closed_for_candidates_with_their_own_code_references(frozen, refs):
    from app.code_defect_handoff import leak_finding_rows

    assert leak_finding_rows(leaks(frozen), leak_candidate(refs=refs)) == []


@pytest.mark.parametrize("change", [
    {"source": "source_running_digest_mismatch"},
    {"image": "registry.local/svc-a:1.0"},
    {"connection_leaks": [{**STORE, "line": 0}]},
    {"connection_leaks": [{**STORE, "excerpt": []}]},
    {"connection_leaks": [{**STORE, "file": "src/main/resources/Store.txt"}]},
])
def test_no_receipt_verified_located_leak_rows_no_finding_route(frozen, change):
    from app.code_defect_handoff import leak_finding_rows

    leaks(frozen, STORE)["source_view"]["workload"].update(change)
    assert leak_finding_rows(frozen["analysis"], leak_candidate(part(STORE))) == []
    assert RP.PlanService._code_defect_facts(Session(), incident(leak_candidate(part(STORE)))) is None


def test_no_source_item_no_finding_route(frozen):
    leaks(frozen)["items"] = [{"source": "source", "target": "dev/svc-a", "error": "unreadable"}]
    assert RP.PlanService._code_defect_facts(Session(), incident(leak_candidate())) is None


def test_supports_filter_applies_to_leak_finding_quotes(frozen):
    from app.code_defect_handoff import leak_finding_rows

    leaks(frozen)
    root = leak_candidate()
    root["verified_quotes"] = [{"ref": "E10_findings", "quote": part(STORE), "supports": "another cause"}]
    assert leak_finding_rows(frozen["analysis"], root) == []
    root["verified_quotes"][0]["supports"] = STORE_CAUSE
    assert leak_finding_rows(frozen["analysis"], root) == [STORE]
    # A non-supporting quote that matches no row does not count against the candidate.
    root["verified_quotes"].append({"ref": "E10_findings", "quote": part(STORE).replace('"line": 7', '"line": 70'),
                                    "supports": "another cause"})
    assert leak_finding_rows(frozen["analysis"], root) == [STORE]


def test_leak_finding_candidate_hands_off_the_workload_rows_like_a_source_candidate(frozen):
    leaks(frozen)
    facts = {**RP.PlanService._code_defect_facts(Session(), incident(leak_candidate()))}
    assert "target_workload" not in facts
    latest = SimpleNamespace(payload=deepcopy(frozen["analysis"]["source_view"]))
    text, image, refusal = handoff_evidence(Session(latest), incident(), facts,
                                            {"image_repository": "registry.local/svc-a"})
    assert refusal is None and image == A_IMAGE
    assert f"E12_source: {STORE['file']}:{STORE['line']}" in text and PROPS not in text


def test_leak_route_reads_the_analysis_only_when_a_candidate_quotes_the_finding(monkeypatch):
    calls = []
    source = analysis()
    source["source_view"]["workload"]["connection_leaks"] = [deepcopy(STORE)]
    monkeypatch.setattr(RP.PlanService, "_analysis_collection",
                        staticmethod(lambda s, inc: calls.append(1) or source))
    capacity = leak_candidate(METRIC, cause="The CPU limit throttles Store.")
    assert RP.PlanService._code_defect_facts(Session(), incident(capacity)) is None and not calls
    assert RP.PlanService._code_defect_facts(
        Session(), incident(leak_candidate(part(STORE))))["evidence_refs"] == ["E12_source"]
    assert calls == [1]


def test_a_type_any_method_may_throw_does_not_name_the_leak_row(frozen):
    """Review 2026-12-15: a caller-retry cause that names a generic thrown type is not tied to the leak row."""
    from app.code_defect_handoff import leak_finding_rows

    generic = {**STORE, "exits_without_close": ["throw new RuntimeException", "throw new Busy"]}
    analysis = leaks(frozen, generic)
    quote = '"method": "load", "line": 7, "exits_without_close": ["throw new RuntimeException", "throw new Busy"]'
    for cause in ("svc-b retries at once after the RuntimeException and exhausts the pool.",
                  "svc-b retries while the pool is Busy."):
        root = leak_candidate(quote, cause=cause)
        assert leak_finding_rows(analysis, root) == []
        assert RP.PlanService._code_defect_facts(Session(), incident(root)) is None
    named = leak_candidate(quote, cause="Store.load leaves the connection open when it throws RuntimeException.")
    assert leak_finding_rows(analysis, named) == [generic]
