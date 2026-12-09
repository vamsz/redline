import collections
import csv
import io
import json
import logging
import os
import socket
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

import numpy as np
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, EmailStr, Field, StringConstraints
from sqlalchemy import String, cast, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import ingest, keycloak, licence, pipeline, security, storage, worker
from .access import _can_write, _deny_external, _deny_external_org, _program, _readable_programs, _run, _run_out
from .auth import Ctx, ctx
from .db import get_db
from .models import Asset, AuditLog, Channel, CheckResult, Program, ProgramMember, Run, Source, SourceItem, User

app = FastAPI(title="REDline API", version="0.2.0")

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("redline.access")


# ---------- Prometheus metrics (no client library: plain text exposition format) ----------
_BUCKETS = (0.01, 0.05, 0.1, 0.3, 1, 3, 10)
_REQS: collections.Counter = collections.Counter()
_HIST = [0] * (len(_BUCKETS) + 1)
_LAT = {"sum": 0.0, "count": 0}


def _observe(method: str, status: int, seconds: float):
    _REQS[(method, status)] += 1
    _HIST[next((i for i, b in enumerate(_BUCKETS) if seconds <= b), len(_BUCKETS))] += 1
    _LAT["sum"] += seconds
    _LAT["count"] += 1


@app.middleware("http")
async def access_log(request: Request, call_next):
    """Structured JSON access log + X-Request-ID + ASVS Cache-Control/nosniff headers."""
    hdr_rid = security.safe_filename(request.headers.get("x-request-id", "")[:64], "", allow_spaces=False)
    rid = hdr_rid or uuid.uuid4().hex
    t0 = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        response.headers["x-request-id"] = rid
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if security.is_sensitive_path(request.url.path):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Pragma"] = "no-cache"
        return response
    finally:
        _observe(request.method, status, time.perf_counter() - t0)
        log.info(json.dumps({"ts": time.time(), "rid": rid, "method": request.method, "path": request.url.path,
                             "status": status, "ms": round((time.perf_counter() - t0) * 1000, 1),
                             "ip": request.client.host if request.client else ""}))


