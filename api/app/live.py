"""Live Ops: feeds from other systems stream into a live run; browsers watch over WebSocket; redlines alert live.

A live session IS a run (status "live", format "live"): samples land in ClickHouse as they arrive, so when the test
ends the session is already a normal, analyzable run (formulas, checks, reports, compare).

Sources
  push         HTTP POST of InfluxDB line protocol or JSON → Telegraf (300+ inputs: Modbus, OPC UA, MQTT, SNMP,
               serial…), LabVIEW, Node-RED, scripts, the Python SDK. Goes straight through the API.
  mavlink_udp  vehicle / GCS / SITL / MAVProxy forwards MAVLink to the live agent's UDP port.
  signalk_tcp  live Signal K deltas from a boat's server (TCP 8375: OpenPlotter, Cerbo GX, signalk-server).
  sbs_tcp      live ADS-B from a receiver's SBS/BaseStation TCP port (dump1090, readsb, PiAware: 30003).
  opensky      live ADS-B traffic over a bounding box (OpenSky Network; internet connector).
  replay       a stored run re-streamed at real time (procedure rehearsal, conductor training, demos).
The last three run in the live agent process (app.liveagent).
"""

import asyncio
import hashlib
import json
import logging
import math
import os
import time
import uuid
from datetime import UTC, datetime
from functools import cache
from typing import Literal

import numpy as np
import redis
import redis.asyncio as aredis
from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, case, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import checks, parsers, pipeline, storage, worker
from .access import _can_write, _program, _readable_programs, _run, _run_out
from .auth import Ctx, ctx, resolve
from .db import SessionLocal, get_db
from .models import Channel, Limit, Program, Run, TestPlan, TestPoint, TestPointRun

log = logging.getLogger("redline.live")
router = APIRouter()

REDIS_HOST = os.environ.get("REDIS_HOST", "localhost")
MAV_PORTS = (14550, 14559)  # published by the live agent container (deploy/docker-compose.yml)
NMEA_PORTS = (10110, 10119)  # NMEA 0183 over UDP (10110 = the IANA NMEA-over-IP port)
DISCOVER_KEY = "discover:"  # + port: what the live agent hears there (discover.py)
PUSH_MAX_BYTES = 5 * 1024 * 1024
REAUTH_S = 60  # live WebSocket re-checks token + membership this often
# seconds of silence before a feed shows as quiet (ADS-B polls every 15 s, Digitraffic AIS every 30 s + latency)
STALE_S = {"opensky": 60, "ais_digitraffic": 120}
ALERT_EVERY_S = 10  # one redline alert per limit per 10 s: a stuck sensor must not flood Slack
HEARTBEAT_KEY = "redline:liveagent:heartbeat"
_last_alert: dict[tuple[uuid.UUID, uuid.UUID], float] = {}


@cache
def _redis() -> redis.Redis:
    return redis.Redis(host=REDIS_HOST, socket_timeout=2)


def last_rx(run_id: uuid.UUID) -> float | None:
    """Wall-clock time the API / agent last received data for this feed (sample stamps may be historical)."""
    try:
        v = _redis().get(f"live:rx:{run_id}")
        return float(v) if v else None
    except redis.RedisError:
        return None


def publish(run_id: uuid.UUID, msg: dict):
    try:
        if msg.get("ch"):
            _redis().set(f"live:rx:{run_id}", time.time(), ex=7 * 86400)
        _redis().publish(f"live:{run_id}", json.dumps(msg, separators=(",", ":")))
    except redis.RedisError as e:  # data is already stored; only the live view misses this batch
        log.warning("live publish failed: %s", e)


def agent_online() -> bool:
    try:
        return bool(_redis().exists(HEARTBEAT_KEY))
    except redis.RedisError:
        return False


# ---------- ingest: line protocol / JSON → batch ----------

Batch = dict[str, tuple[np.ndarray, np.ndarray, str]]  # name → (t_ns int64, v float64, unit)


def _split(s: str, sep: str) -> list[str]:
    """Split on unescaped `sep` outside double quotes; drops escape backslashes (line protocol rules)."""
    out, cur, quoted, esc = [], [], False, False
    for ch in s:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == '"':
            quoted = not quoted
            cur.append(ch)
        elif ch == sep and not quoted:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return out


