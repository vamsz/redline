import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { api } from "./auth";
import { go, inSector, Sector, toast, useSector } from "./lib";
import { Feed, PushHelp } from "./Live";
import { Sources } from "./Sources";
import { PanelFrame } from "./Workbook";

// vendored product logos (src/logos/README.md): shown next to the name of the app they stand for
const LOGO = import.meta.glob<string>("./logos/*.{svg,png}", { eager: true, import: "default" });
const logo = (k: string) => LOGO[`./logos/${k}.svg`] ?? LOGO[`./logos/${k}.png`];

type Sys = { sysid: number; autopilot?: string | null; vehicle?: string; messages: number };
type Source = { port: number; protocol: "mavlink" | "nmea"; what: string; senders: string[]; packets: number; rate_hz: number;
  last_seen: number; systems: Sys[]; sentences: Record<string, number> };
type Rec = { run_id: string; name: string; kind: string; port: number | null; app: string | null; visible: boolean;
  received_age_s: number | null; connected: boolean };
type Disc = { agent_online: boolean; mavlink_ports: number[]; nmea_ports: number[]; sources: Source[]; feeds: Rec[]; recording: Record<string, Rec> };
type Program = { id: string; name: string; my_role: string | null };

type How = "listen-mavlink" | "listen-nmea" | "pull-adsb" | "pull-ais" | "push" | "link";
type App = { id: string; name: string; logo?: string[]; group: string; blurb: string; how: How; only?: Sector[]; steps?: (host: string, port: number) => string[]; link?: string;
  code?: (feed: string, api: string) => string }; // instruments: the script that streams into this feed (SDK, redline.instruments)

const sdk = (api: string, feed: string) => `import redline  # pip install ./sdk (standard library only)
rl = redline.Client("${api}", token="rlk_…")  # Program → Connections → API keys
with rl.live_stream("${feed}", fallback="unsent.jsonl") as s:
`;

