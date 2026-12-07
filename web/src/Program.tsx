import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FormEvent, useState } from "react";

import { AgentsTab } from "./Agents";
import { api } from "./auth";
import { ago, go, inSector, label, Me, Sector, toast, useSector } from "./lib";
import { Connections } from "./Connections";
import { CalibrationTab, FracasTab, HilBenchesTab, TestCardsTab } from "./DefenseOps";
import { AutonomyTab } from "./Autonomy";
import { ProceduresTab } from "./Procedures";
import { DevicesTab } from "./Devices";
import { IcdsTab } from "./Icds";
import { RunsSection } from "./Runs";
import { SharesTab } from "./Share";
import { TrackerTab } from "./Tracker";
import { VerificationTab } from "./Verification";

type Program = { id: string; name: string; description: string; created_at: string; my_role: string | null };
type Member = { user_id: string; email: string; name: string; role: string };
type PlanRow = { id: string; name: string; description: string; points: number; closed: number; created_at: string };
type Req = { id: string; code: string; title: string; text: string };
export type Finding = {
  id: string; program_id: string; run_id: string | null; test_point_id: string | null; title: string; severity: string;
  status: string; body: string; t0: number | null; t1: number | null; created_by: string | null; created_at: string;
  resolved_by: string | null; comments?: { id: string; author: string; body: string; created_at: string }[];
};
type Formula = { id: string; name: string; unit: string; expression: string; inputs: string[]; created_at: string };
type Workbook = { id: string; name: string; channels: string[]; created_at: string };

const ONLY: Record<string, Sector[]> = { icds: ["defense", "space"], hil: ["defense", "space"], autonomy: ["defense", "maritime"] };
const MEMBER_ROLES = ["program_lead", "test_engineer", "analyst", "external_viewer"];
/** Program navigation grouped by application, the way a test campaign flows. URLs stay #/programs/:id/:tab. */
const GROUPS = [
  ["Data", [["runs", "Runs"], ["analysis", "Formulas & workbooks"], ["icds", "Avionics ICDs"], ["autonomy", "Autonomy"]]],
  ["Test", [["plans", "Test plans"], ["requirements", "Requirements"], ["test-cards", "Test cards"], ["procedures", "Procedures"], ["findings", "Findings"], ["fracas", "FRACAS"]]],
  ["Assets & lab", [["calibration", "Calibration"], ["hil", "HIL benches"], ["devices", "Edge devices"]]],
  ["Program", [["tracker", "Tracker"], ["agents", "Agents"], ["shares", "Shares"], ["connections", "Connections"], ["members", "Members"]]],
] as const;

