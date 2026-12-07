import { useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "./auth";
import { Chan, fmtDur } from "./lib";
import { useExecutions } from "./Procedures";
import { VerdictButtons, VerdictInfo } from "./Verdict";
import { num } from "./Views";

type Ev = { t: number; level: string; text: string };
type Check = { test_point: string; test_point_title: string; limit: { channel: string }; passed: boolean | null; detail: string; t0: number | null; t1: number | null };
type Finding = { severity: "critical" | "warning" | "info"; kind: string; channel: string | null; t: number | null; text: string;
  fid?: string; verdict?: VerdictInfo | null; known?: VerdictInfo | null };
type Health = { findings?: Finding[]; total?: number; baseline_runs?: string[]; pending?: number;
  learned?: { history: number; needs?: number; flagged?: boolean; accepted_by?: string } };
type Tile = { label: string; value: string; sub?: string; status?: "good" | "critical" | "warning"; onClick?: () => void; domain?: boolean };

const SEVERE = new Set(["ERROR", "CRITICAL", "ALERT", "EMERGENCY", "REDLINE"]);
const mmss = (t: number) => `${Math.floor(t / 60)}:${String(Math.floor(t % 60)).padStart(2, "0")}`;
const ICON = { good: "✓", critical: "✕", warning: "!" };

/** What an analyst wants first: the headline numbers and what to look at, each one click from its data. */
export function RunSummary({ run, chans, onRange, onFocus }: {
  run: { id: string; duration_s: number | null; events: Ev[] }; chans: Chan[];
  onRange: (r: [number, number]) => void; onFocus: (channel: string, t0: number | null, t1: number | null) => void;
}) {
  const checks = useQuery({ queryKey: ["checks", run.id], queryFn: () => api<Check[]>(`/runs/${run.id}/checks`) });
  const execs = useExecutions(run.id);
  const health = useQuery({ queryKey: ["health", run.id], queryFn: () => api<Health>(`/runs/${run.id}/health`),
    refetchInterval: (q) => (q.state.data?.pending ? 3000 : false) });
  const qc = useQueryClient();
  const lr = health.data?.learned;
  const markNormal = () => api(`/runs/${run.id}/health/normal`, { method: "POST" }).then(() => qc.invalidateQueries({ queryKey: ["health", run.id] }));
  const by = new Map(chans.map((c) => [c.name, c]));
  const first = (...names: string[]) => names.map((n) => by.get(n)).find((c) => c && c.sample_count >= 10 && c.v_max !== c.v_min);
  const tiles: Tile[] = [{ label: "Duration", value: fmtDur(run.duration_s) }];
  let domain = 0; // tiles that mean something for this kind of data (flight, vehicle, power)

  const z = first("vehicle_local_position.z");
  const alt = first("VFR_HUD.alt", "vehicle_global_position.alt");
  if (z) tiles.push({ label: "Height gained", domain: true, value: `${num(z.v_max - z.v_min)} m`, sub: "local altitude range", onClick: () => onFocus(z.name, null, null) });
  else if (alt) tiles.push({ label: "Altitude range", domain: true, value: `${num(alt.v_max - alt.v_min)} m`, sub: `${num(alt.v_min)} to ${num(alt.v_max)} m`, onClick: () => onFocus(alt.name, null, null) });
  const speed = first("vehicle_gps_position.vel_m_s", "sensor_gps.vel_m_s", "VFR_HUD.groundspeed", "CCVS1.WheelBasedVehicleSpeed", "RMC.sog_kn", "VTG.sog_kn", "N2K.sog_m_s");
  const depth = first("DBT.depth_m", "DPT.depth_m", "cnv.depth_m", "N2K.depth_m", "sonar.sensor_depth_m");
  if (depth) tiles.push({ label: "Shallowest depth", value: `${num(depth.v_min)} m`, sub: `deepest ${num(depth.v_max)} m`, domain: true, onClick: () => onFocus(depth.name, null, null) });
  const sal = first("cnv.salinity_psu");
  if (sal) tiles.push({ label: "Salinity", value: `${num(sal.v_min)}\u2013${num(sal.v_max)} PSU`, domain: true, onClick: () => onFocus(sal.name, null, null) });
  const ships = new Set(chans.filter((c) => /^ais\.\d+\.lat$/.test(c.name)).map((c) => c.name)).size;
  if (ships) tiles.push({ label: "Ships seen (AIS)", value: String(ships), sub: "on the map above", domain: true });
  const water = first("MTW.water_temp_c", "N2K.water_temp_c", "cnv.temperature_c");
  if (water) tiles.push({ label: "Water temperature", value: `${num(water.v_min)}\u2013${num(water.v_max)} °C`, domain: true, onClick: () => onFocus(water.name, null, null) });
  if (speed) tiles.push({ label: "Top speed", domain: true, value: `${num(speed.v_max)} ${speed.unit || "m/s"}`, sub: speed.name.split(".")[0], onClick: () => onFocus(speed.name, null, null) });
  const rpm = first("EEC1.EngineSpeed");
  if (rpm) tiles.push({ label: "Engine speed", domain: true, value: `${num(rpm.v_max)} rpm`, sub: `idle ${num(rpm.v_min)} rpm`, onClick: () => onFocus(rpm.name, null, null) });
  const volt = first("battery_status.voltage_v");
  if (volt) tiles.push({ label: "Battery", domain: true, value: `${num(volt.v_min)}–${num(volt.v_max)} V`, sub: `sagged ${num(volt.v_max - volt.v_min)} V`, onClick: () => onFocus(volt.name, null, null) });

  const ch = checks.data ?? [];
  const failed = ch.filter((c) => c.passed === false);
  if (ch.length) tiles.push({ label: "Limit checks", value: `${ch.length - failed.length} of ${ch.length} passed`, status: failed.length ? "critical" : "good",
    sub: failed.length ? `${failed.length} failed` : "all within limits", onClick: () => document.querySelector(".checks-events")?.scrollIntoView({ behavior: "smooth" }) });
  const severe = run.events.filter((e) => SEVERE.has(e.level.toUpperCase()));
  const warns = run.events.filter((e) => e.level.toUpperCase() === "WARNING");
  if (run.events.length) tiles.push({ label: "Vehicle messages", value: `${severe.length} error${severe.length === 1 ? "" : "s"}`, sub: `${warns.length} warnings · ${run.events.length} total`,
    status: severe.length ? "critical" : warns.length ? "warning" : "good" });
  const found = health.data?.findings ?? [];
  const crit = found.filter((f) => f.severity === "critical"), warn = found.filter((f) => f.severity === "warning");
  if (health.data?.pending) tiles.push({ label: "Automatic findings", value: "scanning…", sub: "comparing with earlier runs" });
  else if (health.data) tiles.push({ label: "Automatic findings", value: crit.length ? `${crit.length} critical` : warn.length ? `${warn.length} to review` : "none",
    status: crit.length ? "critical" : warn.length ? "warning" : "good",
    sub: lr?.needs ? `learning this asset's normal: ${lr.history} of ${lr.needs} runs` : `vs ${lr?.history ?? 0} earlier runs` });
  const ex = execs.data?.[execs.data.length - 1];
  if (ex) {
    const f = ex.steps.filter((s) => s.result === "fail").length;
    tiles.push({ label: ex.procedure, value: `${ex.steps.filter((s) => s.result === "pass").length} of ${ex.steps.length} steps passed`, status: f ? "critical" : ex.status === "done" ? "good" : undefined, sub: f ? `${f} failed` : ex.status });
  }
  domain = tiles.filter((t) => t.domain).length;
  if (!domain) { // unknown data (CSV, custom CAN…): the most active signals, as plain ranges
    chans.filter((c) => !c.formula && c.unit !== "raw" && c.v_max !== c.v_min && !tiles.some((t) => t.sub === c.name)).sort((a, b) => b.sample_count - a.sample_count)
      .slice(0, 4 - tiles.length).forEach((c) => tiles.push({ label: c.name.split(".").pop() ?? c.name, value: `${num(c.v_min)} to ${num(c.v_max)}${c.unit ? ` ${c.unit}` : ""}`, sub: c.name, onClick: () => onFocus(c.name, null, null) }));
  }

  // what to look at: failures first, each a jump to its moment
  const look = [
    ...[...crit, ...warn].filter((f) => f.kind !== "event").slice(0, 6).map((f) => ({ t: f.t, text: f.text, tag: f.kind, f,
      go: () => f.channel && onFocus(f.channel, f.t != null ? Math.max(0, f.t - 5) : null, f.t != null ? f.t + 5 : null) })),
    ...failed.map((c) => ({ t: c.t0, text: `${c.test_point} failed: ${c.detail}`, tag: "check", go: () => onFocus(c.limit.channel, c.t0, c.t1) })),
    ...(ex?.steps ?? []).map((s, i) => ({ s, i })).filter(({ s }) => s.result === "fail").map(({ s, i }) => ({ t: s.t0, text: `Step ${i + 1} failed: ${s.title}${s.note ? ` (${s.note})` : ""}`, tag: "procedure", go: () => s.t0 != null && onRange([s.t0, s.t1 ?? s.t0 + 1]) })),
    ...severe.map((e) => ({ t: e.t, text: e.text, tag: e.level.toLowerCase(), go: () => onRange([Math.max(0, e.t - 5), e.t + 5]) })),
    ...warns.slice(0, 3).map((e) => ({ t: e.t, text: e.text, tag: "warning", go: () => onRange([Math.max(0, e.t - 5), e.t + 5]) })),
  ];
  // the same message repeated (e.g. a sensor error every few seconds) is one item, with its count
  const grouped = look.reduce<(typeof look[number] & { n: number })[]>((acc, l) => {
    const hit = acc.find((a) => a.text === l.text);
    if (hit) hit.n += 1; else acc.push({ ...l, n: 1 });
    return acc;
  }, []).slice(0, 10);

  return (
    <section className="summary">
      <div className="tiles">
        {tiles.map((t) => (
          <button key={t.label} className={`glass tile ${t.onClick ? "clickable" : ""}`} onClick={t.onClick} disabled={!t.onClick}>
            <div className="tile-label">{t.label}</div>
            <div className="tile-value">{t.status && <span className={`stat-icon s-${t.status}`} aria-label={t.status}>{ICON[t.status]}</span>}{t.value}</div>
            {t.sub && <div className="tile-sub">{t.sub}</div>}
          </button>
        ))}
      </div>
      {grouped.length > 0 && (
        <div className="glass card look">
          <div className="small muted look-head">What to look at
            {lr?.flagged && (lr.accepted_by
              ? <span> · marked normal by {lr.accepted_by}</span>
              : <button className="btn ghost small" title="This run was healthy (new site, payload or conditions): learn it as normal for later runs" onClick={markNormal}>Mark run as normal</button>)}
          </div>
          {grouped.map((l, i) => {
            const f = "f" in l ? (l.f as Finding) : undefined;
            return (
              <div key={i} className="look-row">
                <button className="look-item" onClick={l.go}>
                  <span className="mono muted small">{l.t != null ? mmss(l.t) : "--:--"}</span>
                  <span className={`pill small tag-${l.tag}`}>{l.tag}</span>
                  <span className="look-text">{l.text}{l.n > 1 && <span className="muted"> ×{l.n}, first at {l.t != null ? mmss(l.t) : "?"}</span>}</span>
                  <span className="muted small">view →</span>
                </button>
                {f?.fid && <VerdictButtons runId={run.id} fid={f.fid} verdict={f.verdict} known={f.known} />}
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}
