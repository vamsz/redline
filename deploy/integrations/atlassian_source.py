"""Real Jira + Confluence Data Center <-> REDline, end to end.

1. Real flight logs from testdata/real are uploaded to a new REDline program; REDline's own findings for them are
   filed the way a test team would: a Jira issue per run with findings, a Confluence test report page per run, plus
   REDline's real roadmap as a wiki page.
2. Jira and Confluence are connected as Sources with personal access tokens; the sync indexes them; search finds the
   issue and the page by run name; the Analyst's team context for the run lists them.
3. The raw API responses the connectors read are saved to testdata/real/{jira,confluence}_api.json for the offline
   unit test.

Needs: docker compose -f K:/redline-tools/atlassian/docker-compose.yml up -d, wizard done (admin / see CREDS).
Usage: python deploy/integrations/atlassian_source.py
"""
import base64
import html
import json
import pathlib
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy"))
from kc import APP, call, login  # noqa: E402

CREDS = json.loads(pathlib.Path("K:/redline-tools/atlassian/admin.json").read_text())  # outside the repo
SERVERS = {"jira": ("http://localhost:8090", "http://redline-tools-jira:8080"),
           "confluence": ("http://localhost:8091", "http://redline-tools-confluence:8090")}
FILES = ["sample.ulg", "px4_v6x_hexa_flight.ulg", "sample_imu.csv"]


