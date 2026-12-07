"""GitLab source, replaying what a real GitLab CE 17.5 server returned (captured by
deploy/integrations/gitlab_source.py: REDline's own git history, an MR, issues filed from REDline's findings)."""

import json
import urllib.parse
from pathlib import Path

import pytest
from test_runs import _setup, stores  # noqa: F401
from test_sources import _key, _Resp  # noqa: F401

from app import sources, worker

CAP = Path(__file__).resolve().parents[2] / "testdata" / "real" / "gitlab_api.json"
BASE = "http://redline-tools-gitlab:8929"


@pytest.fixture
def real_gitlab(monkeypatch):
    cap = json.loads(CAP.read_text())
    seen = []

    def open_(req, timeout=None):
        u = urllib.parse.urlsplit(req.full_url)
        path = u.path.removeprefix("/api/v4")
        page = urllib.parse.parse_qs(u.query).get("page", ["1"])[0]
        seen.append(req.get_header("Private-token"))
        return _Resp(json.dumps(cap[path] if page == "1" or path == "/user" else []).encode())

    monkeypatch.setattr(sources, "check_url", lambda u: u)
    monkeypatch.setattr(sources._opener, "open", open_)
    monkeypatch.setattr(worker, "enqueue", lambda i, job="parse_run": seen.append((i, job)))
    return cap, seen


def test_gitlab_issues_mrs_commits_from_real_server(client, as_user, org, real_gitlab):
    cap, seen = real_gitlab
    lead, pid = _setup(client, as_user, org)
    project = cap["/projects"][0]["path_with_namespace"]
    r = client.post(f"/programs/{pid}/sources", headers=lead, json={
        "kind": "gitlab", "name": "Flight software", "base_url": BASE, "token": "glpat-real-xyz", "scope": project})
    assert r.status_code == 201, r.text
    assert r.json()["connected_as"] == cap["/user"]["username"]
    sources.sync(next(x for x in reversed(seen) if isinstance(x, tuple))[0])
    assert "glpat-real-xyz" in seen

    api = f"/projects/{cap['/projects'][0]['id']}"
    want = len(cap[f"{api}/issues"]) + len(cap[f"{api}/merge_requests"]) + len(cap[f"{api}/repository/commits"])
    s = client.get(f"/programs/{pid}/sources", headers=lead).json()[0]
    assert s["status"] == "ok" and s["items"] == want > 0, s

    issue = cap[f"{api}/issues"][0]
    hits = client.get(f"/search?q={urllib.parse.quote(issue['title'][:40])}", headers=lead).json()["items"]
    hit = next(h for h in hits if h["url"] == issue["web_url"])
    assert hit["title"] == f"#{issue['iid']} {issue['title']}"[:500] and hit["container"] == project
    commit = cap[f"{api}/repository/commits"][0]
    hits = client.get(f"/search?q={urllib.parse.quote(commit['title'][:40])}", headers=lead).json()["items"]
    assert any(h["url"] == commit["web_url"] and h["author"] == commit["author_name"] for h in hits)
    mr = cap[f"{api}/merge_requests"][0]
    hits = client.get(f"/search?q={urllib.parse.quote(mr['title'][:40])}", headers=lead).json()["items"]
    assert any(h["title"].startswith(f"!{mr['iid']} ") for h in hits)
