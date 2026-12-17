"""Retired incidents (2026-11-28): hidden from every UI list and count, still readable by id and for memory."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import needs_db
from app import db, visibility
from app.config import AppConfig
from app.incidents import Signal, ingest
from app.models import AuditLog, Incident, ReviewLedger

NOW = datetime.now(timezone.utc)


def seed():
    with db.session() as s:
        for iid, status in ((1, "handed_off"), (2, "resolved"), (3, "recovery_review"), (4, "handed_off")):
            s.add(Incident(id=iid, fingerprint=f"dev/w{iid}", namespace="dev", workload=f"w{iid}", status=status,
                           title=f"incident {iid}", signal_reasons=["ImagePullBackOff"],
                           created_at=NOW - timedelta(hours=5 - iid), closed_at=NOW - timedelta(hours=4 - iid)))


@pytest.fixture
def no_app(monkeypatch):
    monkeypatch.setattr(visibility, "_app_store", lambda: None)


@needs_db
def test_hide_reports_first_then_applies_and_unhide_restores(db_url, no_app):
    seed()
    with db.session() as s:
        stamps = {i.id: i.updated_at for i in s.scalars(select(Incident))}
    dry = visibility.hide(3, "d1-test", "retired", apply=False)
    assert dry["core_to_hide"] == 3 and dry["core_waiting_review"] == 1 and not dry["applied"] and not dry["refused"]
    with db.session() as s:
        assert s.scalar(select(Incident.hidden_at).where(Incident.id == 1)) is None
    done = visibility.hide(3, "d1-test", "retired", apply=True)
    assert done["applied"] and done["core_hidden"] == 3
    with db.session() as s:
        rows = {i.id: i for i in s.scalars(select(Incident))}
        assert sorted(i for i in rows if rows[i].hidden_at is not None) == [1, 2, 3] and rows[4].hidden_at is None
        assert all(rows[i].updated_at == stamps[i] for i in rows)          # retiring is not a change to the incident
        assert s.scalar(select(AuditLog.detail).where(AuditLog.event == "incidents_hidden"))["count"] == 3
    assert visibility.unhide("d1-test", apply=True)["core"] == 3
    with db.session() as s:
        assert s.scalar(select(Incident).where(Incident.hidden_at.is_not(None))) is None


@needs_db
def test_hide_refuses_while_work_is_open(db_url, no_app):
    seed()
    with db.session() as s:
        s.get(Incident, 2).status = "analyzing"
    report = visibility.hide(4, "d1-test", "retired", apply=True)
    assert report["refused"] and not report["applied"] and report["core_blockers"]["open_incidents"] == 1
    with db.session() as s:
        assert s.scalar(select(Incident).where(Incident.hidden_at.is_not(None))) is None


@needs_db
def test_lists_counts_and_ledger_skip_hidden_but_detail_stays(db_url, no_app, monkeypatch):
    from fastapi.testclient import TestClient
    from app import policy
    from app.incident_counts import incident_counts
    from app.main import app
    seed()
    with db.session() as s:
        s.add(ReviewLedger(incident_id=1, reason_code="authority_boundary", profile="assessment", detail={}))
        s.add(ReviewLedger(incident_id=4, reason_code="authority_boundary", profile="assessment", detail={}))
    visibility.hide(3, "d1-test", "retired", apply=True)
    c = TestClient(app, base_url="http://liveprobe.localhost", headers={"X-LiveProbe-Client": "dashboard"})
    listed = c.get("/api/incidents").json()
    assert [i["id"] for i in listed["items"]] == [4] and listed["total"] == 1
    assert c.get("/api/incidents/1").status_code == 200                  # still readable by id
    with db.session() as s:
        counts = incident_counts(s, ["dev"])
    assert counts["unclaimed_handoff"] == 1 and counts["closed_history"] == 0
    ledger = policy.list_entries(envs=["dev"])
    assert ledger["total"] == 1 and [e["incident_id"] for e in ledger["items"]] == [4]


@needs_db
def test_hidden_rows_never_absorb_or_suppress_a_new_signal(db_url, no_app):
    cfg = AppConfig(target_namespace="liveprobe-target")
    sig = Signal(cfg.target_namespace, "Deployment", "inventory", "ImagePullBackOff", "pod_watch")
    with db.session() as s:
        first, outcome = ingest(s, cfg, sig, NOW)
        assert outcome == "created"
        first.status, first.closed_at = "resolved", NOW
        iid = first.id
    with db.session() as s:
        _, outcome = ingest(s, cfg, sig, NOW)
        assert outcome == "suppressed"                                   # the visible cooldown still applies
    visibility.hide(iid, "d1-test", "retired", apply=True)
    with db.session() as s:
        again, outcome = ingest(s, cfg, sig, NOW)
        assert outcome == "created" and again.id != iid