def atl(kind, method, path, body=None, tok=None):
    base = SERVERS[kind][0]
    auth = f"Bearer {tok}" if tok else "Basic " + base64.b64encode(
        f"{CREDS[kind]['user']}:{CREDS[kind]['password']}".encode()).decode()
    req = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body is not None
                                 else None, headers={"content-type": "application/json", "accept": "application/json",
                                                     "authorization": auth, "X-Atlassian-Token": "no-check"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        raise SystemExit(f"{kind} {method} {path} -> {e.code} {e.read()[:400]!r}") from None


# 1. real runs -> REDline findings
lead = login("lead", "demo-lead")
pid = call(lead, "POST", "/programs", {"name": f"INT-atlassian-{int(time.time())}"})[1]["id"]
key = call(lead, "POST", f"/programs/{pid}/api-keys", {"name": "atl-test"})[1]["token"]
for f in FILES:
    out = subprocess.run(["curl", "-sf", "-H", f"Authorization: Bearer {key}", "-F", f"file=@{ROOT / 'testdata/real' / f}",
                          f"{APP}/api/programs/{pid}/runs"], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
for _ in range(120):
    runs = call(lead, "GET", f"/programs/{pid}/runs")[1]
    if len(runs) == len(FILES) and all(r["status"] in ("ready", "failed") for r in runs):
        break
    time.sleep(2)
runs = [r for r in runs if r["status"] == "ready"]
health = {r["id"]: call(lead, "GET", f"/runs/{r['id']}/health")[1]["findings"] for r in runs}
print("REDline:", {r["name"]: len(health[r["id"]]) for r in runs}, "findings")

# 2a. Jira: project + one issue per run with findings, written from REDline's findings
projects = {p["key"]: p for p in atl("jira", "GET", "/rest/api/2/project")}
if "RT" not in projects:
    atl("jira", "POST", "/rest/api/2/project", {
        "key": "RT", "name": "Range Test", "projectTypeKey": "software", "lead": CREDS["jira"]["user"],
        "projectTemplateKey": "com.pyxis.greenhopper.jira:gh-kanban-template"})
filed = {}
for r in runs:
    fs = health[r["id"]]
    if not fs:
        continue
    lines = [f"* [{f['severity']}] {f.get('title') or f.get('text') or ''}: {f.get('detail', '')}" for f in fs[:8]]
    issue = atl("jira", "POST", "/rest/api/2/issue", {"fields": {
        "project": {"key": "RT"}, "issuetype": {"name": "Task"},
        "summary": f"Investigate {r['name']}: {fs[0].get('title') or fs[0].get('text')}"[:250],
        "description": f"REDline flagged run {r['name']} ({APP}/#/runs/{r['id']}).\n\n" + "\n".join(lines)}})
    filed[r["name"]] = issue["key"]
print("Jira issues:", filed)

# 2b. Confluence: space + a test report page per run + the real roadmap
if not atl("confluence", "GET", "/rest/api/space?spaceKey=RT")["results"]:
    atl("confluence", "POST", "/rest/api/space", {"key": "RT", "name": "Range Test"})
pages = {}
for r in runs:
    d = call(lead, "GET", f"/runs/{r['id']}")[1]
    rows = "".join(f"<tr><td>{html.escape(c['name'])}</td><td>{html.escape(c['unit'] or '')}</td>"
                   f"<td>{c['v_min']}</td><td>{c['v_max']}</td></tr>" for c in d["channels"][:25])
    finds = "".join(f"<li>[{f['severity']}] {html.escape(str(f.get('title') or f.get('text')))}</li>"
                    for f in health[r["id"]][:8]) or "<li>No findings.</li>"
    body = (f"<p>Test report for run <strong>{html.escape(r['name'])}</strong> ({r['format']}), from REDline.</p>"
            f"<h2>Findings</h2><ul>{finds}</ul><h2>Channels</h2><table><tbody>{rows}</tbody></table>")
    p = atl("confluence", "POST", "/rest/api/content", {"type": "page", "title": f"Test report {r['name']} ({pid[:8]})",
                                                          "space": {"key": "RT"},
                                                          "body": {"storage": {"value": body, "representation": "storage"}}})
    pages[r["name"]] = p["id"]
road = (ROOT / "docs/ROADMAP.md").read_text(encoding="utf-8")
atl("confluence", "POST", "/rest/api/content", {"type": "page", "title": f"REDline roadmap {int(time.time())}",
                                                "space": {"key": "RT"}, "body": {"storage": {
                                                    "value": f"<pre>{html.escape(road[:60000])}</pre>",
                                                    "representation": "storage"}}})
print("Confluence pages:", pages)

# 2c. connect both as Sources with PATs, sync, search, team context
pats = {k: atl(k, "POST", "/rest/pat/latest/tokens", {"name": f"redline-{int(time.time())}", "expirationDuration": 30})
        ["rawToken"] for k in SERVERS}
for kind, scope in (("jira", "RT"), ("confluence", "RT")):
    st, src = call(lead, "POST", f"/programs/{pid}/sources", {"kind": kind, "name": f"Range {kind}",
                                                              "base_url": SERVERS[kind][1], "token": pats[kind],
                                                              "scope": scope})
    assert st == 201, src
    for _ in range(90):
        s = next(x for x in call(lead, "GET", f"/programs/{pid}/sources")[1] if x["id"] == src["id"])
        if s["status"] in ("ok", "failed"):
            break
        time.sleep(1)
    assert s["status"] == "ok", s
    print(f"{kind} -> REDline: synced {s['items']} items as {src['connected_as']}")
name = next(iter(filed or pages))
res = call(lead, "GET", f"/search?q={urllib.parse.quote(name)}")[1]
kinds = {i["source_kind"] for i in res["items"]}
print(f"search '{name}':", [(i["source_kind"], i["title"], i["url"]) for i in res["items"]][:6])
assert "confluence" in kinds and (not filed or "jira" in kinds), kinds
rid = next(r["id"] for r in runs if r["name"] == name)
st, ans = call(lead, "POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "investigate", "arguments": {"run_id": rid}}})
ctx = json.loads(ans["result"]["content"][0]["text"]).get("team_context", [])
print("team context for", name, "->", [(c.get("source"), c.get("title")) for c in ctx][:5])
assert any(c.get("source") in ("jira", "confluence") for c in ctx), ctx
audit = {a["action"] for a in call(login("admin", "demo-admin"), "GET", "/audit")[1]}
assert {"source.create", "source.synced"} <= audit

# 3. capture exactly what the connectors read (scoped to RT), for the offline test
fields = "summary,description,updated,reporter,project,status"
jq = {"jql": "project in (RT) ORDER BY updated DESC", "startAt": 0, "maxResults": 100, "fields": fields}
cap = {"/rest/api/2/myself": atl("jira", "GET", "/rest/api/2/myself", tok=pats["jira"]),
       "/rest/api/2/search": atl("jira", "GET", "/rest/api/2/search?" + urllib.parse.urlencode(jq), tok=pats["jira"])}
cap["/rest/api/2/myself"] = {"name": cap["/rest/api/2/myself"]["name"]}
for i in cap["/rest/api/2/search"]["issues"]:
    rep = i["fields"].get("reporter") or {}
    i["fields"]["reporter"] = {"name": rep.get("name", "")}  # no emails / avatars in testdata
(ROOT / "testdata/real/jira_api.json").write_text(json.dumps(cap, indent=1))
cq = {"type": "page", "start": 0, "limit": 100, "expand": "body.storage,version,space", "spaceKey": "RT"}
cap = {"/rest/api/user/current": atl("confluence", "GET", "/rest/api/user/current", tok=pats["confluence"]),
       "/rest/api/content": atl("confluence", "GET", "/rest/api/content?" + urllib.parse.urlencode(cq),
                                tok=pats["confluence"])}
cap["/rest/api/user/current"] = {"username": cap["/rest/api/user/current"]["username"]}
for x in cap["/rest/api/content"]["results"]:
    by = x.get("version", {}).get("by") or {}
    x["version"]["by"] = {"username": by.get("username", "")}
(ROOT / "testdata/real/confluence_api.json").write_text(json.dumps(cap, indent=1))
print("PASS: captured real Jira + Confluence responses -> testdata/real/{jira,confluence}_api.json")
