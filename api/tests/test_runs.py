"""Run upload/ingest/query on real recordings (testdata/real). MinIO + ClickHouse are in-memory fakes here;
the real services are exercised end-to-end by deploy/smoke.py and the Playwright suites."""

import json
import uuid
from pathlib import Path

import numpy as np
import pytest

from app import storage, worker

REAL = Path(__file__).resolve().parents[2] / "testdata" / "real"


class FakeStores:
    def __init__(self):
        self.objects, self.samples, self.queued = {}, {}, []

    def put_raw(self, key, f, size, sha):
        assert key not in self.objects, "raw objects are immutable"
        self.objects[key] = f.read()
        assert len(self.objects[key]) == size

    def get_raw(self, key, path):
        Path(path).write_bytes(self.objects[key])

    def delete_run_samples(self, run_id):
        self.samples = {k: v for k, v in self.samples.items() if k[0] != run_id}

    def purge_runs(self, run_ids, raw_keys, raw_prefixes, derived_keys):
        ids = {str(r) for r in run_ids}
        self.samples = {k: v for k, v in self.samples.items() if str(k[0]) not in ids}
        derived = {"derived/" + d for d in derived_keys}
        gone = [k for k in self.objects if k in raw_keys or k in derived or k.startswith(tuple(raw_prefixes))]
        for k in gone:
            del self.objects[k]
        return len(gone)

    def insert_samples(self, run_id, channel_id, t_ns, v):
        import numpy as np
        key = (run_id, channel_id)
        if key in self.samples:
            pt, pv = self.samples[key]
            self.samples[key] = (np.concatenate([pt, t_ns]), np.concatenate([pv, v]))
        else:
            self.samples[key] = (t_ns, v)

    def insert_many(self, run_id, items):
        for cid, t, v in items:
            self.insert_samples(run_id, cid, t, v)

    def fetch_channel(self, run_id, channel_id):
        return self.samples[(run_id, channel_id)]

    def fetch_channels(self, run_id, ids):
        return {str(c): self.samples[(run_id, c)] for c in ids if (run_id, c) in self.samples}

    def window_stats(self, run_id, t_end, base_s, recent_s):
        from app.watch import window_stats_np
        return window_stats_np({str(c): tv for (r, c), tv in self.samples.items() if r == run_id}, t_end, base_s,
                               recent_s)

    def values_at(self, run_id, ids, t_ns, lookback_ns):
        import numpy as np
        out = {}
        for c in ids:
            t, v = self.samples.get((run_id, c), (np.array([], dtype=np.int64), np.array([])))
            i = int(np.searchsorted(t, t_ns, side="right")) - 1
            if i >= 0 and t[i] >= t_ns - lookback_ns:
                out[str(c)] = (float(v[i]), int(t[i]))
        return out

    def put_derived(self, key, data):
        self.objects["derived/" + key] = data

    def get_derived(self, key):
        return self.objects.get("derived/" + key)

    def delete_channel_samples(self, run_id, ids):
        for c in ids:
            self.samples.pop((run_id, c), None)

    def downsample(self, run_id, ids, t0, t1, n):
        out = {}
        for c in ids:
            t, v = self.samples[(run_id, c)]
            m = (t >= t0) & (t <= t1)
            out[str(c)] = {"t_ns": t[m][:n].tolist(), "min": v[m][:n].tolist(), "max": v[m][:n].tolist()}
        return out


@pytest.fixture
def stores(monkeypatch):
    f = FakeStores()
    for name in ("put_raw", "get_raw", "delete_run_samples", "purge_runs", "insert_samples", "downsample",
                 "fetch_channel", "fetch_channels", "delete_channel_samples", "insert_many", "window_stats",
                 "values_at", "put_derived", "get_derived"):
        monkeypatch.setattr(storage, name, getattr(f, name))
    f.refreshes = []
    monkeypatch.setattr(worker, "enqueue",
                        lambda rid, job="parse_run": (f.queued if job == "parse_run" else f.refreshes).append(rid))
    return f


