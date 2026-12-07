import "uplot/dist/uPlot.min.css";

import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { DragEvent, FormEvent, KeyboardEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";

import { RunAgentReports } from "./Agents";
import { api, oidc } from "./auth";
import { ago, Asset, Chan, fmtBytes, fmtDur, go, Me, Run, toast } from "./lib";
import { limitText } from "./Plans";
import { TrackMap, useHasTracks } from "./Map";
import { ProcedurePanel, stepBands, useExecutions } from "./Procedures";
import { RunSummary } from "./Summary";
import { ConfigPanel } from "./Config";
import { Icon } from "./Icons";
import { isMaritime, MaritimeRunTab } from "./Maritime";
import { hasThrust, StaticFireTab } from "./StaticFire";
import { ShareButton } from "./Share";
import { RunCalBadge } from "./DefenseOps";
import { RunLabelBar, segmentBands, useRunSegments } from "./Autonomy";
import { useVideos, VideoAttach, VideoPanel } from "./Video";
import { Mapping, MappingWizard, needsMapping, Preview } from "./Wizard";
import { envelope, Panel, ReportPanel, seekPlots, useReport } from "./Views";
import { clock, LogsPanel, PanelFrame, Timeline, ValueTable } from "./Workbook";

type Series = { t: number[]; min: number[]; max: number[] };
type RunDetail = Run & { channels: Chan[]; info: Record<string, string>; tmats?: string; events: { t: number; level: string; text: string }[] };
type Check = { id: string; plan: string; plan_id: string; test_point: string; test_point_id: string; test_point_title: string;
  limit: { channel: string; kind: string; lo: number | null; hi: number | null; window_s: number | null }; passed: boolean | null; detail: string; t0: number | null; t1: number | null };
type Workbook = { id: string; name: string; channels: string[] };
type DataResp = { t0: number; t1: number; channels: Record<string, Series> };

const ACCEPT = ".csv,.ulg,.tlog,.log,.blf,.nmea,.txt,.dat,.tsv,.mp4,.eng,.ch10,.c10,.ts,.mpg,.m2ts,.cnv,.xtf,.n2k,.mcap,.db3,.raw,.json,.bin,.mat,.oem,.tle,.tdms";
// What engineers open first, per domain (PX4/MAVLink flight, CAN motor). Falls back to the most active signals.
const PREFERRED = [
  "vehicle_local_position.z", "vehicle_local_position.vz", "battery_status.voltage_v", "battery_status.current_a",
  "sensor_combined.accelerometer_m_s2[2]", "GLOBAL_POSITION_INT.relative_alt", "VFR_HUD.alt", "SYS_STATUS.voltage_battery",
  "MotorStatus.Thrust", "MotorStatus.ChamberPressure",
];
function defaultChannels(chans: Chan[]): string[] {
  const byName = new Map(chans.map((c) => [c.name, c]));
  const picked = PREFERRED.map((n) => byName.get(n)).filter((c): c is Chan => !!c && c.v_min !== c.v_max).slice(0, 3);
  if (picked.length) return picked.map((c) => c.id);
  return chans.filter((c) => c.v_min !== c.v_max && !c.formula).sort((a, b) => b.sample_count - a.sample_count).slice(0, 3).map((c) => c.id);
}
const isCan = (name: string) => /\.(log|blf)$/i.test(name);

/** XHR (not fetch) so we get upload progress for multi-GB files. */
const CHUNKED_ABOVE = 16 * 1024 * 1024; // larger files go up in chunks that survive a dropped link
const CHUNK = 8 * 1024 * 1024;

const hex = (buf: ArrayBuffer) => Array.from(new Uint8Array(buf), (b) => b.toString(16).padStart(2, "0")).join("");
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

/** Upload one file. Small files: one request. Large files: 8 MB chunks, each SHA-256 checked by the server,
 * retried with backoff when the link drops, and resumed from the server's list after a reload. */
export async function uploadRun(programId: string, file: File, dbc: File | null, onProgress: (pct: number) => void,
  mapping?: Mapping, testPoints: string[] = []): Promise<Run> {
  if (file.size > CHUNKED_ABOVE) return uploadChunked(programId, file, dbc, onProgress, mapping, testPoints);
  const user = await oidc.getUser();
  const body = new FormData();
  body.append("file", file);
  if (dbc) body.append("dbc", dbc);
  if (mapping) body.append("mapping", JSON.stringify(mapping));
  if (testPoints.length) body.append("test_points", testPoints.join(","));
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api/programs/${programId}/runs`);
    xhr.setRequestHeader("authorization", `Bearer ${user?.access_token}`);
    xhr.upload.onprogress = (e) => e.lengthComputable && onProgress(Math.round((e.loaded / e.total) * 100));
    xhr.onload = () => {
      const json = (() => { try { return JSON.parse(xhr.responseText); } catch { return null; } })();
      xhr.status < 300 ? resolve(json) : reject(new Error(json?.detail ?? `upload failed (${xhr.status})`));
    };
    xhr.onerror = () => reject(new Error("network error during upload"));
    xhr.send(body);
  });
}

async function uploadChunked(programId: string, file: File, dbc: File | null, onProgress: (pct: number) => void,
  mapping: Mapping | undefined, testPoints: string[]): Promise<Run> {
  const up = await api<{ upload_id: string; received: number[]; chunks: number }>(`/programs/${programId}/uploads`, {
    method: "POST",
    body: JSON.stringify({ filename: file.name, size: file.size, chunk_size: CHUNK, last_modified: file.lastModified, test_points: testPoints, mapping: mapping ?? null }),
  });
  const have = new Set(up.received);
  onProgress(Math.round((have.size / up.chunks) * 100));
  for (let n = 0; n < up.chunks; n++) {
    if (have.has(n)) continue;
    const buf = await file.slice(n * CHUNK, Math.min(file.size, (n + 1) * CHUNK)).arrayBuffer();
    const sha = hex(await crypto.subtle.digest("SHA-256", buf));
    for (let attempt = 0; ; attempt++) {
      try {
        const user = await oidc.getUser(); // token may refresh during a long upload
        const res = await fetch(`/api/uploads/${up.upload_id}/chunks/${n}`, {
          method: "PUT", body: buf, headers: { authorization: `Bearer ${user?.access_token}`, "x-chunk-sha256": sha } });
        if (res.ok) break;
        if (res.status < 500 && (res.status !== 422 || attempt >= 3)) throw new Error((await res.json().catch(() => null))?.detail ?? res.statusText);
      } catch (e) {
        if (!(e instanceof TypeError) || attempt >= 30) throw e instanceof TypeError ? new Error("link down: upload paused; drop the file again to resume") : e;
      }
      await sleep(Math.min(30_000, 1000 * 2 ** Math.min(attempt, 5))); // link down or chunk corrupted: back off, resend
    }
    have.add(n);
    onProgress(Math.round((have.size / up.chunks) * 100));
  }
  const body = new FormData();
  if (dbc) body.append("dbc", dbc);
  const run = await api<Run>(`/uploads/${up.upload_id}/complete`, { method: "POST", body });
  return run;
}

export function RunsSection({ programId, canWrite }: { programId: string; canWrite: boolean }) {
  const qc = useQueryClient();
  const runs = useQuery({
    queryKey: ["runs", programId],
    queryFn: () => api<Run[]>(`/programs/${programId}/runs`),
    refetchInterval: (q) => (q.state.data?.some((r) => r.status === "queued" || r.status === "parsing") ? 1500 : false),
  });
  const [progress, setProgress] = useState<number | null>(null);
  const [pendingCan, setPendingCan] = useState<File | null>(null);
  const [drag, setDrag] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
  const dbcInput = useRef<HTMLInputElement>(null);

  const upload = useMutation({
    mutationFn: ({ file, dbc, mapping }: { file: File; dbc: File | null; mapping?: Mapping }) => uploadRun(programId, file, dbc, setProgress, mapping),
    onSuccess: (r) => {
      toast(r.duplicate ? `${r.name}: identical file already uploaded` : `${r.name} uploaded, processing…`);
      qc.invalidateQueries({ queryKey: ["runs", programId] });
      qc.invalidateQueries({ queryKey: ["home"] });
    },
    onError: (e) => toast(e.message, "err"),
    onSettled: () => setProgress(null),
  });

  const [wizard, setWizard] = useState<{ file: File; preview: Preview } | null>(null);
  async function take(files: FileList | null) {
    const file = files?.[0];
    if (!file) return;
    if (isCan(file.name)) { setPendingCan(file); setTimeout(() => dbcInput.current?.click(), 0); return; }
    try {
      const preview = await needsMapping(programId, file); // unknown lab CSV → Mapping Wizard first
      if (preview) { setWizard({ file, preview }); return; }
    } catch (e) { toast((e as Error).message, "err"); return; }
    upload.mutate({ file, dbc: null });
  }
  const onDrop = (e: DragEvent) => { e.preventDefault(); setDrag(false); if (canWrite) take(e.dataTransfer.files); };

  return (
    <section className="glass card" onDragOver={(e) => { e.preventDefault(); canWrite && setDrag(true); }} onDragLeave={() => setDrag(false)} onDrop={onDrop}>
      <div className="section-head">
        <h3>Runs</h3>
        {canWrite && <button className="btn primary small" onClick={() => fileInput.current?.click()} disabled={upload.isPending}>Upload file</button>}
      </div>
      {wizard && <MappingWizard file={wizard.file} preview={wizard.preview} programId={programId} onCancel={() => setWizard(null)}
        onDone={(mapping) => { upload.mutate({ file: wizard.file, dbc: null, mapping }); setWizard(null); }} />}
      <input ref={fileInput} type="file" accept={ACCEPT} hidden onChange={(e) => { take(e.target.files); e.target.value = ""; }} />
      <input ref={dbcInput} type="file" accept=".dbc" hidden onChange={(e) => {
        const dbc = e.target.files?.[0];
        if (pendingCan && dbc) upload.mutate({ file: pendingCan, dbc });
        else if (pendingCan) toast("CAN logs need a DBC file to decode signals", "err");
        setPendingCan(null); e.target.value = "";
      }} />
      {canWrite && (
        <div className={`dropzone ${drag ? "over" : ""}`} onClick={() => fileInput.current?.click()}>
          {progress != null ? (
            <div className="progress"><div style={{ width: `${progress}%` }} /><span className="mono small">{progress < 100 ? `Uploading ${progress}%` : "Verifying checksum…"}</span></div>
          ) : (
            <span className="muted">Drop a log here or click: <span className="mono small">CSV · PX4 .ulg · ArduPilot .bin · MAVLink .tlog · MATLAB .mat · NI .tdms · CAN .log/.blf (+ .dbc) · NMEA · GoPro .mp4 (video + telemetry)</span></span>
          )}
        </div>
      )}
      <table>
        <thead><tr><th>Run</th><th>Tags</th><th>Status</th><th>Duration</th><th>Samples</th><th>Size</th><th className="right">Uploaded</th></tr></thead>
        <tbody>
          {runs.data?.map((r) => (
            <tr key={r.id} className={r.status === "ready" || r.status === "live" ? "clickable" : ""} onClick={() => r.status === "ready" ? go(`/runs/${r.id}`) : r.status === "live" && go(`/live/${r.id}`)}>
              <td><div>{r.name}</div><div className="muted mono small">{r.filename}</div></td>
              <td>{r.tags.map((t) => <span key={t} className="tag">{t}</span>)}</td>
              <td title={r.error}>
                <span className={`pill status-${r.status}`}>{r.status}</span>
                {r.status === "failed" && <div className="error small clamp">{r.error}</div>}
              </td>
              <td className="mono small">{fmtDur(r.duration_s)}</td>
              <td className="mono small">{r.sample_count.toLocaleString()}</td>
              <td className="mono small">{fmtBytes(r.size_bytes)}</td>
              <td className="mono small muted right">{ago(r.created_at)}</td>
            </tr>
          ))}
          {runs.data?.length === 0 && <tr><td colSpan={7} className="muted">No runs yet{canWrite ? ": drop a file above." : "."}</td></tr>}
        </tbody>
      </table>
    </section>
  );
}

function useRunData(runId: string | undefined, ids: string[], range: [number, number] | null) {
  return useQuery({
    queryKey: ["data", runId, ids, range],
    enabled: !!runId && ids.length > 0,
    placeholderData: keepPreviousData,
    queryFn: () => {
      const p = new URLSearchParams({ channels: ids.join(","), max_points: "1500" });
      if (range) { p.set("t0", String(range[0])); p.set("t1", String(range[1])); }
      return api<DataResp>(`/runs/${runId}/data?${p}`);
    },
  });
}

export function RunView({ id, canWriteFor, me }: { id: string; canWriteFor: (programId: string) => boolean; me?: Me }) {
  const run = useQuery({ queryKey: ["run", id], queryFn: () => api<RunDetail>(`/runs/${id}`),
    refetchInterval: (q) => (["queued", "parsing"].includes(q.state.data?.status ?? "") ? 1500 : false) }); // after a re-parse
  const program = useQuery({ queryKey: ["program", run.data?.program_id], enabled: !!run.data, queryFn: () => api<{ name: string }>(`/programs/${run.data!.program_id}`) });
  const siblings = useQuery({ queryKey: ["runs", run.data?.program_id], enabled: !!run.data, queryFn: () => api<Run[]>(`/programs/${run.data!.program_id}/runs`) });
  const [selected, setSelected] = useState<string[]>([]);
  const [filter, setFilter] = useState("");
  const params = new URLSearchParams(window.location.hash.split("?")[1]);
  const [range, setRange] = useState<[number, number] | null>(() => {
    const a = params.get("t0"), b = params.get("t1");
    return a && b ? [Math.max(0, Number(a) - 1), Number(b) + 1] : null;
  });
  const [compareId, setCompareId] = useState("");
  const qc = useQueryClient();
  const workbooks = useQuery({ queryKey: ["workbooks", run.data?.program_id], enabled: !!run.data, queryFn: () => api<Workbook[]>(`/programs/${run.data!.program_id}/workbooks`) });
  const saveWb = useMutation({
    mutationFn: (name: string) => api(`/programs/${run.data!.program_id}/workbooks`, { method: "POST", body: JSON.stringify({ name, channels: selected.map((c) => byId[c]?.name).filter(Boolean) }) }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["workbooks"] }); toast("Workbook saved: open it on any run in this program"); },
    onError: (e) => toast(e.message, "err"),
  });
  const applyWb = (wid: string) => {
    const wb = workbooks.data?.find((w) => w.id === wid);
    if (!wb) return;
    const byName = Object.fromEntries(chans.map((c) => [c.name, c.id]));
    const ids = wb.channels.map((n) => byName[n]).filter(Boolean);
    if (ids.length < wb.channels.length) toast(`${wb.channels.length - ids.length} workbook channel(s) not in this run`, "err");
    setSelected(ids);
  };
  const focus = (channel: string, t0: number | null, t1: number | null) => {
    setTab("channels");
    const c = chans.find((x) => x.name === channel);
    if (c && !selected.includes(c.id)) setSelected((cur) => [c.id, ...cur].slice(0, 8));
    if (t0 != null) { const pad = Math.max(0.5, ((t1 ?? t0) - t0) * 0.5); setRange([Math.max(0, t0 - pad), (t1 ?? t0) + pad]); }
  };
  const chans = run.data?.channels ?? [];
  const byId = useMemo(() => Object.fromEntries(chans.map((c) => [c.id, c])), [chans]);

  useEffect(() => { // ?ch=<id> from search, else first two channels
    if (!chans.length || selected.length) return;
    const ch = new URLSearchParams(window.location.hash.split("?")[1]).get("ch");
    setSelected(ch && byId[ch] ? [ch] : defaultChannels(chans));
  }, [chans]); // eslint-disable-line react-hooks/exhaustive-deps

  // Compare: match channels by name in run B.
  const other = useQuery({ queryKey: ["run", compareId], enabled: !!compareId, queryFn: () => api<RunDetail>(`/runs/${compareId}`) });
  const bByName = useMemo(() => Object.fromEntries((other.data?.channels ?? []).map((c) => [c.name, c.id])), [other.data]);
  const bIds = selected.map((cid) => bByName[byId[cid]?.name]).filter(Boolean) as string[];

  const a = useRunData(id, selected, range);
  const b = useRunData(compareId || undefined, bIds, range);
  const toggle = (cid: string) => setSelected((s) => (s.includes(cid) ? s.filter((x) => x !== cid) : [...s, cid].slice(-8)));
  const shown = chans.filter((c) => c.name.toLowerCase().includes(filter.toLowerCase()))
    .sort((a, b) => Number(selected.includes(b.id)) - Number(selected.includes(a.id)));  // selected pinned on top
  const r = run.data;
  const hasTracks = useHasTracks(r?.status === "ready" ? r.id : undefined);
  const execs = useExecutions(r?.id);
  const segments = useRunSegments(r?.status === "ready" ? r.id : undefined);
  const report = useReport(id, chans);
  const hasReport = report.panels.length >= 2;
  const [tabPick, setTab] = useState<string | null>(null);
  const [cursor, setCursorState] = useState(0);
  const videos = useVideos(id);
  const tab = tabPick ?? ((hasReport || videos.data?.length) && !params.get("ch") && !params.get("t0") ? "overview" : "channels");
  const setCursor = useCallback((t: number) => { setCursorState(t); seekPlots(t); }, []);
  const keyChans = useMemo(() => report.panels.filter((p) => p.group === "Motion" || p.group === "Attitude & control")
    .flatMap((p) => p.series.slice(0, 1).map((x) => ({ chan: x.chan, label: x.label }))).slice(0, 8), [report.panels]);
  const valueChans = keyChans.length ? keyChans : selected.map((cid) => byId[cid]).filter(Boolean).slice(0, 8).map((c) => ({ chan: c, label: c.name.split(".").pop() ?? c.name }));
  const allBands = [...report.bands, ...stepBands(execs.data), ...segmentBands(segments.data)];
  const startEpoch = r?.started_at_utc ? new Date(r.started_at_utc).getTime() / 1000 : null; // x axes in wall-clock UTC
  const firstKey = keyChans[0]?.chan.id;
  const start = useQuery({ queryKey: ["data-start", id, firstKey], enabled: !!firstKey && r?.status === "ready",
    queryFn: () => api<DataResp>(`/runs/${id}/data?channels=${firstKey}&max_points=10`) });
  const started = useRef(false);
  useEffect(() => { // first view: cursor a little into the real data (PX4 logs boot topics minutes before flight)
    const t = start.data?.channels[firstKey ?? ""]?.t;
    if (!started.current && t?.length) { started.current = true; setCursorState(t[0] + (t[t.length - 1] - t[0]) * 0.25); }
  }, [start.data, firstKey]);
  const compareRef = useRef<HTMLSelectElement>(null);
  useEffect(() => { // Z reset zoom · ←/→ pan a quarter window · C compare
    const on = (e: globalThis.KeyboardEvent) => {
      if ((e.target as HTMLElement).closest("input, textarea, select") || e.ctrlKey || e.metaKey || e.altKey) return;
      const k = e.key.toLowerCase(), dur = r?.duration_s ?? 0;
      if (k === "z") setRange(null);
      if (k === "c") compareRef.current?.focus();
      if ((k === "arrowleft" || k === "arrowright") && dur) {
        e.preventDefault();
        setRange((cur) => {
          const [a, b] = cur ?? [0, dur], w = b - a, step = (k === "arrowright" ? 1 : -1) * w / 4;
          const a2 = Math.max(0, Math.min(dur - w, a + step));
          return [a2, a2 + w];
        });
      }
    };
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  }, [r?.duration_s]);

  const TABS: [string, string][] = [["overview", "Overview"], ...(hasTracks ? [["replay", "Replay"] as [string, string]] : []),
    ...(r && hasThrust(r, chans) ? [["static", "Static fire"] as [string, string]] : []),
    ...(r?.status === "ready" && isMaritime(r) ? [["maritime", "Maritime"] as [string, string]] : []),
    ...report.groups.map((g) => [g.g, g.g] as [string, string]), ["channels", "Channels"], ["checks", "Checks & events"], ["config", "Config"], ["details", "Details"]];
  const pick = (cid: string) => { toggle(cid); setTab("channels"); };

  return (
    <div className="wb">
      <div className="wb-head">
        <div className="crumbs muted small">
          <a href="#/programs">Programs</a> / <a href={`#/programs/${r?.program_id ?? ""}`}>{program.data?.name ?? "…"}</a> / <span>{r?.name}</span>
        </div>
        <header className="page-head">
          <h2>{r?.name}</h2>
          <span className="muted mono small">{r && `${fmtDur(r.duration_s)} · ${chans.length} channels · ${r.format} · sha256 ${r.sha256.slice(0, 10)}…`}</span>
          <div className="head-actions">
            {r && <RunCalBadge runId={id} />}
            {r?.status === "ready" && <ShareButton runId={id} programId={r.program_id} me={me} chans={chans} range={range} />}
            {r?.status === "live" && <a className="btn small" href={`#/live/${r.id}`}>● Watch live</a>}
            <select value="" onChange={(e) => applyWb(e.target.value)} title="Apply a saved channel set">
              <option value="">Workbook…</option>
              {workbooks.data?.map((w) => <option key={w.id} value={w.id}>{w.name}</option>)}
            </select>
            {selected.length > 0 && <button className="btn ghost small" onClick={() => { const n = prompt("Workbook name"); if (n?.trim()) saveWb.mutate(n.trim()); }}>Save view</button>}
            <select ref={compareRef} value={compareId} onChange={(e) => setCompareId(e.target.value)} title="Overlay another run (channels matched by name) · C">
              <option value="">Compare with…</option>
              {siblings.data?.filter((x) => x.id !== id && x.status === "ready").map((x) => <option key={x.id} value={x.id}>{x.name}</option>)}
            </select>
          </div>
        </header>
      </div>
      <div className="wb-body">
        <aside className="chan-list wb-chans">
          <div className="wb-side-head"><span>Channels</span><span className="muted">{chans.length}</span></div>
          <input placeholder="Search" value={filter} onChange={(e) => setFilter(e.target.value)} aria-label="Search channels" />
          <div className="chan-scroll">
            {shown.map((c) => (
              <label key={c.id} className={selected.includes(c.id) ? "chan on" : "chan"} title={`min ${c.v_min.toPrecision(4)} · max ${c.v_max.toPrecision(4)} · ${c.sample_count.toLocaleString()} samples`}>
                <input type="checkbox" checked={selected.includes(c.id)} onChange={() => pick(c.id)} />
                <Icon name="signal" size={14} />
                <span className="chan-name">{c.formula && <span className="fx" title={c.formula}>ƒ </span>}{c.name}</span>
                <span className="chan-unit">{c.unit}</span>
              </label>
            ))}
          </div>
        </aside>
        <section className="wb-main">
          <nav className="wb-tabs" role="tablist">
            {TABS.map(([k, label]) => <button key={k} role="tab" aria-selected={tab === k} className={tab === k ? "on" : ""} onClick={() => setTab(k)}>{label}</button>)}
          </nav>
          {report.legend.length > 0 && (tab === "overview" || report.groups.some((g) => g.g === tab)) && (
            <div className="legend-bar small">
              <span className="muted">Flight modes</span>
              {report.legend.map(([l, c]) => <span key={l} className="mode-chip"><span className="sw" style={{ background: c }} />{l}</span>)}
            </div>
          )}
          {tab === "overview" && r && <>
            {r.status === "ready" && <RunSummary run={r} chans={chans} onRange={setRange} onFocus={focus} />}
            {r.status === "ready" && <RunLabelBar runId={r.id} programId={r.program_id} canWrite={canWriteFor(r.program_id)} chans={chans} range={range} cursor={cursor} />}
            <div className="panel-grid">
              {(videos.data ?? []).slice(0, 2).map((v) => <VideoPanel key={v.index} runId={r.id} v={v} cursor={cursor} canWrite={canWriteFor(r.program_id)} controls={!r.duration_s} />)}
              {hasTracks && <TrackMap runIds={[r.id]} height={320} />}
              {valueChans.length > 0 && <PanelFrame title="Value table" actions={<span className="muted small mono">{clock(cursor, r.started_at_utc)}</span>}>
                <ValueTable runId={r.id} chans={valueChans} cursor={cursor} />
              </PanelFrame>}
            </div>
            {(() => { // Nominal-style overview: the key signals stacked as rows on one time axis
              const motion = report.groups.find((g) => g.g === "Motion")?.items ?? [];
              const att = (report.groups.find((g) => g.g === "Attitude & control")?.items ?? []).filter((p) => / angle$|^Attitude$/.test(p.title));
              const rows = [...motion, ...att].slice(0, 5);
              return rows.length ? <ReportPanel runId={r.id} panels={rows} title="Time series chart" range={range} bands={allBands} onZoom={setRange} startEpoch={startEpoch} events={r.events} /> : null;
            })()}
            <PanelFrame title="Logs"><LogsPanel events={r.events} onSeek={setCursorState} /></PanelFrame>
          </>}
          {r && report.groups.filter((g) => g.g === tab).map(({ g, items }) => (
            <div key={g} className="panel-grid">
              {items.map((p) => <ReportPanel key={p.title} runId={r.id} panel={p} range={range} bands={allBands} onZoom={setRange} startEpoch={startEpoch} events={r.events} />)}
            </div>
          ))}
          {tab === "channels" && <div className="charts">
            {r?.status === "ready" && <RunLabelBar runId={r.id} programId={r.program_id} canWrite={canWriteFor(r.program_id)} chans={chans} range={range} cursor={cursor} />}
            {compareId && other.data && <div className="legend-bar small"><span className="sw a" /> {r?.name} <span className="sw b" /> {other.data.name}</div>}
            {!selected.length && <p className="glass card muted">Tick channels on the left to plot them here. Drag on a chart to zoom; every chart follows.</p>}
            {selected.length > 0 && a.data && (
              <Panel title="Time series chart" actions={<AddChannel chans={chans} onAdd={(cid) => { if (!selected.includes(cid)) toggle(cid); }} />} x={[a.data.t0, a.data.t1]} onZoom={setRange} bands={allBands} startEpoch={startEpoch} events={r?.events}
                height={selected.length > 3 ? 110 : 150}
                rows={selected.filter((cid) => a.data!.channels[cid] && byId[cid]).map((cid) => {
                  const bid = bByName[byId[cid].name];
                  const sb = bid ? b.data?.channels[bid] : undefined;
                  return { title: byId[cid].name, unit: byId[cid].unit, lines: [{ label: compareId ? r?.name ?? "A" : byId[cid].name, ...envelope(a.data!.channels[cid]) },
                    ...(sb ? [{ label: other.data?.name ?? "B", ...envelope(sb) }] : [])] };
                })} />
            )}
          </div>}
          {tab === "static" && r && <StaticFireTab run={r} />}
          {tab === "maritime" && r && <MaritimeRunTab run={r} chans={chans} canWrite={canWriteFor(r.program_id)} />}
          {tab === "replay" && r && <>
            {/* Mission replay: map rides with the vehicle, video + key signals + events on the one timeline below */}
            <div className="replay-grid">
              <TrackMap runIds={[r.id]} height={460} follow />
              <div className="replay-side">
                {(videos.data ?? []).slice(0, 1).map((v) => <VideoPanel key={v.index} runId={r.id} v={v} cursor={cursor} canWrite={canWriteFor(r.program_id)} controls={!r.duration_s} />)}
                {valueChans.length > 0 && <PanelFrame title="Value table" actions={<span className="muted small mono">{clock(cursor, r.started_at_utc)}</span>}>
                  <ValueTable runId={r.id} chans={valueChans.slice(0, videos.data?.length ? 4 : 8)} cursor={cursor} />
                </PanelFrame>}
              </div>
            </div>
            {(() => {
              const keyRows = report.panels.filter((p) => p.group === "Motion" || p.group === "Attitude & control").slice(0, 3);
              return keyRows.length ? <ReportPanel runId={r.id} panels={keyRows} title="Key signals" range={range} bands={allBands} onZoom={setRange} startEpoch={startEpoch} events={r.events} /> : null;
            })()}
            <PanelFrame title="Events"><LogsPanel events={r.events} onSeek={setCursorState} /></PanelFrame>
          </>}
          {tab === "checks" && r && <>
            <ProcedurePanel runId={r.id} programId={r.program_id} live={false} canWrite={canWriteFor(r.program_id)} />
            <ChecksAndEvents run={r} canWrite={canWriteFor(r.program_id)} onFocus={focus} />
            <RunAgentReports runId={r.id} />
          </>}
          {tab === "config" && r?.status === "ready" && <ConfigPanel runId={r.id} siblings={siblings.data ?? []} onRange={setRange} />}
          {tab === "details" && r && <>
            {(Object.keys(r.info ?? {}).length > 0 || r.started_at_utc) && (
              <div className="info-chips">
                {Object.entries(r.info ?? {}).map(([k, v]) => <span key={k} className="chip"><span className="muted">{k}</span> <span className="mono">{v}</span></span>)}
                {r.started_at_utc && <span className="chip"><span className="muted">started</span> <span className="mono">{new Date(r.started_at_utc).toLocaleString()}</span></span>}
              </div>
            )}
            <RunMeta run={r} canWrite={canWriteFor(r.program_id)} />
            {canWriteFor(r.program_id) && r.format !== "live" && <Reparse run={r} />}
            {me?.roles.includes("org_admin") && r.status !== "live" && <DeleteRun run={r} />}
            {r.tmats && <TmatsPanel text={r.tmats} />}
            <VideoAttach runId={r.id} canWrite={canWriteFor(r.program_id)} cursor={cursor} />
          </>}
        </section>
      </div>
      {r?.duration_s ? <Timeline duration={r.duration_s} range={range} cursor={cursor} setCursor={setCursor} events={r.events} startUtc={r.started_at_utc} onRange={setRange} /> : null}
    </div>
  );
}

