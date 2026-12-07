"""Org admins delete runs and programs: rows, samples and raw files go, the audit log keeps the record, everything
else (other programs, other orgs, findings elsewhere) stays. Real PX4 log (pyulog sample)."""
import uuid

from sqlalchemy import select
from test_runs import _setup, stores, ulog  # noqa: F401

from app import worker
from app.db import SessionLocal
from app.models import AuditLog, Channel, Finding, Program, Run


def _ingest(client, h, pid, stores, data, name):  # noqa: F811
    rid = client.post(f"/programs/{pid}/runs", files={"file": (f"{name}.ulg", data)}, headers=h).json()["id"]
    worker.ingest(stores.queued[-1])
    return rid


def test_delete_run(client, as_user, org, stores, ulog):  # noqa: F811
    lead, pid = _setup(client, as_user, org)
    admin = as_user(org, "admin", "org_admin")
    rid = _ingest(client, lead, pid, stores, ulog, "sortie")
    f = client.post(f"/programs/{pid}/findings", headers=lead, json={"title": "Baro missing", "run_id": rid}).json()
    assert stores.samples and stores.objects
    assert client.delete(f"/runs/{rid}", headers=lead).status_code == 403  # leads can't delete data
    out = client.delete(f"/runs/{rid}", headers=admin)
    assert out.status_code == 200, out.text
    assert out.json()["deleted"]["runs"] == 1 and out.json()["deleted"]["channels"] > 0
    assert not stores.samples and not stores.objects  # samples + raw file gone
    assert client.get(f"/runs/{rid}", headers=admin).status_code == 404
    with SessionLocal() as db:
        assert not db.scalars(select(Channel).where(Channel.run_id == uuid.UUID(rid))).all()
        kept = db.get(Finding, uuid.UUID(f["id"]))
        assert kept is not None and kept.run_id is None  # the finding outlives the run, link cleared
        a = db.scalar(select(AuditLog).where(AuditLog.action == "run.delete", AuditLog.target_id == rid))
        assert a is not None and a.detail["name"] == "sortie"


def test_delete_program_only_that_program(client, as_user, org, stores, ulog):  # noqa: F811
    lead, pid = _setup(client, as_user, org)
    admin = as_user(org, "admin", "org_admin")
    keep = client.post("/programs", json={"name": "Keep me"}, headers=lead).json()["id"]
    kept_run = _ingest(client, lead, keep, stores, ulog, "kept")
    rid = _ingest(client, lead, pid, stores, ulog, "doomed")  # same bytes in two programs
    raw = [k for k in stores.objects if "/sha256/" in k]
    assert len(raw) == 1  # stored once per org by content
    f = client.post(f"/programs/{pid}/findings", headers=lead, json={"title": "x", "run_id": rid}).json()
    client.post(f"/findings/{f['id']}/comments", headers=lead, json={"body": "seen"})
    other_admin = as_user(f"{org}-other", "admin", "org_admin")
    assert client.delete(f"/programs/{pid}?confirm=UAS", headers=other_admin).status_code == 404  # other org
    assert client.delete(f"/programs/{pid}?confirm=uas", headers=admin).status_code == 422  # exact name only
    out = client.delete(f"/programs/{pid}?confirm=UAS", headers=admin)
    assert out.status_code == 200, out.text
    assert out.json()["runs"] == 1 and out.json()["deleted"]["findings"] == 1
    with SessionLocal() as db:
        assert db.get(Program, uuid.UUID(pid)) is None and db.get(Run, uuid.UUID(rid)) is None
        assert db.get(Run, uuid.UUID(kept_run)).status == "ready"
        assert db.scalar(select(AuditLog).where(AuditLog.action == "program.delete", AuditLog.target_id == pid))
    assert any(str(k[0]) == kept_run for k in stores.samples)  # the other program's samples and file untouched
    assert raw[0] in stores.objects  # the shared raw file stays: the kept run still uses it
    assert client.get(f"/runs/{kept_run}", headers=lead).status_code == 200


def test_deleted_program_does_not_leak_templates_or_certificates_org_wide(client, as_user, org, stores):  # noqa: F811
    """csv templates / calibration certs with program_id NULL are org-wide: deleting a program must delete its own,
    not clear the link (which published them to every program)."""
    from pathlib import Path

    real = Path(__file__).resolve().parents[2] / "testdata" / "real" / "hanaro_knsb_250220_thrust_raw.csv"
    lead, pid = _setup(client, as_user, org)
    admin = as_user(org, "admin", "org_admin")
    keep = client.post("/programs", json={"name": "Keep me"}, headers=lead).json()["id"]
    up = {"file": (real.name, real.read_bytes())}
    g = client.post(f"/programs/{pid}/csv/preview", headers=lead, files=up).json()
    assert g["template"] is None and not g["auto_ok"]
    t = client.post(f"/programs/{pid}/csv-templates", headers=lead, json={
        "name": "HANARO load cell", "signature": g["signature"], "mapping": g["mapping"]})
    assert t.status_code == 201, t.text
    cert = {"sensor_name": "Load cell", "channel_pattern": "Thrust", "cert_number": "LC-1",
            "calibrated_at": "2026-01-01T00:00:00Z", "expires_at": "2027-01-01T00:00:00Z"}
    assert client.post(f"/programs/{pid}/calibrations", headers=lead, json=cert).status_code == 201
    wide = client.post(f"/programs/{keep}/calibrations", headers=admin, json={**cert, "cert_number": "ORG-1",
                                                                             "org_wide": True})
    assert wide.status_code == 201, wide.text

    assert client.delete(f"/programs/{pid}?confirm=UAS", headers=admin).status_code == 200
    g = client.post(f"/programs/{keep}/csv/preview", headers=lead, files=up).json()
    assert g["template"] is None  # the deleted program's lab template did not become everyone's
    assert client.get(f"/programs/{keep}/csv-templates", headers=lead).json() == []
    certs = client.get(f"/programs/{keep}/calibrations", headers=lead).json()
    assert [x["cert_number"] for x in certs] == ["ORG-1"]  # the real org-wide cert stays, the program's one is gone
