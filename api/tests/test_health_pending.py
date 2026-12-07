"""While the worker scans a fresh run, page views get "scanning" instead of each starting their own scan."""

import time
import uuid

from test_runs import REAL, _setup, stores  # noqa: F401

from app import health, worker
from app.db import SessionLocal
from app.models import Run


def test_pending_scan_is_not_repeated_per_page_view(client, as_user, org, stores, monkeypatch):  # noqa: F811
    lead, pid = _setup(client, as_user, org)
    run = client.post(f"/programs/{pid}/runs", headers=lead,
                      files={"file": ("sample.ulg", (REAL / "sample.ulg").read_bytes())}).json()
    monkeypatch.setattr(worker, "refresh", lambda run_id: None)  # the worker's scan has not happened yet
    worker.ingest(stores.queued[-1])
    scans = []
    real_scan = health.run_scan
    monkeypatch.setattr(health, "run_scan", lambda db, r: scans.append(1) or real_scan(db, r))

    h = client.get(f"/runs/{run['id']}/health", headers=lead).json()
    assert h["pending"] and h["findings"] == [] and scans == []  # ready, scan in progress: no second scan

    with SessionLocal() as db:  # the worker died mid-scan 20 min ago: the API scans it itself
        r = db.get(Run, uuid.UUID(run["id"]))
        r.meta = {**r.meta, "health": {**r.meta["health"], "pending": time.time() - 1200}}
        db.commit()
    h = client.get(f"/runs/{run['id']}/health", headers=lead).json()
    assert scans == [1] and "pending" not in h and h["channels"] > 0
    assert client.get(f"/runs/{run['id']}/health", headers=lead).json()["total"] == h["total"] and scans == [1]
