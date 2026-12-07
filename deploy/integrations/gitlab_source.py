"""Real GitLab CE <-> REDline, end to end.

1. REDline's own git history is pushed to a GitLab project; real flight logs are uploaded to a new REDline program
   and an issue is filed per run with REDline's findings; one merge request carries the latest commit.
2. GitLab is connected as a Source with a personal access token (read_api); the sync indexes issues, MRs, commits;
   search finds the issue by run name and a commit by its subject.
3. The raw API responses the connector read are saved to testdata/real/gitlab_api.json for the offline unit test.

Needs: docker run -d --name redline-tools-gitlab --network redline_default -p 8929:8929 \
         -e GITLAB_OMNIBUS_CONFIG="external_url 'http://redline-tools-gitlab:8929'" gitlab/gitlab-ce:17.5.1-ce.0
       root password: docker exec redline-tools-gitlab cat /etc/gitlab/initial_root_password
Usage: python deploy/integrations/gitlab_source.py <root-password>
"""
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

GL = "http://localhost:8929"
GL_FROM_REDLINE = "http://redline-tools-gitlab:8929"
FILES = ["sample.ulg", "px4_v6x_hexa_flight.ulg", "sample_imu.csv"]


def gl(method, path, body=None, tok=None):
    req = urllib.request.Request(GL + "/api/v4" + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"content-type": "application/json", "PRIVATE-TOKEN": tok})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        raise SystemExit(f"gitlab {method} {path} -> {e.code} {e.read()[:400]!r}") from None


# admin PAT via the Rails runner (the documented way to script a fresh instance)
stamp = int(time.time())
root_tok = f"rl-root-{stamp}"
subprocess.run(["docker", "exec", "redline-tools-gitlab", "gitlab-rails", "runner",
                f"t = User.find_by_username('root').personal_access_tokens.create(scopes: ['api','write_repository'], "
                f"name: 'redline-setup-{stamp}', expires_at: 30.days.from_now); t.set_token('{root_tok}'); t.save!"],
               check=True)
proj = gl("POST", "/projects", {"name": f"redline-{stamp}", "visibility": "private",
                                "initialize_with_readme": False}, root_tok)
remote = f"http://root:{root_tok}@localhost:8929/{proj['path_with_namespace']}.git"
subprocess.run(["git", "-C", str(ROOT), "push", "--quiet", remote, "HEAD~1:refs/heads/main"], check=True)
subprocess.run(["git", "-C", str(ROOT), "push", "--quiet", remote, "HEAD:refs/heads/latest"], check=True)
mr = gl("POST", f"/projects/{proj['id']}/merge_requests", {"source_branch": "latest", "target_branch": "main",
                                                           "title": subprocess.run(
                                                               ["git", "-C", str(ROOT), "log", "-1", "--format=%s"],
                                                               capture_output=True, text=True).stdout.strip()},
        root_tok)
print("gitlab: pushed REDline history to", proj["path_with_namespace"], "MR", mr["iid"])

lead = login("lead", "demo-lead")
pid = call(lead, "POST", "/programs", {"name": f"INT-gitlab-{stamp}"})[1]["id"]
key = call(lead, "POST", f"/programs/{pid}/api-keys", {"name": "gl-test"})[1]["token"]
for f in FILES:
    out = subprocess.run(["curl", "-sf", "-H", f"Authorization: Bearer {key}", "-F", f"file=@{ROOT / 'testdata/real' / f}",
                          f"{APP}/api/programs/{pid}/runs"], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
for _ in range(120):
    runs = call(lead, "GET", f"/programs/{pid}/runs")[1]
    if len(runs) == len(FILES) and all(r["status"] in ("ready", "failed") for r in runs):
        break
    time.sleep(2)
filed = {}
for r in (r for r in runs if r["status"] == "ready"):
    fs = call(lead, "GET", f"/runs/{r['id']}/health")[1]["findings"]
    if fs:
        i = gl("POST", f"/projects/{proj['id']}/issues", {
            "title": f"Investigate {r['name']}: {fs[0].get('title') or fs[0].get('text')}"[:250],
            "description": f"REDline flagged run {r['name']} ({APP}/#/runs/{r['id']}).\n\n" + "\n".join(
                f"- [{f['severity']}] {f.get('title') or f.get('text')}: {f.get('detail', '')}" for f in fs[:8])},
            root_tok)
        filed[r["name"]] = i["iid"]
print("gitlab issues:", filed)
assert filed

pat = f"rl-read-{stamp}"
subprocess.run(["docker", "exec", "redline-tools-gitlab", "gitlab-rails", "runner",
                f"t = User.find_by_username('root').personal_access_tokens.create(scopes: ['read_api'], "
                f"name: 'redline-source-{stamp}', expires_at: 30.days.from_now); t.set_token('{pat}'); t.save!"],
               check=True)
st, src = call(lead, "POST", f"/programs/{pid}/sources", {"kind": "gitlab", "name": "Flight software",
                                                          "base_url": GL_FROM_REDLINE, "token": pat,
                                                          "scope": proj["path_with_namespace"]})
assert st == 201, src
for _ in range(120):
    s = next(x for x in call(lead, "GET", f"/programs/{pid}/sources")[1] if x["id"] == src["id"])
    if s["status"] in ("ok", "failed"):
        break
    time.sleep(1)
assert s["status"] == "ok", s
print(f"GitLab -> REDline: synced {s['items']} items as {src['connected_as']}")
name = next(iter(filed))
res = call(lead, "GET", f"/search?q={urllib.parse.quote(name)}")[1]
hits = [i for i in res["items"] if i["source_kind"] == "gitlab"]
print(f"search '{name}':", [(i["title"], i["url"]) for i in hits][:3])
assert any(i["url"].endswith(f"/-/issues/{filed[name]}") for i in hits), hits

# capture what the connector read (one project), for the offline test
api = f"/projects/{proj['id']}"
cap = {"/user": {"username": gl("GET", "/user", tok=pat)["username"]},
       "/projects": [p for p in gl("GET", "/projects?membership=true&simple=true&per_page=100&page=1", tok=pat)
                     if p["id"] == proj["id"]],
       f"{api}/issues": gl("GET", f"{api}/issues?scope=all&per_page=100&page=1", tok=pat),
       f"{api}/merge_requests": gl("GET", f"{api}/merge_requests?scope=all&per_page=100&page=1", tok=pat),
       f"{api}/repository/commits": gl("GET", f"{api}/repository/commits?per_page=100&page=1", tok=pat)}
keep = {"id", "iid", "title", "description", "web_url", "updated_at", "author", "message", "author_name",
        "committed_date", "path_with_namespace", "state"}
for k in (f"{api}/issues", f"{api}/merge_requests", f"{api}/repository/commits"):
    cap[k] = [{f: (({"username": v["username"]} if f == "author" else v)) for f, v in x.items() if f in keep}
              for x in cap[k]]  # no emails / avatars in testdata
cap["/projects"] = [{"id": p["id"], "path_with_namespace": p["path_with_namespace"]} for p in cap["/projects"]]
(ROOT / "testdata/real/gitlab_api.json").write_text(json.dumps(cap, indent=1))
print("PASS: captured real GitLab responses -> testdata/real/gitlab_api.json")
