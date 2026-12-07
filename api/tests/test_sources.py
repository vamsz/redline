"""Sources: sealed tokens, who may connect / see, sync of a real Mattermost server's responses, unified search."""

import base64
import io
import json
import os
import urllib.parse
import uuid
from pathlib import Path

import pytest
from test_runs import _setup, stores  # noqa: F401

from app import sources, worker

CAP = Path(__file__).resolve().parents[2] / "testdata" / "real" / "mattermost_api.json"
BASE = "http://redline-tools-mattermost:8065"


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("CONNECTOR_KEY", base64.b64encode(os.urandom(32)).decode())


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


@pytest.fixture
def real_mattermost(monkeypatch):
    """Serves the responses a real Mattermost 10 server gave (captured by deploy/integrations/mattermost_source.py)."""
    cap = json.loads(CAP.read_text())

    def open_(req, timeout=None):
        u = urllib.parse.urlsplit(req.full_url)
        path = u.path.removeprefix("/api/v4") + (f"?{u.query}" if u.query else "")
        body = cap[f"POST {path}"] if req.get_method() == "POST" else cap[path]
        return _Resp(json.dumps(body).encode())

    monkeypatch.setattr(sources, "check_url", lambda u: u)
    monkeypatch.setattr(sources._opener, "open", open_)
    return cap


def test_token_is_sealed_per_org():
    import uuid

    a, b = uuid.uuid4(), uuid.uuid4()
    blob = sources.seal("xoxb-secret-token", a)
    assert "secret" not in blob and sources.unseal(blob, a) == "xoxb-secret-token"
    with pytest.raises(Exception):  # noqa: B017 - AES-GCM refuses another org's associated data
        sources.unseal(blob, b)


def test_connect_sync_search_real_mattermost(client, as_user, org, real_mattermost, monkeypatch):
    lead, pid = _setup(client, as_user, org)
    jobs = []
    monkeypatch.setattr(worker, "enqueue", lambda i, job="parse_run": jobs.append((i, job)))
    r = client.post(f"/programs/{pid}/sources", headers=lead, json={
        "kind": "mattermost", "name": "Range chat", "base_url": BASE + "/", "token": "real-pat-xyz",
        "scope": "flight-test"})
    assert r.status_code == 201, r.text
    src = r.json()
    assert src["connected_as"] == real_mattermost["/users/me"]["username"] and "token" not in src
    assert jobs[-1][1] == "sync_source"
    sources.sync(jobs[-1][0])

    s = client.get(f"/programs/{pid}/sources", headers=lead).json()[0]
    posts = next(v for k, v in real_mattermost.items() if k.endswith("per_page=200"))
    real = [p for p in posts["posts"].values() if not p.get("type")]
    assert s["status"] == "ok", s["error"]
    assert s["items"] == len(real) > 0
    p = real[0]
    word = next(w for w in p["message"].replace("*", " ").split() if len(w) > 6)
    hits = client.get(f"/search?q={urllib.parse.quote(word)}", headers=lead).json()["items"]
    hit = next(h for h in hits if h["url"].endswith(p["id"]))
    assert hit["source_kind"] == "mattermost" and hit["url"] == f"{BASE}/range/pl/{p['id']}"
    assert hit["container"].endswith("Flight Test")
    users = {u["id"]: u["username"] for u in real_mattermost["POST /users/ids"]}
    assert hit["author"] == users[p["user_id"]]

    # analyst sees results, cannot manage; external viewers and other orgs see nothing
    ana = as_user(org, "ana", "analyst")
    client.post(f"/programs/{pid}/members", headers=lead, json={"email": f"ana@{org}.in", "role": "analyst"})
    assert client.post(f"/sources/{s['id']}/sync", headers=ana).status_code in (403, 404)
    other = as_user(org + "-x", "admin", "org_admin")
    assert client.get(f"/search?q={urllib.parse.quote(word)}", headers=other).json()["items"] == []
    assert client.delete(f"/sources/{s['id']}", headers=other).status_code == 404

    assert client.delete(f"/sources/{s['id']}", headers=lead).status_code == 204
    assert client.get(f"/search?q={urllib.parse.quote(word)}", headers=lead).json()["items"] == []
    actions = {a["action"] for a in client.get("/audit", headers=as_user(org, "admin", "org_admin")).json()}
    assert {"source.create", "source.synced", "source.delete"} <= actions