def _field_value(raw: str) -> float | None:
    if raw.startswith('"'):
        return None  # string fields: not plottable
    if raw in ("t", "T", "true", "True", "TRUE"):
        return 1.0
    if raw in ("f", "F", "false", "False", "FALSE"):
        return 0.0
    try:
        return float(raw[:-1] if raw[-1:] in "iu" else raw)
    except ValueError:
        raise ValueError(f"invalid field value {raw!r} (strings must be double-quoted)") from None


def parse_line_protocol(text: str, now_ns: int) -> dict[str, tuple[list[int], list[float]]]:
    """InfluxDB line protocol (Telegraf's native output). `meas,tag=a field=1.5,f2=3i 1700000000000000000`
    → channel `meas.a.field`. Timestamp in ns, defaults to arrival time. Bad lines raise ValueError."""
    out: dict[str, tuple[list[int], list[float]]] = {}
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p for p in _split(line, " ") if p]
        if len(parts) not in (2, 3):
            raise ValueError(f"line {n}: expected 'measurement[,tags] fields [timestamp]'")
        head = _split(parts[0], ",")
        tags = [v for _, v in sorted(kv.split("=", 1) for kv in head[1:] if "=" in kv)]
        t = int(parts[2]) if len(parts) == 3 else now_ns
        for kv in _split(parts[1], ","):
            if "=" not in kv:
                raise ValueError(f"line {n}: bad field '{kv}'")
            k, raw = kv.split("=", 1)
            try:
                v = _field_value(raw)
            except ValueError as e:
                raise ValueError(f"line {n}: {e}") from None
            if v is not None and math.isfinite(v):
                # a tag that repeats the field's own name (OPC UA node id "ns=2;s=rpm" on field rpm) adds nothing
                name = ".".join([head[0], *(g for g in tags if g != k and not g.endswith("=" + k)), k])
                ts, vs = out.setdefault(name[:255], ([], []))
                ts.append(t)
                vs.append(v)
    return out


def parse_json_points(doc, now_ns: int) -> dict[str, tuple[list[int], list[float]]]:
    """{"t_ns"?: int, "values": {"name": number}} or a list of them (same shape as Nominal's enqueue(name, t, v))."""
    out: dict[str, tuple[list[int], list[float]]] = {}
    for p in doc if isinstance(doc, list) else [doc]:
        if not isinstance(p, dict) or not isinstance(p.get("values"), dict):
            raise ValueError('each point needs {"values": {"channel": number}}')
        t = int(p.get("t_ns") or now_ns)
        for k, v in p["values"].items():
            if isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v):
                ts, vs = out.setdefault(str(k)[:255], ([], []))
                ts.append(t)
                vs.append(float(v))
    return out


# ---------- the sink every live source goes through ----------

def _channel_ids(db: Session, run_id: uuid.UUID, batch: Batch) -> dict[str, uuid.UUID]:
    ids = dict(db.execute(select(Channel.name, Channel.id).where(Channel.run_id == run_id,
                                                                 Channel.name.in_(list(batch)))).all())
    for name, (_, v, unit) in batch.items():
        if name in ids:
            continue
        try:
            with db.begin_nested():  # two writers creating the same new channel: the loser re-reads
                c = Channel(id=uuid.uuid4(), run_id=run_id, name=name, unit=unit[:32], sample_count=0,
                            v_min=float(v.min()), v_max=float(v.max()), v_mean=float(v.mean()))
                db.add(c)
                db.flush()
            ids[name] = c.id
        except IntegrityError:
            ids[name] = db.scalar(select(Channel.id).where(Channel.run_id == run_id, Channel.name == name))
    return ids