@app.middleware("http")
async def licence_gate(request: Request, call_next):
    """An expired licence stops the product (health stays up so operators see why); data is never touched."""
    if licence.expired(licence.CLAIMS) and not request.url.path.startswith("/health"):
        return JSONResponse(status_code=402, content={"detail": "REDline licence expired: contact your vendor"})
    return await call_next(request)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Never leak stack traces, SQL, or ClickHouse internals to API clients."""
    log.exception("unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
    return JSONResponse(status_code=500, content={"detail": "internal server error"})

CLICKHOUSE_URL = os.environ.get("CLICKHOUSE_URL", "http://localhost:8123")
MINIO_URL = os.environ.get("MINIO_URL", "http://localhost:9000")
REDIS_HOST = os.environ.get("REDIS_HOST", "localhost")

MemberRole = Literal["program_lead", "test_engineer", "analyst", "external_viewer"]


class ProgramIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = Field("", max_length=5000)


class MemberIn(BaseModel):
    email: EmailStr
    role: MemberRole


class InviteIn(BaseModel):
    email: EmailStr
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field("", max_length=100)
    role: Literal["org_admin", "program_lead", "test_engineer", "analyst", "external_viewer"]


# ---------- health ----------

@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/health/ready")
def ready(db: Session = Depends(get_db)):
    db.execute(text("select 1"))
    lic = licence.CLAIMS
    return {"status": "ready", "licence": lic and {"customer": lic["sub"], "expires": lic["exp"],
                                                   "max_users": lic.get("max_users"), "expired": licence.expired(lic)}}


def _probe(name: str, target: str, check) -> dict:
    t0 = time.perf_counter()
    try:
        detail = check() or "ok"
        ok = True
    except Exception as e:  # report, never raise: this is a status page
        detail, ok = f"{type(e).__name__}: {e}"[:200], False
    return {"name": name, "target": target, "ok": ok, "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            "detail": detail}


def _http(url: str, expect: str = ""):
    with urllib.request.urlopen(url, timeout=2) as r:
        body = r.read(200).decode(errors="replace").strip()
    if expect and expect not in body:
        raise RuntimeError(f"unexpected response: {body[:60]}")
    return f"HTTP {r.status}"


def _redis_ping():
    with socket.create_connection((REDIS_HOST, 6379), timeout=2) as s:
        s.sendall(b"PING\r\n")
        reply = s.recv(64)
    if not reply.startswith(b"+PONG"):
        raise RuntimeError(reply[:60].decode(errors="replace"))
    return "PONG"


@app.get("/system/status")
def system_status(c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    """Live connectivity of every backing service, as seen from the API container."""
    c.require("org_admin")
    def pg_check():
        db.execute(text("select 1"))
        return f"{db.bind.dialect.name} {'.'.join(map(str, db.bind.dialect.server_version_info or ()))}"

    pg = _probe("PostgreSQL", "metadata DB", pg_check)
    checks = [
        ("Keycloak", keycloak.BASE, lambda: _http(f"{keycloak.BASE}/realms/{keycloak.REALM}", '"realm"')),
        ("ClickHouse", CLICKHOUSE_URL, lambda: _http(f"{CLICKHOUSE_URL}/ping", "Ok")),
        ("MinIO", MINIO_URL, lambda: _http(f"{MINIO_URL}/minio/health/live")),
        ("Redis", f"{REDIS_HOST}:6379", _redis_ping),
    ]
    with ThreadPoolExecutor(len(checks)) as ex:
        rest = list(ex.map(lambda a: _probe(*a), checks))
    return {"api": {"version": app.version, "ok": True}, "services": [pg, *rest]}


# ---------- me ----------

@app.get("/me")
def me(c: Ctx = Depends(ctx)):
    return {"id": c.user.id, "email": c.user.email, "name": c.user.name, "org": c.org.slug, "roles": sorted(c.roles),
            "classification": os.environ.get("CLASSIFICATION", "")}  # empty = no banner


@app.post("/me/login", status_code=204)
def login(c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    """Web calls this right after the OIDC redirect so logins land in our audit log."""
    c.audit(db, "auth.login", "user", c.user.id)
    db.commit()


# ---------- users (invite-only) ----------

@app.get("/users")
def list_users(c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    c.require("org_admin")
    users = db.scalars(select(User).where(User.org_id == c.org.id).order_by(User.email))
    return [{"id": u.id, "email": u.email, "name": u.name, "created_at": u.created_at} for u in users]


@app.post("/users/invite", status_code=201)
def invite_user(body: InviteIn, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    c.require("org_admin")
    email = body.email.lower()
    cap = (licence.CLAIMS or {}).get("max_users")
    if cap is not None and db.scalar(select(func.count(User.id))) >= cap:
        raise HTTPException(402, f"licence allows {cap} users: contact your vendor for more")
    try:
        kc_id, temp_pw = keycloak.invite(email, body.first_name, body.last_name, body.role, c.org.slug)
    except keycloak.Conflict:
        raise HTTPException(409, "an account with this email already exists") from None
    # Pre-provision so they can be added to programs before first sign-in (sub = Keycloak user id).
    u = User(org_id=c.org.id, sub=kc_id, email=email, name=f"{body.first_name} {body.last_name}".strip())
    db.add(u)
    db.flush()
    c.audit(db, "user.invite", "user", u.id, email=email, role=body.role, emailed=temp_pw is None)
    db.commit()
    return {"id": u.id, "email": email, "name": u.name, "role": body.role, "temporary_password": temp_pw}


# ---------- programs ----------

def _out(p: Program, role: str | None = None):
    return {"id": p.id, "name": p.name, "description": p.description, "created_at": p.created_at, "my_role": role}


@app.get("/programs")
def list_programs(c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    q = (select(Program, ProgramMember.role).outerjoin(
        ProgramMember, (ProgramMember.program_id == Program.id) & (ProgramMember.user_id == c.user.id))
        .where(Program.org_id == c.org.id).order_by(Program.created_at.desc()))
    if "org_admin" not in c.roles:
        q = q.where(ProgramMember.user_id == c.user.id)
    return [_out(p, r) for p, r in db.execute(q)]


@app.post("/programs", status_code=201)
def create_program(body: ProgramIn, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    c.require("org_admin", "program_lead")
    p = Program(org_id=c.org.id, name=body.name, description=body.description, created_by=c.user.id)
    db.add(p)
    try:
        db.flush()
    except IntegrityError:
        raise HTTPException(409, "program name already exists") from None
    db.add(ProgramMember(program_id=p.id, user_id=c.user.id, role="program_lead"))
    c.audit(db, "program.create", "program", p.id, name=p.name)
    db.commit()
    return _out(p, "program_lead")


@app.get("/programs/{program_id}")
def get_program(program_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    return _out(*_program(db, c, program_id))


@app.get("/programs/{program_id}/members")
def list_members(program_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p, _ = _program(db, c, program_id)
    rows = db.execute(select(User, ProgramMember.role).join(ProgramMember, ProgramMember.user_id == User.id)
                      .where(ProgramMember.program_id == p.id).order_by(User.email))
    return [{"user_id": u.id, "email": u.email, "name": u.name, "role": r} for u, r in rows]


def _can_manage(c: Ctx, role: str | None):
    if "org_admin" not in c.roles and role != "program_lead":
        raise HTTPException(403, "only org admin or program lead can manage members")


@app.post("/programs/{program_id}/members", status_code=201)
def add_member(program_id: uuid.UUID, body: MemberIn, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p, role = _program(db, c, program_id)
    _can_manage(c, role)
    # Same-org only. Users exist once invited (or after first sign-in).
    u = db.scalar(select(User).where(User.org_id == c.org.id, User.email == body.email.lower()))
    if u is None:
        raise HTTPException(404, "user not found in your org — invite them first (People page)")
    m = db.get(ProgramMember, (p.id, u.id))
    if m:
        m.role = body.role
    else:
        db.add(ProgramMember(program_id=p.id, user_id=u.id, role=body.role))
    c.audit(db, "program.member.set", "program", p.id, user=u.email, role=body.role)
    db.commit()
    return {"user_id": u.id, "email": u.email, "name": u.name, "role": body.role}


@app.delete("/programs/{program_id}/members/{user_id}", status_code=204)
def remove_member(program_id: uuid.UUID, user_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p, role = _program(db, c, program_id)
    _can_manage(c, role)
    m = db.get(ProgramMember, (p.id, user_id))
    if m is None:
        raise HTTPException(404, "member not found")
    db.delete(m)
    c.audit(db, "program.member.remove", "program", p.id, user_id=str(user_id))
    db.commit()


# ---------- audit ----------

AUDIT_COLS = ["id", "at", "actor_email", "actor_sub", "action", "target_type", "target_id", "ip", "detail"]


def _audit_rows(db: Session, c: Ctx, limit: int):
    c.require("org_admin")
    return db.scalars(select(AuditLog).where(AuditLog.org_id == c.org.id)
                      .order_by(AuditLog.id.desc()).limit(limit)).all()


@app.get("/audit")
def audit_list(limit: int = 200, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    return [{k: getattr(a, k) for k in AUDIT_COLS} for a in _audit_rows(db, c, min(limit, 1000))]


@app.get("/audit/export.csv")
def audit_export(c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    # ponytail: in-memory CSV capped at 100k rows; stream + date-range filter when orgs exceed that.
    rows = _audit_rows(db, c, 100_000)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(AUDIT_COLS)
    for a in rows:
        w.writerow([security.sanitize_csv_cell(getattr(a, k)) for k in AUDIT_COLS])
    c.audit(db, "audit.export", rows=len(rows))
    db.commit()
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"content-disposition": "attachment; filename=audit.csv"})


# ---------- runs (P1 data core) ----------


@app.post("/programs/{program_id}/runs", status_code=201)
def upload_run(program_id: uuid.UUID, response: Response, file: UploadFile = File(...),
               dbc: UploadFile | None = File(None),
               name: str = Form("", max_length=200), mapping: str = Form("", max_length=200_000),
               test_points: str = Form("", max_length=8000, description="Comma-separated test point ids this run "
                                       "executes; their limits judge it"),
               c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p, role = _program(db, c, program_id)
    _can_write(c, role)
    try:
        tp_ids = list({uuid.UUID(x) for x in test_points.split(",") if x.strip()})
    except ValueError:
        raise HTTPException(422, "test_points must be comma-separated ids") from None
    try:
        pipeline.check_points(db, p.id, tp_ids)  # before the raw file is stored
    except LookupError as e:
        raise HTTPException(404, str(e)) from None
    filename = security.safe_filename(file.filename or "upload", "upload", allow_spaces=True)
    try:
        csv_mapping = json.loads(mapping) if mapping else None  # from the Mapping Wizard
        run, dup = ingest.store_run(db, org_id=c.org.id, program_id=p.id, user_id=c.user.id, filename=filename,
                                    fileobj=file.file, name=name, csv_mapping=csv_mapping,
                                    dbc_bytes=dbc.file.read() if dbc and dbc.filename else None)
    except ingest.IngestError as e:
        raise HTTPException(e.status, e.detail) from None
    except ValueError as e:  # bad JSON or a mapping that fails validation
        raise HTTPException(422, f"invalid mapping: {e}") from None
    pipeline.link(db, p.id, run.id, tp_ids, c.user.id)
    if dup:
        db.commit()
        if tp_ids:
            worker.enqueue(run.id, "refresh_run")
        response.status_code = 200
        return _run_out(run, duplicate=True)
    c.audit(db, "run.upload", "run", run.id, program=str(p.id), filename=filename, sha256=run.sha256,
            size=run.size_bytes, test_points=[str(t) for t in tp_ids])
    db.commit()
    worker.enqueue(run.id)
    return _run_out(run)


@app.get("/programs/{program_id}/runs")
def list_runs(program_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p, role = _program(db, c, program_id)
    _deny_external(c, role)
    return [_run_out(r) for r in db.scalars(select(Run).where(Run.program_id == p.id).order_by(Run.created_at.desc()))]


@app.get("/runs/recent")
def recent_runs(limit: int = Query(50, ge=1, le=200), c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    """The import queue: newest runs across every program the caller can read, with asset and failed checks."""
    progs = _readable_programs(db, c)
    runs = list(db.scalars(select(Run).where(Run.program_id.in_(progs), Run.format != "live")
                           .order_by(Run.created_at.desc()).limit(limit)))
    ids = [r.id for r in runs]
    failed = dict(db.execute(select(CheckResult.run_id, func.count()).where(CheckResult.run_id.in_(ids),
                             CheckResult.passed.is_(False)).group_by(CheckResult.run_id)).all())
    total = dict(db.execute(select(CheckResult.run_id, func.count()).where(CheckResult.run_id.in_(ids),
                            CheckResult.passed.is_not(None)).group_by(CheckResult.run_id)).all())
    assets = dict(db.execute(select(Asset.id, Asset.name).where(Asset.org_id == c.org.id)).all())
    names = dict(db.execute(select(Program.id, Program.name).where(Program.id.in_(progs))).all())
    return [{**_run_out(r), "program_name": names.get(r.program_id, ""), "asset_name": assets.get(r.asset_id),
             "asset_detected": (r.meta or {}).get("asset_detected"), "checks_failed": failed.get(r.id, 0),
             "checks_total": total.get(r.id, 0)} for r in runs]


@app.get("/runs/{run_id}")
def get_run(run_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    return JSONResponse(run_detail(run_id, c, db))


def run_detail(run_id: uuid.UUID, c: Ctx, db: Session) -> dict:
    """GET /runs/{id} as plain JSON types (the analyst tools call it too)."""
    r, _ = _run(db, c, run_id)
    cols = (Channel.id, Channel.name, Channel.unit, Channel.sample_count, Channel.v_min, Channel.v_max, Channel.v_mean,
            Channel.formula)
    keys = ("id", "name", "unit", "sample_count", "v_min", "v_max", "v_mean", "formula")
    # rows, not ORM objects, and no per-field encoder walk: a 2,870-channel PX4 log opened in 67 ms, now ~15 ms
    channels = [dict(zip(keys, (str(row[0]), *row[1:]), strict=True))
                for row in db.execute(select(*cols).where(Channel.run_id == r.id).order_by(Channel.name))]
    meta = r.meta or {}
    events = [{"t": (e["t_ns"] - r.t_start_ns) / 1e9, "level": e["level"], "text": e["text"]}
              for e in meta.get("events", [])] if r.t_start_ns is not None else []
    head = jsonable_encoder({**_run_out(r), "info": meta.get("info", {}), "events": events,
                             **({"tmats": meta["tmats"]} if meta.get("tmats") else {})})  # Chapter 10 recorder setup
    return {**head, "channels": channels}


@app.post("/runs/{run_id}/reparse", status_code=202)
def reparse_run(run_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    r, role = _run(db, c, run_id)
    _can_write(c, role)
    if r.format == "live":
        raise HTTPException(409, "live sessions are recorded directly; there is no raw file to re-parse")
    r.status, r.error = "queued", ""
    c.audit(db, "run.reparse", "run", r.id)
    db.commit()
    worker.enqueue(r.id)
    return _run_out(r)


@app.get("/runs/{run_id}/values")
def run_values(run_id: uuid.UUID, t: float, channels: str, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    """Each channel's latest value at or before t (s from run start, last 30 s): value table + playback readout."""
    r, _ = _run(db, c, run_id)
    if r.t_start_ns is None:
        return {"t": t, "values": {}}
    try:
        ids = [uuid.UUID(x) for x in channels.split(",") if x][:40]
    except ValueError:
        raise HTTPException(422, "channels must be comma-separated UUIDs") from None
    known = set(db.scalars(select(Channel.id).where(Channel.run_id == r.id, Channel.id.in_(ids))))
    t_ns = r.t_start_ns + int(t * 1e9)
    vals = storage.values_at(r.id, [i for i in ids if i in known], t_ns, 30 * 10**9) if known else {}
    return {"t": t, "values": {k: {"v": v, "age_s": (t_ns - ts) / 1e9} for k, (v, ts) in vals.items()}}


