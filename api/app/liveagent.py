"""Live agent: runs the feeds REDline listens for or pulls (MAVLink UDP, OpenSky ADS-B, replay).

Run: python -c "from app.liveagent import main; main()"   (one per site; HTTP-push feeds go via the API)
Every live run in Postgres with one of these source kinds gets a thread; stopping the run (API) stops the thread.
Each thread buffers samples and hands them to live.push every FLUSH_S → ClickHouse, redlines, WebSocket fan-out.
"""

import json
import logging
import os
import re
import threading
import time
import urllib.request
import uuid

import numpy as np
from sqlalchemy import select

from . import live, storage
from .db import SessionLocal
from .models import Channel, Run

log = logging.getLogger("redline.liveagent")
FLUSH_S = 0.5  # storage path: ClickHouse wants few large inserts
PREVIEW_S = 0.02  # screen path: new samples reach watchers within 20 ms (a browser repaints every 16 ms)
OPENSKY_POLL_S = 15  # anonymous OpenSky: 10 s state resolution, daily credit budget
OPENSKY = "https://opensky-network.org/api/states/all"
# Topics PX4 Flight Review plots; a replay streams these first (a 2,600-channel log can't all be live at 1x).
REPLAY_TOPICS = ("vehicle_attitude", "vehicle_attitude_setpoint", "vehicle_angular_velocity", "vehicle_rates_setpoint",
                 "vehicle_local_position", "vehicle_local_position_setpoint", "vehicle_global_position",
                 "vehicle_air_data", "vehicle_gps_position", "sensor_gps", "battery_status", "sensor_combined",
                 "vehicle_status", "actuator_outputs", "manual_control_setpoint", "cpuload", "vehicle_imu_status",
                 "ATTITUDE", "VFR_HUD", "GLOBAL_POSITION_INT", "SYS_STATUS", "HEARTBEAT")
REPLAY_MAX_CHANNELS = 300


class Feed(threading.Thread):
    def __init__(self, run_id: uuid.UUID, source: dict):
        super().__init__(daemon=True, name=f"feed-{run_id}")
        self.run_id, self.source = run_id, source
        self.stop = threading.Event()
        self.buf: dict[str, tuple[list[int], list[float], str]] = {}
        self.events: list[dict] = []
        self.last_flush = self.last_preview = time.monotonic()
        self.ids: dict[str, uuid.UUID] = {}  # channel name -> id, once stored (the screen keys plots by id)
        self.shown: dict[str, int] = {}  # buffered samples per channel already streamed
        self.sender: str | None = source.get("allow_from")  # UDP: the one host this feed records
        self.refused: set[str] = set()

    def from_sender(self, host: str) -> bool:
        """UDP has no authentication: a feed records only its first sender (or `allow_from`), so another host on
        the range network cannot inject samples into the test record. Each refused host is noted once on the run."""
        if self.sender is None:
            self.sender = host
            self.events.append({"t_ns": time.time_ns(), "level": "INFO", "text": f"recording packets from {host}"})
        if host == self.sender:
            return True
        if host not in self.refused and len(self.refused) < 20:
            self.refused.add(host)
            self.events.append({"t_ns": time.time_ns(), "level": "WARNING",
                                "text": f"ignored packets from {host}: this feed records {self.sender} only"})
        return False

    def add(self, name: str, unit: str, t_ns: int, v):
        if isinstance(v, bool) or not isinstance(v, int | float):
            return
        ts, vs, _ = self.buf.setdefault(name[:255], ([], [], unit))
        ts.append(t_ns)
        vs.append(float(v))

    def preview(self):
        """Stream what arrived since the last preview to watchers, without storing it yet (flush stores it)."""
        self.last_preview = time.monotonic()
        ch = {}
        for k, (t, v, u) in self.buf.items():
            i, cid = self.shown.get(k, 0), self.ids.get(k)
            if cid is None or len(t) <= i:
                continue  # a new channel shows from its first store (<= FLUSH_S), then every PREVIEW_S
            tt, vv = np.asarray(t[i:], np.int64), np.asarray(v[i:], np.float64)
            ok = np.isfinite(vv)
            if ok.any():
                ch[str(cid)] = {"n": k, "u": u, **live._decimate(tt[ok], vv[ok])}
            self.shown[k] = len(t)
        if ch:
            live.publish(self.run_id, {"ch": ch})

    def flush(self, arrays: live.Batch | None = None):
        if arrays is None:
            self.preview()  # the tail goes out now; push then skips the channels streamed in full
        shown = set() if arrays else {k for k in self.buf if k in self.ids}
        self.last_flush = time.monotonic()
        batch = arrays or {k: (np.asarray(t, np.int64), np.asarray(v, np.float64), u)
                           for k, (t, v, u) in self.buf.items()}
        events, self.buf, self.events, self.shown = self.events, {}, [], {}
        if not batch and not events:
            return
        with SessionLocal() as db:
            run = db.get(Run, self.run_id)
            if run is None or run.status != "live":
                self.stop.set()
                return
            live.push(db, run, batch, events, shown)
            if any(k not in self.ids for k in batch):
                self.ids.update(db.execute(select(Channel.name, Channel.id).where(Channel.run_id == self.run_id)).all())

    def maybe_flush(self):
        now = time.monotonic()
        if now - self.last_flush >= FLUSH_S:
            self.flush()
        elif now - self.last_preview >= PREVIEW_S and self.ids:
            self.preview()

    def run(self):
        try:
            SOURCES[self.source["kind"]](self)
            self.flush()
        except Exception as e:  # a broken feed is reported on its run, never crashes the agent
            log.exception("feed %s failed", self.run_id)
            self.events.append({"t_ns": time.time_ns(), "level": "ERROR", "text": f"feed error: {e}"[:300]})
            try:
                self.flush()
            except Exception:
                log.exception("could not record feed error")
            raise