/** What a tester / pilot already runs, and the one-time setting that makes it stream into REDline. */
const APPS: App[] = [
  { id: "qgc", logo: ["qgroundcontrol"], group: "Flight", name: "QGroundControl", blurb: "PX4 / ArduPilot ground station", how: "listen-mavlink", only: ["defense", "maritime"],
    steps: (h, p) => ["Open QGroundControl → Application Settings → MAVLink.", "Tick “Enable MAVLink forwarding”.",
      `Host name: ${h}:${p}`, "Keep flying as usual: REDline picks it up the moment telemetry flows."] },
  { id: "mp", logo: ["missionplanner"], group: "Flight", name: "Mission Planner", blurb: "ArduPilot ground station (Windows)", how: "listen-mavlink", only: ["defense", "maritime"],
    steps: (h, p) => ["In Mission Planner press Ctrl+F → “MAVLink Mirror”.", `Outbound UDP · host ${h} · port ${p}`,
      "Leave “Write access” unticked (REDline only listens).", "Click Connect in that dialog."] },
  { id: "mavproxy", logo: ["mavproxy"], group: "Flight", name: "MAVProxy / mavlink-router", blurb: "telemetry radio or companion computer", how: "listen-mavlink", only: ["defense", "maritime"],
    steps: (h, p) => ["MAVProxy:", `mavproxy.py --master=/dev/ttyUSB0 --out=udp:${h}:${p}`, "or mavlink-router (/etc/mavlink-router/main.conf):",
      `[UdpEndpoint redline]\nMode = Normal\nAddress = ${h}\nPort = ${p}`] },
  { id: "px4", logo: ["px4"], group: "Flight", name: "PX4 autopilot / SITL", blurb: "straight from the flight controller or simulator", how: "listen-mavlink", only: ["defense"],
    steps: (h, p) => ["In the PX4 shell (pxh> or MAVLink console):", `mavlink start -u 14590 -o ${p} -t ${h} -m onboard -r 400000`,
      "Make it permanent in etc/extras.txt on the SD card."] },
  { id: "ardu", logo: ["ardupilot"], group: "Flight", name: "ArduPilot / ArduSub SITL", blurb: "simulator or companion with MAVProxy", how: "listen-mavlink", only: ["defense", "maritime"],
    steps: (h, p) => [`sim_vehicle.py -v ArduCopter --out=udp:${h}:${p}`, "On a vehicle: SERIALx_PROTOCOL = 2 into a telemetry bridge, then MAVProxy as above."] },
  { id: "opencpn", logo: ["opencpn"], group: "Maritime", name: "OpenCPN", blurb: "chart plotter on the bridge laptop", how: "listen-nmea", only: ["maritime"],
    steps: (h, p) => ["OpenCPN → Options → Connections → Add Connection.", "Type: Network · Protocol: UDP",
      `Address: ${h} · DataPort: ${p}`, "Tick “Output on this port” (and receive input as usual)."] },
  { id: "signalk", logo: ["signalk"], group: "Maritime", name: "Signal K server", blurb: "boat data hub", how: "listen-nmea", only: ["maritime"],
    steps: (h, p) => ["Server → Plugin Config → “Signal K to NMEA 0183” (enable the sentences you want).",
      `Server → Data Connections → add NMEA 0183 output over UDP to ${h}:${p}.`] },
  { id: "ais", group: "Maritime", name: "AIS receiver", blurb: "dAISy, rtl-ais, transponder with network output", how: "listen-nmea", only: ["maritime"],
    steps: (h, p) => [`rtl-ais: rtl_ais -h ${h} -P ${p}`, `Network AIS / multiplexer: set UDP output to ${h}:${p}.`] },
  { id: "adsb", logo: ["opensky"], group: "Air picture", name: "ADS-B traffic (OpenSky)", blurb: "live aircraft over the range — no setup", how: "pull-adsb", only: ["defense", "space"] },
  { id: "aisnet", logo: ["fintraffic"], group: "Air picture", name: "AIS traffic (Digitraffic)", blurb: "live ships in Finnish / Baltic waters — no setup", how: "pull-ais", only: ["maritime"] },
  { id: "nidaq", logo: ["ni"], group: "Instruments", name: "NI DAQ · cDAQ / PXI / USB", blurb: "live via NI-DAQmx, or drop the .tdms log after the test", how: "push",
    code: (f, a) => `import nidaqmx
from nidaqmx.constants import AcquisitionType
from redline.instruments import blocks
${sdk(a, f)}` +
      `    with nidaqmx.Task() as task:
        task.ai_channels.add_ai_voltage_chan("cDAQ1Mod1/ai0:1")
` +
      `        task.timing.cfg_samp_clk_timing(10_000, sample_mode=AcquisitionType.CONTINUOUS)
` +
      `        blocks(s, lambda: task.read(number_of_samples_per_channel=1000), ["pc.chamber [V]", "lc.thrust [V]"], 10_000)` },
  { id: "scpi", logo: ["keysight", "tektronix", "rohdeschwarz", "rigol", "keithley", "siglent"], group: "Instruments", name: "Bench instruments (SCPI)",
    blurb: "power supplies, DMMs, loads, scopes, analyzers, chambers · LAN / USB / GPIB", how: "push",
    code: (f, a) => `import pyvisa
from redline.instruments import poll, scpi
psu = pyvisa.ResourceManager().open_resource("TCPIP::192.168.1.20::INSTR")
${sdk(a, f)}` +
      `    poll(s, {"psu.voltage [V]": scpi(psu, "MEAS:VOLT?"), "psu.current [A]": scpi(psu, "MEAS:CURR?")}, rate_hz=5)

` +
      `# 300+ ready drivers (pymeasure, QCoDeS): pass any reading as a function, e.g. {"dmm.v [V]": lambda: keithley.voltage}` },
  { id: "labjack", logo: ["labjack"], group: "Instruments", name: "LabJack T-series", blurb: "T4 / T7 / T8 hardware-timed stream", how: "push",
    code: (f, a) => `from labjack import ljm
from redline.instruments import blocks
h = ljm.openS("T7", "ANY", "ANY")
` +
      `ljm.eStreamStart(h, 1000, 2, ljm.namesToAddresses(2, ["AIN0", "AIN1"])[0], 5000)
${sdk(a, f)}` +
      `    blocks(s, lambda: (lambda d: [d[0::2], d[1::2]])(ljm.eStreamRead(h)[0]), ["ain0 [V]", "ain1 [V]"], 5000)` },
  { id: "push", logo: ["python", "labview", "matlab", "telegraf"], group: "Lab & scripts", name: "Python · LabVIEW · MATLAB · Telegraf", blurb: "anything that can POST a line of data", how: "push" },
  { id: "edge", group: "Files & range", name: "Edge agent", blurb: "range box: folder sync + MAVLink capture, offline-first", how: "link", link: "devices" },
  { id: "pfr", logo: ["flightreview"], group: "Files & range", name: "PX4 Flight Review / URL", blurb: "pull logs from a review server or link", how: "link", link: "connections" },
  { id: "import", group: "Files & range", name: "Drop files", blurb: "ULog, tlog, CAN, NMEA, Ch10, NI TDMS, video, CSV…", how: "link", link: "import" },
];

