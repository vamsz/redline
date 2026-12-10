# Progress

## Current phase: P0–P12 done; ROS 2 bags added; 1 GB ULog re-measured → next: see 2026-12-01 (3)+(4) open items

## 2026-12-10 (12) — Chapter 10 (1553 / ARINC 429) in Rust
- `ch10_events`: packet walk + 1553 F1 + 429 F0 decode in Rust (ch10.ms1553 / arinc429 rules); channels and ICD
  bit fields / BNR built per channel in numpy with the loop's float operations, first-seen order and time sort.
  Duplicate ICD names or invalid bit ranges -> the Python loop (keeps its exact behaviour).
- Real files (1 MB each): KC-135 54 -> 40 ms, GSS-100 26 -> 13 ms; small files are fixed-cost bound, large
  recordings scale with the per-word loop that moved to Rust. Test: identical on both with a 1553 ICD.

## 2026-12-10 (11) — CAN candump reader in Rust: 3.3x
- python-can's line reader was 2/3 of a CAN import. `candump_frames` parses lines exactly as python-can does
  (odd hex digit, FD flags, R/T column, error/remote frames); unusual number formats / control chars / bad lines
  -> python-can. 7.1 MB real truck log 0.74 -> 0.22 s; test: same frames field for field, same channels.

## 2026-12-10 (10) — ROS 2 bags 3x
- Decoding (rosbags) was ~15 %; our per-message field walk ~80 %. Now a field plan per message type and one
  attrgetter pass per field over 20k-message batches (`_RosAcc`). Real bags 0.81 -> 0.27 s; test: identical to
  the per-message walk on MCAP + SQLite3 (names/order, units, times, values). Rust not needed here.

## 2026-12-10 (9) — ArduPilot DataFlash vectorised: 17x
- `_df_fast`: message bodies gathered per type (Rust gather / numpy) and decoded in one go; times with the GPS-µs
  clock's float operations. Scale factors / units / instance keys taken by replaying, through pymavlink, only the
  layout messages (FMT/FMTU/UNIT/MULT) + each channel's first message (FMT re-creation resets scale factors).
  Fallback to pymavlink unless clean (back-to-back messages, GPS-µs clock, no TimeMS-first types).
- 12 MB plane log 2.10 -> 0.126 s; VTOL 0.60 -> 0.14 s. Test: equal to pymavlink on both real logs (host + Rust).

## 2026-12-10 (8) — MAVLink .tlog in Rust: 41x, every frame decoded with its own protocol
- Parser speeds measured warm (first numbers included imports: Ch10 is 27-104 MB/s, not slow). Slow ones:
  tlog 1.7, DataFlash 5-6, ROS2 5, CAN 10 MB/s.
- tlog: Rust decodes clean files with pymavlink's generated tables (CRC-checked; signed frames read unchecked like
  pymavlink without a key); garbage/unknown ids -> pymavlink fallback. 3.5 MB real log 2.02 -> 0.049 s.
- Fix: pymavlink locks to v1 or v2 from the first frame. Now each frame uses its own protocol (v1: no extension
  fields, v2: all). Plane log: 2 MAVLink 2 frames were dropped before; forcing v2 would have added 48k zero
  "extension" values v1 frames never sent. Test: Rust and fallback == pymavlink decoding each frame (2 real logs).
- AI benchmark queue was stopped (by the user/app) during Chronos-2: not restarted.

## 2026-12-10 (7) — Keycloak in production mode
- `start --http-enabled=true --cache=local` instead of `start-dev` (dev mode relaxes hostname/caching rules).
  Login, API, admin console (loopback) OK; master realm still 404 on the public proxy; e2e journey/share/config pass.
  Memory unchanged (~600 MB): the gain is safety. Browser plot typed arrays skipped (<1 ms per 20-channel plot).
- Index granularity 1024 vs 8192 measured on 5 M real samples: zoomed-in plots read 2.5-8x fewer rows but take the
  same 23-31 ms (fixed per-query cost dominates); +7 % disk. 625 M-sample rewrite not worth it -> not migrated.

## 2026-12-10 (6) — Health scan 18.6 -> ~12-15 s per import
- Scan bulk read: 2-byte channel index per row via ClickHouse `transform` (hash lookup; `indexOf` scanned the list
  per row: 269 vs 81 ms for 300 channels): 32 -> 18 bytes per sample. Real-ClickHouse test: every sample back.
- Learned-feature file: same .npz at zlib level 1 (was 6): compression 1.8 -> 0.9 s.
- Rollup inserts with optimize_on_insert=0 (rows pre-merged by the writer).
- Left alone: the learned engine's feature maths (a port could shift the 5-benchmark results).

## 2026-12-10 (5) — Rust in the API (approved by the user) + compact inserts
- `api/native` (PyO3, stable ABI, Docker build stage, Cargo.lock --locked): ULog header walk + payload gather.
  Read of the 300 MB real log 4.9 -> 1.6-1.9 s; tests run both engines against pyulog (Rust in container).
- Inserts: UUID columns as LowCardinality in the Native block: 1.7 GB -> 0.67 GB per 31 M samples, prep 3x faster.
- Import of the 300 MB log 23.9 -> ~18-20 s while the AI benchmark queue loads the laptop (clean number pending).
- Measured, not changed: 6/8 insert threads (noise under load). ClickHouse insert (sort + ZSTD) is now the limit.
- Rust slice 3: shared CSV export rows (`csv_rows`) byte-identical to Python on every value of a real flight:
  1.19 -> 0.46 s per 1.3 M rows. Real data caught two traps: exact decimal ties (Python rounds to even, Rust up)
  and powers of two (the even neighbour may not read back) -> both handled, test_native.
- Next Rust candidates: rollup prep, health-scan statistics.

## 2026-12-10 (4) — Fits a 16 GB laptop: idle 3.4 -> 1.7 GB
- API: 8 -> 4 processes (`API_WORKERS`), scipy + anthropic imported lazily (-89 MB each), `MALLOC_ARENA_MAX=2`
  (one process had grown to 744 MB): 1.8 GB -> 0.42 GB idle, 0.48 GB under 16-user load; 16 users p95 298 ms
  (budget 300) with an AI benchmark running on the same laptop. Guard test `test_footprint`.
- Imports: `INGEST_JOBS` (default 2, was 4 job slots); light jobs keep their own slots (`max_jobs = INGEST_JOBS + 4`).
- ULog reader maps the file (mmap) and keeps offsets in arrays, topics freed as parsed: 300 MB log import peak
  1.34 -> 1.1 GB (0.3 GB reclaimable file cache), same speed. Windows quirk: mmap resets the file position.
- Keycloak heap 512 MB cap (`KEYCLOAK_HEAP`); ClickHouse max half the RAM, mark cache 256 MB.
- Docs: performance.md "Running on a 16 GB laptop" (Docker Desktop: 8 GB, half the cores).

## 2026-12-10 (3) — Plots under load, compression, live breakdown
- Plot query at every zoom on the 67.7 M-sample run: 7–46 ms (budget 300); through the proxy 22–88 ms (1–20 ch).
- **Binary plot responses** for the web app (`access.series_response`, `Accept: application/x-redline-series`;
  decoded in `web/src/auth.ts`): JSON float formatting was 6 of ~10 ms API CPU per plot. SDK keeps JSON. Test:
  both formats carry identical numbers (`test_runs`).
- **nginx gzip** (JSON/CSV/JS/CSS, level 1): 20-ch plot 1.31 -> 0.52 MB, app bundle 760 -> 269 KB.
- Capacity ramp (back-to-back users): 16 users p95 340 -> 251 ms (now within budget), 123 q/s; 32 users 595 -> 411 ms.
  32 users is the 16-core laptop's limit with the whole stack + load generator on it (CPU per query triples);
  16 API workers +3 %, ClickHouse max_threads 2 +15 % q/s with the same p95 -> neither changed.
- Live push -> screen 10/11/15 ms (1/20/200 ch); API share ~4 ms, rest is Windows-Docker networking: left alone.
- Frontend: Cesium (4.7 MB) already lazy; main bundle cached forever, route splitting skipped.
- `capacity.py` sends the web app's Accept header.

## 2026-12-10 (2) — Performance round 2: ingest -26 %, exports 1.8x
- Measured on the real 300 MB PX4 log (67.7 M samples), in the worker container:
  | | before | after |
  |---|---|---|
  | 300 MB ULog ingest | 22.4 s | 16.5 s (1 GB ≈ 55 s, budget 120 s) |
  | ULog read (pyulog → own numpy data walk) | 5.3 s | 3.4 s, output identical (pyulog `==`) |
  | ClickHouse insert, 4 threads, build included | 8.4 M rows/s (RowBinary) | 12.5 M rows/s (Native) |
  | rollup | 2 materialized views (halved insert speed) | computed by the writer with numpy, same rows |
  | shared CSV export, 1.3 M rows | 3.5 s | 2.0 s, byte-identical |