export function ProgramDetail({ id, tab, me }: { id: string; tab?: string; me?: Me }) {
  const program = useQuery({ queryKey: ["program", id], queryFn: () => api<Program>(`/programs/${id}`) });
  const isAdmin = !!me?.roles.includes("org_admin");
  const role = program.data?.my_role ?? "";
  const canWrite = isAdmin || ["program_lead", "test_engineer"].includes(role);
  const canPlan = isAdmin || role === "program_lead";
  const active = tab ?? "runs";
  const segments = useQuery({ queryKey: ["segments", id], queryFn: () => api<unknown[]>(`/programs/${id}/segments`) });
  const sector = useSector();
  const shown = (k: string) => (inSector(sector, ONLY[k]) || active === k) && (k !== "shares" || canPlan) && (k !== "autonomy" || !!segments.data?.length || active === k);
  const group = GROUPS.find(([, tabs]) => tabs.some(([k]) => k === active)) ?? GROUPS[0];

  if (program.error) return <div className="glass card empty"><h2>Program not found</h2><p className="muted">It doesn't exist or you don't have access. <a href="#/programs">All programs</a></p></div>;
  return (
    <>
      <div className="crumbs muted small"><a href="#/programs">Programs</a> / <span>{program.data?.name}</span></div>
      <header className="page-head">
        <h2>{program.data?.name}</h2>
        {role && <span className="pill">{label(role)}</span>}
        {program.data?.description && <span className="sub">{program.data.description}</span>}
      </header>
      <nav className="tabs tab-groups" aria-label="Program sections">
        {GROUPS.map(([g, tabs]) => <a key={g} href={`#/programs/${id}/${tabs[0][0]}`} className={group[0] === g ? "on" : ""}>{g}</a>)}
      </nav>
      <nav className="subtabs" aria-label={`${group[0]} pages`}>
        {group[1].filter(([k]) => shown(k)).map(([k, l]) => <a key={k} href={`#/programs/${id}/${k}`} className={active === k ? "on" : ""}>{l}</a>)}
      </nav>
      {active === "runs" && <RunsSection programId={id} canWrite={canWrite} />}
      {active === "tracker" && <TrackerTab programId={id} canPlan={canPlan} />}
      {active === "requirements" && <VerificationTab programId={id} canPlan={canPlan} />}
      {active === "plans" && <Plans programId={id} canPlan={canPlan} />}
      {active === "test-cards" && <TestCardsTab programId={id} canWrite={canWrite} />}
      {active === "findings" && <Findings programId={id} canWrite={canWrite} />}
      {active === "fracas" && <FracasTab programId={id} canWrite={canWrite} />}
      {active === "calibration" && <CalibrationTab programId={id} canWrite={canWrite} isAdmin={isAdmin} />}
      {active === "hil" && <HilBenchesTab programId={id} canWrite={canWrite} />}
      {active === "autonomy" && <AutonomyTab programId={id} canWrite={canWrite} />}
      {active === "analysis" && <Analysis programId={id} canWrite={canWrite} />}
      {active === "procedures" && <ProceduresTab programId={id} canWrite={canWrite} />}
      {active === "icds" && <IcdsTab programId={id} canWrite={canWrite} />}
      {active === "agents" && <AgentsTab programId={id} canPlan={canPlan} />}
      {active === "shares" && <SharesTab programId={id} />}
      {active === "devices" && <DevicesTab programId={id} canWrite={canWrite} />}
      {active === "connections" && <Connections programId={id} canWrite={canWrite} canAdmin={canPlan} />}
      {active === "members" && <Members programId={id} canManage={canPlan} />}
      {active === "members" && isAdmin && program.data && <DeleteProgram program={program.data} />}
    </>
  );
}

/** Org admins only: removes the program's runs, samples, raw files and records. The audit log keeps the record. */
function DeleteProgram({ program }: { program: Program }) {
  const qc = useQueryClient();
  const [typed, setTyped] = useState("");
  const del = useMutation({
    mutationFn: () => api<{ runs: number }>(`/programs/${program.id}?confirm=${encodeURIComponent(typed)}`, { method: "DELETE" }),
    onSuccess: (r) => { toast(`Deleted ${program.name} and its ${r.runs} run${r.runs === 1 ? "" : "s"}`); qc.invalidateQueries({ queryKey: ["programs"] }); go("/programs"); },
    onError: (e) => toast(e.message, "err"),
  });
  return (
    <section className="glass card danger-zone">
      <h3>Delete program</h3>
      <p className="muted small">Removes every run (samples and raw files), test plan, finding and setting of this program. It can't be undone; the audit log keeps who deleted what. Type <b>{program.name}</b> to confirm.</p>
      <div className="row">
        <input value={typed} onChange={(e) => setTyped(e.target.value)} placeholder={program.name} aria-label="Program name to confirm" />
        <button className="btn danger" disabled={typed !== program.name || del.isPending} onClick={() => del.mutate()}>
          {del.isPending ? "Deleting…" : "Delete program"}
        </button>
      </div>
    </section>
  );
}