/** Nominal's "+" on a chart: type a channel name (native datalist search) to add it as a new row. */
function AddChannel({ chans, onAdd }: { chans: Chan[]; onAdd: (id: string) => void }) {
  const [v, setV] = useState("");
  const add = (name: string) => { const c = chans.find((x) => x.name === name); if (c) { onAdd(c.id); setV(""); } };
  return (
    <span className="add-chan">
      <input list="add-chan-list" value={v} placeholder="+ Add channel" aria-label="Add channel"
        onChange={(e) => { setV(e.target.value); add(e.target.value); }} onKeyDown={(e) => { if (e.key === "Enter") add(v); }} />
      <datalist id="add-chan-list">{chans.slice(0, 3000).map((c) => <option key={c.id} value={c.name} />)}</datalist>
    </span>
  );
}

/** Chapter 10 setup record (TMATS) as recorded: channel map, recorder, data sources. */
function TmatsPanel({ text }: { text: string }) {
  return <PanelFrame title="TMATS (recorder setup)"><pre className="tmats">{text.replace(/;\s*/g, ";\n")}</pre></PanelFrame>;
}

/** Ingest again from the immutable raw file: picks up a new ICD, parser improvements, or parameters not captured. */
function Reparse({ run }: { run: RunDetail }) {
  const qc = useQueryClient();
  const go = useMutation({
    mutationFn: () => api(`/runs/${run.id}/reparse`, { method: "POST" }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["run", run.id] }); toast("Re-parsing from the raw file…"); },
    onError: (e) => toast(e.message, "err"),
  });
  const busy = go.isPending || run.status === "queued" || run.status === "parsing";
  return (
    <div className="row reparse">
      <button className="btn small" disabled={busy} onClick={() => { if (confirm(`Re-parse ${run.name} from its raw file? Channels, derived channels and checks are rebuilt; the raw file is not changed.`)) go.mutate(); }}>
        {busy ? "Re-parsing…" : "Re-parse"}
      </button>
      <span className="muted small">Rebuilds channels and checks from the stored raw file (sha256 {run.sha256.slice(0, 12)}…). Use after importing an ICD or a DBC change.</span>
    </div>
  );
}

