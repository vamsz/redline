"""Live Ops on real recordings: the real Kenworth T660 J1939 capture is streamed as line protocol / JSON exactly as a
Telegraf or SDK client would send it → live run → redline alert → stop → ordinary run. Stores faked (see test_runs)."""

import uuid

import numpy as np
import pytest
from test_runs import REAL, stores  # noqa: F401  (fixture)

from app import connections, live, liveagent, parsers
from app.models import Channel


@pytest.fixture(scope="module")
def truck():
    """Real engine speed + wheel speed of the T660 yard drive (Colorado State University capture)."""
    ch = {c.name: c for c in parsers.parse(str(REAL / "kenworth_t660_drive.log"), "candump",
                                           str(REAL / "j1939_demo.dbc"))}
    return ch["EEC1.EngineSpeed"], ch["CCVS1.WheelBasedVehicleSpeed"]


def lp(measurement: str, field: str, c, sl: slice) -> str:
    """Real samples → InfluxDB line protocol, one line per sample, original J1939 timestamps (ns)."""
    return "\n".join(f"{measurement} {field}={float(c.v[i])!r} {c.t_ns[i]}" for i in range(*sl.indices(len(c.v))))


@pytest.fixture
def published(monkeypatch):
    msgs = []
    monkeypatch.setattr(live, "publish", lambda rid, m: msgs.append((rid, m)))
    monkeypatch.setattr(live, "agent_online", lambda: True)
    return msgs


def _program(client, as_user, org):
    lead = as_user(org, "lead", "program_lead")
    pid = client.post("/programs", json={"name": "T660 trials"}, headers=lead).json()["id"]
    return lead, pid


def test_line_protocol_with_real_samples(truck):
    rpm, kmh = truck
    text = (f"j1939,ecu=engine,bus=can1 engine_speed_rpm={float(rpm.v[0])!r},running=t,sa=0i {rpm.t_ns[0]}\n"
            f'j1939,ecu=brakes\\ ctrl,bus=can1 wheel_speed_kmh={float(kmh.v[0])!r},note="EC-60" {kmh.t_ns[0]}\n'
            "# Telegraf comment line\n\n"
            f"j1939,ecu=engine,bus=can1 engine_speed_rpm={float(rpm.v[1])!r}")
    pts = live.parse_line_protocol(text, now_ns=rpm.t_ns[1])
    assert pts["j1939.can1.engine.engine_speed_rpm"] == ([rpm.t_ns[0], rpm.t_ns[1]], [672.0, rpm.v[1]])
    assert pts["j1939.can1.engine.running"][1] == [1.0] and pts["j1939.can1.engine.sa"][1] == [0.0]
    assert pts["j1939.can1.brakes ctrl.wheel_speed_kmh"][1] == [kmh.v[0]]  # escaped space in a tag value
    assert "j1939.can1.brakes ctrl.note" not in pts  # strings aren't samples
    # Telegraf inputs.opcua tags each field with its node id: a tag repeating the field name is not part of the name
    opc = live.parse_line_protocol(f"stand,id=ns\\=2;s\\=engine_speed_rpm engine_speed_rpm={rpm.v[0]} {rpm.t_ns[0]}", 0)
    assert opc == {"stand.engine_speed_rpm": ([rpm.t_ns[0]], [672.0])}
    with pytest.raises(ValueError):
        live.parse_line_protocol("j1939", 0)
    with pytest.raises(ValueError, match="line 1: invalid field value"):  # unquoted junk is rejected, never dropped
        live.parse_line_protocol("j1939 engine_speed_rpm=np.float64(672.0)", 0)


def test_json_points_with_real_samples(truck):
    rpm, _ = truck
    doc = [{"t_ns": int(rpm.t_ns[0]), "values": {"rpm": float(rpm.v[0]), "flag": True, "ecu": "engine"}},
           {"values": {"rpm": float(rpm.v[1])}}]
    assert live.parse_json_points(doc, int(rpm.t_ns[1])) == {"rpm": ([int(rpm.t_ns[0]), int(rpm.t_ns[1])],
                                                                     [672.0, float(rpm.v[1])])}
    with pytest.raises(ValueError):
        live.parse_json_points({"rpm": 568.5}, 0)


