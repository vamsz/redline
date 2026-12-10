"""Capacity test on real data against the running stack: how many concurrent users one server carries within the
plot budget (p95 < 300 ms), and what plot latency does while a range day's logs are importing.

    python deploy/capacity.py [--users 8,16,32,64] [--seconds 20] [--out docs/capacity-results.json]

1. Imports one real 314 MB PX4 flight (47 M samples, testdata/bench, see bench_ulog.py) as the run everyone plots;
   each query asks for its 4 densest channels at a random zoom (full run, 10 %, 1 %, 0.1 %), 2,000 points.
2. Ramp: N simulated users, each one process sending queries back to back (no think time: a harsher load than
   people clicking) for --seconds.
3. Mixed: 16 users plotting while the four real bench logs (1.25 GB) import at the same time.

The users run in a container on the stack's network (one process each), so neither the Windows/Mac port proxy nor a
single Python client's GIL limits the measurement. Each request is one connection, as a browser without keep-alive
would make; responses are read in full. All load comes from one address, so nginx's per-address limit (300 r/s)
applies to the whole test: refusals are counted as `rate_limited`, not as errors."""

import argparse
import json
import os
import pathlib
import platform
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from bench_ulog import fetch
from kc import call, login
from loadtest import upload

ROOT = pathlib.Path(__file__).resolve().parents[1]
BUDGET_MS = 300

# Runs inside the API image on the stack network: N processes x back-to-back queries, prints one JSON line.
USERS = r"""
import json, os, random, sys, time, urllib.request, urllib.error
from multiprocessing import Pool
URL, TOK, IDS, DUR, SECS = (os.environ[k] for k in ("URL", "TOK", "IDS", "DUR", "SECS"))
DUR, SECS = float(DUR), float(SECS)
def user(seed):
    random.seed(seed); out = []; end = time.time() + SECS; i = seed
    while time.time() < end:
        w = DUR * (1.0, 0.1, 0.01, 0.001)[i % 4]; i += 1
        s = random.uniform(0, DUR - w)
        req = urllib.request.Request(f"{URL}&channels={IDS}&t0={s:.3f}&t1={s + w:.3f}",
                                     headers={"authorization": f"Bearer {TOK}",  # as the web app asks
                                              "accept": "application/json, application/x-redline-series"})
        t = time.perf_counter()
        try:
            with urllib.request.urlopen(req) as r:
                r.read(); code = r.status
        except urllib.error.HTTPError as e:
            code = e.code
        except OSError:
            code = -1
        out.append(((time.perf_counter() - t) * 1000, code))
    return out
if __name__ == "__main__":
    n = int(sys.argv[1]); t = time.time()
    with Pool(n) as p:
        res = [r for rs in p.map(user, range(n)) for r in rs]
    print(json.dumps({"wall": time.time() - t, "res": res}))
"""


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def wait_ready(tok: str, run_id: str) -> dict:
    while (st := call(tok, "GET", f"/runs/{run_id}")[1])["status"] in ("queued", "parsing"):
        time.sleep(0.5)
    assert st["status"] == "ready", st.get("error")
    return st


def plot_load(run: dict, ids: list[str], users: int, seconds: float) -> dict:
    tok = login("lead", "demo-lead")  # fresh token per step: access tokens are short-lived
    env = {"URL": f"http://web:8080/api/runs/{run['id']}/data?max_points=2000", "TOK": tok, "IDS": ",".join(ids),
           "DUR": str(run["duration_s"]), "SECS": str(seconds)}
    cmd = ["docker", "run", "--rm", "--network", "redline_default", "--entrypoint", "python"]
    for k, v in env.items():
        cmd += ["-e", f"{k}={v}"]
    out = subprocess.run([*cmd, "redline-api:latest", "-c", USERS, str(users)], capture_output=True, text=True,
                         check=True, env={**os.environ, "MSYS_NO_PATHCONV": "1"}).stdout
    r = json.loads(out.strip().splitlines()[-1])
    res = r["res"]
    ok = [ms for ms, code in res if code == 200]
    errors = sum(code not in (200, 429) for _, code in res)
    return {"users": users, "queries": len(res), "qps": round(len(res) / r["wall"], 1),
            "p50_ms": round(pct(ok, 50), 1), "p95_ms": round(pct(ok, 95), 1), "p99_ms": round(pct(ok, 99), 1),
            "max_ms": round(max(ok), 1), "rate_limited": sum(code == 429 for _, code in res), "errors": errors,
            "within_budget": pct(ok, 95) < BUDGET_MS and not errors}