@app.get("/runs/{run_id}/data")
def run_data(run_id: uuid.UUID, channels: str, t0: float | None = None, t1: float | None = None,
             max_points: int = Query(2000, ge=10, le=20000), c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    """Min/max-downsampled samples. t0/t1 and returned t are seconds relative to run start."""
    r, _ = _run(db, c, run_id)
    if r.status not in ("ready", "live"):
        raise HTTPException(409, f"run is {r.status}")
    try:
        ids = [uuid.UUID(x) for x in channels.split(",") if x][:20]
    except ValueError:
        raise HTTPException(422, "channels must be comma-separated UUIDs") from None
    known = set(db.scalars(select(Channel.id).where(Channel.run_id == r.id, Channel.id.in_(ids))))
    if not ids or known != set(ids):
        raise HTTPException(404, "channel not found in this run")
    if r.t_start_ns is None:  # live feed with no samples yet
        return {"t0": 0, "t1": 0, "channels": {}}
    a = r.t_start_ns + int((t0 or 0) * 1e9)
    b = r.t_start_ns + int(t1 * 1e9) if t1 is not None else r.t_end_ns
    data = storage.downsample(r.id, ids, a, max(b, a + 1), max_points)
    # JSONResponse directly: plain floats only, so FastAPI's per-element encoder (~10 ms per plot) is not needed
    return JSONResponse({"t0": (a - r.t_start_ns) / 1e9, "t1": (b - r.t_start_ns) / 1e9, "channels": {
        k: {"t": ((np.asarray(d["t_ns"], dtype=np.int64) - r.t_start_ns) / 1e9).tolist(), "min": d["min"],
            "max": d["max"]} for k, d in data.items()}})


# ---------- connected data: assets, run metadata, home, search, fleet ----------

AssetKind = Literal[
    "vehicle", "motor", "sensor", "ground_station", "spacecraft", "vessel", "uuv", "usv", "auv", "other"
]
Tag = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]


class AssetIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    kind: AssetKind = "vehicle"
    serial: str = Field("", max_length=100)


class RunPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    notes: str | None = Field(None, max_length=10_000)
    tags: list[Tag] | None = Field(None, max_length=20)
    asset_id: uuid.UUID | None = None


def _asset_out(a: Asset, runs: int = 0):
    return {"id": a.id, "name": a.name, "kind": a.kind, "serial": a.serial, "created_at": a.created_at, "runs": runs}


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


@app.get("/assets")
def list_assets(c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    _deny_external_org(c)
    pids = _readable_programs(db, c)
    counts = dict(db.execute(select(Run.asset_id, func.count())
                             .where(Run.program_id.in_(pids), Run.asset_id.is_not(None)).group_by(Run.asset_id)).all())
    return [_asset_out(a, counts.get(a.id, 0))
            for a in db.scalars(select(Asset).where(Asset.org_id == c.org.id).order_by(Asset.name))]


@app.post("/assets", status_code=201)
def create_asset(body: AssetIn, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    c.require("org_admin", "program_lead", "test_engineer")
    a = Asset(org_id=c.org.id, name=body.name, kind=body.kind, serial=body.serial)
    db.add(a)
    try:
        db.flush()
    except IntegrityError:
        raise HTTPException(409, "asset name already exists") from None
    c.audit(db, "asset.create", "asset", a.id, name=a.name, kind=a.kind, serial=a.serial)
    db.commit()
    return _asset_out(a)


@app.patch("/runs/{run_id}")
def patch_run(run_id: uuid.UUID, body: RunPatch, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    r, role = _run(db, c, run_id)
    _can_write(c, role)
    changes = body.model_dump(exclude_unset=True)
    if changes.get("asset_id") is not None:
        if db.scalar(select(Asset.id).where(Asset.id == changes["asset_id"], Asset.org_id == c.org.id)) is None:
            raise HTTPException(404, "asset not found")
    if "tags" in changes:
        changes["tags"] = sorted(set(changes["tags"] or []))
    for k, v in changes.items():
        setattr(r, k, v)
    c.audit(db, "run.update", "run", r.id, **{k: str(v) for k, v in changes.items()})
    db.commit()
    return _run_out(r)


@app.get("/home")
def home(c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    """Dashboard: counts + recent runs across everything the caller can read."""
    pids = _readable_programs(db, c)
    in_scope = Run.program_id.in_(pids)
    by_status = dict(db.execute(select(Run.status, func.count()).where(in_scope).group_by(Run.status)).all())
    names = dict(db.execute(select(Program.id, Program.name).where(Program.id.in_(pids))).all())
    recent = db.scalars(select(Run).where(in_scope).order_by(Run.created_at.desc()).limit(12))
    return {
        "stats": {"programs": len(pids), "runs": sum(by_status.values()), "failed": by_status.get("failed", 0),
                  "processing": by_status.get("queued", 0) + by_status.get("parsing", 0),
                  "samples": db.scalar(select(func.coalesce(func.sum(Run.sample_count), 0)).where(in_scope)),
                  "assets": db.scalar(select(func.count()).select_from(Asset).where(Asset.org_id == c.org.id))},
        "recent_runs": [{**_run_out(r), "program_name": names.get(r.program_id, "")} for r in recent],
        **_home_ops(db, c, pids, names),
    }


def _home_ops(db: Session, c: Ctx, pids: list, names: dict) -> dict:
    """Today · alerts · program health: what a test lead checks first in the morning."""
    from .models import Finding, TestPlan, TestPoint

    day_ago = datetime.now(UTC) - timedelta(hours=24)
    in_scope = Run.program_id.in_(pids)
    today_ids = list(db.scalars(select(Run.id).where(in_scope, Run.created_at >= day_ago, Run.format != "live")))
    failed_today = db.scalar(select(func.count()).select_from(CheckResult).where(
        CheckResult.run_id.in_(today_ids), CheckResult.passed.is_(False))) if today_ids else 0
    live_now = db.scalar(select(func.count()).select_from(Run).where(in_scope, Run.status == "live"))

    alerts = []
    fails = db.execute(select(CheckResult, Run.name, Run.id, TestPoint.code, TestPoint.title)
                       .join(Run, Run.id == CheckResult.run_id)
                       .join(TestPoint, TestPoint.id == CheckResult.test_point_id)
                       .where(in_scope, CheckResult.passed.is_(False))
                       .order_by(CheckResult.evaluated_at.desc()).limit(6)).all()
    for cr, run_name, run_id, code, title in fails:
        alerts.append({"level": "fail", "text": f"{run_name}: {code} {title}", "detail": cr.detail, "run_id": run_id,
                       "at": cr.evaluated_at})
    for r in db.scalars(select(Run).where(in_scope, Run.format == "live", Run.created_at >= day_ago)):
        for e in (r.meta or {}).get("events", [])[-20:]:
            if e.get("level") in ("REDLINE", "WATCH"):
                alerts.append({"level": "fail" if e["level"] == "REDLINE" else "pending",
                               "text": f"{r.name}: {e['text']}", "detail": e["level"].lower(), "run_id": r.id,
                               "at": r.created_at})
    for r in db.scalars(select(Run).where(in_scope, Run.created_at >= day_ago, Run.format != "live")
                        .order_by(Run.created_at.desc()).limit(50)):
        crit = [f for f in ((r.meta or {}).get("health") or {}).get("findings", []) if f["severity"] == "critical"]
        if crit:  # automatic findings (health.py): the most severe one, the rest are on the run page
            more = f" (+{len(crit) - 1} more)" if len(crit) > 1 else ""
            alerts.append({"level": "fail", "text": f"{r.name}: {crit[0]['text'][:160]}", "run_id": r.id,
                           "detail": f"automatic finding{more}", "at": r.created_at})
    failed_imports = select(Run).where(in_scope, Run.status == "failed").order_by(Run.created_at.desc()).limit(3)
    for r in db.scalars(failed_imports):
        alerts.append({"level": "fail", "text": f"{r.name}: import failed", "detail": r.error[:200], "run_id": r.id,
                       "at": r.created_at})

    health = []
    for pid in pids:
        pts = db.execute(select(TestPoint.code, TestPoint.title, TestPoint.status, TestPlan.name)
                         .join(TestPlan, TestPlan.id == TestPoint.plan_id).where(TestPlan.program_id == pid)
                         .order_by(TestPlan.created_at, TestPoint.code)).all()
        open_findings = db.scalar(select(func.count()).select_from(Finding)
                                  .where(Finding.program_id == pid, Finding.status == "open"))
        nxt = next((f"{code} {title}" for code, title, st, _ in pts if st != "closed"), None)
        health.append({"program_id": pid, "program": names.get(pid, ""), "points": len(pts),
                       "closed": sum(1 for p in pts if p[2] == "closed"), "next": nxt, "open_findings": open_findings})
    health.sort(key=lambda h: (-h["points"], h["program"]))
    return {"today": {"runs": len(today_ids), "checks_failed": failed_today, "live_now": live_now},
            "alerts": alerts[:8], "health": health}


@app.get("/search")
def search(q: str = Query(min_length=1, max_length=100), c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    pids, like = _readable_programs(db, c), _like(q)

    def m(col):
        return col.ilike(like, escape="\\")

    programs = db.scalars(select(Program).where(Program.id.in_(pids), m(Program.name)).limit(8))
    runs = db.scalars(select(Run).where(Run.program_id.in_(pids), or_(m(Run.name), m(Run.filename),
                                                                       m(cast(Run.tags, String))))
                      .order_by(Run.created_at.desc()).limit(10))
    chans = db.execute(select(Channel.id, Channel.name, Channel.unit, Run.id, Run.name)
                       .join(Run, Run.id == Channel.run_id).where(Run.program_id.in_(pids), m(Channel.name))
                       .order_by(Run.created_at.desc()).limit(10))
    assets = db.scalars(select(Asset).where(Asset.org_id == c.org.id, or_(m(Asset.name), m(Asset.serial))).limit(6))
    # ponytail: ILIKE scan over the source index; add a pg_trgm / tsvector index past ~1M items
    items = db.execute(select(SourceItem, Source.kind, Source.name).join(Source, Source.id == SourceItem.source_id)
                       .where(SourceItem.program_id.in_(pids), or_(m(SourceItem.title), m(SourceItem.snippet)))
                       .order_by(SourceItem.updated_at.desc().nulls_last()).limit(12))
    return {"programs": [{"id": p.id, "name": p.name} for p in programs],
            "items": [{"id": i.id, "kind": i.kind, "title": i.title, "url": i.url, "snippet": i.snippet[:240],
                       "author": i.author, "container": i.container, "updated_at": i.updated_at,
                       "source_kind": sk, "source_name": sn} for i, sk, sn in items],
            "runs": [{"id": r.id, "name": r.name, "status": r.status, "tags": r.tags or []} for r in runs],
            "channels": [{"id": i, "name": n, "unit": u, "run_id": rid, "run_name": rn} for i, n, u, rid, rn in chans],
            "assets": [_asset_out(a) for a in assets]}


@app.get("/fleet/trend")
def fleet_trend(channel: str = Query(min_length=1, max_length=255), asset_id: uuid.UUID | None = None,
                c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    """One channel's per-run summary (min/mean/max) over time, e.g. motor temperature creep on one vehicle."""
    pids = _readable_programs(db, c)
    q = (select(Run.id, Run.name, Run.created_at, Run.asset_id, Channel.v_min, Channel.v_mean, Channel.v_max,
                Channel.unit).join(Channel, Channel.run_id == Run.id)
         .where(Run.program_id.in_(pids), Run.status == "ready", Channel.name == channel).order_by(Run.created_at))
    if asset_id:
        q = q.where(Run.asset_id == asset_id)
    return [{"run_id": i, "run_name": n, "at": at, "asset_id": a, "min": lo, "mean": mn, "max": hi, "unit": u}
            for i, n, at, a, lo, mn, hi, u in db.execute(q)]


from . import (  # noqa: E402
    agents,
    analysis,
    analyst,
    autonomy,
    config,
    connections,
    csvmap,
    defense,
    edge,
    icd,
    live,
    maritime,
    mcp,
    procedures,
    purge,
    rangetest,
    share,
    sources,
    staticfire,
    tracker,
    tracks,
    verification,
    video,
    watch,
)
from . import health as run_health  # noqa: E402 (main.py has its own /health endpoint)

app.include_router(rangetest.router)
app.include_router(analysis.router)
app.include_router(analyst.router)
app.include_router(connections.router)
app.include_router(sources.router)
app.include_router(mcp.router)
app.include_router(agents.router)
app.include_router(live.router)
app.include_router(tracks.router)
app.include_router(watch.router)
app.include_router(procedures.router)
app.include_router(config.router)
app.include_router(verification.router)
app.include_router(video.router)
app.include_router(csvmap.router)
app.include_router(staticfire.router)
app.include_router(icd.router)
app.include_router(share.router)
app.include_router(tracker.router)
app.include_router(edge.router)
app.include_router(defense.router)
app.include_router(autonomy.router)
app.include_router(maritime.router)
app.include_router(run_health.router)
app.include_router(purge.router)


@app.get("/metrics", include_in_schema=False)
def metrics(db: Session = Depends(get_db)):
    """Scraped by Prometheus on the internal network (nginx does not expose it)."""
    from .models import WebhookDelivery

    out = ["# TYPE redline_http_requests_total counter"]
    out += [f'redline_http_requests_total{{method="{m}",status="{st}"}} {n}' for (m, st), n in sorted(_REQS.items())]
    out.append("# TYPE redline_http_request_duration_seconds histogram")
    cum = 0
    for b, n in zip(_BUCKETS, _HIST, strict=False):
        cum += n
        out.append(f'redline_http_request_duration_seconds_bucket{{le="{b}"}} {cum}')
    out.append(f'redline_http_request_duration_seconds_bucket{{le="+Inf"}} {_LAT["count"]}')
    out.append(f"redline_http_request_duration_seconds_sum {_LAT['sum']:.6f}")
    out.append(f"redline_http_request_duration_seconds_count {_LAT['count']}")
    out.append("# TYPE redline_runs gauge")
    for st, n in db.execute(select(Run.status, func.count()).group_by(Run.status)):
        out.append(f'redline_runs{{status="{st}"}} {n}')
    out.append("# TYPE redline_webhook_deliveries gauge")
    for st, n in db.execute(select(WebhookDelivery.status, func.count()).group_by(WebhookDelivery.status)):
        out.append(f'redline_webhook_deliveries{{status="{st}"}} {n}')
    return Response("\n".join(out) + "\n", media_type="text/plain; version=0.0.4")
