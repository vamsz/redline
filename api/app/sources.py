"""Context sources: the chat, ticket, wiki and code systems a test team already uses, searchable next to runs.

A program lead connects a source with a URL and an access token. The token is sealed with AES-GCM (CONNECTOR_KEY)
and never returned. A sync job indexes titles, links and short snippets; the documents themselves stay in the
source and every search result opens the original. On-prem servers work on air-gapped sites; cloud-only services
(Slack, Microsoft 365) need CONNECTORS_INTERNET=1.
"""

import base64
import html
import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from . import worker
from .auth import Ctx, ctx
from .connections import INTERNET, UA, _lead, _member, _opener, check_url
from .db import SessionLocal, get_db
from .models import AuditLog, Source, SourceItem

router = APIRouter()
MAX_ITEMS = int(os.environ.get("SOURCE_MAX_ITEMS", "20000"))  # per source per sync
SNIPPET = 1000

# id: (name, category, verified against a real server, cloud-only, token help)
CATALOG = {
    "mattermost": ("Mattermost", "Chat", True, False, "Personal access token or bot token (Integrations)"),
    "gitlab": ("GitLab", "Code", True, False, "Personal access token with read_api scope"),
    "jira": ("Jira", "Issues", True, False, "Data Center personal access token"),
    "confluence": ("Confluence", "Wiki", True, False, "Data Center personal access token"),
    # listed so teams see what is coming; enabled once verified against a real tenant
    "sharepoint": ("SharePoint", "Documents", False, True, "Microsoft Entra app (Sites.Read.All)"),
    "teams": ("Microsoft Teams", "Chat", False, True, "Microsoft Entra app (ChannelMessage.Read.All)"),
    "slack": ("Slack", "Chat", False, True, "Bot token (channels:history, channels:read)"),
}


# ---------- token sealing ----------

def _aes() -> AESGCM:
    raw = os.environ.get("CONNECTOR_KEY", "")
    try:
        key = base64.b64decode(raw, validate=True)
    except ValueError:
        key = b""
    if len(key) != 32:
        raise HTTPException(503, "set CONNECTOR_KEY (base64 of 32 random bytes) to store source tokens")
    return AESGCM(key)


def seal(token: str, org_id: uuid.UUID) -> str:
    nonce = secrets.token_bytes(12)
    return base64.b64encode(nonce + _aes().encrypt(nonce, token.encode(), str(org_id).encode())).decode()


def unseal(blob: str, org_id: uuid.UUID) -> str:
    raw = base64.b64decode(blob)
    return _aes().decrypt(raw[:12], raw[12:], str(org_id).encode()).decode()


# ---------- HTTP ----------

def _get(url: str, token: str, params: dict | None = None, gitlab: bool = False):
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    check_url(url)
    # GitLab's own PAT header accepts every token format (Bearer rejects tokens without the glpat- prefix)
    auth = {"PRIVATE-TOKEN": token} if gitlab else {"Authorization": f"Bearer {token}"}
    req = urllib.request.Request(url, headers={**UA, **auth, "Accept": "application/json"})
    with _opener.open(req, timeout=30) as r:
        return json.load(r)


def _post(url: str, token: str, body):
    check_url(url)
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
        **UA, "Authorization": f"Bearer {token}", "Accept": "application/json", "Content-Type": "application/json"})
    with _opener.open(req, timeout=30) as r:
        return json.load(r)


def _ts(ms_or_iso) -> datetime | None:
    if not ms_or_iso:
        return None
    if isinstance(ms_or_iso, int | float):
        return datetime.fromtimestamp(ms_or_iso / 1000, UTC)
    return datetime.fromisoformat(str(ms_or_iso).replace("Z", "+00:00"))


def _scope(s: str) -> set[str]:
    return {x.strip().lower() for x in s.split(",") if x.strip()}


def _title(text: str) -> str:
    line = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "").replace("*", "").replace("`", "")
    return line[:200] or "(empty)"