@pytest.fixture
def ulog():
    return (REAL / "sample.ulg").read_bytes()  # genuine PX4 log, AUAV-X2.1


def _setup(client, as_user, org):
    lead = as_user(org, "lead", "program_lead")
    pid = client.post("/programs", json={"name": "UAS"}, headers=lead).json()["id"]
    return lead, pid


def test_upload_ingest_query_flow(client, as_user, org, stores, ulog):
    lead, pid = _setup(client, as_user, org)
    r = client.post(f"/programs/{pid}/runs", files={"file": ("Flight 7.ulg", ulog)}, data={"name": "Sortie 7"},
                    headers=lead)
    assert r.status_code == 201, r.text
    run = r.json()
    assert run["status"] == "queued" and run["format"] == "ulog" and len(run["sha256"]) == 64
    assert len(stores.queued) == 1

    # same bytes again → same run, nothing re-stored (idempotent)
    again = client.post(f"/programs/{pid}/runs", files={"file": ("copy.ulg", ulog)}, headers=lead)
    assert again.status_code == 200 and again.json()["id"] == run["id"] and again.json()["duplicate"]
    assert len(stores.objects) == 1

    assert client.get(f"/runs/{run['id']}/data?channels=x", headers=lead).status_code == 409  # not ready yet
    worker.ingest(stores.queued[0])
    worker.ingest(stores.queued[0])  # retry is idempotent
    detail = client.get(f"/runs/{run['id']}", headers=lead).json()
    assert detail["status"] == "ready", detail["error"]
    assert detail["duration_s"] == pytest.approx(181.49, abs=0.01)
    names = {c["name"]: c for c in detail["channels"]}
    assert len(names) == 288 and len(stores.samples) == 288
    z = names["vehicle_local_position.z"]
    assert z["sample_count"] == 678 and z["v_min"] == pytest.approx(0.0935219)  # on the bench: z ≈ 0.1 m
    acc = names["sensor_combined.accelerometer_m_s2[2]"]

    d = client.get(f"/runs/{run['id']}/data", params={"channels": acc["id"], "t0": 113, "t1": 114},
                   headers=lead).json()
    t = d["channels"][acc["id"]]["t"]
    assert t[0] == pytest.approx(113.0, abs=0.005) and t[-1] == pytest.approx(114.0, abs=0.005)  # relative s
    # the web app's binary format (access.series_response) carries exactly the same numbers
    two = ",".join([acc["id"], z["id"]])
    js = client.get(f"/runs/{run['id']}/data?channels={two}", headers=lead).json()
    b = client.get(f"/runs/{run['id']}/data?channels={two}",
                   headers={**lead, "accept": "application/json, application/x-redline-series"})
    assert b.headers["content-type"] == "application/x-redline-series"
    n = int.from_bytes(b.content[:4], "little")
    head, off = json.loads(b.content[4:4 + n]), 4 + n
    assert off % 8 == 0 and (head["t0"], head["t1"]) == (js["t0"], js["t1"])
    for cid, k in head["channels"]:
        cols = np.frombuffer(b.content, "<f8", 3 * k, off).reshape(3, k).tolist()
        off += 24 * k
        assert cols == [js["channels"][cid][x] for x in ("t", "min", "max")] and k > 0
    assert off == len(b.content)

    audit = [a["action"] for a in client.get("/audit", headers=as_user(org, "admin", "org_admin")).json()]
    assert "run.upload" in audit and "run.ingested" in audit


def test_bad_file_marks_run_failed(client, as_user, org, stores):
    lead, pid = _setup(client, as_user, org)
    rows = (REAL / "sample_imu.csv").read_text(encoding="utf-8").splitlines()[:50]
    rows[2] = "corrupted," + rows[2].split(",", 1)[1]  # real export with one damaged timestamp
    run = client.post(f"/programs/{pid}/runs", files={"file": ("imu.csv", "\n".join(rows).encode())},
                      headers=lead).json()
    worker.ingest(stores.queued[0])
    r = client.get(f"/runs/{run['id']}", headers=lead).json()
    assert r["status"] == "failed" and "line 3" in r["error"]