def test_refuses_bad_kinds_and_tokens(client, as_user, org, real_mattermost, monkeypatch):
    lead, pid = _setup(client, as_user, org)
    body = {"kind": "slack", "name": "x", "base_url": "https://slack.com", "token": "xoxb-12345678"}
    assert client.post(f"/programs/{pid}/sources", headers=lead, json=body).status_code == 422  # not yet verified
    ana = as_user(org, "ana2", "analyst")
    body = {"kind": "mattermost", "name": "x", "base_url": BASE, "token": "12345678"}
    assert client.post(f"/programs/{pid}/sources", headers=ana, json=body).status_code in (403, 404)

    import urllib.error

    def refuse(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr(sources._opener, "open", refuse)
    r = client.post(f"/programs/{pid}/sources", headers=lead, json=body)
    assert r.status_code == 422 and "refused the token" in r.json()["detail"]
    assert client.get(f"/programs/{pid}/sources", headers=lead).json() == []  # nothing stored


def test_sources_resync_hourly(client, as_user, org, real_mattermost, monkeypatch):
    from datetime import UTC, datetime, timedelta

    lead, pid = _setup(client, as_user, org)
    jobs = []
    monkeypatch.setattr(worker, "enqueue", lambda i, job="parse_run": jobs.append((i, job)))
    sid = client.post(f"/programs/{pid}/sources", headers=lead, json={
        "kind": "mattermost", "name": "Range chat", "base_url": BASE, "token": "real-pat-xyz", "scope": "flight-test"}
    ).json()["id"]
    sources.sync(jobs[-1][0])
    now = datetime.now(UTC)
    assert uuid.UUID(sid) not in sources.resync_due(now)  # just synced
    assert uuid.UUID(sid) in sources.resync_due(now + timedelta(minutes=61))
    assert jobs[-1] == (uuid.UUID(sid), "sync_source")
    assert uuid.UUID(sid) not in sources.resync_due(now + timedelta(hours=3))  # already queued, not twice
    sources.sync(jobs[-1][0])
    assert client.get(f"/programs/{pid}/sources", headers=lead).json()[0]["status"] == "ok"


def test_no_key_no_tokens(client, as_user, org, real_mattermost, monkeypatch):
    monkeypatch.delenv("CONNECTOR_KEY")
    lead, pid = _setup(client, as_user, org)
    body = {"kind": "mattermost", "name": "x", "base_url": BASE, "token": "12345678"}
    assert client.post(f"/programs/{pid}/sources", headers=lead, json=body).status_code == 503


def test_investigation_gets_team_context(client, as_user, org, stores, real_mattermost, monkeypatch):  # noqa: F811
    """The real chat on the server talks about the real sample_imu run: the investigation of that run cites it."""
    from app import insights
    from app.db import SessionLocal
    from app.models import Run

    lead, pid = _setup(client, as_user, org)
    csv = Path(__file__).resolve().parents[2] / "testdata" / "real" / "sample_imu.csv"
    up = client.post(f"/programs/{pid}/runs", files={"file": ("sample_imu.csv", csv.read_bytes())}, headers=lead)
    worker.ingest(stores.queued[-1])
    jobs = []
    monkeypatch.setattr(worker, "enqueue", lambda i, job="parse_run": jobs.append(i))
    client.post(f"/programs/{pid}/sources", headers=lead, json={
        "kind": "mattermost", "name": "Range chat", "base_url": BASE, "token": "real-pat-xyz",
        "scope": "flight-test"})
    sources.sync(jobs[-1])
    with SessionLocal() as db:
        ctx = insights.team_context(db, db.get(Run, uuid.UUID(up.json()["id"])))
    assert ctx, "no team context found"
    top = ctx[0]
    assert top["source"] == "mattermost" and "sample_imu" in top["matched"]
    assert top["url"].startswith(f"{BASE}/range/pl/") and "<untrusted_telemetry>" in top["title"]
    other = client.post("/programs", json={"name": "Other"}, headers=lead).json()["id"]
    up2 = client.post(f"/programs/{other}/runs", files={"file": ("sample_imu.csv", csv.read_bytes())}, headers=lead)
    with SessionLocal() as db:  # another program's run never sees this program's chat
        assert insights.team_context(db, db.get(Run, uuid.UUID(up2.json()["id"]))) == []