const ago = (t: number) => { const s = Math.max(0, Date.now() / 1000 - t); return s < 2 ? "now" : `${Math.round(s)} s ago`; };

/** Connect: everything sending at REDline shows up by itself; one click records it. Plus the one-time setup for each app. */
export function Connect() {
  const qc = useQueryClient();
  const disc = useQuery({ queryKey: ["discovered"], queryFn: () => api<Disc>("/connect/discovered"), refetchInterval: 2000 });
  const programs = useQuery({ queryKey: ["programs"], queryFn: () => api<Program[]>("/programs") });
  const me = useQuery({ queryKey: ["me"], queryFn: () => api<{ roles: string[] }>("/me") });
  const writable = (programs.data ?? []).filter((p) => me.data?.roles.includes("org_admin") || ["program_lead", "test_engineer"].includes(p.my_role ?? ""));
  const [pid, setPid] = useState("");
  const program = pid || writable[0]?.id || "";
  const [open, setOpen] = useState<App | null>(null);
  const host = location.hostname;
  const d = disc.data;
  const rec = (port: number) => d?.recording[String(port)];

  const start = useMutation({
    mutationFn: (body: Record<string, unknown>) => api<Feed>(`/programs/${program}/live`, { method: "POST", body: JSON.stringify(body) }),
    onSuccess: (f) => { qc.invalidateQueries({ queryKey: ["discovered"] }); qc.invalidateQueries({ queryKey: ["live"] }); toast(`Recording ${f.name}`); },
    onError: (e) => toast(e.message, "err"),
  });
  const stop = useMutation({
    mutationFn: (id: string) => api(`/live/${id}/stop`, { method: "POST" }),
    onSettled: () => qc.invalidateQueries({ queryKey: ["discovered"] }),
  });
  const sector = useSector();
  const feedOf = (a: App) => d?.feeds.find((f) => f.app === a.id);
  const record = (s: Source) => start.mutateAsync({ kind: s.protocol === "mavlink" ? "mavlink_udp" : "nmea_udp", port: s.port, name: s.what.split(" · ")[0] })
    .then((f) => go(`/live/${f.id}`)).catch(() => {});

  return (
    <>
      <header className="page-head">
        <h2>Connect</h2>
        <span className="muted small">REDline listens for your applications. Set one up once; from then on it streams in automatically.</span>
        <div className="head-actions">
          <span className={`pill ${d?.agent_online ? "status-ready" : "status-failed"}`}>{d?.agent_online ? "● listening" : "live agent offline"}</span>
          <select value={program} onChange={(e) => setPid(e.target.value)} aria-label="Record into program">
            {writable.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
          </select>
        </div>
      </header>

      <PanelFrame title="Detected now" actions={<span className="muted small mono">MAVLink UDP {d?.mavlink_ports.join("–")} · NMEA UDP {d?.nmea_ports.join("–")} on {host}</span>}>
        <div className="cx-detected">
          {d?.sources.map((s) => {
            const r = rec(s.port);
            return (
              <div key={s.port} className="cx-src" data-port={s.port}>
                <div className="cx-src-head"><span className="stat-icon s-good">●</span><b>{s.what}</b></div>
                <div className="small muted mono">{s.protocol === "mavlink" ? "MAVLink" : "NMEA 0183"} · {s.senders.join(", ")} → :{s.port} · {s.rate_hz} msg/s · {s.packets.toLocaleString()} packets · {ago(s.last_seen)}</div>
                {s.systems.length > 1 && <div className="small muted">{s.systems.map((x) => `sys ${x.sysid}: ${x.autopilot ?? "ground station"} ${x.vehicle ?? ""}`).join(" · ")}</div>}
                {r ? <button className="btn small" onClick={() => r.visible && go(`/live/${r.run_id}`)}>Recording · {r.name} →</button>
                  : <button className="btn primary small" disabled={!program || start.isPending} onClick={() => record(s)}>Connect &amp; record</button>}
              </div>
            );
          })}
          {Object.entries(d?.recording ?? {}).filter(([p]) => !d?.sources.some((s) => String(s.port) === p)).map(([p, r]) => (
            <div key={p} className="cx-src" data-port={p}><div className="cx-src-head"><span className={`stat-icon ${r.connected ? "s-good" : "s-warning"}`}>{r.connected ? "●" : "○"}</span><b>{r.name}</b></div>
              <div className="small muted mono">recording on :{p} · {r.received_age_s == null ? "waiting for data" : `last data ${Math.round(r.received_age_s)} s ago`}</div>
              {r.visible && <button className="btn small" onClick={() => go(`/live/${r.run_id}`)}>Open live view →</button>}</div>
          ))}
          {d && !d.sources.length && !Object.keys(d.recording).length && (
            <p className="muted small" style={{ margin: 0 }}>Nothing is sending yet. Pick your application below and apply its one setting; it appears here within a second of the first packet.</p>
          )}
        </div>
      </PanelFrame>

      {["Flight", "Maritime", "Air picture", "Instruments", "Lab & scripts", "Files & range"].filter((g) => APPS.some((a) => a.group === g && inSector(sector, a.only))).map((g) => (
        <section key={g} className="cx-group">
          <h3 className="cx-group-title">{g}</h3>
          <div className="cx-apps">
            {APPS.filter((a) => a.group === g && inSector(sector, a.only)).map((a) => {
              const f = feedOf(a);
              return (
                <div key={a.id} className={`cx-app${f?.connected ? " on" : ""}`} data-app={a.id}>
                  {a.logo?.length === 1 && <span className="cx-logos"><img src={logo(a.logo[0])} alt="" /></span>}
                  <div className="cx-text"><b>{a.name}</b><div className="small muted">{a.blurb}</div>
                    {a.logo && a.logo.length > 1 && <span className="cx-logos many">{a.logo.map((k) => <img key={k} src={logo(k)} alt="" />)}</span>}
                    {f && <div className="small cx-state"><FeedState f={f} /></div>}</div>
                  {f ? <div className="cx-btns">
                      <button className="btn small" onClick={() => setOpen(a)}>{f.connected ? "Details" : "Setup"}</button>
                      <button className="btn ghost small" disabled={stop.isPending} onClick={() => stop.mutate(f.run_id)}>Disconnect</button></div>
                    : <button className="btn small" onClick={() => a.how === "link" ? go(a.link === "import" ? "/import" : `/programs/${program}/${a.link}`) : setOpen(a)}>Connect</button>}
                </div>
              );
            })}
          </div>
        </section>
      ))}

      {program && <section className="cx-group">
        <h3 className="cx-group-title">Team sources</h3>
        <Sources programId={program} canAdmin={!!me.data?.roles.includes("org_admin") || programs.data?.find((p) => p.id === program)?.my_role === "program_lead"} />
      </section>}

      {open && <ConnectDrawer app={open} disc={d} feed={feedOf(open)} host={host} program={program} onClose={() => setOpen(null)} start={start.mutateAsync} />}
    </>
  );
}

/** Connected = the agent received data in the last few seconds (decided server-side), not just "a feed exists". */
function FeedState({ f }: { f: Rec }) {
  const on = f.port ? ` on :${f.port}` : "";
  if (f.connected) return <span className="cx-ok">● Connected · receiving{on}</span>;
  if (f.received_age_s != null) return <span className="cx-warn">○ No data for {Math.round(f.received_age_s)} s{on}</span>;
  return <span className="muted">○ Waiting for data{on}…</span>;
}

function ConnectDrawer({ app, disc, feed: existing, host, program, onClose, start }: {
  app: App; disc?: Disc; feed?: Rec; host: string; program: string; onClose: () => void; start: (b: Record<string, unknown>) => Promise<Feed>;
}) {
  const mav = app.how === "listen-mavlink";
  const range = mav ? disc?.mavlink_ports ?? [14550, 14559] : disc?.nmea_ports ?? [10110, 10119];
  // first port nobody is recording or sending on, chosen once when the drawer opens
  const [port] = useState(() => {
    if (existing?.port) return existing.port;
    for (let p = range[0]; p <= range[1]; p++) if (!disc?.recording[String(p)] && !disc?.sources.some((s) => s.port === p)) return p;
    return range[0];
  });
  const [feed, setFeed] = useState<Feed | null>(null);
  const [opened] = useState(() => Date.now());
  const [, tick] = useState(0);
  const [err, setErr] = useState("");
  const started = useRef(false);
  const live = existing ?? (feed ? disc?.feeds.find((f) => f.run_id === feed.id) : undefined);
  const listen = app.how.startsWith("listen");

  const go2 = async (body: Record<string, unknown>) => {
    if (started.current) return;
    started.current = true;
    try { setFeed(await start({ ...body, app: app.id })); } catch (e) { setErr((e as Error).message); started.current = false; }
  };
  useEffect(() => { // Connect = listen on this app's port now; it records the moment the app sends
    if (listen && !existing && program) void go2({ kind: mav ? "mavlink_udp" : "nmea_udp", port, name: app.name });
  }, [program]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { const t = setInterval(() => tick((n) => n + 1), 1000); return () => clearInterval(t); }, []);
  const slow = !live?.connected && live?.received_age_s == null && Date.now() - opened > 20000;

  return (
    <div className="palette-backdrop" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="wizard cx-drawer" role="dialog" aria-label={`Connect ${app.name}`}>
        <header className="wizard-head"><div><h3>Connect {app.name}</h3><span className="muted small">{app.blurb}</span></div>
          <button className="btn ghost small" onClick={onClose}>Close</button></header>
        <div className="cx-body">
          {listen && <>
            {/^(localhost|127\.)/.test(host) && <p className="small cx-note">You opened REDline as <b>{host}</b>. On another machine (the GCS laptop, the vehicle) use this server's network address instead — the one in the browser bar of other users, e.g. 192.168.1.50.</p>}
            <ol className="cx-steps">{app.steps!(host, port).map((s, i) => <li key={i}>{s.includes("\n") || /^[a-z_./-]+ /.test(s) && !s.endsWith(".") ? <pre className="mono">{s}</pre> : s}
              {/\d+\.\d+|:\d{4,5}|port/.test(s) && <button className="btn ghost small cx-copy" onClick={() => navigator.clipboard?.writeText(s.replace(/^.*?: /, ""))}>Copy</button>}</li>)}</ol>
            <div className={`cx-status ${live?.connected ? "ok" : ""}`} role="status">
              {live?.connected ? <>✓ Connected and recording: <b>{live.name}</b> <button className="btn small" onClick={() => go(`/live/${live.run_id}`)}>Open live view →</button></>
                : live?.received_age_s != null ? <>○ Was connected; no data for {Math.round(live.received_age_s)} s on <b className="mono">{host}:{port}</b>. Is {app.name} still sending?</>
                  : <><span className="cx-spin" /> Waiting for data on UDP <b className="mono">{host}:{port}</b>…</>}
            </div>
            {slow && <ul className="small muted cx-hints">
              <li>{app.name} only sends while it is itself receiving telemetry (vehicle, radio or simulator connected and live).</li>
              <li>Different computer? Use this server's network address, not localhost, and allow UDP {port} through the firewall.</li>
              <li>A vehicle sending straight to UDP 14550 on this server is picked up directly: it shows under <b>Detected now</b>.</li>
            </ul>}
          </>}
          {app.how === "pull-adsb" && !existing && <PullStart label="Bengaluru airspace (HAL + BLR)" onStart={() => go2({ kind: "opensky", name: "ADS-B · Bengaluru", bbox: [12.8, 77.4, 13.4, 78.0] })} feed={feed} />}
          {app.how === "pull-ais" && !existing && <PullStart label="Gulf of Finland shipping lanes" onStart={() => go2({ kind: "ais_digitraffic", name: "AIS · Gulf of Finland", bbox: [59.4, 22.5, 60.6, 27.5] })} feed={feed} />}
          {app.how === "push" && (feed ? <>
            {app.code && <><div className="small muted">Run this on the PC wired to the instrument (feed <b>{feed.name}</b>):</div>
              <pre className="mono small cx-code">{app.code(feed.id, `${location.origin}/api`)}</pre>
              <button className="btn ghost small" onClick={() => navigator.clipboard?.writeText(app.code!(feed.id, `${location.origin}/api`))}>Copy script</button></>}
            <PushHelp feed={feed} /></> : <>
            <p className="small">Creates a live channel your script writes to (InfluxDB line protocol or the Python SDK), authenticated with a program API key.</p>
            <button className="btn primary small" disabled={!program} onClick={() => go2({ kind: "push", name: app.code ? app.name : "Lab push" })}>Create live channel</button></>)}
          {(feed || existing) && !listen && app.how !== "push" && <p className="small">{live ? <FeedState f={live} /> : "Starting…"} · <a href={`#/live/${existing?.run_id ?? feed?.id}`}>Open live view →</a></p>}
          {err && <p className="error small">{err}</p>}
        </div>
      </div>
    </div>
  );
}

function PullStart({ label, onStart, feed }: { label: string; onStart: () => void; feed: Feed | null }) {
  return feed ? null : (
    <>
      <p className="small">Nothing to install: REDline pulls this feed itself. Area: {label} (change it later on the Live page).</p>
      <button className="btn primary small" onClick={onStart}>Connect</button>
    </>
  );
}
