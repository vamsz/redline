"""Jira + Confluence Data Center sources, replaying what real servers returned
(captured by deploy/integrations/atlassian_source.py: issues and test report pages filed from REDline's findings)."""

import json
import re
import urllib.parse
from pathlib import Path

import pytest
from test_runs import _setup, stores  # noqa: F401
from test_sources import _key, _Resp  # noqa: F401

from app import sources, worker

REAL = Path(__file__).resolve().parents[2] / "testdata" / "real"
BASE = {"jira": "http://redline-tools-jira:8080", "confluence": "http://redline-tools-confluence:8090"}


@pytest.fixture
def real_atlassian(monkeypatch):
    cap = {k: json.loads((REAL / f"{k}_api.json").read_text()) for k in BASE}
    seen = []

    def open_(req, timeout=None):
        u = urllib.parse.urlsplit(req.full_url)
        kind = next(k for k, b in BASE.items() if req.full_url.startswith(b))
        seen.append((kind, req.get_header("Authorization"), urllib.parse.parse_qs(u.query)))
        return _Resp(json.dumps(cap[kind][u.path]).encode())

    monkeypatch.setattr(sources, "check_url", lambda u: u)
    monkeypatch.setattr(sources._opener, "open", open_)
    monkeypatch.setattr(worker, "enqueue", lambda i, job="parse_run": seen.append(("job", i, job)))
    return cap, seen


def _connect(client, lead, pid, kind, seen):
    r = client.post(f"/programs/{pid}/sources", headers=lead, json={
        "kind": kind, "name": f"Range {kind}", "base_url": BASE[kind], "token": "real-pat-xyz123", "scope": "rt"})
    assert r.status_code == 201, r.text
    job = next(x for x in reversed(seen) if x[0] == "job")
    sources.sync(job[1])
    return r.json()


def test_jira_issues_from_real_server(client, as_user, org, real_atlassian):
    cap, seen = real_atlassian
    lead, pid = _setup(client, as_user, org)
    src = _connect(client, lead, pid, "jira", seen)
    assert src["connected_as"] == cap["jira"]["/rest/api/2/myself"]["name"]
    assert seen[-1][1] == "Bearer real-pat-xyz123" and seen[-1][2]["jql"] == ["project in (RT) ORDER BY updated DESC"]
    issues = cap["jira"]["/rest/api/2/search"]["issues"]
    s = client.get(f"/programs/{pid}/sources", headers=lead).json()[0]
    assert s["status"] == "ok" and s["items"] == len(issues) > 0, s
    i = issues[0]
    hits = client.get(f"/search?q={urllib.parse.quote(i['key'])}", headers=lead).json()["items"]
    hit = next(h for h in hits if h["source_kind"] == "jira")
    assert hit["url"] == f"{BASE['jira']}/browse/{i['key']}" and hit["title"].startswith(i["key"] + " Investigate ")
    assert hit["container"].startswith("Range Test")


def test_confluence_pages_from_real_server(client, as_user, org, real_atlassian):
    cap, seen = real_atlassian
    lead, pid = _setup(client, as_user, org)
    src = _connect(client, lead, pid, "confluence", seen)
    assert src["connected_as"] == cap["confluence"]["/rest/api/user/current"]["username"]
    assert seen[-1][2]["spaceKey"] == ["RT"]
    pages = cap["confluence"]["/rest/api/content"]["results"]
    s = client.get(f"/programs/{pid}/sources", headers=lead).json()[0]
    assert s["status"] == "ok" and s["items"] == len(pages) > 0, s
    rep = next(p for p in pages if p["title"].startswith("Test report "))
    hits = client.get(f"/search?q={urllib.parse.quote(rep['title'])}", headers=lead).json()["items"]
    hit = next(h for h in hits if h["url"] == BASE["confluence"] + rep["_links"]["webui"])
    assert hit["source_kind"] == "confluence" and hit["container"] == "Range Test"
    assert "<" not in hit["snippet"] and "Findings" in hit["snippet"]  # storage XHTML reduced to text
    assert re.sub(r"\s+", " ", hit["snippet"]).startswith("Test report for run ")