# ---------- fetchers: one per kind, each yields item dicts ----------

def whoami(kind: str, base: str, token: str) -> str:
    """Cheap authenticated call: proves URL + token before anything is stored."""
    if kind == "mattermost":
        return _get(f"{base}/api/v4/users/me", token)["username"]
    if kind == "gitlab":
        return _get(f"{base}/api/v4/user", token, gitlab=True)["username"]
    if kind == "jira":
        return _get(f"{base}/rest/api/2/myself", token)["name"]
    if kind == "confluence":
        return _get(f"{base}/rest/api/user/current", token)["username"]
    raise ValueError(kind)


def mattermost(base: str, token: str, scope: str) -> Iterator[dict]:
    want, users = _scope(scope), {}
    for team in _get(f"{base}/api/v4/users/me/teams", token):
        for ch in _get(f"{base}/api/v4/users/me/teams/{team['id']}/channels", token):
            if ch["type"] not in ("O", "P") or (want and not {ch["name"].lower(), ch["display_name"].lower()} & want):
                continue
            for page in range(50):  # ponytail: newest 10k posts per channel; add `since` paging for bigger servers
                r = _get(f"{base}/api/v4/channels/{ch['id']}/posts", token, {"page": page, "per_page": 200})
                posts = [r["posts"][i] for i in r["order"] if not r["posts"][i].get("type")]  # skip system posts
                new = {p["user_id"] for p in posts} - users.keys()
                if new:
                    users |= {u["id"]: u["username"] for u in _post(f"{base}/api/v4/users/ids", token, sorted(new))}
                for p in posts:
                    yield {"ext_id": p["id"], "kind": "message", "title": _title(p["message"]),
                           "url": f"{base}/{team['name']}/pl/{p['id']}", "snippet": p["message"][:SNIPPET],
                           "author": users.get(p["user_id"], ""), "container": f"{team['display_name']} · "
                           f"{ch['display_name']}", "updated_at": _ts(p.get("update_at") or p["create_at"])}
                if len(r["order"]) < 200:
                    break


def _pages(url: str, token: str, params: dict, limit: int = 100) -> Iterator[dict]:
    for page in range(1, limit + 1):
        rows = _get(url, token, {**params, "per_page": 100, "page": page}, gitlab=True)
        yield from rows
        if len(rows) < 100:
            return


def gitlab(base: str, token: str, scope: str) -> Iterator[dict]:
    want = _scope(scope)
    api = f"{base}/api/v4"
    for pr in _pages(f"{api}/projects", token, {"membership": "true", "simple": "true"}):
        path = pr["path_with_namespace"]
        if want and path.lower() not in want:
            continue
        pid = pr["id"]
        for kind, ep in (("issue", "issues"), ("merge_request", "merge_requests")):
            for x in _pages(f"{api}/projects/{pid}/{ep}", token, {"scope": "all"}):
                ref = ("#" if kind == "issue" else "!") + str(x["iid"])
                yield {"ext_id": f"{kind}:{x['id']}", "kind": kind, "title": f"{ref} {x['title']}"[:500],
                       "url": x["web_url"], "snippet": (x.get("description") or "")[:SNIPPET],
                       "author": (x.get("author") or {}).get("username", ""), "container": path,
                       "updated_at": _ts(x.get("updated_at"))}
        try:
            for x in _pages(f"{api}/projects/{pid}/repository/commits", token, {}, limit=5):
                yield {"ext_id": f"commit:{pid}:{x['id']}", "kind": "commit", "title": x["title"][:500],
                       "url": x["web_url"], "snippet": x["message"][:SNIPPET], "author": x.get("author_name", ""),
                       "container": path, "updated_at": _ts(x.get("committed_date"))}
        except urllib.error.HTTPError as e:
            if e.code != 404:  # an empty repository has no commits endpoint
                raise


