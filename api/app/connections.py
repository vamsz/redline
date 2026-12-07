"""Connections: how other systems plug into a program.

- API keys: program-scoped service accounts for scripts, test rigs, CI, LabVIEW/MATLAB bridges (Bearer rlk_…)
- Webhooks: signed event delivery (HMAC-SHA256) to Slack, Jira automation, n8n, your own services
- Data sources: pull real logs from PX4 Flight Review or any HTTPS URL, with provenance on the run
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ingest, security, worker
from .access import _deny_external, _program
from .auth import Ctx, ctx
from .db import SessionLocal, get_db
from .models import ApiKey, AuditLog, Import, ProgramMember, User, Webhook, WebhookDelivery

router = APIRouter()
EVENTS = ("run.ready", "run.failed", "checks.failed", "finding.created", "testpoint.closed", "import.done",
          "live.redline", "health.critical", "live.learned", "agent.report")
INTERNET = os.environ.get("CONNECTORS_INTERNET", "1") == "1"  # 0 on air-gapped installs
IMPORT_MAX_BYTES = int(os.environ.get("IMPORT_MAX_BYTES", str(4 * 1024 ** 3)))
PX4_REVIEW = "https://review.px4.io"
UA = {"User-Agent": "REDline-connector/0.2"}
_PX4_CACHE: dict = {}


def _lead(db, c, program_id):
    p, role = _program(db, c, program_id)
    if "org_admin" not in c.roles and role != "program_lead":
        raise HTTPException(403, "only program leads and org admins manage connections")
    return p


def _member(db, c, program_id):
    p, role = _program(db, c, program_id)
    _deny_external(c, role)
    return p, role


# ---------- SSRF guard (imports + webhooks) ----------

def check_url(url: str) -> str:
    """http(s) only; refuse loopback, link-local (cloud metadata), multicast, unspecified, and obfuscated forms."""
    return security.validate_external_url(url)


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)  # re-validate every hop
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_SafeRedirect)


# ---------- API keys ----------

class KeyIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    role: Literal["test_engineer", "analyst"] = "test_engineer"
    expires_days: int | None = Field(None, ge=1, le=730)


def _key_out(k: ApiKey):
    return {"id": k.id, "name": k.name, "prefix": k.prefix, "role": k.role, "created_at": k.created_at,
            "expires_at": k.expires_at, "last_used_at": k.last_used_at, "revoked": k.revoked_at is not None}


@router.get("/programs/{program_id}/api-keys")
def list_keys(program_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p = _lead(db, c, program_id)
    return [_key_out(k) for k in db.scalars(select(ApiKey).where(ApiKey.program_id == p.id)
                                            .order_by(ApiKey.created_at.desc()))]


@router.post("/programs/{program_id}/api-keys", status_code=201)
def create_key(program_id: uuid.UUID, body: KeyIn, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p = _lead(db, c, program_id)
    prefix, secret = secrets.token_hex(4), secrets.token_urlsafe(32)
    svc = User(org_id=c.org.id, sub=f"apikey:{prefix}", email=f"apikey-{prefix}@service.redline",
               name=f"API key · {body.name}")
    db.add(svc)
    db.flush()
    db.add(ProgramMember(program_id=p.id, user_id=svc.id, role=body.role))
    k = ApiKey(org_id=c.org.id, program_id=p.id, user_id=svc.id, name=body.name, prefix=prefix, role=body.role,
               secret_hash=hashlib.sha256(secret.encode()).hexdigest(), created_by=c.user.id,
               expires_at=datetime.now(UTC) + timedelta(days=body.expires_days) if body.expires_days else None)
    db.add(k)
    db.flush()
    c.audit(db, "apikey.create", "api_key", k.id, name=k.name, role=k.role, prefix=prefix)
    db.commit()
    return {**_key_out(k), "token": f"rlk_{prefix}_{secret}"}  # shown once


@router.delete("/api-keys/{key_id}", status_code=204)
def revoke_key(key_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    k = db.scalar(select(ApiKey).where(ApiKey.id == key_id, ApiKey.org_id == c.org.id))
    if k is None:
        raise HTTPException(404, "API key not found")
    _lead(db, c, k.program_id)
    k.revoked_at = datetime.now(UTC)
    c.audit(db, "apikey.revoke", "api_key", k.id, name=k.name, prefix=k.prefix)
    db.commit()


def resolve_api_key(db: Session, token: str) -> tuple[ApiKey, User] | None:
    """rlk_<prefix>_<secret> → (key, service user) if valid, else None. Constant-time compare."""
    m = re.fullmatch(r"rlk_([0-9a-f]{8})_([A-Za-z0-9_-]{20,})", token)
    if not m:
        return None
    k = db.scalar(select(ApiKey).where(ApiKey.prefix == m.group(1)))
    if k is None or k.revoked_at is not None:
        return None
    if not hmac.compare_digest(k.secret_hash, hashlib.sha256(m.group(2).encode()).hexdigest()):
        return None
    if k.expires_at and k.expires_at.replace(tzinfo=k.expires_at.tzinfo or UTC) < datetime.now(UTC):
        return None
    now = datetime.now(UTC)
    last = k.last_used_at.replace(tzinfo=k.last_used_at.tzinfo or UTC) if k.last_used_at else None
    if last is None or now - last > timedelta(minutes=1):
        k.last_used_at = now
        db.commit()
    return k, db.get(User, k.user_id)


# ---------- webhooks (transactional outbox) ----------

class WebhookIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    url: str = Field(min_length=8, max_length=1000)
    events: list[Literal[EVENTS]] = Field(min_length=1)  # type: ignore[valid-type]
    format: Literal["json", "slack"] = "json"


def _hook_out(w: Webhook):
    return {"id": w.id, "name": w.name, "url": w.url, "events": w.events, "format": w.format, "active": w.active,
            "created_at": w.created_at}


@router.get("/programs/{program_id}/webhooks")
def list_hooks(program_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p = _lead(db, c, program_id)
    return [_hook_out(w) for w in db.scalars(select(Webhook).where(Webhook.program_id == p.id))]


@router.post("/programs/{program_id}/webhooks", status_code=201)
def create_hook(program_id: uuid.UUID, body: WebhookIn, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p = _lead(db, c, program_id)
    try:
        check_url(body.url)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    w = Webhook(org_id=c.org.id, program_id=p.id, name=body.name, url=body.url, events=sorted(set(body.events)),
                format=body.format, secret=secrets.token_hex(32), created_by=c.user.id)
    db.add(w)
    db.flush()
    c.audit(db, "webhook.create", "webhook", w.id, name=w.name, url=w.url, events=w.events)
    db.commit()
    return {**_hook_out(w), "secret": w.secret}  # shown once; receivers verify X-Redline-Signature


@router.delete("/webhooks/{hook_id}", status_code=204)
def delete_hook(hook_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    w = db.scalar(select(Webhook).where(Webhook.id == hook_id, Webhook.org_id == c.org.id))
    if w is None:
        raise HTTPException(404, "webhook not found")
    _lead(db, c, w.program_id)
    db.delete(w)
    c.audit(db, "webhook.delete", "webhook", hook_id, name=w.name)
    db.commit()


@router.post("/webhooks/{hook_id}/test", status_code=202)
def test_hook(hook_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    w = db.scalar(select(Webhook).where(Webhook.id == hook_id, Webhook.org_id == c.org.id))
    if w is None:
        raise HTTPException(404, "webhook not found")
    _lead(db, c, w.program_id)
    d = WebhookDelivery(webhook_id=w.id, event="ping", payload={"message": f"Test from REDline by {c.user.email}"})
    db.add(d)
    db.commit()
    worker.enqueue(d.id, "deliver_webhook")
    return {"delivery_id": d.id}


@router.get("/webhooks/{hook_id}/deliveries")
def hook_deliveries(hook_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    w = db.scalar(select(Webhook).where(Webhook.id == hook_id, Webhook.org_id == c.org.id))
    if w is None:
        raise HTTPException(404, "webhook not found")
    _lead(db, c, w.program_id)
    rows = db.scalars(select(WebhookDelivery).where(WebhookDelivery.webhook_id == w.id)
                      .order_by(WebhookDelivery.created_at.desc()).limit(50))
    return [{"id": d.id, "event": d.event, "status": d.status, "attempts": d.attempts, "response_code": d.response_code,
             "error": d.error, "created_at": d.created_at, "delivered_at": d.delivered_at} for d in rows]


def emit(db: Session, program_id: uuid.UUID, event: str, payload: dict) -> list[uuid.UUID]:
    """Queue deliveries in the caller's transaction. Call enqueue_deliveries(ids) after commit."""
    ids = []
    for w in db.scalars(select(Webhook).where(Webhook.program_id == program_id, Webhook.active.is_(True))):
        if event in (w.events or []):
            d = WebhookDelivery(id=uuid.uuid4(), webhook_id=w.id, event=event, payload=payload)
            db.add(d)
            ids.append(d.id)
    return ids


