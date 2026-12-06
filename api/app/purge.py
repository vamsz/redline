"""Org admins delete a program or a run: its database rows, samples and raw files. The only way data leaves REDline;
every delete is in the (append-only) audit log. Rows that belong to the deleted thing are found by walking the foreign
keys, so a table added later is covered without touching this file."""
import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import Session

from . import storage
from .access import _program, _run
from .auth import Ctx, ctx
from .db import Base, get_db
from .models import Program, Run

router = APIRouter()
log = logging.getLogger(__name__)
NEVER = {"audit_log", "orgs", "users"}  # never deleted through a program or run


def _admin(c: Ctx):
    if "org_admin" not in c.roles:
        raise HTTPException(403, "only an org admin can delete data")


def _purge(db: Session, c: Ctx, root, ids: list[uuid.UUID]) -> dict:
    """Delete `ids` of table `root` and every row that cannot outlive them (NOT NULL or ON DELETE CASCADE foreign
    key); nullable plain links are cleared instead (a finding in another program keeps its text). DB first, then
    storage: a storage failure leaves unused files, never a run whose data is gone."""
    tables = [t for t in Base.metadata.sorted_tables if t.name not in NEVER]  # parents before children
    doomed = {root.name: root.c.id.in_(ids)}
    clear = []
    for t in tables:
        if t.name == root.name:
            continue
        conds = []
        for fk in t.foreign_keys:
            parent = fk.column.table
            if parent.name not in doomed:
                continue
            ref = fk.parent.in_(select(fk.column).where(doomed[parent.name]))
            if fk.parent.nullable and fk.ondelete != "CASCADE":
                clear.append((t, fk.parent, ref))
            else:
                conds.append(ref)
        if conds:
            doomed[t.name] = or_(*conds)
    runs = Run.__table__
    gone = db.execute(select(runs.c.id, runs.c.org_id, runs.c.program_id, runs.c.object_key, runs.c.dbc_key)
                      .where(doomed["runs"])).all() if "runs" in doomed else []
    for t, col, ref in clear:
        db.execute(update(t).where(ref).values({col.name: None}))
    counts = {}
    for t in reversed(tables):  # children first, while their parents still exist for the subqueries
        if t.name in doomed:
            counts[t.name] = db.execute(delete(t).where(doomed[t.name])).rowcount
    db.flush()
    keys = {k for r in gone for k in (r.object_key, r.dbc_key) if k}
    keys -= set(db.scalars(select(Run.object_key).where(Run.object_key.in_(keys))))  # still used by another run
    return {"counts": {k: v for k, v in counts.items() if v}, "runs": [r.id for r in gone], "keys": sorted(keys),
            "prefixes": sorted({f"{r.org_id}/{r.program_id}/{r.id}/" for r in gone})}


def _storage(plan: dict) -> int:
    from .health import _feature_key

    try:
        return storage.purge_runs(plan["runs"], plan["keys"], plan["prefixes"], [_feature_key(r) for r in plan["runs"]])
    except Exception:  # rows are already gone; leftover files are only wasted space. Logged for an operator sweep.
        log.exception("storage cleanup failed for %d runs", len(plan["runs"]))
        return -1


@router.delete("/runs/{run_id}")
def delete_run(run_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    _admin(c)
    r, _ = _run(db, c, run_id)
    if r.status == "live":
        raise HTTPException(409, "stop the live feed before deleting it")
    plan = _purge(db, c, Run.__table__, [r.id])
    c.audit(db, "run.delete", "run", r.id, name=r.name, program_id=str(r.program_id), sha256=r.sha256,
            rows=plan["counts"])
    db.commit()
    return {"deleted": plan["counts"], "raw_objects": _storage(plan)}


@router.delete("/programs/{program_id}")
def delete_program(program_id: uuid.UUID, confirm: str = Query(..., description="the program's exact name"),
                   c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    _admin(c)
    p, _ = _program(db, c, program_id)
    if confirm != p.name:
        raise HTTPException(422, "type the program's exact name to confirm")
    if db.scalar(select(Run.id).where(Run.program_id == p.id, Run.status == "live").limit(1)):
        raise HTTPException(409, "stop the program's live feeds before deleting it")
    plan = _purge(db, c, Program.__table__, [p.id])
    c.audit(db, "program.delete", "program", p.id, name=p.name, runs=len(plan["runs"]), rows=plan["counts"])
    db.commit()
    return {"deleted": plan["counts"], "runs": len(plan["runs"]), "raw_objects": _storage(plan)}
