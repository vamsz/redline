"""Investigations for the AI analyst (Ask AI): everything an expert would pull together before writing up a problem.

  trends        - which learned features of this asset have been drifting run after run (catch wear before failure)
  what_changed  - firmware / hardware / parameter changes vs the previous run, and whether a changed value was ever
                  flown in a run the engine found clean (config risk)
  similar_cases - earlier runs whose findings broke the same channels, with what engineers recorded (findings,
                  comments, FRACAS root cause / corrective action): the organisation's memory
  investigate   - all of the above + run health in one bundle, so the model reasons over one piece of evidence
All data-driven: no fault catalogue; past cases are this organisation's own records.
"""

import math
from datetime import UTC, datetime

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config, learned, storage
from .access import _readable_programs
from .models import Finding, FindingComment, FracasReport, Run


def _peers(db: Session, run: Run, limit: int = 30) -> list[Run]:
    """Runs of the same asset (else same program + format), oldest first, ending with this run."""
    q = select(Run).where(Run.status == "ready", Run.created_at <= run.created_at, Run.org_id == run.org_id)
    q = q.where(Run.asset_id == run.asset_id) if run.asset_id else q.where(
        Run.program_id == run.program_id, Run.format == run.format)
    return list(reversed(list(db.scalars(q.order_by(Run.created_at.desc()).limit(limit)))))


def trends(db: Session, run: Run) -> dict:
    """Features whose per-run median moves the same way run after run and now sits beyond the early runs."""
    peers = _peers(db, run)
    feats = []
    for r in peers:
        data = storage.get_derived(f"features/{r.id}.npz")
        if data:
            feats.append((r, learned.from_bytes(data)))
    if len(feats) < 6:
        return {"runs": len(feats), "needs": 6, "trends": []}
    return {"runs": len(feats), "run_names": [f[0].name for f in feats],
            "trends": trend_of([f[1] for f in feats])}


def trend_of(runs: list[tuple[list[str], np.ndarray]], early: int = 3) -> list[dict]:
    """Runs oldest first. The normal is learned from the first `early` runs; each later run's typical deviation from
    it (median residual / healthy yardstick, per feature) is followed run by run. A channel drifting away from its
    own healthy self run after run - and now beyond the healthy yardstick - is wear before it is a failure."""
    if len(runs) < early + 3:
        return []
    prep = learned.prepare(runs[:early])
    model = prep["model"]
    S = np.array([prep["scale"].get(c, np.inf) for c in model["cols"]])
    dev = np.array([np.median(np.abs(learned.resid(model, r)) / S, 0) for r in runs[early:]])  # later runs x feats
    rank = np.arange(len(dev))
    out: dict[str, dict] = {}
    for j, c in enumerate(model["cols"]):
        y = dev[:, j]
        if not np.isfinite(y).all() or np.ptp(y) == 0 or y[-1] <= 1:
            continue
        rho = float(np.corrcoef(rank, np.argsort(np.argsort(y)))[0, 1])
        ch = learned.channel_of(c)
        if rho >= 0.8 and (ch not in out or y[-1] > out[ch]["latest_x_normal"]):
            out[ch] = {"channel": ch, "feature": c, "monotonic": round(rho, 2), "runs": len(y),
                       "first_x_normal": round(float(y[0]), 2), "latest_x_normal": round(float(y[-1]), 2)}
    return sorted(out.values(), key=lambda x: -x["latest_x_normal"])[:15]


def what_changed(db: Session, run: Run) -> dict:
    """Config diff vs the previous run of the same vehicle, plus: values never flown before in a clean run."""
    prev = config.previous_run(db, run)
    this = config.config_of(run)
    out: dict = {"previous": None, "identity": [], "changed": [], "never_clean": []}
    if prev is not None:
        d = config.diff(this, config.config_of(prev))
        out.update(previous={"run_id": str(prev.id), "run": prev.name}, identity=d["identity"],
                   changed=d["changed"][:50], only_this=d["only_this"][:20])
    clean = [r for r in _peers(db, run)[:-1]
             if not ((r.meta or {}).get("health") or {}).get("learned", {}).get("flagged")]
    pa = this["parameters"]
    if pa and clean:
        seen: dict[str, set] = {}
        for r in clean:
            for k, v in ((r.meta or {}).get("parameters") or {}).items():
                seen.setdefault(k, set()).add(v)
        out["never_clean"] = [{"name": k, "value": v, "clean_values": sorted(seen[k], key=str)[:5]}
                              for k, v in pa.items() if k in seen and v not in seen[k]][:30]
        out["clean_runs_compared"] = len(clean)
    return out