def push(db: Session, run: Run, batch: Batch, events: list[dict] | None = None, shown=frozenset()) -> int:
    """Store a batch in the live run (ClickHouse + atomic catalog stats), check redlines, fan out to watchers.
    `shown`: channels the caller already streamed to watchers (the live agent's 20 ms preview): not sent twice."""
    batch = {k: (t[np.isfinite(v)], v[np.isfinite(v)], u) for k, (t, v, u) in batch.items()}
    batch = {k: x for k, x in batch.items() if len(x[0])}
    if not batch and not events:
        return 0
    ids = _channel_ids(db, run.id, batch)
    if fresh := {k: x for k, x in batch.items() if k not in shown}:  # watchers first: the screen never waits on
        # storage (a failed insert fails this request and the sender resends)
        publish(run.id, {"ch": {str(ids[k]): {"n": k, "u": u, **_decimate(t, v)} for k, (t, v, u) in fresh.items()}})
    storage.insert_many(run.id, [(ids[k], t, v) for k, (t, v, _) in batch.items()])
    stats = [{"cid": ids[k], "b_lo": float(v.min()), "b_hi": float(v.max()), "b_s": float(v.sum()), "b_m": len(v)}
             for k, (_, v, _u) in batch.items()]
    n = sum(s["b_m"] for s in stats)
    if stats:  # one executemany (psycopg pipelines it), not a round trip per channel: 200 channels cost 130 ms
        ch, m = Channel.__table__.c, bindparam("b_m")
        db.connection().execute(update(Channel.__table__).where(ch.id == bindparam("cid")).values(  # SQL-side: no lost
            v_mean=(func.coalesce(ch.v_mean, 0) * ch.sample_count + bindparam("b_s")) / (ch.sample_count + m),  # update
            sample_count=ch.sample_count + m,
            v_min=case((ch.v_min > bindparam("b_lo"), bindparam("b_lo")), else_=ch.v_min),
            v_max=case((ch.v_max < bindparam("b_hi"), bindparam("b_hi")), else_=ch.v_max)), stats)
    if batch:
        t0 = min(int(t.min()) for t, _, _ in batch.values())
        t1 = max(int(t.max()) for t, _, _ in batch.values())
        db.execute(update(Run).where(Run.id == run.id).values(
            sample_count=Run.sample_count + n,
            t_start_ns=case((or_(Run.t_start_ns.is_(None), Run.t_start_ns > t0), t0), else_=Run.t_start_ns),
            t_end_ns=case((or_(Run.t_end_ns.is_(None), Run.t_end_ns < t1), t1), else_=Run.t_end_ns)))
    alerts = _redlines(db, run, batch)
    new_events = list(events or []) + [{"t_ns": a["t_ns"], "level": "REDLINE", "text": a["text"]} for a in alerts]
    if new_events:
        db.refresh(run)
        meta = dict(run.meta or {})
        meta["events"] = (meta.get("events", []) + new_events)[-500:]
        run.meta = meta
    hooks = []
    if alerts:
        from .connections import emit  # lazy: connections imports worker/ingest

        for a in alerts:
            hooks += emit(db, run.program_id, "live.redline", {"run_id": str(run.id), "run": run.name, **a})
    db.commit()
    if hooks:
        from .connections import enqueue_deliveries

        enqueue_deliveries(hooks)
    if new_events:
        publish(run.id, {"alerts": alerts, "events": [{"t": e["t_ns"] / 1e9, "level": e["level"], "text": e["text"]}
                                                      for e in new_events]})
    return n


def _decimate(t: np.ndarray, v: np.ndarray, keep: int = 200) -> dict:
    """Watchers get at most ~keep points per channel per batch (min/max pairs keep spikes visible)."""
    if len(t) > keep:
        k = len(t) // (keep // 2)
        cut = len(t) - len(t) % k
        tb, vb = t[:cut].reshape(-1, k), v[:cut].reshape(-1, k)
        lo, hi = vb.argmin(1), vb.argmax(1)
        idx = np.sort(np.stack([lo, hi], 1), axis=1)
        rows = np.repeat(np.arange(len(tb)), 2)
        t, v = tb[rows, idx.ravel()], vb[rows, idx.ravel()]
    return {"t": (t / 1e9).round(6).tolist(), "v": v.tolist()}