def test_run_access_control(client, as_user, org, stores, ulog):
    lead, pid = _setup(client, as_user, org)
    assert client.post(f"/programs/{pid}/runs", files={"file": ("a.mp4", b"x")}, headers=lead).status_code == 415
    run = client.post(f"/programs/{pid}/runs", files={"file": ("f.ulg", ulog)}, headers=lead).json()

    analyst = as_user(org, "ana", "analyst")
    ext = as_user(org, "ext", "external_viewer")
    for email, role in ((f"ana@{org}.in", "analyst"), (f"ext@{org}.in", "external_viewer")):
        client.post(f"/programs/{pid}/members", json={"email": email, "role": role}, headers=lead)
    assert client.get(f"/runs/{run['id']}", headers=analyst).status_code == 200
    assert client.post(f"/programs/{pid}/runs", files={"file": ("g.ulg", ulog + b"x")},
                       headers=analyst).status_code == 403
    assert client.post(f"/runs/{run['id']}/reparse", headers=analyst).status_code == 403
    assert client.get(f"/runs/{run['id']}", headers=ext).status_code == 403
    assert client.get(f"/programs/{pid}/runs", headers=ext).status_code == 403

    outsider = as_user(org + "-other", "admin", "org_admin")
    assert client.get(f"/runs/{run['id']}", headers=outsider).status_code == 404
    assert client.get(f"/programs/{pid}/runs", headers=outsider).status_code == 404


def test_can_upload_requires_and_stores_dbc(client, as_user, org, stores):
    lead, pid = _setup(client, as_user, org)
    log = (REAL / "kenworth_t660_drive.log").read_bytes()  # real J1939 truck capture
    no_dbc = client.post(f"/programs/{pid}/runs", files={"file": ("truck.log", log)}, headers=lead)
    assert no_dbc.status_code == 422
    r = client.post(f"/programs/{pid}/runs", headers=lead, files={
        "file": ("truck.log", log), "dbc": ("j1939.dbc", (REAL / "j1939_demo.dbc").read_bytes())})
    assert r.status_code == 201, r.text
    assert len(stores.objects) == 2  # log + dbc, both immutable
    worker.ingest(stores.queued[-1])
    run = client.get(f"/runs/{r.json()['id']}", headers=lead).json()
    assert run["status"] == "ready", run["error"]
    units = {c["name"]: c["unit"] for c in run["channels"]}
    assert units == {"EEC1.EngineSpeed": "rpm", "CCVS1.WheelBasedVehicleSpeed": "km/h"}
    assert run["duration_s"] == pytest.approx(411.55, abs=0.05)


def test_tlog_upload_ingests(client, as_user, org, stores):
    lead, pid = _setup(client, as_user, org)
    tlog = (REAL / "ardusub_bench.tlog").read_bytes()  # real ArduSub UUV telemetry
    r = client.post(f"/programs/{pid}/runs", files={"file": ("rov.tlog", tlog)}, headers=lead).json()
    worker.ingest(stores.queued[-1])
    run = client.get(f"/runs/{r['id']}", headers=lead).json()
    assert run["status"] == "ready" and run["format"] == "tlog", run["error"]
    assert run["duration_s"] == pytest.approx(11.51, abs=0.01) and len(run["channels"]) == 220


