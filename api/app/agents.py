"""Agents: the Analyst working on its own. A program lead saves an instruction and a trigger:

  run   - every new run of the program (by default only runs with findings or failed checks)
  daily - once a day at hour_utc, e.g. a morning brief of everything that needs attention

Each agent is its own read-only service account (same pattern as API keys), so it sees exactly its program. It runs
the same hardened tool loop as Ask AI on the org's chosen model (local, Claude or the org's own key): findings,
investigations, team context from connected sources, limit checks. The report (answer, tool trace, citations,
evidence charts) is stored and, if notify is on, posted through the program's webhooks (Slack / Mattermost / JSON).
"""

import logging
import os
import secrets
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import worker
from .access import _run
from .auth import Ctx, ctx
from .connections import _lead, _member, emit, enqueue_deliveries
from .db import SessionLocal, get_db
from .models import Agent, AgentRun, AuditLog, CheckResult, Org, Program, ProgramMember, Run, User

router = APIRouter()
log = logging.getLogger("redline.agents")
APP_URL = os.environ.get("PUBLIC_URL", "http://localhost:3000")


class AgentIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    instruction: str = Field(min_length=10, max_length=4000)
    trigger: Literal["run", "daily"] = "run"
    hour_utc: int = Field(6, ge=0, le=23)
    only_flagged: bool = True
    notify: bool = True


class AgentPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=100)
    instruction: str | None = Field(None, min_length=10, max_length=4000)
    hour_utc: int | None = Field(None, ge=0, le=23)
    only_flagged: bool | None = None
    notify: bool | None = None
    enabled: bool | None = None


def _out(a: Agent, last: AgentRun | None = None) -> dict:
    return {"id": a.id, "name": a.name, "instruction": a.instruction, "trigger": a.trigger, "hour_utc": a.hour_utc,
            "only_flagged": a.only_flagged, "notify": a.notify, "enabled": a.enabled, "created_at": a.created_at,
            "last": _run_out(last) if last else None}


def _run_out(r: AgentRun) -> dict:
    return {"id": r.id, "agent_id": r.agent_id, "run_id": r.run_id, "status": r.status, "reply": r.reply,
            "trace": r.trace or [], "citations": r.citations or [], "evidence": r.evidence or [],
            "provider": r.provider, "model": r.model, "error": r.error, "seconds": r.seconds,
            "created_at": r.created_at}