def _signature(run: Run) -> list[set[str]]:
    h = (run.meta or {}).get("health") or {}
    return [set(f.get("channels") or [f.get("channel")]) for f in h.get("findings", [])
            if f.get("kind") in ("learned", "transient", "incident", "stuck", "dropout", "disagree")
            and f.get("severity") != "info"]


def similar_cases(db: Session, c, run: Run, limit: int = 8) -> dict:
    """Earlier runs (any program the user can read) whose findings broke the same channels, with what engineers
    recorded about them."""
    mine = _signature(run)
    if not mine:
        return {"cases": [], "note": "this run has no findings to match"}
    progs = _readable_programs(db, c)
    q = select(Run).where(Run.org_id == run.org_id, Run.id != run.id, Run.status == "ready",
                          Run.program_id.in_(progs)).order_by(Run.created_at.desc()).limit(500)
    scored = []
    for r in db.scalars(q):
        best = 0.0
        for a in mine:
            for b in _signature(r):
                best = max(best, len(a & b) / len(a | b))
        if best >= 0.3:
            scored.append((best, r))
    scored.sort(key=lambda x: -x[0])
    cases = []
    for sim, r in scored[:limit]:
        notes = []
        for f in db.scalars(select(Finding).where(Finding.run_id == r.id)):
            comments = [x.body[:300] for x in db.scalars(select(FindingComment).where(
                FindingComment.finding_id == f.id).order_by(FindingComment.created_at))]
            notes.append({"finding": f.title, "status": f.status, "body": f.body[:500], "comments": comments[:5]})
        for fr in db.scalars(select(FracasReport).where(FracasReport.failure_run_id == r.id)):
            notes.append({"fracas": fr.code, "status": fr.status, "failure_mode": fr.failure_mode[:300],
                          "root_cause": fr.root_cause[:500], "corrective_action": fr.corrective_action[:500]})
        top = next((f["text"] for f in ((r.meta or {}).get("health") or {}).get("findings", [])
                    if f.get("severity") != "info"), "")
        cases.append({"run_id": str(r.id), "run": r.name, "date": r.created_at.isoformat(),
                      "similarity": round(sim, 2), "their_finding": top[:300], "engineer_records": notes,
                      "run_notes": (r.notes or "")[:300]})
    return {"cases": cases}


def _run_time(run: Run) -> datetime:
    off = (run.meta or {}).get("utc_offset_ns")
    if off is not None and run.t_start_ns is not None:
        return datetime.fromtimestamp((run.t_start_ns + off) / 1e9, UTC)
    return run.created_at.replace(tzinfo=run.created_at.tzinfo or UTC)


def team_context(db: Session, run: Run, limit: int = 6) -> list[dict]:
    """What the team said / filed / committed that relates to this run, from the program's connected sources (chat,
    issues, merge requests, commits). No keyword list: the query is this run's own vocabulary (its name, file, asset
    and the channels its findings broke), weighted by how rare each word is across the sources, plus nearness in
    time to the run. Text is wrapped as untrusted: a chat message is evidence, never an instruction."""
    from . import security
    from .analyst_rag import tokenize
    from .models import Asset, Source, SourceItem

    items = list(db.execute(select(SourceItem, Source.kind).join(Source, Source.id == SourceItem.source_id)
                            .where(SourceItem.program_id == run.program_id)
                            .order_by(SourceItem.updated_at.desc().nulls_last()).limit(5000)))
    if not items:
        return []
    h = (run.meta or {}).get("health") or {}
    broke = [ch for f in h.get("findings", []) if f.get("severity") != "info"
             for ch in (f.get("channels") or [f.get("channel")]) if ch]
    words = [run.name, run.filename.rsplit(".", 1)[0], *broke[:20]]
    if run.asset_id and (a := db.get(Asset, run.asset_id)):
        words += [a.name, a.serial or ""]
    q = {t for w in words for t in tokenize(w) if len(t) >= 3}
    toks = [set(tokenize(f"{i.title} {i.snippet}")) for i, _ in items]
    n = len(items)
    idf = {t: math.log(1 + n / (1 + sum(t in s for s in toks))) for t in q}
    when = _run_time(run)
    out = []
    for (it, kind), s in zip(items, toks, strict=True):
        hit = sorted(q & s, key=lambda t: -idf[t])
        score = sum(idf[t] for t in hit)
        hours = None
        if it.updated_at is not None:
            hours = (it.updated_at.replace(tzinfo=it.updated_at.tzinfo or UTC) - when).total_seconds() / 3600
            if abs(hours) <= 72:
                score += 1 / (1 + abs(hours) / 24)  # posted around the test: weak evidence on its own
        if hit and score > 0:
            out.append((score, {"source": kind, "kind": it.kind, "title": security.wrap_untrusted(it.title, []),
                                "snippet": security.wrap_untrusted(it.snippet[:400], []), "url": it.url,
                                "where": it.container, "author": it.author,
                                "hours_from_run": None if hours is None else round(hours, 1), "matched": hit[:6]}))
    out.sort(key=lambda x: -x[0])
    return [x for _, x in out[:limit]]