def test_connected_data_assets_tags_search_fleet(client, as_user, org, stores):
    lead, pid = _setup(client, as_user, org)
    a = client.post("/assets", json={"name": "UAS-07", "kind": "vehicle", "serial": "SN-0042"}, headers=lead)
    assert a.status_code == 201, a.text
    aid = a.json()["id"]
    assert client.post("/assets", json={"name": "UAS-07"}, headers=lead).status_code == 409

    runs = []
    logs = ("sample.ulg", "sample_appended_multiple.ulg", "px4_v6x_hexa_flight.ulg")
    for name in logs:  # three real PX4 logs filed against one asset
        r = client.post(f"/programs/{pid}/runs", files={"file": (name, (REAL / name).read_bytes())},
                        headers=lead).json()
        worker.ingest(stores.queued[-1])
        assert client.patch(f"/runs/{r['id']}", json={"asset_id": aid, "tags": ["hover", " sortie ", "hover"]},
                            headers=lead).status_code == 200
        runs.append(r["id"])
    run = client.get(f"/runs/{runs[0]}", headers=lead).json()
    assert run["tags"] == ["hover", "sortie"] and run["asset_id"] == aid

    trend = client.get("/fleet/trend", params={"channel": "vehicle_local_position.z", "asset_id": aid},
                       headers=lead).json()
    assert [t["run_id"] for t in trend] == runs
    assert [round(t["mean"], 4) for t in trend] == [0.0965, -0.3943, -11.0436]  # per-run mean z (hexa flew at ~20 m)
    assert trend[1]["min"] == pytest.approx(-0.4746105)

    s = client.get("/search", params={"q": "local_pos"}, headers=lead).json()
    assert s["channels"] and all("local_position" in c["name"] for c in s["channels"])
    assert client.get("/search", params={"q": "sortie"}, headers=lead).json()["runs"]
    assert client.get("/search", params={"q": "SN-0042"}, headers=lead).json()["assets"][0]["name"] == "UAS-07"
    assert client.get("/search", params={"q": "100%_"}, headers=lead).status_code == 200  # wildcards escaped

    home = client.get("/home", headers=lead).json()
    assert home["stats"]["runs"] == 3 and home["stats"]["assets"] == 1 and len(home["recent_runs"]) == 3

    # other org sees none of it; analyst can't edit
    other = as_user(org + "-x", "admin", "org_admin")
    assert client.get("/search", params={"q": "local"}, headers=other).json()["channels"] == []
    assert client.get("/fleet/trend", params={"channel": "vehicle_local_position.z"}, headers=other).json() == []
    analyst = as_user(org, "ana", "analyst")
    client.post(f"/programs/{pid}/members", json={"email": f"ana@{org}.in", "role": "analyst"}, headers=lead)
    assert client.patch(f"/runs/{runs[0]}", json={"notes": "x"}, headers=analyst).status_code == 403
    assert client.patch(f"/runs/{runs[0]}", json={"asset_id": "00000000-0000-0000-0000-000000000000"},
                        headers=lead).status_code == 404



def test_concurrent_same_file_race_returns_existing_run(client, as_user, org, stores, ulog):
    """Two imports of identical bytes racing past the dedupe check: the loser gets the winner's run."""
    import io

    from app import ingest
    from app.db import SessionLocal
    from app.models import Run

    lead, pid = _setup(client, as_user, org)
    first = client.post(f"/programs/{pid}/runs", files={"file": ("a.ulg", ulog)}, headers=lead).json()
    real_scalar = SessionLocal.class_.scalar
    calls = {"n": 0}

    def blind_first_lookup(self, stmt, *a, **k):  # simulate losing the race: dedupe lookup sees nothing once
        calls["n"] += 1
        return None if calls["n"] == 1 else real_scalar(self, stmt, *a, **k)

    with SessionLocal() as db:
        from unittest.mock import patch
        with patch.object(SessionLocal.class_, "scalar", blind_first_lookup):
            orig = db.get(Run, uuid.UUID(first["id"]))
            run, dup = ingest.store_run(db, org_id=orig.org_id, program_id=uuid.UUID(pid), user_id=orig.created_by,
                                        filename="b.ulg", fileobj=io.BytesIO(ulog))
        assert dup is True and str(run.id) == first["id"]