function Plans({ programId, canPlan }: { programId: string; canPlan: boolean }) {
  const qc = useQueryClient();
  const plans = useQuery({ queryKey: ["plans", programId], queryFn: () => api<PlanRow[]>(`/programs/${programId}/test-plans`) });
  const reqs = useQuery({ queryKey: ["reqs", programId], queryFn: () => api<Req[]>(`/programs/${programId}/requirements`) });
  const createPlan = useMutation({
    mutationFn: (b: Record<string, string>) => api<PlanRow>(`/programs/${programId}/test-plans`, { method: "POST", body: JSON.stringify(b) }),
    onSuccess: (p) => { qc.invalidateQueries({ queryKey: ["plans", programId] }); go(`/plans/${p.id}`); },
    onError: (e) => toast(e.message, "err"),
  });
  const submit = (m: typeof createPlan) => (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault(); m.mutate(Object.fromEntries(new FormData(e.currentTarget)) as Record<string, string>); e.currentTarget.reset();
  };

  return (
    <div className="two-col">
      <section className="glass card">
        <h3>Test plans</h3>
        {canPlan && (
          <form className="row" onSubmit={submit(createPlan)}>
            <input name="name" placeholder="Plan name, e.g. Block 2 flight qualification" required maxLength={200} />
            <button className="btn primary">Create plan</button>
          </form>
        )}
        <table>
          <tbody>
            {plans.data?.map((p) => (
              <tr key={p.id} className="clickable" onClick={() => go(`/plans/${p.id}`)}>
                <td>{p.name}<div className="muted small">{p.description}</div></td>
                <td style={{ width: 160 }}><Progress done={p.closed} total={p.points} /></td>
                <td className="muted small right">{ago(p.created_at)}</td>
              </tr>
            ))}
            {plans.data?.length === 0 && <tr><td className="muted">No test plans yet. A plan holds test points with limits; every upload is checked against them automatically.</td></tr>}
          </tbody>
        </table>
      </section>
      <section className="glass card">
        <div className="section-head"><h3>Requirements</h3><a className="small" href={`#/programs/${programId}/requirements`}>Verification matrix →</a></div>
        <table>
          <tbody>
            {reqs.data?.map((r) => <tr key={r.id}><td className="mono small" style={{ width: 90 }}>{r.code}</td><td>{r.title}</td></tr>)}
            {reqs.data?.length === 0 && <tr><td className="muted">Add requirements on the Requirements tab; link test points to them for traceability.</td></tr>}
          </tbody>
        </table>
      </section>
    </div>
  );
}

export function Progress({ done, total }: { done: number; total: number }) {
  const pct = total ? Math.round((done / total) * 100) : 0;
  return (
    <div className="mini-progress" title={`${done}/${total} closed`}>
      <div style={{ width: `${pct}%` }} />
      <span className="mono small">{done}/{total}</span>
    </div>
  );
}

function Findings({ programId, canWrite }: { programId: string; canWrite: boolean }) {
  const qc = useQueryClient();
  const findings = useQuery({ queryKey: ["findings", programId], queryFn: () => api<Finding[]>(`/programs/${programId}/findings`) });
  const [open, setOpen] = useState<string | null>(null);
  const create = useMutation({
    mutationFn: (b: Record<string, string>) => api<Finding>(`/programs/${programId}/findings`, { method: "POST", body: JSON.stringify(b) }),
    onSuccess: (f) => { qc.invalidateQueries({ queryKey: ["findings", programId] }); setOpen(f.id); },
    onError: (e) => toast(e.message, "err"),
  });
  return (
    <div className="two-col wide-left">
      <section className="glass card">
        <h3>Findings</h3>
        {canWrite && (
          <form className="row" onSubmit={(e) => { e.preventDefault(); create.mutate(Object.fromEntries(new FormData(e.currentTarget)) as Record<string, string>); e.currentTarget.reset(); }}>
            <input name="title" placeholder="What did you observe?" required maxLength={300} />
            <select name="severity" defaultValue="medium">{["low", "medium", "high", "critical"].map((s) => <option key={s}>{s}</option>)}</select>
            <button className="btn primary">Raise finding</button>
          </form>
        )}
        <table>
          <tbody>
            {findings.data?.map((f) => (
              <tr key={f.id} className={open === f.id ? "selected" : "clickable"} onClick={() => setOpen(f.id)}>
                <td style={{ width: 80 }}><span className={`sev sev-${f.severity}`}>{f.severity}</span></td>
                <td>{f.title}<div className="muted small">{f.created_by} · {ago(f.created_at)}{f.run_id ? " · linked to run" : ""}</div></td>
                <td className="right"><span className={`pill ${f.status === "resolved" ? "status-ready" : "status-queued"}`}>{f.status}</span></td>
              </tr>
            ))}
            {findings.data?.length === 0 && <tr><td className="muted">No findings. Raise one from a failed check on a run, or here.</td></tr>}
          </tbody>
        </table>
      </section>
      {open ? <FindingDetail id={open} canWrite={canWrite} /> : <section className="glass card muted empty">Select a finding to see the discussion.</section>}
    </div>
  );
}

