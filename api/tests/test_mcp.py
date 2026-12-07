"""MCP server: handshake, tool list, tool calls on a real flight log, scoped by the caller's API key."""

import json
from pathlib import Path

from test_runs import _setup, stores  # noqa: F401

from app import worker

REAL = Path(__file__).resolve().parents[2] / "testdata" / "real" / "sample.ulg"


def rpc(client, h, method, params=None, rid=1):
    r = client.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
    assert r.status_code == 200, r.text
    return r.json()


def call(client, h, tool, **args):
    res = rpc(client, h, "tools/call", {"name": tool, "arguments": args})["result"]
    return res["isError"], (res["content"][0]["text"] if res["isError"] else json.loads(res["content"][0]["text"]))


def test_mcp_tools_on_real_flight_scoped_by_key(client, as_user, org, stores):  # noqa: F811
    lead, pid = _setup(client, as_user, org)
    up = client.post(f"/programs/{pid}/runs", files={"file": ("sample.ulg", REAL.read_bytes())}, headers=lead).json()
    worker.ingest(stores.queued[-1])
    other = client.post("/programs", json={"name": "Other"}, headers=lead).json()["id"]
    up2 = client.post(f"/programs/{other}/runs", files={"file": ("x.ulg", REAL.read_bytes())}, headers=lead).json()
    key = client.post(f"/programs/{pid}/api-keys", json={"name": "claude", "role": "analyst"}, headers=lead).json()
    bot = {"authorization": f"Bearer {key['token']}"}

    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 401
    init = rpc(client, bot, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                           "clientInfo": {"name": "test", "version": "0"}})["result"]
    assert init["protocolVersion"] == "2025-06-18" and "tools" in init["capabilities"]
    assert init["serverInfo"]["name"] == "redline"
    note = client.post("/mcp", headers=bot, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert note.status_code == 202

    tools = {t["name"]: t for t in rpc(client, bot, "tools/list")["result"]["tools"]}
    assert {"search", "get_run", "run_health", "investigate", "channel_stats"} <= tools.keys()
    assert tools["get_run"]["inputSchema"]["required"] == ["run_id"]

    err, run = call(client, bot, "get_run", run_id=up["id"])
    assert not err and run["id"] == up["id"] and run["channels_total"] > 10
    c0 = next(c for c in run["channels_first_40"] if c["v_mean"] is not None)
    ch = c0["name"].removeprefix("<untrusted_telemetry>").removesuffix("</untrusted_telemetry>")  # file text
    err, st = call(client, bot, "channel_stats", run_id=up["id"], channel=ch)
    assert not err and abs(st["mean"] - c0["v_mean"]) <= 1e-6 * max(1, abs(c0["v_mean"]))  # every sample vs catalog
    err, found = call(client, bot, "search", query=ch)
    assert not err and any(c["run_id"] == up["id"] for c in found["channels"])

    err, msg = call(client, bot, "get_run", run_id=up2["id"])  # other program: the key cannot see it
    assert err and "not found" in msg.lower()
    err, msg = call(client, bot, "get_run")
    assert err and "bad arguments" in msg
    assert "error" in rpc(client, bot, "tools/call", {"name": "drop_tables", "arguments": {}})
    assert rpc(client, bot, "nope")["error"]["code"] == -32601