def jira(base: str, token: str, scope: str) -> Iterator[dict]:
    """Jira Data Center: issues (scope = project keys), newest first."""
    keys = sorted(k.upper() for k in _scope(scope))
    jql = (f"project in ({','.join(keys)}) " if keys else "") + "ORDER BY updated DESC"
    for start in range(0, MAX_ITEMS, 100):
        r = _get(f"{base}/rest/api/2/search", token, {"jql": jql, "startAt": start, "maxResults": 100,
                                                       "fields": "summary,description,updated,reporter,project,status"})
        for x in r["issues"]:
            f = x["fields"]
            yield {"ext_id": x["id"], "kind": "issue", "title": f"{x['key']} {f['summary']}"[:500],
                   "url": f"{base}/browse/{x['key']}", "snippet": (f.get("description") or "")[:SNIPPET],
                   "author": (f.get("reporter") or {}).get("name", ""),
                   "container": f"{f['project']['name']} · {(f.get('status') or {}).get('name', '')}",
                   "updated_at": _ts(f.get("updated"))}
        if start + len(r["issues"]) >= r["total"] or not r["issues"]:
            return


def _text(storage: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", storage or "")).split())


def confluence(base: str, token: str, scope: str) -> Iterator[dict]:
    """Confluence Data Center: pages (scope = space keys), body as plain text."""
    for space in sorted(k.upper() for k in _scope(scope)) or [None]:
        for start in range(0, MAX_ITEMS, 100):
            q = {"type": "page", "start": start, "limit": 100, "expand": "body.storage,version,space"}
            r = _get(f"{base}/rest/api/content", token, {**q, "spaceKey": space} if space else q)
            for x in r["results"]:
                v = x.get("version") or {}
                yield {"ext_id": x["id"], "kind": "page", "title": x["title"][:500], "url": base + x["_links"]["webui"],
                       "snippet": _text(x["body"]["storage"]["value"])[:SNIPPET],
                       "author": (v.get("by") or {}).get("username", ""), "container": x["space"]["name"],
                       "updated_at": _ts(v.get("when"))}
            if r["size"] < 100:
                break


FETCH = {"mattermost": mattermost, "gitlab": gitlab, "jira": jira, "confluence": confluence}


# ---------- API ----------

class SourceIn(BaseModel):
    kind: str = Field(pattern="^[a-z0-9_]+$", max_length=32)
    name: str = Field(min_length=1, max_length=100)
    base_url: str = Field(min_length=8, max_length=1000)
    token: str = Field(min_length=8, max_length=4000)
    scope: str = Field("", max_length=1000)


def _out(s: Source) -> dict:
    return {"id": s.id, "kind": s.kind, "name": s.name, "base_url": s.base_url, "scope": s.scope, "status": s.status,
            "error": s.error, "items": s.items, "last_sync_at": s.last_sync_at, "created_at": s.created_at}


@router.get("/sources/catalog")
def catalog(c: Ctx = Depends(ctx)):
    return {"internet": INTERNET, "sources": [
        {"id": k, "name": n, "category": cat, "verified": v, "cloud": cl, "token_help": h,
         "available": v and (INTERNET or not cl)} for k, (n, cat, v, cl, h) in CATALOG.items()]}


@router.get("/programs/{program_id}/sources")
def list_sources(program_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p, _ = _member(db, c, program_id)
    return [_out(s) for s in db.scalars(select(Source).where(Source.program_id == p.id).order_by(Source.created_at))]


@router.post("/programs/{program_id}/sources", status_code=201)
def create_source(program_id: uuid.UUID, body: SourceIn, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    p = _lead(db, c, program_id)
    meta = CATALOG.get(body.kind)
    if meta is None or not meta[2]:
        raise HTTPException(422, f"{body.kind} is not an available connector")
    if meta[3] and not INTERNET:
        raise HTTPException(403, "cloud connectors are disabled on this installation (air-gapped)")
    base = body.base_url.rstrip("/")
    try:
        check_url(base)
        who = whoami(body.kind, base, body.token)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    except urllib.error.HTTPError as e:
        raise HTTPException(422, f"{meta[0]} refused the token (HTTP {e.code})") from None
    except (urllib.error.URLError, OSError) as e:
        raise HTTPException(422, f"cannot reach {base}: {e}") from None
    s = Source(org_id=c.org.id, program_id=p.id, kind=body.kind, name=body.name, base_url=base,
               token_enc=seal(body.token, c.org.id), scope=body.scope, created_by=c.user.id)
    db.add(s)
    db.flush()
    c.audit(db, "source.create", "source", s.id, kind=s.kind, name=s.name, base_url=base, as_user=who)
    db.commit()
    worker.enqueue(s.id, "sync_source")
    return {**_out(s), "connected_as": who}


def _own(db, c, source_id) -> Source:
    s = db.scalar(select(Source).where(Source.id == source_id, Source.org_id == c.org.id))
    if s is None:
        raise HTTPException(404, "source not found")
    _lead(db, c, s.program_id)
    return s


@router.post("/sources/{source_id}/sync", status_code=202)
def sync_now(source_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    s = _own(db, c, source_id)
    s.status, s.error = "queued", ""
    c.audit(db, "source.sync", "source", s.id)
    db.commit()
    worker.enqueue(s.id, "sync_source")
    return _out(s)


@router.delete("/sources/{source_id}", status_code=204)
def delete_source(source_id: uuid.UUID, c: Ctx = Depends(ctx), db: Session = Depends(get_db)):
    s = _own(db, c, source_id)
    db.execute(delete(SourceItem).where(SourceItem.source_id == s.id))
    db.delete(s)
    c.audit(db, "source.delete", "source", source_id, kind=s.kind, name=s.name)
    db.commit()


def resync_due(now: datetime | None = None) -> list[uuid.UUID]:
    """Hourly: re-index every source last synced over an hour ago, so the AI's team context stays current."""
    now = now or datetime.now(UTC)
    with SessionLocal() as db:
        due = list(db.scalars(select(Source).where(Source.status.in_(("ok", "failed")),
                                                   (Source.last_sync_at.is_(None))
                                                   | (Source.last_sync_at < now - timedelta(hours=1)))))
        for s in due:
            s.status = "queued"
        db.commit()
        ids = [s.id for s in due]
    for i in ids:
        worker.enqueue(i, "sync_source")
    return ids


def sync(source_id: uuid.UUID) -> None:
    """Worker job: re-index one source. Replaces its index in one transaction, so search never sees half a sync."""
    source_id = uuid.UUID(str(source_id))
    with SessionLocal() as db:
        s = db.get(Source, source_id)
        if s is None:
            return
        s.status, s.error = "syncing", ""
        db.commit()
        try:
            token = unseal(s.token_enc, s.org_id)
            rows, seen = [], set()
            for it in FETCH[s.kind](s.base_url, token, s.scope):
                if it["ext_id"] in seen:
                    continue
                seen.add(it["ext_id"])
                rows.append(SourceItem(source_id=s.id, program_id=s.program_id, **it))
                if len(rows) >= MAX_ITEMS:
                    break
            db.execute(delete(SourceItem).where(SourceItem.source_id == s.id))
            db.add_all(rows)
            s.status, s.items, s.last_sync_at = "ok", len(rows), datetime.now(UTC)
            db.add(AuditLog(org_id=s.org_id, actor_sub="system:connector", action="source.synced",
                            target_type="source", target_id=str(s.id), detail={"kind": s.kind, "items": len(rows)}))
            db.commit()
        except Exception as e:  # noqa: BLE001 — never leave a source stuck in "syncing"
            db.rollback()
            s = db.get(Source, source_id)
            s.status, s.error = "failed", f"{type(e).__name__}: {e}"[:1000]
            db.commit()