export function FindingDetail({ id, canWrite }: { id: string; canWrite: boolean }) {
  const qc = useQueryClient();
  const f = useQuery({ queryKey: ["finding", id], queryFn: () => api<Finding>(`/findings/${id}`) });
  const refresh = () => { qc.invalidateQueries({ queryKey: ["finding", id] }); qc.invalidateQueries({ queryKey: ["findings"] }); };
  const comment = useMutation({ mutationFn: (body: string) => api(`/findings/${id}/comments`, { method: "POST", body: JSON.stringify({ body }) }), onSuccess: refresh, onError: (e) => toast(e.message, "err") });
  const resolve = useMutation({ mutationFn: () => api(`/findings/${id}/resolve`, { method: "POST" }), onSuccess: () => { refresh(); toast("Finding resolved"); }, onError: (e) => toast(e.message, "err") });
  const d = f.data;
  if (!d) return <section className="glass card skeleton" />;
  return (
    <section className="glass card finding">
      <div className="section-head">
        <span className={`sev sev-${d.severity}`}>{d.severity}</span>
        {canWrite && d.status === "open" && <button className="btn ghost small" onClick={() => resolve.mutate()}>Mark resolved</button>}
      </div>
      <h2>{d.title}</h2>
      <p className="muted small">Raised by {d.created_by} · {new Date(d.created_at).toLocaleString()}{d.resolved_by ? ` · resolved by ${d.resolved_by}` : ""}</p>
      {d.run_id && <p><a href={`#/runs/${d.run_id}${d.t0 != null ? `?t0=${d.t0}&t1=${d.t1}` : ""}`}>Open evidence{d.t0 != null ? ` at t = ${d.t0.toFixed(2)}–${d.t1?.toFixed(2)} s` : ""} →</a></p>}
      {d.body && <p>{d.body}</p>}
      <div className="comments">
        {d.comments?.map((c) => <div key={c.id} className="comment"><b>{c.author}</b> <span className="muted small">{ago(c.created_at)}</span><div>{c.body}</div></div>)}
      </div>
      <form className="row" onSubmit={(e) => { e.preventDefault(); const t = new FormData(e.currentTarget).get("body") as string; if (t.trim()) comment.mutate(t); e.currentTarget.reset(); }}>
        <input name="body" placeholder="Add analysis, root cause, corrective action…" maxLength={10000} />
        <button className="btn ghost">Comment</button>
      </form>
    </section>
  );
}

