"""Agents: a run agent reviews a real J1939 drive that breaks a real limit, on the org's own OpenAI-compatible model,
stores its report with evidence charts, posts it through the program's webhook; daily agents fire once a day."""

import io
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

from test_runs import _setup, stores  # noqa: F401

from app import agents, analyst, connections, worker
from app.db import SessionLocal
from app.models import AgentRun, ProgramMember

REAL = Path(__file__).resolve().parents[2] / "testdata" / "real"
SPEED = "CCVS1.WheelBasedVehicleSpeed"
INSTR = "You review every vehicle test drive for limit breaches and explain them for the test conductor."


def _model(monkeypatch, sent):
    """An OpenAI-compatible endpoint: checks the key, asks for run_checks, then reports what the tool returned."""
    def urlopen(req, timeout=None):
        sent.append(req)
        if req.full_url.endswith("/models"):
            return io.BytesIO(b'{"data": []}')
        body = json.loads(req.data)
        tool = [m for m in body["messages"] if m["role"] == "tool"]
        user = next(m["content"] for m in body["messages"] if m["role"] == "user")
        rid = user.split("run_id ")[1].split(")")[0]
        if not tool:
            msg = {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {
                "name": "run_checks", "arguments": json.dumps({"run_id": rid})}}]}
        else:
            fail = next(x for x in json.loads(tool[-1]["content"]) if not x["passed"])
            msg = {"content": f"- Verdict: problem. {fail['test_point']} failed: {fail['detail']}"}
        return io.BytesIO(json.dumps({"choices": [{"message": msg}], "usage": {}}).encode())

    monkeypatch.setattr(analyst.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(connections, "check_url", lambda u: u)
    monkeypatch.setenv("CONNECTOR_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=")  # seals the org's key


def test_run_agent_reviews_real_drive_on_org_model(client, as_user, org, stores, monkeypatch):  # noqa: F811
    lead, pid = _setup(client, as_user, org)
    admin = as_user(org, "admin", "org_admin")
    sent: list = []
    _model(monkeypatch, sent)
    r = client.put("/analyst/provider", headers=admin, json={"provider": "openai", "base_url": "https://llm.example/v1",
                                                             "model": "gpt-test", "api_key": "sk-org-own-key"})
    assert r.status_code == 200, r.text
    assert r.json()["key_set"] and "sk-org" not in r.text

    hook = client.post(f"/programs/{pid}/webhooks", headers=lead, json={
        "name": "#range", "url": "https://chat.example/hooks/x", "format": "slack", "events": ["agent.report"]}).json()
    assert client.post(f"/programs/{pid}/agents", headers=as_user(org, "ana", "analyst"),
                       json={"name": "x", "instruction": INSTR}).status_code in (403, 404)
    a = client.post(f"/programs/{pid}/agents", headers=lead, json={"name": "Investigator", "instruction": INSTR})
    assert a.status_code == 201, a.text
    a = a.json()

    plan = client.post(f"/programs/{pid}/test-plans", headers=lead, json={"name": "Yard trials"}).json()
    tp = client.post(f"/test-plans/{plan['id']}/test-points", headers=lead, json={
        "code": "TP-02", "title": "Yard speed limit", "limits": [{"channel": SPEED, "kind": "max", "hi": 50}]}).json()
    run = client.post(f"/programs/{pid}/runs", headers=lead, data={"test_points": tp["id"]}, files={
        "file": ("kenworth_t660_drive.log", (REAL / "kenworth_t660_drive.log").read_bytes()),
        "dbc": ("j1939_demo.dbc", (REAL / "j1939_demo.dbc").read_bytes())}).json()
    worker.ingest(stores.queued[-1])  # checks fail -> the run agent is queued by the worker itself
    queued = [i for i in stores.refreshes if isinstance(i, uuid.UUID)]
    assert len(queued) == 1
    agents.run_agent(queued[0])

    rep = client.get(f"/runs/{run['id']}/agent-reports", headers=lead).json()
    assert len(rep) == 1 and rep[0]["status"] == "done", rep
    rep = rep[0]
    assert rep["agent"] == "Investigator" and rep["provider"] == "openai" and rep["model"] == "gpt-test"
    assert rep["reply"].startswith("- Verdict: problem. TP-02 failed")
    assert rep["trace"][0]["tool"] == "run_checks" and rep["trace"][0]["ok"]
    ev = rep["evidence"][0]
    assert ev["channel"] == SPEED and ev["hi"] == 50 and ev["band"] and ev["run_id"] == run["id"]
    chat = [q for q in sent if q.full_url.endswith("/chat/completions")]
    assert chat[0].full_url == "https://llm.example/v1/chat/completions"
    assert chat[0].get_header("Authorization") == "Bearer sk-org-own-key"
    assert INSTR in json.loads(chat[0].data)["messages"][1]["content"]

    d = client.get(f"/webhooks/{hook['id']}/deliveries", headers=lead).json()
    assert [x["event"] for x in d] == ["agent.report"]
    with SessionLocal() as db:  # the agent is a read-only member of this program only
        ar = db.get(AgentRun, queued[0])
        from app.models import Agent

        svc = db.get(Agent, ar.agent_id).user_id
        assert [(m.program_id, m.role) for m in db.query(ProgramMember).filter(ProgramMember.user_id == svc)] == [
            (uuid.UUID(pid), "analyst")]
    mem = client.get(f"/programs/{pid}/members", headers=lead).json()
    bot = [m for m in mem if m.get("email", "").startswith("agent-")]
    assert len(bot) == 1 and bot[0]["role"] == "analyst"

    # a clean run is skipped (only_flagged); deleting the agent removes its access
    assert client.delete(f"/agents/{a['id']}", headers=lead).status_code == 204
    assert not [m for m in client.get(f"/programs/{pid}/members", headers=lead).json()
                if m.get("email", "").startswith("agent-")]
    actions = {x["action"] for x in client.get("/audit", headers=admin).json()}
    assert {"agent.create", "agent.report", "agent.delete", "analyst.provider.set"} <= actions


def test_daily_agent_fires_once_per_day(client, as_user, org, stores, monkeypatch):  # noqa: F811
    lead, pid = _setup(client, as_user, org)
    hour = datetime.now(UTC).hour
    a = client.post(f"/programs/{pid}/agents", headers=lead, json={
        "name": "Morning brief", "instruction": INSTR, "trigger": "daily", "hour_utc": hour}).json()
    fired = agents.daily_tick()
    assert len(fired) == 1 and agents.daily_tick() == []  # not twice in 20 h
    client.patch(f"/agents/{a['id']}", headers=lead, json={"enabled": False})
    assert client.get(f"/programs/{pid}/agents", headers=lead).json()[0]["enabled"] is False
    assert client.post(f"/agents/{a['id']}/run", headers=lead, json={}).status_code == 202
    assert client.get(f"/agents/{a['id']}/runs", headers=lead).json()[0]["status"] == "queued"