def _datagram(sock, feed: Feed) -> bytes:
    """One UDP datagram from the feed's sender, or b"" (nothing waiting, or another host: dropped unparsed)."""
    try:
        data, addr = sock.recvfrom(65535)
    except (BlockingIOError, InterruptedError, ConnectionRefusedError):
        return b""
    return data if feed.from_sender(addr[0]) else b""


def mavlink_udp(feed: Feed):
    """Anything that speaks MAVLink: autopilot telemetry radio bridge, QGC/MAVProxy forwarding, PX4/ArduPilot SITL."""
    from pymavlink import mavutil

    m = mavutil.mavlink_connection(f"udpin:0.0.0.0:{feed.source['port']}", source_system=255)
    m.recv = lambda n=None: _datagram(m.port, feed)  # pymavlink keeps no sender per datagram: filter before parsing
    try:
        while not feed.stop.is_set():
            msg = m.recv_match(blocking=True, timeout=PREVIEW_S)  # wake to stream a held tail
            if msg is not None and msg.get_type() != "BAD_DATA":
                t = time.time_ns()
                prefix = "" if msg.get_srcSystem() == 1 else f"sys{msg.get_srcSystem()}."  # same names as .tlog
                units = getattr(msg, "fieldunits_by_name", {})
                for f in msg.get_fieldnames():
                    feed.add(f"{prefix}{msg.get_type()}.{f}", units.get(f) or "", t, getattr(msg, f))
            feed.maybe_flush()
    finally:
        m.close()


def _save_meta(run_id: uuid.UUID, key: str, items: dict):
    """Identity data on the run (AIS ship names under "vessels", ADS-B callsigns under "aircraft"), so maps and
    exports show names, not just MMSIs / ICAO addresses."""
    if not items:
        return
    with SessionLocal() as db:
        run = db.get(Run, run_id)
        if run is not None:
            meta = dict(run.meta or {})
            known = dict(meta.get(key, {}))
            known.update({str(k): {**known.get(str(k), {}), **v} for k, v in items.items()})
            meta[key] = known
            run.meta = meta
            db.commit()


def nmea_udp(feed: Feed):
    """A vessel's NMEA 0183 network: multiplexer, OpenCPN / Signal K forward, AIS receiver (rtl-ais, dAISy…)."""
    import socket

    from .nmea import Parser

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", feed.source["port"]))
    sock.settimeout(PREVIEW_S)
    p, sent = Parser(), 0
    try:
        while not feed.stop.is_set():
            try:
                data, addr = sock.recvfrom(65535)
                if not feed.from_sender(addr[0]):
                    data = b""
            except TimeoutError:
                data = b""
            for line in data.decode("ascii", "replace").splitlines():
                for name, unit, t, v in p.feed(line, now_ns=time.time_ns()):  # arrival time unless a tag block
                    feed.add(name, unit, t, v)
            if len(p.vessels) != sent:
                _save_meta(feed.run_id, "vessels", p.vessels)
                sent = len(p.vessels)
            feed.maybe_flush()
    finally:
        sock.close()