/** Org admins only: the run's samples, raw file (unless another run has the same bytes) and records go; audited. */
function DeleteRun({ run }: { run: RunDetail }) {
  const qc = useQueryClient();
  const del = useMutation({
    mutationFn: () => api(`/runs/${run.id}`, { method: "DELETE" }),
    onSuccess: () => { toast(`Deleted ${run.name}`); qc.invalidateQueries({ queryKey: ["runs", run.program_id] }); go(`/programs/${run.program_id}/runs`); },
    onError: (e) => toast(e.message, "err"),
  });
  return (
    <div className="row reparse">
      <button className="btn danger small" disabled={del.isPending} onClick={() => { if (confirm(`Delete ${run.name}? Its samples, raw file and records are removed for good (the audit log keeps the record).`)) del.mutate(); }}>
        {del.isPending ? "Deleting…" : "Delete run"}
      </button>
      <span className="muted small">Org admin only. Findings that pointed at this run stay, without the link.</span>
    </div>
  );
}

function RunMeta({ run, canWrite }: { run: RunDetail; canWrite: boolean }) {
  const qc = useQueryClient();
  const assets = useQuery({ queryKey: ["assets"], queryFn: () => api<Asset[]>("/assets") });
  const [notes, setNotes] = useState(run.notes);
  const [tag, setTag] = useState("");
  useEffect(() => { setNotes(run.notes); }, [run.notes]);
  const patch = useMutation({
    mutationFn: (body: Partial<Pick<Run, "tags" | "notes" | "asset_id">>) => api<Run>(`/runs/${run.id}`, { method: "PATCH", body: JSON.stringify(body) }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["run", run.id] }); toast("Saved"); },
    onError: (e) => toast(e.message, "err"),
  });
  const addTag = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key !== "Enter" || !tag.trim()) return;
    patch.mutate({ tags: [...run.tags, tag.trim()] });
    setTag("");
  };

  return (
    <section className="glass card meta">
      <label className="meta-field">
        <span className="meta-label">Asset</span>
        <select value={run.asset_id ?? ""} disabled={!canWrite} onChange={(e) => patch.mutate({ asset_id: e.target.value || null })}>
          <option value="">—</option>
          {assets.data?.map((a) => <option key={a.id} value={a.id}>{a.name}{a.serial ? ` (${a.serial})` : ""}</option>)}
        </select>
      </label>
      <div className="meta-field grow">
        <span className="meta-label">Tags</span>
        <div className="tags-edit">
          {run.tags.map((t) => (
            <span key={t} className="tag">{t}{canWrite && <button onClick={() => patch.mutate({ tags: run.tags.filter((x) => x !== t) })}>×</button>}</span>
          ))}
          {canWrite && <input value={tag} onChange={(e) => setTag(e.target.value)} onKeyDown={addTag} placeholder="add tag ↵" maxLength={40} />}
        </div>
      </div>
      <form className="meta-field grow" onSubmit={(e: FormEvent) => { e.preventDefault(); patch.mutate({ notes }); }}>
        <span className="meta-label">Notes</span>
        <div className="row">
          <input value={notes} onChange={(e) => setNotes(e.target.value)} disabled={!canWrite} placeholder="Test conditions, anomalies, weather…" maxLength={10000} />
          {canWrite && notes !== run.notes && <button className="btn ghost small">Save</button>}
        </div>
      </form>
    </section>
  );
}