def enqueue_deliveries(ids: list[uuid.UUID]):
    for i in ids:
        worker.enqueue(i, "deliver_webhook")


def _slack_text(event: str, p: dict) -> str:
    link = p.get("url", "")
    if event == "checks.failed":
        lines = "\n".join(f"• {f['test_point']} {f['channel']}: {f['detail']}" for f in p.get("failures", [])[:10])
        return f"*REDline* ❌ {len(p.get('failures', []))} limit(s) failed on *{p.get('run_name')}*\n{lines}\n{link}"
    if event == "run.ready":
        return f"*REDline* ✅ *{p.get('run_name')}* processed: {p.get('channels')} channels, checks " \
               f"{p.get('checks_failed', 0)} failed / {p.get('checks_total', 0)}\n{link}"
    if event == "agent.report":
        on = f" on *{p.get('run_name')}*" if p.get("run_name") else ""
        return f"*REDline agent {p.get('agent')}*{on}\n{p.get('report', '')[:2500]}\n{link}"
    return f"*REDline* `{event}` {json.dumps(p)[:500]}"


def deliver_once(delivery_id: uuid.UUID) -> bool:
    """One attempt. True when finished (delivered or permanently failed), False to retry later."""
    with SessionLocal() as db:
        d = db.get(WebhookDelivery, uuid.UUID(str(delivery_id)))
        if d is None or d.status != "pending":
            return True
        w = db.get(Webhook, d.webhook_id)
        body_obj = ({"text": _slack_text(d.event, d.payload)} if w.format == "slack" else
                    {"id": str(d.id), "event": d.event, "created_at": d.created_at.isoformat(), "data": d.payload})
        body = json.dumps(body_obj, default=str).encode()
        sig = hmac.new(w.secret.encode(), body, hashlib.sha256).hexdigest()
        d.attempts += 1
        try:
            check_url(w.url)
            req = urllib.request.Request(w.url, data=body, method="POST", headers={
                **UA, "content-type": "application/json", "x-redline-event": d.event,
                "x-redline-delivery": str(d.id), "x-redline-signature": f"sha256={sig}"})
            with _opener.open(req, timeout=10) as r:
                d.response_code = r.status
            d.status, d.delivered_at, d.error = "ok", datetime.now(UTC), ""
        except urllib.error.HTTPError as e:
            d.response_code, d.error = e.code, f"HTTP {e.code}"
        except (urllib.error.URLError, OSError, ValueError) as e:
            d.error = f"{type(e).__name__}: {e}"[:500]
        done = d.status == "ok" or d.attempts >= 6
        if not done:
            pass
        elif d.status != "ok":
            d.status = "failed"
        db.commit()
        return done


