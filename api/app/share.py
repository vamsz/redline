"""Share Portal (P5): vendor ↔ government controlled sharing.

A program lead grants one run to a person (email) or a whole external org, limited to named channels and a time
window, with an expiry; revocable at any time. Grantees see only what the grant allows, every view / data query /
export is written to the *owner's* audit log (who, what, when, IP), and exports carry a watermark naming the grantee
and the grant, so a leaked file traces back to its grant."""

import csv
import io
import uuid
from datetime import UTC, datetime, timedelta

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, EmailStr, Field, model_validator
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import security, storage

try:
    import redline_native as _rs  # api/native: CSV rows ~10x faster, same bytes
except ImportError:
    _rs = None
from .access import _program, _run, _utc_start, series_response
from .auth import Ctx, ctx
from .db import get_db
from .models import AuditLog, Channel, Org, Run, Share, User

router = APIRouter()
SHARE_ROLES = {"program_lead"}  # CLAUDE.md: program leads (and org admins) own sharing grants
MAX_EXPORT_ROWS = 2_000_000


class ShareIn(BaseModel):
    grantee_email: EmailStr | None = None
    grantee_org: str | None = Field(None, pattern=r"^[a-z0-9][a-z0-9-]{0,99}$")
    channels: list[str] = Field(min_length=1, max_length=200)
    t0_s: float | None = Field(None, ge=0)
    t1_s: float | None = Field(None, ge=0)
    expires_in_days: int = Field(30, ge=1, le=365)
    note: str = Field("", max_length=2000)

    @model_validator(mode="after")
    def _one_grantee(self):
        if (self.grantee_email is None) == (self.grantee_org is None):
            raise ValueError("share with exactly one of: grantee_email, grantee_org")
        if self.t0_s is not None and self.t1_s is not None and self.t1_s <= self.t0_s:
            raise ValueError("time window: t1_s must be after t0_s")
        return self