@router.get("/programs/{program_id}/agents")
def list_agents(program_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p, _ = _member(db, c, program_id)
    out = []
    for a in db.scalars(select(Agent).where(Agent.program_id == p.id).order_by(Agent.created_at)):
        last = db.scalar(select(AgentRun).where(AgentRun.agent_id == a.id).order_by(AgentRun.created_at.desc()))
        out.append(_out(a, last))
    return out


@router.post("/programs/{program_id}/agents", status_code=201)
def create_agent(program_id: uuid.UUID, body: AgentIn, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p = _lead(db, c, program_id)
    tag = secrets.token_hex(4)
    svc = User(org_id=c.org.id, sub=f"agent:{tag}", email=f"agent-{tag}@service.redline", name=f"Agent · {body.name}")
    db.add(svc)
    db.flush()
    db.add(ProgramMember(program_id=p.id, user_id=svc.id, role="analyst"))  # read-only, this program only
    a = Agent(org_id=c.org.id, program_id=p.id, user_id=svc.id, created_by=c.user.id, **body.model_dump())
    db.add(a)
    db.flush()
    c.audit(db, "agent.create", "agent", a.id, name=a.name, trigger=a.trigger)
    db.commit()
    return _out(a)


def _own(db, c, agent_id) -> Agent:
    a = db.scalar(select(Agent).where(Agent.id == agent_id, Agent.org_id == c.org.id))
    if a is None:
        raise HTTPException(404, "agent not found")
    return a


@router.patch("/agents/{agent_id}")
def update_agent(agent_id: uuid.UUID, body: AgentPatch, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    a = _own(db, c, agent_id)
    _lead(db, c, a.program_id)
    changes = body.model_dump(exclude_none=True)
    for k, v in changes.items():
        setattr(a, k, v)
    c.audit(db, "agent.update", "agent", a.id, **{k: v for k, v in changes.items() if k != "instruction"},
            instruction_changed="instruction" in changes)
    db.commit()
    return _out(a)


@router.delete("/agents/{agent_id}", status_code=204)
def delete_agent(agent_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    a = _own(db, c, agent_id)
    _lead(db, c, a.program_id)
    m = db.scalar(select(ProgramMember).where(ProgramMember.user_id == a.user_id))
    if m:
        db.delete(m)  # the service account keeps its audit history but loses all access
    db.delete(a)
    c.audit(db, "agent.delete", "agent", agent_id, name=a.name)
    db.commit()


class RunNowIn(BaseModel):
    run_id: uuid.UUID | None = None


@router.post("/agents/{agent_id}/run", status_code=202)
def run_now(agent_id: uuid.UUID, body: RunNowIn, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    a = _own(db, c, agent_id)
    _lead(db, c, a.program_id)
    if a.trigger == "run":
        if body.run_id is None:
            raise HTTPException(422, "pick the run this agent should review")
        r, _ = _run(db, c, body.run_id)
        if r.program_id != a.program_id:
            raise HTTPException(422, "that run is in another program")
    ar = AgentRun(agent_id=a.id, run_id=body.run_id if a.trigger == "run" else None)
    db.add(ar)
    db.flush()
    c.audit(db, "agent.run", "agent", a.id, agent_run=str(ar.id), run_id=str(body.run_id or ""))
    db.commit()
    worker.enqueue(ar.id, "run_agent")
    return _run_out(ar)


@router.get("/agents/{agent_id}/runs")
def agent_runs(agent_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    a = _own(db, c, agent_id)
    _member(db, c, a.program_id)
    return [_run_out(r) for r in db.scalars(select(AgentRun).where(AgentRun.agent_id == a.id)
                                            .order_by(AgentRun.created_at.desc()).limit(30))]


@router.get("/runs/{run_id}/agent-reports")
def run_reports(run_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    r, _ = _run(db, c, run_id)
    _member(db, c, r.program_id)
    rows = db.execute(select(AgentRun, Agent.name).join(Agent, Agent.id == AgentRun.agent_id)
                      .where(AgentRun.run_id == r.id).order_by(AgentRun.created_at.desc()).limit(20))
    return [{**_run_out(x), "agent": n} for x, n in rows]


# ---------- triggers + execution (worker) ----------

def _flagged(db: Session, run: Run) -> bool:
    h = (run.meta or {}).get("health") or {}
    if any(f.get("severity") in ("critical", "warning") for f in h.get("findings", [])):
        return True
    return db.scalar(select(CheckResult.id).where(CheckResult.run_id == run.id,
                                                  CheckResult.passed.is_(False)).limit(1)) is not None


def on_run_ready(db: Session, run: Run) -> list[uuid.UUID]:
    """Called by the worker after a run's checks and findings exist. Queues one report per matching run agent."""
    ids = []
    for a in db.scalars(select(Agent).where(Agent.program_id == run.program_id, Agent.enabled.is_(True),
                                            Agent.trigger == "run")):
        if a.only_flagged and not _flagged(db, run):
            continue
        ar = AgentRun(agent_id=a.id, run_id=run.id)
        db.add(ar)
        db.flush()
        ids.append(ar.id)
    return ids


def daily_tick(now: datetime | None = None) -> list[uuid.UUID]:
    """Hourly: queue each daily agent whose hour has come and that has not reported in the last 20 hours."""
    now = now or datetime.now(UTC)
    ids = []
    with SessionLocal() as db:
        for a in db.scalars(select(Agent).where(Agent.enabled.is_(True), Agent.trigger == "daily",
                                                Agent.hour_utc == now.hour)):
            recent = db.scalar(select(AgentRun.id).where(AgentRun.agent_id == a.id,
                                                         AgentRun.created_at >= now - timedelta(hours=20)).limit(1))
            if recent is None:
                ar = AgentRun(agent_id=a.id)
                db.add(ar)
                db.flush()
                ids.append(ar.id)
        db.commit()
    for i in ids:
        worker.enqueue(i, "run_agent")
    return ids


def _question(a: Agent, run: Run | None, program: Program) -> str:
    if run is not None:
        task = (f"New run to review: {run.name!r} (run_id {run.id}) in program {program.name!r}. "
                "Use investigate first, then whatever else you need.")
    else:
        task = (f"Daily review of program {program.name!r} (program_id {program.id}). Use daily_brief with hours 24 "
                "first, then investigate the worst runs.")
    return (f"{a.instruction}\n\n{task}\nAnswer in short bullets: verdict (problem / no problem), the evidence "
            "(run, channel, time, value vs limit or vs its history), the likely cause and what the team already said "
            "about it (team_context, cite the link), and what to check next. Never guess: say what the data does "
            "not show.")


def run_agent(agent_run_id: uuid.UUID) -> None:
    from . import analyst

    agent_run_id = uuid.UUID(str(agent_run_id))
    with SessionLocal() as db:
        ar = db.get(AgentRun, agent_run_id)
        if ar is None or ar.status not in ("queued", "failed"):
            return
        a = db.get(Agent, ar.agent_id)
        run = db.get(Run, ar.run_id) if ar.run_id else None
        program = db.get(Program, a.program_id)
        ar.status, ar.error = "running", ""
        db.commit()
        c = Ctx(user=db.get(User, a.user_id), org=db.get(Org, a.org_id), roles={"analyst"}, ip="agent")
        t = time.monotonic()
        try:
            res = analyst._execute_turn(c=c, db=db, session_id=None, question=_question(a, run, program),
                                        prior_msgs=None, program_id=a.program_id, run_id=run.id if run else None)
        except HTTPException as e:
            db.rollback()
            ar = db.get(AgentRun, agent_run_id)
            ar.status, ar.error, ar.seconds = "failed", str(e.detail)[:1000], round(time.monotonic() - t, 1)
            db.commit()
            return
        ar = db.get(AgentRun, agent_run_id)
        ar.status, ar.reply, ar.trace, ar.citations = "done", res["reply"], res["trace"], res["citations"]
        ar.evidence, ar.provider, ar.model = res["evidence"], res["provider"], res["model"] or ""
        ar.seconds = round(time.monotonic() - t, 1)
        db.add(AuditLog(org_id=a.org_id, actor_sub=c.user.sub, actor_email=c.user.email, action="agent.report",
                        target_type="agent", target_id=str(a.id), ip="agent",
                        detail={"agent_run": str(ar.id), "run_id": str(ar.run_id or ""), "provider": ar.provider}))
        ids = []
        if a.notify:
            url = f"{APP_URL}/#/runs/{run.id}" if run else f"{APP_URL}/#/programs/{program.id}/agents"
            ids = emit(db, a.program_id, "agent.report", {"agent": a.name, "run_id": str(run.id) if run else None,
                                                          "run_name": run.name if run else None, "url": url,
                                                          "report": ar.reply[:3000]})
        db.commit()
        enqueue_deliveries(ids)
