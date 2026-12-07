"""Real Mattermost <-> REDline, both directions, end to end.

1. REDline posts its own Slack-format run alerts into a real Mattermost channel (program webhook -> incoming hook)
   for real flight logs uploaded from testdata/real.
2. Mattermost is connected back as a Source; the sync indexes those messages; ⌘K search finds them with permalinks.
3. The raw Mattermost API responses the connector read are saved to testdata/real/mattermost_api.json for the
   offline unit test.

Needs: docker run -d --name redline-tools-mattermost -p 8065:8065 mattermost/mattermost-preview (data on K:).
Usage: python deploy/integrations/mattermost_source.py
"""
import json
import pathlib
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy"))
from kc import APP, call, login  # noqa: E402

MM = "http://localhost:8065"
MM_FROM_REDLINE = "http://redline-tools-mattermost:8065"  # how the REDline containers reach the same server
CREDS = pathlib.Path("K:/redline-tools/mattermost-admin.json")  # outside the repo
FILES = ["sample.ulg", "px4_v6x_hexa_flight.ulg", "sample_imu.csv"]


def mm(method, path, body=None, tok=None, raw=False):
    req = urllib.request.Request(MM + "/api/v4" + path, method=method, data=json.dumps(body).encode() if body is not None
                                 else None, headers={"content-type": "application/json",
                                                     **({"authorization": f"Bearer {tok}"} if tok else {})})
    with urllib.request.urlopen(req) as r:
        data = r.read()
        return (r, data) if raw else json.loads(data or b"null")


def admin_token() -> str:
    if not CREDS.exists():
        CREDS.write_text(json.dumps({"username": "rladmin", "email": "rladmin@range.lan",
                                     "password": secrets.token_urlsafe(18) + "A1!"}))
        c = json.loads(CREDS.read_text())
        mm("POST", "/users", c)  # first user on a fresh server = system admin
    c = json.loads(CREDS.read_text())
    r, _ = mm("POST", "/users/login", {"login_id": c["username"], "password": c["password"]}, raw=True)
    return r.headers["Token"]


tok = admin_token()
mm("PUT", "/config/patch", {"ServiceSettings": {"EnableUserAccessTokens": True, "EnableIncomingWebhooks": True,
                                                "EnablePostUsernameOverride": True}}, tok)
me = mm("GET", "/users/me", tok=tok)
teams = {t["name"]: t for t in mm("GET", "/users/me/teams", tok=tok)}
team = teams.get("range") or mm("POST", "/teams", {"name": "range", "display_name": "Test Range", "type": "O"}, tok)
chans = {c["name"]: c for c in mm("GET", f"/users/me/teams/{team['id']}/channels", tok=tok)}
chan = chans.get("flight-test") or mm("POST", "/channels", {"team_id": team["id"], "name": "flight-test",
                                                           "display_name": "Flight Test", "type": "O"}, tok)
hook = mm("POST", "/hooks/incoming", {"channel_id": chan["id"], "display_name": "REDline",
                                      "description": "REDline run alerts"}, tok)
print("mattermost ready: team", team["name"], "channel", chan["name"])

# 1. REDline -> Mattermost: real uploads fire real run.ready alerts through a Slack-format program webhook
lead = login("lead", "demo-lead")
pid = call(lead, "POST", "/programs", {"name": f"INT-mattermost-{int(time.time())}"})[1]["id"]
st, w = call(lead, "POST", f"/programs/{pid}/webhooks", {"name": "#flight-test", "format": "slack",
                                                          "url": f"{MM_FROM_REDLINE}/hooks/{hook['id']}",
                                                          "events": ["run.ready", "checks.failed"]})
assert st == 201, w
key = call(lead, "POST", f"/programs/{pid}/api-keys", {"name": "mm-test"})[1]["token"]
for f in FILES:
    out = subprocess.run(["curl", "-sf", "-H", f"Authorization: Bearer {key}", "-F", f"file=@{ROOT / 'testdata/real' / f}",
                          f"{APP}/api/programs/{pid}/runs"], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    print("uploaded", f)

for _ in range(90):
    posts = mm("GET", f"/channels/{chan['id']}/posts?per_page=200", tok=tok)
    ours = [p for p in posts["posts"].values() if "REDline" in p["message"]]
    runs = call(lead, "GET", f"/programs/{pid}/runs")[1]
    if len(runs) == len(FILES) and all(r["status"] in ("ready", "failed") for r in runs) and len(ours) >= len(FILES):
        break
    time.sleep(2)
names = [r["name"] for r in runs]
msgs = [p["message"] for p in posts["posts"].values()]
hits = [n for n in names if any(n in m for m in msgs)]
print(f"REDline -> Mattermost: {len(hits)}/{len(names)} run alerts posted")
assert len(hits) == len(names), (names, msgs[:3])

# 2. Mattermost -> REDline: connect as a Source, sync, search
pat = mm("POST", f"/users/{me['id']}/tokens", {"description": "REDline source"}, tok)["token"]
st, src = call(lead, "POST", f"/programs/{pid}/sources", {"kind": "mattermost", "name": "Range chat",
                                                          "base_url": MM_FROM_REDLINE, "token": pat,
                                                          "scope": "flight-test"})
assert st == 201, src
for _ in range(60):
    s = next(x for x in call(lead, "GET", f"/programs/{pid}/sources")[1] if x["id"] == src["id"])
    if s["status"] in ("ok", "failed"):
        break
    time.sleep(1)
assert s["status"] == "ok", s
res = call(lead, "GET", f"/search?q={urllib.parse.quote(names[0])}")[1]
found = [i for i in res["items"] if i["source_kind"] == "mattermost"]
print(f"Mattermost -> REDline: synced {s['items']} messages; search '{names[0]}' -> {len(found)} chat hits,",
      found[0]["url"] if found else "")
assert found and found[0]["url"].startswith(f"{MM_FROM_REDLINE}/range/pl/")
audit = {a["action"] for a in call(login("admin", "demo-admin"), "GET", "/audit")[1]}
assert {"source.create", "source.synced"} <= audit, audit

# 3. capture exactly what the connector read, for the offline test
cap = {}
for path in ["/users/me", "/users/me/teams", f"/users/me/teams/{team['id']}/channels",
             f"/channels/{chan['id']}/posts?page=0&per_page=200"]:
    cap[path] = mm("GET", path, tok=pat)
uids = sorted({p["user_id"] for p in cap[f"/channels/{chan['id']}/posts?page=0&per_page=200"]["posts"].values()})
cap["POST /users/ids"] = mm("POST", "/users/ids", uids, pat)
for u in cap["POST /users/ids"]:  # keep only what the connector uses: no emails or auth fields in testdata
    for k in list(u):
        if k not in ("id", "username"):
            del u[k]
cap["/users/me"] = {"id": cap["/users/me"]["id"], "username": cap["/users/me"]["username"]}
(ROOT / "testdata/real/mattermost_api.json").write_text(json.dumps(cap, indent=1))
print("PASS: captured", len(cap), "real responses -> testdata/real/mattermost_api.json")