def status(s: Share, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    exp = s.expires_at if s.expires_at.tzinfo else s.expires_at.replace(tzinfo=UTC)
    return "revoked" if s.revoked_at else "expired" if exp <= now else "active"


def _out(s: Share, run_name: str = "") -> dict:
    return {
        "id": s.id,
        "run_id": s.run_id,
        "run": run_name,
        "program_id": s.program_id,
        "grantee_email": s.grantee_email,
        "grantee_org": s.grantee_org,
        "channels": s.channels,
        "t0_s": s.t0_s,
        "t1_s": s.t1_s,
        "note": s.note,
        "expires_at": s.expires_at,
        "revoked_at": s.revoked_at,
        "access_count": s.access_count,
        "status": status(s),
        "created_at": s.created_at,
    }


def _lead(c: Ctx, role: str | None):
    if "org_admin" not in c.roles and role not in SHARE_ROLES:
        raise HTTPException(403, "only program leads can share data outside the program")


# ---------- owner side ----------


@router.post("/runs/{run_id}/shares", status_code=201)
def create_share(run_id: uuid.UUID, body: ShareIn, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    r, role = _run(db, c, run_id)
    _lead(c, role)
    if r.status != "ready":
        raise HTTPException(409, "only finished runs can be shared")
    have = set(db.scalars(select(Channel.name).where(Channel.run_id == r.id, Channel.name.in_(body.channels))))
    if missing := sorted(set(body.channels) - have):
        raise HTTPException(422, f"not in this run: {', '.join(missing[:5])}")
    s = Share(
        org_id=c.org.id,
        program_id=r.program_id,
        run_id=r.id,
        grantee_email=str(body.grantee_email).lower() if body.grantee_email else None,
        grantee_org=body.grantee_org,
        channels=sorted(have),
        t0_s=body.t0_s,
        t1_s=body.t1_s,
        note=body.note,
        expires_at=datetime.now(UTC) + timedelta(days=body.expires_in_days),
        created_by=c.user.id,
    )
    db.add(s)
    db.flush()
    c.audit(
        db,
        "share.create",
        "share",
        s.id,
        run=str(r.id),
        grantee=s.grantee_email or f"org:{s.grantee_org}",
        channels=len(s.channels),
        window=[s.t0_s, s.t1_s],
        expires=s.expires_at.isoformat(),
    )
    db.commit()
    return _out(s, r.name)


@router.get("/programs/{program_id}/shares")
def list_shares(program_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p, role = _program(db, c, program_id)
    _lead(c, role)
    rows = db.execute(
        select(Share, Run.name)
        .join(Run, Run.id == Share.run_id)
        .where(Share.program_id == p.id)
        .order_by(Share.created_at.desc())
    ).all()
    return [_out(s, name) for s, name in rows]


@router.get("/shares/{share_id}/access")
def share_access_log(share_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    """Who opened / queried / exported this grant (from the owner's append-only audit log)."""
    s = db.scalar(select(Share).where(Share.id == share_id, Share.org_id == c.org.id))
    if s is None:
        raise HTTPException(404, "share not found")
    _lead(c, _program(db, c, s.program_id)[1])
    q = (
        select(AuditLog)
        .where(AuditLog.org_id == c.org.id, AuditLog.target_type == "share", AuditLog.target_id == str(s.id))
        .order_by(AuditLog.at.desc())
        .limit(500)
    )
    return [
        {"at": a.at, "who": a.actor_email, "action": a.action, "ip": a.ip, "detail": a.detail} for a in db.scalars(q)
    ]


@router.post("/shares/{share_id}/revoke")
def revoke(share_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    s = db.scalar(select(Share).where(Share.id == share_id, Share.org_id == c.org.id))
    if s is None:
        raise HTTPException(404, "share not found")
    _lead(c, _program(db, c, s.program_id)[1])
    if s.revoked_at is None:
        s.revoked_at = datetime.now(UTC)
        c.audit(db, "share.revoke", "share", s.id)
        db.commit()
    return _out(s)


# ---------- grantee side ----------


def _mine(c: Ctx):
    return or_(Share.grantee_email == c.user.email.lower(), Share.grantee_org == c.org.slug)


def _grant(db: Session, c: Ctx, share_id: uuid.UUID, request: Request, action: str, **detail) -> tuple[Share, Run]:
    """The grant if it's this caller's and still active; every use lands in the owner's audit log."""
    s = db.scalar(select(Share).where(Share.id == share_id, _mine(c)))
    if s is None:
        raise HTTPException(404, "share not found")
    st = status(s)
    if st != "active":
        raise HTTPException(410, f"this share is {st}")
    r = db.get(Run, s.run_id)
    s.access_count += 1
    db.add(
        AuditLog(
            org_id=s.org_id,
            actor_sub=c.user.sub,
            actor_email=c.user.email,
            action=action,
            target_type="share",
            target_id=str(s.id),
            ip=request.client.host if request.client else "",
            detail={"grantee_org": c.org.slug, **detail},
        )
    )
    db.commit()
    return s, r


def _window(s: Share, r: Run) -> tuple[float, float]:
    dur = (r.t_end_ns - r.t_start_ns) / 1e9 if r.t_start_ns is not None else 0.0
    return (s.t0_s or 0.0, min(dur, s.t1_s) if s.t1_s is not None else dur)


def _watermark(s: Share, c: Ctx) -> str:
    return f"Shared to {c.user.email} ({c.org.slug}) · grant {str(s.id)[:8]}"


@router.get("/shared")
def shared_with_me(c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    rows = db.execute(
        select(Share, Run.name, Org.slug)
        .join(Run, Run.id == Share.run_id)
        .join(Org, Org.id == Share.org_id)
        .where(_mine(c))
        .order_by(Share.created_at.desc())
    ).all()
    return [{**_out(s, name), "owner_org": owner} for s, name, owner in rows if status(s) == "active"]


@router.get("/shared/{share_id}")
def shared_run(share_id: uuid.UUID, request: Request, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    s, r = _grant(db, c, share_id, request, "share.view")
    chans = db.scalars(
        select(Channel).where(Channel.run_id == r.id, Channel.name.in_(s.channels)).order_by(Channel.name)
    )
    w0, w1 = _window(s, r)
    owner = db.get(Org, s.org_id)
    shared_by = db.get(User, s.created_by)
    return {
        "share": _out(s, r.name),
        "owner_org": owner.slug if owner else "",
        "shared_by": shared_by.email if shared_by else "",
        "run": {"name": r.name, "sha256": r.sha256, "started_at_utc": _utc_start(r), "window": [w0, w1]},
        "channels": [{"id": ch.id, "name": ch.name, "unit": ch.unit} for ch in chans],
        "watermark": _watermark(s, c),
    }


def _allowed(db: Session, s: Share, r: Run, ids: str) -> list[Channel]:
    try:
        want = [uuid.UUID(x) for x in ids.split(",") if x][:20]
    except ValueError:
        raise HTTPException(422, "channels must be comma-separated UUIDs") from None
    chans = list(db.scalars(select(Channel).where(Channel.run_id == r.id, Channel.id.in_(want))))
    if not want or len(chans) != len(want) or any(ch.name not in s.channels for ch in chans):
        raise HTTPException(403, "channel not covered by this share")
    return chans


@router.get("/shared/{share_id}/data")
def shared_data(
    share_id: uuid.UUID,
    channels: str,
    request: Request,
    t0: float | None = None,
    t1: float | None = None,
    max_points: int = Query(2000, ge=10, le=20000),
    c: Ctx = Depends(ctx),
    db: Session = Depends(get_db),
):
    s, r = _grant(db, c, share_id, request, "share.data", channels=channels[:300])
    chans = _allowed(db, s, r, channels)
    w0, w1 = _window(s, r)
    a, b = max(w0, t0 if t0 is not None else w0), min(w1, t1 if t1 is not None else w1)  # never outside the grant
    if b <= a:
        return {"t0": a, "t1": a, "channels": {}}
    data = storage.downsample(
        r.id, [ch.id for ch in chans], r.t_start_ns + int(a * 1e9), r.t_start_ns + int(b * 1e9), max_points
    )
    return series_response(request, a, b, r.t_start_ns, data)


def _num(s: str) -> str:
    """sanitize_csv_cell for a number we formatted: '-' is the only formula prefix repr / :.9f can produce."""
    return "'" + s if s[0] == "-" else s


@router.get("/shared/{share_id}/export.csv")
def shared_export(
    share_id: uuid.UUID, channels: str, request: Request, c: Ctx = Depends(ctx), db: Session = Depends(get_db)
):
    """Full-resolution samples inside the grant, long format, with a watermark header naming grantee + grant."""
    s, r = _grant(db, c, share_id, request, "share.export", channels=channels[:300])
    chans = _allowed(db, s, r, channels)
    w0, w1 = _window(s, r)
    buf = io.StringIO()
    safe_run = r.name.replace("\r", " ").replace("\n", " ")
    buf.write(f"# CONTROLLED DATA · {_watermark(s, c)} · exported {datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}\n")
    buf.write(f"# source {safe_run} sha256 {r.sha256} · window {w0:.3f}-{w1:.3f} s · do not redistribute\n")
    w = csv.writer(buf)
    w.writerow(["t_s", "channel", "unit", "value"])
    rows, parts = 0, []
    for ch in chans:
        if rows >= MAX_EXPORT_ROWS:
            break
        t_ns, v = storage.fetch_channel(r.id, ch.id)
        t = (np.asarray(t_ns) - r.t_start_ns) / 1e9
        keep = (t >= w0) & (t <= w1)
        t, v = t[keep][:MAX_EXPORT_ROWS - rows], np.asarray(v)[keep][:MAX_EXPORT_ROWS - rows]
        # name/unit cells rendered once; rows in Rust (redline_native) or one f-string each: same bytes as csv.writer
        mid = io.StringIO()
        csv.writer(mid).writerow(["", security.sanitize_csv_cell(ch.name), security.sanitize_csv_cell(ch.unit), ""])
        mid = mid.getvalue()[:-2]
        if _rs:
            parts.append(_rs.csv_rows(np.ascontiguousarray(t, "<f8"), np.ascontiguousarray(v, "<f8"), mid.encode()))
        else:
            parts.append("".join([f"{_num(f'{a:.9f}')}{mid}{_num(repr(b))}\r\n"
                                  for a, b in zip(t.tolist(), v.tolist(), strict=True)]).encode())
        rows += len(t)
    fname = security.safe_filename(f"{r.name}-share-{str(s.id)[:8]}", "share") + ".csv"
    return Response(
        buf.getvalue().encode() + b"".join(parts),
        media_type="text/csv",
        headers={"content-disposition": f'attachment; filename="{fname}"'},
    )