function ChecksAndEvents({ run, canWrite, onFocus }: { run: RunDetail; canWrite: boolean; onFocus: (ch: string, t0: number | null, t1: number | null) => void }) {
  const checks = useQuery({ queryKey: ["checks", run.id], queryFn: () => api<Check[]>(`/runs/${run.id}/checks`), refetchInterval: 5000 });
  const raise = useMutation({
    mutationFn: (c: Check) => api(`/programs/${run.program_id}/findings`, { method: "POST", body: JSON.stringify({
      title: `${c.test_point} ${c.limit.channel} ${limitText(c.limit)} violated`, severity: "high", body: c.detail,
      run_id: run.id, test_point_id: c.test_point_id, check_result_id: c.id, t0: c.t0, t1: c.t1 }) }),
    onSuccess: () => toast("Finding raised: see the program's Findings tab"),
    onError: (e) => toast(e.message, "err"),
  });
  const list = checks.data ?? [];
  const failed = list.filter((c) => c.passed === false).length;
  if (!list.length && !run.events.length) return null;
  return (
    <div className="two-col">
      {list.length > 0 && (
        <section className="glass card checks-events">
          <div className="section-head"><h3>Checks</h3><span className={failed ? "error small" : "ok small"}>{failed ? `${failed} failed` : "all passing"} · {list.length} limits</span></div>
          <table>
            <tbody>
              {list.map((c) => (
                <tr key={c.id} className="clickable" onClick={() => onFocus(c.limit.channel, c.t0, c.t1)}>
                  <td style={{ width: 64 }}><span className={`verdict-pill v-${c.passed === null ? "no_data" : c.passed ? "pass" : "fail"}`}>{c.passed === null ? "N/A" : c.passed ? "PASS" : "FAIL"}</span></td>
                  <td><span className="mono small">{c.test_point}</span> <span className="small">{c.test_point_title}</span>
                    <div className="mono small muted">{c.limit.channel} {limitText(c.limit)} · {c.detail}{c.t0 != null ? ` · at ${c.t0.toFixed(2)}–${c.t1?.toFixed(2)} s` : ""}</div></td>
                  <td className="right">{c.passed === false && canWrite && <button className="btn ghost small" onClick={(e) => { e.stopPropagation(); raise.mutate(c); }}>Raise finding</button>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      )}
      {run.events.length > 0 && (
        <section className="glass card">
          <div className="section-head"><h3>Events</h3><span className="muted small">{run.events.length} logged by the vehicle</span></div>
          <div className="events">
            {run.events.map((e, i) => (
              <div key={i} className={`event lvl-${e.level.toLowerCase()}`} onClick={() => onFocus("", e.t, e.t)}>
                <span className="mono small">{e.t.toFixed(2)}s</span><span className="lvl">{e.level}</span><span className="small">{e.text}</span>
              </div>
            ))}
          </div>
        </section>
      )}
    </div>
  );
}
