"""Program Tracker (P6): milestones, risks, and test-campaign progress computed from the program's own data.

Progress is never typed in: test points planned / flown (a run was checked against them) / closed come from the
test plans and check results, requirement coverage from the verification matrix, open findings and weekly test
activity from runs. A milestone can be gated on a test plan: it completes itself when every point in it closes."""

import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .auth import Ctx, ctx
from .db import get_db
from .models import CheckResult, Finding, Milestone, Risk, Run, TestPlan, TestPoint
from .rangetest import _can_plan, _member
from .verification import matrix

router = APIRouter()


def _aware(d: datetime | None) -> datetime | None:
    return d if d is None or d.tzinfo else d.replace(tzinfo=UTC)


def progress(db: Session, program_id: uuid.UUID) -> dict:
    plans = list(db.scalars(select(TestPlan).where(TestPlan.program_id == program_id).order_by(TestPlan.created_at)))
    pts = list(db.scalars(select(TestPoint).where(TestPoint.plan_id.in_([p.id for p in plans]))))
    flown = set(
        db.scalars(
            select(CheckResult.test_point_id)
            .where(CheckResult.test_point_id.in_([t.id for t in pts]), CheckResult.passed.is_not(None))
            .distinct()
        )
    )
    per_plan = []
    for p in plans:
        mine = [t for t in pts if t.plan_id == p.id]
        per_plan.append(
            {
                "id": p.id,
                "name": p.name,
                "planned": len(mine),
                "flown": sum(t.id in flown or t.status == "closed" for t in mine),
                "closed": sum(t.status == "closed" for t in mine),
            }
        )
    m = matrix(db, program_id)
    req = {"total": 0, "verified": 0, "failed": 0, "in_progress": 0, "not_covered": 0}
    for s in m["summary"].values():
        for k in req:
            req[k] += s[k]
    findings = dict(
        db.execute(
            select(Finding.severity, func.count())
            .where(Finding.program_id == program_id, Finding.status == "open")
            .group_by(Finding.severity)
        ).all()
    )
    since = datetime.now(UTC) - timedelta(weeks=12)
    created = [
        _aware(c)
        for c in db.scalars(select(Run.created_at).where(Run.program_id == program_id, Run.created_at >= since))
    ]
    today = datetime.now(UTC).date()  # run times are UTC: weeks must be too (local date broke Monday mornings in IST)
    monday = today - timedelta(days=today.weekday())
    weeks = [monday - timedelta(weeks=k) for k in range(11, -1, -1)]
    weekly = [sum(w <= c.date() < w + timedelta(days=7) for c in created) for w in weeks]
    return {
        "points": {
            "planned": len(pts),
            "flown": sum(x["flown"] for x in per_plan),
            "closed": sum(x["closed"] for x in per_plan),
        },
        "plans": per_plan,
        "requirements": req,
        "open_findings": findings,
        "runs": {
            "total": db.scalar(select(func.count()).select_from(Run).where(Run.program_id == program_id)),
            "weekly": [{"week": w.isoformat(), "runs": n} for w, n in zip(weeks, weekly, strict=True)],
        },
    }


def _ms_out(m: Milestone, plans: dict) -> dict:
    gate = plans.get(m.plan_id) if m.plan_id else None
    done = _aware(m.done_at)
    met = bool(gate and gate["planned"] and gate["closed"] == gate["planned"])  # gated plan fully closed
    due = _aware(m.due)
    status = "done" if done or met else "overdue" if due < datetime.now(UTC) else "planned"
    return {
        "id": m.id,
        "name": m.name,
        "due": due,
        "done_at": done,
        "status": status,
        "note": m.note,
        "plan": {"id": gate["id"], "name": gate["name"], "planned": gate["planned"], "closed": gate["closed"]}
        if gate
        else None,
    }


def _risk_out(r: Risk) -> dict:
    score = r.likelihood * r.impact
    return {
        "id": r.id,
        "title": r.title,
        "likelihood": r.likelihood,
        "impact": r.impact,
        "score": score,
        "level": "high" if score >= 15 else "medium" if score >= 8 else "low",
        "status": r.status,
        "mitigation": r.mitigation,
        "owner": r.owner,
        "updated_at": r.updated_at,
    }