- Rollup views dropped on startup; the writer's rollup = ClickHouse GROUP BY (test, buckets split across batches).
- Earlier "parse = 12 s" was cProfile overhead; real parse was 4.4 s. Insert was the bottleneck.
- Tried and rejected (measured): inserts in processes (24-35 s, pickling), 1-2 M-row batches, 2/8 threads, LZ4 body.
- Open: CSV export quotes negative numbers ('-0.5) by design of the injection test; pandas reads them as text.
- Next: ~3 s more is possible by skipping 1 s rollup rows for slow channels, but only with a per-channel rule
  (a channel half-covered by rollup would plot wrong); not done.

## 2026-12-10 — Performance: ingest, storage, live latency, run open, worker memory
- Measured first, all on real data (300 MB PX4 ULog, 67.7 M samples; 2,870-channel hexa flight; NI capture):
  | | before | after |
  |---|---|---|
  | 300 MB ULog ingest | 34.2 s | 22.4 s (1 GB ≈ 75 s, budget 120 s) |
  | ClickHouse insert (4 threads) | 3.0 M rows/s | 4.9 M rows/s (RowBinary straight into `samples`) |
  | min/max rollup on disk | 768 MiB | 205 MiB (`samples_rollup`: plain min/max + Delta/ZSTD) |
  | live push → browser, 1 / 20 / 200 ch | 23 / 37 / 166 ms | 10 / 11 / 17 ms |
  | open a 2,870-channel run | 67 ms | 30 ms |
  | worker idle after big ingests | 2.05 GB | 190 MB (one ingest per child process) |
  | plot p95, 16 users | 201 ms | 173 ms |
- Live: watchers get samples before storage; catalog stats in one executemany; agent streams every 20 ms, stores every 0.5 s.
- Raw sample codecs re-checked (DoubleDelta, Gorilla, FPC, ZSTD9): current ones within 2 %; left alone.
- Old rollup table migrates itself (worker startup copies `samples_minmax`, then drops it).
- Next: own vectorised ULog reader (pyulog's Python loop is 12 s of the 22 s); Postgres name sort on huge runs (~6 ms).
- Note: "sub-millisecond" end-to-end is not reachable through a browser (60 Hz paint = 16 ms; authenticated HTTP
  request through the proxy ≈ 4 ms on its own).

## 2026-12-07 (8) — Instruments: NI TDMS import, SDK instrument bridge, Connect > Instruments
- Nominal's 366 instrument drivers checked: 324 are the open-source pymeasure + QCoDeS libraries; ~190 matter for
  defense/maritime/space test (DAQ, PSU/loads, DMM, scopes, RF/spectrum/VNA, chambers, pressure/vacuum, flow, VESC).
- NI TDMS reader (api/app/tdms.py, own code from NI's format spec, no new dependency): segments, interleaved/big-endian,
  NI-DAQmx raw + Linear/Polynomial scales, cut-short last segment, waveform timing. Bit-identical to npTDMS on the real
  NI PCI-6133 capture (testdata, MIT) and, locally only (no licence), 6 Purdue liquid-rocket hotfire/cold-flow cDAQ logs.
- SDK `redline.instruments` (stdlib only): poll() for SCPI/pymeasure/QCoDeS readings (failing instrument skips a round),
  blocks() for hardware-timed DAQ (NI-DAQmx, LabJack), stamped by the card clock. Tested into a real push feed.
- Connect > Instruments: NI DAQ, Bench instruments (SCPI: Keysight, Tektronix, R&S, Rigol, Keithley, Siglent),
  LabJack, with real vendor logos; Connect creates the feed and shows the ready script for it.
- Not done: Dewesoft .dxd (closed format, needs Dewesoft's own DLL; Dewesoft exports TDMS/MDF4/CSV). Drivers need
  real hardware to validate live: none on the bench yet.
- Ops: after the Docker engine restart, host port 8123 (ClickHouse) also stopped answering: 3 rollup tests skipped
  until `docker restart redline-clickhouse-1`.

## 2026-12-07 (7) — Connect: real product logos + team sources
- Every app on Connect shows its official logo (QGroundControl, Mission Planner, MAVProxy, PX4, ArduPilot, OpenCPN,
  Signal K, OpenSky, Fintraffic, Python/LabVIEW/MATLAB/Telegraf, Flight Review), vendored in web/src/logos (sources listed in its README).
- Team sources (Mattermost, GitLab, Jira, Confluence, SharePoint, Teams, Slack) now also on Connect, not only Program > Connections.
- e2e connect: every logo loads offline + team sources visible; passes. Ops: after a Docker engine restart UDP 14550 lost
  its port forward; `--no-deps --force-recreate live` restores it.

## 2026-12-07 (6) — Hardening: scan 8x faster, no refresh pile-up, program-delete leak
- Health scan 267 s → 34 s on a 10-run-baseline flight: one ClickHouse query for all channels (`storage.fetch_channels`),
  one-sort quartiles in `learned.fit` (bit-identical to NumPy; test on real UAV-FD + ULog features).
  UAV-FD and ROAD (42 recordings) findings identical to before.
- Refreshes coalesce per run (Redis lock + generation counter): a burst of uploads = serial refreshes, last one always covered.
- Fresh runs show "Automatic findings: scanning…" (polls every 3 s); page views no longer start duplicate scans;
  a scan pending > 15 min (dead worker) is redone by the API. Ask AI says "still being computed".
- Migration 0023: CSV templates + calibration certs cascade with their program (deleted programs left
  "org-wide" templates that skipped the Mapping Wizard). Orphan templates removed.
  Note: orphan certs from before can't be told apart from real org-wide ones — check Settings > Calibration.
- Scan reads ClickHouse in ~2M-row batches: one query for a 60M-sample run peaked ~3 GB and OOM-killed the API;
  now 1.6 GB peak on the largest real run (67.7M samples, 19 s).
- Tests: 321 pass (new: refresh coalescing, pending scan, quantiles, bounded batches, program-delete leak).
  e2e: all 23 specs green (analyst + agents need the GPU model, run later).

## 2026-12-07 (5) — Hardening: on-prem names, sources stay current
- URL guard: `*.local` names allowed (range LAN servers like `jira.range.local`); the resolved address still decides
  (loopback / metadata / REDline's own services refused). Test with a resolver: LAN ok, 169.254 / 127 refused.
- Sources re-sync hourly (worker cron `sources_hourly`, minute 35): the AI's team context no longer goes stale
  after the first sync. Test: due after 61 min, not twice while queued.
- Verified: `deploy/smoke.py` OK on the rebuilt stack, worker registers both crons. Full suite 315 passed.

## 2026-12-07 (4) — Sources: Jira + Confluence Data Center, GitLab tested live
- **Jira** (DC 9.12) and **Confluence** (DC 8.5) connectors: issues (scope = project keys, JQL) and pages (scope =
  space keys, storage XHTML → text). Live: `deploy/integrations/atlassian_source.py` files REDline's real findings
  on real flight logs as Jira issues + Confluence test reports, connects both with PATs, search + the Analyst's
  team context find them by run name. Servers: `K:/redline-tools/atlassian` (compose, timebomb licences, 3 h).
- **GitLab** CE 17.5 live: `deploy/integrations/gitlab_source.py` pushes REDline's own history, an MR and issues
  from findings; 115 items synced. Fix found live: GitLab PATs go in `PRIVATE-TOKEN` (Bearer rejects some PATs).
- Fixtures `testdata/real/{jira,confluence,gitlab}_api.json` (pinned); tests `test_sources_atlassian.py`,
  `test_sources_gitlab.py`. Full suite 312 passed before the GitLab fix; source tests 8/8 after.
- **Blocked on you**: SharePoint, Teams, Slack need a real tenant (M365 developer tenant, Slack workspace) to
  verify; they stay listed as "coming" until then. On-prem hosts named `*.local` are still refused by the URL guard.

## 2026-12-07 (3) — Agents that work on their own + answers with evidence charts
- **Agents** (`api/app/agents.py`, migration 0022, Program → Agents tab): a lead saves an instruction and a trigger:
  every flagged run (worker queues it after checks + findings) or daily at an hour (arq cron, hourly). Each agent is
  its own read-only program member (service account), runs the Analyst's tool loop on the org's provider, stores
  reply + tool trace + citations + evidence, audits `agent.report`, posts through program webhooks (`agent.report`
  event). Presets: Investigator, Morning brief, Static fire reviewer. Run page shows "Agent reports".
- **Evidence**: every Analyst answer / agent report carries up to 3 charts built from the tools it actually called
  (failed check → channel + limit line + broken window shaded; then findings; then analysed channels) and
  "worked N s · K sources". `web/src/Evidence.tsx`.
- Tests: real Kenworth J1939 drive breaks TP-02 speed ≤ 50 → worker queues agent → org's OpenAI-compatible key used →
  report with evidence (limit 50, band) → webhook delivery; daily fires once. Full suite 310 passed.
  e2e `agents.spec.ts`: tab/presets/toggle/delete pass. **Not yet run live**: the model-backed e2e (GPU busy with
  the detector queue; run `npx playwright test e2e/agents.spec.ts` once Ollama is free).

## 2026-12-07 (2) — MCP server, team context for the problem finder, any AI provider with the org's own key
- **MCP** `POST /api/mcp` (`api/app/mcp.py`, MCP 2025-06-18 Streamable HTTP, JSON replies): the Analyst's 25 tools,
  read-only, for Claude / Cursor / any MCP client. Auth = REDline JWT or program API key, so the same RBAC applies;
  a key for one program sees only that program. Test: real ULog, handshake, tool calls, blocked cross-program read.
- **Team context**: `insights.team_context` ranks the program's source items (chat, issues, commits) for a run by
  the run's own vocabulary (name, file, asset, channels its findings broke; rare words count more) plus time near
  the run. Shown in `investigate`, the daily brief and Problems; wrapped as untrusted text. Test: real Mattermost
  alerts about the real `sample_imu` run are its top context; another program's run gets none.
- **AI provider per org** (migration 0021): Local, Claude (org key or the site's key), or any OpenAI-compatible
  endpoint (OpenAI, Azure, Gemini, Mistral, Groq, own vLLM) with the org's key, checked once, then sealed like source
  tokens. Refused when CONNECTORS_INTERNET=0. Analyst, MCP-driven work and the coming agents all use `provider()`.
- Full suite: 308 passed. **Not yet**: the provider settings UI (the Analyst panel still offers only Local / Claude).

## 2026-12-07 — Sources: chat / code / tickets searchable next to runs (slice 1: Mattermost + GitLab)
- **Connections → Sources** portal: real brand logos (vendored, `web/src/logos/README.md`), connect with URL + token,
  status / item count / Sync / Disconnect. Jira, Confluence, SharePoint, Teams, Slack listed as "Coming next" until
  each is verified against a real server.
- Backend `api/app/sources.py`: tables `sources` + `source_items` (migration 0020). Tokens sealed with AES-GCM
  (`CONNECTOR_KEY` in deploy/.env, bound to the org) and never returned. The token is checked before saving. The
  worker job `sync_source` swaps in the new index in one transaction. Only title, link and snippet are copied.
- ⌘K search and the Analyst's retrieval include source items (wrapped as untrusted text); external viewers and
  other orgs see nothing; every create / sync / delete is audited.
- **Real test** `deploy/integrations/mattermost_source.py` (Mattermost 10 in Docker, data on K:): REDline's own
  Slack-format alerts for 3 real flight logs posted into #flight-test (3/3), then Mattermost connected as a source →
  synced → ⌘K finds them with permalinks. The captured responses (`testdata/real/mattermost_api.json`) drive
  `tests/test_sources.py`; e2e `web/e2e/sources.spec.ts`. Full suite: 306 passed.
- GitLab fetcher is written (issues, MRs, commits) but **not yet run against a real GitLab**: next, when RAM allows.
- Next: GitLab live test → Jira/Confluence Data Center → MCP server (JSON-RPC on the API, API-key auth) →
  SharePoint/Teams/Slack (need a real tenant / workspace). Open: on-prem hosts named `*.local` are refused by the
  URL guard (mDNS rule); customer intranets often use them.

## 2026-12-07 — AI research: LLM judge, learned router (none merged)
- Local LLM as judge of the engine's findings (Qwen3-4B / Qwen3-8B, 4-bit, offline on the RTX 5070): the 8B keeps
  every finding (= engine); the 4B loses one SKAB catch. **Not merged.**
- Learned router (logistic regression on generic finding features, trained on the other 4 benchmarks): AUC 0.25–0.60
  on 4 of 5 → false alarms look different on every dataset; **not merged**. Learning from the same asset's own
  earlier verdicts works on ALFA (AUC 0.98) only.
- Running: open-weight time-series detectors (TSPulse zero-shot / fine-tuned, Chronos-2, TiRex, TimesFM, MOMENT)
  added to the engine, scored on all 5 benchmarks; merge only if one holds or beats every benchmark.

## 2026-12-05 (7) — More real apps tested + operating modes (not merged)
- **Node-RED 4.1** (K:/redline-tools/nodered): flow reads the real IMU CSV → push: 17,070 rows x 6 ch identical.
- **OPC UA**: asyncua server plays the real IMU CSV as a test-stand PLC → **Telegraf inputs.opcua** → push: every
  stored sample is a served value. **Fixed**: OPC UA node-id tag no longer pollutes names (`stand.accel_x`).
- **Yamcs 5.14** (Docker, own receive-only config): 303,493 real ESA OPS-SAT samples as CCSDS packets over its TCP
  TM link → Yamcs archive → REDline URL import of `exportParameterValues`: 9 ch identical, UTC start to the ms.
  **Fixed**: plain CSV with zoned ISO times (`...Z`) now keeps the run's wall-clock UTC start (was dropped).
- **OpenC3 COSMOS 7.6** (Docker, K:/redline-tools/cosmos-project, demo off): generated OPS-SAT target plugin, the same
  real CCSDS packets over a TCP interface -> COSMOS decom -> its QuestDB -> operator bridge exports long CSV -> REDline
  upload: 303,493 / 303,493 stored, 9 ch identical, UTC start exact. (COSMOS' live get_tlm_cnt stalls at 293,098
  while every row is stored: a COSMOS counter quirk, the test reads the DB.)
- Real-capture coverage confirmed: IRIG 106 Ch10 (KC-135 Heim D200, Heim GSS-100) with 1553 + ARINC 429, STANAG 4609.
- **Operating modes** (GMM on PCA of the learned state, k by BIC; finds ground vs airborne on UAV-FD with no names):
  per-mode yardsticks tried two ways; better on UAV-FD (3/6 healthy quiet vs 2/6) but worse on SKAB (5 vs 9 caught,
  4 vs 2 false-alarm runs) and ALFA (3/3 healthy flagged vs 2/3) -> **not merged** (rule: beat every benchmark).
- Not installable without a licence: LabVIEW, MATLAB (their push / .mat paths are tested).

## 2026-12-05 (6) — Engineer verdicts: the AI learns from ✓ Real fault / ✗ Normal
- Every automatic finding has a stable `fid`; `POST /runs/{id}/health/verdict {fid, verdict: fault|normal, note}`.
- **Normal** → look-alikes (same kind, channels Jaccard ≥ 0.5) on this asset's runs drop to info, past and future,
  unless they break > 2× harder than the judged one. **Fault** → look-alikes go critical with the engineer's note
  ("matches a confirmed fault (judged by …: ESC 3 desync)") and a Finding register record + `finding.created` webhook.
- Applied at once to the asset's other runs (metadata only, no rescan); run auto-accepted when every finding is judged.
- UI: ✓ Real fault / ✗ Normal on Ask AI > Problems and run Summary "Look here"; "learned from <run>" pill;
  per-asset track record (confirmed / dismissed).
- Tests: real hexa ULog (normal → info, fault → critical), API verdict → register → reviewed; e2e buttons visible.

## 2026-12-05 (5) — Ask AI > Problems: findings with no prompt + badge
- `GET /analyst/problems?hours=` (no LLM needed, works with the model offline): every run in the window across
  readable programs, worst + unreviewed first, lead findings, similar past runs, trends.
- Ask AI panel opens on a **Problems** tab (24 h / 7 d / 31 d), each run links to the run and has ✦ Investigate
  (sends a prompt to Chat). The **Ask AI** button shows a count of unreviewed problem runs and toasts new ones
  (refreshed every minute).
- Tests: API test on a real ULog ingest; Playwright e2e on the running stack (screenshot e2e-shots/ask-ai-problems).
- Research branch `conformal-engine` (threshold-free engine) is NOT merged: worse on 4/5 benchmarks; see the
  branch's PROGRESS entry.

## 2026-12-05 (4) — New real datasets: honest scorecard + what did NOT work
- Ask AI `daily_brief` (502ad6c): "what needs doing today" across all readable programs, worst + unreviewed first.
- New benchmarks (`deploy/integrations/benchmarks/`, replayed oldest-first like the product, data on K: only):
  - **SKAB** pump testbed (github.com/waico/SKAB, GPL-3.0 -> benchmark only, never in testdata): 8 sensors @ 1 Hz,
    34 faults (valves, leaks, imbalance, cavitation). **9/34 caught**, median 73 s, false alarms 2/34 runs.
  - **ALFA** fixed-wing UAV (CMU KiltHub 12707963, CC BY 4.0): 33 engine / control-surface failures judged.
    **5/33 caught**, median 8 s after failure; false alarms on **6/10 healthy flights** (each flight = a different
    mission: setpoints, magnetometer-vs-heading, position differ by design).
- Scorecard now: UAV-FD chipped prop 6/6 | ROAD CAN attacks 12/29 | ESA satellite 5/14 (1.4 FA days/month) |
  SKAB 9/34 | ALFA 5/33. The engine is strong on multi-channel vibration/relationship breaks, weak on
  (a) slow level drifts, (b) faults in the last few % of a run, (c) varied missions with < 10 runs.
- Tried and rejected (measured, reverted; patch kept outside the repo):
  - wider ESA windows 5 / 15 min: no extra catches, more false alarms.
  - keep slow levels (SLOW/CONTEXT off): ROAD 12->14 attacks but normal drives flagged 1/9 -> 7/9.
  - within-run normal (first third of the run as its own normal): SKAB +1, but a real 32-min ArduPlane flight
    with no history got 110 warnings (takeoff/climb != cruise). Unshippable.
  - worst-30-s-stretch judgement: ALFA 5->8 only at a margin that flags all 6 UAV-FD healthy flights; at a safe
    margin no gain.
- Root causes found for ALFA: only 299 of 1581 features survive (context/slow cuts + features not in every
  flight); at engine failure throttle 0.38 -> 0 for 15 s of a 133 s flight = below the "10 % of the run" bar.
- Next: flight-phase-aware normal (compare cruise with cruise: segment runs by learned operating mode, then
  judge each segment against the same mode in history) - fixes (b)+(c) and makes within-run viable.

## 2026-12-05 (3) — Learned-normal findings engine (no hard-coded fault lists) + Ask AI investigations
- User rule: findings must be learned from data, never from lists of errors / channel names / cause rules; show new
  results only through Ask AI (no UI changes for now).
- `learned.py`: per-second features (level, spread, rate, message rate, 8 spectrum bands for >= 100 Hz channels);
  each feature predicted from its 5 most related features on other channels (learned "what drives what");
  yardsticks from leave-one-out healthy runs; findings = channels breaking their relationships together, with
  "first to break" (likely origin) and which partners they stopped following. Transient detector: seconds where more
  channels jump than in any healthy second. Removed from health.py: HEALTH regex, subsystem/diagnosis rules.
- Runs the engine flags never join "normal"; `POST /runs/{id}/health/normal` (audited) teaches a new condition; a new
  unit with < 3 runs borrows the fleet normal (same program + format). Critical only with >= 5 runs of history.
- **Live**: liveagent scores each new second of a live run against its asset's history -> LEARNED event +
  `live.learned` connection event.
- **Ask AI tools**: `investigate` (findings + what changed + similar past cases + trends, one call), `asset_trends`
  (drift away from the learned normal, run by run), `what_changed` (config diff + parameter values never flown in a
  clean run = pre-test risk), `similar_cases` (earlier runs that broke the same channels + findings / comments /
  FRACAS root cause and fix engineers recorded).
- Real-data scorecard (`deploy/integrations/benchmarks/`, held out = judged only against earlier runs):
  - UAV-FD hexarotor (Zenodo 7648996): 10 % chipped blade 6/6, 5 % 5/6; healthy 2/6 quiet (5 x 73 s history; the
    rest carry real novelty: another site, a battery-voltage step). Wear trend healthy->5 %->10 % (motor 6):
    VIBE.VibeX only; all-healthy sequence: none.
  - ROAD CAN intrusion (ORNL, Zenodo 10462796, CC BY 4.0): **12/29** labelled attacks caught, each within ~1 s and
    naming the attacked ID (correlated-signal incl. masquerade 6/6, fuzzing 3/3, speedometer 3/6), was 6/29;
    8/9 normal drives quiet. Missed: coolant temp, reverse lights (binary), masquerade speedometer.
    (Commit 3582305's message says 15/30: miscounted; 12/29 is right.)
  - ESA-AD Mission1 (real satellite, Zenodo 12528696, 2001-2002, 1 day = 1 run, 1 min windows):
    - before recurrence: 13/14 anomalies "caught" but 712/730 days flagged (612 false-alarm days) - meaningless.
      A routine daily event (channel_1/2/3 jump ~61x) was always flagged, so no day ever joined the normal.
    - **recurrence** (`learned.mark_recurring`, product + benchmark): same channels broke together in >= 2 of the
      last 10 runs, at most 2x as hard -> info "recurring, seen in N of the last 10 runs", run joins the normal.
      Real anomalies on the same channels at ~300x stay faults.
    - after: **5/14 caught, 33 false-alarm days in 730 (1.4/month)**. The 9 missed produce no finding at all
      (slow multi-hour drifts: 1-min window + 10-day normal is too short-sighted) -> next: auto feature window.
- Ask AI with local qwen3:8b on a real faulty flight: calls `investigate`, answers in ~30 s; with only 3 runs of
  history the lead evidence is location, not vibration, and the 8B model stays generic. More history / a larger
  model sharpen it.
- Not done yet: within-run baseline when there is no history at all; maritime fault data (none public found yet);
  rocket data (needs a partner); feature window is 1 s (satellite benchmark scales time; product needs an auto window).

## 2026-12-05 (2) — AI insights: automatic run health
- Gap found: the AI had one detector ("did a level change near time T"). It could not find damaged props, frozen
  sensors, GPS loss, saturation, IMU disagreement. The 8B local model only reports what tools give it.
- Built `health.py`, runs after every ingest + `GET /runs/{id}/health` + analyst tool `run_health`:
  logged errors, dropouts, frozen sensors, saturation, spikes, redundant-sensor disagreement (angle-aware),
  health indicators vs the asset's earlier runs, **incidents** (channels failing together + the event before),
  **diagnoses** (vibration + control error above history -> prop/motor damage).
- Verified on real data: PX4 baro error; PX4 failsafe -> impact 18.6 s later (28 ch at t=459 s); UAV-FD chipped
  blade -> prop diagnosis, 0 of 4 healthy flights; nUWAy GNSS freeze 43.6 s; GoPro GPS loss 12 s; ArduPlane servos
  at travel limit; zero findings on parked truck, CTD, ISS, Ch10, ArduSub bench.
- AI eval (`deploy/integrations/ai_eval.py`, qwen3:8b local, offline): 5/7 -> **7/7** after incidents, diagnoses, and a retry while the model server loads (cold start 500 was a real user-facing bug).
- C: freed (pip/npm caches, LM Studio + Cursor leftovers, old temp): 0.25 -> 27 GB; Docker restarted. C: still shrinks with every rebuild (Docker disk image on C:) -> move it to K:.
  (old Claude scratch dirs in %TEMP%\claude ~2.5 GB, or move Docker disk image to K:) + Docker Desktop restart.
- Tests: API 285 passed / 4 skipped (3 = ClickHouse unreachable after the crash).

## 2026-12-05 — Quick fixes, CI smoke, pinned deps
- **Raw PX4 `ulog2csv` CSVs**: `timestamp` (boot µs) was read as seconds (times x10^6). Now µs; `time [ms]`, `t_us`,
  `*_ns` scale too. Real pyulog output pinned (`sample_sensor_combined_0.csv`); times == the ULog's exactly.
- **ADS-B callsigns**: `sbs_tcp` saves MSG,1 callsigns to run meta; map shows `EZY85MH (406B90)`.
- **Map**: ArduPilot CMD (waypoints), TERR / TERRAIN_REPORT, ORGN (EKF origin), HOME_POSITION no longer drawn as tracks.
- **CI `smoke` job**: compose up the real stack, Keycloak login, RBAC, audit, real-file ingest (`deploy/smoke.py` now
  asserts). Needs repo secret `REDLINE_LICENSE` (`python deploy/licence.py issue "CI" 365 50`); skipped until set.
- **Bug found by cache cleanup**: unpinned rebuild pulled fastapi 0.165.1 + opentelemetry-api 1.46 -> every request 500.
  Fixed: `api/constraints.txt` pins all deps (image + CI). Upgrade = bump, rebuild, pytest + smoke + Playwright.
- Docker: dangling images + build cache pruned (~65 GB inside the VM; volumes + other projects untouched).
- Step 9 (Yamcs/COSMOS): no real CCSDS packets found yet. ccsdspy files = simulated / constant fixtures; SatNOGS DB
  telemetry needs a token. Open: token from user, or search SatNOGS Network for a CCSDS-framing satellite.
- Tests: API 279 passed / 1 skipped; Playwright 23/23; smoke OK.
- Open (need user): drop demo accounts from site installs? installer format? Chrome uninstall (admin);
  move Docker disk image to K:.

## 2026-12-04 — Real third-party apps + real online data (integration testbed)
- Installed on K:/C: (`redline-tools/`): MAVProxy, Telegraf, Signal K (npm), QGroundControl, Mission Planner, OpenCPN.
  Scripts in `deploy/integrations/` (MAVProxy live relay, Telegraf push, Signal K decode cross-check, upload reporter).
- **Verified with the real apps**: MAVProxy -> live MAVLink feed; Telegraf -> HTTP push (6 ch x 17,070 samples = CSV rows);
  REDline's NMEA decode == Signal K's own decode on position/depth (0 mismatches on 3 real receiver captures).
- **Fixed**: push feeds dropped units (`accel_x [m/s²]` now name + unit); long-format CSV (`channel,timestamp,value`)
  rejected -> real ESA OPS-SAT telemetry (9 ch, 303,493 samples) ingests; **ArduPilot DataFlash `.bin` import**
  (pymavlink DFReader, GPS-clock UTC, FMT scaling; verified vs an independent byte walker) on a real ArduPlane flight
  (UnATRaP/NTUA, CC BY 4.0): full 38.8 MB = 374 ch, 9.5 M samples, 14 s; map track + mission waypoints.
- New real data: `opssat_ad_segments.csv`, `ardupilot_plane_20170710.{bin,param,tlog}` (pinned in `fetch_real.py`).
- Tests: 233 API.
- Open: UAV-FD real hexarotor `.mat` (needs scipy = new dep, ask), Signal K connector, space (CCSDS + TLE) slice,
  GUI apps (QGC / Mission Planner / OpenCPN) not yet driven with data; NASA SMAP/MSL bucket is access-denied.
- **Later the same day**: QGroundControl 5 and OpenCPN 5.14 driven with real data (MAVLink forwarding / NMEA relay into
  live feeds); `gyro[0]`-style array indices no longer read as units; **DataFlash multi-instance** (ArduPilot 4.x): `IMU`
  / `IMU[1]`, `XKF1` / `XKF1[1]` (EKF cores), `ESC[2]`... are separate channels instead of one zig-zag line; FMTU units
  (`m/s²`, `deg`, `°C`, `Pa`); a log with no GPS week no longer claims UTC. Real data: PinPoint ArduPlane 4.6.2 VTOL
  (Zenodo 23214783, CC BY 4.0), 4 MiB prefix pinned; full 86.8 MB flight on the live stack = 960 ch, ready ~28 s,
  map at the published site. Tests: 250 API passed / 1 skipped.
- **Every remaining catalog app driven with real data** (scripts in `deploy/integrations/`):
  - Mission Planner 1.3: AutoConnect (config.xml, restored) takes a real ArduPlane stream, records its own tlog;
    REDline ingests it, 1844/1844 positions identical. **Bug found + fixed**: pre-GPS-lock positions (lat -0.00003)
    drew the map track to 0,0; now anything within ~1 km of 0,0 is "no fix".
  - readsb (wiedehopf `5a43f40`, built in a throwaway image `redline-test/readsb`): real Mode S messages (TU Delft,
    EZY85MH) -> SBS :30003 -> **new live kind `sbs_tcp`** (dump1090 / readsb / PiAware / VRS) -> aircraft on the map.
  - AIS-catcher 0.71: real 162 MHz AIS IQ recording (sigidwiki) -> 13 CRC-valid sentences -> UDP -> nmea_udp feed,
    5 vessels at Aalborg. (Recording is 48 kHz: upsampled x2 + shifted to channel A, signal untouched.)
  - Edge agent (Rust): real 86.8 MB flight: offline -> kept; killed at chunk 35/83 -> resumed at 37; 32 Mbit/s under a
    40 Mbit/s cap; sha256 identical; MAVLink UDP capture -> tlog -> 217 ch.
  - Python SDK from a clean pip venv: upload, idempotent, data extremes, tag/search, TP fails on the real climb (206.6 m
    > 150), report, live push through a dead link -> fallback file -> resend, 200/200 samples.
  - PX4 Flight Review + URL connectors against the real services: sha256 identical to the pinned copies.
  - Tests: API 254 passed / 1 skipped; Playwright 23/23.
- **Approved + built (scipy, Signal K, space)**:
  - `.mat` import (scipy): Mission Planner's ArduPilot export (IMU_0 + IMU_label -> IMU.AccX / IMU[1].AccX, GPS-week
    UTC, MSG events) + plain workspace vectors with `time`. Real: UAV-FD hexarotor, chipped blade (Zenodo 7648996).
    Verified against a MAT v5 reader written from the spec. Upload picker now lists `.bin` + `.mat` (was missing).
  - Live `signalk_tcp`: subscribes to a boat's Signal K server (TCP 8375), SI units, own vessel + AIS targets on the
    map. Real signalk-server 2.38 fed real NMEA. Start it: `cd redline-tools/signalk && TCPSTREAMPORT=8375 node
    node_modules/signalk-server/bin/signalk-server -c K:/redline-tools/signalk-cfg`, then `signalk_feed.py`.
  - Space: CCSDS OEM (KVN) + TLE/SGP4 (`sgp4` dep), satellites on the map at orbit altitude. NASA JSC ISS
    ephemeris vs CelesTrak TLE agree within 2 km (EME2000/TEME -> ECEF -> WGS84).
  - Tests: API 276 passed / 1 skipped; lint clean. Playwright 22/23 then the Docker engine went down (below).
- **Blocker: C: disk full** (2 GB free). Docker Desktop's disk image is 154 GB on C: (all ClickHouse/MinIO data +
  images); the engine now answers 500. Fix: Docker Desktop -> Settings -> Resources -> Advanced -> Disk image location
  -> K:\ (moves it), then restart. Then re-run Playwright (resumable.spec passed alone, failed in the full run).
- Not doable: dump1090-fa / readsb `--ifile` exit before serving (0.36 s file) -> fed raw messages instead.
  Still open (need OK): Signal K connector, space slice (Yamcs / COSMOS / CCSDS / TLE), scipy for `.mat`.
- Gotchas: MAVProxy needs Python <= 3.12 + a Windows console; pymavlink on Windows binds its sending socket to the
  destination port, so same-host MAVProxy -> Docker UDP never arrives (remote senders are fine).

## 2026-12-02 — ROS 2 bags + 1 GB ULog re-measured
- **ROS 2 bag import** (`parsers.parse_ros2`, format `ros2`): `.mcap` and `.db3` single files via `rosbags`
  (new dep, pure Python, Apache-2.0). Every numeric field → `<topic>.<field.path>`, custom message types from the
  bag's own schemas, `header.stamp` time, quaternion → roll/pitch/yaw, REP 103 units, `/rosout` + String topics as
  events, GPS on the map; images/point clouds/maps skipped. Real data: nUWAy2 autonomous shuttle (MIT), first 120 s
  copied byte-for-byte to MCAP + SQLite3 (`testdata/real/nuway_shuttle_120s.*`). Full 72 MB bag: 5.6 M samples in 9.9 s.
  Through the compiled stack: ready in ~2 s, plot 20 ms. Bug caught: rosbags reads *every* topic when given `[]`.
- **1 GB ULog re-run** on the compiled build with rollups: 1,249 MB (4 real logs) in **85.1 s** (budget 120 s; was
  65.3 s before rollups). One 314 MB log: 24.3 s. No single real 1 GB public ULog exists (Flight Review caps ~300 MB).
- Tests: API 224 passed / 1 skipped (5 new ROS 2 tests).

## 2026-12-01 (4) — Ship binaries only: compiled API + offline licence
- API/worker/live image: `app` compiled by Nuitka 4.4.1 into one `.so`, no `.py` of ours in any layer (deps stage
  never sees `app/`; final `RUN` fails the build if one slips in). Migrations as `.pyc` (`sourceless = true`).
  Build ~2.5 min. `python -m app.x` does not work on compiled modules → live/backup use `python -c "from ... import"`.
- Licence (`app/licence.py`, `deploy/licence.py`): EdDSA-signed JWT (customer, exp, max_users) in `REDLINE_LICENSE`;
  enforced only in the compiled build (`__compiled__`). No/invalid licence → won't start; expired → 402 (health
  stays up); invites over the limit → 402. install.sh installs `redline.lic`; Helm takes it from the secret.
- Verified: compiled stack up, `deploy/smoke.py` passes (sign-in, CSV/ULog/BLF ingest, plots < 75 ms).
  Tests: API 219 passed / 1 skipped (10 new licence tests).
- Vendor signing key: `~/.redline/licence_signing_key.pem` on the build machine only. **Back it up offline.**
- Next: re-run the offline rehearsal with the compiled bundle; packaging choice (Linux `.run` / Windows WSL2 `.exe` / OVA).

## 2026-12-01 (3) — the 7 follow-ups
- Done + pushed: stale share comment (14), CI actions on Node 24, ingest 1 GB in 65 s (8: ULog read once,
  overlapped inserts), duration limits below/outside + gaps end a stretch (11), ASVS L2 re-review (master realm
  off public origin, bounded resumable uploads, non-root web, Helm fixes)
- **Capacity** (`deploy/capacity.py`, docs: performance#capacity): ClickHouse 1 s / 100 s min/max rollups
  (`samples_minmax`, materialized views, backfill on worker start), faster plot path. Single user p95 63 ms;
  8 back-to-back users p95 208 ms; server saturates ~90 q/s with 0 errors; 16 users during a 1.25 GB import p95 516 ms.
- **Offline install rehearsal** (`deploy/rehearse_offline.sh`): clean box, no network, LUKS2 Docker root → PASSED.
  Found + fixed 4 real bugs: fresh-install Keycloak crash (password policy vs demo users → hashed realm
  credentials), LUKS check with stacked mounts, "up" before sign-in worked, backup folder permissions on Linux.
- Compose: `restart: unless-stopped` everywhere (web exited when it started before Keycloak).
- Tests: API 204 passed / 1 skipped.
- Next / open:
  - 16+ back-to-back users exceed p95 300 ms: add a 0.1 s rollup level or ClickHouse CPU (decide with real usage)
  - CI does not start Keycloak: add a compose smoke job (would have caught the fresh-install crash)
  - Site installs still ship the 5 demo accounts with known passwords: decide (ask) whether the bundle drops them
    and creates one first admin with a generated password

## 2026-12-01 (2) — Review fixes: scoped limits, windowed rate, TLS, encryption at rest, resumable upload, codecs, UX
- **Scoped limits (finding 1)**: test point `scope` linked (default) | program, evaluation `window`
  (channel op value, zero-order hold), `test_point_runs` link table (migration 0018; existing points migrated as
  program → no verdict changed). Link at import (`test_points`), verdict matrix **Link** / ×, test card sync, live
  start. `PATCH /test-points/{id}`, `PUT|DELETE /test-points/{id}/runs/{run}`, `GET /programs/{id}/test-points`.
  Live redlines honour scope. Report shows scope + window and picks a linked evidence run.
- **Windowed rate (finding 3)**: slope between means of adjacent windows, O(n) cumsums, default 10 sample
  intervals. Real J1939 rpm: raw 26,487 rpm/s vs 2,127 rpm/s (100 ms). Checked against a plain-loop reference.
- **TLS (finding 4)**: web serves TLS 1.2/1.3 on :3443, self-signed ECDSA cert generated on first start (`tls`
  volume); Keycloak proxied on the same origin (`/realms`, `/resources`), so one cert, CSP `'self'` only, OIDC
  authority = page origin. `PUBLIC_URL`, `TLS_REDIRECT` (301 + HSTS), `TLS_HOSTNAME`. Admin console stays on :8080.
- **Encryption at rest (finding 5)**: MinIO `MINIO_KMS_SECRET_KEY` (new required .env key; installer generates it);
  API sets default SSE on raw + staging buckets. New 309 MB raw upload verified `AES256`. Installer refuses a
  non-LUKS Docker root unless `REDLINE_ALLOW_UNENCRYPTED=1`.
- **Resumable browser upload (finding 6)**: `POST /programs/{id}/uploads`, `PUT /uploads/{id}/chunks/{n}`,
  `POST /uploads/{id}/complete` on the edge chunk store (migration 0019: device or user owner). Browser: > 16 MB in
  8 MB SHA-256 chunks, back-off retry, resume after reload. E2E: real 309 MB log + 4 s offline → SHA-256 identical.
- **Codecs (finding 16)**: samples `t` DoubleDelta+ZSTD, `v` Gorilla+ZSTD; existing table altered at API start.
- **UX (findings 9, 15)**: program nav grouped Data / Test / Assets & lab / Program (same URLs; Autonomy only
  with segments); run Details → **Re-parse**.
- Docs updated (limits, campaign, import, install/TLS/encryption, API, glossary, audit, performance, review).
- Tests: API 198 passed / 1 skipped; browser 21/21 + new resumable spec (skips without testdata/bench).
- Ops: `deploy/.env` needs `MINIO_KMS_SECRET_KEY` (added locally). Dev sign-in now goes through
  http://localhost:3000/realms (Keycloak hostname = PUBLIC_URL).


## 2026-12-01 — Architecture review, product manual, AI Analyst model
- **Docs (`docs/`)**: Nominal-style manual. 26 pages: getting started; guides for data, test, live/edge, domain apps,
  collaboration, admin; glossary; file formats; API; system overview. Every claim checked against the code.
- **Architecture review** (`docs/architecture/review-2026-12.md`): 16 findings ranked. Open, in order:
  1 limits apply to every run/whole run (Critical), 3 raw-slope rate checks, 4 no TLS on single-server install,
  5 no encryption at rest, 6 non-resumable browser upload, 16 no ClickHouse codecs (-41 % storage measured),
  8 single 1 GB file 2.1 min, 9 program page 17 tabs, 11 duration variants, 14/15 small UX.
- **AI Analyst**: root cause of wrong answers was Ollama's silent 2,048-token prompt truncation (now detected, 503).
  Default qwen3:8b (12k context on 8 GB GPU, reasoning off, 1,200-token output cap). Optional Claude provider
  (claude-opus-5-5) behind two gates: site ANTHROPIC_API_KEY + Org Admin switch (migration 0017), audited.
  Nominal does not publish Analyst's model.
- Tests: API 195 passed / 1 skipped; browser 21/21.
- Next: finding 1 (scoped limits) + finding 3 (windowed rate), then TLS + encryption at rest.

## 2026-11-30 (4) — Real 1 GB ULog ingest benchmark + Connect status
- `deploy/bench_ulog.py`: 4 genuine PX4 Flight Review logs (2 h VTOL/quad flights, 4 airframes, SHA-256 pinned in
  `testdata/bench/SHA256SUMS`, files gitignored; public logs cap at ~300 MB so no single real 1 GB ULog exists).
- Found: ingest jobs ran as threads in one process → GIL → 4 uploads shared ONE core (131 s, FAIL).
  Fix: `worker.parse_run` runs ingest in a spawned process pool (crashed child → fresh pool + retry).
- Result, worker capped at 8 CPUs: **1,249 MB / 285 M samples in 89.1 s → PASS (< 120 s)** (`docs/bench-ulog-1gb.json`).
  Single 314 MB log: 40.5 s (one core) → a single 1 GB file would be ~2.1 min: next is parsing one file's topics in parallel.
- Connect page: app cards show Waiting → Connected (data in last 10 s) → No data → Disconnect; survives reload.

## 2026-11-30 (3) — P12 Analyst AI Hardening, 1 GB Streaming Ingest & Pen-Test Security Hardening
- **P12 Analyst AI Hardening** (migration `0014_analyst_hardening`):
  - Persistent multi-turn sessions (`AnalystSession`, `AnalystMessage`): `GET /analyst/sessions`, `GET /analyst/sessions/{id}`, `DELETE /analyst/sessions/{id}`, `POST /analyst/ask` (plus `/analyst/chat`), strictly scoped to `(org_id, user_id)` (404 to other users/orgs) with bounded turn window.
  - Air-gapped BM25 RAG (`api/app/analyst_rag.py`) across `Requirement`, `TestPlan`, `TestPoint`, `Procedure`, `Finding`, and `Run` notes/tags, plus 5 new read-only tools: `search_specs`, `get_run_events`, `get_verification_matrix`, `get_procedure_executions`, `suggest_workbook`.
  - Prompt-injection & untrusted data defense (`<untrusted_telemetry>` delimiters, tag-breakout stripping, `injection_flags`, per-user sliding-window rate limit, `AuditLog` tracking `session_id`, `tools_called`, `grounding`) and citation/numeric grounding verifier (`verified_ids`, `unverified_ids`, `grounded`).
  - Upgraded `web/src/Analyst.tsx` + `styles.css` with session history selector, New/Delete session controls, grounding verification pills, clickable citations, and 1-click "Save workbook".
- **1 GB Streaming Ingest Verification**:
  - Bounded-memory streaming parsers (`parse_stream`, `parse_csv_stream`, `parse_can_stream`, `parse_ulog_stream`) + `FLUSH_BATCH_SAMPLES = 500_000` batch flushing in `worker.py` & `storage.py` with exact `t_start_ns`, `t_end_ns`, `sample_count`, and per-channel `(v_min, v_max, v_mean)`.
  - `deploy/bench_1gb.py`: the real 4 MB `sample_imu.csv` repeated 456× with re-stamped time to 1,074.5 MB (a streaming memory/throughput test, not a real 1 GB recording; CSV path only — a real 1 GB ULog is still to run; 46,703,520 samples, 6 channels, 94 flushes): **41.27 s** (26.0 MB/s, 1.13 M samples/s), **132.4 MB** peak Python heap, **286.5 MB** peak OS RSS (`docs/bench-1gb.json`).
- **Pen-Test & ASVS L2/L3 Security Hardening** (`api/app/security.py`):
  - CSV formula injection neutralization (`sanitize_csv_cell`) across `/audit/export.csv`, `/programs/{id}/verification.csv`, `/shared/{id}/export.csv`.
  - Enhanced SSRF guard (`validate_external_url`) blocking obfuscated IPv4 (`2130706433`, `0x7f000001`, `0177.0.0.1`, `127.1`), IPv4-mapped IPv6 (`::ffff:127.0.0.1`), credentials, and non-HTTP schemes.
  - Strict filename/path-traversal sanitization (`safe_filename`), `Cache-Control: no-store` on sensitive endpoints, generic 500 error handler (no trace/SQL leaks), and cross-program `test_point_id` IDOR fix in `rangetest.py`.
- Tests: **165 API passed** (1 Postgres-only trigger test skipped on sqlite), `ruff check` clean, `web` `tsc && vite build` clean.

## 2026-11-30 (3) — Remaining Defense Apps + P10 Autonomy Data
- **Flight Test Cards**: sortie cards (`FTC-001`) with preflight checklist, test points, limits, abort criteria, status state machine (`draft → briefed → active → debriefed → closed`), check-result sync onto card points, printable HTML sortie card (`migration 0014`)
- **FRACAS**: failure → root cause → corrective action → retest/waiver → closed state machine (`closed` requires `root_cause`, `corrective_action`, and either a `ready` `retest_run_id` or audited `waiver_reason`), printable HTML report
- **Calibration Manager**: sensor certificates (`channel_pattern` globs + asset link + expiry), run calibration audit (`GET /programs/{id}/calibration-check`), blocks procedure execution start (`409`) when active/linked sensor calibration is expired unless `override_expired=true` by `org_admin`/`program_lead` (audited)
- **HIL Bench Manager**: HIL bench inventory + bookings with overlap conflict detection (`409`), HIL-vs-flight comparison (`RMS error`, `peak diff`, `mean bias` across shared channels)
- **P10 Autonomy Data**: label schemas, time-series `DataSegment` annotation + band overlays on plots, auto-proposal from real telemetry (PX4 `nav_state`/climb/descent, J1939 CAN overspeed & ABS braking, STANAG 4609 target lock, static-fire burn), curated dataset locking approved segments with per-segment raw SHA-256 lineage, real sample export (`export.json` / `export.jsonl`)
- **UI**: `DefenseOps.tsx` + `Autonomy.tsx` wired into `Program.tsx` tabs, `#/autonomy` Autonomy Data Studio sidebar link, and `Runs.tsx` inline segment labeling + calibration status badge

## 2026-11-30 (3) — Maritime Suite (full vertical slices, real data only)
- Parsers (`api/app/maritime_parsers.py`): Sea-Bird `.cnv` CTD (metadata headers, UNESCO depth, temp, conductivity, salinity, O2, sound velocity), Triton `.xtf` Sonar (pure stdlib `struct`, ping nav + backscatter channels + waterfall downsampler), and NMEA 2000 (`canboat` JSON + Actisense raw `.n2k` text for PGNs 127250/127251/127257/128259/128267/129025/129026/129029/130306/130310/130311)
- Real datasets pinned in `testdata/real/` (`SHA256SUMS`, `testdata/fetch_real.py`): `seabird_sta0860.cnv` (R/V Dr. Fridtjof Nansen), `seabird_dpirx003.cnv`, `sonar_rtsys_001.xtf` (RTSYS 455 kHz Delaware Bay), `n2k_susteranna2020.n2k`, `n2k_canboat_json.json`
- DB & Migration `0014_maritime.py`: `VesselProfile`, `VesselLog`, `SeaTrialReport`; `AssetKind` expanded with `uuv`, `usv`, `auv`
- Maritime Analytics & API (`api/app/maritime.py`): Vessel Record & Maintenance Scheduler (auto running hours + hull vibration slope), Sea Trial Auto-Validation & Certification HTML (raw SHA-256), Nav Drift Analyzer (GPS vs DR ENU + CEP50/95), Dive Profile Analyzer, Acoustic Signature & Hull Vibration PSD, Endurance & Battery, Comms Link Quality, Sonar Waterfall Viewer, Weather Overlay correlation, Planned vs Actual Route XTE
- Frontend (`web/src/Maritime.tsx`): `#/maritime` Sea & Maritime Operations Center + `Maritime` tab in `RunView` (sonar waterfall canvas, planned-route Cesium overlay, drift/dive/PSD plots, certification export)
- Tests: `api/tests/test_maritime.py` (8 real-data test suites covering parsers, analytics, vessel records, certification HTML, cross-org 404, RBAC 403, audit log)

## 2026-11-30 (2) — six more slices
- P5 Share Portal: grants to a person / external org, channels + time window, expiry, revoke, watermark (view + CSV),
  every grantee access in the owner's audit log; demo govt-lab external user
- STANAG 4609: MPEG-TS + MISB ST 0601 KLV (checksum-verified, non-standard tag lengths reported), PTS alignment,
  H.264 remuxed by ffmpeg (stream copy) in the worker image, sensor footprint + line of sight on the map (real Day Flight)
- P6 Program Tracker: milestones (timeline, overdue, plan-gated), 5×5 risks, progress from real check results
- Mission Replay tab: map follows playback, line of sight at the cursor, video + signals + events on one timeline
- P7 Edge Agent: Rust static 2 MB binary — folder watch + MAVLink UDP → tlog, store-and-forward, resumable SHA-256
  chunks, bandwidth cap, Ed25519-signed device identity; device registry + Edge devices tab; CI job
- P11 Hardening: Helm chart (lint + kubeconform clean), offline bundle + installer, backup + restore drill (6/6 checks on
  185 M samples / 341 raw files), load test (p95 201 ms @16 users after --workers 4), ASVS L2 review + 7 fixes
  (password policy, rate limit, HSTS, pip CVEs, share pre-ticking, MP4 magic check)
- Tests: 142 API, 4 Rust, 19 browser suites

## 2026-11-30 — six slices, all on real recordings
- Charts: Nominal time-series style — rows on one time axis, legend column (row / axis / value at cursor, click to
  hide), labelled step strip, grouped event badges, wall-clock UTC axis, hover tooltip, + Add channel
- Video Sync (P4): GoPro MP4 = run (stdlib GPMF: GPS with fix only, accel, gyro, UTC) + its own video; attach range
  videos with offset; Range streaming via short-lived signed links; video follows timeline / hover / playback
- Mapping Wizard + lab templates: real HANARO static-fire DAQ exports (transposed headerless load cell, ';' pressure
  logger on local time) → calibrated channels; templates auto-apply on every ingest path (migration 0009)
- Requirements tab: GSQR verification matrix UI (essential/desirable, verdicts, sign-off, evidence SHA-256, CSV, report)
- Static Fire (P3): tare, spike-proof burn window, impulse, class, Isp, pressure aligned by ignition, Welch PSD, ringing
  + hang-fire checks, motor-to-motor, report. Impulse matches the HANARO team's own result (6414.6 vs 6411.1 N·s);
  TMT I284W 1997 vs 1999 both I-class
- P9: IRIG 106 Ch10 (TMATS, time F1, 1553 F1, ARINC 429 F0), ARINC 429 standard labels, program ICD import (CSV),
  re-parse to apply. Real KC-135 recording decodes to Edwards AFB (34.92 N 117.89 W, ~2285 ft baro altitude)
- Tests: 131 API, 14 browser suites
- Next: STANAG 4609 KLV video, Share Portal, Program Tracker, asset QR (needs QR library approval), BCD 429 / 32-bit 1553

## P0 — Foundation ✅

### Done (2026-11-29)
- Monorepo: `api/`, `web/`, `deploy/`, CI
- API: Keycloak JWT validation (RS256, iss/aud/exp), org from `/orgs/<slug>` group, JIT user/org provisioning
- Orgs, programs, members; RBAC (realm roles) + program membership; deny by default; cross-org → 404
- Audit log: every write + login + export, who/what/when/IP; CSV export; Postgres trigger blocks UPDATE/DELETE/TRUNCATE
- Alembic migration 0001; health `/health`, `/health/ready`
- Docker Compose: Postgres 16, Keycloak 26 (realm import, PKCE client, demo users), ClickHouse, MinIO, Redis, api, web
- Web: OIDC PKCE sign-in, programs, members, audit log; iOS glass theme; fonts vendored
- Tests: 6 pass locally (sqlite) + append-only trigger test on Postgres in CI
- ✅ Verified end-to-end on Docker (`python deploy/smoke.py`): real Keycloak PKCE login → create program → add member → RBAC 403s → audit rows with IP → CSV export; Postgres rejects DELETE on audit_log
- Invite-only accounts (like Nominal): Org Admin → People → Invite; API creates the Keycloak user via service account (org group + role); emails a set-password link if SMTP exists, else one-time temp password + forced change at first login; invitees can be added to programs before first sign-in; audited
- Renamed product to **REDline** (realm `redline`, clients `redline-web`/`redline-api`)
- Black Nominal-style UI with dark glass + red accent; System page: live status of Postgres/Keycloak/ClickHouse/MinIO/Redis + console links
- MinIO image: Docker Hub/Quay images are gone (MinIO stopped publishing in 2025) → using `cgr.dev/chainguard/minio`

## P1 — Data Core

### Done (2026-11-29) — slice 1
- Upload (`POST /programs/{id}/runs`) → SHA-256 → MinIO bucket `raw` (object lock: immutable) → arq job
- Worker (`worker` service): parse → ClickHouse `samples(run_id, channel_id, t DateTime64(9), v)` + channel catalog in Postgres; idempotent (re-parse clears first); failures marked with error, `POST /runs/{id}/reparse`
- Parsers: CSV (time col in s or ISO-8601, units from `name [unit]`), PX4 ULog (pyulog)
- Same file twice in a program → same run (dedupe on sha256)
- `GET /runs/{id}/data`: min/max downsampling per time bucket, any zoom
- UI: runs table with live status, run view with channel search, stacked uPlot charts, synced cursor + drag-zoom across all charts
- Access: upload = program lead / test engineer / org admin; external viewers blocked until grants (P5)
- Measured on laptop Docker: 100 MB ULog (13.4M samples) ingested in 8.7 s (packed RowBinary inserts, was 13.4 s) → 1 GB ≈ 1.6 min incl. upload; plot queries 18–69 ms at any zoom
- Parsers: MAVLink .tlog (pymavlink, units from message defs), CAN candump .log / Vector .blf decoded via DBC (cantools + python-can, units from DBC); DBC stored immutably next to the log

### Done (2026-11-29) — v0.2 production pass
- Connected data: assets (vehicle/motor/sensor/spacecraft/vessel + serial), runs linked to assets, tags, notes, per-channel mean
- Fleet trend `GET /fleet/trend`: per-run min/mean/max of a channel across runs (per asset) → Assets & fleet page with chart
- Global search `GET /search` (programs, runs incl. tags, channels, assets; wildcards escaped) → Ctrl+K command palette
- Home dashboard `GET /home`: stats + recent runs across all readable programs
- UX: real URLs (#/runs/<id>, deep links, back button), breadcrumbs, drag-drop upload with progress bar, toasts,
  empty/loading states, run metadata bar (asset, tags, notes), run A vs B overlay (time-aligned), live cursor values
- Ops: JSON access logs + X-Request-ID, CSP + security headers, immutable asset caching, streamed upload proxy
- `deploy/seed_demo.py`: realistic demo workspace through the public API
- Strategy saved in `docs/STRATEGY.md` (4 levels, 10 features, verticals, build order)

### Done (2026-11-29) — P2 Range Test + formulas + workbooks + SDK + AI Analyst
- **Linked chain**: requirement → test plan → test point (+limits) → check result → finding → report
- Limits: min / max / range / rate-of-change / exceedance-duration; exact over every sample, first violation window
- **Auto-checks on every upload** (worker pipeline) and re-check of all runs when limits/formulas change
- Closure sign-off only against a run where every limit passed; reopen; all audited
- Findings with severity, comments, resolve; raised from a failed check (linked to run + time window)
- HTML test report: requirements traceability, observed values, sign-offs, findings, raw-file SHA-256
- **Formula channels** (safe AST language: math, rolling_mean, derivative, integral; ch("name")) computed on
  every run automatically, usable in plots/limits/fleet trends; dependency-ordered
- **Workbooks**: saved channel sets, apply to any run in the program
- **Python SDK** (`sdk/`, stdlib only, OAuth device login): upload/wait, data by name, plans, checks, report, ask()
- **AI Analyst**: local LLM (Ollama llama3.1:8b on the RTX 5070) with tool calls on our own API, run as the
  asking user; tools: search, runs, channel stats, compare, PSD, fleet trend, checks, plan status; audited
- **Real data**: genuine PX4 flight logs in `testdata/real/` (SHA-256 pinned); units from PX4 naming,
  vehicle/firmware info, vehicle-logged events (clickable timeline), GPS UTC start; demo seed + synthetic sample
  files removed
- Perf on real logs: 2,055-channel PX4 log 6.9 s → 0.7 s (multi-channel batched inserts)
- Tenancy: your org `redline` (real work) vs `demo` (automated smoke test only)

### Done (2026-11-29) — Connections + enterprise foundations + UI redesign + browser tests
- **Connections tab** per program (how other systems plug in):
  - API keys = program-scoped service accounts (hash-only storage, prefix lookup, expiry, revoke, last-used, audited);
    existing RBAC applies unchanged; curl + SDK snippets shown once
  - Webhooks: transactional outbox → worker delivery, HMAC-SHA256 signature, exponential backoff (6 tries),
    delivery log, JSON or Slack format; events run.ready / run.failed / checks.failed / finding.created /
    testpoint.closed / import.done
  - Data sources: PX4 Flight Review search + one-click import (real public flights), import from any http(s) URL;
    SSRF guard (blocks loopback/link-local/metadata, re-checked on every redirect), size cap, provenance on the run,
    in-flight dedupe, retry endpoint; `CONNECTORS_INTERNET=0` disables internet sources on air-gapped installs
- Shared ingest path for upload / API key / SDK / connectors (checksum → dedupe → immutable raw); savepoint makes
  concurrent identical uploads race-safe
- Prometheus `/metrics` (requests, latency histogram, runs by status, webhook deliveries), not exposed via nginx
- SQLite tests now enforce foreign keys like Postgres (caught a real ordering bug)
- **Real data**: real PX4 flights imported from review.px4.io (CubeOrange+ hexa 1,653 ch; CUAV X7 Pro hexa 65 MB,
  2,615 ch, 31 vehicle events)
- **UI**: monochrome Apple-style glass design system, Geist + Geist Mono, white accent / red only for failures,
  no horizontal overflow anywhere, plot-first run page with smart default channels, compact vehicle info
- **Browser tests (Playwright)**: `journey` (login → program → real upload → plot → limits/verdict → finding →
  API key used externally → search → AI) and `tour` (every screen, no horizontal scroll, screenshots)
  → `cd web && npx playwright test` against the running stack

### Done (2026-11-29) — Live Ops (P8 core) + Flight Review-style engineering views
- **Live feeds = live runs**: samples land in ClickHouse as they arrive; "Stop & save" turns the session into an
  ordinary run (formulas, full checks incl. duration, reports, compare). Sources:
  - HTTP push: InfluxDB line protocol (Telegraf → Modbus/OPC UA/MQTT/SNMP/serial…) or JSON; SDK `live_stream().enqueue()`
    with background batching + JSONL fallback file on link loss (Nominal streaming-style)
  - MAVLink UDP 14550-14559 (QGC/MAVProxy forwarding, SITL, telemetry bridges) via new `live` agent container
  - OpenSky ADS-B air picture over a bounding box (internet connector, gated by CONNECTORS_INTERNET)
  - Replay of a recorded run at 1-10x on today's clock (skips PX4 boot lead-in; vehicle events replay in time)
- Live redlines: open test-point limits (min/max/range/rate) evaluated per batch → alert on the live view,
  REDLINE event on the run, `live.redline` webhook (Slack) — throttled 1/limit/10 s
- WebSocket fan-out via existing Redis pub/sub (no new service); token sent as first message, not in URL
- **Live operations page**: every feed across programs, health (live/quiet), headline value + sparkline, redline count
- **Flight report** (default run view): PX4 Flight Review panel set — altitude, roll/pitch/yaw estimate vs setpoint,
  rates, position/velocity, RC, actuators, IMU, vibration, battery, GPS, CPU; flight-mode bands from nav_state;
  derived attitude in degrees from quaternions at ingest
- Fixed (found by real use): ClickHouse client shared across worker threads (concurrent parses failed)
- Tests: 76 API (+8 live) · Playwright 3 suites (journey, tour, live)

### Done (2026-11-29) — Real data only, everywhere (tests included)
- Synthetic generator `testdata/make_testdata.py` deleted; every test, smoke and browser run uses genuine recordings
  fetched + SHA-pinned by `testdata/fetch_real.py` (see testdata/real/README.md):
  PX4 hardware logs (AUAV-X2.1, Pixhawk 4 Pro, Pixhawk 6X hexa flight from review.px4.io), ArduSub UUV MAVLink tlog,
  2015 Kenworth T660 J1939 capture (Colorado State Univ.) + SAE J1939 DBC (CSS Electronics, MIT), real PX4 Flight
  Review search response; CSV/BLF are format conversions of those recordings
- PX4 SITL log removed from test data (simulator output is not real data)
- Engine tests compare checks/formulas/PSD against independent numpy references on real signals
- Real data exposed + fixed: CAN decoding of J1939 DBCs (match by PGN, any source address; drop 0xFE/0xFF
  "error / not available" values), line protocol silently dropped invalid fields (now rejected with line number)
- Smoke now ingests every real format through MinIO → worker → ClickHouse (all < 2 s, plot queries < 35 ms)

### Done (2026-11-30) — Live map · AI watch · Procedures (Level 3)
- **Live map** (CesiumJS engine, lazy, offline NaturalEarthII, monochrome + range grid): vehicle track per run
  (fused > raw GPS, PX4 + MAVLink), every ADS-B aircraft, pushed lat/lon feeds; follows the plot cursor; on run
  report, live view and one operations map of all live feeds. Zero external requests (asserted in e2e); strict CSP kept
- **AI watch**: robust change (≥3σ vs baseline) + dropout detection over every channel in one ClickHouse query;
  live agent posts WATCH events every 10 s; analyst tool `detect_anomalies`; `GET /runs/{id}/watch`;
  "Ask AI what changed". SQL path == numpy reference on the real truck (asserted in smoke)
- **Procedures**: define checklists per program; conduct on live feeds (server clock) or recorded runs (plot cursor);
  step windows + pass/fail/skip + notes stamped on the run (STEP events, bands on every plot), audited; migration 0007
- Fixed: programs created after login looked read-only until reload (shell now refetches unknown programs)
- Tests: 90 API · Playwright 5 suites (journey, tour, live, map, procedures) — all on real recordings

### Done (2026-11-30, later) — Maritime core · shell · Import · Config Tracker (roadmap v2 in docs/ROADMAP.md)
- **Maritime**: NMEA 0183 + AIS decoder (stdlib), files + live UDP 10110-10119, live AIS ships (Digitraffic),
  named vessels on the map, marine panels/tiles. Tested on gpsd's real receiver captures + reference AIS decodes
- **Shell**: classification banner (CLASSIFICATION env), top bar (program switcher, search), shortcuts
- **Import**: files/folders drop, format from first bytes, DBC pairing, asset from PX4 sys_uuid, queue + outcomes
- **Config Tracker**: all parameters + in-flight changes per run, diff vs any run / previous on the vehicle
- Fixed: map crash when feeds span continents; route shadowing (/runs/recent); CSV sniff with UTF-8 units
- Tests: 106 API · Playwright 7 suites — real data only

### Next
1. Real CAN / MAVLink / static-fire logs from your vehicles (needed to validate those decoders on real data)
2. Level 3: procedures (step-by-step test execution linked to time windows) + live ops (MAVLink UDP → live plots/redlines)
3. P3 Static fire: thrust curve metrics (burn time, total impulse, peak/avg), PSD view, motor-to-motor compare
4. Platform: chunked resumable upload, per-dataset grants (Share Portal), Keycloak login theme, stronger local model
   for the Analyst (e.g. qwen2.5:14b-instruct) once GPU budget allows

### Blockers
- Decide long-term object store source: Chainguard MinIO (latest-only free tier), build MinIO from source, or an S3-compatible alternative (needs your OK — stack change)
- Dev stack is HTTP; TLS + Keycloak prod mode scheduled for P11