def _redlines(db: Session, run: Run, batch: Batch) -> list[dict]:
    """Limits of open test points that judge this run (program-wide, or linked to the live run), on each batch.
    ponytail: min/max/range/rate per batch; duration limits and evaluation windows need history, so they are
    judged on the full run at stop."""
    if not batch:
        return []
    linked = select(TestPointRun.test_point_id).where(TestPointRun.run_id == run.id)
    rows = db.execute(
        select(Limit, TestPoint.code, TestPoint.title).join(TestPoint, TestPoint.id == Limit.test_point_id)
        .join(TestPlan, TestPlan.id == TestPoint.plan_id)
        .where(TestPlan.program_id == run.program_id, TestPoint.status == "open", Limit.kind != "duration",
               (TestPoint.scope == "program") | TestPoint.id.in_(linked),
               Limit.channel.in_(list(batch)))).all()
    out, now = [], time.monotonic()
    for lim, code, title in rows:
        t, v, unit = batch[lim.channel]
        if lim.kind == "rate" and len(t) < 2:
            continue
        verdict = checks.evaluate(lim.kind, lim.lo, lim.hi, lim.window_s, t, v)
        if verdict.passed is not False or now - _last_alert.get((run.id, lim.id), -1e9) < ALERT_EVERY_S:
            continue
        _last_alert[(run.id, lim.id)] = now
        out.append({"test_point": code, "title": title, "channel": lim.channel, "kind": lim.kind,
                    "observed": verdict.observed, "detail": verdict.detail, "t_ns": verdict.t0_ns or int(t[0]),
                    "text": f"REDLINE {code} {lim.channel}: {verdict.detail}"})
    return out


def finish(db: Session, run: Run, reason: str = "stopped"):
    """Close a live session → ordinary run; derived channels + full checks (incl. duration) run in the worker."""
    meta = dict(run.meta or {})
    meta["source"] = {**meta.get("source", {}), "stopped_at": datetime.now(UTC).isoformat(), "stop_reason": reason}
    run.meta = meta
    run.status = "ready" if run.sample_count else "failed"
    run.error = "" if run.sample_count else "no data received"
    db.commit()
    publish(run.id, {"status": run.status})
    if run.status == "ready":
        worker.enqueue(run.id, "refresh_run")


# ---------- routes ----------

class LiveIn(BaseModel):
    kind: Literal["push", "mavlink_udp", "nmea_udp", "sbs_tcp", "signalk_tcp", "opensky", "ais_digitraffic", "replay"]
    name: str = Field("", max_length=200)
    port: int | None = Field(None, ge=1, le=65535)
    host: str | None = Field(None, max_length=253, pattern=r"^[A-Za-z0-9.:-]+$",
                             description="sbs_tcp: the ADS-B receiver (dump1090 / readsb / PiAware) to connect to")
    bbox: list[float] | None = Field(None, min_length=4, max_length=4, description="lat_min, lon_min, lat_max, lon_max")
    source_run_id: uuid.UUID | None = None
    speed: float = Field(1.0, gt=0, le=20)
    app: str = Field("", max_length=40, pattern=r"^[a-z0-9_-]*$", description="Connect-page app id (qgc, opencpn…)")
    test_points: list[uuid.UUID] = Field(default_factory=list, max_length=200,
                                         description="Test points this session executes (their redlines go live)")


def _live_out(r: Run, channels: int | None = None, program: str = "") -> dict:
    src = (r.meta or {}).get("source", {})
    rx = last_rx(r.id) if r.status == "live" else None  # when we last RECEIVED data (AIS stamps can be minutes old)
    age = time.time() - rx if rx else (time.time() - r.t_end_ns / 1e9 if r.t_end_ns else None)
    alerts = sum(1 for e in (r.meta or {}).get("events", []) if e.get("level") == "REDLINE")
    return {**_run_out(r), "source": src, "program": program, "channels": channels, "alerts": alerts,
            "age_s": age, "stale": r.status == "live" and (age is None or age > STALE_S.get(src.get("kind"), 10)),
            "t_start": r.t_start_ns / 1e9 if r.t_start_ns else None, "received_age_s": time.time() - rx if rx else None}