DIGITRAFFIC = "https://meri.digitraffic.fi/api/ais/v1"
DIGITRAFFIC_POLL_S = 30


def digitraffic_samples(doc: dict, bbox: list[float], seen: dict[int, int]) -> list[tuple[str, str, int, float]]:
    """Digitraffic /locations (GeoJSON) → ais.<mmsi>.* samples inside bbox, each at the vessel's own report time."""
    a, b, c, d = bbox
    out = []
    for f in doc.get("features") or []:
        lon, lat = f["geometry"]["coordinates"]
        pr = f["properties"]
        if not (a <= lat <= c and b <= lon <= d):
            continue
        mmsi, t = pr["mmsi"], int(pr["timestampExternal"]) * 1_000_000
        if seen.get(mmsi, 0) >= t:
            continue
        seen[mmsi] = t
        vals = {"lat": (lat, "deg"), "lon": (lon, "deg"), "sog_kn": (pr.get("sog"), "kn"),
                "cog_deg": (pr.get("cog"), "deg"), "nav_status": (pr.get("navStat"), ""),
                "heading_deg": (None if pr.get("heading") in (None, 511) else pr["heading"], "deg")}
        out += [(f"ais.{mmsi}.{k}", u, t, float(v)) for k, (v, u) in vals.items() if v is not None]
    return out


def ais_digitraffic(feed: Feed):
    """Live AIS ship traffic (Finnish/Baltic waters) from Fintraffic Digitraffic, open data CC BY 4.0."""
    import gzip

    from .connections import _opener

    hdr = {"User-Agent": "REDline-connector", "Digitraffic-User": "REDline", "Accept-Encoding": "gzip"}

    def get(path: str):
        with _opener.open(urllib.request.Request(f"{DIGITRAFFIC}/{path}", headers=hdr), timeout=30) as r:
            body = r.read()
            return json.loads(gzip.decompress(body) if r.headers.get("Content-Encoding") == "gzip" else body)

    seen: dict[int, int] = {}
    names_at = 0.0
    while not feed.stop.is_set():
        try:
            for name, unit, t, v in digitraffic_samples(get("locations"), feed.source["bbox"], seen):
                feed.add(name, unit, t, v)
            if time.monotonic() - names_at > 600 and seen:  # ship names / types, refreshed every 10 min
                names_at = time.monotonic()
                vessels = {v["mmsi"]: {"name": (v.get("name") or "").strip() or None, "callsign": v.get("callSign"),
                                       "ship_type": v.get("shipType"), "destination": v.get("destination")}
                           for v in get("vessels") if v.get("mmsi") in seen}
                _save_meta(feed.run_id, "vessels", vessels)
            feed.flush()
        except Exception as e:
            log.warning("digitraffic poll failed: %s", e)
            msg = f"Digitraffic poll failed: {e}"[:300]
            feed.events.append({"t_ns": time.time_ns(), "level": "WARNING", "text": msg})
        feed.stop.wait(DIGITRAFFIC_POLL_S)


def opensky(feed: Feed):
    """Live ADS-B over the range: every aircraft in the box becomes adsb.<callsign>.<field>."""
    from .connections import UA, _opener

    a, b, c, d = feed.source["bbox"]
    url = f"{OPENSKY}?lamin={a}&lomin={b}&lamax={c}&lomax={d}"
    seen: dict[str, int] = {}
    while not feed.stop.is_set():
        try:
            with _opener.open(urllib.request.Request(url, headers=UA), timeout=30) as r:
                doc = json.load(r)
            for name, unit, t, v in opensky_samples(doc, seen):
                feed.add(name, unit, t, v)
            feed.flush()
        except Exception as e:
            log.warning("opensky poll failed: %s", e)
            feed.events.append({"t_ns": time.time_ns(), "level": "WARNING", "text": f"OpenSky poll failed: {e}"[:300]})
        feed.stop.wait(OPENSKY_POLL_S)