# ---------- data sources: PX4 Flight Review + URL ----------

class ImportIn(BaseModel):
    source: Literal["px4_review", "url"]
    ref: str = Field(min_length=3, max_length=1000)  # PX4 log id, or URL
    name: str = Field("", max_length=200)


def _import_out(i: Import):
    return {"id": i.id, "source": i.source, "ref": i.ref, "name": i.name, "status": i.status, "error": i.error,
            "bytes": i.bytes, "run_id": i.run_id, "created_at": i.created_at}


def _need_internet():
    if not INTERNET:
        raise HTTPException(403, "internet connectors are disabled on this installation (air-gapped)")


@router.get("/connectors")
def connectors(c: Ctx = Depends(ctx)):
    return {"internet": INTERNET, "events": EVENTS, "sources": [
        {"id": "px4_review", "name": "PX4 Flight Review", "kind": "pull", "available": INTERNET,
         "description": "Search and import public PX4 flight logs from review.px4.io"},
        {"id": "url", "name": "File from URL", "kind": "pull", "available": True,
         "description": "Import a log from any http(s) URL: S3 presigned link, file server, artifact store"},
        {"id": "api", "name": "REST API / Python SDK", "kind": "push", "available": True,
         "description": "Push from scripts, test rigs, CI, LabVIEW/MATLAB bridges with a program API key"},
        {"id": "webhook", "name": "Webhooks", "kind": "out", "available": True,
         "description": "Signed events to Slack, Jira automation, n8n or your own services"}]}


