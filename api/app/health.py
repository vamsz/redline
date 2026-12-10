"""Run health: what an experienced test engineer looks for in a new recording, done automatically on every ingest.

Nothing here is a list of known faults. Two layers, for any data source:
  learned    - this asset's normal learned from its own earlier runs (learned.py): channels that leave how they
               normally move together, found without naming a single channel
  signal     - generic signal-quality checks that need no history: dropout (channels that stop together), stuck
               (a moving signal frozen), clipping (pinned at an extreme), spikes, disagree (redundant instances X vs
               X[i] parting ways), incident (several channels misbehaving within 2 s), events the vehicle logged
Every finding names its channels, time and the numbers behind it. The language model explains them; it does not
invent them.
"""

import hashlib
import re
import time
import uuid
from collections import defaultdict
from datetime import UTC, datetime

import numpy as np
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from . import learned, storage
from .access import _can_write, _run
from .auth import Ctx, ctx
from .db import get_db
from .models import Channel, Finding, Run

router = APIRouter()

MIN_N = 50  # fewer samples than this: no statistics worth stating
SCAN_BUDGET = 60_000_000  # ponytail: samples fetched per scan; past it, the largest channels are skipped (noted)
FETCH_ROWS = 2_000_000  # rows per ClickHouse read during a scan (one query for all 60M peaked at ~3 GB: OOM)
HISTORY_RUNS = 10
_SKIP = re.compile(r"(timestamp|time_?usec|time_?boot|time_?ms|timeus|timems|uptime|_count\b|counter|\.seq$|"
                   r"lineno|\.time$|\bstak|\.sec$|\.nsec$|\.week$|\.gms$|\.gwk$|"
                   r"param|request|mission_|command_|fmt|\bmult\.|\bunit\.|"  # on-demand / bookkeeping messages
                   r"\bxky\d)", re.I)  # ArduPilot GSF yaw hypotheses: meant to differ from each other
_INSTANCE = re.compile(r"^(.*?)\[(\d+)\](\..+)?$")  # IMU[1].AccX -> ("IMU", "1", ".AccX")


def median_filter(*a, **k):
    from scipy.ndimage import median_filter as f  # lazy: scipy is 34 MB in every API process; scans run in the worker

    return f(*a, **k)


_ANGLE = re.compile(r"(yaw|heading|hdg|crs|cog|course|bearing|direction|azimuth|\.lon|\.lng|longitude|track)", re.I)
_WRAP = {"deg": 360.0, "°": 360.0, "degrees": 360.0, "cdeg": 36000.0, "rad": 2 * np.pi}


def _period(name: str, unit: str, v: np.ndarray) -> float | None:
    """Full turn of an angle channel (heading 359 -> 0 is a step of 1, not 359), else None."""
    if not _ANGLE.search(name):
        return None
    if unit in _WRAP:
        return _WRAP[unit]
    span = float(v.max() - v.min()) if len(v) else 0.0
    return 360.0 if 300 < span <= 360.5 else 2 * np.pi if 5.5 < span <= 6.3 else None


def _f(x) -> float:
    return float(round(float(x), 6))