def test_push_feed_end_to_end(client, as_user, org, stores, published, truck):  # noqa: F811
    rpm, kmh = truck
    lead, pid = _program(client, as_user, org)
    feed = client.post(f"/programs/{pid}/live", json={"kind": "push", "name": "T660 J1939 via Telegraf"}, headers=lead)
    assert feed.status_code == 201 and feed.json()["status"] == "live"
    rid = feed.json()["id"]

    first_10s = slice(0, int(np.searchsorted(rpm.t_ns, rpm.t_ns[0] + 10 * 10**9)))
    body = lp("eec1", "engine_speed", rpm, first_10s) + "\n" + lp("ccvs1", "wheel_speed", kmh, slice(0, 100))
    r = client.post(f"/live/{rid}/write", content=body, headers={**lead, "content-type": "text/plain"})
    n_rpm = first_10s.stop
    assert r.status_code == 200 and r.json() == {"accepted": n_rpm + 100, "channels": 2}
    nxt = {"t_ns": int(rpm.t_ns[n_rpm]), "values": {"eec1.engine_speed": float(rpm.v[n_rpm])}}  # SDK-style JSON
    assert client.post(f"/live/{rid}/write", json=nxt, headers=lead).json()["accepted"] == 1

    run = client.get(f"/runs/{rid}", headers=lead).json()
    ch = next(c for c in run["channels"] if c["name"] == "eec1.engine_speed")
    seg = rpm.v[: n_rpm + 1]
    assert (ch["sample_count"], ch["v_min"], ch["v_max"]) == (n_rpm + 1, seg.min(), seg.max())  # merged batches
    assert ch["v_mean"] == pytest.approx(seg.mean())
    assert run["sample_count"] == n_rpm + 101
    assert published[0][0] == uuid.UUID(rid) and len(published[0][1]["ch"]) == 2  # watchers got the batch
    assert client.get(f"/runs/{rid}/data?channels={ch['id']}", headers=lead).status_code == 200  # plottable live

    dash = client.get("/live", headers=lead).json()
    assert dash["agent_online"] and [f["id"] for f in dash["feeds"]] == [rid]
    assert dash["feeds"][0]["channels"] == 2 and dash["feeds"][0]["program"] == "T660 trials"

    assert client.post(f"/runs/{rid}/reparse", headers=lead).status_code == 409  # no raw file behind a live run
    stop = client.post(f"/live/{rid}/stop", headers=lead)
    assert stop.json()["status"] == "ready" and stores.refreshes == [uuid.UUID(rid)]  # checks/formulas run next
    assert client.post(f"/live/{rid}/write", content=lp("eec1", "engine_speed", rpm, slice(0, 1)),
                       headers=lead).status_code == 409
    actions = [a["action"] for a in client.get("/audit", headers=as_user(org, "admin", "org_admin")).json()]
    assert "live.start" in actions and "live.stop" in actions


def test_live_redline_on_real_overspeed(client, as_user, org, stores, published, monkeypatch, truck):  # noqa: F811
    """The truck really exceeded 50 km/h from t=65.3 s to 88.1 s; streamed live, the yard speed redline fires once."""
    _, kmh = truck
    monkeypatch.setattr(connections, "check_url", lambda u: u)  # no DNS in unit tests
    lead, pid = _program(client, as_user, org)
    plan = client.post(f"/programs/{pid}/test-plans", headers=lead, json={"name": "Yard trials"}).json()
    client.post(f"/test-plans/{plan['id']}/test-points", headers=lead, json={"scope": "program", 
        "code": "TP-SPD", "title": "Yard speed limit", "limits": [{"channel": "ccvs1.wheel_speed", "kind": "max",
                                                                   "hi": 50}]})
    hook = client.post(f"/programs/{pid}/webhooks", headers=lead,
                       json={"name": "range-slack", "url": "https://hooks.example.com/x", "events": ["live.redline"]})
    assert hook.status_code == 201, hook.text
    sent = []
    monkeypatch.setattr(connections, "enqueue_deliveries", lambda ids: sent.extend(ids))
    rid = client.post(f"/programs/{pid}/live", json={"kind": "push"}, headers=lead).json()["id"]

    t_rel = (kmh.t_ns - kmh.t_ns[0]) / 1e9
    before, during, later = (slice(0, int(np.searchsorted(t_rel, 60))),
                             slice(int(np.searchsorted(t_rel, 60)), int(np.searchsorted(t_rel, 70))),
                             slice(int(np.searchsorted(t_rel, 70)), int(np.searchsorted(t_rel, 80))))
    client.post(f"/live/{rid}/write", content=lp("ccvs1", "wheel_speed", kmh, before), headers=lead)
    assert not any(m.get("alerts") for _, m in published)  # first minute: within limit
    n = len(published)
    client.post(f"/live/{rid}/write", content=lp("ccvs1", "wheel_speed", kmh, during), headers=lead)
    assert [list(m) for _, m in published[n:]] == [["ch"], ["alerts", "events"]]  # samples on screen before storage
    alert = published[-1][1]["alerts"][0]
    assert alert["test_point"] == "TP-SPD" and alert["observed"] == kmh.v[during].max() > 50 and len(sent) == 1
    n = len(published)
    client.post(f"/live/{rid}/write", content=lp("ccvs1", "wheel_speed", kmh, later), headers=lead)
    assert not any(m.get("alerts") for _, m in published[n:])  # still over, but throttled: one alert per 10 s
    run = client.get(f"/runs/{rid}", headers=lead).json()
    assert [e["level"] for e in run["events"]] == ["REDLINE"]
    assert client.get("/live", headers=lead).json()["feeds"][0]["alerts"] == 1