function Analysis({ programId, canWrite }: { programId: string; canWrite: boolean }) {
  const qc = useQueryClient();
  const formulas = useQuery({ queryKey: ["formulas", programId], queryFn: () => api<Formula[]>(`/programs/${programId}/formulas`) });
  const workbooks = useQuery({ queryKey: ["workbooks", programId], queryFn: () => api<Workbook[]>(`/programs/${programId}/workbooks`) });
  const create = useMutation({
    mutationFn: (b: Record<string, string>) => api<Formula>(`/programs/${programId}/formulas`, { method: "POST", body: JSON.stringify(b) }),
    onSuccess: (f) => { qc.invalidateQueries({ queryKey: ["formulas", programId] }); toast(`${f.name} added: computing on every run`); },
    onError: (e) => toast(e.message, "err"),
  });
  const del = useMutation({
    mutationFn: (id: string) => api(`/formulas/${id}`, { method: "DELETE" }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["formulas", programId] }),
  });
  return (
    <div className="two-col wide-left">
      <section className="glass card">
        <h3>Derived channels</h3>
        <p className="muted small">Computed on every run that has the inputs: existing runs now, and every future upload automatically. Use them in plots, limits and fleet trends like any channel.</p>
        {canWrite && (
          <form className="formula-form" onSubmit={(e) => { e.preventDefault(); create.mutate(Object.fromEntries(new FormData(e.currentTarget)) as Record<string, string>); e.currentTarget.reset(); }}>
            <input name="name" placeholder="Name, e.g. electrical_power" required maxLength={255} />
            <input name="unit" placeholder="Unit, e.g. W" maxLength={32} />
            <input name="expression" className="mono" placeholder="battery_status.voltage_v * battery_status.current_a" required maxLength={1000} />
            <button className="btn primary">Add formula</button>
          </form>
        )}
        <details className="muted small help"><summary>Formula reference</summary>
          <p>Channels by name (<span className="mono">sensor_combined.gyro_rad[0]</span> → use <span className="mono">ch("sensor_combined.gyro_rad[0]")</span> for names with brackets). Operators <span className="mono">+ - * / ** %</span>.</p>
          <p>Functions: <span className="mono">abs sqrt exp log log10 sin cos tan asin acos atan atan2 min max clip</span>, <span className="mono">rolling_mean(x, seconds)</span>, <span className="mono">derivative(x)</span>, <span className="mono">integral(x)</span> (e.g. total impulse).</p>
        </details>
        <table>
          <tbody>
            {formulas.data?.map((f) => (
              <tr key={f.id}>
                <td><span className="fx">ƒ</span> <span className="mono">{f.name}</span>{f.unit && <span className="muted small"> [{f.unit}]</span>}</td>
                <td className="mono small">{f.expression}</td>
                <td className="right">{canWrite && <button className="btn ghost small" onClick={() => del.mutate(f.id)}>Delete</button>}</td>
              </tr>
            ))}
            {formulas.data?.length === 0 && <tr><td className="muted">No formulas yet.</td></tr>}
          </tbody>
        </table>
      </section>
      <section className="glass card">
        <h3>Workbooks</h3>
        <p className="muted small">Saved channel sets. Open any run and pick a workbook to apply it instantly. Save one from a run's plot view.</p>
        <table>
          <tbody>
            {workbooks.data?.map((w) => <tr key={w.id}><td>{w.name}<div className="muted small mono">{w.channels.join(" · ")}</div></td></tr>)}
            {workbooks.data?.length === 0 && <tr><td className="muted">No workbooks yet.</td></tr>}
          </tbody>
        </table>
      </section>
    </div>
  );
}

function Members({ programId, canManage }: { programId: string; canManage: boolean }) {
  const qc = useQueryClient();
  const members = useQuery({ queryKey: ["members", programId], queryFn: () => api<Member[]>(`/programs/${programId}/members`) });
  const refresh = () => qc.invalidateQueries({ queryKey: ["members", programId] });
  const add = useMutation({
    mutationFn: (body: { email: string; role: string }) => api<Member>(`/programs/${programId}/members`, { method: "POST", body: JSON.stringify(body) }),
    onSuccess: (m) => { refresh(); toast(`${m.email} added as ${label(m.role)}`); },
    onError: (e) => toast(e.message, "err"),
  });
  const remove = useMutation({
    mutationFn: (uid: string) => api(`/programs/${programId}/members/${uid}`, { method: "DELETE" }),
    onSuccess: () => { refresh(); toast("Member removed"); },
    onError: (e) => toast(e.message, "err"),
  });
  return (
    <section className="glass card">
      <h3>Members</h3>
      {canManage && (
        <form className="row" onSubmit={(e) => { e.preventDefault(); const f = new FormData(e.currentTarget); add.mutate({ email: String(f.get("email")), role: String(f.get("role")) }); e.currentTarget.reset(); }}>
          <input name="email" type="email" placeholder="colleague@org.in" required />
          <select name="role" defaultValue="analyst">{MEMBER_ROLES.map((r) => <option key={r} value={r}>{label(r)}</option>)}</select>
          <button className="btn primary">Add member</button>
        </form>
      )}
      <table>
        <thead><tr><th>Name</th><th>Email</th><th>Role</th><th /></tr></thead>
        <tbody>
          {members.data?.map((m) => (
            <tr key={m.user_id}>
              <td>{m.name}</td><td className="mono">{m.email}</td><td><span className="pill">{label(m.role)}</span></td>
              <td className="right">{canManage && <button className="btn ghost small" onClick={() => remove.mutate(m.user_id)}>Remove</button>}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}