# SBS/BaseStation MSG field -> (channel, unit, scale): altitude ft, ground speed kt, vertical rate ft/min -> SI
_SBS_FIELDS = ((11, "baro_alt", "m", 0.3048), (12, "speed", "m/s", 0.514444), (13, "track", "deg", 1.0),
               (14, "lat", "deg", 1.0), (15, "lon", "deg", 1.0), (16, "vrate", "m/s", 0.3048 / 60),
               (21, "on_ground", "", 1.0))


def sbs_samples(line: str, t_ns: int) -> list[tuple[str, str, int, float]]:
    """One SBS line ("MSG,3,1,1,406B90,...") -> adsb.<ICAO hex>.<field> samples, stamped on arrival.
    Keyed by ICAO address; callsigns (MSG,1) go to run meta via sbs_tcp."""
    f = line.strip().split(",")
    if len(f) < 22 or f[0] != "MSG" or not f[4]:
        return []
    out = []
    for i, name, unit, k in _SBS_FIELDS:
        if f[i]:
            try:
                out.append((f"adsb.{f[4].upper()}.{name}", unit, t_ns, float(f[i]) * k))
            except ValueError:
                pass
    return out if any(n.endswith((".lat", ".baro_alt", ".speed", ".track", ".vrate")) for n, *_ in out) else []


def sbs_tcp(feed: Feed):
    """An ADS-B receiver on the range network: dump1090 / readsb / PiAware / Virtual Radar Server SBS output port."""
    known: dict[str, str] = {}  # ICAO -> callsign already saved (a callsign change is saved again)

    def handle(ln: str, t: int):
        f = ln.strip().split(",")
        if len(f) > 10 and f[:2] == ["MSG", "1"] and f[4] and f[10].strip():
            icao, cs = f[4].upper(), f[10].strip()
            if known.get(icao) != cs:
                known[icao] = cs
                _save_meta(feed.run_id, "aircraft", {icao: {"callsign": cs}})
        return sbs_samples(ln, t)

    _tcp_lines(feed, "ADS-B receiver", b"", lambda: handle)


# Signal K paths are SI (spec): unit by the first keyword the path contains
_SK_UNITS = (("latitude", "deg"), ("longitude", "deg"), ("rateOfTurn", "rad/s"), ("speed", "m/s"), ("Speed", "m/s"),
             ("velocity", "m/s"), ("course", "rad"), ("Course", "rad"), ("heading", "rad"), ("Heading", "rad"),
             ("Variation", "rad"), ("angle", "rad"), ("Angle", "rad"), ("attitude", "rad"), ("emperature", "K"),
             ("ressure", "Pa"), ("oltage", "V"), ("current", "A"), ("depth", "m"), ("Altitude", "m"),
             ("altitude", "m"), ("Separation", "m"), ("distance", "m"), ("log", "m"))
_SK_SKIP = ("providers.", "notifications.", "navigation.datetime", "navigation.gnss.differential")
_MMSI = re.compile(r"mmsi:(\d+)$")
_AIS_POS = {"navigation.position.latitude": "lat", "navigation.position.longitude": "lon"}


def signalk_samples(line: str, state: dict, t_ns: int) -> list[tuple[str, str, int, float]]:
    """One Signal K delta (JSON line) -> samples. Own vessel: channel = Signal K path (navigation.speedOverGround,
    navigation.position.latitude); other vessels (AIS targets): ais.<mmsi>.lat/lon + ais.<mmsi>.<path>.
    `state` remembers the server's own-vessel context from its hello line."""
    try:
        d = json.loads(line)
    except ValueError:
        return []
    if not isinstance(d, dict):
        return []
    if "self" in d and "updates" not in d:  # hello
        state["self"] = d["self"]
        return []
    ctx = d.get("context") or state.get("self", "")
    own = ctx in (state.get("self"), "vessels.self")
    m = _MMSI.search(ctx)
    if not own and not m:
        return []
    out = []
    for u in d.get("updates") or []:
        for pv in u.get("values") or []:
            path, val = pv.get("path") or "", pv.get("value")
            if not path or path.startswith(_SK_SKIP):
                continue
            items = val.items() if isinstance(val, dict) else [("", val)]
            for k, v in items:
                if isinstance(v, bool) or not isinstance(v, int | float):
                    continue
                name = f"{path}.{k}" if k else path
                unit = next((un for kw, un in _SK_UNITS if kw in name), "")
                if not own:
                    name = _AIS_POS.get(name, name)
                    name = f"ais.{m.group(1)}.{name}"
                out.append((name, unit, t_ns, float(v)))
    return out