def test_live_start_rules(client, as_user, org, monkeypatch):
    lead, pid = _program(client, as_user, org)
    analyst = as_user(org, "ana", "analyst")
    client.post(f"/programs/{pid}/members", headers=lead, json={"email": f"ana@{org}.in", "role": "analyst"})
    assert client.post(f"/programs/{pid}/live", json={"kind": "push"}, headers=analyst).status_code in (403, 404)
    bad = client.post(f"/programs/{pid}/live", json={"kind": "mavlink_udp", "port": 80}, headers=lead)
    assert bad.status_code == 422
    port = 14550 + int(uuid.uuid4().int % 10)
    ok = client.post(f"/programs/{pid}/live", json={"kind": "mavlink_udp", "port": port}, headers=lead)
    if ok.status_code == 201:  # another test may hold the port in the shared test DB
        assert client.post(f"/programs/{pid}/live", json={"kind": "mavlink_udp", "port": port},
                           headers=lead).status_code == 409
        client.post(f"/live/{ok.json()['id']}/stop", headers=lead)
    assert client.post(f"/programs/{pid}/live", json={"kind": "opensky", "bbox": [0, 0, 10, 10]},
                       headers=lead).status_code == 422  # 100 sq deg: too big
    monkeypatch.setattr(connections, "INTERNET", False)
    assert client.post(f"/programs/{pid}/live", json={"kind": "opensky", "bbox": [12.8, 77.4, 13.4, 78.0]},
                       headers=lead).status_code == 403
    assert client.post(f"/programs/{pid}/live", json={"kind": "replay"}, headers=lead).status_code == 422


def test_replay_picks_flight_review_topics_from_real_log():
    chans = [Channel(name=c.name, unit=c.unit, sample_count=len(c.v), v_min=float(c.v.min()), v_max=float(c.v.max()))
             for c in parsers.parse(str(REAL / "px4_v6x_hexa_flight.ulg"), "ulog") if len(c.v)]
    assert len(chans) > liveagent.REPLAY_MAX_CHANNELS  # 2,000+ real channels: must choose
    picked = liveagent.replay_channels(chans)
    assert len(picked) == liveagent.REPLAY_MAX_CHANNELS
    topics = [liveagent._topic(c.name) in liveagent.REPLAY_TOPICS for c in picked]
    assert topics == sorted(topics, reverse=True)  # every Flight Review topic before anything else
    assert "vehicle_attitude.roll_deg" in {c.name for c in picked}


def test_decimate_keeps_real_spikes():
    acc = {c.name: c for c in parsers.parse(str(REAL / "sample.ulg"), "ulog")}["sensor_combined.accelerometer_m_s2[2]"]
    d = live._decimate(acc.t_ns, acc.v)
    assert len(d["t"]) <= 200
    assert min(d["v"]) == acc.v.min() and max(d["v"]) == acc.v.max()  # -14.11 / -6.25 m/s² survive 17,070 → 200


def test_live_socket_drops_viewer_when_token_expires(client, as_user, org, published, monkeypatch):
    """The live WebSocket re-checks access while open: an expired token (or a removed member) stops streaming."""
    import asyncio
    import time

    from conftest import token
    from starlette.websockets import WebSocketDisconnect

    class Pubsub:
        async def subscribe(self, *_): pass
        async def unsubscribe(self, *_): pass
        async def get_message(self, **_):
            await asyncio.sleep(0.2)

    class Redis:
        def __init__(self, **_): pass
        def pubsub(self): return Pubsub()
        async def aclose(self): pass

    monkeypatch.setattr(live.aredis, "Redis", Redis)
    monkeypatch.setattr(live, "REAUTH_S", 0)
    lead, pid = _program(client, as_user, org)
    rid = client.post(f"/programs/{pid}/live", json={"kind": "push", "name": "J1939"}, headers=lead).json()["id"]
    short = token(f"{org}-lead", f"lead@{org}.in", org, ["program_lead"], exp=int(time.time()) + 2)
    with client.websocket_connect(f"/live/{rid}/ws") as ws:
        ws.send_text(short)
        assert ws.receive_json() == {"status": "live"}
        t = time.monotonic()
        with pytest.raises(WebSocketDisconnect) as closed:
            while time.monotonic() - t < 10:
                ws.receive_json()  # pings while the token is valid
        assert closed.value.code == 1008 and time.monotonic() - t >= 1