@router.get("/programs/{program_id}/tracker")
def tracker(program_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p, _ = _member(db, c, program_id)
    prog = progress(db, p.id)
    plans = {x["id"]: x for x in prog["plans"]}
    ms = db.scalars(select(Milestone).where(Milestone.program_id == p.id).order_by(Milestone.due))
    risks = db.scalars(select(Risk).where(Risk.program_id == p.id))
    return {
        "progress": prog,
        "milestones": [_ms_out(m, plans) for m in ms],
        "risks": sorted((_risk_out(r) for r in risks), key=lambda r: (r["status"] == "closed", -r["score"])),
    }


class MilestoneIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    due: date
    plan_id: uuid.UUID | None = None
    note: str = Field("", max_length=5000)


class MilestonePatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    due: date | None = None
    done: bool | None = None
    note: str | None = Field(None, max_length=5000)


@router.post("/programs/{program_id}/milestones", status_code=201)
def add_milestone(program_id: uuid.UUID, body: MilestoneIn, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p, role = _member(db, c, program_id)
    _can_plan(c, role)
    if (
        body.plan_id
        and db.scalar(select(TestPlan.id).where(TestPlan.id == body.plan_id, TestPlan.program_id == p.id)) is None
    ):
        raise HTTPException(404, "test plan not found in this program")
    m = Milestone(
        org_id=c.org.id,
        program_id=p.id,
        name=body.name,
        plan_id=body.plan_id,
        note=body.note,
        due=datetime.combine(body.due, time(23, 59), UTC),
        created_by=c.user.id,
    )
    db.add(m)
    db.flush()
    c.audit(db, "milestone.create", "milestone", m.id, name=m.name, due=body.due.isoformat())
    db.commit()
    return _ms_out(m, {x["id"]: x for x in progress(db, p.id)["plans"]})


@router.patch("/milestones/{milestone_id}")
def patch_milestone(
    milestone_id: uuid.UUID, body: MilestonePatch, c: Ctx = Depends(ctx), db: Session = Depends(get_db)
):
    m = db.scalar(select(Milestone).where(Milestone.id == milestone_id, Milestone.org_id == c.org.id))
    if m is None:
        raise HTTPException(404, "milestone not found")
    p, role = _member(db, c, m.program_id)
    _can_plan(c, role)
    ch = body.model_dump(exclude_unset=True)
    if "name" in ch:
        m.name = ch["name"]
    if "note" in ch:
        m.note = ch["note"]
    if ch.get("due"):
        m.due = datetime.combine(ch["due"], time(23, 59), UTC)
    if "done" in ch:
        m.done_at = datetime.now(UTC) if ch["done"] else None
    c.audit(db, "milestone.update", "milestone", m.id, **{k: str(v) for k, v in ch.items()})
    db.commit()
    return _ms_out(m, {x["id"]: x for x in progress(db, p.id)["plans"]})


class RiskIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    likelihood: int = Field(ge=1, le=5)
    impact: int = Field(ge=1, le=5)
    mitigation: str = Field("", max_length=5000)
    owner: str = Field("", max_length=320)


class RiskPatch(BaseModel):
    likelihood: int | None = Field(None, ge=1, le=5)
    impact: int | None = Field(None, ge=1, le=5)
    status: Literal["open", "mitigating", "closed"] | None = None
    mitigation: str | None = Field(None, max_length=5000)
    owner: str | None = Field(None, max_length=320)


@router.post("/programs/{program_id}/risks", status_code=201)
def add_risk(program_id: uuid.UUID, body: RiskIn, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p, role = _member(db, c, program_id)
    _can_plan(c, role)
    r = Risk(org_id=c.org.id, program_id=p.id, created_by=c.user.id, **body.model_dump())
    db.add(r)
    db.flush()
    c.audit(db, "risk.create", "risk", r.id, title=r.title, score=r.likelihood * r.impact)
    db.commit()
    return _risk_out(r)


@router.patch("/risks/{risk_id}")
def patch_risk(risk_id: uuid.UUID, body: RiskPatch, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    r = db.scalar(select(Risk).where(Risk.id == risk_id, Risk.org_id == c.org.id))
    if r is None:
        raise HTTPException(404, "risk not found")
    _, role = _member(db, c, r.program_id)
    _can_plan(c, role)
    ch = body.model_dump(exclude_unset=True)
    for k, v in ch.items():
        setattr(r, k, v)
    r.updated_at = datetime.now(UTC)
    c.audit(db, "risk.update", "risk", r.id, **{k: str(v) for k, v in ch.items()})
    db.commit()
    return _risk_out(r)