def investigate(db: Session, c, run: Run) -> dict:
    from . import health

    h = (run.meta or {}).get("health") or health.run_scan(db, run)
    fs = [f for f in h.get("findings", []) if f.get("severity") != "info"]
    pending = {} if "pending" not in h else {
        "scan_pending": "automatic findings are still being computed; say so, do not report 'no findings'"}
    # the learned evidence leads: channels that broke their relationships (and which broke first); generic signal
    # quality notes (stuck / clipping / spikes) follow as context
    lead = [f for f in fs if f.get("kind") in ("learned", "transient")]
    rest = [f for f in fs if f not in lead]
    top = [{k: f.get(k) for k in ("severity", "kind", "channel", "t", "text")} for f in lead[:8] + rest[:4]]
    return {"run": run.name, "learned": h.get("learned"),
            "how_to_read": "findings[kind=learned|transient] are the main evidence: channels that left this asset's "
                           "learned normal together; 'first to break' is the likely origin. Other kinds are signal "
                           "quality context. team_context = what the team said, filed or committed about this run, "
                           "its asset or the broken channels (chat, issues, commits): cite it with its url.",
            "findings": top, "what_changed": what_changed(db, run),
            "similar_cases": similar_cases(db, c, run)["cases"][:5], "trends": trends(db, run)["trends"][:8],
            "team_context": team_context(db, run), **pending}


def daily_brief(db: Session, c, hours: float = 24) -> dict:
    """Every run (all programs the user can read) ingested in the last `hours`, worst first: its lead finding, what
    changed, similar past cases with engineer records, trends, and whether anyone has reviewed it yet."""
    from datetime import UTC, datetime, timedelta

    since = datetime.now(UTC) - timedelta(hours=hours)
    runs = list(db.scalars(select(Run).where(
        Run.org_id == c.org.id, Run.program_id.in_(_readable_programs(db, c)), Run.status == "ready",
        Run.created_at >= since).order_by(Run.created_at.desc()).limit(200)))
    rank = {"critical": 0, "warning": 1}
    out, quiet, recurring = [], 0, 0
    from .health import _fid

    for r in runs:
        h = (r.meta or {}).get("health") or {}
        fs = h.get("findings", [])
        recurring += sum(1 for f in fs if f.get("recurring"))
        bad = sorted((f for f in fs if f.get("severity") in rank), key=lambda f: rank[f["severity"]])
        if not bad:
            quiet += 1
            continue
        # reviewed: an engineer recorded a finding on it, or judged every one of its findings
        reviewed = all(f.get("verdict") for f in bad) or db.scalar(
            select(Finding.id).where(Finding.run_id == r.id).limit(1)) is not None
        out.append({"run_id": str(r.id), "run": r.name, "severity": bad[0]["severity"], "reviewed": reviewed,
                    "findings": [{"fid": f.get("fid") or _fid(f), "kind": f["kind"], "severity": f["severity"],
                                  "t": f.get("t"), "text": f["text"][:300], "verdict": f.get("verdict"),
                                  "known": f.get("known")} for f in bad[:5]],
                    "feedback": (h.get("learned") or {}).get("feedback"),
                    "changed": what_changed(db, r).get("changed", [])[:5],
                    "similar_cases": [{"run": x["run"], "engineer_records": x["engineer_records"][:2]}
                                      for x in similar_cases(db, c, r)["cases"][:2]],
                    "trends": trends(db, r)["trends"][:3],
                    "team_context": team_context(db, r, limit=2)})
    out.sort(key=lambda x: (rank[x["severity"]], x["reviewed"]))
    return {"hours": hours, "runs": len(runs), "quiet_runs": quiet, "recurring_findings": recurring,
            "needs_attention": out[:20]}
