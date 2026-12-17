import json

import pytest

from evaluation.compound import liveprobe_arm as arm


class FixtureAPI:
    def __init__(self, *, replace_during_delete=None):
        self.objects = {}
        self.deletes = []
        self.job_lists = 0
        self.replace_during_delete = replace_during_delete

    def kubectl(self, *args, input=None, **kwargs):
        if args[:2] == ("delete", "--raw"):
            group, _, namespace, plural, name = args[2].rsplit("/", 4)
            kind = next(kind for kind, api in arm.FIXTURE_APIS.items() if api == (group, plural))
            key = (kind, namespace, name)
            options = json.loads(input)
            assert args[3:] == ("-f", "-") and options["kind"] == "DeleteOptions"
            assert options["propagationPolicy"] == "Foreground"
            uid = (options.get("preconditions") or {}).get("uid")
            self.deletes.append((key, uid))
            if self.replace_during_delete == key:
                self.objects[key] = ("replacement", [])
            if uid is not None and uid != self.objects[key][0]:
                raise RuntimeError("UID precondition conflict")
            del self.objects[key]
            return ""
        flag, namespace, verb, *rest = args
        assert (flag, namespace) == ("-n", "dev")
        if verb == "create":
            assert rest == ["-f", "-", "-o", arm.CREATED_OUTPUT]
            obj = json.loads(input)
            key = (obj["kind"], namespace, obj["metadata"]["name"])
            assert key not in self.objects
            uid = f"created-{len(self.objects)}"
            self.objects[key] = (uid, [])
            return f"{uid}\t2026-12-02T00:00:00Z"
        assert verb == "get"
        if rest[0] == "jobs":
            assert rest[1] == "-o" and ".metadata.ownerReferences" in rest[2]
            self.job_lists += 1
            return "\n".join(f"{name}\t{uid}\t{json.dumps(refs)}" for (kind, _, name), (uid, refs)
                             in self.objects.items() if kind == "Job")
        kind, name, *options = rest
        assert options == ["--ignore-not-found", "-o", arm.UID_OUTPUT]
        return self.objects.get((kind, namespace, name), ("", []))[0]


@pytest.mark.parametrize("scenario", ["C1", "C2"])
def test_compound_cleanup_deletes_fixture_uids_and_only_its_cronjob_jobs(monkeypatch, scenario, compound_images):
    api = FixtureAPI()
    monkeypatch.setattr(arm, "k", api.kubectl)
    writes = arm.FixtureWrites()
    writes.create(arm.fixture_objects(scenario, "dev", compound_images)[0])
    assert writes.first_created_at == "2026-12-02T00:00:00Z"
    cron = ("CronJob", "dev", "partner-feed-sync")
    cron_uid = writes.created.get(cron)
    jobs = {
        ("Job", "dev", "partner-feed-sync-external"): ("external", []),
        ("Job", "dev", "partner-feed-sync-old"): ("old-job", [
            {"kind": "CronJob", "name": cron[2], "uid": "other-owner"}]),
    }
    owned = ("Job", "dev", "generated-name")
    if cron_uid:
        api.objects[owned] = ("owned-job", [{"kind": "CronJob", "name": cron[2], "uid": cron_uid}])
    api.objects.update(jobs)
    replaced = ("Deployment", "dev", "shop-order")
    api.objects[replaced] = ("replacement", [])

    arm.cleanup(writes.created)

    expected = set(writes.created.items()) - {(replaced, writes.created[replaced])}
    assert api.job_lists == int(scenario == "C1")
    assert set(api.deletes) == expected | ({(owned, "owned-job")} if cron_uid else set())
    assert api.objects == {**jobs, replaced: ("replacement", [])}


@pytest.mark.parametrize("kind", ["Service", "Job"])
def test_compound_uid_precondition_preserves_a_replacement_during_delete(monkeypatch, kind):
    replaced = (kind, "dev", "namesake")
    api = FixtureAPI(replace_during_delete=replaced)
    monkeypatch.setattr(arm, "k", api.kubectl)
    api.objects[replaced] = ("original", [])
    with pytest.raises(RuntimeError, match="UID precondition conflict"):
        arm.cleanup({replaced: "original"})
    assert api.objects[replaced] == ("replacement", [])


@pytest.mark.parametrize("location", ["result", "steps"])
def test_compound_scores_reverification_from_either_plan_projection(tmp_path, monkeypatch, location):
    plans = [
        {"id": 1, "incident_id": 42, "status": "unrecovered", "approved_by": "evaluation-auto",
         "auto_approved": True, "result": {"approval_requested": True}},
        {"id": 2, "incident_id": 42, "parent_id": 1, "status": "unrecovered", "approved_by": "liveprobe-loop"},
        {"id": 3, "incident_id": 42, "status": "succeeded", location: {"reverify_of": 2}},
    ]
    monkeypatch.setattr(arm, "_api", lambda path: {"plans": plans} if path.endswith("/plans") else {
        "incident": {"workload": "shop-stock"}})
    monkeypatch.setattr(arm.time, "sleep", lambda _: None)
    monkeypatch.setattr(arm, "health", lambda *_: {
        name: {"requests": 5, "errors_5xx": 0} for name in ("shop-order", "shop-stock")})
    record = {"engine": {"incident_id": 42, "driver_state": "final", "settled": True,
                         "plan_reverification": {"3": 99}}}
    arm.operator_rounds(tmp_path, record, {}, 1, None)
    assert record["resolved_in_round"] == 1
    assert record["rounds"][0]["approval_lineage"] == [{"verified_plan_id": 3, "approval_plan_id": 1}]