def signalk_tcp(feed: Feed):
    """A vessel's Signal K server (OpenPlotter, Victron Cerbo, signalk-server): TCP delta stream, every vessel."""
    def handler():
        state: dict = {}  # per connection: the server's self context
        return lambda ln, t: signalk_samples(ln, state, t)

    _tcp_lines(feed, "Signal K server", b'{"context":"*","subscribe":[{"path":"*","policy":"instant"}]}\r\n', handler)


def _tcp_lines(feed: Feed, what: str, hello: bytes, make_handler):
    """Dial a line-oriented TCP source, reconnect when it drops; each line -> handler(line, arrival_ns) samples."""
    import socket

    host, port = feed.source["host"], feed.source["port"]
    last_err = None
    while not feed.stop.is_set():
        try:
            with socket.create_connection((host, port), timeout=5) as s:
                s.settimeout(0.2)
                if hello:
                    s.sendall(hello)
                handle = make_handler()
                last_err = None
                feed.events.append({"t_ns": time.time_ns(), "level": "INFO", "text": f"connected to {host}:{port}"})
                buf = b""
                while not feed.stop.is_set():
                    try:
                        chunk = s.recv(65536)
                        if not chunk:
                            break  # receiver closed: reconnect
                        buf += chunk
                    except TimeoutError:
                        pass
                    *lines, buf = buf.split(b"\n")
                    buf = buf[-1_000_000:]  # a sender that never ends a line cannot grow memory
                    t = time.time_ns()
                    for ln in lines:
                        for name, unit, ts, v in handle(ln.decode("utf-8", "replace"), t):
                            feed.add(name, unit, ts, v)
                    feed.maybe_flush()
        except OSError as e:
            if str(e) != last_err:  # a source that stays down is noted once, not every retry
                last_err = str(e)
                feed.events.append({"t_ns": time.time_ns(), "level": "WARNING",
                                    "text": f"{what} {host}:{port}: {e}"[:300]})
                feed.flush()
        feed.stop.wait(5)


def _topic(name: str) -> str:
    return name.split(".")[0].rstrip("_0123456789")


_ADSB_FIELDS = (("lon", 5, "deg"), ("lat", 6, "deg"), ("baro_alt", 7, "m"), ("on_ground", 8, ""),
                ("speed", 9, "m/s"), ("track", 10, "deg"), ("vrate", 11, "m/s"), ("geo_alt", 13, "m"))


def opensky_samples(doc: dict, seen: dict[str, int]) -> list[tuple[str, str, int, float]]:
    """OpenSky /states/all → adsb.<callsign>.<field> samples, stamped with each aircraft's own last contact.
    `seen` (callsign → last t) drops reports unchanged since the previous poll."""
    out = []
    for s in doc.get("states") or []:
        who = (s[1] or "").strip() or s[0]
        t = int((s[4] or doc["time"]) * 1e9)
        if seen.get(who, 0) >= t:
            continue
        seen[who] = t
        out += [(f"adsb.{who}.{name}", unit, t, float(s[i])) for name, i, unit in _ADSB_FIELDS if s[i] is not None]
    return out


def replay_channels(chans: list[Channel]) -> list[Channel]:
    chans = [c for c in chans if c.sample_count]
    return sorted(chans, key=lambda c: (_topic(c.name) not in REPLAY_TOPICS, c.v_min == c.v_max, c.name))[
        :REPLAY_MAX_CHANNELS]