@router.get("/connectors/px4/search")
def px4_search(q: str = Query("", max_length=100), limit: int = Query(25, ge=1, le=100), c: Ctx = Depends(ctx)):
    _need_internet()
    key = (q.strip().lower(), limit)
    hit = _PX4_CACHE.get(key)
    if hit and time.monotonic() - hit[0] < 300:  # review.px4.io search takes ~15-20 s; cache 5 min
        return hit[1]
    params = urllib.parse.urlencode({"draw": 1, "start": 0, "length": limit, "order[0][column]": 1,
                                     "order[0][dir]": "desc", "search[value]": q})
    try:
        with _opener.open(urllib.request.Request(f"{PX4_REVIEW}/browse_data_retrieval?{params}", headers=UA),
                          timeout=60) as r:
            rows = json.load(r).get("data", [])
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise HTTPException(502, f"PX4 Flight Review unreachable: {e}") from None
    out = []
    for row in rows:
        m = re.search(r"log=([0-9a-f-]{36})\">([^<]+)<", str(row[1]))
        if not m:
            continue
        out.append({"log_id": m.group(1), "date": m.group(2), "vehicle": row[3], "airframe": str(row[4]),
                    "hardware": row[5], "software": row[6], "duration": row[7], "start": row[8], "modes": row[9],
                    "url": f"{PX4_REVIEW}/plot_app?log={m.group(1)}"})
    _PX4_CACHE[key] = (time.monotonic(), out)
    return out


