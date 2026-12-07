"""Air-gapped BM25 retrieval across specs, test plans, procedures, findings, and run notes/tags."""

import math
import re
import uuid
from collections import Counter

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import security
from .access import _deny_external, _program, _readable_programs
from .auth import Ctx
from .models import Finding, Procedure, Requirement, Run, SourceItem, TestPlan, TestPoint

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.-]*")
_SUB_RE = re.compile(r"[_.-]+")


def tokenize(text: str) -> list[str]:
    """Lowercase tokens plus split sub-tokens (codes, channel paths) for exact + partial BM25 matching."""
    out: list[str] = []
    for tok in _TOKEN_RE.findall((text or "").lower()):
        out.append(tok)
        parts = [p for p in _SUB_RE.split(tok) if p and p != tok]
        out.extend(parts)
    return out


def _snippet(text: str, query_tokens: set[str], max_len: int = 320) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= max_len:
        return clean
    low = clean.lower()
    hit = min((low.find(t) for t in query_tokens if low.find(t) >= 0), default=0)
    start = max(0, hit - 60)
    end = min(len(clean), start + max_len)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(clean) else ""
    return prefix + clean[start:end] + suffix


def _collect_docs(db: Session, pids: list[uuid.UUID]) -> list[dict]:
    docs: list[dict] = []
    for r in db.scalars(select(Requirement).where(Requirement.program_id.in_(pids))):
        body = f"{r.code} {r.title} {r.category} {r.reference} {r.target} {r.text}".strip()
        docs.append({"kind": "requirement", "id": str(r.id), "program_id": str(r.program_id),
                     "ref": r.code, "title": r.title, "text": body})
    plans = list(db.scalars(select(TestPlan).where(TestPlan.program_id.in_(pids))))
    plan_prog = {p.id: p.program_id for p in plans}
    for p in plans:
        body = f"{p.name} {p.description}".strip()
        docs.append({"kind": "test_plan", "id": str(p.id), "program_id": str(p.program_id),
                     "ref": p.name, "title": p.name, "text": body})
    if plan_prog:
        for tp in db.scalars(select(TestPoint).where(TestPoint.plan_id.in_(list(plan_prog)))):
            body = f"{tp.code} {tp.title} {tp.conditions} {tp.closure_note}".strip()
            docs.append({"kind": "test_point", "id": str(tp.id), "program_id": str(plan_prog[tp.plan_id]),
                         "ref": tp.code, "title": tp.title, "text": body})
    for pr in db.scalars(select(Procedure).where(Procedure.program_id.in_(pids))):
        steps_txt = " ".join(f"{s.get('title', '')} {s.get('expected', '')}" for s in (pr.steps or []))
        body = f"{pr.name} {pr.description} {steps_txt}".strip()
        docs.append({"kind": "procedure", "id": str(pr.id), "program_id": str(pr.program_id),
                     "ref": pr.name, "title": pr.name, "text": body})
    for f in db.scalars(select(Finding).where(Finding.program_id.in_(pids))):
        body = f"{f.title} {f.severity} {f.status} {f.body}".strip()
        docs.append({"kind": "finding", "id": str(f.id), "program_id": str(f.program_id),
                     "ref": f.severity, "title": f.title, "text": body})
    for run in db.scalars(select(Run).where(Run.program_id.in_(pids))):
        tags = " ".join(run.tags or [])
        body = f"{run.name} {run.filename} {tags} {run.notes}".strip()
        docs.append({"kind": "run", "id": str(run.id), "program_id": str(run.program_id),
                     "ref": run.name, "title": run.name, "text": body, "run_id": str(run.id)})
    for it in db.scalars(select(SourceItem).where(SourceItem.program_id.in_(pids))):  # chat, tickets, code
        docs.append({"kind": it.kind, "id": str(it.id), "program_id": str(it.program_id), "ref": it.container,
                     "title": it.title, "text": f"{it.title} {it.container} {it.author} {it.snippet}", "url": it.url})
    return docs


def search_specs(
    db: Session,
    c: Ctx,
    query: str,
    program_id: uuid.UUID | None = None,
    limit: int = 8,
) -> dict:
    """BM25 ranking across readable specs, plans, procedures, findings, and run notes/tags."""
    q_clean = (query or "").strip()[:200]
    if not q_clean:
        return {"matches": [], "total_docs": 0, "injection_flags": []}
    if program_id is not None:
        p, role = _program(db, c, program_id)
        _deny_external(c, role)
        pids = [p.id]
    else:
        pids = _readable_programs(db, c)
    if not pids:
        return {"matches": [], "total_docs": 0, "injection_flags": []}

    docs = _collect_docs(db, pids)
    if not docs:
        return {"matches": [], "total_docs": 0, "injection_flags": []}

    q_tokens = tokenize(q_clean)
    if not q_tokens:
        return {"matches": [], "total_docs": len(docs), "injection_flags": []}
    q_set = set(q_tokens)
    q_low = q_clean.lower()

    tokenized = [tokenize(d["text"]) for d in docs]
    tfs = [Counter(toks) for toks in tokenized]
    n_docs = len(docs)
    avgdl = sum(len(toks) for toks in tokenized) / max(1, n_docs)
    df: Counter[str] = Counter()
    for tf in tfs:
        for t in q_set:
            if tf[t] > 0:
                df[t] += 1

    k1, b = 1.5, 0.75
    scored: list[tuple[float, dict]] = []
    for doc, toks, tf in zip(docs, tokenized, tfs, strict=True):
        dl = len(toks) or 1
        score = 0.0
        for term in q_tokens:
            if tf[term] == 0:
                continue
            idf = math.log((n_docs - df[term] + 0.5) / (df[term] + 0.5) + 1.0)
            num = tf[term] * (k1 + 1.0)
            den = tf[term] + k1 * (1.0 - b + b * dl / avgdl)
            score += idf * (num / den)
        if q_low in doc["text"].lower():
            score += 1.5
        if doc["ref"].lower() == q_low:
            score += 2.0
        if score > 0:
            scored.append((score, doc))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    flags: list[str] = []
    matches = []
    for score, doc in scored[: max(1, min(limit, 20))]:
        snip = _snippet(doc["text"], q_set)
        matches.append({
            "kind": doc["kind"],
            "id": doc["id"],
            "program_id": doc["program_id"],
            **({"run_id": doc["run_id"]} if "run_id" in doc else {}),
            **({"url": doc["url"]} if "url" in doc else {}),
            "ref": security.wrap_untrusted(doc["ref"], flags, max_len=200),
            "title": security.wrap_untrusted(doc["title"], flags, max_len=300),
            "snippet": security.wrap_untrusted(snip, flags, max_len=400),
            "score": round(score, 4),
        })
    return {"matches": matches, "total_docs": n_docs, "injection_flags": flags}