def replay(feed: Feed):
    """Re-stream a stored run at `speed`× real time, on today's clock. Logged vehicle events replay in time too."""
    src_id, speed = uuid.UUID(feed.source["source_run_id"]), float(feed.source.get("speed", 1.0))
    with SessionLocal() as db:
        src = db.get(Run, src_id)
        chans = replay_channels(list(db.scalars(select(Channel).where(Channel.run_id == src_id))))
        meta_events = sorted((src.meta or {}).get("events", []), key=lambda e: e["t_ns"])
    data = [(c.name, c.unit, *storage.fetch_channel(src_id, c.id)) for c in chans]
    data = [d for d in data if len(d[2])]
    if not data:
        raise ValueError("source run has no samples to replay")
    # Start where the flight data starts: PX4 logs boot-only topics for minutes before attitude/IMU appear.
    key = [d for d in data if _topic(d[0]) in REPLAY_TOPICS] or data
    s0, s_end = min(int(d[2][0]) for d in key), max(int(d[2][-1]) for d in data)
    wall0, ev = time.time_ns(), 0
    pos = [int(np.searchsorted(d[2], s0)) for d in data]  # skip the lead-in
    while ev < len(meta_events) and meta_events[ev]["t_ns"] < s0:
        ev += 1
    while not feed.stop.is_set():
        cursor = s0 + int((time.time_ns() - wall0) * speed)  # source-time reached so far
        batch: live.Batch = {}
        for i, (name, unit, t, v) in enumerate(data):
            end = int(np.searchsorted(t, cursor, side="right"))
            if end > pos[i]:
                batch[name] = (wall0 + ((t[pos[i]:end] - s0) / speed).astype(np.int64), v[pos[i]:end], unit)
                pos[i] = end
        while ev < len(meta_events) and meta_events[ev]["t_ns"] <= cursor:
            e = meta_events[ev]
            feed.events.append({**e, "t_ns": wall0 + int((e["t_ns"] - s0) / speed)})
            ev += 1
        feed.flush(batch)
        if cursor >= s_end:
            with SessionLocal() as db:
                run = db.get(Run, feed.run_id)
                if run is not None and run.status == "live":
                    live.finish(db, run, "replay complete")
            return
        feed.stop.wait(FLUSH_S)


SOURCES = {"mavlink_udp": mavlink_udp, "nmea_udp": nmea_udp, "opensky": opensky, "ais_digitraffic": ais_digitraffic,
           "sbs_tcp": sbs_tcp, "signalk_tcp": signalk_tcp,
           "replay": replay}


IDLE_STOP_S = int(os.environ.get("LIVE_IDLE_STOP_S", "1800"))  # quiet feeds close (saved as runs) after 30 min
AGENT_START = time.time()  # after a restart every feed gets a full grace period before "quiet" counts


def close_idle(now: float | None = None) -> list[uuid.UUID]:
    """Feeds that stopped sending become ordinary runs: no zombie "LIVE" sessions on the dashboard."""
    now = now or time.time()
    closed = []
    with SessionLocal() as db:
        for r in db.scalars(select(Run).where(Run.status == "live")):
            if (r.meta or {}).get("source", {}).get("kind") == "replay":
                continue  # replays finish themselves
            last = live.last_rx(r.id) or max(r.created_at.timestamp(), AGENT_START)
            if now - last > IDLE_STOP_S:
                live.finish(db, r, f"no data for {IDLE_STOP_S // 60} min")
                closed.append(r.id)
    return closed


WATCH_EVERY_S, WATCH_REPEAT_S = 10, 60
_watched: dict[tuple[uuid.UUID, str], float] = {}


def watch_live(run_ids: list[uuid.UUID]):
    """AI watch: what changed in the last 15 s vs the minute before, on every live feed → WATCH events."""
    from . import watch

    now = time.monotonic()
    for rid in run_ids:
        with SessionLocal() as db:
            run = db.get(Run, rid)
            if run is None or run.status != "live" or run.t_end_ns is None:
                continue
            fresh = [f for f in watch.scan(db, run)["findings"]
                     if now - _watched.get((rid, f["channel"]), -1e9) >= WATCH_REPEAT_S]
            for f in fresh:
                _watched[(rid, f["channel"])] = now
            if fresh:
                live.push(db, run, {}, [{"t_ns": run.t_end_ns, "level": "WATCH", "text": f["text"]} for f in fresh])


_prep: dict[uuid.UUID, tuple[float, dict | None]] = {}
_alerted: dict[uuid.UUID, int] = {}
LEARN_WINDOW_S, LEARN_REFIT_S = 60, 600