@router.get("/programs/{program_id}/imports")
def list_imports(program_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p, _ = _member(db, c, program_id)
    return [_import_out(i) for i in db.scalars(select(Import).where(Import.program_id == p.id)
                                               .order_by(Import.created_at.desc()).limit(100))]


@router.post("/programs/{program_id}/imports", status_code=202)
def create_import(program_id: uuid.UUID, body: ImportIn, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p, role = _member(db, c, program_id)
    if "org_admin" not in c.roles and role not in ("program_lead", "test_engineer"):
        raise HTTPException(403, "only program leads and test engineers can import data")
    if body.source == "px4_review":
        _need_internet()
        if not re.fullmatch(r"[0-9a-f-]{36}", body.ref):
            raise HTTPException(422, "PX4 log id must be a UUID (from review.px4.io/plot_app?log=…)")
    else:
        try:
            check_url(body.ref)
        except ValueError as e:
            raise HTTPException(422, str(e)) from None
    pending = db.scalar(select(Import).where(Import.program_id == p.id, Import.source == body.source,
                                             Import.ref == body.ref, Import.status.in_(("queued", "downloading"))))
    if pending:  # same source already in flight → don't download twice
        return _import_out(pending)
    i = Import(org_id=c.org.id, program_id=p.id, source=body.source, ref=body.ref, name=body.name,
               created_by=c.user.id)
    db.add(i)
    db.flush()
    c.audit(db, "import.create", "import", i.id, source=i.source, ref=i.ref)
    db.commit()
    worker.enqueue(i.id, "run_import")
    return _import_out(i)


def _filename(headers, fallback: str) -> str:
    cd = headers.get("content-disposition", "")
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd)
    if m:
        return security.safe_filename(urllib.parse.unquote(m.group(1)), fallback)
    return security.safe_filename(fallback, "download")


def run_import(import_id: uuid.UUID) -> None:
    """Download → same ingest path as uploads (checksum, dedupe, immutable raw) → parse job."""
    import_id = uuid.UUID(str(import_id))
    with SessionLocal() as db:
        i = db.get(Import, import_id)
        if i is None or i.status == "done":
            return
        i.status, i.error = "downloading", ""
        db.commit()
        url = f"{PX4_REVIEW}/download?log={i.ref}" if i.source == "px4_review" else i.ref
        try:
            check_url(url)
            with tempfile.TemporaryFile() as tmp, \
                    _opener.open(urllib.request.Request(url, headers=UA), timeout=60) as r:
                fallback = f"{i.ref}.ulg" if i.source == "px4_review" else os.path.basename(
                    urllib.parse.urlparse(url).path) or "download"
                filename = _filename(r.headers, fallback)
                size = 0
                while chunk := r.read(4 * 1024 * 1024):
                    size += len(chunk)
                    if size > IMPORT_MAX_BYTES:
                        raise ValueError(f"file larger than {IMPORT_MAX_BYTES} bytes")
                    tmp.write(chunk)
                tmp.seek(0)
                source = {"type": i.source, "ref": i.ref, "url": url, "fetched_at": datetime.now(UTC).isoformat()}
                run, dup = ingest.store_run(db, org_id=i.org_id, program_id=i.program_id, user_id=i.created_by,
                                            filename=filename, fileobj=tmp, name=i.name, source=source)
                db.flush()  # insert the run before anything references it
            i.status, i.bytes, i.run_id = "done", size, run.id
            db.add(AuditLog(org_id=i.org_id, actor_sub="system:connector", action="import.done", target_type="run",
                            target_id=str(run.id), detail={"source": i.source, "ref": i.ref, "bytes": size,
                                                           "duplicate": dup}))
            ids = emit(db, i.program_id, "import.done", {"run_id": str(run.id), "source": i.source, "ref": i.ref})
            db.commit()
            enqueue_deliveries(ids)
            if not dup:
                worker.enqueue(run.id)
        except Exception as e:  # noqa: BLE001 — never leave an import stuck in "downloading"
            db.rollback()
            i = db.get(Import, import_id)
            i.status, i.error = "failed", f"{type(e).__name__}: {e}"[:1000]
            db.commit()



@router.post("/imports/{import_id}/retry", status_code=202)
def retry_import(import_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    i = db.scalar(select(Import).where(Import.id == import_id, Import.org_id == c.org.id))
    if i is None:
        raise HTTPException(404, "import not found")
    _, role = _member(db, c, i.program_id)
    if "org_admin" not in c.roles and role not in ("program_lead", "test_engineer"):
        raise HTTPException(403, "only program leads and test engineers can import data")
    if i.status == "done":
        raise HTTPException(409, "import already finished")
    i.status, i.error = "queued", ""
    c.audit(db, "import.retry", "import", i.id)
    db.commit()
    worker.enqueue(i.id, "run_import")
    return _import_out(i)