@router.post("/programs/{program_id}/live", status_code=201)
def start_live(program_id: uuid.UUID, body: LiveIn, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p, role = _program(db, c, program_id)
    _can_write(c, role)
    src: dict = {"kind": body.kind, **({"app": body.app} if body.app else {})}
    if body.kind in ("mavlink_udp", "nmea_udp"):
        lo, hi = MAV_PORTS if body.kind == "mavlink_udp" else NMEA_PORTS
        port = body.port or lo
        if not lo <= port <= hi:
            raise HTTPException(422, f"{'MAVLink' if lo == MAV_PORTS[0] else 'NMEA'} port must be {lo}–{hi} "
                                     "(live agent ports)")
        busy = [r.meta.get("source", {}).get("port") for r in db.scalars(select(Run).where(Run.status == "live"))
                if r.meta]
        if port in busy:
            raise HTTPException(409, f"UDP port {port} is already used by another live feed")
        src["port"] = port
    elif body.kind in ("sbs_tcp", "signalk_tcp"):  # we dial the receiver / boat server (it serves, we read)
        if not body.host:
            raise HTTPException(422, "host of the receiver / Signal K server is required")
        src.update(host=body.host, port=body.port or (30003 if body.kind == "sbs_tcp" else 8375))
    elif body.kind in ("opensky", "ais_digitraffic"):
        from .connections import INTERNET

        if not INTERNET:
            raise HTTPException(403, "internet connectors are disabled on this installation")
        if not body.bbox:
            raise HTTPException(422, "bbox [lat_min, lon_min, lat_max, lon_max] is required")
        a, b, c2, d = body.bbox
        if not (-90 <= a < c2 <= 90 and -180 <= b < d <= 180) or (c2 - a) * (d - b) > 25:
            raise HTTPException(422, "bbox must be valid and at most 25 square degrees")
        src["bbox"] = body.bbox
    elif body.kind == "replay":
        if not body.source_run_id:
            raise HTTPException(422, "source_run_id is required")
        s, _ = _run(db, c, body.source_run_id)
        if s.status != "ready":
            raise HTTPException(409, f"source run is {s.status}")
        src.update(source_run_id=str(s.id), source_run=s.name, speed=body.speed)
    src["started_at"] = datetime.now(UTC).isoformat()
    rid = uuid.uuid4()
    label = {"push": "HTTP push", "mavlink_udp": f"MAVLink UDP :{src.get('port')}", "opensky": "ADS-B (OpenSky)",
             "nmea_udp": f"NMEA 0183 UDP :{src.get('port')}",
             "sbs_tcp": f"ADS-B receiver {src.get('host')}:{src.get('port')}",
             "signalk_tcp": f"Signal K {src.get('host')}:{src.get('port')}",
             "ais_digitraffic": "AIS ships (Digitraffic)",
             "replay": f"Replay of {src.get('source_run', '')}"}[body.kind]
    run = Run(id=rid, org_id=c.org.id, program_id=p.id, name=body.name or f"Live · {label}", status="live",
              filename=f"live:{body.kind}", format="live", sha256=hashlib.sha256(rid.bytes).hexdigest(),
              size_bytes=0, object_key="", created_by=c.user.id, sample_count=0,
              meta={"source": src, "utc_offset_ns": 0, "events": []})  # live samples are UTC epoch ns
    db.add(run)
    db.flush()
    try:
        pipeline.link(db, p.id, rid, body.test_points, c.user.id)  # these test points' redlines judge the feed
    except LookupError as e:
        raise HTTPException(404, str(e)) from None
    c.audit(db, "live.start", "run", rid, program=str(p.id), test_points=[str(t) for t in body.test_points],
            **{k: v for k, v in src.items() if k != "started_at"})
    db.commit()
    return _live_out(run, 0, p.name)


@router.get("/live")
def list_live(c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    """Every live feed the caller can see across programs (+ sessions from the last 24 h): one operations picture."""
    progs = _readable_programs(db, c)
    since = datetime.now(UTC).timestamp() - 86400
    runs = db.scalars(select(Run).where(Run.program_id.in_(progs), Run.format == "live").order_by(Run.created_at.desc())
                      .limit(100)).all()
    runs = [r for r in runs if r.status == "live" or r.created_at.timestamp() > since]
    counts = dict(db.execute(select(Channel.run_id, func.count()).where(Channel.run_id.in_([r.id for r in runs]))
                             .group_by(Channel.run_id)).all())
    names = dict(db.execute(select(Program.id, Program.name).where(Program.id.in_(progs))).all())
    return {"agent_online": agent_online(), "mavlink_ports": list(MAV_PORTS), "nmea_ports": list(NMEA_PORTS),
            "feeds": [_live_out(r, counts.get(r.id, 0), names.get(r.program_id, "")) for r in runs]}


@router.post("/live/{run_id}/write")
async def write_live(run_id: uuid.UUID, request: Request, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    """Push samples into a live feed: InfluxDB line protocol (text/plain) or JSON."""
    raw = await request.body()
    if len(raw) > PUSH_MAX_BYTES:
        raise HTTPException(413, f"max {PUSH_MAX_BYTES // 1024 // 1024} MB per request")
    return await run_in_threadpool(_write, run_id, raw, request.headers.get("content-type", ""), c, db)


def _write(run_id, raw: bytes, ctype: str, c: Ctx, db: Session):
    r, role = _run(db, c, run_id)
    _can_write(c, role)
    if r.status != "live":
        raise HTTPException(409, f"feed is {r.status}, not live")
    now = time.time_ns()
    try:
        pts = (parse_json_points(json.loads(raw), now) if "json" in ctype
               else parse_line_protocol(raw.decode("utf-8"), now))
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPException(422, str(e)) from None
    batch = {}
    for k, (t, v) in pts.items():  # "accel_x [m/s²]" -> name + unit, as CSV upload does
        name, unit = parsers.split_unit(k)
        batch[name] = (np.asarray(t, np.int64), np.asarray(v, np.float64), unit)
    n = push(db, r, batch)
    return {"accepted": n, "channels": len(pts)}


@router.post("/live/{run_id}/stop")
def stop_live(run_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    r, role = _run(db, c, run_id)
    _can_write(c, role)
    if r.status != "live":
        raise HTTPException(409, f"feed is {r.status}, not live")
    c.audit(db, "live.stop", "run", r.id, samples=r.sample_count)
    finish(db, r)
    return _live_out(r)


@router.websocket("/live/{run_id}/ws")
async def watch_live(ws: WebSocket, run_id: uuid.UUID):
    """Browser sends its bearer token as the first message (never in the URL: URLs end up in access logs)."""
    await ws.accept()
    try:
        token = await asyncio.wait_for(ws.receive_text(), 10)
    except (TimeoutError, WebSocketDisconnect):
        return await ws.close(code=1008)

    def authorize() -> str:
        with SessionLocal() as db:
            c = resolve(f"Bearer {token.strip()}", ws.client.host if ws.client else "", db)
            return _run(db, c, run_id)[0].status

    try:
        status = await run_in_threadpool(authorize)
    except HTTPException:
        return await ws.close(code=1008)
    r = aredis.Redis(host=REDIS_HOST)
    ps = r.pubsub()
    await ps.subscribe(f"live:{run_id}")
    try:
        await ws.send_text(json.dumps({"status": status}))
        checked = time.monotonic()
        while True:  # poll so a silent feed still notices a closed browser
            if time.monotonic() - checked > REAUTH_S:  # expired token or removed member: stop streaming
                try:
                    await run_in_threadpool(authorize)
                except HTTPException:
                    return await ws.close(code=1008)
                checked = time.monotonic()
            msg = await ps.get_message(ignore_subscribe_messages=True, timeout=5)
            if msg:
                await ws.send_text(msg["data"].decode())
            else:
                await ws.send_text('{"ping":1}')
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        await ps.unsubscribe()
        await r.aclose()


@router.get("/connect/discovered")
def discovered(c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    """Applications sending at REDline right now (auto-detected), and which ports live feeds already record."""
    from .access import _deny_external_org, _readable_programs

    _deny_external_org(c)
    ports = [*range(MAV_PORTS[0], MAV_PORTS[1] + 1), *range(NMEA_PORTS[0], NMEA_PORTS[1] + 1)]
    try:
        raw = _redis().mget([f"{DISCOVER_KEY}{p}" for p in ports])
    except Exception:  # noqa: BLE001  redis down: nothing discovered, page still works
        raw = [None] * len(ports)
    pids = _readable_programs(db, c)
    feeds = []
    for r in db.scalars(select(Run).where(Run.status == "live", Run.org_id == c.org.id)):
        src = (r.meta or {}).get("source", {})
        age = _age(r)
        feeds.append({"run_id": r.id, "name": r.name, "kind": src.get("kind"), "port": src.get("port"),
                      "app": src.get("app"), "visible": r.program_id in pids, "received_age_s": age,
                      "connected": age is not None and age <= STALE_S.get(src.get("kind"), 10)})
    owned = {f["port"]: f for f in feeds if f["port"]}
    return {"agent_online": agent_online(), "mavlink_ports": list(MAV_PORTS), "nmea_ports": list(NMEA_PORTS),
            # a port a feed owns is the feed's: discovery's last word on it is stale
            "sources": [d for d in map(json.loads, filter(None, raw)) if d["port"] not in owned], "feeds": feeds,
            "recording": owned}


def _age(r: Run) -> float | None:
    t = last_rx(r.id)
    return round(time.time() - t, 1) if t else None