def _moving(v: np.ndarray) -> bool:
    """A continuous measurement (not a mode, flag, counter or setpoint): many distinct values, rarely repeats."""
    if len(v) < MIN_N:
        return False
    uniq = len(np.unique(v[:: max(1, len(v) // 20000)]))
    return uniq > 50 and np.mean(np.diff(v) == 0) < 0.5


def quality(name: str, unit: str, t: np.ndarray, v: np.ndarray, t0: int) -> tuple[list[dict], list[tuple]]:
    """Per-channel checks. Returns (findings, gaps) - gaps are grouped across channels by the caller."""
    out: list[dict] = []
    gaps: list[tuple] = []
    if len(v) < MIN_N:
        return out, gaps
    u = f" {unit}" if unit else ""
    dt = np.diff(t)
    med_dt = float(np.median(dt)) if len(dt) else 0.0
    periodic = 0 < med_dt <= 1e9 and np.mean(np.abs(dt - med_dt) <= 0.5 * med_dt) >= 0.8  # not on-demand messages
    if periodic:  # a hole of 20 periods (and >= 0.5 s) in a regular stream is a dropout
        for i in np.flatnonzero(dt > max(20 * med_dt, 5e8))[:5]:
            gaps.append((name, int(t[i]), int(t[i + 1])))
    if not _moving(v):
        return out, gaps
    angle = _period(name, unit, v) is not None
    # stuck: longest stretch of identical consecutive values. 0 is a rest state (parked, disarmed), not a fault.
    same = np.diff(v) == 0
    if same.any():
        edges = np.flatnonzero(np.diff(np.r_[0, same.astype(np.int8), 0]))
        starts, ends = edges[::2], edges[1::2]
        k = int(np.argmax(ends - starts))
        a, b = starts[k], ends[k]
        dur = (t[b] - t[a]) / 1e9
        if v[a] != 0 and b - a >= MIN_N and dur >= max(3.0, 30 * med_dt / 1e9):
            gaps.append(("stuck", name, int(t[a]), int(t[b]), float(v[a]), u, b - a))
    # clipping: the same non-zero extreme reached in >= 3 separate episodes (angles wrap, they don't clip)
    for side, ext in (("max", v.max()), ("min", v.min())):
        if angle or ext == 0:
            continue
        at = v == ext
        n_at = int(at.sum())
        episodes = int(np.sum(np.diff(np.r_[0, at.astype(np.int8)]) == 1))
        if episodes >= 3 and n_at >= 10 and n_at / len(v) >= 0.002:
            out.append({"kind": "clipping", "severity": "warning", "channel": name, "score": float(episodes),
                        "t": (t[np.argmax(at)] - t0) / 1e9,
                        "text": f"{name} pinned at its {side} {ext:.6g}{u} in {episodes} separate episodes "
                                f"({n_at} samples): the sensor's range limit or an actuator at its travel stop"})
    # spikes: single samples far outside their neighbours
    if len(v) >= 200 and not angle:
        resid = v - median_filter(v, size=5, mode="nearest")
        sigma = 1.4826 * float(np.median(np.abs(resid - np.median(resid))))
        if sigma > 0:
            big = np.abs(resid) > 15 * sigma
            n_big = int(big.sum())
            if 0 < n_big <= max(3, len(v) // 1000):
                i = int(np.argmax(np.abs(resid)))
                out.append({"kind": "spikes", "severity": "info", "channel": name, "t": (t[i] - t0) / 1e9,
                            "score": float(abs(resid[i]) / sigma),
                            "text": f"{name}: {n_big} single-sample spike{'s' * (n_big > 1)}, worst {v[i]:.6g}{u} "
                                    f"at t={(t[i] - t0) / 1e9:.2f} s ({abs(resid[i]) / sigma:.0f}x the local noise)"})
    return out, gaps


def group_gaps(gaps: list[tuple], t0: int) -> list[dict]:
    """Channels that stop (or freeze) together are one event (logger overrun, link loss, a sensor not fused),
    not N findings. Gaps: (name, a, b); freezes: ("stuck", name, a, b, value, unit, samples)."""
    out = []
    frozen: dict[tuple, list[tuple]] = defaultdict(list)
    for g in (g for g in gaps if g[0] == "stuck"):
        frozen[(g[2] // 1_000_000_000, g[3] // 1_000_000_000)].append(g)  # same 1 s start + end
    for group in frozen.values():
        _, name, a, b, val, u, n = group[0]
        dur = (b - a) / 1e9
        if len(group) == 1:
            text = f"{name} frozen at {val:.6g}{u} for {dur:.1f} s ({n} samples) while it moves elsewhere in the run"
        else:
            names = [g[1] for g in group]
            text = (f"{len(names)} channels froze together for {dur:.1f} s from t={(a - t0) / 1e9:.1f} s "
                    f"({', '.join(names[:4])}{'...' * (len(names) > 4)}): their source stopped updating")
        out.append({"kind": "stuck", "severity": "warning", "channel": name, "channels": [g[1] for g in group][:50],
                    "t": (a - t0) / 1e9, "score": dur, "text": text})
    by: dict[int, list[tuple]] = defaultdict(list)
    for g in (g for g in gaps if g[0] != "stuck"):
        by[g[1] // 200_000_000].append(g)  # 0.2 s buckets
    for group in by.values():
        names = sorted({g[0] for g in group})
        a, b = min(g[1] for g in group), max(g[2] for g in group)
        dur = (b - a) / 1e9
        more = "..." if len(names) > 4 else ""
        who = names[0] if len(names) == 1 else f"{len(names)} channels ({', '.join(names[:4])}{more})"
        out.append({"kind": "dropout", "severity": "warning" if len(names) > 1 or dur > 2 else "info",
                    "channel": names[0], "channels": names[:50], "t": (a - t0) / 1e9, "score": dur * len(names),
                    "text": f"{who} {'have' if len(names) > 1 else 'has'} no samples for {dur:.2f} s from "
                            f"t={(a - t0) / 1e9:.2f} s"})
    return out


def disagreement(series: dict[str, tuple], t0: int) -> list[dict]:
    """Redundant instances of the same measurement (X.f vs X[i].f): flag a stretch where they part ways
    beyond their usual offset. A constant offset (mounting, calibration) is normal and not reported."""
    out = []
    for name, (t, v, unit) in series.items():
        m = _INSTANCE.match(name)
        if not m:
            continue
        base = m.group(1) + (m.group(3) or "")
        if base not in series:
            continue
        ta, va, _ = series[base]
        if not (_moving(va) and _moving(v)):
            continue
        lo, hi = max(ta[0], t[0]), min(ta[-1], t[-1])
        sel = (ta >= lo) & (ta <= hi)
        if sel.sum() < 200:
            continue
        d = va[sel] - np.interp(ta[sel], t, v)
        per = _period(name, unit, v)
        in_deg = -180.5 <= min(va.min(), v.min()) and max(va.max(), v.max()) <= 360.5
        if per is None and unit in ("", "deg") and in_deg and (
                max(np.ptp(va), np.ptp(v)) > 300 or abs(np.median(d)) > 180):  # unit-less (.mat) angle pair
            per = 360.0
        if per:  # heading 359 vs 1 is 2 apart (ponytail: interp across a wrap smears one sample; median absorbs it)
            d = (d + per / 2) % per - per / 2
        w = max(25, len(d) // 50)
        roll = median_filter(d, size=w, mode="nearest")
        off = float(np.median(d))
        scale = max(float(np.subtract(*np.percentile(va[sel], [75, 25]))) / 1.349, 1e-9)
        dev = np.abs(roll - off)
        i = int(np.argmax(dev))
        if dev[i] > 0.5 * scale and dev[i] > 4 * float(np.median(dev)) + 1e-12:
            u = f" {unit}" if unit else ""
            tt = ta[sel][i]
            out.append({"kind": "disagree", "severity": "warning", "channel": name, "channels": [base, name],
                        "t": (tt - t0) / 1e9, "score": float(dev[i] / scale),
                        "text": f"{base} and {name} disagree by {abs(roll[i]):.4g}{u} around t={(tt - t0) / 1e9:.1f} s "
                                f"(usual offset {off:.4g}{u}, signal spread {scale:.4g}{u}): one of the redundant "
                                f"sensors is wrong there"})
    return out


def event_findings(events: list[dict], t0: int) -> list[dict]:
    bad = [e for e in events if str(e.get("level", "")).upper() in ("ERROR", "ERR", "CRITICAL", "EMERGENCY",
                                                                     "ALERT", "WARNING", "WARN")]
    by: dict[str, list] = defaultdict(list)
    for e in bad:
        by[e["text"]].append(e)
    out = []
    for text, es in by.items():
        lvl = str(es[0]["level"]).upper()
        out.append({"kind": "event", "severity": "warning" if lvl.startswith("WARN") else "critical",
                    "channel": None, "t": (es[0]["t_ns"] - t0) / 1e9, "score": float(len(es)),
                    "text": f"logged {lvl}: \"{text[:160]}\"" + (f" ({len(es)}x)" if len(es) > 1 else "")})
    return out


def incidents(found: list[dict], events: list[dict], t0: int, window_s: float = 2.0) -> list[dict]:
    """Problems in different channels within the same 2 s are one incident (an impact shows as gyro + accel +
    estimator spikes together). The logged event just before it (<= 60 s) is named as the likely trigger."""
    timed = sorted((f for f in found if f.get("t") is not None and f["kind"] in ("spikes", "disagree", "clipping")),
                   key=lambda f: f["t"])
    out, i = [], 0
    while i < len(timed):
        j = i
        while j + 1 < len(timed) and timed[j + 1]["t"] - timed[i]["t"] <= window_s:
            j += 1
        group = timed[i:j + 1]
        chans = sorted({f["channel"] for f in group})
        if len(chans) >= 3:
            t = group[0]["t"]
            before = [e for e in events if 0 <= t - (e["t_ns"] - t0) / 1e9 <= 60
                      and str(e.get("level", "")).upper() not in ("INFO", "DEBUG")]
            cause = ""
            if before:
                e = before[-1]
                cause = f", {t - (e['t_ns'] - t0) / 1e9:.1f} s after logged \"{e['text'][:80]}\""
            out.append({"kind": "incident", "severity": "critical", "channel": chans[0], "channels": chans[:50],
                        "t": t, "score": float(len(chans)),
                        "text": f"t={t:.1f} s: {len(chans)} channels at once ({', '.join(chans[:5])}"
                                f"{'...' if len(chans) > 5 else ''}){cause}: one event, look for a common cause"})
        i = j + 1
    return out


_ORDER = {"critical": 0, "warning": 1, "info": 2}


def scan(series: dict[str, tuple], events: list[dict], history: list[tuple], t0: int | None = None) -> dict:
    """series: name -> (t_ns, v, unit). history: earlier runs' learned features. t0: the run's start (every time in
    a finding is seconds from it, like the rest of the app). Pure numpy; the runner fetches the data."""
    if t0 is None:
        t0 = min((int(s[0][0]) for s in series.values() if len(s[0])), default=0)
    series = {n: s for n, s in series.items() if len(s[1]) and not _SKIP.search(n)}
    found: list[dict] = []
    gaps: list[tuple] = []
    for n, (t, v, unit) in series.items():
        f, g = quality(n, unit, t, v, t0)
        found += f
        gaps += g
    found += group_gaps(gaps, t0)
    found += disagreement(series, t0)
    feats = learned.features(series, t0)
    lr = learned.assess(history, feats)
    found += incidents(found, events, t0) + lr["findings"] + event_findings(events, t0)
    found.sort(key=lambda f: (_ORDER[f["severity"]], -f["score"]))
    return {"findings": found, "features": feats, "learned": lr["learned"]}


# ---------- runner: ClickHouse -> scan -> run.meta ----------

def _feature_key(run_id) -> str:
    return f"features/{run_id}.npz"


def _history(db: Session, run: Run) -> tuple[list[tuple], list[str]]:
    """Earlier runs of the same asset that the engine itself did not flag (a faulty run must not become part of
    'normal'). A new unit with too few runs of its own borrows the fleet's normal: same program and format."""
    base = select(Run).where(Run.id != run.id, Run.status == "ready", Run.t_start_ns.is_not(None),
                             Run.created_at < run.created_at)
    feats: list[tuple] = []
    ids: list[str] = []
    scopes = [base.where(Run.program_id == run.program_id, Run.format == run.format)]
    if run.asset_id:
        scopes.insert(0, base.where(Run.asset_id == run.asset_id))
    for q in scopes:
        for r in db.scalars(q.order_by(Run.created_at.desc()).limit(HISTORY_RUNS * 3)):
            h = (r.meta or {}).get("health") or {}
            if str(r.id) in ids or "learned" not in h or (
                    h["learned"].get("flagged") and not h["learned"].get("accepted_by")):
                continue
            data = storage.get_derived(_feature_key(r.id))
            if data:
                feats.append(learned.from_bytes(data))
                ids.append(str(r.id))
            if len(ids) == HISTORY_RUNS:
                return feats, ids
        if len(ids) >= learned.MIN_HISTORY:
            break
    return feats, ids


def run_scan(db: Session, run: Run) -> dict:
    started = time.perf_counter()
    chans = list(db.scalars(select(Channel).where(Channel.run_id == run.id).order_by(Channel.sample_count)))
    pick, used, skipped = [], 0, 0
    for c in chans:
        if _SKIP.search(c.name) or c.sample_count < MIN_N:
            continue
        if used + c.sample_count > SCAN_BUDGET:
            skipped += 1
            continue
        pick.append(c)
        used += c.sample_count
    data, batch, n = {}, [], 0  # ~2M rows per query: few round trips, raw rows (32 B each) never all in memory
    for c in pick + [None]:
        if batch and (c is None or n + c.sample_count > FETCH_ROWS):
            data.update(storage.fetch_channels(run.id, batch))
            batch, n = [], 0
        if c is not None:
            batch.append(c.id)
            n += c.sample_count
    series = {c.name: (*data[str(c.id)], c.unit) for c in pick if str(c.id) in data}
    history, hist_ids = _history(db, run)
    res = scan(series, (run.meta or {}).get("events", []), history, run.t_start_ns)
    scope = Run.asset_id == run.asset_id if run.asset_id else and_(Run.program_id == run.program_id,
                                                                    Run.format == run.format)
    recent = db.scalars(select(Run).where(scope, Run.id != run.id, Run.created_at < run.created_at)
                        .order_by(Run.created_at.desc()).limit(HISTORY_RUNS))
    past = [learned.signature(((r.meta or {}).get("health") or {}).get("findings", [])) for r in recent]
    learned.mark_recurring(res["findings"], past)
    for f in res["findings"]:
        f["fid"] = _fid(f)
    known = verdicts(db, run)
    apply_verdicts(res["findings"], known)
    storage.put_derived(_feature_key(run.id), learned.to_bytes(res["features"]))
    flagged = any(f["kind"] == "learned" and f["severity"] != "info" for f in res["findings"])
    summary = {"findings": res["findings"][:200], "total": len(res["findings"]), "channels": len(series),
               "skipped_channels": skipped, "baseline_runs": hist_ids,
               "basis": "asset" if run.asset_id else "program+format",
               "learned": {**res["learned"], "flagged": flagged, "feedback": feedback(known)},
               "seconds": round(time.perf_counter() - started, 2)}
    meta = {k: v for k, v in (run.meta or {}).items() if k != "health_stats"}  # old fingerprint format
    run.meta = {**meta, "health": summary}
    return summary


@router.get("/runs/{run_id}/health")
def run_health(run_id: uuid.UUID, rescan: bool = False, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    """Automatic findings for a run (computed after ingest; rescan=true recomputes against today's history)."""
    r: Run = _run(db, c, run_id)[0]
    h = (r.meta or {}).get("health")
    # pending = the worker is scanning it now: don't start a second scan per page view (unless it died: 15 min)
    stale = h is None or time.time() - h.get("pending", time.time()) > 900
    if (stale or rescan) and r.status == "ready":
        h = run_scan(db, r)
        db.commit()
    h = h or {"findings": [], "total": 0}
    return {"run_id": str(r.id), **h, "findings": [{"fid": _fid(f), **f} for f in h["findings"]]}


@router.post("/runs/{run_id}/health/normal")
def mark_normal(run_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    """An engineer confirms a flagged run was healthy (new site, new payload, new conditions): it joins this asset's
    learned normal for every later run. How the engine learns a new normal without anyone writing a rule."""
    r, role = _run(db, c, run_id)
    _can_write(c, role)
    h = (r.meta or {}).get("health")
    if not h or "learned" not in h:
        raise HTTPException(409, "run has not been scanned yet")
    h = {**h, "learned": {**h["learned"], "accepted_by": c.user.email or c.user.sub}}
    r.meta = {**r.meta, "health": h}
    c.audit(db, "run.health.normal", "run", r.id)
    db.commit()
    return {"run_id": str(r.id), "learned": h["learned"]}


# ---------- engineer verdicts: the engine learns from the people who know the product ----------
# A finding an engineer calls "normal" is known behaviour of this asset from then on (the same channels breaking the
# same way are downgraded, on every run - past and future); one called a "real fault" makes every look-alike critical
# and carries the engineer's note, so the next analyst sees what it was last time. No rule is written by anyone.

def _fid(f: dict) -> str:
    """Stable id of a finding inside its run (kind, channel, time), also for runs scanned before ids existed."""
    t = "" if f.get("t") is None else f"{float(f['t']):.1f}"
    return hashlib.sha1(f"{f.get('kind')}|{f.get('channel')}|{t}".encode()).hexdigest()[:12]


def _chans(f: dict) -> set[str]:
    return set(f.get("channels") or ([f["channel"]] if f.get("channel") else []))


def _scope(run: Run):
    return Run.asset_id == run.asset_id if run.asset_id else and_(Run.program_id == run.program_id,
                                                                   Run.format == run.format)


def verdicts(db: Session, run: Run, limit: int = 500) -> list[dict]:
    """Every verdict given on this asset's other runs (same asset, else same program + format), newest first."""
    out = []
    for r in db.scalars(select(Run).where(_scope(run), Run.id != run.id).order_by(Run.created_at.desc()).limit(limit)):
        for f in ((r.meta or {}).get("health") or {}).get("findings", []):
            if f.get("verdict"):
                out.append({**f["verdict"], "kind": f["kind"], "channels": _chans(f), "size": learned._size(f),
                            "text": f.get("text", ""), "run": r.name, "run_id": str(r.id)})
    out.sort(key=lambda v: v.get("at", ""), reverse=True)
    return out


def _match(f: dict, v: dict) -> bool:
    """Same kind, the same channels broke (Jaccard >= 0.5, as for recurring breaks; no channels: same text)."""
    if f.get("kind") != v["kind"]:
        return False
    a, b = _chans(f), v["channels"]
    if a or b:
        return bool(a | b) and len(a & b) / len(a | b) >= 0.5
    return f.get("text") == v["text"]


def apply_verdicts(findings: list[dict], known: list[dict]) -> int:
    """Label findings that look like ones an engineer already judged (the newest matching verdict wins). Returns how
    many changed. A 'normal' match that breaks far harder (> 2x) than the judged one stays a finding."""
    n = 0
    for f in findings:
        if f.get("verdict") or f.get("known"):
            continue
        v = next((v for v in known if _match(f, v)), None)
        if v is None or (v["verdict"] == "normal" and learned._size(f) > 2 * max(v["size"], 1e-12)):
            continue
        who = f"{v.get('by') or 'an engineer'} on run {v['run']}"
        note = f": {v['note']}" if v.get("note") else ""
        f["known"] = {k: v.get(k) for k in ("verdict", "by", "note", "run", "run_id", "at")}
        if v["verdict"] == "normal":
            f.update(severity="info", text=f"known normal (judged by {who}{note}): {f['text']}")
        else:
            f.update(severity="critical", text=f"matches a confirmed fault (judged by {who}{note}): {f['text']}")
        n += 1
    return n


def feedback(known: list[dict]) -> dict:
    """How often engineers confirmed this asset's findings: the engine's track record, shown next to each finding."""
    fault = sum(v["verdict"] == "fault" for v in known)
    return {"confirmed": fault, "dismissed": len(known) - fault}


class VerdictIn(BaseModel):
    fid: str = Field(min_length=6, max_length=40)
    verdict: str = Field(pattern="^(fault|normal)$")
    note: str = Field("", max_length=2000)


@router.post("/runs/{run_id}/health/verdict")
def give_verdict(run_id: uuid.UUID, body: VerdictIn, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    """An engineer judges one automatic finding. 'fault' also records it in the program's findings register (the
    engineering record that similar-case search and reports read); 'normal' teaches the asset's normal. Either way
    the verdict is applied at once to this asset's other runs that show the same thing."""
    from .connections import emit, enqueue_deliveries

    r, role = _run(db, c, run_id)
    _can_write(c, role)
    h = (r.meta or {}).get("health")
    if not h:
        raise HTTPException(409, "run has not been scanned yet")
    fs = [dict(f) for f in h.get("findings", [])]
    f = next((x for x in fs if (x.get("fid") or _fid(x)) == body.fid), None)
    if f is None:
        raise HTTPException(404, "finding not found in this run")
    by = c.user.email or c.user.sub
    f["fid"] = body.fid
    f["verdict"] = {"verdict": body.verdict, "note": body.note.strip(), "by": by, "at": datetime.now(UTC).isoformat()}
    hooks = []
    if body.verdict == "fault":
        rec = Finding(org_id=c.org.id, program_id=r.program_id, run_id=r.id, created_by=c.user.id,
                      title=f"AI finding confirmed: {f['text']}"[:300],
                      severity="high" if f["severity"] == "critical" else "medium",
                      body=body.note.strip(), t0=f.get("t"), t1=f.get("t_end"))
        db.add(rec)
        db.flush()
        f["verdict"]["finding_id"] = str(rec.id)
        c.audit(db, "finding.create", "finding", rec.id, title=rec.title, severity=rec.severity)
        hooks = emit(db, r.program_id, "finding.created", {"finding_id": str(rec.id), "title": rec.title,
                                                            "severity": rec.severity, "run_id": str(r.id), "by": by})
    learned_ = dict(h.get("learned") or {})
    open_learned = [x for x in fs if x["kind"] in ("learned", "transient") and x["severity"] != "info"
                    and (x.get("verdict") or {}).get("verdict") != "normal"]
    if learned_.get("flagged") and not open_learned and not learned_.get("accepted_by"):
        learned_["accepted_by"] = by  # every learned finding judged normal: the run joins the normal
    r.meta = {**r.meta, "health": {**h, "findings": fs, "learned": learned_}}
    c.audit(db, "run.health.verdict", "run", r.id, fid=body.fid, verdict=body.verdict, kind=f["kind"])
    # teach the asset's other runs right away (metadata only, no rescan)
    v = {**f["verdict"], "kind": f["kind"], "channels": _chans(f), "size": learned._size(f), "text": f["text"],
         "run": r.name, "run_id": str(r.id)}
    updated = 0
    for o in db.scalars(select(Run).where(_scope(r), Run.id != r.id).limit(500)):
        oh = (o.meta or {}).get("health")
        if not oh:
            continue
        ofs = [dict(x) for x in oh.get("findings", [])]
        if apply_verdicts(ofs, [v]):
            o.meta = {**o.meta, "health": {**oh, "findings": ofs}}
            updated += 1
    db.commit()
    enqueue_deliveries(hooks)
    return {"run_id": str(r.id), "finding": f, "other_runs_updated": updated, "learned": learned_}