def learned_live(run_ids: list[uuid.UUID]):
    """Learned normal, live: every new second of a live run scored against its asset's history (fitted once per
    run). Seconds where more channels jump far than in any healthy second -> LEARNED event + live.learned."""
    from . import health, learned
    from .connections import emit, enqueue_deliveries

    now = time.monotonic()
    for rid in run_ids:
        with SessionLocal() as db:
            run = db.get(Run, rid)
            if run is None or run.status != "live" or run.t_end_ns is None or run.t_start_ns is None:
                continue
            if rid not in _prep or now - _prep[rid][0] > LEARN_REFIT_S:
                hist, _ = health._history(db, run)
                _prep[rid] = (now, learned.prepare(hist) if len(hist) >= learned.MIN_HISTORY else None)
            prep = _prep[rid][1]
            if prep is None:
                continue
            done_s = (run.t_end_ns - run.t_start_ns) // 1_000_000_000  # last complete second
            a_s = max(0, done_s - LEARN_WINDOW_S)
            t0 = run.t_start_ns + a_s * 1_000_000_000
            names = {str(c.id): c.name for c in db.scalars(select(Channel).where(Channel.run_id == rid))}
            data = storage.fetch_window(rid, t0, run.t_start_ns + done_s * 1_000_000_000)
            series = {names[k]: tv for k, tv in data.items() if k in names}
            if not series:
                continue
            secs = [s for s in learned.live_seconds(prep, learned.features(series, t0))
                    if a_s + s["t"] > _alerted.get(rid, -1)]
            if not secs:
                continue
            _alerted[rid] = a_s + max(s["t"] for s in secs)
            events, hooks = [], []
            for s in secs[:3]:
                at = a_s + s["t"]
                text = (f"learned normal: {len(s['channels'])} channels jumped together at t={at} s, beyond any second "
                        f"of {prep['history']} earlier runs: " + ", ".join(f"{c} {z:.0f}x" for c, z in s["top"]))
                events.append({"t_ns": run.t_start_ns + at * 1_000_000_000, "level": "LEARNED", "text": text})
                hooks += emit(db, run.program_id, "live.learned", {"run_id": str(rid), "run": run.name, "t": at,
                                                                   "text": text, "channels": s["channels"][:20]})
            live.push(db, run, {}, events)
            if hooks:
                enqueue_deliveries(hooks)


def main():
    logging.basicConfig(level=logging.INFO, format='{"level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}')
    feeds: dict[uuid.UUID, Feed] = {}
    retry_at: dict[uuid.UUID, float] = {}
    last_watch = time.monotonic()
    log.info("live agent up; MAVLink UDP ports %s-%s", *live.MAV_PORTS)
    from .discover import TTL_S, Discovery

    ports = [*range(live.MAV_PORTS[0], live.MAV_PORTS[1] + 1), *range(live.NMEA_PORTS[0], live.NMEA_PORTS[1] + 1)]
    discovery = Discovery(ports, lambda p, doc: live._redis().set(f"{live.DISCOVER_KEY}{p}", doc, ex=TTL_S))
    discovery.start()
    while True:
        try:
            live._redis().set(live.HEARTBEAT_KEY, int(time.time()), ex=10)
        except Exception as e:
            log.warning("heartbeat failed: %s", e)
        with SessionLocal() as db:
            runs = db.scalars(select(Run).where(Run.status == "live"))
            wanted = {r.id: (r.meta or {}).get("source", {}) for r in runs}
        for rid, f in list(feeds.items()):
            if rid not in wanted or not f.is_alive():
                f.stop.set()
                del feeds[rid]
                if rid in wanted:  # crashed: back off before restarting (port in use, network down…)
                    retry_at[rid] = time.monotonic() + 30
        # discovery steps off every port a feed owns before that feed binds it
        discovery.set_owned({s["port"] for s in wanted.values() if s.get("kind") in ("mavlink_udp", "nmea_udp")})
        for rid, src in wanted.items():
            if rid not in feeds and src.get("kind") in SOURCES and time.monotonic() >= retry_at.get(rid, 0):
                log.info("starting %s feed %s", src["kind"], rid)
                feeds[rid] = Feed(rid, src)
                feeds[rid].start()
        if time.monotonic() - last_watch >= WATCH_EVERY_S:
            last_watch = time.monotonic()
            try:
                watch_live(list(wanted))
                learned_live(list(wanted))
                for rid in close_idle():
                    log.info("closed idle feed %s", rid)
            except Exception:
                log.exception("watch / idle check failed")
        time.sleep(2)


if __name__ == "__main__":
    main()