def show(label: str, r: dict) -> None:
    print(f"{label} {r['users']:3d} users: {r['qps']:6.1f} q/s  p50 {r['p50_ms']:6.1f}  p95 {r['p95_ms']:6.1f}  "
          f"p99 {r['p99_ms']:6.1f} ms  429 {r['rate_limited']}  errors {r['errors']}  "
          f"{'OK' if r['within_budget'] else 'OVER BUDGET'}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", default="8,16,32,64")
    ap.add_argument("--seconds", type=float, default=20)
    ap.add_argument("--out", default=str(ROOT / "docs" / "capacity-results.json"))
    a = ap.parse_args()
    files = fetch()

    tok = login("lead", "demo-lead")
    code, prog = call(tok, "POST", "/programs", {"name": f"Capacity {time.strftime('%Y-%m-%d %H:%M:%S')}"})
    assert code == 201, prog
    run = wait_ready(tok, upload(tok, prog["id"], files[0])["id"])
    top = sorted(run["channels"], key=lambda c: -c["sample_count"])[:4]  # the densest channels: worst case
    ids = [c["id"] for c in top]
    print(f"plot run: {files[0].name[:8]} {run['sample_count']:,} samples; 4 densest channels "
          f"{sum(c['sample_count'] for c in top):,} samples", flush=True)

    ramp = []
    for n in (int(x) for x in a.users.split(",")):
        ramp.append(plot_load(run, ids, n, a.seconds))
        show("ramp ", ramp[-1])

    tok = login("lead", "demo-lead")
    code, batch = call(tok, "POST", "/programs", {"name": f"Capacity import {time.strftime('%H:%M:%S')}"})
    assert code == 201, batch
    ingest: dict = {}

    def import_all():
        t = time.perf_counter()
        with ThreadPoolExecutor(len(files)) as ex:
            runs = list(ex.map(lambda p: upload(tok, batch["id"], p)["id"], files))
        ingest["uploaded_s"] = round(time.perf_counter() - t, 1)
        for rid in runs:
            wait_ready(tok, rid)
        ingest["wall_s"] = round(time.perf_counter() - t, 1)

    th = threading.Thread(target=import_all)
    th.start()
    time.sleep(10)  # uploads finishing, parsing under way
    mixed = plot_load(run, ids, 16, 30)
    th.join()
    mb = round(sum(p.stat().st_size for p in files) / 1e6)
    show("mixed", mixed)
    print(f"       while {len(files)} logs ({mb} MB) imported: all ready after {ingest['wall_s']} s", flush=True)

    best = max((r["users"] for r in ramp if r["within_budget"]), default=0)
    out = {"when": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "host": platform.platform(), "cpus": os.cpu_count(),
           "budget_ms": BUDGET_MS, "plot_run_samples": run["sample_count"],
           "densest_4_channels_samples": sum(c["sample_count"] for c in top), "seconds_per_step": a.seconds,
           "ramp": ramp, "max_users_within_budget": best,
           "mixed": {**mixed, "import_mb": mb, **{f"import_{k}": v for k, v in ingest.items()}}}
    pathlib.Path(a.out).write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    print(f"max simultaneous users within budget on this host: {best}")


if __name__ == "__main__":
    main()
