"""Shared access rules: org scoping, program membership, role checks. Deny by default."""

import json
import uuid
from datetime import UTC, datetime

import numpy as np
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from .auth import Ctx
from .models import Program, ProgramMember, Run

WRITE_ROLES = {"program_lead", "test_engineer"}
SERIES_TYPE = "application/x-redline-series"


def series_response(request: Request, t0: float, t1: float, start_ns: int, data: dict) -> Response:
    """Plot data (storage.downsample output; t in s from start_ns) as JSON, or binary when the client asks for it.

    Python formats each float for JSON one at a time: 6 of the ~10 ms API CPU per plot query (it caps how many
    people can zoom at once). Binary: little-endian u32 header length, JSON header {t0, t1, channels: [[id, n]...]}
    space-padded to a multiple of 8 bytes, then per channel n float64 t, n min, n max (web/src/auth.ts decodes it)."""
    rel = {k: (np.asarray(d["t_ns"], dtype=np.int64) - start_ns) / 1e9 for k, d in data.items()}
    if SERIES_TYPE not in request.headers.get("accept", ""):
        # JSONResponse directly: plain floats only, so FastAPI's per-element encoder (~10 ms per plot) is not needed
        return JSONResponse({"t0": t0, "t1": t1, "channels": {
            k: {"t": rel[k].tolist(), "min": d["min"], "max": d["max"]} for k, d in data.items()}})
    head = json.dumps({"t0": t0, "t1": t1, "channels": [[k, len(d["t_ns"])] for k, d in data.items()]}).encode()
    head += b" " * (-(4 + len(head)) % 8)
    body = [len(head).to_bytes(4, "little"), head]
    for k, d in data.items():
        body += [rel[k].astype("<f8").tobytes(), np.asarray(d["min"], "<f8").tobytes(),
                 np.asarray(d["max"], "<f8").tobytes()]
    return Response(b"".join(body), media_type=SERIES_TYPE)


def _program(db: Session, c: Ctx, program_id: uuid.UUID) -> tuple[Program, str | None]:
    """Program in caller's org + caller's member role. 404 if no access (don't leak existence)."""
    p = db.scalar(select(Program).where(Program.id == program_id, Program.org_id == c.org.id))
    if p is None:
        raise HTTPException(404, "program not found")
    role = db.scalar(select(ProgramMember.role).where(ProgramMember.program_id == p.id,
                                                      ProgramMember.user_id == c.user.id))
    if role is None and "org_admin" not in c.roles:
        raise HTTPException(404, "program not found")
    return p, role


def _run(db: Session, c: Ctx, run_id: uuid.UUID) -> tuple[Run, str | None]:
    r = db.scalar(select(Run).where(Run.id == run_id, Run.org_id == c.org.id))
    if r is None:
        raise HTTPException(404, "run not found")
    _, role = _program(db, c, r.program_id)
    _deny_external(c, role)
    return r, role


def _deny_external(c: Ctx, role: str | None):
    # External viewers never read program data directly; only what a Share grant gives them (share.py, /shared/*).
    if role == "external_viewer" and "org_admin" not in c.roles:
        raise HTTPException(403, "external viewers can only see explicitly shared datasets")


def _deny_external_org(c: Ctx):
    """Org-wide reads (assets, fleet, vessel records): external viewers only ever see what a Share grant gives them."""
    if not (c.roles - {"external_viewer"}):
        raise HTTPException(403, "external viewers can only see explicitly shared datasets")


def _can_write(c: Ctx, role: str | None):
    if "org_admin" not in c.roles and role not in WRITE_ROLES:
        raise HTTPException(403, "only program leads and test engineers can upload or re-parse")


def _run_out(r: Run, duplicate: bool = False):
    dur = (r.t_end_ns - r.t_start_ns) / 1e9 if r.t_start_ns is not None else None
    return {"id": r.id, "program_id": r.program_id, "name": r.name, "status": r.status, "error": r.error,
            "filename": r.filename, "format": r.format, "sha256": r.sha256, "size_bytes": r.size_bytes,
            "duration_s": dur, "sample_count": r.sample_count, "created_at": r.created_at, "duplicate": duplicate,
            "asset_id": r.asset_id, "tags": r.tags or [], "notes": r.notes or "",
            "started_at_utc": _utc_start(r)}


def _readable_programs(db: Session, c: Ctx) -> list[uuid.UUID]:
    """Programs whose data the caller may read: all in org for admins, else memberships (not external viewers)."""
    q = select(Program.id).where(Program.org_id == c.org.id)
    if "org_admin" not in c.roles:
        q = q.join(ProgramMember, ProgramMember.program_id == Program.id).where(
            ProgramMember.user_id == c.user.id, ProgramMember.role != "external_viewer")
    return list(db.scalars(q))


def _utc_start(r: Run) -> str | None:
    off = (r.meta or {}).get("utc_offset_ns")
    if off is None or r.t_start_ns is None:
        return None
    return datetime.fromtimestamp((r.t_start_ns + off) / 1e9, UTC).isoformat()