def test_udp_feed_records_only_its_first_sender():
    """UDP has no authentication: a second host on the range network must not inject samples into the record."""
    f = liveagent.Feed(uuid.uuid4(), {"kind": "mavlink_udp", "port": 14550})
    assert f.from_sender("10.0.0.5") and f.from_sender("10.0.0.5")
    assert not f.from_sender("10.0.0.66") and not f.from_sender("10.0.0.66")
    assert [e["level"] for e in f.events] == ["INFO", "WARNING"]  # the refused host is noted once
    pinned = liveagent.Feed(uuid.uuid4(), {"kind": "nmea_udp", "port": 10110, "allow_from": "192.168.1.20"})
    assert not pinned.from_sender("192.168.1.99") and pinned.from_sender("192.168.1.20")


def test_udp_datagrams_from_another_host_are_dropped_before_parsing():
    """Real sockets: the receive hook hands the parser only the feed's sender; anything else never reaches it."""
    import socket

    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.bind(("127.0.0.1", 0))
    rx.settimeout(2)
    tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        open_feed = liveagent.Feed(uuid.uuid4(), {"kind": "mavlink_udp", "port": 0})
        tx.sendto(b"\xfd\x09", rx.getsockname())
        assert liveagent._datagram(rx, open_feed) == b"\xfd\x09" and open_feed.sender == "127.0.0.1"
        pinned = liveagent.Feed(uuid.uuid4(), {"kind": "mavlink_udp", "port": 0, "allow_from": "10.1.1.1"})
        tx.sendto(b"\xfd\x09", rx.getsockname())
        assert liveagent._datagram(rx, pinned) == b""
        assert pinned.events[-1]["text"].startswith("ignored packets from 127.0.0.1")
    finally:
        rx.close()
        tx.close()


def test_push_reads_units_from_channel_names(client, as_user, org, stores, published):  # noqa: F811
    """Telegraf / SDK clients send `accel_x [m/s²]` (what a CSV header carries); CSV upload already splits it."""
    imu = next(c for c in parsers.parse(str(REAL / "sample_imu.csv"), "csv") if c.name == "accel_x")
    lead, pid = _program(client, as_user, org)
    rid = client.post(f"/programs/{pid}/live", json={"kind": "push", "name": "IMU"}, headers=lead).json()["id"]
    body = "\n".join(f"imu accel_x\\ [m/s²]={float(imu.v[i])!r} {imu.t_ns[i]}" for i in range(50))  # Telegraf escaping
    r = client.post(f"/live/{rid}/write", content=body, headers={**lead, "content-type": "text/plain"})
    assert r.json()["accepted"] == 50
    via_json = {"t_ns": int(imu.t_ns[50]), "values": {"imu.gyro_x [rad/s]": 0.5, "no_unit": 1.0}}
    assert client.post(f"/live/{rid}/write", json=via_json, headers=lead).status_code == 200
    got = {c["name"]: c["unit"] for c in client.get(f"/runs/{rid}", headers=lead).json()["channels"]}
    assert got == {"imu.accel_x": "m/s²", "imu.gyro_x": "rad/s", "no_unit": ""}


def test_agent_streams_every_sample_once_before_storing(client, as_user, org, stores, published, truck):  # noqa: F811
    """MAVLink/NMEA feeds: the screen gets new samples every PREVIEW_S, storage every FLUSH_S. Across both paths each
    real sample reaches watchers exactly once, and everything shown is stored."""
    rpm, _ = truck
    lead, pid = _program(client, as_user, org)
    rid = client.post(f"/programs/{pid}/live", json={"kind": "push"}, headers=lead).json()["id"]
    feed = liveagent.Feed(uuid.UUID(rid), {"kind": "mavlink_udp", "port": 14550})
    n = 600
    for i in range(n):  # real engine-speed samples arriving one by one; preview between, store every 150
        feed.add("EEC1.rpm", "rpm", int(rpm.t_ns[i]), float(rpm.v[i]))
        if i % 150 == 149:
            feed.flush()
        elif i % 25 == 24:
            feed.preview()
    feed.flush()
    shown = [v for _, m in published for c in m.get("ch", {}).values() for v in c["v"]]
    assert shown == rpm.v[:n].tolist()  # in order, no gaps, no repeats
    assert sum(1 for _, m in published if "ch" in m) > 4  # previews, not only one message per store
    ch = client.get(f"/runs/{rid}", headers=lead).json()["channels"][0]
    assert ch["sample_count"] == n
